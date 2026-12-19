"""Loopback-only research workspace. No external services or credentials."""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from uuid import uuid4
from tempfile import TemporaryDirectory

from waitress import serve
from .demo import run
from . import native, strategies

WEB = Path(__file__).with_name("web")
DEFAULT = dict(strategy="both", capital=20000, lots=1, rr=2, slip=0.05)


def validate(options):
    if not isinstance(options, dict) or set(options) != set(DEFAULT):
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
        self.library = strategies.Library(self.root.parent)
        self.lock = Lock()

    def history(self, futures=False):
        items = []
        for path in self.root.glob("*/result.json"):
            if re.fullmatch("[0-9a-f]{32}", path.parent.name):
                row = json.loads(path.read_text(encoding="utf8"))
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
                result = run(Path(tmp), profile=profile, **options)
                result["shadow"] = json.loads((folder / "shadow.json").read_text())
            result.update(id=key, created=datetime.now(timezone.utc).isoformat())
            data = json.dumps(
                result, default=datetime.isoformat, allow_nan=False
            ).encode()
            (folder / "result.json").write_bytes(data)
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
        ):
            if (
                env.get("HTTP_ORIGIN") != "http://" + host
                or env.get("CONTENT_TYPE") != "application/json"
            ):
                return reply("403 Forbidden")
            if not self.lock.acquire(False):
                return reply("409 Conflict")
            try:
                length = int(env.get("CONTENT_LENGTH") or 0)
                if not 0 < length <= 1024:
                    return reply("400 Bad Request")
                options = json.loads(env["wsgi.input"].read(length))
                if path == "/profiles":

                    def check(settings, futures):
                        (native.validate if futures else validate)(settings)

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
                self.lock.release()
        if env["REQUEST_METHOD"] != "GET":
            return reply("405 Method Not Allowed")
        if path == "/profiles":
            return reply(
                "200 OK", json.dumps(list(self.library.read().values())).encode()
            )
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
            "/playback.js",
        ):
            name, mime = {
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
    serve(app, host="127.0.0.1", port=8731, max_request_body_size=4096)
