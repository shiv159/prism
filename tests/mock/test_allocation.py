import json
from io import BytesIO
from zipfile import ZipFile

import pytest

from prism.app import DEFAULT, Workspace
from prism.strategies import OPTIONS
from test_app import call


def spec():
    return dict(
        capital=20000,
        ticks=1,
        loss=0,
        limit=0,
        first="2026-03-09",
        last="2026-03-11",
        dataset="sample",
        legs=[
            dict(source="options", leg=side, revision=0, weight=w)
            for side, w in [("atm", 80), ("otm", 20)]
        ],
    )


@pytest.mark.parametrize(
    "case",
    [
        "negative",
        "sum",
        "duplicate",
        "fraction",
        "invalid_leg",
        "live",
        "stale",
        "day",
        "small",
        "extra",
    ],
)
def test_invalid_input(tmp_path, case):
    app = Workspace(tmp_path)
    body = spec()
    a, b = body["legs"]
    if case == "negative":
        a["weight"] = -5
    if case == "sum":
        b["weight"] = 19
    if case == "duplicate":
        b["leg"] = "atm"
    if case == "fraction":
        a["weight"] = 80.5
    if case == "invalid_leg":
        a["leg"] = "NIFTY"
    if case == "live":
        b["source"] = "live"
    if case == "stale":
        b["revision"] = 2
    if case == "day":
        body["first"] = body["last"]
    if case == "small":
        body["capital"] = 20
    if case == "extra":
        body["orders"] = True
    assert call(app, "/comparisons", body)[0] == 400
    assert json.loads(call(app, "/comparisons")[1]) == []


def test_capital_scenarios(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/portfolio")[0] == 200
    assert call(app, "/comparisons", spec(), origin="http://other.example")[0] == 403
    code, raw = call(app, "/comparisons", spec())
    assert code == 201
    saved = json.loads(raw)
    assert saved["mode"] == "MOCK"
    assert [m["budget"] for m in saved["members"].values()] == [16000, 4000]
    assert set(saved["checks"]) == {"A", "B"}
    assert {r["check"] for r in saved["checks"]["A"]} == {
        "random_out_of_sample",
        "reshuffle",
        "resample",
        "variance",
    }
    assert any(r["verdict"] == "not judged" for r in saved["checks"]["B"])
    scenarios = saved["scenarios"]
    for mode in ["fixed", "shared"]:
        row = scenarios[mode]
        m = row["metrics"]
        assert len(row["curve"]) == m["sessions"] == 3
        assert row["curve"]["2026-03-11"] == pytest.approx(20000 + m["net_profit"])
        assert sum(
            x["metrics"]["net_profit"] for x in row["parts"].values()
        ) == pytest.approx(m["net_profit"])
        assert row["simulation"][4]["percentile"] == 0.5
    assert scenarios["fixed"]["parts"]["B"]["rejected"] > 0
    assert scenarios["fixed"]["parts"]["B"]["metrics"]["trades"] == 0
    assert scenarios["shared"]["parts"]["B"]["metrics"]["trades"] > 0
    assert scenarios["fixed"]["correlation"]["A"]["B"] is None
    for part in scenarios["standalone"]["parts"].values():
        assert part["metrics"]["end_equity"] - part["metrics"][
            "net_profit"
        ] == pytest.approx(20000)
    app = Workspace(tmp_path)
    url = "/comparisons/" + saved["id"]
    assert call(app, url)[1] == raw
    assert json.loads(call(app, "/comparisons")[1])[0]["id"] == saved["id"]
    assert not app.history()
    with ZipFile(BytesIO(call(app, url + "/download")[1])) as archive:
        assert archive.testzip() is None
        assert "fixed-orders.csv" in archive.namelist()
        assert json.loads(archive.read("comparison.json")) == saved


def test_saved_profile_and_futures(tmp_path):
    app = Workspace(tmp_path)
    saved = json.loads(
        call(
            app,
            "/profiles",
            dict(
                id=None,
                revision=0,
                name="Legacy",
                enabled=True,
                settings=DEFAULT,
                kind="options",
                filters=OPTIONS,
            ),
        )[1]
    )
    body = spec()
    body.update(capital=1000000, limit=2, loss=5000)
    body["legs"][0].update(source=saved["id"], revision=1, weight=50)
    body["legs"][1].update(source="futures", leg="BANKNIFTY", weight=50)
    code, raw = call(app, "/comparisons", body)
    assert code == 201
    data = json.loads(raw)
    assert data["members"]["A"]["profile"] == saved
    assert data["scenarios"]["shared"]["metrics"]["trades"] <= 6
    assert data["scenarios"]["standalone"]["parts"]["B"]["metrics"]["trades"] > 0
    assert call(app, "/profiles", saved | dict(enabled=False))[0] == 201
    assert call(app, "/comparisons", body)[0] == 400
    body["legs"][0]["revision"] = 2
    assert call(app, "/comparisons", body)[0] == 400
    assert call(app, "/comparisons/" + data["id"])[1] == raw
