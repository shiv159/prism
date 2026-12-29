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


def test_download_preview_and_gap_report_distinguish_cached_from_covered(tmp_path):
    from prism.data.downloader import downloaded_coverage, download_history, preview_history

    start = "2026-03-25"
    target = tmp_path / "history.duckdb"
    initial = preview_history(target, start, start, 0)
    assert initial["planned_requests"] == initial["pending_requests"] == 5
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if "intraday" in str(request.url):
            return httpx.Response(200, json=_intraday_payload([1774410300]))
        body = json.loads(request.content)
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        if len(calls) == 2:
            return httpx.Response(200, json={"data": {side.lower(): {"timestamp": []}}})
        return httpx.Response(200, json=_rolling_payload(side, [1774410300]))

    settings = dict(transport=_mock_transport(handler), check_market_hours=False, max_retries=0, min_spacing_s=0)
    assert download_history(_creds(), target, start, start, strike_band=0, **settings)["status"] == "INCOMPLETE"
    assert preview_history(target, start, start, 0)["pending_requests"] == 4
    assert download_history(_creds(), target, start, start, strike_band=0, **settings)["status"] == "COMPLETE"
    assert preview_history(target, start, start, 0)["pending_requests"] == 0
    coverage = downloaded_coverage(target, start, start, 0)
    assert coverage["series_checked"] == coverage["series_with_minute_gaps"] == 5
    assert sum("intraday" in url for url in calls) == 1


def test_store_raw_duckdb_rejects_conflicting_ohlc_atomically_and_allows_exact(tmp_path: Path) -> None:
    from prism.data.downloader import OHLCConflictError

    db_path = tmp_path / "conflict.duckdb"
    ts0, ts1 = 1774410300, 1774410360
    spot_item = {
        "case": {"route": "intraday", "day": "2026-03-25", "end": "2026-03-26", "underlying": "NIFTY"},
        "endpoint": "https://api.dhan.co/v2/charts/intraday",
        "params": {"securityId": "13", "fromDate": "2026-03-25", "toDate": "2026-03-26"},
        "row": _intraday_payload([ts0]),
    }
    opt_item = {
        "case": {
            "route": "rollingoption",
            "day": "2026-03-25",
            "end": "2026-03-26",
            "underlying": "NIFTY",
            "expiry": "WEEK",
            "code": 1,
            "offset": 0,
            "side": "CE",
        },
        "endpoint": "https://api.dhan.co/v2/charts/rollingoption",
        "params": {"securityId": "13", "fromDate": "2026-03-25", "toDate": "2026-03-26", "req": 1},
        "row": _rolling_payload("CE", [ts0])["data"]["ce"],
    }
    store_raw_duckdb(db_path, [spot_item, opt_item])

    # Exact duplicates remain idempotent.
    store_raw_duckdb(db_path, [spot_item, opt_item])

    # Conflicting spot OHLC in item 2 must roll back new row in item 1 and preserve original spot OHLC.
    new_opt_row = _rolling_payload("CE", [ts1])["data"]["ce"]
    new_opt_item = opt_item | {"params": opt_item["params"] | {"req": 2}, "row": new_opt_row}
    bad_spot_row = _intraday_payload([ts0])
    bad_spot_row["close"] = [24999.0]
    bad_spot_item = spot_item | {"params": spot_item["params"] | {"req": 2}, "row": bad_spot_row}

    with pytest.raises(OHLCConflictError, match="Conflicting OHLC duplicate"):
        store_raw_duckdb(db_path, [new_opt_item, bad_spot_item])

    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT close FROM index_1m WHERE ts = ?", [ts0]).fetchone() == (24005.0,)
        assert con.execute("SELECT COUNT(*) FROM opt_rolling_1m").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM download_log").fetchone()[0] == 2

    # Conflicting option OHLC must fail closed and preserve original option row.
    bad_opt_row = _rolling_payload("CE", [ts0])["data"]["ce"]
    bad_opt_row["high"] = [199.0]
    bad_opt_item = opt_item | {"params": opt_item["params"] | {"req": 3}, "row": bad_opt_row}
    with pytest.raises(OHLCConflictError, match="Conflicting OHLC duplicate"):
        store_raw_duckdb(db_path, [bad_opt_item])

    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT high FROM opt_rolling_1m WHERE ts = ?", [ts0]).fetchone() == (125.0,)
        assert con.execute("SELECT COUNT(*) FROM download_log").fetchone()[0] == 2


