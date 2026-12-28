"""Trusted strategy adapter. Static checks catch mistakes, not hostile Python."""

import ast
import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd


_ENTRIES = {"calculate_signals": 1, "evaluate": 4, "run": 1}
_READS = (
    "history",
    "quotes",
    "optionchain",
    "positionbook",
    "strategyruns",
    "strategystatus",
    "funds",
)
_IMPORTS = {
    "pandas",
    "numpy",
    "math",
    "statistics",
    "datetime",
    "decimal",
    "collections",
    "zoneinfo",
}
_BLOCKED_BUILTINS = set(
    """
exec eval compile globals locals vars getattr setattr delattr breakpoint input
""".split()
)
_BLOCKED_OPS = set(
    """
placeorder placesmartorder placeoptionsorder optionsorder optionsmultiorder basketorder
splitorder cancelorder cancelallorder modifyorder closeposition strategystart strategystop
strategyrestart strategycreate strategyupdate strategydelete system popen sleep utcnow today
load loadtxt save savez savetxt memmap fromfile tofile pickle dump dumps
""".split()
)
_BLOCKED_PREFIXES = (
    "__",
    "read_",
    "to_csv",
    "to_json",
    "to_pickle",
    "to_sql",
    "to_excel",
    "to_parquet",
    "to_hdf",
    "to_feather",
)
_IST = timezone(timedelta(hours=5, minutes=30), "IST")


def _check_tree(tree):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and (
                isinstance(node.value, ast.Name)
                and node.value.id == "client"
                or isinstance(node.value, ast.Attribute)
                and node.value.attr == "client"
            )
            and node.attr not in _READS
        ):
            raise ValueError(
                f"Unsupported strategy operation {node.attr} on line {node.lineno}"
            )
        if isinstance(node, (ast.Name, ast.Constant)):
            label = node.id if isinstance(node, ast.Name) else node.value
            if isinstance(label, str) and re.fullmatch(
                r"(?i)(?:\w+_)?(?:api_key|access_token|password|secret_key|webhook_token)",
                label,
            ):
                raise ValueError(
                    f"Keep credentials out of plugins (line {node.lineno})"
                )
        if isinstance(node, ast.Import):
            if any(a.name not in _IMPORTS for a in node.names):
                raise ValueError(f"Unsupported strategy import on line {node.lineno}")
        if isinstance(node, ast.ImportFrom):
            indicator = node.module == "openalgo" and all(
                a.name == "ta" for a in node.names
            )
            if (
                node.level
                or (node.module not in _IMPORTS and not indicator)
                or any(a.name.startswith("_") or a.name == "*" for a in node.names)
            ):
                raise ValueError(f"Unsupported strategy import on line {node.lineno}")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                fn = node.func.id.lower().replace("_", "")
                if fn in _BLOCKED_BUILTINS or fn in _BLOCKED_OPS:
                    raise ValueError(f"Unsupported strategy operation {node.func.id}")
            if isinstance(node.func, ast.Attribute) and node.func.attr in {
                "shift",
                "diff",
                "pct_change",
            }:
                periods = next(
                    (k.value for k in node.keywords if k.arg == "periods"),
                    node.args[0] if node.args else None,
                )
                if isinstance(periods, ast.UnaryOp) and isinstance(
                    periods.op, ast.USub
                ):
                    raise ValueError(f"Future data reference on line {node.lineno}")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "now":
                raise ValueError("Use the supplied candle clock")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "open":
                raise ValueError("Unsupported strategy operation open")
        if (
            isinstance(node, ast.Name)
            and node.id == "open"
            and isinstance(node.ctx, ast.Load)
        ):
            raise ValueError("Unsupported strategy operation open")
        if isinstance(node, (ast.Name, ast.Attribute, ast.alias)):
            name = (
                node.id
                if isinstance(node, ast.Name)
                else (node.attr if isinstance(node, ast.Attribute) else node.name)
            )
            normalized = name.lower().replace("_", "")
            if (
                name.startswith(_BLOCKED_PREFIXES)
                or normalized in _BLOCKED_BUILTINS
                or (
                    isinstance(node, (ast.Attribute, ast.alias))
                    and normalized in _BLOCKED_OPS
                )
            ):
                raise ValueError(f"Unsupported strategy operation {name}")


def _inspect(source):
    try:
        tree = ast.parse(source)
        compile(tree, "<strategy>", "exec")
    except SyntaxError as exc:
        raise ValueError(f"Invalid strategy syntax: {exc}") from exc
    _check_tree(tree)
    metadata = {}
    entries = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            continue
        if isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                raise ValueError("Strategy decorators are unsupported")
            if node.name in _ENTRIES:
                entries.append(node.name)
                args = node.args
                if (
                    len(args.posonlyargs + args.args) != _ENTRIES[node.name]
                    or args.kwonlyargs
                    or args.vararg
                    or args.kwarg
                ):
                    raise ValueError(f"Invalid {node.name} signature")
                if node.name == "run" and not any(
                    isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(node)
                ):
                    raise ValueError("run(runtime) must yield once per candle")
            continue
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        else:
            raise ValueError(f"Unsupported top-level statement on line {node.lineno}")
        if not isinstance(target, ast.Name) or target.id in metadata:
            raise ValueError("Expected a unique strategy constant")
        try:
            metadata[target.id] = ast.literal_eval(node.value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{target.id} must be literal") from exc
    if len(entries) != 1:
        raise ValueError("Define exactly one of calculate_signals, evaluate or run")
    result = dict(
        strategy=metadata.get("STRATEGY"),
        rms=metadata.get("RMS"),
        state=metadata.get("PERSISTENT_STATE", {}),
    )
    for key, value in result.items():
        if not isinstance(value, dict):
            raise ValueError(f"{key.upper()} must be a literal dictionary")
    for key in ("id", "version"):
        value = result["strategy"].get(key)
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", value
        ):
            raise ValueError(f"Invalid STRATEGY {key}")
    if type(result["strategy"].get("require_flat_account", False)) is not bool:
        raise ValueError("require_flat_account must be boolean")
    _validate_json(result)
    return result, entries[0], tree


