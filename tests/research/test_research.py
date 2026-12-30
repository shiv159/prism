import io
from datetime import date
from types import SimpleNamespace

import duckdb
import pytest

from prism.backtest.selection import model_delta, research_strike
from prism.data.contract_planner import expected_sessions
from prism.plugin_offline import sessions
from research.data import create_snapshot, database, snapshot
from research.optimize import rank
from research.parameters import freeze


def test_versioned_download_keeps_old_values(tmp_path):
    source = tmp_path / "source.duckdb"
    with duckdb.connect(str(source)) as db:
        for table in ("index_1m", "opt_rolling_1m"):
            db.execute(f"CREATE TABLE {table} AS SELECT 1772424000 ts, 100 close")
    refs = [tmp_path / name for name in ("expiry.csv", "terms.csv")]
    for path in refs:
        path.write_text(path.stem, encoding="utf-8")
    first = create_snapshot(tmp_path, source, *refs)
    assert create_snapshot(tmp_path, source, *refs) == first
    with duckdb.connect(str(source)) as db:
        db.execute("UPDATE opt_rolling_1m SET close=111")
    second = create_snapshot(tmp_path, source, *refs)
    assert first != second
    a, b = (snapshot(tmp_path, x)["files"] for x in (first, second))
    assert a["index_1m"] == b["index_1m"]
    for identity, expected in ((first, 100), (second, 111)):
        path = tmp_path / f"{identity}.duckdb"
        database(tmp_path, identity, "2026-03-01", "2026-03-31", path)
        with duckdb.connect(str(path), read_only=True) as db:
            assert db.execute("SELECT close FROM opt_rolling_1m").fetchone() == (expected,)
    (tmp_path / "objects" / a["opt_rolling_1m"]["2026-03"]).write_bytes(b"modified")
    with pytest.raises(ValueError, match="changed"):
        database(tmp_path, first, "2026-03-01", "2026-03-31", tmp_path / "other.duckdb")


def test_ranking_caps_drawdown_and_prefers_lower_risk_on_tie():
    rows = [dict(id=i, verified=True, trades=20, net_pnl=pnl, drawdown=dd)
            for i, pnl, dd in (("a", 1000, 35), ("b", 100, 8), ("c", 100, 4))]
    result = rank(rows, {"net_pnl": 1}, 10, 15)
    assert [r["id"] for r in result["ranked"]] == ["c", "b"]
    assert result["excluded"][0]["reasons"] == ["Drawdown limit exceeded"]


def test_strike_selection_requires_entire_declared_band():
    chain = {(strike, "CE"): SimpleNamespace(close=premium)
             for strike, premium in ((100, 150), (150, 100), (200, 100))}
    selector = {"kind": "premium", "band": 1, "target": 100}
    args = (1772425260, 155, 150, 50, "CE", "2026-03-02")
    assert research_strike(selector, chain, *args) == (150, "CE")
    del chain[200, "CE"]
    with pytest.raises(ValueError, match="Missing selector input"):
        research_strike(selector, chain, *args)
    assert -1 < model_delta(150, 150, 20, .02, .06, "PE") < 0


def test_research_calendar_excludes_and_reports_special_sessions(monkeypatch):
    monkeypatch.setenv("PRISM_RESEARCH_EXCLUDE_SPECIAL", "1")
    report = []
    grids = expected_sessions(date(2024, 3, 1), date(2024, 3, 4), excluded=report)
    assert list(grids) == ["2024-03-01", "2024-03-04"]
    assert [x["session"] for x in report] == ["2024-03-02"]


def test_streamed_tape_accepts_large_legacy_objects():
    stream = io.StringIO('[{"value":"' + ("e" * 131100) + '"}, {"value":"last"}]')
    assert [len(x["value"]) for x in sessions(stream)] == [131100, 4]


def test_python_parameter_variant_preserves_original_source():
    source = "PARAMS = {\n    'length': 5,\n}\n\ndef calculate_signals(df):\n    return PARAMS['length']\n"
    frozen = freeze(source, {"length": 9})
    assert frozen == "PARAMS = {'length': 9}\n\ndef calculate_signals(df):\n    return PARAMS['length']\n"
    with pytest.raises(ValueError, match="Invalid"):
        freeze(source, {"length": 5.1})



