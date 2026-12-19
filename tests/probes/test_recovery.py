import json
import pytest
from rms_fixtures import reconcile_snapshot


@pytest.fixture
def book():
    return dict(mode="sandbox", current=True, pending=[], working=[], signed_units=0,
                orders=[dict(id="prior", decision="A", status="FILLED"),
                        dict(id="new", decision="B", status="FILLED")])


def test_restart(tmp_path, book):
    path = tmp_path/"snapshot.json"
    path.write_text(json.dumps(book))
    for _ in range(2):
        restored = json.loads(path.read_text())
        assert reconcile_snapshot("B", {"prior":"A"}, restored) == ("FLAT","new")
        assert reconcile_snapshot("B", {"prior":"A","new":"B"}, restored) == ("FLAT","new")
        assert reconcile_snapshot("B", {"new":"A"}, restored) == ("FREEZE",None)


@pytest.mark.parametrize("change", [
    {"mode":"live"}, {"current":False}, {"orders":[]}, {"pending":["approval"]},
    {"working":["stop"]}, {"signed_units":-65}, {"signed_units":65},
    {"orders":[dict(id="new",decision="B",status="FILLED")]*2}])
def test_unconfirmed(book,change):
    assert reconcile_snapshot("B",{},book | change) == ("FREEZE",None)


@pytest.mark.parametrize("status",["UNKNOWN","SENDING","QUEUED_APPROVAL","403","NO_OP","PARTIAL"])
def test_ambiguous(book,status):
    book["orders"][1]["status"] = status
    assert reconcile_snapshot("B",{},book) == ("FREEZE",None)
