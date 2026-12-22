"""Tests for shared pure strategy, session timing, contract lock, and config registry."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from prism.core.decisions import (
    IST,
    MAX_ENTRY_UNTIL,
    MAX_EXIT_AT,
    MAX_SQUARE_OFF_CUTOFF,
    DecisionRecord,
    ExitTrigger,
    LockedContract,
    SpotSignal,
    evaluate_exit_trigger,
    is_entry_window_open,
    ts_to_ist_date,
    ts_to_ist_time,
    validate_cutoffs,
)
from prism.core.registry import (
    CustomPythonStrategy,
    StrategyDefinition,
    load_strategy_registry,
    verify_causal_rule,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _bar_ts(hour: int, minute: int, day: str = "2026-03-09") -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hour, minute, tzinfo=IST).timestamp())


def test_cutoff_constants_and_validation() -> None:
    assert MAX_ENTRY_UNTIL == time(15, 0)
    assert MAX_EXIT_AT == time(15, 5)
    assert MAX_SQUARE_OFF_CUTOFF == time(15, 10)
    t_exit, t_cutoff = validate_cutoffs("15:05", "15:10")
    assert (t_exit, t_cutoff) == (time(15, 5), time(15, 10))
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:10", entry_until="15:01")
    with pytest.raises(ValueError):
        validate_cutoffs("15:00", "15:10", entry_until="15:00")
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:05", entry_until="14:55")
    with pytest.raises(ValueError):
        validate_cutoffs("15:06", "15:10")
    with pytest.raises(ValueError):
        validate_cutoffs("15:05", "15:11")


def test_locked_contract_identity_and_symbol_formatting() -> None:
    c = LockedContract(
        underlying="nifty",
        expiry=date(2026, 3, 10),
        strike=Decimal("25000"),
        opt_type="ce",
        lot_size=65,
        tick_size=Decimal("0.05"),
    )
    assert c.underlying == "NIFTY"
    assert c.opt_type == "CE"
    assert c.identity_tuple == ("NIFTY", "2026-03-10", Decimal("25000"), "CE")
    assert c.symbol == "NIFTY10MAR2625000CE"
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("25000"), "XX", 65)
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("0"), "CE", 65)
    with pytest.raises(ValueError):
        LockedContract("NIFTY", date(2026, 3, 10), Decimal("25000"), "CE", 0)


def test_evaluate_exit_trigger_stop_priority_and_next_open_time() -> None:
    sig_ce = SpotSignal(
        ts=_bar_ts(9, 30),
        direction=1,
        side="CE",
        strike=25000,
        decision_close=25020.0,
        stop_spot=24998.0,
        target_spot=25064.0,
    )
    # Both stop (low <= 24998) and target (close >= 25064) hit on same bar -> STOP wins!
    trig = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(9, 31),
        bar_high=25070.0,
        bar_low=24990.0,
        bar_close=25065.0,
        exit_at=time(15, 5),
    )
    assert isinstance(trig, ExitTrigger)
    assert trig.reason == "stop"
    assert trig.signal_bar_ts == _bar_ts(9, 31)
    assert trig.earliest_fill_ts == _bar_ts(9, 32)

    # Target only (close >= target, low > stop)
    trig_t = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(9, 31),
        bar_high=25070.0,
        bar_low=25010.0,
        bar_close=25064.0,
        exit_at=time(15, 5),
    )
    assert trig_t is not None and trig_t.reason == "target"

    # High touches target, close does NOT -> no target exit yet.
    assert (
        evaluate_exit_trigger(
            sig_ce,
            bar_ts=_bar_ts(9, 31),
            bar_high=25080.0,
            bar_low=25010.0,
            bar_close=25050.0,
            exit_at=time(15, 5),
        )
        is None
    )

    # Scheduled exit fires on 15:04 candle (closing at 15:05) for earliest fill 15:05 open.
    trig_sched = evaluate_exit_trigger(
        sig_ce,
        bar_ts=_bar_ts(15, 4),
        bar_high=25025.0,
        bar_low=25015.0,
        bar_close=25020.0,
        exit_at=time(15, 5),
    )
    assert trig_sched is not None
    assert trig_sched.reason == "scheduled"
    assert trig_sched.earliest_fill_ts == _bar_ts(15, 5)


def test_evaluate_exit_trigger_pe_uses_high_as_adverse() -> None:
    sig_pe = SpotSignal(
        ts=_bar_ts(9, 30),
        direction=-1,
        side="PE",
        strike=25000,
        decision_close=24980.0,
        stop_spot=25002.0,
        target_spot=24936.0,
    )
    trig = evaluate_exit_trigger(
        sig_pe,
        bar_ts=_bar_ts(9, 31),
        bar_high=25002.0,
        bar_low=24970.0,
        bar_close=24975.0,
        exit_at=time(15, 5),
    )
    assert trig is not None and trig.reason == "stop"


def test_entry_window_and_ist_helpers() -> None:
    assert ts_to_ist_date(_bar_ts(9, 15)) == "2026-03-09"
    assert ts_to_ist_time(_bar_ts(14, 59)) == time(14, 59)
    assert is_entry_window_open(_bar_ts(14, 59), time(15, 0)) is True
    assert is_entry_window_open(_bar_ts(15, 0), time(15, 0)) is False


def test_custom_python_strategy_and_causal_check() -> None:
    base = _bar_ts(9, 15)
    rows = [
        {"ts": base + i * 60, "open": 25000.0, "high": 25005.0, "low": 24995.0, "close": 25000.0 + i * 5.0, "volume": 100.0}
        for i in range(20)
    ]
    df = pd.DataFrame(rows)

    def causal_fn(bars: pd.DataFrame) -> list[SpotSignal]:
        out = []
        for idx, row in bars.iterrows():
            if float(row["close"]) >= 25050.0 and (idx == 0 or float(bars.iloc[idx - 1]["close"]) < 25050.0):
                c = float(row["close"])
                out.append(SpotSignal(int(row["ts"]), 1, "CE", 25050, c, c - 20.0, c + 40.0, "custom_level"))
        return out

    def leaky_fn(bars: pd.DataFrame) -> list[SpotSignal]:
        # Peeks at last close of full series!
        if float(bars["close"].iloc[-1]) > 25080.0:
            r = bars.iloc[0]
            return [SpotSignal(int(r["ts"]), 1, "CE", 25000, float(r["close"]), 24980.0, 25040.0, "leaky")]
        return []

    good = CustomPythonStrategy("custom_ok", "1.0", "NIFTY", "2026-03-10", causal_fn)
    bad = CustomPythonStrategy("custom_bad", "1.0", "NIFTY", "2026-03-10", leaky_fn)
    assert verify_causal_rule(good.evaluate_session, df) is True
    assert verify_causal_rule(bad.evaluate_session, df) is False


def test_load_strategy_registry_separates_routes_and_blocks_live(tmp_path: Path) -> None:
    cfg = load_strategy_registry(REPO_ROOT / "config" / "strategies.yaml")
    assert cfg.mode_expected == "sandbox"
    assert len(cfg.strategies) >= 2
    assert all(isinstance(s, StrategyDefinition) for s in cfg.strategies)
    assert all(s.live_enabled is False for s in cfg.strategies)
    assert "shadow" not in cfg.routes and "analyzer" in cfg.routes

    evil = tmp_path / "live.yaml"
    evil.write_text(
        """
