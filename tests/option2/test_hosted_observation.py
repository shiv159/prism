from hashlib import sha256
import json
from threading import Event
from types import SimpleNamespace

import pytest

from prism.hosted import observation
from prism.hosted.evidence import read_events
from tests.option2.test_hosted_policy import RULE, T, records


def host(tmp_path, monkeypatch):
    script = tmp_path / "uploads" / "renamed.py"
    script.parent.mkdir()
    script.write_bytes(b"reviewed")
    private = tmp_path / "private"
    private.mkdir()
    path = private / "approval.json"
    release, approval = records()
    approval.update(
        sha256=sha256(script.read_bytes()).hexdigest(),
        provider="test",
        adapter_version="1",
        host="http://127.0.0.1:5000",
        ws_endpoint="ws://127.0.0.1:8765",
        history_source="api",
    )
    path.write_text(json.dumps(approval))
    env = dict(
        PRISM_HOST_MODE="observe",
        PRISM_APPROVAL_FILE=str(path),
        PRISM_EVIDENCE_DIR=str(private),
        PRISM_ACCOUNT_ALIAS="fixture",
        PRISM_HOST_SCRIPT_ID="77",
        OPENALGO_API_KEY="private-test-value",
        OPENALGO_HOST=approval["host"],
        OPENALGO_WS_URL=approval["ws_endpoint"],
    )
    monkeypatch.setattr(observation, "time", lambda: T)
    return script, release, RULE, env


@pytest.mark.parametrize(
    "failure", ["digest", "identity", "endpoint", "upload", "sandbox"]
)
def test_block_before_sdk(tmp_path, monkeypatch, failure):
    args = host(tmp_path, monkeypatch)
    script, release, _, env = args
    monkeypatch.setattr(observation, "_sdk", lambda *_: pytest.fail("unexpected SDK"))
    if failure == "digest":
        script.write_bytes(b"edited")
    elif failure == "identity":
        env["PRISM_HOST_SCRIPT_ID"] = "other"
    elif failure == "endpoint":
        env["OPENALGO_WS_URL"] = "ws://example.org:80"
    elif failure == "upload":
        env["PRISM_EVIDENCE_DIR"] = str(script.parent)
    else:
        release["purpose"] = "sandbox"
    with pytest.raises(ValueError):
        observation.observe(*args)


def test_observation_revoked(tmp_path, monkeypatch):
    args = host(tmp_path, monkeypatch)
    private = tmp_path / "private"
    closed = Event()
    connection = SimpleNamespace(close=lambda: None)

    def subscribe(instruments, on_data_received):
        assert instruments == [{"symbol": "NIFTY", "exchange": "NSE_INDEX"}]
        (private / "approval.json").write_text("{}")
        return True

    feed = SimpleNamespace(
        client=connection,
        on_error=lambda f: None,
        on_disconnect=lambda f: None,
        connect=lambda: True,
        subscribe_ltp=subscribe,
        disconnect=closed.set,
    )
    monkeypatch.setattr(
        observation, "_sdk", lambda *_: (SimpleNamespace(client=connection), feed)
    )
    with pytest.raises(RuntimeError):
        observation.observe(*args)
    assert closed.is_set()
    (tape,) = private.glob("*.jsonl")
    events = read_events(tape)
    assert events[0]["bucket_clock"] == "sdk_timestamp"
    assert events[-1]["type"] == "halt"
    assert "private-test-value" not in tape.read_text()


def test_bounded_history():
    blocked = Event()
    try:
        with pytest.raises(TimeoutError):
            observation._bounded(blocked.wait, seconds=0.01)
    finally:
        blocked.set()


def test_sdk_clocks_are_separate():
    from prism.core.context import DataRequirements
    from prism.hosted.feed import iter_closed_bars

    def subscribe(instruments, on_data_received):
        on_data_received(
            dict(
                symbol="NIFTY",
                exchange="NSE_INDEX",
                data=dict(timestamp=T * 1000, ltt=T - 2, ltp=22000),
            )
        )
        on_data_received({"type": "disconnect"})
        return True

    feed = SimpleNamespace(bucket_clock="sdk_timestamp", subscribe_ltp=subscribe)
    tape = []
    assert not list(iter_closed_bars(feed, DataRequirements(), lambda: T + 0.25, tape))
    tick = tape[0]
    assert tick["ts"] == T
    assert tick["adapter_ts"] == T * 1000
    assert tick["exchange_ts"] == T - 2
    assert tick["receipt_ts"] == T + 0.25


@pytest.mark.parametrize("enabled", [True, False, "true", None])
def test_scheduled_analyzer_binding(tmp_path, monkeypatch, enabled):
    import openalgo

    script, release, rule, env = host(tmp_path, monkeypatch)
    monkeypatch.setattr(observation.Path, "home", lambda: tmp_path)
    folder = tmp_path / ".prism" / "observations" / script.stem
    folder.mkdir(parents=True)
    (folder / "approval.json").write_bytes(
        (tmp_path / "private" / "approval.json").read_bytes()
    )
    closed = Event()
    client = SimpleNamespace(
        analyzerstatus=lambda: {"status": "success", "data": {"analyze_mode": enabled}},
        client=SimpleNamespace(close=closed.set),
    )
    monkeypatch.setattr(openalgo, "api", lambda **kw: client)
    calls = []
    monkeypatch.setattr(observation, "observe", lambda *args: calls.append(args))
    env["STRATEGY_ID"] = script.stem
    if enabled is True:
        observation.scheduled(script, release, rule, env)
        (call,) = calls
        assert call[-1]["PRISM_HOST_SCRIPT_ID"] == script.stem
        assert call[-1]["PRISM_EVIDENCE_DIR"] == str(folder)
    else:
        with pytest.raises(ValueError, match="Analyzer required"):
            observation.scheduled(script, release, rule, env)
        assert not calls
    assert closed.is_set()


def test_scheduled_rejects_wrong_script(tmp_path, monkeypatch):
    script, release, rule, env = host(tmp_path, monkeypatch)
    env["STRATEGY_ID"] = "../renamed"
    with pytest.raises(ValueError, match="identity"):
        observation.scheduled(script, release, rule, env)
