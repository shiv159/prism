import json
from datetime import datetime
from hashlib import sha256
import pytest
from prism.hosted.evidence import EvidenceWriter
from prism.parity.execution import compare_execution, run


@pytest.fixture
def sample(tmp_path):
    day = "2026-12-23"
    ts = int(datetime.fromisoformat(day + "T10:00:00+05:30").timestamp())
    meta = dict(
        strategy_id="orb",
        origin_run_id="research",
        config_fingerprint="fp",
        release_digest="rel",
        host_script_id="host",
    )
    contract = dict(
        underlying="NIFTY",
        expiry="2026-12-29",
        strike=25000,
        opt_type="CE",
        quantity=65,
        lot_size=65,
        tick_size=0.05,
        exchange="NFO",
        product="MIS",
    )
    ref = dict(rms_strategy_id="ce", rms_run_id="r")
    base = dict(**ref, contract=contract)
    start = dict(
        mode="sandbox",
        owner="hosted",
        **base,
        decision_id="d",
        session_date=day,
        expected_contract=contract,
        status="closed",
        start_ts=ts + 61,
        exit_reason="target",
        gross_pnl=650,
        costs=10.01,
        net_pnl=639.99,
    )
    orders = [
        dict(
            **base,
            order_id=a,
            action=a,
            status="filled",
            quantity=65,
            filled_quantity=65,
        )
        for a in ("BUY", "SELL")
    ]
    fills = [
        dict(**o, fill_id=o["order_id"], price=100 + 10 * i, ts=ts + 120 + 60 * i)
        for i, o in enumerate(orders)
    ]
    snapshot = dict(
        **meta,
        server_revision="s",
        sdk_revision="v",
        mode="sandbox",
        owner="hosted",
        complete=True,
        runs=[start],
        orders=orders,
        fills=fills,
        positions=[dict(**base, quantity=0)],
        events=[],
    )
    trade = dict(
        **contract,
        decision_id="d",
        session_date=day,
        decision_ts=ts,
        entry_ts=ts + 60,
        exit_ts=ts + 180,
        entry_price=100,
        exit_price=110,
        qty=65,
        cost=10.01,
        net_pnl=639.99,
        exit_reason="target",
    )
    tape = tmp_path / "events.jsonl"
    with EvidenceWriter(tape) as w:
        w.append(dict(type="metadata", purpose="sandbox", **meta))
        w.append(
            dict(
                type="decision",
                decision_id="d",
                ts=ts,
                as_of_ts=ts + 60,
                signal=dict(side="CE", strike=25000),
            )
        )
        w.append(dict(type="ack", decision_id="d", **ref, expected_contract=contract))

    def save():
        data = json.dumps(dict(strategies=dict(orb=dict(trades=[trade])))).encode()
        (tmp_path / "comparison.json").write_bytes(data)
        manifest = dict(
            strategies=[dict(id="orb", fingerprint="fp")],
            run_id="research",
            comparison_sha256=sha256(data).hexdigest(),
            evidence_complete=True,
        )
        (tmp_path / "manifest.json").write_text(json.dumps(manifest))
        rms = tmp_path / "snapshot.json"
        rms.write_text(json.dumps(snapshot))
        return tape, rms, tmp_path

    return snapshot, trade, save


def test_same_fills_same_paise(sample):
    s, _, save = sample
    paths = save()
    result = compare_execution(*paths)
    assert result["verdicts"]["E"] == "PASS"
    row = result["rows"][0]
    assert row["net_paise"] == 63999 and row["start_to_fill_s"] == 59
    assert row["decision_quote"] is None and row["fill_quotes"] == [None, None]
    out = paths[-1] / "out"
    assert run(*paths, out) == 0 and run(*paths, out) == 2
    assert (out / "report.md").exists()
    assert (
        json.loads((out / "qualification.json").read_text())["promotion_allowed"]
        is False
    )
    s["runs"][0]["net_pnl"] = 639.98
    assert "pnl" in compare_execution(*save())["rows"][0]["issues"]


def test_ack_is_not_fill(sample):
    s, _, save = sample
    s["fills"] = []
    assert "no fills" in compare_execution(*save())["rows"][0]["issues"]


def test_cross_strike_net_zero(sample):
    s, _, save = sample
    p = s["positions"][0]
    s["positions"] = [
        dict(p, quantity=65),
        dict(p, quantity=-65, contract=dict(p["contract"], strike=25100)),
    ]
    result = compare_execution(*save())
    assert result["verdicts"]["D"] == result["verdicts"]["E"] == "FAIL"


def test_orphan_order(sample):
    s, _, save = sample
    s["orders"][0]["rms_run_id"] = "orphan"
    assert "orphan orders" in compare_execution(*save())["issues"][0]


def test_missing_execution_evidence(sample):
    tape, rms, path = sample[-1]()
    rms.unlink()
    assert compare_execution(tape, rms, path)["verdicts"]["E"] == "UNMEASURED"


def test_one_sided_trade(sample):
    s, _, save = sample
    s["runs"] = []
    assert compare_execution(*save())["rows"][0]["missing"] == ["start"]


@pytest.mark.parametrize("status", ["partial", "rejected", "cancelled", "pending"])
def test_unresolved_order(sample, status):
    s, _, save = sample
    s["orders"][0]["status"] = status
    assert compare_execution(*save())["verdicts"]["E"] == "FAIL"
