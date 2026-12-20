from io import BytesIO
import json
from zipfile import ZipFile

from prism.app import Workspace, DEFAULT


def call(app, path="/runs", options=None, origin="http://127.0.0.1:8731"):
    body = json.dumps(options).encode()
    env = dict(
        PATH_INFO=path,
        HTTP_HOST="127.0.0.1:8731",
        HTTP_ORIGIN=origin,
        CONTENT_TYPE="application/json",
        CONTENT_LENGTH=str(len(body)),
        REQUEST_METHOD="POST" if options is not None else "GET",
    )
    env["wsgi.input"] = BytesIO(body)
    status = []
    data = b"".join(app(env, lambda s, h: status.append(int(s.split()[0]))))
    return status[0], data


def test_workspace(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/health")[0] == 200
    assert call(app, "/")[0] == 200
    assert call(app, options=DEFAULT, origin="https://other.example")[0] == 403
    assert call(app, options=DEFAULT | {"strategy": "live"})[0] == 400
    assert call(app, options=DEFAULT | {"lots": True})[0] == 400
    assert call(app, options=DEFAULT | {"slip": float("nan")})[0] == 400
    with app.lock:
        assert call(app, options=DEFAULT)[0] == 409
    status, body = call(app, options=DEFAULT | {"capital": 1000})
    assert status == 201
    data = json.loads(body)
    assert data["summary"]["trades"] == 0
    assert data["events"][0][-1] == "rejected"
    restarted = Workspace(tmp_path)
    assert json.loads(call(restarted)[1])[0]["id"] == data["id"]
    path = "/runs/" + data["id"]
    assert call(restarted, path)[1] == body
    archive = ZipFile(BytesIO(call(restarted, path + "/download")[1]))
    assert archive.testzip() is None and "report.html" in archive.namelist()
    assert call(app, "/runs/../secret")[0] == 404


def test_multiyear_study(tmp_path):
    app = Workspace(tmp_path)
    args = dict(market="NIFTY", first=2021, last=2022, seed=42)
    assert call(app, "/stress")[0] == 200
    for invalid in [
        dict(first=2024),
        dict(seed=True),
        dict(market="OTHER"),
        dict(last=2026),
        dict(live=True),
    ]:
        assert call(app, "/studies", args | invalid)[0] == 400
    with app.study_lock:
        assert call(app, "/studies", args)[0] == 409
    status, body = call(app, "/studies", args)
    assert status == 201
    data = json.loads(body)
    base, *others = data["scenarios"]
    assert len(others) == 7 and base["contracts"] >= 20
    assert [x["year"] for x in data["years"]] == [2021, 2022]
    assert sum(x["sessions"] for x in data["years"]) == base["sessions"]
    assert round(sum(x["net"] for x in data["years"]), 2) == base["net_profit"]
    assert all(
        x["delta"] == round(x["net_profit"] - base["net_profit"], 2) for x in others
    )
    for scenario in data["scenarios"]:
        verified = scenario["audit"]
        assert verified["peak_lots"] == 1
        assert verified["fills"] == 2 * scenario["trades"]
        assert verified["entry_minutes"] == 15 * scenario["entry_bars"]
        assert verified["exit_minutes"] == 15 * scenario["exit_bars"]
    assert data["bootstrap"] and data["checks"]
    ref = "/studies/" + data["id"]
    assert call(app, ref) == (200, body)
    assert json.loads(call(app, "/studies")[1])[0]["id"] == data["id"]
    with ZipFile(BytesIO(call(app, ref + "/download")[1])) as z:
        assert z.read("result.json") == body
        import pandas as pd

        assert z.read("Both delayed-orders.csv")
        fills = pd.read_csv(z.open("Both delayed-fills.csv"))
        incident = fills[fills.time.str.startswith("2021-05-31")]
        assert list(incident.side) == ["BUY", "SELL", "BUY", "SELL"]
        assert set(incident.quantity_units) == {75}
        assert "add" not in set(fills.reason)
        assert z.read("Combined-trades.csv") and z.read("robustness.html")


def test_option_walk_forward(tmp_path, monkeypatch):
    from prism import walk

    app = Workspace(tmp_path)
    assert call(app, "/walk")[0] == 200
    args = dict(first=2023, last=2025, seed=18, mode="expanding")
    for patch in [
        dict(first=2025),
        dict(mode="future"),
        dict(seed=True),
        dict(last=2026),
        dict(token="x"),
    ]:
        assert call(app, "/walks", args | patch)[0] == 400
    original = walk.windows

    def few_days(year):
        groups, skipped = original(year)
        return dict(list(groups.items())[:2]), skipped

    monkeypatch.setattr(walk, "windows", few_days)
    status, body = call(app, "/walks", args)
    assert status == 201
    result = json.loads(body)
    assert len(result["grid"]) == 18
    assert len(result["folds"]) == 2

    def unexpected(*a, **kw):
        raise AssertionError("Repeated an already verified SDK run")

    monkeypatch.setattr(walk.bt, "optimize", unexpected)
    repeated = json.loads(call(app, "/walks", args)[1])
    assert all(x["reused_result"] for x in repeated["batches"])
    assert repeated["folds"] == result["folds"]
    assert repeated["grid"] == result["grid"]
    for fold in result["folds"]:
        assert fold["train_to"] < fold["test"]
        scores = {
            pair: sum(
                x["net"]
                for x in result["grid"]
                if x["year"] < fold["test"] and (x["distance"], x["reward"]) == pair
            )
            for pair in walk.GRID
        }
        assert max(scores, key=scores.get) == (fold["distance"], fold["reward"])
        assert fold["baseline"] == next(
            x["net"]
            for x in result["grid"]
            if x["year"] == fold["test"] and x["distance"] == 0 and x["reward"] == 2
        )
    ref = "/walks/" + result["id"]
    assert call(app, ref) == (200, body)
    assert call(app, "/studies/" + result["id"])[0] == 404
    with ZipFile(BytesIO(call(app, ref + "/download")[1])) as z:
        import pandas as pd

        trades = pd.read_csv(z.open("out-of-sample.csv"))
        assert round(trades.net_pnl_rupees.sum(), 2) == result["oos"]
        assert set(trades.entry_time.str[:4]) == {"2024", "2025"}
        assert set(trades.symbol.str[-2:]) == {"CE", "PE"}


def test_walk_training_windows():
    from prism.walk import GRID, choose

    old = dict.fromkeys(GRID, 0)
    recent = old.copy()
    old[0, 1] = 200
    recent[1, 2] = 100
    assert choose([old, recent], "rolling") == (1, 2)
    assert choose([old, recent], "expanding") == (0, 1)


def test_stress_audit_rejects_extra_and_unclosed_fills():
    from types import SimpleNamespace
    import pandas as pd
    import pytest
    from prism.longrun import audit

    instant = pd.Timestamp("2021-05-31 12:15", tz="Asia/Kolkata")
    terms = {
        "NIFTY24JUN21FUT": SimpleNamespace(lot_size=75, last_trading_day=instant.date())
    }
    entry = dict(
        time=instant,
        symbol="NIFTY24JUN21FUT",
        side="BUY",
        reason="entry",
        quantity_units=75,
    )
    exit_fill = entry | dict(side="SELL", reason="scheduler")
    for fills in [
        [entry, entry | dict(reason="add"), exit_fill],
        [entry | dict(quantity_units=150), exit_fill],
        [entry],
        [exit_fill],
        [entry, exit_fill | dict(time=instant + pd.Timedelta(days=1))],
    ]:
        with pytest.raises(RuntimeError):
            audit(SimpleNamespace(fills=pd.DataFrame(fills), trades=[]), terms)
