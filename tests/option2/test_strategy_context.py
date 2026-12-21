"""Tests for StrategyContext, DataRequirements, 5m bars, prior-session rules, and prefix stability."""

from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

from prism.core.context import (
    REGULAR_SESSION_BARS,
    StrategyContext,
    build_derived_5m_bars,
    build_session_context,
    canonical_strategy_config,
    compute_decision_id,
    strategy_fingerprint,
)
from prism.core.decisions import IST
from prism.core.registry import (
    StrategyDefinition,
    evaluate_context,
    evaluate_definition,
    resolve_rule,
    verify_causal_context_rule,
)


def _session_bars(day: str, count: int = 375, *, base_price: float = 25000.0, high_bump: float = 2.0, low_drop: float = 2.0) -> pd.DataFrame:
    y, m, d = map(int, day.split("-"))
    start = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
    rows = []
    for i in range(count):
        rows.append(
            {
                "ts": start + i * 60,
                "open": base_price,
                "high": base_price + high_bump,
                "low": base_price - low_drop,
                "close": base_price,
                "volume": 100.0,
            }
        )
    return pd.DataFrame(rows)


def _prev_day_defn(side_filter: str = "BOTH") -> StrategyDefinition:
    return StrategyDefinition(
        id="prev_day_test",
        version="1.0",
        kind="previous_day_breakout",
        underlying="NIFTY",
        parameters={"rr": 2.0},
        side_filter=side_filter,  # type: ignore[arg-type]
    )


def test_previous_session_skips_holiday() -> None:
    # Friday 2026-03-06 is full prior trading session; Sat/Sun/Mon-holiday skipped -> Tuesday 2026-03-10.
    fri = _session_bars("2026-03-06", REGULAR_SESSION_BARS, base_price=25000.0, high_bump=10.0, low_drop=10.0)
    tue = _session_bars("2026-03-10", 10, base_price=25005.0, high_bump=2.0, low_drop=2.0)
    # Bar 2 closes exactly on prior high (25010) -> no signal; bar 3 closes strictly above (25015) -> CE!
    tue.loc[2, ["high", "close"]] = [25010.0, 25010.0]
    tue.loc[3, ["low", "high", "close"]] = [25008.0, 25016.0, 25015.0]
    combined = pd.concat([fri, tue], ignore_index=True)
    as_of = int(tue["ts"].iloc[-1]) + 60
    ctx = build_session_context(combined, "2026-03-10", as_of_ts=as_of, prior_trading_sessions=1)
    assert [d for d, _ in ctx.prior_sessions] == ["2026-03-06"]

    res = evaluate_context(_prev_day_defn(), ctx)
    assert res.ready is True
    assert len(res.signals) == 1
    sig = res.signals[0]
    assert sig.ts == int(tue["ts"].iloc[3])
    assert sig.side == "CE"
    assert sig.stop_spot == pytest.approx(25008.0)
    assert sig.target_spot == pytest.approx(25015.0 + 2.0 * (25015.0 - 25008.0))


def test_missing_history_is_not_zero_signals() -> None:
    tue = _session_bars("2026-03-10", 10, base_price=25005.0)
    defn = _prev_day_defn()
    # Legacy single-session adapter refuses prior-history rule.
    with pytest.raises(ValueError, match="prior trading session"):
        evaluate_definition(defn, tue)

    # Empty prior session -> ready=False, history_incomplete (distinct from ready empty list).
    ctx_missing = build_session_context(tue, "2026-03-10", as_of_ts=int(tue["ts"].iloc[-1]) + 60, prior_trading_sessions=1)
    res_missing = evaluate_context(defn, ctx_missing)
    assert res_missing.ready is False
    assert res_missing.reason == "history_incomplete"
    assert res_missing.signals == ()

    # Truncated prior session (374 bars) -> history_incomplete.
    fri_short = _session_bars("2026-03-06", REGULAR_SESSION_BARS - 1)
    ctx_short = build_session_context(
        pd.concat([fri_short, tue], ignore_index=True),
        "2026-03-10",
        as_of_ts=int(tue["ts"].iloc[-1]) + 60,
        prior_trading_sessions=1,
    )
    res_short = evaluate_context(defn, ctx_short)
    assert res_short.ready is False
    assert res_short.reason == "history_incomplete"