def _validate_json(data):
    try:
        if json.loads(json.dumps(data, allow_nan=False)) != data:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "Expected JSON-compatible strategy metadata and state"
        ) from exc


def check_session_dates(session_day: str, start_date=None, end_date=None) -> None:
    """Allow omitted dates or requests strictly scoped to the active IST session."""
    for label, value in (("start_date", start_date), ("end_date", end_date)):
        if value is None:
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError(
                f"Only current session date {session_day} is supported ({label}={value!r})"
            )
        if value != session_day:
            raise ValueError(
                f"Only current session date {session_day} is supported ({label}={value!r})"
            )


def resample_minutes(frame: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Aggregate complete same-session buckets anchored at 09:15 IST, preserving NaN volume."""
    if not re.fullmatch(r"[1-9]\d*m", interval):
        raise ValueError("Expected minute interval")
    n = int(interval[:-1])
    if n == 1 or frame.empty:
        return frame
    agg = dict(
        open="first",
        high="max",
        low="min",
        close="last",
        volume=lambda s: s.sum(min_count=n),
    )
    agg.update(
        {
            k: (lambda s: s.iloc[-1] if len(s) else float("nan"))
            for k in ("oi", "iv")
            if k in frame
        }
    )
    parts = []
    for _, day in frame.groupby(frame.index.date):
        groups = day.resample(f"{n}min", origin="start_day", offset="9h15min")
        parts.append(groups.agg(agg)[groups.size() == n])
    return pd.concat(parts) if parts else frame


def inspect_plugin(source: str) -> dict:
    """Read metadata and validate the strategy without importing or executing it."""
    return _inspect(source)[0]


def _signal(value):
    if isinstance(value, pd.DataFrame):
        if "signal" not in value:
            raise ValueError("Expected a signal column")
        value = value["signal"]
    if isinstance(value, pd.Series):
        value = value.iloc[-1] if len(value) else None
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)):
        return None
    if isinstance(value, str) and value in ("CE", "PE"):
        return str(value)
    raise ValueError("Strategy signal must be CE, PE or None")


class Runtime:
    """One instance per strategy stream. The caller advances the client's clock."""

    def __init__(self, source, client, state=None):
        metadata, self._entry, tree = _inspect(source)
        namespace = {"__name__": "strategy"}
        exec(compile(tree, "<strategy>", "exec"), namespace)
        self._fn = namespace[self._entry]
        self.state = metadata["state"]
        self._require_flat = metadata["strategy"].get("require_flat_account", False)
        self._declared = set(self.state)
        if state is not None:
            if not isinstance(state, dict):
                raise ValueError("Expected state dictionary")
            _validate_json(state)
            if set(state) != self._declared:
                raise ValueError("Declare all persistent keys in PERSISTENT_STATE")
            self.state.update(json.loads(json.dumps(state)))
        namespace["PERSISTENT_STATE"] = self.state
        reads = {key: getattr(client, key) for key in _READS if hasattr(client, key)}
        self._context = SimpleNamespace(
            client=SimpleNamespace(**reads), state=self.state
        )
        self._loop = None

    def step(self, ts, frame, *, state_only=False):
        context = self._context
        if ts % 60 or frame.empty:
            raise ValueError("Expected a completed minute candle")
        context.ts = ts
        context.now = datetime.fromtimestamp(ts + 60, _IST)
        context.df = frame.copy()
        if self._entry == "calculate_signals":
            result = self._fn(context.df)
        elif self._entry == "evaluate":
            result = self._fn(context.client, context.df, self.state, context.now)
        else:
            if self._loop is None:
                self._loop = self._fn(context)
            try:
                result = next(self._loop)
            except StopIteration as exc:
                raise ValueError("Strategy run loop exited") from exc
        if set(self.state) != self._declared:
            raise ValueError("Declare all persistent keys in PERSISTENT_STATE")
        _validate_json(self.state)
        signal = _signal(result)
        if signal and self._require_flat:
            # This veto cannot affect plugin state. Never consult today's book
            # to infer whether yesterday's or an earlier minute's trade qualified.
            if state_only:
                return None
            book = context.client.positionbook()
            if book.get("status") != "success" or not isinstance(book.get("data"), list):
                raise ValueError("Position data unavailable")
            if any(str(p["quantity"]) not in ("0", "0.0") for p in book["data"]):
                return None
        return signal
