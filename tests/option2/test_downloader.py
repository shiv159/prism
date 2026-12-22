"""Tests for the read-only Dhan v2 historical probe & downloader (Task 2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import duckdb
import httpx
import pytest

from prism.credentials import DhanCreds
from prism.data.downloader import (
    ALLOWED_ENDPOINTS,
    map_dhan_error,
    run_probe,
    stage1_strike_offsets,
    store_raw_duckdb,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _creds() -> DhanCreds:
    return DhanCreds(client_id="1100998877", access_token="SECRET_DHAN_TOKEN_CANARY_XYZ")


def _intraday_payload(ts: list[int] | None = None) -> dict:
    times = ts or [1773028500, 1773028560]  # divisible by 60
    n = len(times)
    return {
        "open": [24000.0] * n,
        "high": [24010.0] * n,
        "low": [23990.0] * n,
        "close": [24005.0] * n,
        "volume": [100] * n,
        "timestamp": times,
        "open_interest": [0] * n,
    }


def _rolling_payload(side: str = "CE", ts: list[int] | None = None) -> dict:
    times = ts or [1773028500, 1773028560]
    n = len(times)
    other = "pe" if side == "CE" else "ce"
    return {
        "data": {
            side.lower(): {
                "open": [120.0] * n,
                "high": [125.0] * n,
                "low": [118.0] * n,
                "close": [122.0] * n,
                "volume": [500] * n,
                "timestamp": times,
                "strike": [24000.0] * n,
                "spot": [24005.0] * n,
                "iv": [14.5] * n,
                "oi": [10000] * n,
            },
            other: None,
        }
    }


def _mock_transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def test_blocks_non_historical_endpoint(tmp_path: Path) -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(200, json={})

    bad_case = {"route": "orders", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"}
    with pytest.raises(ValueError):
        run_probe(
            _creds(),
            [bad_case],
            tmp_path / "run-bad",
            transport=_mock_transport(handler),
            check_market_hours=False,
            min_spacing_s=0.0,
        )
    assert calls == []
    assert "https://api.dhan.co/v2/orders" not in ALLOWED_ENDPOINTS


def test_enforces_budget_cap_and_exclusive_ledger(tmp_path: Path) -> None:
    case = {"route": "intraday", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"}
    handler = lambda req: httpx.Response(200, json=_intraday_payload())

    with pytest.raises(ValueError):
        run_probe(
            _creds(),
            [case],
            tmp_path / "over-cap",
            max_requests=11,
            transport=_mock_transport(handler),
            check_market_hours=False,
            min_spacing_s=0.0,
        )

    ledger_dir = tmp_path / "exclusive"
    run_probe(
        _creds(),
        [case],
        ledger_dir,
        max_requests=10,
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.0,
    )
    with pytest.raises(FileExistsError):
        run_probe(
            _creds(),
            [case],
            ledger_dir,
            max_requests=10,
            transport=_mock_transport(handler),
            check_market_hours=False,
            min_spacing_s=0.0,
        )


@pytest.mark.parametrize("failure_mode", ["429", "500", "timeout"])
def test_zero_retries_on_429_500_or_timeout(tmp_path: Path, failure_mode: str) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if failure_mode == "429":
            return httpx.Response(429, json={"errorCode": "RL001", "errorMessage": "rate limit"})
        if failure_mode == "500":
            return httpx.Response(500, json={"errorCode": "DH-904", "errorMessage": "server error"})
        raise httpx.ReadTimeout("timed out", request=req)

    cases = [
        {"route": "intraday", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"},
        {"route": "intraday", "day": "2026-03-10", "end": "2026-03-11", "underlying": "NIFTY"},
    ]
    summary = run_probe(
        _creds(),
        cases,
        tmp_path / f"fail-{failure_mode}",
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.0,
    )
    assert calls == 1
    assert summary["confirmed"] == 0
    assert summary["stopped_reason"]


def test_redacts_headers_in_ledger_and_report(tmp_path: Path) -> None:
    creds = _creds()
    cases = [
        {"route": "intraday", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"},
        {
            "route": "rollingoption",
            "day": "2026-03-09",
            "end": "2026-03-10",
            "underlying": "NIFTY",
            "expiry": "WEEK",
            "code": 1,
            "offset": 0,
            "side": "CE",
        },
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        if "rollingoption" in str(req.url):
            return httpx.Response(200, json=_rolling_payload("CE"))
        return httpx.Response(200, json=_intraday_payload())

    ledger_dir = tmp_path / "redacted"
    run_probe(
        creds,
        cases,
        ledger_dir,
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.0,
    )

    for fname in ("ledger.jsonl", "report.json", "report.md"):
        text = (ledger_dir / fname).read_text(encoding="utf-8")
        assert creds.access_token not in text
        assert creds.client_id not in text
        assert "access-token" not in text.lower() or "redacted" in text.lower()


def test_aborts_during_market_hours_without_override(tmp_path: Path) -> None:
    case = {"route": "intraday", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"}
    handler = lambda req: httpx.Response(200, json=_intraday_payload())
    monday_1030_ist = datetime(2026, 3, 9, 10, 30, tzinfo=IST)

    with pytest.raises(RuntimeError):
        run_probe(
            _creds(),
            [case],
            tmp_path / "market-open",
            transport=_mock_transport(handler),
            check_market_hours=True,
            now_ist=monday_1030_ist,
            min_spacing_s=0.0,
        )

    # Weekend is allowed.
    saturday_1030_ist = datetime(2026, 3, 7, 10, 30, tzinfo=IST)
    summary = run_probe(
        _creds(),
        [case],
        tmp_path / "weekend-ok",
        transport=_mock_transport(handler),
        check_market_hours=True,
        now_ist=saturday_1030_ist,
        min_spacing_s=0.0,
    )
    assert summary["confirmed"] == 1


def test_stage1_floor_ignores_day_range() -> None:
    assert list(stage1_strike_offsets(1)) == list(range(-5, 6))
    assert list(stage1_strike_offsets(4)) == list(range(-6, 7))
    assert list(stage1_strike_offsets(10)) == list(range(-10, 11))
    assert list(stage1_strike_offsets(5, is_near_expiry=False)) == list(range(-3, 4))


def test_duckdb_stores_utc_epoch_ts_under_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "market.duckdb"
    results = [
        {
            "case": {"route": "intraday", "day": "2026-03-09", "end": "2026-03-10", "underlying": "NIFTY"},
            "endpoint": "https://api.dhan.co/v2/charts/intraday",
            "params": {"securityId": "13", "fromDate": "2026-03-09", "toDate": "2026-03-10"},
            "row": _intraday_payload([1773028500, 1773028560]),
        },
        {
            "case": {
                "route": "rollingoption",
                "day": "2026-03-09",
                "end": "2026-03-10",
                "underlying": "NIFTY",
                "expiry": "WEEK",
                "code": 1,
                "offset": 0,
                "side": "CE",
            },
            "endpoint": "https://api.dhan.co/v2/charts/rollingoption",
            "params": {"securityId": "13", "fromDate": "2026-03-09", "toDate": "2026-03-10"},
            "row": _rolling_payload("CE", [1773028500, 1773028560])["data"]["ce"],
        },
    ]
    store_raw_duckdb(db_path, results)
    assert (tmp_path / "prism.lock").exists()

    with duckdb.connect(str(db_path), read_only=True) as con:
        rows = con.execute("SELECT ts FROM index_1m ORDER BY ts").fetchall()
        assert [r[0] for r in rows] == [1773028500, 1773028560]
        assert all(isinstance(r[0], int) and r[0] % 60 == 0 for r in rows)
        opt_count = con.execute("SELECT COUNT(*) FROM opt_rolling_1m").fetchone()[0]
        assert opt_count == 2
        log_count = con.execute("SELECT COUNT(*) FROM download_log").fetchone()[0]
        assert log_count == 2

    # Idempotent re-write must not duplicate rows.
    store_raw_duckdb(db_path, results)
    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM index_1m").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM opt_rolling_1m").fetchone()[0] == 2


def test_map_dhan_error_codes() -> None:
    assert "Data API" in map_dhan_error("806")
    assert "Data API" in map_dhan_error("DH-902")
    assert "auth" in map_dhan_error("807").lower()
    assert "rate limit" in map_dhan_error("RL001").lower()
    assert "static IP" in map_dhan_error("DH-911")


def test_download_history_windows_resume_retries_and_band(tmp_path: Path) -> None:
    from prism.data.downloader import download_history, plan_download_windows

    # 30-day windows: 45-day span yields 2 windows (30d + 15d).
    windows = plan_download_windows("2026-03-01", "2026-04-14", window_days=30)
    assert len(windows) == 2
    assert windows[0] == ("2026-03-01", "2026-03-30")
    assert windows[1] == ("2026-03-31", "2026-04-14")

    db_path = tmp_path / "hist.duckdb"
    requests_seen: list[tuple[str, dict]] = []
    sleeps: list[float] = []
    fail_once = {"flag": True}

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        url = str(req.url)
        requests_seen.append((url, body))
        # Fail first rolling request once with 429 to verify bounded retry.
        if "rollingoption" in url and fail_once["flag"]:
            fail_once["flag"] = False
            return httpx.Response(429, json={"errorCode": "RL001", "errorMessage": "throttle"})
        if "intraday" in url:
            return httpx.Response(200, json=_intraday_payload([1774410300, 1774410360]))
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [1774410300, 1774410360]))

    summary = download_history(
        _creds(),
        db_path,
        "2026-03-25",
        "2026-03-25",
        strike_band=1,
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.1,
        max_retries=2,
        pause_fn=sleeps.append,
    )
    # 1 intraday + 2 sides * 3 offsets (-1,0,+1) * 2 expiry flags (WEEK, MONTH) = 13 logical calls (+1 retry).
    urls = [u for u, _ in requests_seen]
    assert all("daily" not in u for u in urls)
    assert any(b.get("expiryFlag") == "WEEK" for _, b in requests_seen)
    assert any(b.get("expiryFlag") == "MONTH" for _, b in requests_seen)
    assert summary["status"] == "COMPLETE"
    assert summary["windows_completed"] == 1
    assert summary["retries_used"] == 1
    assert len(sleeps) >= 1

    # Resume must skip already-completed window!
    requests_seen.clear()
    summary2 = download_history(
        _creds(),
        db_path,
        "2026-03-25",
        "2026-03-25",
        strike_band=1,
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.0,
        max_retries=2,
        pause_fn=sleeps.append,
    )
    assert requests_seen == []
    assert summary2["windows_skipped"] == 1
    assert summary2["status"] == "COMPLETE"

    # Interrupted download marks window incomplete and DOES resume it on retry.
    db_path2 = tmp_path / "interrupted.duckdb"
    call_count = {"n": 0}

    def flaky(req: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] >= 3:
            return httpx.Response(500, json={"errorCode": "DH-904", "errorMessage": "boom"})
        body = json.loads(req.content.decode("utf-8"))
        if "intraday" in str(req.url):
            return httpx.Response(200, json=_intraday_payload([1774410300]))
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [1774410300]))

    res_fail = download_history(
        _creds(),
        db_path2,
        "2026-03-25",
        "2026-03-25",
        strike_band=1,
        transport=_mock_transport(flaky),
        check_market_hours=False,
        min_spacing_s=0.0,
        max_retries=1,
        pause_fn=lambda _: None,
    )
    assert res_fail["status"] == "INCOMPLETE"
    assert res_fail["windows_completed"] == 0
    assert call_count["n"] == 4  # 2 ok + 1 fail + 1 bounded retry fail
    # Second run MUST NOT skip the incomplete window.
    res_ok = download_history(
        _creds(),
        db_path2,
        "2026-03-25",
        "2026-03-25",
        strike_band=1,
        transport=_mock_transport(handler),
        check_market_hours=False,
        min_spacing_s=0.0,
        max_retries=1,
        pause_fn=lambda _: None,
    )
    assert res_ok["status"] == "COMPLETE"
    assert res_ok["windows_skipped"] == 0
    assert res_ok["windows_completed"] == 1

    # Default strike_band covers ATM +-10 (21 strikes * 2 sides).
    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM download_windows WHERE status = 'COMPLETE'").fetchone()[0] == 1

    # Resuming an INCOMPLETE window skips already-confirmed requests in download_log (does not re-send 1..2).
    resumed_urls: list[str] = []

    def track_resume(req: httpx.Request) -> httpx.Response:
        resumed_urls.append(str(req.url))
        body = json.loads(req.content.decode("utf-8"))
        if "intraday" in str(req.url):
            return httpx.Response(200, json=_intraday_payload([1774410300]))
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [1774410300]))

    db_path3 = tmp_path / "skip_logged.duckdb"
    n3 = {"n": 0}

    def fail_fourth(req: httpx.Request) -> httpx.Response:
        n3["n"] += 1
        if n3["n"] >= 3:
            return httpx.Response(500, json={"errorCode": "DH-904", "errorMessage": "boom"})
        return track_resume(req)

    assert download_history(_creds(), db_path3, "2026-03-25", "2026-03-25", strike_band=1, transport=_mock_transport(fail_fourth), check_market_hours=False, min_spacing_s=0.0, max_retries=0, pause_fn=lambda _: None)["status"] == "INCOMPLETE"
    resumed_urls.clear()
    res3 = download_history(_creds(), db_path3, "2026-03-25", "2026-03-25", strike_band=1, transport=_mock_transport(track_resume), check_market_hours=False, min_spacing_s=0.0, max_retries=0, pause_fn=lambda _: None)
    assert res3["status"] == "COMPLETE"
    # 13 total - 2 already confirmed = 11 requests sent on resume!
    assert len(resumed_urls) == 11