def test_prefix_and_five_minute_close() -> None:
    s = _session_bars("2026-03-09", 25, base_price=25000.0)
    # 09:30-09:34 are indices 15..19. First exists at 09:35 (index 19 close = index 20 open).
    t_0934_close = int(s["ts"].iloc[19]) + 60
    t_0933_close = int(s["ts"].iloc[18]) + 60
    bars_at_0934 = build_derived_5m_bars(s.iloc[:19], as_of_ts=t_0933_close)
    bars_at_0935 = build_derived_5m_bars(s.iloc[:20], as_of_ts=t_0934_close)
    assert len(bars_at_0934) == 3  # 09:15, 09:20, 09:25
    assert len(bars_at_0935) == 4  # adds 09:30-09:34
    assert int(bars_at_0935["ts"].iloc[-1]) == int(s["ts"].iloc[15])

    # Drop one minute in 09:30-09:34 -> that 5m group must NOT exist.
    gapped = s.drop(index=17).reset_index(drop=True)
    bars_gapped = build_derived_5m_bars(gapped, as_of_ts=int(s["ts"].iloc[24]) + 60)
    assert int(s["ts"].iloc[15]) not in set(bars_gapped["ts"].astype(int).tolist())

    # Future bar in StrategyContext rejected immediately.
    with pytest.raises(ValueError, match="future bar"):
        StrategyContext(session_date="2026-03-09", as_of_ts=t_0933_close, session_spot=s.iloc[:20])


def test_orb_and_ema_prefix_stability_boundary_and_warmup() -> None:
    s = _session_bars("2026-03-09", 40, base_price=25000.0, high_bump=10.0, low_drop=10.0)
    # Exact boundary equality (25010) produces NO ORB breakout.
    s.loc[15, ["high", "close"]] = [25010.0, 25010.0]
    # Strict breakout at 16 -> CE, then reversal at 28 -> PE.
    s.loc[16:22, ["high", "close"]] = [25022.0, 25020.0]
    s.loc[23:35, ["low", "close"]] = [24975.0, 24980.0]

    orb_def = StrategyDefinition(id="orb1", version="1.0", kind="orb", underlying="NIFTY", parameters={"range_minutes": 15, "rr": 2.0})
    ema_def = StrategyDefinition(id="ema1", version="1.0", kind="ema", underlying="NIFTY", parameters={"fast": 5, "slow": 15, "rr": 2.0, "stop_pct": 0.002})

    # Incomplete opening range -> warming_up (not ready).
    warm_ctx = build_session_context(s.iloc[:10], "2026-03-09", as_of_ts=int(s["ts"].iloc[9]) + 60)
    assert evaluate_context(orb_def, warm_ctx).ready is False
    assert evaluate_context(orb_def, warm_ctx).reason == "warming_up"

    # Gap inside opening range (drop bar 5) -> history_incomplete (not ready).
    gap_or = s.drop(index=5).reset_index(drop=True)
    gap_ctx = build_session_context(gap_or, "2026-03-09", as_of_ts=int(gap_or["ts"].iloc[-1]) + 60)
    gap_res = evaluate_context(orb_def, gap_ctx)
    assert gap_res.ready is False
    assert gap_res.reason == "history_incomplete"

    assert verify_causal_context_rule(orb_def, s) is True
    assert verify_causal_context_rule(ema_def, s) is True

    # Mutating future candles cannot alter earlier signals.
    s_mut = s.copy()
    s_mut.loc[30:, ["high", "low", "close"]] = [26000.0, 24000.0, 25500.0]
    cutoff = int(s["ts"].iloc[20])
    ctx_a = build_session_context(s, "2026-03-09", as_of_ts=cutoff + 60)
    ctx_b = build_session_context(s_mut, "2026-03-09", as_of_ts=cutoff + 60)
    assert evaluate_context(orb_def, ctx_a).signals == evaluate_context(orb_def, ctx_b).signals
    assert evaluate_context(ema_def, ctx_a).signals == evaluate_context(ema_def, ctx_b).signals

    # Canonical fingerprint and decision ID are stable and exclude secrets.
    fp1 = strategy_fingerprint(orb_def, {"brokerage_per_order": 20, "slippage_ticks": 2, "api_key": "secret1"})
    fp2 = strategy_fingerprint(orb_def, {"slippage_ticks": 2, "brokerage_per_order": 20, "api_key": "secret2"})
    assert fp1 == fp2
    assert "secret1" not in canonical_strategy_config(orb_def, {"api_key": "secret1"})
    d1 = compute_decision_id(session_date="2026-03-09", strategy_id="orb1", strategy_version="1.0", config_fingerprint=fp1, underlying="NIFTY", bar_ts=cutoff, direction=1)
    d2 = compute_decision_id(session_date="2026-03-09", strategy_id="orb1", strategy_version="1.0", config_fingerprint=fp1, underlying="NIFTY", bar_ts=cutoff, direction=-1)
    assert d1 != d2
    assert resolve_rule(orb_def).requirements.prior_trading_sessions == 0
    assert resolve_rule(_prev_day_defn()).requirements.prior_trading_sessions == 1
