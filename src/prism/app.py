"""Loopback-only research workspace. No external services or credentials."""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from . import longrun, walk, wire, dhan, archive, operations
from uuid import uuid4
from tempfile import TemporaryDirectory

from waitress import serve
from .demo import run
from . import native, strategies, terminal, allocation
from .history import Catalog, encode

WEB = Path(__file__).with_name("web")
DEFAULT = dict(strategy="both", capital=20000, lots=1, rr=2, slip=0.05)


SELECTION = dict(dataset="sample", first="2026-03-10", last="2026-03-10")


def validate(options):
    if not isinstance(options, dict) or set(options) not in (
        set(DEFAULT),
        set(DEFAULT) | set(SELECTION),
        set(DEFAULT) | {"loss", "limit"},
        set(DEFAULT) | set(SELECTION) | {"loss", "limit"},
    ):
        raise ValueError
    for key, maximum in (("loss", 1000000), ("limit", 100)):
        v = options.get(key, 0)
        if type(v) is not int or not 0 <= v <= maximum:
            raise ValueError
    if options["strategy"] not in ("atm", "otm", "both"):
        raise ValueError
    for field, lo, hi in [
        ("capital", 1000, 10000000),
        ("lots", 1, 10),
        ("rr", 0.5, 5),
        ("slip", 0, 5),
    ]:
        value = options[field]
        if type(value) not in (int, float) or not lo <= value <= hi:
            raise ValueError
    if (
        type(options["lots"]) is not int
        or abs(options["slip"] * 20 - round(options["slip"] * 20)) > 1e-8
    ):
        raise ValueError