def test_download_history_fails_closed_on_conflicting_ohlc_overlap_without_retry(tmp_path: Path) -> None:
    from prism.data.downloader import download_history

    db_path = tmp_path / "overlap.duckdb"
    ts0, ts1 = 1774410300, 1774410360
    seed_spot = {
        "case": {"route": "intraday", "day": "2026-03-25", "end": "2026-03-26", "underlying": "NIFTY"},
        "endpoint": "https://api.dhan.co/v2/charts/intraday",
        "params": {"securityId": "13", "fromDate": "2026-03-25", "toDate": "2026-03-26"},
        "row": _intraday_payload([ts0]),
    }
    store_raw_duckdb(db_path, [seed_spot])

    calls = []

    def conflicting_handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        payload = _intraday_payload([ts0, ts1])
        payload["open"] = [24008.0, 24000.0]
        return httpx.Response(200, json=payload)

    res = download_history(
        _creds(),
        db_path,
        "2026-03-25",
        "2026-03-26",
        strike_band=0,
        transport=_mock_transport(conflicting_handler),
        check_market_hours=False,
        max_retries=2,
        min_spacing_s=0.0,
        pause_fn=lambda _: None,
    )
    assert res["status"] == "INCOMPLETE"
    assert res["retries_used"] == 0
    assert len(calls) == 1
    assert "Conflicting OHLC duplicate" in (res["stopped_reason"] or "")

    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT ts, open FROM index_1m ORDER BY ts").fetchall() == [(ts0, 24000.0)]
        assert con.execute("SELECT COUNT(*) FROM download_log").fetchone()[0] == 1
        assert con.execute("SELECT status FROM download_windows").fetchone() == ("INCOMPLETE",)

    # Identical overlapping OHLC succeeds and appends only the new timestamp without duplicating ts0.
    def matching_handler(request: httpx.Request) -> httpx.Response:
        if "intraday" in str(request.url):
            return httpx.Response(200, json=_intraday_payload([ts0, ts1]))
        body = json.loads(request.content)
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [ts0]))

    res_ok = download_history(
        _creds(),
        db_path,
        "2026-03-25",
        "2026-03-26",
        strike_band=0,
        transport=_mock_transport(matching_handler),
        check_market_hours=False,
        max_retries=0,
        min_spacing_s=0.0,
        pause_fn=lambda _: None,
    )
    assert res_ok["status"] == "COMPLETE"
    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute("SELECT ts, open FROM index_1m ORDER BY ts").fetchall() == [
            (ts0, 24000.0),
            (ts1, 24000.0),
        ]


def test_downloaded_coverage_normalizes_opt_type_dedupes_and_validates_band(tmp_path):
    from prism.data.downloader import downloaded_coverage, preview_history

    db_path = tmp_path / "cov.duckdb"
    # 2026-03-02 IST 09:15 = 1772423100
    ts0 = 1772423100
    with duckdb.connect(str(db_path)) as db:
        db.execute("CREATE TABLE index_1m (underlying VARCHAR, ts BIGINT, volume BIGINT)")
        db.execute("INSERT INTO index_1m VALUES ('NIFTY', ?, 10), ('NIFTY', ?, 10)", [ts0, ts0])
        db.execute("""
            CREATE TABLE opt_rolling_1m (
                underlying VARCHAR, ts BIGINT, expiry_flag VARCHAR, expiry_code INT,
                rel_strike INT, opt_type VARCHAR, volume BIGINT
            )
        """)
        db.execute(
            "INSERT INTO opt_rolling_1m VALUES "
            "('NIFTY', ?, 'week', 1, 0, 'CALL', 100), "
            "('NIFTY', ?, 'WEEK', 1, 0, 'ce', 100)",
            [ts0, ts0],
        )

    cov = downloaded_coverage(db_path, "2026-03-02", "2026-03-02", 0, research=True)
    spot_ex = next(e for e in cov["examples"] if e["series"] == ["spot"])
    ce_ex = next(e for e in cov["examples"] if e["series"] == ["WEEK", 0, "CE"])
    assert spot_ex["observed_minutes"] == 1
    assert ce_ex["observed_minutes"] == 1

    for bad_band in (-1, 11, True):
        with pytest.raises(ValueError, match="strike_band"):
            preview_history(db_path, "2026-03-02", "2026-03-02", bad_band)
        with pytest.raises(ValueError, match="strike_band"):
            downloaded_coverage(db_path, "2026-03-02", "2026-03-02", bad_band)


