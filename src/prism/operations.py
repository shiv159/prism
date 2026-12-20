"""Local monitoring and verified snapshots of known mock application files."""

from contextlib import ExitStack, closing
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from . import streamtrade

# Never include virtual environments, credential files, arbitrary uploads or other backups.
ALLOWED = re.compile(
    r"(?:rehearsal\.json|strategies\.json|benchmark\.json|datasets/[a-f0-9]{16}\.csv|"
    r"(?:stream/)?terminal/(?:paper/)?[a-f0-9]{32}\.json|"
    r"sessions/[a-f0-9]{32}/(?:index\.json|mock-backup\.zip|result\.json|fixture\.duckdb|report\.html|shadow\.json|summary\.json|(?:trades|equity)\.parquet)|"
    r"(?:comparisons|walks|studies)/[a-f0-9]{32}/(?:report\.zip|index\.json|result\.json)|archive/fixtures-v1\.sqlite)"
)


def files(root):
    for directory in [
        "strategies.json",
        "benchmark.json",
        "rehearsal.json",
        "datasets",
        "terminal",
        "stream/terminal",
        "sessions",
        "walks",
        "comparisons",
        "studies",
        "archive",
    ]:
        base = root / directory
        for path in [base] if base.is_file() else base.rglob("*"):
            name = path.relative_to(root).as_posix()
            if (
                ALLOWED.fullmatch(name)
                and path.is_file()
                and path.resolve() == root.resolve() / name
                and not path.is_symlink()
            ):
                yield name, path


def restore(backup, destination):
    """Only restore trusted local backups into a new path. Never overwrite a session."""
    if destination.exists():
        raise ValueError("Restore destination exists")
    with TemporaryDirectory(dir=destination.parent) as temp, ZipFile(backup) as z:
        stage = Path(temp) / "restored"
        stage.mkdir()
        manifest = json.loads(z.read("manifest.json"))
        if (
            not manifest
            or len(z.namelist()) != len(manifest) + 1
            or set(z.namelist()) != set(manifest) | {"manifest.json"}
        ):
            raise ValueError("Invalid backup contents")
        for name, digest in manifest.items():
            if not ALLOWED.fullmatch(name):
                raise ValueError("Invalid backup path")
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = z.read(name)
            if sha256(payload).hexdigest() != digest:
                raise ValueError("Backup checksum mismatch")
            if name.endswith(".json"):
                json.loads(payload)
            target.write_bytes(payload)
            if name.endswith(".sqlite"):
                with closing(sqlite3.connect(target)) as db:
                    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                        raise ValueError("Cache integrity failed")
                    for key, digest, blob in db.execute(
                        "SELECT key,digest,payload FROM batches"
                    ):
                        if sha256(key.encode() + blob).hexdigest() != digest:
                            raise ValueError("Corrupt history batch")
                    if db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='studies'"
                    ).fetchone():
                        for key, digest, raw in db.execute(
                            "SELECT key,digest,payload FROM studies"
                        ):
                            if sha256((key + raw).encode()).hexdigest() != digest:
                                raise ValueError("Corrupt optimization result")
        stage.rename(destination)
        return len(manifest)


def snapshot(root):
    directory = root / "backups"
    directory.mkdir(exist_ok=True)
    key = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    with TemporaryDirectory(dir=directory) as work:
        folder = Path(work)
        archive = folder / "snapshot.zip"
        manifest = {}
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=1) as z:
            for name, path in files(root):
                if name.endswith(".sqlite"):
                    copy = folder / "archive.sqlite"
                    with (
                        closing(sqlite3.connect(path)) as db,
                        closing(sqlite3.connect(copy)) as out,
                    ):
                        db.backup(out)
                    path = copy
                payload = path.read_bytes()
                manifest[name] = sha256(payload).hexdigest()
                z.writestr(name, payload)
            z.writestr("manifest.json", json.dumps(manifest, sort_keys=True))
        count = restore(archive, folder / "verify")
        archive.rename(directory / (key + ".zip"))
        return dict(id=key, files=count, verified=True)