def test_experiment_metrics_share_closed_trade_basis_and_count_empty_months(tmp_path, monkeypatch):
    from research import service

    output = tmp_path / "output"
    output.mkdir()
    (output / "equity.csv").write_text("drawdown_pct\n90\n", encoding="utf-8")
    rows = [{"exit_ts": 1772426400, "net_pnl": -100},
            {"exit_ts": 1772427900, "net_pnl": 200}]
    monkeypatch.setattr(service, "trade_rows", lambda folder: rows)
    result = {"status": "complete", "coverage": {"expected_sessions": ["2026-03-02", "2026-04-01"]}}
    score = service.metrics(tmp_path, result, None, {}, 1000)
    assert score["drawdown"] == 10
    assert score["consistency"] == 0.5
    assert score["net_pnl"] == 100


def test_walk_forward_seals_holdout_and_reports_skipped_fold(tmp_path, monkeypatch):
    from research import experiments

    calls = []

    def run(root, folder, spec, *, capital, frozen=None):
        calls.append((folder.name, spec["start"], spec["end"], capital))
        assert frozen is not None
        return {"status": "complete"}

    def score(folder, result, stress, spec, capital):
        return {"id": folder.name, "parameters": {}, "verified": True,
                "drawdown": 0, "net_pnl": 100, "trades": 0 if folder.parent.name == "fold-1" else 2}

    monkeypatch.setattr(experiments, "snapshot_strategy", lambda dst, ident: dst)
    monkeypatch.setattr(experiments, "materialize_variant", lambda src, dst, ident, params: dst)
    monkeypatch.setattr(experiments, "run_backtest", run)
    monkeypatch.setattr(experiments, "metrics", score)
    request = {"run": {"strategy": "demo", "start": "2021-01-01", "end": "2025-12-31"},
               "grid": {}, "weights": {"net_pnl": 1}, "minimum_trades": 1,
               "maximum_drawdown": 25, "walk_forward": True, "open_holdout": True}
    result = experiments.experiment(tmp_path, tmp_path, request, lambda _: None)
    assert result["status"] == "incomplete"
    assert result["holdout"] == "sealed"
    assert [fold["status"] for fold in result["folds"]] == ["complete", "skipped"]
    assert result["folds"][1]["opening_cash"] == 50100
    assert result["folds"][1]["reason"] == "no_eligible_training_variant"
    assert calls == [
        ("variant-000", "2021-01-01", "2022-12-31", 50000),
        ("forward", "2023-01-01", "2023-03-31", 50000),
        ("variant-000", "2021-04-01", "2023-03-31", 50000),
    ]


def test_adverse_ticker_rounding():
    from prism.backtest.fills import option_fill_price

    assert option_fill_price(132.86, 0.05, 2, buy=False) == 132.75
    assert option_fill_price(132.86, 0.05, 2, buy=True) == 133.0
    assert option_fill_price(100.00000000000001, 0.05, 2, buy=True) == 100.10
    assert option_fill_price(0.05, 0.05, 2, buy=False) == 0.05


@pytest.mark.parametrize("open_holdout", [False, True])
def test_walk_forward_completes_eight_folds_before_holdout(tmp_path, monkeypatch, open_holdout):
    from research import experiments

    calls = []

    def run(root, folder, spec, *, capital, slippage=None, frozen=None):
        calls.append((folder.name, spec["start"], spec["end"], capital, slippage))
        assert frozen is not None
        if slippage == 4:
            assert frozen == folder.parent / folder.name.removesuffix("-stress")
        elif folder.name == "forward":
            assert frozen == folder.parent / "variant-000"
        elif folder.name == "holdout":
            assert frozen == folder.parent / "final-training" / "variant-000"
        return {"status": "complete"}

    def score(folder, result, stress, spec, capital):
        return {"id": folder.name, "parameters": {}, "verified": True, "drawdown": 1,
                "net_pnl": 100, "trades": 2, "stressed_pnl": stress}

    monkeypatch.setattr(experiments, "snapshot_strategy", lambda dst, ident: dst)
    monkeypatch.setattr(experiments, "materialize_variant", lambda src, dst, ident, params: dst)
    monkeypatch.setattr(experiments, "run_backtest", run)
    monkeypatch.setattr(experiments, "metrics", score)
    request = {"run": {"strategy": "demo", "start": "2021-01-01", "end": "2025-12-31"},
               "grid": {}, "weights": {"stressed_pnl": 1}, "minimum_trades": 1,
               "maximum_drawdown": 25, "walk_forward": True, "open_holdout": open_holdout}
    result = experiments.experiment(tmp_path, tmp_path, request, lambda _: None)
    assert result["status"] == "complete"
    assert [fold["closing_cash"] for fold in result["folds"]] == list(range(50100, 50900, 100))
    forward_calls = [call for call in calls if call[0] == "forward"]
    assert forward_calls[0][1:3] == ("2023-01-01", "2023-03-31")
    assert forward_calls[-1][1:3] == ("2024-10-01", "2024-12-31")
    assert sum(call[-1] == 4 for call in calls) == 9
    if open_holdout:
        assert calls[-1] == ("holdout", "2025-01-01", "2025-12-31", 50000, None)
        assert result["holdout"]["verified"]
    else:
        assert all(call[0] != "holdout" for call in calls)
        assert result["holdout"] == "sealed"


