"""Sandbox account, execution and routing settings for Python strategy runs."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any

import yaml

from .decisions import validate_cutoffs, validate_replay_mode

_ALLOWED_ROOT_KEYS = frozenset({"mode_expected", "account", "execution", "routes"})


@dataclass(frozen=True)
class ExecutionConfig:
    mode_expected: str
    capital: float
    execution: dict[str, Any]
    routes: dict[str, Any]


def _number(value: Any, key: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be numeric")
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{key} must be numeric") from exc


def load_execution_config(path: Path | str) -> ExecutionConfig:
    """Validate system settings without loading or executing strategy code."""
    try:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid execution YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("Execution config root must be a YAML mapping")

    unknown_root = set(raw.keys()) - _ALLOWED_ROOT_KEYS
    if unknown_root:
        raise ValueError(f"Unknown top-level config key(s): {sorted(unknown_root, key=str)}")

    mode_expected = str(raw.get("mode_expected", "")).strip().lower()
    if mode_expected != "sandbox":
        raise ValueError(f"Only sandbox mode is permitted; got mode_expected={mode_expected!r}")

    for key in ("account", "execution", "routes"):
        if key in raw and not isinstance(raw[key], dict):
            raise ValueError(f"{key} must be a mapping")
    capital = _number(raw.get("account", {}).get("capital"), "account.capital")
    if not math.isfinite(capital) or capital <= 0:
        raise ValueError(f"account.capital must be finite and positive, got {capital}")

    execution = raw.get("execution", {})
    brokerage = _number(execution.get("brokerage_per_order", 20), "brokerage_per_order")
    if not math.isfinite(brokerage) or brokerage < 0:
        raise ValueError("Invalid brokerage_per_order")
    if "slippage_ticks" in execution:
        st = execution["slippage_ticks"]
        if isinstance(st, bool) or not isinstance(st, int) or st < 0:
            raise ValueError(f"Invalid slippage_ticks: {st!r}")
    if "replay_mode" in execution:
        validate_replay_mode(execution["replay_mode"])
    routes = raw.get("routes", {})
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

    validate_cutoffs(
        str(execution.get("exit_at", "15:05")),
        str(execution.get("square_off_cutoff", "15:10")),
        entry_until=str(execution.get("entry_until", "15:00")),
    )
    return ExecutionConfig(mode_expected=mode_expected, capital=capital, execution=execution, routes=routes)
