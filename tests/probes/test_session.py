from datetime import datetime, time
import pytest
from rms_fixtures import session_trace


def point(clock, **changes):
    return dict(at=datetime.fromisoformat("2026-03-10T" + clock + "+05:30"),
                mode="sandbox", current=True, kill=False, realized_net=0,
                unrealized=0, positions={"CE":65}, working=[], pending=[]) | changes


def trace(*rows):
    return list(session_trace(rows, 10000, time(15, 14)))


@pytest.mark.parametrize("reason,change", [
    ("KILL", {"kill":True}),
    ("LOSS", {"realized_net":-6000, "unrealized":-4000}),
])
def test_session_lock_survives_recovery(reason,change):
    samples = [point("10:00", realized_net=-9999), point("10:01", **change),
               point("10:02", positions={}), point("10:03", positions={})]
    expected = [(None,"MONITOR"), (reason,"VERIFY_RMS_EXIT"),
                (reason,"HALTED_FLAT"), (reason,"HALTED_FLAT")]
    for n in range(1,5):
        assert trace(*samples[:n]) == expected[:n]


@pytest.mark.parametrize("unresolved", [
    {"positions":{"CE":65,"PE":-65}}, {"positions":{}, "working":["stop"]},
    {"positions":{"CE":-65}},
])
def test_clock_only_exit(unresolved):
    rows = [point(t, **unresolved) for t in
            ("15:13:59","15:14","15:29:59","15:30","15:45:29","15:45:30")]
    assert [s for _,s in trace(*rows)] == [
        "MONITOR","VERIFY_RMS_EXIT","VERIFY_RMS_EXIT","POST_1530_FLATTEN_GUARD",
        "POST_1530_FLATTEN_GUARD","CRITICAL"]


def test_flat_before_deadline():
    assert trace(point("15:30"), point("15:45:29", positions={}))[-1] == (
        "SCHEDULE","HALTED_FLAT")


@pytest.mark.parametrize("change", [
    {"current":False},{"pending":["approval"]},{"mode":"live"},
    {"working":None},{"positions":None},{"unrealized":float("nan")}])
def test_no_false_flat(change):
    assert trace(point("15:30", **change))[-1][1] == "FREEZE"
    assert trace(point("15:45:30", **change))[-1][1] == "CRITICAL"


def test_utc_boundary_and_out_of_order():
    assert trace(point("15:30",at=datetime.fromisoformat("2026-03-10T10:00Z"))) == [
        ("SCHEDULE","POST_1530_FLATTEN_GUARD")]
    with pytest.raises(ValueError):
        trace(point("15:30"), point("15:29"))


def test_intraday_approval_blocks_reentry():
    assert trace(point("10:00", pending=["approval"]), point("10:01", positions={})) == [
        ("UNKNOWN","FREEZE"), ("UNKNOWN","FREEZE")]