def test_dhan_manifest_validate_rejects_corrupted_bars():
    from prism.data import dhan_manifest

    ts0 = 1774410300  # 2026-03-25 09:15 IST
    valid_spot = {
        "timestamp": [ts0], "open": [24000.0], "high": [24010.0],
        "low": [23990.0], "close": [24005.0], "volume": [100], "open_interest": [0],
    }
    dhan_manifest.validate(valid_spot, False, expected_start="2026-03-25", expected_end="2026-03-26")

    # Exact integral float timestamps match Dhan v2 intraday responses.
    dhan_manifest.validate(valid_spot | {"timestamp": [float(ts0)]}, False, expected_start="2026-03-25", expected_end="2026-03-26")

    bad_cases = [
        valid_spot | {"low": [0.0]},
        valid_spot | {"high": [23995.0]},
        valid_spot | {"low": [24002.0]},
        valid_spot | {"volume": [-1]},
        valid_spot | {"open": [True]},
        valid_spot | {"timestamp": [ts0 + 1]},
        valid_spot | {"timestamp": [float(ts0) + 0.5]},
        valid_spot | {"timestamp": [True]},
        valid_spot | {"open_interest": [-5]},
    ]
    for bad in bad_cases:
        with pytest.raises(ValueError):
            dhan_manifest.validate(bad, False, expected_start="2026-03-25", expected_end="2026-03-26")

    with pytest.raises(ValueError, match="out-of-window"):
        dhan_manifest.validate(valid_spot, False, expected_start="2026-03-26", expected_end="2026-03-27")

    bad_opt = {
        "timestamp": [ts0], "open": [100.0], "high": [105.0], "low": [95.0], "close": [102.0],
        "volume": [10], "strike": [24000.0], "spot": [24000.0], "iv": [14.0], "oi": [500],
    }
    for key, val in [("strike", [0.0]), ("spot", [-1.0]), ("iv", [-0.1]), ("oi", [-1])]:
        with pytest.raises(ValueError):
            dhan_manifest.validate(bad_opt | {key: val}, True)


def test_download_history_handles_http200_error_and_out_of_window(tmp_path: Path) -> None:
    from prism.data.downloader import download_history

    # HTTP 200 embedded 805 throttle retries cleanly and succeeds when next attempt returns valid bars.
    db_path = tmp_path / "http200.duckdb"
    attempts = {"n": 0}

    def throttle_once(req: httpx.Request) -> httpx.Response:
        if "intraday" in str(req.url):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(200, json={"status": "failure", "errorCode": "805", "errorMessage": "rate limit"})
            return httpx.Response(200, json=_intraday_payload([1774410300]))
        body = json.loads(req.content)
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [1774410300]))

    res = download_history(
        _creds(), db_path, "2026-03-25", "2026-03-25", strike_band=0,
        transport=_mock_transport(throttle_once), check_market_hours=False,
        max_retries=1, min_spacing_s=0.0, pause_fn=lambda _: None,
    )
    assert res["status"] == "COMPLETE"
    assert res["retries_used"] == 1

    # Out-of-window bar fails closed without writing to index_1m or download_log.
    db_bad = tmp_path / "oow.duckdb"

    def wrong_day(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_intraday_payload([1773028500]))  # 2026-03-09, not 2026-03-25

    res_bad = download_history(
        _creds(), db_bad, "2026-03-25", "2026-03-25", strike_band=0,
        transport=_mock_transport(wrong_day), check_market_hours=False,
        max_retries=0, min_spacing_s=0.0, pause_fn=lambda _: None,
    )
    assert res_bad["status"] == "INCOMPLETE"
    assert "out-of-window" in (res_bad["stopped_reason"] or "")
    with duckdb.connect(str(db_bad), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM index_1m").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM download_log").fetchone()[0] == 0


