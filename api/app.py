"""Loopback dashboard API. All writable state belongs to the research root."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Literal
import json
import os
from contextlib import asynccontextmanager
from uuid import uuid4, UUID

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, model_validator

from prism.backtest.selection import validate_selector_target

from research.data import bounds, create_snapshot, publish, snapshot
from research.experiments import experiment
from research.optimize import DEFAULT_WEIGHTS, validate_weights
from research.service import catalog, cli, export_run, read, run_backtest, trade_rows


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
    yield


app = FastAPI(title="Prism Research", lifespan=lifespan)
pool = ThreadPoolExecutor(max_workers=1)
job_lock = Lock()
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
    if request.method == "POST" and request.headers.get("content-type", "").split(";")[0] != "application/json":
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
    entry_until: str = Field(pattern=r"^\d\d:\d\d$")
    exit_at: str = Field(pattern=r"^\d\d:\d\d$")
    square_off_cutoff: str = Field(pattern=r"^\d\d:\d\d$")


class Run(Period):
    strategy: str = Field(pattern=r"^[A-Za-z0-9_-]+$")
    dataset: str = Field(pattern=r"^[a-f0-9]{64}$")
    parameters: dict[str, float | int] = Field(default_factory=dict, max_length=24)
    selector: Selector | None = None
    special_sessions: dict[str, SessionCutoffs] = Field(default_factory=dict, max_length=64)


class Experiment(BaseModel):
    run: Run
    grid: dict[str, list[float | int]] = Field(max_length=12)
    weights: dict[str, float] = Field(default_factory=lambda: DEFAULT_WEIGHTS.copy())
    minimum_trades: int = Field(default=30, ge=1)
    maximum_drawdown: float = Field(default=25, gt=0, le=100)
    walk_forward: bool = False
    open_holdout: bool = False


class Export(BaseModel):
    run: UUID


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
            progress(f"Download batch {n}/{len(windows)} Â· {first} to {last}")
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
    if body.strategy not in {row["id"] for row in catalog()}:
        raise ValueError("Unknown strategy")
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
def trades(identity: UUID, offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=500)):
    rows = trade_rows(ROOT / "runs" / identity.hex)
    return {"total": len(rows), "rows": rows[offset:offset + limit]}


@app.get(PREFIX + "/runs/{identity}/closed-equity")
def closed_equity(identity: UUID):
    folder = ROOT / "runs" / identity.hex
    if not (folder / "finished.json").is_file():
        raise FileNotFoundError(folder)
    from research.service import closed_trade_equity

    return closed_trade_equity(trade_rows(folder))


@app.get(PREFIX + "/runs/{identity}/bars")
def bars(identity: UUID, trade: int = Query(ge=0)):
    from research.charts import candles
    return candles(ROOT, ROOT / "runs" / identity.hex, trade)


def _comparison_settings(folder: Path, record: dict) -> tuple[float, int]:
    from math import isfinite

    capital = slippage = None
    is_yaml = "strategies" in record["comparison"]
    primary = folder / "output" / ("manifest.json" if is_yaml else "prepared.json")
    sources = []
    if primary.is_file():
        sources.append(read(primary))
    if is_yaml:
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
        raise ValueError("Compare YAML runs separately from Python plugin runs")
    settings = [_comparison_settings(ROOT / "runs" / identity.hex, row) for identity, row in zip(body, records, strict=True)]
    capitals = [cap for cap, _ in settings]
    if len(set(capitals)) > 1:
        raise ValueError(f"Runs must use the same starting capital to compare ({', '.join(str(c) for c in capitals)})")
    slippages = [slip for _, slip in settings]
    if len(set(slippages)) > 1:
        raise ValueError(f"Runs must use the same slippage ticks to compare ({', '.join(str(s) for s in slippages)})")
    return [
        {
            "id": identity.hex,
            "strategy": row["request"]["strategy"],
            "capital": cap,
            "slippage_ticks": slip,
            "comparison": row["comparison"],
        }
        for identity, row, (cap, slip) in zip(body, records, settings, strict=True)
    ]


@app.post(PREFIX + "/exports", status_code=202)
def export(body: Export):
    source = ROOT / "runs" / body.run.hex
    record = result(body.run)
    if record["request"].get("selector") or record["request"].get("special_sessions"):
        raise HTTPException(422, "This strategy or session policy is research only")
    if record["status"] != "complete":
        raise HTTPException(422, "Run has incomplete evidence")
    def work(identity, progress):
        progress("Verifying the tested strategy")
        receipt = export_run(ROOT, source, ROOT / "releases" / identity)
        return {"export": identity, "script": receipt["script"], "permissions": {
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
    if receipt.get("script") and receipt["script"] != name:
        raise ValueError("Exported script name mismatch")
    if digest(path) != receipt["sha256"]:
        raise ValueError("Exported script has changed")
    return FileResponse(path, filename=name, media_type="text/x-python")


dist = Path(__file__).resolve().parents[1] / "dashboard" / "dist"
if (dist / "index.html").is_file():
    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=dist, html=True), name="dashboard")
