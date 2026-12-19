import json
from io import BytesIO
from zipfile import ZipFile

import pytest
from prism.app import Workspace, DEFAULT
from prism.history import Catalog, built_in, encode, validate_frame
from test_app import call


def upload(app, fmt, body):
    status = []
    env = dict(
        PATH_INFO="/datasets/" + fmt,
        REQUEST_METHOD="POST",
        HTTP_HOST="localhost:8731",
        HTTP_ORIGIN="http://localhost:8731",
        CONTENT_TYPE="application/octet-stream",
        CONTENT_LENGTH=str(len(body)),
    )
    env["wsgi.input"] = BytesIO(body)
    data = b"".join(app(env, lambda code, headers: status.append(int(code[:3]))))
    return status[0], data


def test_catalog(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/data")[0] == 200
    rows = json.loads(call(app, "/datasets")[1])[0]["sessions"]
    assert len(rows) == 16 and sum(r["rows"] for r in rows) == 6000
    ids = []
    for fmt in ("csv", "parquet"):
        status, data = call(app, "/datasets/sample." + fmt)
        assert status == 200
        code, body = upload(app, fmt, data)
        assert code == 201
        ids.append(json.loads(body)["id"])
    assert ids[0] == ids[1]
    assert len(Workspace(tmp_path).catalog.list()) == 2
    assert upload(app, "parquet", b"bad")[0] == 400
    assert upload(app, "csv", b"x" * (2097152 + 1))[0] == 413
    assert call(app, "/datasets/../hidden.csv")[0] == 404


@pytest.mark.parametrize(
    "change", ["missing", "duplicate", "day", "ohlc", "quote", "infinite", "weekend"]
)
def test_reject_invalid(change):
    f = built_in().copy()
    if change == "missing":
        f = f.drop(30)
    if change == "duplicate":
        f.loc[10, "timestamp"] = f.loc[11, "timestamp"]
    if change == "day":
        f = f.drop(range(375, 750))
    if change == "ohlc":
        f.loc[5, "high"] = 1
    if change == "quote":
        f.loc[0, "22000CE"] = 0
    if change == "infinite":
        f["vix"] = f["vix"].astype(float)
        f.loc[0, "vix"] = float("inf")
    if change == "weekend":
        f.loc[0, "timestamp"] = "2026-03-01 09:15"
    with pytest.raises(ValueError):
        validate_frame(f)


def test_roll_and_carry(tmp_path):
    app = Workspace(tmp_path)
    selection = dict(DEFAULT, dataset="sample", first="2026-03-09", last="2026-03-11")
    status, body = call(app, options=selection)
    assert status == 201
    result = json.loads(body)
    days = result["daily"]
    assert len(result["equity"]) == 1125
    assert len(result["candles"]) == 225
    assert result["candles"][75][0] == "2026-03-10T09:15:00+05:30"
    assert [d["expiry"][-2:] for d in days] == ["10", "10", "17"]
    assert days[0]["opening"] == DEFAULT["capital"]
    assert days[1]["opening"] == days[0]["closing"]
    assert days[2]["opening"] == days[1]["closing"]
    assert days[1]["trades"] == 4
    assert days[-1]["closing"] == result["summary"]["ending_capital"]
    assert sum(d["net"] for d in days) == pytest.approx(
        result["portfolio"]["Combined"]["net_profit"]
    )
    assert all(
        t["entry"][:10] == t["exit"][:10] <= t["expiry"] for t in result["trades"]
    )
    assert all(d["contract"][1] >= d["at"][:10] for d in result["decisions"])
    with ZipFile(
        BytesIO(call(app, "/runs/" + result["id"] + "/download")[1])
    ) as archive:
        assert json.loads(archive.read("summary.json"))["sessions"] == 3
    assert call(app, options=selection | {"first": "2026-03-08"})[0] == 400
    assert call(app, options=selection | {"first": "2026-03-12"})[0] == 400


def test_changes_are_used(tmp_path):
    altered = (
        built_in()
        .query("timestamp.str.startswith('2026-03-10')", engine="python")
        .copy()
    )
    altered["vix"] = 70
    key = Catalog(tmp_path).add(encode(altered, "csv"), "csv")
    settings = dict(DEFAULT, dataset=key, first="2026-03-10", last="2026-03-10")
    app = Workspace(tmp_path)
    result = json.loads(call(app, options=settings)[1])
    assert result["summary"]["trades"] == 0
    assert result["daily"][0]["net"] == 0
    assert call(app, options=settings | {"last": "2026-03-11"})[0] == 400


def test_native_account_limits(tmp_path):
    app = Workspace(tmp_path)
    code, body = call(
        app,
        options=dict(
            DEFAULT,
            dataset="sample",
            first="2026-03-02",
            last="2026-03-24",
            loss=200,
            limit=3,
        ),
    )
    assert code == 201
    result = json.loads(body)
    assert result["summary"]["loss"] == 200 and result["summary"]["limit"] == 3
    assert len(result["daily"]) == 16
    assert max(r["trades"] for r in result["daily"]) <= 3
    risk = [t for t in result["trades"] if t["reason"] == "account_loss_limit"]
    assert risk
    assert len(result["shadow"]) == 2 * len(result["trades"])
    for t in risk:
        assert any(
            d["reason"] == "account_loss_limit" and d["at"] == t["exit"]
            for d in result["shadow"]
        )
        assert not any(
            x["entry"][:10] == t["exit"][:10] and x["entry"] > t["exit"]
            for x in result["trades"]
        )
    assert call(app, options=dict(DEFAULT, loss=-1, limit=1))[0] == 400
