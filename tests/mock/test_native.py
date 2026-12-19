import json
from zipfile import ZipFile
import socket
import pytest
from prism.app import Workspace
from prism.native import DEFAULTS, validate


@pytest.mark.parametrize(
    "change",
    [
        {"market": "both", "study": True},
        {"market": "live"},
        {"fast": 1},
        {"slow": 10000},
        {"lots": 3, "capital": 500000},
        {"study": "yes"},
        {"loss": 0},
        {"limit": False},
    ],
)
def test_invalid(change):
    with pytest.raises(ValueError):
        validate(DEFAULTS | change)


@pytest.mark.parametrize("market", ["BANKNIFTY", "both"])
def test_native(tmp_path, market, monkeypatch):
    def refuse(*args):
        pytest.fail("broker connection attempted")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    app = Workspace(tmp_path)
    result = json.loads(
        app.execute(DEFAULTS | dict(market=market, study=market != "both"), True)
    )
    summary = result["summary"]
    assert summary["engine"] == "OpenAlgo" and summary["gate"] == "HOLD"
    assert len(result["playback"]) == 16
    for session, close in zip(result["playback"], result["equity"], strict=True):
        assert len(session["times"]) == len(session["balances"]) == 375
        assert session["times"][0] == "09:16" and session["times"][-1] == "15:30"
        assert session["balances"][-1] == pytest.approx(close["balance"], abs=0.01)
    assert summary["sessions"] == len(result["equity"]) == 16
    assert result["equity"][-1]["balance"] == pytest.approx(summary["end_equity"])
    assert summary["end_equity"] - summary["capital"] == pytest.approx(
        summary["net_profit"]
    )
    assert 0 < len(result["trades"]) == summary["trades"] <= 48
    assert [p["percentile"] for p in result["simulation"]][4] == 0.5
    if market == "both":
        assert set(result["components"]) == {"NIFTY", "BANKNIFTY"}
        assert sum(
            v["net_profit"] for v in result["components"].values()
        ) == pytest.approx(summary["net_profit"])
    else:
        assert {g["fast"] for g in result["grid"]} == {8, 10, 12}
        assert len(result["folds"]) == 2
        assert all(
            f["in_sample_end"] < f["out_of_sample_start"] for f in result["folds"]
        )
    assert not app.history()
    assert app.history(True)[0]["id"] == result["id"]
    with ZipFile(app.root / result["id"] / "mock-backup.zip") as z:
        assert z.testzip() is None
        assert len(z.read("synthetic-tearsheet.html")) > 1000
        assert json.loads(z.read("research.json"))["summary"] == summary
