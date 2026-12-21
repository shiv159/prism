"""Tests for the gated 7-slot March 2026 Dhan preflight runner and expiry registry template."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path

import duckdb
import httpx
import pytest

from prism.credentials import DhanCreds
from prism.data.contract_planner import ExpiryVerification
from prism.data.preflight import (
    MAX_PREFLIGHT_REQUESTS,
    build_preflight_plan,
    run_preflight,
    write_expiry_registry_template,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _day_minutes(day_str: str) -> list[int]:
    y, m, d = map(int, day_str.split("-"))
    base = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
    return [base + i * 60 for i in range(375)]


def _mock_375_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content.decode("utf-8"))
    day = body["fromDate"]
    ts = _day_minutes(day)
    n = len(ts)
    if str(request.url).endswith("/rollingoption"):
        return httpx.Response(
            200,
            json={
                "data": {
                    "ce": {
                        "open": [110.0] * n,
                        "high": [112.0] * n,
                        "low": [108.0] * n,
                        "close": [111.0] * n,
                        "volume": [100.0] * n,
                        "timestamp": ts,
                        "strike": [25000.0] * n,
                        "spot": [25005.0] * n,
                        "iv": [14.0] * n,
                        "oi": [1000.0] * n,
                    },
                    "pe": None,
                }
            },
        )
    return httpx.Response(
        200,
        json={
            "open": [25000.0] * n,
            "high": [25010.0] * n,
            "low": [24990.0] * n,
            "close": [25005.0] * n,
            "volume": [500.0] * n,
            "timestamp": ts,
        },
    )


def test_preflight_plan_blocks_slots_3_to_6_without_evidence_and_omits_clock() -> None:
    plan = build_preflight_plan()
    assert len(plan) == 7
    assert MAX_PREFLIGHT_REQUESTS == 7
    # Order 1: equal dates on 2026-03-09 (both runnable once authorized).
    assert plan[0]["status"] == "READY" and plan[0]["day"] == "2026-03-09" and plan[0]["end"] == "2026-03-09"
    assert plan[1]["status"] == "READY" and plan[1]["day"] == "2026-03-09" and plan[1]["end"] == "2026-03-09"
    # Order 2: 2026-03-02 and 2026-03-30 BLOCKED without dated NSE evidence!
    for slot in plan[2:6]:
        assert slot["status"] == "BLOCKED"
        assert "dated_evidence" in slot["blocked_reason"]
    # Order 3: NFO clock OMITTED without resolved security ID!
    assert plan[6]["status"] == "OMITTED"


def test_preflight_plan_unlocks_disambiguation_with_verified_evidence() -> None:
    evidence = [
        ExpiryVerification("2026-03-02", "NIFTY", "WEEK", 1, "2026-03-02", "VERIFIED", "nse_bhavcopy", "bc-20260302"),
        ExpiryVerification("2026-03-30", "NIFTY", "WEEK", 1, "2026-03-30", "VERIFIED", "nse_bhavcopy", "bc-20260330"),
    ]
    plan = build_preflight_plan(dated_evidence=evidence)
    assert all(slot["status"] == "READY" for slot in plan[2:6])
    assert plan[6]["status"] == "OMITTED"


def test_preflight_enforces_market_hours_no_override_and_zero_retries(tmp_path: Path) -> None:
    plan = build_preflight_plan()
    creds = DhanCreds(client_id="MOCK_CLIENT_ID", access_token="MOCK_SECRET_TOKEN")
    market_open_ist = datetime(2026, 3, 9, 10, 0, tzinfo=IST)  # Monday 10:00 IST
    with pytest.raises(RuntimeError, match="market hours"):
        run_preflight(
            creds,
            plan,
            tmp_path / "mh",
            transport=httpx.MockTransport(_mock_375_handler),
            now_ist=market_open_ist,
            allow_live=False,
        )

    # Timeout on slot 1 counts the attempt, does ZERO retries, and stops immediately!
    calls = {"n": 0}

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("simulated timeout")

    after_hours = datetime(2026, 3, 9, 17, 0, tzinfo=IST)
    res = run_preflight(
        creds,
        plan,
        tmp_path / "timeout",
        transport=httpx.MockTransport(timeout_handler),
        now_ist=after_hours,
        allow_live=False,
    )
    assert calls["n"] == 1
    assert res["status"] == "FAIL"
    assert res["attempted"] == 1
    ledger_text = (tmp_path / "timeout" / "preflight-ledger.jsonl").read_text(encoding="utf-8")
    assert "MOCK_SECRET_TOKEN" not in ledger_text
    assert "MOCK_CLIENT_ID" not in ledger_text


def test_preflight_validates_375_bars_skips_blocked_and_compares_cache_readonly(tmp_path: Path) -> None:
    # Build tiny temp DuckDB cache with 2 overlapping March 9 Spot rows.
    db_path = tmp_path / "market.duckdb"
    ts_0 = _day_minutes("2026-03-09")[0]
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m (underlying VARCHAR, ts BIGINT, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE)")
        con.execute("INSERT INTO index_1m VALUES ('NIFTY', ?, 25000.0, 25010.0, 24990.0, 25005.0, 500.0)", [ts_0])
        con.execute(
            "CREATE TABLE opt_rolling_1m (underlying VARCHAR, expiry_flag VARCHAR, expiry_code INT, rel_strike INT, opt_type VARCHAR, ts BIGINT, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, strike DOUBLE, spot DOUBLE, iv DOUBLE, oi DOUBLE)"
        )
        con.execute(
            "INSERT INTO opt_rolling_1m VALUES ('NIFTY', 'WEEK', 1, 0, 'CE', ?, 110.0, 112.0, 108.0, 111.0, 100.0, 25000.0, 25005.0, 14.0, 1000.0)",
            [ts_0],
        )

    plan = build_preflight_plan()
    creds = DhanCreds(client_id="MOCK_C", access_token="MOCK_T")
    after_hours = datetime(2026, 3, 9, 17, 0, tzinfo=IST)
    res = run_preflight(
        creds,
        plan,
        tmp_path / "ok",
        transport=httpx.MockTransport(_mock_375_handler),
        now_ist=after_hours,
        cache_db=db_path,
        allow_live=False,
    )
    assert res["status"] == "PASS"
    assert res["attempted"] == 2
    assert res["skipped_blocked"] == 4
    assert res["skipped_omitted"] == 1
    assert res["cache_comparison"]["spot_overlap_matched"] == 1
    assert res["cache_comparison"]["option_overlap_matched"] == 1

    # Write expiry registry template CSV with UNVERIFIED status (never guesses expiries!).
    tpl_path = tmp_path / "expiry-template.csv"
    write_expiry_registry_template(tpl_path, [date(2026, 3, 2), date(2026, 3, 9), date(2026, 3, 30)])
    rows = tpl_path.read_text(encoding="utf-8").splitlines()
    assert rows[0].startswith("session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status")
    assert all("UNVERIFIED" in r for r in rows[1:])


def test_cache_mismatch_and_reused_ledger_fail_closed(tmp_path, monkeypatch):
    from prism.data import preflight
    monkeypatch.setattr(preflight, "_compare_march9_cache", lambda *_: {
        "spot_overlap_rows": 375, "spot_overlap_matched": 0,
        "option_overlap_rows": 375, "option_overlap_matched": 375,
    })
    def run():
        return run_preflight(DhanCreds(client_id="test", access_token="test"),
                             build_preflight_plan(), tmp_path,
                             transport=httpx.MockTransport(_mock_375_handler),
                             now_ist=datetime(2026, 3, 9, 17, tzinfo=IST),
                             cache_db=tmp_path / "mock.db")
    assert run()["status"] == "FAIL"
    with pytest.raises(ValueError, match="ledger already used"):
        run()