@pytest.mark.parametrize("prep_failed", [True, False])
def test_run_readiness_keeps_import_preparation_and_replay_distinct(tmp_path, monkeypatch, prep_failed):
    from research import service
    from research.data import publish

    monkeypatch.setattr(service, "database", lambda *args: ("expiry.csv", "terms.csv"))
    monkeypatch.setattr(service, "snapshot", lambda *args: {"months": ["2026-03"]})
    calls = []

    def cli(root, args, log, **kwargs):
        calls.append(args[0])
        if args[0] == "data":
            prep = args[args.index("--out") + 1]
            prep.mkdir()
            publish(prep / "coverage.json", {
                "status": "INCOMPLETE_EVIDENCE" if prep_failed else "VERIFIED_READY",
                "expected_sessions": ["2026-03-02"],
            })
            return int(prep_failed)
        log.write_text("Missing observed option candle", encoding="utf-8")
        return 1

    monkeypatch.setattr(service, "cli", cli)
    spec = {"dataset": "fixture", "strategy": "ema_cross", "start": "2026-03-02", "end": "2026-03-02"}
    result = service.run_backtest(tmp_path, tmp_path / "run", spec)
    assert result["status"] == "incomplete"
    readiness = result["readiness"]
    assert readiness["imported"]["matching_months"] == ["2026-03"]
    assert "candidate_windows" not in readiness
    assert readiness["replay"] == ("not_run" if prep_failed else "incomplete")
    assert calls == (["data"] if prep_failed else ["data", "backtest"])
    if not prep_failed:
        assert result["error"] == "Missing observed option candle"


@pytest.mark.parametrize("kind,target,valid", [
    ("recorded_delta", 50, False),
    ("calculated_delta", 1.001, False),
    ("recorded_delta", 1, True),
    ("calculated_delta", 0.5, True),
    ("premium", 100, True),
])
def test_selector_target_bounds(kind, target, valid, tmp_path, monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("PRISM_RESEARCH_DIR", str(tmp_path))
    from api.app import Selector
    from prism.backtest.selection import validate_selector_target

    if valid:
        assert Selector(kind=kind, target=target).target == target
        validate_selector_target(kind, target)
    else:
        with pytest.raises(ValidationError, match="at most 1"):
            Selector(kind=kind, target=target)
        with pytest.raises(ValueError, match="at most 1"):
            validate_selector_target(kind, target)


@pytest.mark.parametrize("trade_side,raw_side", [("CE", " call "), ("PE", "put"), ("CALL", "CE")])
def test_trade_candles_accept_option_side_aliases(tmp_path, monkeypatch, trade_side, raw_side):
    from research import charts
    from prism.data import contract_planner

    ts = 1772425260
    objects = tmp_path / "objects"
    objects.mkdir()
    files = {"expiry": "expiry"}
    with duckdb.connect() as db:
        for table in ("index_1m", "opt_rolling_1m"):
            path = objects / (table + ".parquet")
            db.execute("""COPY (SELECT ? ts, 'NIFTY' underlying, 100 strike, ? opt_type,
                      'W' expiry_flag, 1 expiry_code, 10 open, 12 high, 9 low, 11 close)
                      TO ? (FORMAT PARQUET)""", [ts, raw_side, str(path)])
            files[table] = {"2026-03": path.name}
    monkeypatch.setattr(charts, "trade_rows", lambda _: [
        {"entry_ts": ts, "exit_ts": ts, "expiry": "2026-03-03", "strike": 100, "opt_type": trade_side},
    ])
    monkeypatch.setattr(charts, "read", lambda _: {"dataset": "dataset"})
    monkeypatch.setattr(charts, "snapshot", lambda *_: {"files": files})
    monkeypatch.setattr(charts, "digest", lambda path: path.stem)
    monkeypatch.setattr(contract_planner, "load_expiry_registry", lambda _: {
        ("2026-03-02", "NIFTY", "W", 1): SimpleNamespace(
            verified_expiry="2026-03-03", verification_status="VERIFIED",
        ),
    })
    tape = charts.candles(tmp_path, tmp_path, 0)
    assert tape["option"] == tape["spot"] == [{"ts": ts, "open": 10, "high": 12, "low": 9, "close": 11}]
