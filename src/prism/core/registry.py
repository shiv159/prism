"""Strategy registry, separated config loader, and custom Python strategy interface."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
import json
from hashlib import sha256
from decimal import Decimal, InvalidOperation
import math
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import yaml

from prism.core.context import (
    DataRequirements,
    EvaluationResult,
    StrategyContext,
    _is_contiguous_from_open,
    canonical_strategy_config,
    evaluate_previous_day_breakout,
    strategy_fingerprint,
)
from prism.core.decisions import SpotSignal, ts_to_ist_date, validate_cutoffs
from prism.core.ema import evaluate_ema_crossover
from prism.core.orb import evaluate_orb

ALLOWED_STRIKE_OFFSETS = frozenset({-2, -1, 0, 1, 2})
PHASE1_MAX_TRADES_PER_DAY = 2
PHASE1_LOTS = 1
_REQUIRED_RISK_KEYS = frozenset(
    {
        "max_daily_loss",
        "max_trades_per_day",
        "option_sl_pct",
        "option_target_pct",
        "overall_sl_mtm",
        "fee_reserve",
        "slippage_reserve",
    }
)
_ALLOWED_ROOT_KEYS = frozenset({"mode_expected", "account", "execution", "routes", "strategies"})
_ALLOWED_STRATEGY_KEYS = frozenset(
    {
        "id",
        "version",
        "kind",
        "mode",
        "live_enabled",
        "underlying",
        "exchange",
        "interval",
        "product",
        "parameters",
        "side_filter",
        "strike_step",
        "strike_offset",
        "expiry_policy",
        "lots",
        "lot_size",
        "entry_until",
        "exit_at",
        "square_off_cutoff",
        "risk",
        "max_daily_loss",
        "max_trades_per_day",
    }
)


@dataclass(frozen=True)
class _RuleSpec:
    kind: str
    allowed_params: frozenset[str]
    validate_params: Callable[[dict[str, Any]], dict[str, Any]]
    requirements: Callable[[dict[str, Any]], DataRequirements]
    evaluate: Callable[["StrategyDefinition", StrategyContext, dict[str, Any], range | None], EvaluationResult]


def _check_positive_int(params: dict[str, Any], key: str, default: int) -> int:
    val = params.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int) or val < 1:
        raise ValueError(f"Parameter {key!r} must be a positive int, got {val!r}")
    return val


def _check_positive_finite(params: dict[str, Any], key: str, default: float) -> float:
    val = params.get(key, default)
    if isinstance(val, bool):
        raise ValueError(f"Parameter {key!r} must be finite and > 0, got {val!r}")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Parameter {key!r} must be finite and > 0, got {val!r}") from exc
    if not math.isfinite(num) or num <= 0.0:
        raise ValueError(f"Parameter {key!r} must be finite and > 0, got {val!r}")
    return num


def _validate_orb_params(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "range_minutes": _check_positive_int(raw, "range_minutes", 15),
        "rr": _check_positive_finite(raw, "rr", 2.0),
    }


def _validate_ema_params(raw: dict[str, Any]) -> dict[str, Any]:
    fast = _check_positive_int(raw, "fast", 5)
    slow = _check_positive_int(raw, "slow", 15)
    if slow <= fast:
        raise ValueError(f"Require 1 <= fast < slow, got fast={fast}, slow={slow}")
    return {
        "fast": fast,
        "slow": slow,
        "rr": _check_positive_finite(raw, "rr", 2.0),
        "stop_pct": _check_positive_finite(raw, "stop_pct", 0.002),
    }


def _validate_prev_day_params(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "rr": _check_positive_finite(raw, "rr", 2.0),
    }


def _eval_orb_ctx(
    defn: "StrategyDefinition", ctx: StrategyContext, params: dict[str, Any], session_grid: range | None
) -> EvaluationResult:
    if ctx.session_spot.empty:
        return EvaluationResult(signals=(), ready=False, reason="warming_up")
    range_minutes = int(params["range_minutes"])
    if len(ctx.session_spot) < range_minutes:
        return EvaluationResult(signals=(), ready=False, reason="warming_up")
    if not _is_contiguous_from_open(ctx.session_spot, range_minutes):
        return EvaluationResult(signals=(), ready=False, reason="history_incomplete")
    sigs = evaluate_orb(
        ctx.session_spot,
        range_minutes=range_minutes,
        rr=float(params["rr"]),
        exit_at=defn.exit_at,
        square_off_cutoff=defn.square_off_cutoff,
        session_grid=session_grid,
        latch=None,
        step=ctx.strike_step,
        strike_offset=defn.strike_offset,
        side_filter=defn.side_filter,
    )
    return EvaluationResult(signals=tuple(sigs), ready=True, reason="ok")


def _eval_ema_ctx(
    defn: "StrategyDefinition", ctx: StrategyContext, params: dict[str, Any], session_grid: range | None
) -> EvaluationResult:
    slow = int(params["slow"])
    if len(ctx.session_spot) <= slow:
        return EvaluationResult(signals=(), ready=False, reason="warming_up")
    sigs = evaluate_ema_crossover(
        ctx.session_spot,
        fast=int(params["fast"]),
        slow=slow,
        rr=float(params["rr"]),
        stop_pct=float(params["stop_pct"]),
        exit_at=defn.exit_at,
        square_off_cutoff=defn.square_off_cutoff,
        session_grid=session_grid,
        step=ctx.strike_step,
        strike_offset=defn.strike_offset,
        side_filter=defn.side_filter,
    )
    return EvaluationResult(signals=tuple(sigs), ready=True, reason="ok")


def _eval_prev_day_ctx(
    defn: "StrategyDefinition", ctx: StrategyContext, params: dict[str, Any], session_grid: range | None
) -> EvaluationResult:
    return evaluate_previous_day_breakout(
        ctx,
        rr=float(params["rr"]),
        exit_at=defn.exit_at,
        square_off_cutoff=defn.square_off_cutoff,
        session_grid=session_grid,
        side_filter=defn.side_filter,
        strike_offset=defn.strike_offset,
    )


_RULE_REGISTRY: dict[str, _RuleSpec] = {
    "orb": _RuleSpec(
        kind="orb",
        allowed_params=frozenset({"range_minutes", "rr"}),
        validate_params=_validate_orb_params,
        requirements=lambda p: DataRequirements(
            prior_trading_sessions=0,
            min_completed_bars=int(p["range_minutes"]) + 1,
            interval="1m",
            indicator_init="opening_range",
            reset_policy="daily",
        ),
        evaluate=_eval_orb_ctx,
    ),
    "ema": _RuleSpec(
        kind="ema",
        allowed_params=frozenset({"fast", "slow", "rr", "stop_pct"}),
        validate_params=_validate_ema_params,
        requirements=lambda p: DataRequirements(
            prior_trading_sessions=0,
            min_completed_bars=int(p["slow"]) + 1,
            interval="1m",
            indicator_init="current_session_ema",
            reset_policy="daily",
        ),
        evaluate=_eval_ema_ctx,
    ),
    "previous_day_breakout": _RuleSpec(
        kind="previous_day_breakout",
        allowed_params=frozenset({"rr"}),
        validate_params=_validate_prev_day_params,
        requirements=lambda _p: DataRequirements(
            prior_trading_sessions=1,
            min_completed_bars=2,
            interval="1m",
            indicator_init="prior_session_extremes",
            reset_policy="daily",
            require_full_prior_session=True,
        ),
        evaluate=_eval_prev_day_ctx,
    ),
}


def registered_rule_kinds() -> frozenset[str]:
    """Return immutable set of trusted registered rule kinds."""
    return frozenset(_RULE_REGISTRY.keys())


@dataclass(frozen=True)
class CustomPythonStrategy:
    """Adapter wrapping a pure causal Python rule function."""

    name: str
    version: str
    underlying: str
    expiry: str
    rule_fn: Callable[[pd.DataFrame], list[SpotSignal]]
    lots: int = 1
    lot_size: int = 65
    entry_until: str = "15:00"
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    step: int = 50
    strike_offset: int = 0
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH"

    def evaluate_session(self, session_spot: pd.DataFrame) -> list[SpotSignal]:
        return list(self.rule_fn(session_spot))


def verify_causal_rule(
    rule_fn: Callable[[pd.DataFrame], list[SpotSignal]],
    session_spot: pd.DataFrame,
) -> bool:
    """Return True iff every growing prefix agrees with full-session output truncated to prefix end."""
    if session_spot.empty:
        return True
    ordered = session_spot.sort_values("ts", kind="mergesort").reset_index(drop=True)
    expected = rule_fn(ordered)
    for i in range(1, len(ordered) + 1):
        prefix = ordered.iloc[:i]
        cutoff_ts = int(prefix["ts"].iloc[-1])
        got = rule_fn(prefix)
        want = [sig for sig in expected if int(sig.ts) <= cutoff_ts]
        if got != want:
            return False
    return True


def verify_causal_context_rule(
    defn: "StrategyDefinition",
    session_spot: pd.DataFrame,
    *,
    prior_sessions: tuple[tuple[str, pd.DataFrame], ...] = (),
) -> bool:
    """Return True iff every growing prefix context agrees with full-session EvaluationResult."""
    if session_spot.empty:
        return True
    ordered = session_spot.sort_values("ts", kind="mergesort").reset_index(drop=True)
    session_date = ts_to_ist_date(int(ordered["ts"].iloc[0]))
    full_as_of = int(ordered["ts"].iloc[-1]) + 60
    full_ctx = StrategyContext(
        session_date=session_date,
        as_of_ts=full_as_of,
        session_spot=ordered,
        prior_sessions=prior_sessions,
        strike_step=defn.strike_step,
    )
    expected = evaluate_context(defn, full_ctx).signals
    for i in range(1, len(ordered) + 1):
        prefix = ordered.iloc[:i]
        cutoff_ts = int(prefix["ts"].iloc[-1])
        ctx = StrategyContext(
            session_date=session_date,
            as_of_ts=cutoff_ts + 60,
            session_spot=prefix,
            prior_sessions=prior_sessions,
            strike_step=defn.strike_step,
        )
        got = evaluate_context(defn, ctx).signals
        want = tuple(sig for sig in expected if int(sig.ts) <= cutoff_ts)
        if got != want:
            return False
    return True


@dataclass(frozen=True)
class StrategyDefinition:
    """Declarative strategy specification parsed from config/strategies.yaml."""

    id: str
    version: str
    kind: str
    underlying: str
    exchange: str = "NFO"
    interval: str = "1m"
    product: str = "MIS"
    parameters: dict[str, Any] = field(default_factory=dict)
    side_filter: Literal["BOTH", "CE", "PE"] = "BOTH"
    strike_step: int = 50
    strike_offset: int = 0
    expiry_policy: str = "nearest_verified"
    lots: int = 1
    lot_size: int = 65
    entry_until: str = "15:00"
    exit_at: str = "15:05"
    square_off_cutoff: str = "15:10"
    max_daily_loss: float = 5000.0
    max_trades_per_day: int = 2
    option_sl_pct: Decimal = Decimal("0.20")
    option_target_pct: Decimal = Decimal("0.40")
    overall_sl_mtm: Decimal = Decimal("2400")
    fee_reserve: Decimal = Decimal("100")
    slippage_reserve: Decimal = Decimal("0")
    mode: str = "research"
    live_enabled: bool = False


def _parse_risk_decimal(raw: Any, label: str, *, allow_zero: bool = False, max_exclusive: Decimal | None = None) -> Decimal:
    if isinstance(raw, bool) or raw is None or isinstance(raw, str):
        raise ValueError(f"risk.{label} must be a numeric value, got {raw!r}")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"risk.{label} must be a valid decimal, got {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"risk.{label} must be finite, got {raw!r}")
    if allow_zero:
        if dec < Decimal("0"):
            raise ValueError(f"risk.{label} must be >= 0, got {dec}")
    elif dec <= Decimal("0"):
        raise ValueError(f"risk.{label} must be > 0, got {dec}")
    if max_exclusive is not None and dec >= max_exclusive:
        raise ValueError(f"risk.{label} must be < {max_exclusive}, got {dec}")
    return dec


def can_enter(net_pnl: Decimal, starts: int, cfg: StrategyDefinition) -> bool:
    """Phase 1 daily budget and trade-count gate shared by replay and live runner.

    Profits never expand the original daily budget. Unresolved attempts must be
    counted in ``starts``.
    """
    if isinstance(net_pnl, bool) or not isinstance(net_pnl, Decimal) or not net_pnl.is_finite():
        raise ValueError(f"net_pnl must be a finite Decimal, got {net_pnl!r}")
    if isinstance(starts, bool) or not isinstance(starts, int) or starts < 0:
        raise ValueError(f"starts must be a non-negative int, got {starts!r}")
    if cfg.live_enabled or cfg.lots != PHASE1_LOTS:
        return False
    if starts >= min(int(cfg.max_trades_per_day), PHASE1_MAX_TRADES_PER_DAY):
        return False
    budget = Decimal(str(cfg.max_daily_loss))
    effective_loss = min(Decimal("0"), net_pnl)
    remaining = budget + effective_loss
    required = cfg.overall_sl_mtm + cfg.fee_reserve + cfg.slippage_reserve
    return remaining >= required


def to_rms_percent(fraction: Decimal) -> Decimal:
    """Convert a validated fractional option threshold (e.g. 0.20) to RMS percent (20)."""
    if isinstance(fraction, bool) or not isinstance(fraction, Decimal) or not fraction.is_finite() or fraction <= 0:
        raise ValueError(f"fraction must be a positive finite Decimal, got {fraction!r}")
    pct = fraction * Decimal("100")
    return Decimal("0") if pct == 0 else Decimal(format(pct.normalize(), "f"))


def optimization_parameters(defn: StrategyDefinition, *, exit_mode: str = "premium") -> dict[str, Any]:
    """Return active optimizable rule parameters, excluding inactive Spot rr in premium-only mode."""
    params = dict(defn.parameters or {})
    if exit_mode == "premium":
        params.pop("rr", None)
    return params


@dataclass(frozen=True)
class ResolvedRule:
    """Validated rule bound once from a StrategyDefinition; no rule branches needed by callers."""

    definition: StrategyDefinition
    requirements: DataRequirements
    parameters: dict[str, Any]
    _evaluator: Callable[[StrategyDefinition, StrategyContext, dict[str, Any], range | None], EvaluationResult]
    session_grid: range | None = None

    @property
    def id(self) -> str:
        return self.definition.id

    @property
    def kind(self) -> str:
        return self.definition.kind

    def evaluate_context(self, context: StrategyContext) -> EvaluationResult:
        return self._evaluator(self.definition, context, self.parameters, self.session_grid)


@dataclass(frozen=True)
class BoundStrategy:
    """Runtime adapter exposing StrategySpec protocol from a single ResolvedRule."""

    resolved: ResolvedRule
    expiry: str
    brokerage_per_order: float = 20.0
    config_fingerprint: str = ""

    @property
    def name(self) -> str:
        return self.resolved.definition.id

    @property
    def version(self) -> str:
        return self.resolved.definition.version

    @property
    def underlying(self) -> str:
        return self.resolved.definition.underlying

    @property
    def exchange(self) -> str:
        return self.resolved.definition.exchange

    @property
    def lots(self) -> int:
        return self.resolved.definition.lots

    @property
    def lot_size(self) -> int:
        return self.resolved.definition.lot_size

    @property
    def step(self) -> int:
        return self.resolved.definition.strike_step

    @property
    def strike_offset(self) -> int:
        return self.resolved.definition.strike_offset

    @property
    def side_filter(self) -> Literal["BOTH", "CE", "PE"]:
        return self.resolved.definition.side_filter

    @property
    def entry_until(self) -> str:
        return self.resolved.definition.entry_until

    @property
    def exit_at(self) -> str:
        return self.resolved.definition.exit_at

    @property
    def square_off_cutoff(self) -> str:
        return self.resolved.definition.square_off_cutoff

    @property
    def max_daily_loss(self) -> float:
        return self.resolved.definition.max_daily_loss

    @property
    def max_trades_per_day(self) -> int:
        return self.resolved.definition.max_trades_per_day

    @property
    def option_sl_pct(self) -> Decimal:
        return self.resolved.definition.option_sl_pct

    @property
    def option_target_pct(self) -> Decimal:
        return self.resolved.definition.option_target_pct

    @property
    def overall_sl_mtm(self) -> Decimal:
        return self.resolved.definition.overall_sl_mtm

    @property
    def fee_reserve(self) -> Decimal:
        return self.resolved.definition.fee_reserve

    @property
    def slippage_reserve(self) -> Decimal:
        return self.resolved.definition.slippage_reserve

    @property
    def requirements(self) -> DataRequirements:
        return self.resolved.requirements

    @property
    def parameters(self) -> dict[str, Any]:
        return dict(self.resolved.parameters)

    def evaluate_context(self, context: StrategyContext) -> EvaluationResult:
        return self.resolved.evaluate_context(context)

    def evaluate_session(self, session_spot: pd.DataFrame) -> list[SpotSignal]:
        return evaluate_definition(self.resolved.definition, session_spot)


def resolve_rule(defn: StrategyDefinition, *, session_grid: range | None = None) -> ResolvedRule:
    """Validate and bind a StrategyDefinition to its single registered rule callable."""
    kind = str(defn.kind).strip().lower()
    spec = _RULE_REGISTRY.get(kind)
    if spec is None:
        raise ValueError(f"Unsupported built-in strategy kind: {defn.kind!r}")
    raw_params = dict(defn.parameters or {})
    unknown = set(raw_params.keys()) - spec.allowed_params
    if unknown:
        raise ValueError(
            f"Unknown parameter(s) {sorted(unknown)} for strategy kind {kind!r} (id={defn.id!r})"
        )
    validated = spec.validate_params(raw_params)
    if defn.strike_offset not in ALLOWED_STRIKE_OFFSETS:
        raise ValueError(
            f"strike_offset must be an integer in -2..+2 (id={defn.id!r}, got {defn.strike_offset!r})"
        )
    if defn.strike_step <= 0:
        raise ValueError(f"strike_step must be positive (id={defn.id!r}, got {defn.strike_step!r})")
    if defn.lots != PHASE1_LOTS or defn.lot_size < 1:
        raise ValueError(f"Phase 1 requires lots={PHASE1_LOTS} and positive lot_size (id={defn.id!r})")
    if defn.side_filter not in ("BOTH", "CE", "PE"):
        raise ValueError(f"Invalid side_filter {defn.side_filter!r} (id={defn.id!r})")
    validate_cutoffs(defn.exit_at, defn.square_off_cutoff, entry_until=defn.entry_until, session_grid=session_grid)
    reqs = replace(spec.requirements(validated), signal_symbol=defn.underlying)
    return ResolvedRule(
        definition=defn,
        requirements=reqs,
        parameters=validated,
        _evaluator=spec.evaluate,
        session_grid=session_grid,
    )


def evaluate_context(defn: StrategyDefinition, context: StrategyContext) -> EvaluationResult:
    """Evaluate any registered strategy definition against a read-only StrategyContext."""
    resolved = resolve_rule(defn)
    return resolved.evaluate_context(context)


def build_strategy_instance(
    defn: StrategyDefinition,
    expiry: str,
    brokerage: float = 20.0,
    *,
    config_fingerprint: str = "",
    session_grid: range | None = None,
) -> BoundStrategy:
    """Instantiate a BoundStrategy for any registered rule without rule-kind branches."""
    resolved = resolve_rule(defn, session_grid=session_grid)
    return BoundStrategy(
        resolved=resolved,
        expiry=str(expiry),
        brokerage_per_order=float(brokerage),
        config_fingerprint=config_fingerprint,
    )


@dataclass(frozen=True)
class RegistryConfig:
    mode_expected: str
    capital: float
    execution: dict[str, Any]
    strategies: tuple[StrategyDefinition, ...]
    routes: dict[str, Any]


def resolve_inputs(defn: StrategyDefinition) -> DataRequirements:
    return resolve_rule(defn).requirements


def release_contract(defn: StrategyDefinition, exit_mode: str) -> dict:
    requirements = asdict(resolve_inputs(defn))
    requirements["execution"] = dict(
        exchange=defn.exchange, expiry=defn.expiry_policy, offset=defn.strike_offset,
        step=defn.strike_step, lot_size=defn.lot_size, terms="dated_lot_tick_step",
        strike="decision_close_ties_even", fill="fixed_contract_next_open_adverse_ticks",
        exit_mode=exit_mode, fill_priority="stop_first",
    )
    encoded = json.dumps(requirements, sort_keys=True, separators=(",", ":"))
    return {"requirements": json.loads(encoded), "requirements_sha256": sha256(encoded.encode()).hexdigest()}


def load_strategy_registry(path: Path | str) -> RegistryConfig:
    """Load and validate strategies separately from execution route definitions."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return registry_from_mapping(raw)


