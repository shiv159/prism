"""Operator-bound read-only observation using OpenAlgo 2.4.1 market data."""

from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from queue import Empty, Queue
import re
from threading import Event, Thread
from time import monotonic, time
from urllib.parse import urlsplit
from uuid import uuid4

from prism.hosted.evidence import EvidenceWriter
from prism.hosted.policy import check_host_policy
from prism.hosted.runtime import _run


def _bounded(call, seconds=15):
    # An SDK timeout alone cannot bound a stalled connection or shutdown.
    result = Queue(maxsize=1)

    def worker():
        try:
            result.put((True, call()))
        except Exception:
            result.put((False, None))

    Thread(target=worker, daemon=True).start()
    try:
        ok, value = result.get(timeout=seconds)
    except Empty:
        raise TimeoutError("Market data timeout") from None
    if not ok:
        raise RuntimeError("Market data unavailable")
    return value


def _endpoint(raw, schemes):
    parts = urlsplit(raw)
    if (
        parts.scheme not in schemes
        or parts.hostname not in ("localhost", "127.0.0.1", "::1")
        or not parts.port
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or any(c.isspace() for c in raw)
    ):
        raise ValueError("Invalid local market endpoint")
    return raw.rstrip("/")


def _sdk(key, host, ws):
    from openalgo.data import DataAPI
    from openalgo.feed import FeedAPI

    return (
        DataAPI(key, host=host, timeout=5),
        FeedAPI(key, host=host, ws_url=ws, auto_reconnect=False, verbose=False),
    )


class Observation:
    bucket_clock = "sdk_timestamp"

    def __init__(self, approval, env, authority):
        host = _endpoint(env["OPENALGO_HOST"], ("http", "https"))
        self.ws_endpoint = _endpoint(env["OPENALGO_WS_URL"], ("ws", "wss"))
        self.provider = approval["provider"]
        self.adapter_version = approval["adapter_version"]
        self.source = approval["history_source"]
        if (
            host != approval["host"]
            or self.ws_endpoint != approval["ws_endpoint"]
            or self.source not in ("api", "db")
            or not all(
                re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", item)
                for item in (self.provider, self.adapter_version)
            )
            or not env["OPENALGO_API_KEY"].strip()
        ):
            raise ValueError("Unapproved market data configuration")
        self.calendar = approval.get("previous_sessions", {})
        self.authority = authority
        self.stopped = Event()
        self.failed = Event()
        self.last = monotonic()
        self.data, self.feed = _sdk(env["OPENALGO_API_KEY"], host, self.ws_endpoint)

    def previous_sessions(self, day, count):
        return [date.fromisoformat(d) for d in self.calendar[day.isoformat()]]

    def check(self):
        if self.failed.is_set() or self.stopped.is_set():
            raise RuntimeError("Observation interrupted")
        self.authority()

    def _watch(self):
        while not self.stopped.wait(1):
            try:
                self.check()
                if monotonic() - self.last >= 180:
                    raise TimeoutError("Feed silence")
            except Exception:
                self.failed.set()
                self.close()
                return

    def subscribe_ltp(self, instruments, on_data_received):
        def receive(message):
            self.last = monotonic()
            on_data_received(message)

        def fail(*_):
            self.failed.set()

        self.feed.on_disconnect(fail)
        self.feed.on_error(fail)
        self.check()
        if _bounded(self.feed.connect) is not True:
            return False
        self.check()
        Thread(target=self._watch, daemon=True).start()
        return (
            _bounded(
                lambda: self.feed.subscribe_ltp(instruments, on_data_received=receive)
            )
            is True
        )

    def history(self, **kwargs):
        self.check()
        frame = _bounded(lambda: self.data.history(source=self.source, **kwargs))
        self.check()
        if isinstance(frame, dict):
            raise RuntimeError("History unavailable")
        return frame

    def close(self):
        if self.stopped.is_set():
            return
        self.stopped.set()
        try:
            _bounded(self.feed.disconnect, 5)
        finally:
            self.feed.client.close()
            self.data.client.close()


def observe(script, release, rule, env):
    if env.get("PRISM_HOST_MODE") != "observe" or release["purpose"] != "observe":
        raise ValueError("Observation only")
    upload = script.resolve(strict=True).parent
    approval_file = Path(env["PRISM_APPROVAL_FILE"])
    evidence = Path(env["PRISM_EVIDENCE_DIR"])
    for path in (approval_file, evidence):
        if not path.is_absolute() or path.resolve(strict=True).is_relative_to(upload):
            raise ValueError("Private host paths required")
    approved = approval_file.read_bytes()
    approval = json.loads(approved)
    installed = dict(
        release,
        sha256=sha256(script.read_bytes()).hexdigest(),
        host_script_id=env["PRISM_HOST_SCRIPT_ID"],
        account_alias=env["PRISM_ACCOUNT_ALIAS"],
    )

    def authority():
        if approval_file.read_bytes() != approved:
            raise ValueError("Approval changed")
        if check_host_policy(installed, approval, time()) != "observe":
            raise ValueError("Observation denied")

    authority()
    with EvidenceWriter(evidence / f"{uuid4().hex}.jsonl") as recorder:
        client = Observation(approval, env, authority)
        try:
            _run(installed, rule, approval, client, time, recorder)
        except Exception:
            if recorder.failed:
                raise
            recorder.append(
                dict(type="halt", reason="observation_interrupted", available_ts=time())
            )
        else:
            return
        finally:
            client.close()
    raise RuntimeError("Observation interrupted")


def scheduled(script, release, rule, env):
    """Bind OpenAlgo's renamed upload to a private per-strategy approval."""
    sid = env["STRATEGY_ID"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", sid) or script.stem != sid:
        raise ValueError("Invalid OpenAlgo identity")
    root = Path.home() / ".prism" / "observations" / sid
    path = root / "approval.json"
    approval = json.loads(path.read_bytes())
    host = _endpoint(env["OPENALGO_HOST"], ("http", "https"))
    if host != approval["host"]:
        raise ValueError("Host mismatch")
    from openalgo import api

    client = api(api_key=env["OPENALGO_API_KEY"], host=host, timeout=5)
    try:
        status = _bounded(client.analyzerstatus)
        if status.get("status") != "success" or status["data"]["analyze_mode"] is not True:
            raise ValueError("Analyzer required")
    finally:
        client.client.close()
    observe(script, release, rule, dict(
        env, PRISM_HOST_MODE="observe", PRISM_HOST_SCRIPT_ID=sid,
        PRISM_ACCOUNT_ALIAS=approval["account_alias"], PRISM_APPROVAL_FILE=str(path),
        PRISM_EVIDENCE_DIR=str(root), OPENALGO_WS_URL=approval["ws_endpoint"],
    ))
