from concurrent.futures import ThreadPoolExecutor

from test_hosted_rms import Fake
from prism.hosted.rms import request_start


def test_two_scripts_same_pair(tmp_path):
    f = Fake(tmp_path / "guard")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(f.start, ["CE", "PE"]))
    assert sum(r["status"] == "started" for r in results) == 1
    assert len(f.calls) == 1 and not f.direct


def test_timeout_after_send(tmp_path):
    f = Fake(tmp_path / "guard")
    f.timeout = True
    assert f.start()["status"] == "unknown"
    f.now += 60
    f.timeout = False
    assert f.start("PE")["status"] == "blocked"
    assert len(f.calls) == 1 and "unresolved_intent" in f.state()["alerts"]


def test_restart_after_cutoff(tmp_path):
    f = Fake(tmp_path / "guard")
    f.start()
    f.now += 310 * 60
    assert "closure_unconfirmed" in f.state()["alerts"]
    f.close()
    f.start("PE")
    assert len(f.calls) == 1


def test_replacement_run_untouched(tmp_path):
    f = Fake(tmp_path / "guard")
    f.start()
    f.data["runs"][0]["rms_run_id"] = 99
    f.close()
    assert "unresolved_intent" in f.state()["alerts"]
    f.start()
    assert len(f.calls) == 1 and not f.direct


def test_partial_and_late_fill(tmp_path):
    f = Fake(tmp_path / "guard")
    f.start()
    f.close()
    row = dict(
        rms_strategy_id=1, rms_run_id=1, contract=f.decision()["contract"], order_id=1
    )
    order = dict(row, quantity=65, status="partial", filled_quantity=10)
    f.data["orders"].append(order)
    assert not f.state()["flat"]
    order["status"] = "cancelled"
    f.data["fills"].append(dict(row, quantity=10, action="BUY"))
    assert not f.state()["flat"]
    f.data["orders"].append(dict(order, order_id=2, status="filled", quantity=10))
    f.data["fills"].append(dict(row, order_id=2, quantity=10, action="SELL"))
    assert f.state()["flat"]
    f.data["positions"].extend([dict(row, quantity=10), dict(row, quantity=-10)])
    assert not f.state()["flat"]


def test_feed_silence(tmp_path):
    f = Fake(tmp_path / "guard")
    d = f.decision()
    d["feed_ts"] -= 180
    request_start(d, f.binding, f, f.guard())
    assert not f.calls


def test_corrupt_guard(tmp_path):
    f = Fake(tmp_path / "guard")
    f.path.write_bytes(b"corrupt")
    assert f.start()["status"] == "unknown"
    assert not f.calls