def test_store_raw_duckdb_rejects_strike_and_cross_offset_conflicts(tmp_path: Path) -> None:
    from prism.data.downloader import OHLCConflictError

    db_path = tmp_path / "cross.duckdb"
    ts0 = 1774410300
    base = {
        "case": {
            "route": "rollingoption", "day": "2026-03-25", "end": "2026-03-26",
            "underlying": "NIFTY", "expiry": "WEEK", "code": 1, "offset": 0, "side": "CE",
        },
        "endpoint": "https://api.dhan.co/v2/charts/rollingoption",
        "params": {"req": 1},
        "row": _rolling_payload("CE", [ts0])["data"]["ce"],
    }
    store_raw_duckdb(db_path, [base])

    bad_strike_row = _rolling_payload("CE", [ts0])["data"]["ce"]
    bad_strike_row["strike"] = [24050.0]
    with pytest.raises(OHLCConflictError, match="Conflicting strike duplicate"):
        store_raw_duckdb(db_path, [base | {"params": {"req": 2}, "row": bad_strike_row}])

    bad_cross_row = _rolling_payload("CE", [ts0])["data"]["ce"]
    bad_cross_row["close"] = [199.0]
    cross_item = base | {
        "case": base["case"] | {"offset": 1},
        "params": {"req": 3},
        "row": bad_cross_row,
    }
    with pytest.raises(OHLCConflictError, match="cross-offset OHLC duplicate"):
        store_raw_duckdb(db_path, [cross_item])


def test_download_history_uses_inclusive_todate_and_rejects_next_day_leak(tmp_path: Path) -> None:
    from prism.data.downloader import _window_cases, download_history

    cases = _window_cases("2026-01-01", "2026-01-02", underlying="NIFTY", strike_band=0)
    intraday = [c for c in cases if c["route"] == "intraday"]
    rolling = [c for c in cases if c["route"] == "rollingoption"]
    assert intraday == [
        {"route": "intraday", "day": "2026-01-01", "end": "2026-01-02", "underlying": "NIFTY"}
    ]
    assert {c["end"] for c in rolling if c["day"] == "2026-01-01"} == {"2026-01-01"}
    assert {c["end"] for c in rolling if c["day"] == "2026-01-02"} == {"2026-01-02"}

    ts_jan01 = 1767239100  # 2026-01-01 09:15 IST
    ts_jan02 = 1767325500  # 2026-01-02 09:15 IST
    ts_jan05 = 1767584700  # 2026-01-05 09:15 IST
    seen_bodies: list[tuple[str, dict]] = []

    def handler_ok(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_bodies.append((str(req.url), body))
        if "intraday" in str(req.url):
            return httpx.Response(200, json=_intraday_payload([ts_jan01, ts_jan02]))
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        ts = ts_jan01 if body["fromDate"] == "2026-01-01" else ts_jan02
        return httpx.Response(200, json=_rolling_payload(side, [ts]))

    db_ok = tmp_path / "inclusive_ok.duckdb"
    res = download_history(
        _creds(), db_ok, "2026-01-01", "2026-01-02", strike_band=0,
        transport=_mock_transport(handler_ok), check_market_hours=False,
        max_retries=0, min_spacing_s=0.0, pause_fn=lambda _: None,
    )
    assert res["status"] == "COMPLETE"
    assert seen_bodies[0][1]["fromDate"] == "2026-01-01"
    assert seen_bodies[0][1]["toDate"] == "2026-01-02"
    assert all(b["fromDate"] == b["toDate"] for u, b in seen_bodies if "rollingoption" in u)

    def handler_rolling_leak(req: httpx.Request) -> httpx.Response:
        if "intraday" in str(req.url):
            return httpx.Response(200, json=_intraday_payload([ts_jan01, ts_jan02]))
        body = json.loads(req.content)
        side = "CE" if body["drvOptionType"] == "CALL" else "PE"
        return httpx.Response(200, json=_rolling_payload(side, [ts_jan01, ts_jan02]))

    db_leak = tmp_path / "rolling_leak.duckdb"
    res_leak = download_history(
        _creds(), db_leak, "2026-01-01", "2026-01-02", strike_band=0,
        transport=_mock_transport(handler_rolling_leak), check_market_hours=False,
        max_retries=0, min_spacing_s=0.0, pause_fn=lambda _: None,
    )
    assert res_leak["status"] == "INCOMPLETE"
    assert "out-of-window" in (res_leak["stopped_reason"] or "")

    def handler_intraday_leak(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_intraday_payload([ts_jan01, ts_jan05]))

    db_intra_leak = tmp_path / "intra_leak.duckdb"
    res_intra = download_history(
        _creds(), db_intra_leak, "2026-01-01", "2026-01-02", strike_band=0,
        transport=_mock_transport(handler_intraday_leak), check_market_hours=False,
        max_retries=0, min_spacing_s=0.0, pause_fn=lambda _: None,
    )
    assert res_intra["status"] == "INCOMPLETE"
    assert "out-of-window" in (res_intra["stopped_reason"] or "")