mode_expected: live
account:
  capital: 50000
strategies:
  - id: orb_live
    version: "1.0"
    kind: orb
    underlying: NIFTY
    live_enabled: true
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="sandbox|live"):
        load_strategy_registry(evil)


def test_same_definition_same_signals(tmp_path: Path) -> None:
    from prism.backtest.portfolio import run_portfolio_backtest
    from prism.core.registry import build_strategy_instance, evaluate_definition
    from prism.data.contract_planner import generate_candidate_signals

    base = _bar_ts(9, 15)
    closes = [25000.0] * 10 + [25020.0 + i * 2.0 for i in range(20)]
    spot = pd.DataFrame(
        [
            {
                "ts": base + i * 60,
                "open": closes[i - 1] if i > 0 else closes[0],
                "high": max(closes[i - 1] if i > 0 else closes[0], c) + 2.0,
                "low": min(closes[i - 1] if i > 0 else closes[0], c) - 2.0,
                "close": c,
                "volume": 100.0,
            }
            for i, c in enumerate(closes)
        ]
    )
    opts = pd.DataFrame(
        [
            {
                "ts": int(r["ts"]),
                "underlying": "NIFTY",
                "expiry": "2026-03-10",
                "open": 100.0,
                "high": 102.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 50.0,
                "strike": float(k),
                "opt_type": "CE",
                "fill_source": "REAL",
                "estimated": False,
            }
            for _, r in spot.iterrows()
            for k in (25000, 25050, 25100)
        ]
    )

    cfg_path = tmp_path / "custom.yaml"
    cfg_path.write_text(
        """
mode_expected: sandbox
account:
  capital: 50000
execution:
  brokerage_per_order: 20
  slippage_ticks: 2
strategies:
  - id: orb_custom
    version: "2.0"
    kind: orb
    underlying: NIFTY
    parameters:
      range_minutes: 10
      rr: 1.5
    side_filter: CE
    strike_step: 50
    strike_offset: 1
    entry_until: "14:30"
    exit_at: "14:40"
    square_off_cutoff: "14:50"
    risk:
      max_daily_loss: 2500
      max_trades_per_day: 2
      option_sl_pct: 0.20
      option_target_pct: 0.40
      overall_sl_mtm: 2400
      fee_reserve: 100
      slippage_reserve: 0
  - id: ema_custom
    version: "2.0"
    kind: ema
    underlying: NIFTY
    parameters:
      fast: 3
      slow: 7
      rr: 2.5
      stop_pct: 0.003
    side_filter: CE
    strike_step: 50
    strike_offset: 1
    entry_until: "14:30"
    exit_at: "14:40"
    square_off_cutoff: "14:50"
    risk:
      max_daily_loss: 3000
      max_trades_per_day: 2
      option_sl_pct: 0.20
      option_target_pct: 0.40
      overall_sl_mtm: 2400
      fee_reserve: 100
      slippage_reserve: 0
""",
        encoding="utf-8",
    )
    cfg = load_strategy_registry(cfg_path)
    for defn in cfg.strategies:
        direct_sigs = evaluate_definition(defn, spot)
        bound = build_strategy_instance(defn, "2026-03-10", brokerage=20)
        assert bound.evaluate_session(spot) == direct_sigs

        planner_df = generate_candidate_signals(
            spot,
            strategies=[
                (
                    defn.id,
                    defn.kind,
                    {
                        **defn.parameters,
                        "side_filter": defn.side_filter,
                        "strike_offset": defn.strike_offset,
                    },
                )
            ],
            step=defn.strike_step,
            exit_at=defn.exit_at,
            square_off_cutoff=defn.square_off_cutoff,
            entry_until=defn.entry_until,
        )
        assert planner_df["decision_ts"].astype(int).tolist() == [int(s.ts) for s in direct_sigs]
        assert planner_df["strike"].astype(int).tolist() == [int(s.strike) for s in direct_sigs]
        for sig in direct_sigs:
            distance = abs(sig.decision_close - sig.stop_spot)
            assert sig.target_spot == pytest.approx(
                sig.decision_close + sig.direction * defn.parameters["rr"] * distance
            )
        assert planner_df["target_spot"].tolist() == [s.target_spot for s in direct_sigs]

        bt = run_portfolio_backtest(spot, opts, [bound], capital=50000.0, slippage_ticks=0)
        assert bt.data_quality["candidates"] == len(direct_sigs)

    # Reject unknown kind, duplicate id, invalid period, bad offset, live flag.
    bad_configs = [
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: x, kind: magic, underlying: NIFTY}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: dup, kind: orb, underlying: NIFTY}, {id: dup, kind: ema, underlying: NIFTY}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: e, kind: ema, underlying: NIFTY, parameters: {fast: 10, slow: 5}}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: o, kind: orb, underlying: NIFTY, strike_offset: 3}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: l, kind: orb, underlying: NIFTY, live_enabled: true}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: u, kind: orb, underlying: NIFTY, mystery_key: 1}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nroutes: {shadow: {orders_allowed: true}}\nstrategies: [{id: o, kind: orb, underlying: NIFTY}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nroutes: {analyzer: {mode_expected: live}}\nstrategies: [{id: o, kind: orb, underlying: NIFTY}]",
        "mode_expected: sandbox\naccount: {capital: 50000}\nstrategies: [{id: o, kind: orb, underlying: NIFTY, mode: live}]",
    ]
    for i, text in enumerate(bad_configs):
        p = tmp_path / f"bad_{i}.yaml"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            load_strategy_registry(p)