def registry_from_mapping(raw: dict) -> RegistryConfig:
    if not isinstance(raw, dict):
        raise ValueError("Strategy config root must be a YAML mapping")

    unknown_root = set(raw.keys()) - _ALLOWED_ROOT_KEYS
    if unknown_root:
        raise ValueError(f"Unknown top-level config key(s): {sorted(unknown_root)}")

    mode_expected = str(raw.get("mode_expected", "")).strip().lower()
    if mode_expected != "sandbox":
        raise ValueError(f"Only sandbox mode is permitted in MVP; got mode_expected={mode_expected!r}")

    acct = raw.get("account") or {}
    capital = float(acct.get("capital", 0))
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError(f"account.capital must be finite and positive, got {capital}")

    execution = dict(raw.get("execution") or {})
    brokerage = float(execution.get("brokerage_per_order", 20))
    if not math.isfinite(brokerage) or brokerage < 0:
        raise ValueError("Invalid brokerage_per_order")
    if "slippage_ticks" in execution:
        st = execution["slippage_ticks"]
        if isinstance(st, bool) or not isinstance(st, int) or st < 0:
            raise ValueError(f"Invalid slippage_ticks: {st!r}")
    routes = dict(raw.get("routes") or {})
    if "shadow" in routes:
        sh_route = routes["shadow"]
        if not isinstance(sh_route, dict):
            raise ValueError("routes.shadow must be a mapping")
        if bool(sh_route.get("orders_allowed", False)):
            raise ValueError("routes.shadow.orders_allowed=true is forbidden")
    if "analyzer" in routes:
        an_route = routes["analyzer"]
        if not isinstance(an_route, dict):
            raise ValueError("routes.analyzer must be a mapping")
        if bool(an_route.get("live_enabled", False)):
            raise ValueError("routes.analyzer.live_enabled=true is forbidden")
        if "mode_expected" in an_route and str(an_route["mode_expected"]).strip().lower() != "sandbox":
            raise ValueError(
                f"routes.analyzer.mode_expected must be 'sandbox', got {an_route['mode_expected']!r}"
            )
    raw_strategies = raw.get("strategies") or []
    if not isinstance(raw_strategies, list) or not raw_strategies:
        raise ValueError("strategies must be a non-empty list")

    seen_ids: set[str] = set()
    parsed: list[StrategyDefinition] = []
    for entry in raw_strategies:
        if not isinstance(entry, dict):
            raise ValueError("Each strategy entry must be a mapping")
        unknown_keys = set(entry.keys()) - _ALLOWED_STRATEGY_KEYS
        if unknown_keys:
            raise ValueError(f"Unknown strategy key(s): {sorted(unknown_keys)}")

        sid = str(entry.get("id", "")).strip()
        if not sid or sid in seen_ids:
            raise ValueError(f"Strategy id must be non-empty and unique; got {sid!r}")
        seen_ids.add(sid)

        if bool(entry.get("live_enabled", False)):
            raise ValueError(f"live_enabled=true is forbidden in MVP (strategy={sid!r})")

        strat_mode = str(entry.get("mode", "research")).strip().lower()
        if strat_mode not in ("shadow", "paper", "sandbox", "research"):
            raise ValueError(f"Disallowed or conflicting strategy mode {strat_mode!r} (strategy={sid!r})")

        product = str(entry.get("product", "MIS")).strip().upper()
        if product != "MIS":
            raise ValueError(f"MVP requires product=MIS (strategy={sid!r}, got {product!r})")

        entry_until = str(entry.get("entry_until", execution.get("entry_until", "15:00")))
        exit_at = str(entry.get("exit_at", execution.get("exit_at", "15:05")))
        sq_cutoff = str(entry.get("square_off_cutoff", execution.get("square_off_cutoff", "15:10")))
        validate_cutoffs(exit_at, sq_cutoff, entry_until=entry_until)

        risk = entry.get("risk")
        if not isinstance(risk, dict):
            raise ValueError(f"risk mapping is required for strategy {sid!r}")
        missing_risk = _REQUIRED_RISK_KEYS - set(risk.keys())
        if missing_risk:
            raise ValueError(f"Missing required risk key(s) {sorted(missing_risk)} for strategy {sid!r}")
        unknown_risk = set(risk.keys()) - _REQUIRED_RISK_KEYS
        if unknown_risk:
            raise ValueError(f"Unknown risk key(s) {sorted(unknown_risk)} for strategy {sid!r}")
        max_loss_dec = _parse_risk_decimal(risk["max_daily_loss"], "max_daily_loss")
        max_loss = float(max_loss_dec)
        max_trades_raw = risk["max_trades_per_day"]
        if isinstance(max_trades_raw, bool) or not isinstance(max_trades_raw, int):
            raise ValueError(f"max_trades_per_day must be an integer for strategy {sid!r}")
        max_trades = int(max_trades_raw)
        if max_trades < 1 or max_trades > PHASE1_MAX_TRADES_PER_DAY:
            raise ValueError(
                f"Phase 1 max_trades_per_day must be 1..{PHASE1_MAX_TRADES_PER_DAY} for strategy {sid!r}, got {max_trades}"
            )
        option_sl_pct = _parse_risk_decimal(risk["option_sl_pct"], "option_sl_pct", max_exclusive=Decimal("1"))
        option_target_pct = _parse_risk_decimal(risk["option_target_pct"], "option_target_pct")
        overall_sl_mtm = _parse_risk_decimal(risk["overall_sl_mtm"], "overall_sl_mtm")
        fee_reserve = _parse_risk_decimal(risk["fee_reserve"], "fee_reserve", allow_zero=True)
        slippage_reserve = _parse_risk_decimal(risk["slippage_reserve"], "slippage_reserve", allow_zero=True)

        side_filter = str(entry.get("side_filter", "BOTH")).strip().upper()
        if side_filter not in ("BOTH", "CE", "PE"):
            raise ValueError(f"Invalid side_filter {side_filter!r} for strategy {sid!r}")

        strike_offset = entry.get("strike_offset", 0)
        if isinstance(strike_offset, bool) or not isinstance(strike_offset, int) or strike_offset not in ALLOWED_STRIKE_OFFSETS:
            raise ValueError(f"strike_offset must be int in -2..+2 for strategy {sid!r}, got {strike_offset!r}")

        strike_step = entry.get("strike_step", 50)
        if isinstance(strike_step, bool) or not isinstance(strike_step, int) or strike_step <= 0:
            raise ValueError(f"Invalid strike_step {strike_step!r} for strategy {sid!r}")

        lots = entry.get("lots", 1)
        lot_size = entry.get("lot_size", 65)
        if isinstance(lots, bool) or not isinstance(lots, int) or lots != PHASE1_LOTS:
            raise ValueError(f"Phase 1 requires lots={PHASE1_LOTS} for strategy {sid!r}, got {lots!r}")
        if isinstance(lot_size, bool) or not isinstance(lot_size, int) or lot_size < 1:
            raise ValueError(f"Invalid lot_size {lot_size!r} for strategy {sid!r}")

        params = entry.get("parameters") or {}
        if not isinstance(params, dict):
            raise ValueError(f"parameters must be a mapping for strategy {sid!r}")

        defn = StrategyDefinition(
            id=sid,
            version=str(entry.get("version", "1.0")),
            kind=str(entry.get("kind", "")).strip().lower(),
            underlying=str(entry.get("underlying", "NIFTY")).strip().upper(),
            exchange=str(entry.get("exchange", "NFO")).strip().upper(),
            interval=str(entry.get("interval", "1m")).strip(),
            product=product,
            parameters=dict(params),
            side_filter=side_filter,  # type: ignore[arg-type]
            strike_step=strike_step,
            strike_offset=strike_offset,
            expiry_policy=str(entry.get("expiry_policy", "nearest_verified")),
            lots=lots,
            lot_size=lot_size,
            entry_until=entry_until,
            exit_at=exit_at,
            square_off_cutoff=sq_cutoff,
            max_daily_loss=max_loss,
            max_trades_per_day=max_trades,
            option_sl_pct=option_sl_pct,
            option_target_pct=option_target_pct,
            overall_sl_mtm=overall_sl_mtm,
            fee_reserve=fee_reserve,
            slippage_reserve=slippage_reserve,
            mode=str(entry.get("mode", "research")).strip().lower(),
            live_enabled=False,
        )
        # Validate rule kind, parameters, and requirements fail-closed at load time.
        resolve_rule(defn)
        if "rr" in _RULE_REGISTRY[defn.kind].allowed_params and "rr" not in params:
            raise ValueError(f"Strategy {sid!r} requires parameters.rr (Spot reward per unit of risk)")
        parsed.append(defn)

    return RegistryConfig(
        mode_expected=mode_expected,
        capital=capital,
        execution=execution,
        strategies=tuple(parsed),
        routes=routes,
    )


