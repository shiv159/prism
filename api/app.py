"""Loopback dashboard API. All writable state belongs to the research root."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Literal
import json
from math import isfinite
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4, UUID

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, model_validator

from prism.backtest.selection import validate_selector_target

from research.data import bounds, create_snapshot, publish, snapshot
from research.experiments import experiment, holdout_outcome
from research.optimize import DEFAULT_WEIGHTS, validate_weights
from research.service import catalog, cli, export_run, read, run_backtest, trade_rows
from research.validation import DEFAULT_PROFILE, DEFAULT_SIMULATION


ROOT = Path(os.getenv("PRISM_RESEARCH_DIR", "C:/trading/prism-research")).resolve()
LEGACY = Path("C:/trading/prism-data").resolve()
if ROOT == LEGACY or ROOT.is_relative_to(LEGACY) or LEGACY.is_relative_to(ROOT):
    raise RuntimeError("Set PRISM_RESEARCH_DIR to a separate research directory")
for directory in ("jobs", "runs", "snapshots", "staging", "releases"):
    (ROOT / directory).mkdir(parents=True, exist_ok=True)
@asynccontextmanager
async def lifespan(app):
    for file in (ROOT / "jobs").glob("*/job.json"):
        record = read(file)
        if record["status"] in ("queued", "running"):
            publish(file, record | {"status": "interrupted", "error": "Server restarted"})
    registry = ROOT / "trial-registry"
    if registry.is_dir():
        for receipt in registry.glob("*.json"):
            try:
                record = read(receipt)
                if record.get("status") == "running":
                    publish(receipt, record | {"status": "interrupted"})
            except (OSError, ValueError):
                continue
    yield


app = FastAPI(title="Prism Research", lifespan=lifespan)
pool = ThreadPoolExecutor(max_workers=1)
job_lock = Lock()
holdout_lock = Lock()
validation_lock = Lock()
LOCAL_ORIGINS = {"http://localhost:5173", "http://127.0.0.1:5173",
                 "http://localhost:18765", "http://127.0.0.1:18765"}
SOURCE = Path(os.getenv("PRISM_IMPORT_DB", "C:/trading/prism-data/market.duckdb"))
EVIDENCE = Path(os.getenv("PRISM_IMPORT_EVIDENCE",
                         "C:/trading/prism-data/evidence/march-2026-verified"))
EXPIRY = Path(os.getenv("PRISM_RESEARCH_EXPIRY_CSV", str(EVIDENCE / "expiry-registry-march-2026.csv")))
TERMS = Path(os.getenv("PRISM_RESEARCH_TERMS_CSV", str(EVIDENCE / "contract-terms-march-2026.csv")))
PREFIX = "/api/v1"


@app.middleware("http")
async def local_only(request: Request, call_next):
    if request.url.hostname not in ("localhost", "127.0.0.1", "testserver"):
        return JSONResponse({"detail": "Local access required"}, status_code=403)
    same_origin = f"{request.url.scheme}://{request.url.netloc}"
    if request.headers.get("origin") not in LOCAL_ORIGINS | {None, same_origin}:
        return JSONResponse({"detail": "Unknown origin"}, status_code=403)
    if request.method == "POST" and request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"detail": "JSON required"}, status_code=415)
    return await call_next(request)


@app.exception_handler(ValueError)
async def invalid(request, error):
    return JSONResponse({"detail": str(error)}, status_code=422)


@app.exception_handler(FileNotFoundError)
async def missing(request, error):
    return JSONResponse({"detail": "Required local evidence is unavailable"}, status_code=404)


class Period(BaseModel):
    start: str
    end: str


class Download(Period):
    band: int = Field(default=2, ge=0, le=10)


class Selector(BaseModel):
    kind: Literal["premium", "calculated_delta", "recorded_delta"]
    target: float = Field(gt=0, allow_inf_nan=False)
    band: int = Field(default=1, ge=0, le=10)
    rate: float = Field(default=0.06, ge=-1, le=1)


    @model_validator(mode="after")
    def check_target(self):
        validate_selector_target(self.kind, self.target)
        return self


class SessionCutoffs(BaseModel):
    entry_until: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    exit_at: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    square_off_cutoff: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _reject_bool_or_nonfinite(value, label: str):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"{label} must be a finite real number")


class Run(Period):
    strategy: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    dataset: str = Field(pattern=r"^[a-f0-9]{64}$")
    parameters: dict[str, float | int] = Field(default_factory=dict, max_length=24)
    selector: Selector | None = None
    special_sessions: dict[str, SessionCutoffs] = Field(default_factory=dict, max_length=64)
    replay_mode: Literal["strict", "rms_simulation"] = "strict"

    @model_validator(mode="after")
    def check_run_inputs(self):
        from datetime import date

        for k, v in self.parameters.items():
            _reject_bool_or_nonfinite(v, f"parameter {k}")
        for day in self.special_sessions:
            date.fromisoformat(day)
        return self


class Experiment(BaseModel):
    run: Run
    grid: dict[str, list[float | int]] = Field(max_length=12)
    weights: dict[str, float] = Field(default_factory=lambda: DEFAULT_WEIGHTS.copy())
    minimum_trades: int = Field(default=30, ge=1)
    maximum_drawdown: float = Field(default=25, gt=0, le=100, allow_inf_nan=False)
    walk_forward: bool = False
    open_holdout: bool = False

    @model_validator(mode="after")
    def check_experiment_inputs(self):
        for k, values in self.grid.items():
            for v in values:
                _reject_bool_or_nonfinite(v, f"grid parameter {k}")
        for k, v in self.weights.items():
            _reject_bool_or_nonfinite(v, f"weight {k}")
        return self


class Export(BaseModel):
    run: UUID


class ValidationSimulation(BaseModel):
    blocks: int = Field(default=16, ge=4, le=16, multiple_of=2)
    bootstrap: int = Field(default=5000, ge=100, le=20000)
    monte_carlo: int = Field(default=10000, ge=100, le=20000)
    seed: int = Field(default=42, ge=0, le=2**32-1)


class ValidationProfile(BaseModel):
    thresholds: dict[str, tuple[float, float]]
    simulation: ValidationSimulation = Field(default_factory=ValidationSimulation)


def enqueue(operation, payload, work):
    identity = uuid4().hex
    folder = ROOT / "jobs" / identity
    folder.mkdir()
    state = {"id": identity, "operation": operation, "status": "queued", "request": payload}
    def save():
        with job_lock:
            publish(folder / "job.json", state)

    save()

    def update(message):
        if (folder / "cancel").exists():
            raise InterruptedError("Cancelled at a safe checkpoint")
        state.update(status="running", progress=message)
        save()

    def execute():
        try:
            update("Starting")
            result = work(identity, update)
            state.update(status="complete", progress="Complete", result=result)
        except InterruptedError:
            state.update(status="cancelled", progress="Cancelled")
        except Exception as error:
            state.update(status="failed", progress="Failed", error=str(error))
        save()

    pool.submit(execute)
    return state.copy()


@app.get(PREFIX + "/strategies")
def strategies():
    return catalog()


@app.get(PREFIX + "/datasets")
def datasets():
    repaired = set()
    for receipt in (ROOT / "evidence").glob("*/repair.json"):
        try:
            record = read(receipt)
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("dataset"), str) and record.get("rows"):
            repaired.add(record["dataset"])
    items = []
    for file in sorted((ROOT / "snapshots").glob("*/snapshot.json")):
        rec = snapshot(ROOT, file.parent.name)
        terms = rec.get("files", {}).get("terms", "")
        items.append(rec | {"repaired": rec["id"] in repaired} | ({"terms_id": terms[:8]} if terms else {}))
    return items


@app.post(PREFIX + "/datasets/import", status_code=202)
def import_cache(_: dict):
    def work(identity, progress):
        progress("Reading local source and publishing version")
        return {"dataset": create_snapshot(ROOT, SOURCE, EXPIRY, TERMS)}
    return enqueue("import", {}, work)


@app.post(PREFIX + "/downloads/preview")
def preview(body: Download):
    from prism.data.downloader import preview_history

    bounds(body.start, body.end)
    return preview_history(ROOT / "staging" / "history.duckdb", body.start, body.end, body.band)


@app.post(PREFIX + "/downloads", status_code=202)
def download(body: Download):
    bounds(body.start, body.end)
    spec = body.model_dump()
    def work(identity, progress):
        from prism.data.downloader import downloaded_coverage, plan_download_windows

        staging = ROOT / "staging" / "history.duckdb"
        log = ROOT / "jobs" / identity / "download.log"
        windows = plan_download_windows(body.start, body.end)
        for n, (first, last) in enumerate(windows, 1):
            progress(f"Download batch {n}/{len(windows)} · {first} to {last}")
            if cli(ROOT, ["download", "--db", staging, "--start", first, "--end", last,
                          "--band", body.band], log):
                raise ValueError("Download incomplete. Submit the same range to resume from its checkpoint.")
        progress("Checking downloaded minute coverage")
        coverage = downloaded_coverage(staging, body.start, body.end, body.band, research=True)
        progress("Publishing downloaded records")
        return {"dataset": create_snapshot(ROOT, staging, EXPIRY, TERMS),
                "download_coverage": coverage,
                "note": "Download complete. Preparation checks dated evidence before scoring."}
    return enqueue("download", spec, work)


@app.post(PREFIX + "/backtests", status_code=202)
def backtest(body: Run):
    bounds(body.start, body.end)
    snapshot(ROOT, body.dataset)
    strategies_by_id = {row["id"]: row for row in catalog()}
    if body.strategy not in strategies_by_id:
        raise ValueError("Unknown strategy")
    unknown_params = body.parameters.keys() - strategies_by_id[body.strategy]["parameters"].keys()
    if unknown_params:
        raise ValueError(f"Unsupported parameters: {sorted(unknown_params)}")
    spec = body.model_dump()
    def work(identity, progress):
        progress("Checking coverage and replaying strategy")
        return run_backtest(ROOT, ROOT / "runs" / identity, spec, checkpoint=progress) | {"run": identity}
    return enqueue("backtest", spec, work)


@app.post(PREFIX + "/experiments", status_code=202)
def experiments(body: Experiment):
    from datetime import date
    from math import prod
    from research.experiments import end_month, shift

    bounds(body.run.start, body.run.end)
    snapshot(ROOT, body.run.dataset)
    strategies_by_id = {row["id"]: row for row in catalog()}
    if body.run.strategy not in strategies_by_id:
        raise ValueError("Unknown strategy")
    unknown_params = body.grid.keys() - strategies_by_id[body.run.strategy]["parameters"].keys()
    if unknown_params:
        raise ValueError(f"Unsupported grid parameters: {sorted(unknown_params)}")
    if not 1 <= prod(len(values) for values in body.grid.values()) <= 128:
        raise ValueError("Choose between 1 and 128 variants per experiment")
    validate_weights(body.weights)
    if body.walk_forward:
        start = date.fromisoformat(body.run.start)
        if start.day != 1 or body.run.end != end_month(shift(start, 59)).isoformat():
            raise ValueError("Walk-forward uses 60 full calendar months")
    spec = body.model_dump()
    return enqueue("experiment", spec, lambda identity, progress:
                   experiment(ROOT, ROOT / "runs" / identity, spec, progress))


@app.get(PREFIX + "/jobs")
def jobs():
    return [job(UUID(f.parent.name)) for f in sorted((ROOT / "jobs").glob("*/job.json"),
             key=lambda f: f.stat().st_mtime, reverse=True)[:100]]


@app.get(PREFIX + "/validation/profile")
def validation_profile():
    source = ROOT / "validation-profile.json"
    defaults = {"version": 1, "thresholds": DEFAULT_PROFILE, "simulation": DEFAULT_SIMULATION}
    return defaults | read(source) if source.exists() else defaults


@app.post(PREFIX + "/validation/profile")
def save_validation_profile(profile: ValidationProfile):
    thresholds = profile.thresholds
    if thresholds.keys() != DEFAULT_PROFILE.keys():
        raise ValueError("Provide every validation threshold")
    for key, (passed, review) in thresholds.items():
        limit = 100 if key == "drawdown" else 1
        increasing = key in ("pbo", "reality_check", "drawdown")
        if (not all(isfinite(n) and 0 <= n <= limit for n in (passed, review))
                or (passed > review if increasing else passed < review)):
            raise ValueError(f"Invalid threshold range for {key}")
    with job_lock:
        settings = profile.model_dump() | {"version": validation_profile()["version"] + 1}
        publish(ROOT / "validation-profile.json", settings)
    return settings


@app.post(PREFIX + "/validation/{identity}/report", status_code=202)
def validate_research(identity: UUID, _: dict):
    from research.validation_report import build_report

    source = job(identity)
    if source["status"] != "complete" or source["operation"] not in ("experiment", "backtest"):
        raise ValueError("Choose a completed backtest or experiment")
    if "strategies" in (source.get("result", {}).get("comparison") or {}):
        raise ValueError("Archived reports are read-only. Run a Python strategy to validate it.")
    profile = validation_profile()
    def work(report_id, progress):
        folder = ROOT / "runs" / report_id
        folder.mkdir(parents=True, exist_ok=True)
        report = build_report(ROOT, folder, source, profile, progress)
        publish(folder / "validation.json", report)
        return {"report": report_id, "strategy": report["strategy"], "source": identity.hex}
    with validation_lock:
        for file in (ROOT / "jobs").glob("*/job.json"):
            try:
                existing = read(file)
            except (OSError, ValueError):
                continue
            if (existing.get("operation") == "validation"
                    and existing.get("request", {}).get("run") == identity.hex
                    and existing.get("status") in ("queued", "running")):
                return existing
        return enqueue("validation", {"run": identity.hex}, work)


@app.get(PREFIX + "/validation/{identity}/holdout")
def holdout_status(identity: UUID):
    receipt_path = ROOT / "runs" / identity.hex / "holdout-job.json"
    if not receipt_path.exists():
        return {"status": "none", "verified": False, "job": None}
    saved_job = job(UUID(read(receipt_path)["id"]))
    state, _ = holdout_outcome(saved_job)
    return {"status": state, "verified": state == "evaluated", "job": saved_job}


@app.get(PREFIX + "/validation/{identity}/report")
def validation_report(identity: UUID):
    return read(ROOT / "runs" / identity.hex / "validation.json")


@app.post(PREFIX + "/validation/{identity}/holdout", status_code=202)
def open_holdout(identity: UUID, _: dict):
    from datetime import date
    from research.experiments import shift
    from research.service import metrics

    source = job(identity)
    if source["operation"] != "experiment" or source["status"] != "complete":
        raise ValueError("Choose a completed walk-forward experiment")
    experiment_result = source["result"]
    ranked = experiment_result.get("final_selection", {}).get("ranked", [])
    if experiment_result.get("holdout") != "sealed" or not ranked:
        raise ValueError("The experiment must have a sealed holdout and a frozen selection")
    spec = source["request"]["run"]
    frozen = spec | {"start": str(shift(date.fromisoformat(spec["start"]), 48)),
                     "parameters": ranked[0]["parameters"]}
    def work(holdout_id, progress):
        progress("Evaluating the sealed final year")
        folder = ROOT / "runs" / holdout_id
        result = run_backtest(ROOT, folder, frozen, capital=50000,
                              frozen=ROOT / "runs" / identity.hex / "final-training" / ranked[0]["id"])
        holdout = metrics(folder, result, None, frozen, 50000)
        return {"status": "complete" if holdout["verified"] else "incomplete",
                "run": holdout_id, "source": identity.hex, "strategy": spec["strategy"],
                "evaluated_at": datetime.now(timezone.utc).isoformat(),
                "holdout": holdout}
    receipt_path = ROOT / "runs" / identity.hex / "holdout-job.json"
    with holdout_lock:
        if receipt_path.exists():
            previous = job(UUID(read(receipt_path)["id"]))
            prev_state, _ = holdout_outcome(previous)
            if prev_state in ("evaluated", "queued", "running"):
                return previous
        queued = enqueue("holdout", frozen | {"source": identity.hex}, work)
        publish(receipt_path, {"id": queued["id"]})
        return queued


@app.get(PREFIX + "/jobs/{identity}")
def job(identity: UUID):
    with job_lock:
        return read(ROOT / "jobs" / identity.hex / "job.json")


@app.post(PREFIX + "/jobs/{identity}/cancel")
def cancel(identity: UUID, _: dict):
    state = job(identity)
    if state["status"] in ("queued", "running"):
        (ROOT / "jobs" / identity.hex / "cancel").touch()
    return state


@app.post(PREFIX + "/jobs/{identity}/resume", status_code=202)
def resume(identity: UUID, _: dict):
    previous = job(identity)
    if previous["operation"] != "download" or previous["status"] not in ("interrupted", "cancelled", "failed"):
        raise ValueError("Only stopped downloads can resume from saved windows")
    return download(Download.model_validate(previous["request"]))


@app.get(PREFIX + "/runs/{identity}")
def result(identity: UUID):
    folder = ROOT / "runs" / identity.hex
    record = read(folder / "finished.json") | {"request": read(folder / "request.json")}
    if "comparison" in record:
        try:
            cap, slip = _comparison_settings(folder, record)
            record["settings"] = {"capital": cap, "slippage_ticks": slip}
        except ValueError:
            pass
    return record


@app.get(PREFIX + "/runs/{identity}/trades")
def trades(identity: UUID, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500),
           sort: Literal["entry_ts", "entry_price", "exit_price", "net_pnl"] | None = None,
           descending: bool = False):
    rows = trade_rows(ROOT / "runs" / identity.hex)
    if sort:
        ordered = sorted(enumerate(rows), key=lambda pair: float(pair[1][sort]), reverse=descending)
        return {"total": len(rows), "rows": [
            row | {"source_index": index} for index, row in ordered[offset:offset + limit]
        ]}
    return {"total": len(rows), "rows": rows[offset:offset + limit]}


@app.get(PREFIX + "/runs/{identity}/closed-equity")
def closed_equity(identity: UUID):
    folder = ROOT / "runs" / identity.hex
    if not (folder / "finished.json").is_file():
        raise FileNotFoundError(folder)
    from research.service import closed_trade_equity

    return closed_trade_equity(trade_rows(folder))


@app.get(PREFIX + "/runs/{identity}/analytics")
def run_analytics_endpoint(identity: UUID):
    folder = ROOT / "runs" / identity.hex
    finished_path = folder / "finished.json"
    if not finished_path.is_file():
        raise FileNotFoundError(folder)
    from research.service import run_analytics

    record = read(finished_path) | {"request": read(folder / "request.json")}
    capital = None
    if "comparison" in record:
        try:
            capital, _ = _comparison_settings(folder, record)
        except ValueError:
            pass
    expected = (record.get("coverage") or {}).get("expected_sessions") or []
    return run_analytics(trade_rows(folder), capital=capital, expected_sessions=expected)


@app.get(PREFIX + "/runs/{identity}/bars")
def bars(identity: UUID, trade: int = Query(ge=0)):
    from research.charts import candles
    return candles(ROOT, ROOT / "runs" / identity.hex, trade)


def _comparison_replay_mode(folder: Path, record: dict) -> str:
    from prism.core.decisions import validate_replay_mode

    mode = (record.get("comparison") or {}).get("replay_mode")
    if mode is None:
        manifest = folder / "prepared" / "manifest.json"
        if manifest.is_file():
            mode = (read(manifest).get("execution") or {}).get("replay_mode")
    if mode is None:
        mode = record.get("request", {}).get("replay_mode")
    return validate_replay_mode(mode)


def _comparison_settings(folder: Path, record: dict) -> tuple[float, int]:
    from math import isfinite

    capital = slippage = None
    archived_format = "strategies" in record["comparison"]
    primary = folder / "output" / ("manifest.json" if archived_format else "prepared.json")
    sources = []
    if primary.is_file():
        sources.append(read(primary))
    if archived_format:
        strat = record["request"]["strategy"]
        strat_map = record["comparison"].get("strategies") or {}
        meta = (strat_map.get(strat) or next(iter(strat_map.values()), {})).get("metadata") or {}
        sources.append(meta)
    fallback = folder / "prepared" / "manifest.json"
    if fallback.is_file():
        sources.append(read(fallback))
    for src in sources:
        if capital is None and "capital" in src:
            capital = src.get("capital")
        if slippage is None:
            if "slippage_ticks" in src:
                slippage = src.get("slippage_ticks")
            elif isinstance(src.get("execution"), dict) and "slippage_ticks" in src["execution"]:
                slippage = src["execution"].get("slippage_ticks")
    if (
        isinstance(capital, bool)
        or not isinstance(capital, (int, float))
        or not isfinite(float(capital))
        or float(capital) <= 0
        or type(slippage) is not int
        or slippage < 0
    ):
        raise ValueError("Runs must record valid capital and slippage settings to compare")
    return float(capital), slippage


def _run_parameters(folder: Path, record: dict) -> dict[str, float | int]:
    from research.parameters import declaration

    params: dict[str, float | int] = {}
    scripts = list((folder / "plugins").glob("*.py"))
    if len(scripts) == 1:
        try:
            declared = declaration(scripts[0].read_text(encoding="utf-8"))[1]
            params = {k: v for k, v in declared.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        except (OSError, ValueError):
            pass
    overrides = record["request"].get("parameters") or {}
    for k, v in overrides.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            params[k] = v
    return params


@app.post(PREFIX + "/comparisons")
def compare(body: list[UUID]):
    if not 2 <= len(body) <= 10 or len(set(body)) != len(body):
        raise ValueError("Choose two to ten distinct runs")
    records = [result(identity) for identity in body]
    if any(r["status"] != "complete" for r in records):
        raise ValueError("Choose runs with complete evidence")
    fields = ("dataset", "start", "end")
    if any(tuple(r["request"][k] for k in fields) !=
           tuple(records[0]["request"][k] for k in fields) for r in records[1:]):
        raise ValueError("Runs must use the same dataset and date range")
    if any((r["request"].get("special_sessions") or {}) != (records[0]["request"].get("special_sessions") or {})
           for r in records[1:]):
        raise ValueError("Runs must use the same session cutoff policy")
    kinds = {"strategies" in r["comparison"] for r in records}
    if len(kinds) > 1:
        raise ValueError("Compare archived runs separately from Python runs")
    settings = [_comparison_settings(ROOT / "runs" / identity.hex, row) for identity, row in zip(body, records, strict=True)]
    capitals = [cap for cap, _ in settings]
    if len(set(capitals)) > 1:
        raise ValueError(f"Runs must use the same starting capital to compare ({', '.join(str(c) for c in capitals)})")
    slippages = [slip for _, slip in settings]
    if len(set(slippages)) > 1:
        raise ValueError(f"Runs must use the same slippage ticks to compare ({', '.join(str(s) for s in slippages)})")
    modes = [_comparison_replay_mode(ROOT / "runs" / identity.hex, row) for identity, row in zip(body, records, strict=True)]
    if len(set(modes)) > 1:
        raise ValueError(f"Runs must use the same replay mode to compare ({', '.join(modes)})")
    return [
        {
            "id": identity.hex,
            "strategy": row["request"]["strategy"],
            "capital": cap,
            "slippage_ticks": slip,
            "replay_mode": mode,
            "parameters": _run_parameters(ROOT / "runs" / identity.hex, row),
            "comparison": row["comparison"],
        }
        for identity, row, (cap, slip), mode in zip(body, records, settings, modes, strict=True)
    ]


@app.post(PREFIX + "/exports", status_code=202)
def export(body: Export):
    source = ROOT / "runs" / body.run.hex
    record = result(body.run)
    if record["request"].get("selector") or record["request"].get("special_sessions"):
        raise HTTPException(422, "This strategy or session policy is research only")
    if record["status"] != "complete":
        raise HTTPException(422, "Run has incomplete evidence")
    if len(list((source / "plugins").glob("*.py"))) != 1:
        raise HTTPException(422, "Frozen Python strategy is unavailable")

    def work(identity, progress):
        progress("Verifying the tested strategy")
        receipt = export_run(ROOT, source, ROOT / "releases" / identity)
        return {"kind": "python", "export": identity, "script": receipt["script"], "permissions": {
            "orders_enabled": receipt.get("orders_enabled"), "live_enabled": receipt.get("live_enabled")}}
    return enqueue("export", {"run": body.run.hex}, work)


@app.get(PREFIX + "/exports/{identity}/script")
def script(identity: UUID):
    from research.data import digest
    folder = ROOT / "releases" / identity.hex
    receipt = read(folder / "release.json")
    scripts = list(folder.glob("*.py"))
    if len(scripts) != 1:
        raise ValueError("Expected exactly one exported strategy")
    name = scripts[0].name
    if Path(name).name != name or not name.endswith(".py"):
        raise ValueError("Invalid script name")
    path = folder / name
    if receipt.get("orders_enabled") is not False or receipt.get("live_enabled") is not False:
        raise ValueError("Research download requires an order-disabled Analyzer release")
    if receipt.get("script") != name:
        raise ValueError("Exported script name mismatch")
    if digest(path) != receipt["sha256"]:
        raise ValueError("Exported script has changed")
    return FileResponse(path, filename=name, media_type="text/x-python")


dist = Path(__file__).resolve().parents[1] / "dashboard" / "dist"
if (dist / "index.html").is_file():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=dist, html=True), name="dashboard")
