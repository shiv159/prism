import json
from zipfile import ZipFile
from io import BytesIO
import pytest
from prism.app import Workspace, DEFAULT
from prism import native
from prism.core import Orb
from prism.data import sample
from prism.strategies import OPTIONS, FUTURES, filters
from test_app import call


def profile():
    return dict(
        id=None,
        revision=0,
        name="Opening",
        enabled=True,
        kind="options",
        settings=DEFAULT,
        filters=OPTIONS,
    )


def saved(app, body):
    status, data = call(app, "/profiles", body)
    assert status == 201
    return json.loads(data)


def run(app, record):
    return call(
        app, "/profiles/run", dict(id=record["id"], revision=record["revision"])
    )


def test_versions(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/strategies")[0] == 200
    first = saved(app, profile() | dict(filters=OPTIONS | dict(vix_max=15)))
    assert call(app, "/profiles", profile())[0] == 400
    duplicate = saved(app, profile() | dict(name="Afternoon"))
    assert duplicate["id"] != first["id"]
    status, body = run(app, first)
    assert status == 201
    result = json.loads(body)
    assert result["summary"]["trades"] == 0
    latest = saved(app, first | dict(enabled=False, filters=OPTIONS))
    app = Workspace(tmp_path)
    assert latest["revision"] == 2
    assert run(app, latest)[0] == 409
    assert run(app, first)[0] == 400
    assert call(app, "/profiles", first)[0] == 400
    assert app.history()[0]["summary"]["profile"] == first
    zipdata = call(app, "/runs/" + result["id"] + "/download")[1]
    with ZipFile(BytesIO(zipdata)) as z:
        assert json.loads(z.read("summary.json"))["profile"] == first
    assert len(json.loads(call(app, "/profiles")[1])) == 2


@pytest.mark.parametrize(
    "change",
    [
        dict(rsi_min=101),
        dict(start="10:60"),
        dict(end="09:30"),
        dict(atr_min=-1),
        dict(trend=True),
        dict(vix_max=5),
        dict(unexpected=1),
    ],
)
def test_invalid_filter(change):
    with pytest.raises(ValueError):
        filters(OPTIONS | change, False)


def test_spot():
    bars = tuple(sample())[:20]
    assert Orb("a", filters=OPTIONS | dict(atr_min=1, trend=10)).decide(bars)
    for change in (
        dict(start="10:00"),
        dict(vix_max=15),
        dict(atr_min=80),
        dict(rsi_max=20),
    ):
        assert not Orb("a", filters=OPTIONS | change).decide(bars)


def test_futures_filters(tmp_path):
    app = Workspace(tmp_path)
    p = saved(
        app,
        profile()
        | dict(
            kind="futures",
            settings=native.DEFAULTS,
            filters=FUTURES | dict(atr_min=100, trend=30, rsi_min=55),
        ),
    )
    status, data = run(app, p)
    assert status == 201
    result = json.loads(data)
    assert result["summary"]["trades"] == 0
    assert result["summary"]["profile"] == p