def evaluate_definition(defn: StrategyDefinition, session_spot: pd.DataFrame) -> list[SpotSignal]:
    """Single-session adapter backed by the shared context registry.

    Rejects rules that require prior trading sessions when context is absent.
    """
    resolved = resolve_rule(defn)
    if resolved.requirements.prior_trading_sessions > 0:
        raise ValueError(
            f"Rule kind {defn.kind!r} (id={defn.id!r}) requires "
            f"{resolved.requirements.prior_trading_sessions} prior trading session(s); "
            "use evaluate_context(defn, context) instead."
        )
    if session_spot.empty:
        return []
    ordered = session_spot.sort_values("ts", kind="mergesort").reset_index(drop=True)
    session_date = ts_to_ist_date(int(ordered["ts"].iloc[0]))
    as_of_ts = int(ordered["ts"].iloc[-1]) + 60
    ctx = StrategyContext(
        session_date=session_date,
        as_of_ts=as_of_ts,
        session_spot=ordered,
        prior_sessions=(),
        strike_step=defn.strike_step,
    )
    return resolved.evaluate_context(ctx).signal_list


__all__ = [
    "ALLOWED_STRIKE_OFFSETS",
    "PHASE1_LOTS",
    "PHASE1_MAX_TRADES_PER_DAY",
    "BoundStrategy",
    "CustomPythonStrategy",
    "RegistryConfig",
    "ResolvedRule",
    "StrategyDefinition",
    "build_strategy_instance",
    "can_enter",
    "canonical_strategy_config",
    "evaluate_context",
    "evaluate_definition",
    "load_strategy_registry",
    "optimization_parameters",
    "registered_rule_kinds",
    "resolve_rule",
    "strategy_fingerprint",
    "to_rms_percent",
    "verify_causal_context_rule",
    "verify_causal_rule",
]
