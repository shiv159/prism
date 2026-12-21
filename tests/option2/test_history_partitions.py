"""Tests for monthly partitioned replay continuity, five-year bounded reads, and resume guards."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

import pandas as pd
import pytest

from prism.backtest.portfolio import (
    OrbStrategy,
    run_partitioned_backtest,
    run_portfolio_backtest,
)

IST = timezone(timedelta(hours=5, minutes=30))


def _session(day_str: str, closes: list[float]) -> pd.DataFrame:
    y, m, d = map(int, day_str.split("-"))
    base = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
    rows = []
    prev = closes[0]
    for i, c in enumerate(closes):
        rows.append(
            {
                "ts": base + i * 60,
                "open": prev,
                "high": max(prev, c) + 2.0,
                "low": min(prev, c) - 2.0,
                "close": c,
                "volume": 100.0,
            }
        )
        prev = c
    return pd.DataFrame(rows)


def _opts(spot_df: pd.DataFrame, strike: float, side: str, *, expiry: str, price: float = 100.0) -> pd.DataFrame:
    rows = []
    for i, (_, row) in enumerate(spot_df.iterrows()):
        p = price + (i % 15) * 0.5
        rows.append(
            {
                "ts": int(row["ts"]),
                "underlying": "NIFTY",
                "expiry": expiry,
                "open": p,
                "high": p + 2.0,
                "low": max(0.05, p - 2.0),
                "close": p,
                "volume": 50.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "REAL",
                "estimated": False,
            }
        )
    return pd.DataFrame(rows)


def test_partitioned_equals_continuous(tmp_path: Path) -> None:
    # Across year boundary (Dec 2025 -> Jan 2026) with holiday gap.
    d1 = _session("2025-12-30", [25000.0] * 15 + [25020.0 + i for i in range(10)])
    d2 = _session("2026-01-02", [25000.0] * 15 + [25020.0 + i for i in range(10)])
    spot = pd.concat([d1, d2], ignore_index=True)
    opts = pd.concat(
        [
            _opts(d1, 25000.0, "CE", expiry="2026-01-29", price=100.0),
            _opts(d2, 25000.0, "CE", expiry="2026-01-29", price=105.0),
        ],
        ignore_index=True,
    )
    strat = OrbStrategy("orb_part", "NIFTY", "2026-01-29", exit_at="09:39")

    continuous = run_portfolio_backtest(spot, opts, [strat], capital=50000.0, slippage_ticks=2)
    cp_path = str(tmp_path / "checkpoint.json")
    partitioned = run_partitioned_backtest(
        spot,
        opts,
        [strat],
        capital=50000.0,
        slippage_ticks=2,
        snapshot_fingerprint="snap-v1",
        checkpoint_path=cp_path,
    )

    assert partitioned.sessions_processed == continuous.sessions_processed == 2
    assert partitioned.closing_wealth == pytest.approx(continuous.closing_wealth, abs=0.01)
    assert partitioned.net_pnl == pytest.approx(continuous.net_pnl, abs=0.01)
    assert len(partitioned.all_trades) == len(continuous.all_trades) == 2
    assert [t["net_pnl"] for t in partitioned.all_trades] == [t["net_pnl"] for t in continuous.all_trades]
    assert partitioned.daily_reconciliation == continuous.daily_reconciliation
    assert partitioned.equity_curve == continuous.equity_curve


def test_five_year_bounded_reads() -> None:
    # Synthetic 5-year span (60 monthly partitions, 1 session/month) to verify bounded processing capacity.
    spot_parts = []
    opt_parts = []
    closes = [25000.0] * 15 + [25020.0] * 10
    for idx in range(60):
        year = 2021 + (idx // 12)
        month = (idx % 12) + 1
        day_str = f"{year:04d}-{month:02d}-10"
        s = _session(day_str, closes)
        spot_parts.append(s)
        opt_parts.append(_opts(s, 25000.0, "CE", expiry="2026-12-31", price=100.0))
    spot = pd.concat(spot_parts, ignore_index=True)
    opts = pd.concat(opt_parts, ignore_index=True)
    strat = OrbStrategy("orb_5y", "NIFTY", "2026-12-31", exit_at="09:39")

    t0 = time.monotonic()
    res = run_partitioned_backtest(spot, opts, [strat], capital=50000.0, slippage_ticks=2)
    elapsed = time.monotonic() - t0
    assert res.sessions_processed == 60
    assert len(res.all_trades) == 60
    assert len(res.daily_reconciliation) == 60
    assert elapsed < 30.0


def test_resume_rejects_changed_snapshot(tmp_path: Path) -> None:
    d1 = _session("2026-03-09", [25000.0] * 15 + [25020.0] * 10)
    opts = _opts(d1, 25000.0, "CE", expiry="2026-03-10", price=100.0)
    strat = OrbStrategy("orb_cp", "NIFTY", "2026-03-10", exit_at="09:39")
    cp_path = str(tmp_path / "cp.json")

    run_partitioned_backtest(
        d1, opts, [strat], capital=50000.0, snapshot_fingerprint="fp-original", checkpoint_path=cp_path
    )
    with pytest.raises(ValueError, match="snapshot_fingerprint mismatch"):
        run_partitioned_backtest(
            d1, opts, [strat], capital=50000.0, snapshot_fingerprint="fp-changed", checkpoint_path=cp_path
        )