@pytest.mark.parametrize("kind", ["orb", "ema", "previous_day_breakout"])
def test_strategy_yaml_requires_explicit_spot_reward_multiple(tmp_path, kind):
    path = tmp_path / "missing_rr.yaml"
    path.write_text(
        f"mode_expected: sandbox\naccount: {{capital: 50000}}\nstrategies: [{{id: test, kind: {kind}, "
        "risk: {max_daily_loss: 5000, max_trades_per_day: 2, option_sl_pct: 0.20, "
        "option_target_pct: 0.40, overall_sl_mtm: 2400, fee_reserve: 100, slippage_reserve: 0}}]",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match=r"parameters\.rr"):
        load_strategy_registry(path)


def test_phase1_limits() -> None:
    from prism.core.registry import can_enter, optimization_parameters, to_rms_percent

    cfg = load_strategy_registry(REPO_ROOT / "config" / "strategies.yaml")
    orb = next(s for s in cfg.strategies if s.id == "orb_nifty_1m")

    # Defaults match Phase 1 spec.
    assert orb.option_sl_pct == Decimal("0.20")
    assert orb.option_target_pct == Decimal("0.40")
    assert orb.overall_sl_mtm == Decimal("2400")
    assert orb.max_trades_per_day == 2
    assert orb.max_daily_loss == 5000.0
    assert orb.fee_reserve == Decimal("100")
    assert orb.slippage_reserve == Decimal("0")

    # Budget check: need overall_sl_mtm + fee_reserve + slippage_reserve = 2500.
    assert can_enter(Decimal("0"), 0, orb) is True
    assert can_enter(Decimal("-2500"), 1, orb) is True
    # Plan example: at -3100, remaining 1900 < 2500 -> reject second run.
    assert can_enter(Decimal("-3100"), 1, orb) is False
    # Max two starts across CE and PE (including unresolved attempts counted in starts).
    assert can_enter(Decimal("0"), 2, orb) is False
    # Profits cannot expand original budget.
    high_reserve = StrategyDefinition(
        id="orb_hi",
        version="1.0",
        kind="orb",
        underlying="NIFTY",
        parameters={"range_minutes": 15, "rr": 2.0},
        overall_sl_mtm=Decimal("2400"),
        fee_reserve=Decimal("100"),
        slippage_reserve=Decimal("2600"),
        max_daily_loss=5000.0,
        max_trades_per_day=2,
    )
    assert can_enter(Decimal("10000"), 0, high_reserve) is False

    # Increasing slippage reserve reduces allowed entries.
    with_slip = StrategyDefinition(
        id="orb_slip",
        version="1.0",
        kind="orb",
        underlying="NIFTY",
        parameters={"range_minutes": 15, "rr": 2.0},
        overall_sl_mtm=Decimal("2400"),
        fee_reserve=Decimal("100"),
        slippage_reserve=Decimal("100"),
        max_daily_loss=5000.0,
        max_trades_per_day=2,
    )
    assert can_enter(Decimal("-2450"), 1, orb) is True
    assert can_enter(Decimal("-2450"), 1, with_slip) is False

    # Fraction-to-RMS-percentage conversion happens once at boundary.
    assert to_rms_percent(orb.option_sl_pct) == Decimal("20")
    assert to_rms_percent(orb.option_target_pct) == Decimal("40")

    # Inactive Spot reward multiple excluded from premium-only optimization params.
    assert "rr" not in optimization_parameters(orb, exit_mode="premium")
    assert "rr" in optimization_parameters(orb, exit_mode="spot")