class Workspace:
    def __init__(self, root):
        self.root = Path(root) / "sessions"
        self.root.mkdir(parents=True, exist_ok=True)
        self.comparisons = self.root.parent / "comparisons"
        self.library = strategies.Library(self.root.parent)
        self.catalog = Catalog(self.root.parent)
        self.lock = Lock()
        self.ops_lock = Lock()
        self.monitor = operations.Monitor(self.root.parent)
        self.study_lock = Lock()
        self.walks = self.root.parent / "walks"
        self.studies = self.root.parent / "studies"
        self.market = wire.Market(self.root.parent)
        self.desk = terminal.Desk(self.root.parent, self.catalog, self.library)

    def history(self, futures=False):
        items = []
        for path in self.root.glob("*/result.json"):
            if re.fullmatch("[0-9a-f]{32}", path.parent.name):
                index = path.with_name("index.json")
                row = json.loads(
                    (index if index.exists() else path).read_text(encoding="utf8")
                )
                if ("market" in row["summary"]) != futures:
                    continue
                items.append({key: row[key] for key in ("id", "created", "summary")})
        return sorted(items, key=lambda r: r["created"], reverse=True)

    def execute(self, options, futures=False, profile=None):
        (native.validate if futures else validate)(options)
        key = uuid4().hex
        with TemporaryDirectory(dir=self.root) as tmp:
            folder = Path(tmp) / "mock"
            if futures:
                result = native.research(folder, options, profile)
            else:
                selection = {k: options.get(k, v) for k, v in SELECTION.items()}
                frame = self.catalog.select(*selection.values())
                result = run(
                    Path(tmp),
                    profile=profile,
                    frame=frame,
                    selection=selection,
                    loss=options.get("loss", 0),
                    limit=options.get("limit", 0),
                    **{k: options[k] for k in DEFAULT},
                )
                result["shadow"] = json.loads((folder / "shadow.json").read_text())
            result.update(id=key, created=datetime.now(timezone.utc).isoformat())
            data = json.dumps(
                result, default=datetime.isoformat, allow_nan=False
            ).encode()
            (folder / "result.json").write_bytes(data)
            (folder / "index.json").write_text(
                json.dumps({k: result[k] for k in ("id", "created", "summary")}),
                encoding="utf8",
            )
            folder.rename(self.root / key)
        return data

    def __call__(self, env, start):
        def reply(code, data=b"", mime="application/json", extra=()):
            start(
                code,
                [
                    ("Content-Type", mime),
                    ("Cache-Control", "no-store"),
                    ("X-Content-Type-Options", "nosniff"),
                    (
                        "Content-Security-Policy",
                        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                    ),
                    *extra,
                ],
            )
            return [data]

        path = env["PATH_INFO"]
        host = env.get("HTTP_HOST", "")
        if not re.fullmatch(r"(localhost|127\.0\.0\.1)(:\d+)?", host):
            return reply("403 Forbidden")
        if env["REQUEST_METHOD"] == "POST" and path in (
            "/runs",
            "/research",
            "/profiles",
            "/profiles/run",
            "/comparisons",
            "/walks",
            "/studies",
            "/ops/backup",
            "/archive",
            "/dhan",
            "/market",
            "/simulation",
            "/datasets/csv",
            "/datasets/parquet",
        ):
            if env.get("HTTP_ORIGIN") != "http://" + host or env.get(
                "CONTENT_TYPE"
            ) != (
                "application/octet-stream"
                if path.startswith("/datasets/")
                else "application/json"
            ):
                return reply("403 Forbidden")
            lock = (
                self.study_lock
                if path in ("/studies", "/walks", "/archive")
                else self.lock
            )
            if path == "/market":
                lock = self.market.control
            if path == "/ops/backup":
                lock = self.ops_lock
            if not lock.acquire(False):
                return reply("409 Conflict")
            try:
                length = int(env.get("CONTENT_LENGTH") or 0)
                if path.startswith("/datasets/"):
                    if not 0 < length <= 2097152:
                        return reply("413 Payload Too Large")
                    raw = env["wsgi.input"].read(length)
                    try:
                        key = self.catalog.add(raw, path.split("/")[-1])
                    except ValueError as error:
                        return reply(
                            "400 Bad Request",
                            json.dumps({"error": str(error)}).encode(),
                        )
                    return reply("201 Created", json.dumps({"id": key}).encode())
                if not 0 < length <= 1024:
                    return reply("400 Bad Request")
                options = json.loads(env["wsgi.input"].read(length))
                if path == "/ops/backup":
                    if options != {}:
                        raise ValueError
                    try:
                        result = self.monitor.backup(self)
                    except BlockingIOError:
                        return reply("409 Conflict")
                    return reply("201 Created", json.dumps(result).encode())
                if path == "/archive":
                    report = archive.Archive(self.root.parent / "archive").prepare(
                        options
                    )
                    return reply("201 Created", json.dumps(report).encode())
                if path == "/dhan":
                    if not isinstance(options, dict) or set(options) != {
                        "first",
                        "last",
                    }:
                        raise ValueError
                    frame = dhan.download(**options)
                    key = self.catalog.add(encode(frame, "csv"), "csv")
                    return reply(
                        "201 Created",
                        json.dumps(dict(id=key, rows=len(frame))).encode(),
                    )
                if path == "/walks":
                    return reply("201 Created", walk.study(self.walks, options))
                if path == "/studies":
                    return reply("201 Created", longrun.study(self.studies, options))
                if path == "/comparisons":
                    return reply(
                        "201 Created",
                        allocation.compare(
                            self.comparisons, options, self.library, self.catalog
                        ),
                    )
                if path == "/market":
                    try:
                        snapshot = self.market.command(options)
                    except ValueError:
                        self.monitor.event("feed command blocked")
                        raise
                    self.monitor.event(
                        "feed " + options["action"], state=snapshot["state"]
                    )
                    return reply(
                        "200 OK", json.dumps(snapshot, allow_nan=False).encode()
                    )
                if path == "/simulation":
                    try:
                        state = self.desk.command(options)
                    except terminal.Conflict:
                        return reply("409 Conflict")
                    return reply("200 OK", json.dumps(state, allow_nan=False).encode())
                if path == "/profiles":

                    def check(settings, futures):
                        (native.validate if futures else validate)(settings)
                        if not futures and "dataset" in settings:
                            self.catalog.select(*(settings[k] for k in SELECTION))

                    return reply(
                        "201 Created",
                        json.dumps(self.library.save(options, check)).encode(),
                    )
                if path == "/profiles/run":
                    if not isinstance(options, dict) or set(options) != {
                        "id",
                        "revision",
                    }:
                        raise ValueError
                    profile = self.library.resolve(options["id"], options["revision"])
                    if not profile["enabled"]:
                        return reply("409 Conflict")
                    return reply(
                        "201 Created",
                        self.execute(
                            profile["settings"], profile["kind"] == "futures", profile
                        ),
                    )
                return reply("201 Created", self.execute(options, path == "/research"))
            except ValueError:
                return reply("400 Bad Request")
            except Exception:
                logging.exception("Mock replay failed")
                return reply("500 Internal Server Error")
            finally:
                lock.release()
        if env["REQUEST_METHOD"] != "GET":
            return reply("405 Method Not Allowed")
        if path == "/profiles":
            return reply(
                "200 OK", json.dumps(list(self.library.read().values())).encode()
            )
        if path == "/datasets":
            return reply("200 OK", json.dumps(self.catalog.list()).encode())
        export = re.fullmatch(r"/datasets/(sample|[0-9a-f]{16})[.](csv|parquet)", path)
        if export:
            try:
                body = encode(self.catalog.read(export[1]), export[2])
            except ValueError:
                return reply("404 Not Found")
            return reply(
                "200 OK",
                body,
                "application/octet-stream",
                [
                    (
                        "Content-Disposition",
                        f'attachment; filename="mock-{export[1]}.{export[2]}"',
                    )
                ],
            )
        if path == "/ops/state":
            return reply(
                "200 OK",
                json.dumps(self.monitor.status(self), allow_nan=False).encode(),
            )
        if path == "/market":
            feed = self.market.snapshot()
            self.monitor.observe(feed)
            return reply("200 OK", json.dumps(feed, allow_nan=False).encode())
        if path == "/streams":
            return reply(
                "200 OK",
                json.dumps(wire.streamtrade.history(self.root.parent)).encode(),
            )
        if path == "/simulation":
            with self.lock:
                return reply("200 OK", json.dumps(self.desk.history()).encode())
        collections = {
            "walks": self.walks,
            "studies": self.studies,
            "comparisons": self.comparisons,
        }
        collection = path.split("/")[1] if path.startswith("/") else ""
        reports = collections.get(collection)
        if reports and path == "/" + collection:
            saved = [
                json.loads(p.read_text(encoding="utf8"))
                for p in reports.glob("*/index.json")
            ]
            return reply(
                "200 OK",
                json.dumps(
                    sorted(saved, key=lambda x: x["created"], reverse=True)
                ).encode(),
            )
        report = re.fullmatch(
            r"/(?:walks|studies|comparisons)/([a-f0-9]{32})(/download)?", path
        )
        if report:
            directory = reports / report[1]
            if not (directory / "result.json").exists():
                return reply("404 Not Found")
            if report[2]:
                return reply(
                    "200 OK",
                    (directory / "report.zip").read_bytes(),
                    "application/zip",
                    [
                        (
                            "Content-Disposition",
                            f'attachment; filename="{"study" if collection != "comparisons" else "allocation"}-{report[1][:8]}.zip"',
                        )
                    ],
                )
            return reply("200 OK", (directory / "result.json").read_bytes())
        if path == "/health":
            return reply("200 OK", b'{"mode":"mock","status":"ok"}')
        if path in (
            "/",
            "/app.js",
            "/style.css",
            "/futures",
            "/futures.js",
            "/strategies",
            "/strategies.js",
            "/data",
            "/data.js",
            "/picker.js",
            "/playback.js",
            "/terminal",
            "/ops",
            "/ops.js",
            "/market.js",
            "/terminal.js",
            "/walk",
            "/stress",
            "/stress.js",
            "/portfolio",
            "/portfolio.js",
            "/portfolio.css",
            "/terminal.css",
        ):
            name, mime = {
                "/walk": ("walk.html", "text/html"),
                "/stress": ("stress.html", "text/html"),
                "/stress.js": ("stress.js", "text/javascript"),
                "/portfolio": ("portfolio.html", "text/html"),
                "/portfolio.js": ("portfolio.js", "text/javascript"),
                "/portfolio.css": ("portfolio.css", "text/css"),
                "/terminal": ("terminal.html", "text/html"),
                "/ops": ("ops.html", "text/html"),
                "/ops.js": ("ops.js", "text/javascript"),
                "/market.js": ("market.js", "text/javascript"),
                "/terminal.js": ("terminal.js", "text/javascript"),
                "/terminal.css": ("terminal.css", "text/css"),
                "/data": ("data.html", "text/html"),
                "/data.js": ("data.js", "text/javascript"),
                "/picker.js": ("picker.js", "text/javascript"),
                "/strategies": ("strategies.html", "text/html"),
                "/playback.js": ("playback.js", "text/javascript"),
                "/strategies.js": ("strategies.js", "text/javascript"),
                "/futures": ("futures.html", "text/html"),
                "/futures.js": ("futures.js", "text/javascript"),
                "/": ("index.html", "text/html"),
                "/app.js": ("app.js", "text/javascript"),
                "/style.css": ("style.css", "text/css"),
            }[path]
            return reply("200 OK", (WEB / name).read_bytes(), mime + "; charset=utf-8")
        if path in ("/runs", "/research"):
            return reply(
                "200 OK", json.dumps(self.history(path == "/research")).encode()
            )
        match = re.fullmatch(r"/runs/([a-f0-9]{32})(/download)?", path)
        if match:
            folder = self.root / match[1]
            if (folder / "result.json").is_file():
                if match[2]:
                    return reply(
                        "200 OK",
                        (folder / "mock-backup.zip").read_bytes(),
                        "application/zip",
                        [
                            (
                                "Content-Disposition",
                                f'attachment; filename="prism-{match[1][:8]}.zip"',
                            )
                        ],
                    )
                return reply("200 OK", (folder / "result.json").read_bytes())
        return reply("404 Not Found")


if __name__ == "__main__":
    root = os.getenv("PRISM_DATA_DIR") or (
        "C:/trading/prism-data" if os.name == "nt" else Path.home() / ".prism-data"
    )
    app = Workspace(root)
    if not app.history():
        app.execute(DEFAULT)
    print("PRISM mock workspace: http://127.0.0.1:8731", flush=True)
    serve(app, host="127.0.0.1", port=8731, max_request_body_size=2097153)