class Monitor:
    def __init__(self, root):
        self.root = root
        self.lock = Lock()
        self.log = root / "operations.jsonl"
        self.last = None

    def event(self, kind, **details):
        with self.lock:
            with self.log.open("a", encoding="utf8") as out:
                print(
                    json.dumps(
                        dict(
                            time=datetime.now(timezone.utc).isoformat(),
                            kind=kind,
                            **details,
                        ),
                        allow_nan=False,
                    ),
                    file=out,
                )

    def observe(self, feed):
        status = feed["state"]
        if self.last != status:
            self.last = status
            self.event("feed", state=status, connections=feed["connections"])

    def backup(self, app):
        with ExitStack() as stack:
            for lock in [app.lock, app.study_lock, app.market.control]:
                if not lock.acquire(False):
                    raise BlockingIOError
                stack.callback(lock.release)
            if app.market.client:
                raise BlockingIOError
            try:
                result = snapshot(self.root)
                self.event("restore verified", **result)
                return result
            except Exception:
                self.event("backup failed")
                raise

    def status(self, app):
        feed = app.market.snapshot()
        self.observe(feed)
        portfolio = feed["strategy"] or {}
        disk = shutil.disk_usage(self.root)
        checks = []

        def alert(condition, text):
            if condition:
                checks.append(text)

        alert(
            feed["state"] in ("Stale", "Reconnecting", "Held", "Unconfirmed"),
            "Check feed freshness and ownership before resuming.",
        )
        alert(
            portfolio.get("status")
            in ("Held", "History mismatch", "Unknown", "Rejected", "Unconfirmed"),
            "Stream is held. Reconcile paper orders.",
        )
        alert(disk.free < 2 * 1024**3, "Less than 2 GiB of local storage remains.")
        pending = 0
        for directory in ("terminal", "stream/terminal"):
            for path in (self.root / directory).glob("*.json"):
                try:
                    record = json.loads(path.read_bytes())
                    state = record.get("paper") or {}
                    mismatch = bool(state.get("pending")) or state.get(
                        "status"
                    ) not in (None, "Synced")
                    if directory == "stream/terminal" and "digest" in record:
                        mismatch |= record["digest"] != streamtrade.digest(record)
                    book = path.parent / "paper" / path.name
                    if book.exists() or state.get("confirmed"):
                        mismatch |= json.loads(book.read_bytes()) != state.get(
                            "confirmed", []
                        )
                    pending += int(mismatch)
                except (OSError, ValueError, AttributeError, TypeError):
                    pending += 1
        alert(pending > 0, "Unresolved or unreadable local paper records.")
        backups = sorted(
            (self.root / "backups").glob("*.zip"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        alert(not backups, "No verified workspace backup yet.")
        if backups:
            alert(
                datetime.now(timezone.utc).timestamp() - backups[0].stat().st_mtime
                > 86400 * 2,
                "Latest backup is older than 48 hours.",
            )
        bench = self.root / "benchmark.json"
        rehearsal = self.root / "rehearsal.json"
        with self.lock:
            lines = (
                self.log.read_text(encoding="utf8").splitlines()[-30:]
                if self.log.exists()
                else []
            )
        return dict(
            mode="MOCK",
            gate="HOLD",
            sdk=version("openalgo"),
            feed=feed["state"],
            ticks=feed["ticks"],
            risk=portfolio.get("risk"),
            open=len(portfolio.get("positions", [])),
            pending=pending,
            unfinished=len(streamtrade.history(self.root)),
            free_gib=round(disk.free / 1024**3, 2),
            backups=[p.stem for p in backups[:10]],
            alerts=checks,
            events=[json.loads(row) for row in reversed(lines)],
            rehearsal=json.loads(rehearsal.read_bytes())
            if rehearsal.exists()
            else None,
            benchmark=json.loads(bench.read_bytes()) if bench.exists() else None,
        )