def test_phase1_config(tmp_path: Path) -> None:
    from prism.core.registry import canonical_strategy_config, strategy_fingerprint

    base_risk = (
        "max_daily_loss: 5000\n"
        "      max_trades_per_day: 2\n"
        "      option_sl_pct: 0.20\n"
        "      option_target_pct: 0.40\n"
        "      overall_sl_mtm: 2400\n"
        "      fee_reserve: 100\n"
        "      slippage_reserve: 0\n"
    )

    def write_cfg(name: str, *, risk_block: str = base_risk, extra_strat: str = "", mode: str = "sandbox", lots: int = 1, offset: int = 0) -> Path:
        p = tmp_path / name
        p.write_text(
            f"mode_expected: {mode}\n"
            "account:\n  capital: 50000\n"
            "execution:\n  brokerage_per_order: 20\n  slippage_ticks: 2\n"
            "strategies:\n"
            "  - id: orb_p1\n"
            "    version: '1.0'\n"
            "    kind: orb\n"
            "    underlying: NIFTY\n"
            f"    lots: {lots}\n"
            f"    strike_offset: {offset}\n"
            "    parameters:\n      range_minutes: 15\n      rr: 2.0\n"
            f"{extra_strat}"
            + (f"    risk:\n      {risk_block}" if risk_block else ""),
            encoding="utf-8",
        )
        return p

    ok_cfg = load_strategy_registry(write_cfg("ok.yaml"))
    ok_strat = ok_cfg.strategies[0]
    res_cfg = load_strategy_registry(
        write_cfg("res150.yaml", risk_block=base_risk.replace("slippage_reserve: 0", "slippage_reserve: 150"))
    )
    assert strategy_fingerprint(ok_strat, ok_cfg.execution) != strategy_fingerprint(
        res_cfg.strategies[0], res_cfg.execution
    )
    assert "slippage_reserve" in canonical_strategy_config(ok_strat, ok_cfg.execution)
    assert "option_sl_pct" in canonical_strategy_config(ok_strat, ok_cfg.execution)

    # Reject: 3 starts, offsets outside +-2, missing risk values, invalid pct, multiple lots, live mode.
    bad_cases = [
        ("three_starts.yaml", dict(risk_block=base_risk.replace("max_trades_per_day: 2", "max_trades_per_day: 3"))),
        ("offset_pos3.yaml", dict(offset=3)),
        ("offset_neg3.yaml", dict(offset=-3)),
        ("missing_risk_block.yaml", dict(risk_block="")),
        ("missing_sl_pct.yaml", dict(risk_block=base_risk.replace("      option_sl_pct: 0.20\n", ""))),
        ("missing_fee_res.yaml", dict(risk_block=base_risk.replace("      fee_reserve: 100\n", ""))),
        ("missing_slip_res.yaml", dict(risk_block=base_risk.replace("      slippage_reserve: 0\n", ""))),
        ("missing_overall.yaml", dict(risk_block=base_risk.replace("      overall_sl_mtm: 2400\n", ""))),
        ("bad_sl_zero.yaml", dict(risk_block=base_risk.replace("option_sl_pct: 0.20", "option_sl_pct: 0"))),
        ("bad_sl_one.yaml", dict(risk_block=base_risk.replace("option_sl_pct: 0.20", "option_sl_pct: 1.0"))),
        ("bad_tgt_neg.yaml", dict(risk_block=base_risk.replace("option_target_pct: 0.40", "option_target_pct: -0.1"))),
        ("bad_tgt_bool.yaml", dict(risk_block=base_risk.replace("option_target_pct: 0.40", "option_target_pct: true"))),
        ("multi_lots.yaml", dict(lots=2)),
        ("live_root.yaml", dict(mode="live")),
        ("live_flag.yaml", dict(extra_strat="    live_enabled: true\n")),
    ]
    for fname, kwargs in bad_cases:
        with pytest.raises(ValueError):
            load_strategy_registry(write_cfg(fname, **kwargs))
