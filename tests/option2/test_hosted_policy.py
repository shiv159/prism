from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from prism.core.registry import load_strategy_registry
from prism.hosted.evidence import EvidenceWriter, read_events
from prism.hosted.policy import check_host_policy
from prism.hosted.runtime import run_hosted

T = int(datetime.fromisoformat("2026-12-23T09:15:00+05:30").timestamp())
RULE = load_strategy_registry(Path("config/strategies.yaml")).strategies[0]


def records(purpose="observe"):
    shared = dict(
        purpose=purpose,
        config_fingerprint="a" * 64,
        run_manifest_sha256="b" * 64,
        comparison_sha256="c" * 64,
    )
    q = dict(
        shared,
        issued_ts=T,
        expires_ts=T + 5000,
        evidence_sha256="d" * 64,
        gates=dict(
            offline_4a="PASS", historical="PASS", A="PASS", B="PASS", C="PASS", D="PASS"
        ),
    )
    release = dict(
        shared,
        qualification=q,
        offline_only=True,
        live_enabled=False,
        origin_run_id="run",
        strategy_id=RULE.id,
        decision_status="CANDIDATE",
    )
    approval = dict(
        purpose=purpose,
        config_fingerprint=shared["config_fingerprint"],
        sha256="f" * 64,
        host_script_id="77",
        account_alias="fixture",
        live_enabled=False,
    )
    if purpose == "sandbox":
        approval.update(rms_ids={"CE": 1, "PE": 2}, rms_config_digest="e" * 64)
    release.update(approval)
    approval.update(permitted_dates=["2026-12-23"], expires_ts=T + 4000)
    return release, approval


def test_offline_cannot_upgrade(monkeypatch):
    release, approval = records()
    del release["qualification"]
    for key in ("OPENALGO_API_KEY", "OPENALGO_HOST", "OPENALGO_WS_URL"):
        monkeypatch.setenv(key, "fixture")
    with pytest.raises(ValueError):
        run_hosted(release, RULE, approval, object(), lambda: T, [])


def test_expired_approval():
    with pytest.raises(ValueError):
        check_host_policy(*records(), T + 4000)


def test_host_renamed_file():
    release, approval = records()
    release["filename"] = "other.py"
    assert check_host_policy(release, approval, T) == "observe"


def test_missing_host_identity():
    release, approval = records()
    del release["host_script_id"]
    with pytest.raises(ValueError):
        check_host_policy(release, approval, T)


def test_unapproved_digest():
    release, approval = records()
    approval["sha256"] = "0" * 64
    with pytest.raises(ValueError):
        check_host_policy(release, approval, T)


def test_sandbox_gates():
    release, approval = records("sandbox")
    assert check_host_policy(release, approval, T) == "sandbox"
    release["qualification"]["gates"]["C"] = "UNMEASURED"
    with pytest.raises(ValueError):
        check_host_policy(release, approval, T)


class Fixture:
    offline_fixture = True
    ws_endpoint = "ws://127.0.0.1:8765"
    provider = "fixture"
    adapter_version = "1"
    bucket_clock = "adapter_wall"
    now = T + 900
    closed = False

    def subscribe_ltp(self, instruments, on_data_received):
        self.receive = on_data_received
        on_data_received(
            dict(symbol="NIFTY", exchange="NSE_INDEX", timestamp=self.now, ltp=22026)
        )

    def clock(self):
        if getattr(self, "warmups", 0):
            self.warmups -= 1
            return self.now
        if getattr(self, "processing", False):
            self.processing = False
            self.now = T + 960
            self.receive(
                dict(
                    symbol="NIFTY", exchange="NSE_INDEX", timestamp=self.now, ltp=22026
                )
            )
            self.receive({"type": "disconnect"})
            return T + 900
        return self.now

    def history(self, **kwargs):
        self.warmups = 15
        self.processing = True
        return pd.DataFrame(
            [[22000] * 4] * 15,
            columns="open high low close".split(),
            index=pd.to_datetime(range(T, T + 900, 60), unit="s", utc=True),
        )

    def close(self):
        self.closed = True


def test_observe_no_order_client():
    release, approval = records()
    feed = Fixture()
    rows = []
    run_hosted(release, RULE, approval, feed, feed.clock, rows)
    assert feed.closed
    assert rows[-1]["reason"] == "reconnect"
    assert [r["signal"]["side"] for r in rows if r["type"] == "decision"] == ["CE"]


def test_restart_tape(tmp_path):
    release, approval = records()
    decisions = []
    for name in ("start", "restart"):
        feed = Fixture()
        with EvidenceWriter(tmp_path / name) as writer:
            run_hosted(release, RULE, approval, feed, feed.clock, writer)
        rows = read_events(tmp_path / name)
        decisions.append([r["decision_id"] for r in rows if r["type"] == "decision"])
    assert len(decisions[0]) == 1 and decisions[0] == decisions[1]


def test_expiry_during_feed():
    release, approval = records()
    approval["expires_ts"] = T + 960
    feed = Fixture()
    rows = []
    run_hosted(release, RULE, approval, feed, feed.clock, rows)
    assert rows[-1]["reason"] == "authority_expired"
    assert not any(r["type"] == "decision" for r in rows)


def test_reject_non_fixture_endpoint():
    release, approval = records()
    feed = Fixture()
    feed.ws_endpoint = "wss://example.invalid:443"
    with pytest.raises(ValueError):
        run_hosted(release, RULE, approval, feed, feed.clock, [])
    assert not hasattr(feed, "receive")
