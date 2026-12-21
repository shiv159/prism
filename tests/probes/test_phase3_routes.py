"""Characterization tests. Green includes reproducing known unsafe batch outcomes."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import time, timedelta
from threading import Barrier

import pytest

from phase3_fakes import AT, EMA, ORB, Comparison, Venue
from rms_fixtures import session_trace


@pytest.fixture(params=["batch", "direct"])
def route(request, tmp_path):
    return Comparison(request.param, Venue(), tmp_path)


def test_a1_independent_exit_shared_contract(route):
    v = route.venue
    owner = route.enter(ORB)["run_id"]
    route.enter(EMA)
    assert v.available == 35_700
    assert v.runs[1].decision.contract == v.runs[2].decision.contract
    route.exit(ORB, owner)
    assert list(v.runs) == [2]
    assert v.runs[2].stop_units == v.runs[2].units == 65
    assert v.available == 42_850


def test_a1_shared_cash(route):
    v = route.venue
    v.capital = 10_000
    route.enter(ORB)
    with pytest.raises(ValueError, match="insufficient capital"):
        route.enter(EMA)
    assert list(v.runs) == [1] and v.available == 2850


@pytest.mark.parametrize("change", ["spot", "expiry", "quantity"])
def test_a2_exact_contract_characterization(route, change):
    v = route.venue
    if change == "spot":
        v.spot = 25026
    elif change == "expiry":
        v.templates[1] = replace(ORB, expiry=ORB.expiry + timedelta(days=7))
    else:
        v.templates[1] = replace(ORB, qty=130)
    route.enter(ORB)
    actual = v.runs[1].decision.contract
    if route.route == "batch":
        assert actual != ORB.contract, "reassess known batch failure if fixed"
    else:
        assert actual == ORB.contract


def test_a3_late_fill_during_cancel(route):
    v = route.venue
    d = replace(ORB, qty=130)
    v.templates[1] = d
    v.partial = v.delay_exit = True
    run = route.enter(d)["run_id"]
    assert v.runs[1].units == v.runs[1].stop_units == 65
    assert v.runs[1].working == 65
    assert route.spot_update(d, run, d.stop + 1)["status"] == "PROTECTED"
    assert route.spot_update(d, run, d.stop)["status"] == "stop_pending"
    assert route.spot_update(d, run, d.stop)["status"] == "WAIT_FOR_RMS"
    for _ in range(2):
        v.fill(1, "late", 65)
    assert v.runs[1].units == v.runs[1].stop_units == 130
    assert v.available == 35_700
    assert sum(e[0] == "cancel_requested" for e in v.trace) == 1
    v.confirm_flat(1)
    assert [e for e in v.trace if e[0] == "sell"] == [("sell", 1, run, 130)]
    assert not v.runs and v.available == v.capital


def test_a4_lost_ack_restart(route, tmp_path):
    v = route.venue
    v.lose_ack = True
    with pytest.raises(TimeoutError):
        route.enter(ORB)
    restarted = Comparison(route.route, v, tmp_path)
    for d in (ORB, replace(ORB, at=AT + timedelta(minutes=1))):
        assert restarted.enter(d)["status"] in ("duplicate_ignored", "blocked_unresolved", "blocked")
    assert v.submissions == 1 and v.runs[1].units == 65


def test_a4_concurrent_identical_decisions(route):
    v = route.venue
    if route.route == "batch":
        v.barrier = Barrier(2)
    start = Barrier(2)

    def submit(_):
        start.wait(timeout=5)
        try:
            return route.enter(ORB)["status"]
        except RuntimeError as exc:
            assert str(exc) == "already running"
            return "duplicate_request"

    with ThreadPoolExecutor(2) as workers:
        outcomes = list(workers.map(submit, range(2)))
    assert outcomes.count("started") == 1
    assert v.submissions == (2 if route.route == "batch" else 1)


def test_a4_run_replaced_after_status(route):
    v = route.venue
    run = route.enter(ORB)["run_id"]
    v.replace_on_close = True
    result = route.exit(ORB, run)
    if route.route == "batch":
        assert result["status"] == "closed" and result["run_id"] != run
        assert v.trace[-1] == ("sell", 1, run + 100, 65)
    else:
        assert result["status"] == "blocked" and v.runs[1].identity != run
        assert v.runs[1].units == 65


@pytest.mark.parametrize("reason", ["LOSS", "KILL", "SCHEDULE"])
def test_a5_disconnect_duplicate_halt_pending_and_flat(route, reason):
    v = route.venue
    run = route.enter(ORB)["run_id"]
    v.feed_ok = False
    assert route.enter(EMA)["status"] == "blocked"
    assert v.runs[1].units == v.runs[1].stop_units == 65
    v.feed_ok = True
    assert route.enter(ORB)["status"] in ("blocked", "duplicate_ignored")
    assert v.submissions == 1
    sample = dict(at=AT.replace(hour=15, minute=5 if reason == "SCHEDULE" else 0),
                  realized_net=-10000 if reason == "LOSS" else 0, unrealized=0,
                  kill=reason == "KILL", current=True, mode="sandbox",
                  positions={"Orb": 65}, working=["stop"], pending=[])
    v.halt, state = next(session_trace([sample], 10000, time(15, 5)))
    assert (v.halt, state) == (reason, "VERIFY_RMS_EXIT")
    assert route.enter(replace(EMA, at=sample["at"]))["status"] == "blocked"
    v.delay_exit = True
    assert route.exit(ORB, run)["status"] == "stop_pending"
    assert v.available == 42_850 and v.runs[1].pending
    deadline = dict(sample, at=AT.replace(hour=15, minute=10), pending=["exit"])
    assert list(session_trace([sample, deadline], 10000, time(15, 5)))[-1][1] == "FREEZE"
    v.confirm_flat(1)
    assert not v.runs and v.available == v.capital
    assert route.enter(EMA)["status"] == "blocked"


@pytest.mark.parametrize("flag", ["analyzer", "isolated"])
def test_no_submission_on_unsafe_mode(route, flag):
    setattr(route.venue, flag, False)
    with pytest.raises(PermissionError):
        route.enter(ORB)
    assert not route.venue.trace


@pytest.mark.parametrize("override", [
    {"kind": "MARKET"}, {"product": "CNC"}, {"price": 0}, {"qty": 64},
])
def test_direct_rejects_invalid_order(tmp_path, override):
    model = Comparison("direct", Venue(), tmp_path).adapter
    d = replace(ORB, qty=override.get("qty", 65))
    with pytest.raises(ValueError, match="invalid fixture"):
        model.guard(d, 0, **{k: val for k, val in override.items() if k != "qty"})
    assert not model.venue.trace


def test_direct_rate_window(tmp_path):
    model = Comparison("direct", Venue(), tmp_path).adapter
    for i in range(10):
        model.guard(ORB, i)
    with pytest.raises(ValueError, match="rate limit"):
        model.guard(ORB, 999)
    model.guard(ORB, 1000)
