"""Tests for unified Prism MVP CLI (backtest, zero-order shadow, guarded sandbox paper)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pandas as pd
import pytest

from prism.app import build_parser, main

IST = timezone(timedelta(hours=5, minutes=30))
REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_csv_fixtures(tmp_path: Path) -> tuple[Path, Path, Path]:
    base = int(datetime(2026, 3, 9, 9, 15, tzinfo=IST).timestamp())
    closes = [25000.0] * 15 + [25020.0 + i * 2.0 for i in range(15)]
    spot_rows = []
    opt_rows = []
    events_lines = []
    prev = closes[0]
    for i, c in enumerate(closes):
        ts = base + i * 60
        spot_bar = {
            "ts": ts,
            "open": prev,
            "high": max(prev, c) + 2.0,
            "low": min(prev, c) - 2.0,
            "close": c,
            "volume": 100.0,
        }
        spot_rows.append(spot_bar)
        for strike, px in ((25000.0, 100.0 + i * 0.5), (25050.0, 80.0 + i * 0.5)):
            opt_rows.append(
                {
                    "ts": ts,
                    "underlying": "NIFTY",
                    "expiry": "2026-03-10",
                    "open": px,
                    "high": px + 2.0,
                    "low": max(0.05, px - 2.0),
                    "close": px,
                    "volume": 50.0,
                    "strike": strike,
                    "opt_type": "CE",
                    "fill_source": "REAL",
                    "estimated": False,
                }
            )
        events_lines.append(
            json.dumps(
                {
                    "spot": spot_bar,
                    "options": {
                        "NIFTY10MAR2625000CE": {
                            "ts": ts,
                            "open": 100.0 + i * 0.5,
                            "high": 102.0 + i * 0.5,
                            "low": 98.0 + i * 0.5,
                            "close": 100.0 + i * 0.5,
                            "volume": 50.0,
                            "fill_source": "REAL",
                            "estimated": False,
                        }
                    },
                    "quotes": {
                        "NIFTY10MAR2625000CE": {
                            "bid": 99.5 + i * 0.5,
                            "ask": 100.5 + i * 0.5,
                            "ltp": 100.0 + i * 0.5,
                            "quote_ts": ts + 60,
                        }
                    },
                    "now_ts": ts + 60,
                }
            )
        )
        prev = c

    spot_csv = tmp_path / "spot.csv"
    opts_csv = tmp_path / "opts.csv"
    events_jsonl = tmp_path / "events.jsonl"
    pd.DataFrame(spot_rows).to_csv(spot_csv, index=False)
    pd.DataFrame(opt_rows).to_csv(opts_csv, index=False)
    events_jsonl.write_text("\n".join(events_lines) + "\n", encoding="utf-8")
    return spot_csv, opts_csv, events_jsonl


def test_cli_backtest_writes_independent_comparison_json(tmp_path: Path) -> None:
    spot_csv, opts_csv, _ = _write_csv_fixtures(tmp_path)
    out_json = tmp_path / "report.json"
    rc = main(
        [
            "backtest",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--spot-csv",
            str(spot_csv),
            "--options-csv",
            str(opts_csv),
            "--expiry",
            "2026-03-10",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["live_enabled"] is False
    assert set(payload["strategies"].keys()) == {"orb_nifty_1m", "ema_nifty_1m"}


def test_cli_shadow_retired_with_migration_error(tmp_path: Path, capsys) -> None:
    _, _, events_jsonl = _write_csv_fixtures(tmp_path)
    out_json = tmp_path / "shadow.json"
    rc = main(
        [
            "shadow",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--events-jsonl",
            str(events_jsonl),
            "--expiry",
            "2026-03-10",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 2
    assert not out_json.exists()
    err = capsys.readouterr().err.lower()
    assert "retired" in err and "backtest" in err


def test_cli_paper_has_no_live_flag_and_requires_explicit_authorization(capsys) -> None:
    parser = build_parser()
    # Ensure NO --live flag exists anywhere on the paper subparser!
    with pytest.raises(SystemExit):
        parser.parse_args(["paper", "--live"])

    rc = main(
        [
            "paper",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--strategy-id",
            "orb_nifty_1m",
            "--expiry",
            "2026-03-10",
        ]
    )
    assert rc == 2
    err = capsys.readouterr().err.lower()
    assert "authorize-sandbox-orders" in err


def test_cli_compare_and_duplicate_run_dir_refused(tmp_path: Path, capsys) -> None:
    from prism.backtest.portfolio import OrbStrategy, run_independent_backtests
    from prism.backtest.reporting import build_comparison_report, write_run_artifacts

    spot_csv, opts_csv, _ = _write_csv_fixtures(tmp_path)
    spot = pd.read_csv(spot_csv)
    opts = pd.read_csv(opts_csv)
    orb = OrbStrategy("orb_nifty_1m", "NIFTY", "2026-03-10", exit_at="09:44")
    summaries = run_independent_backtests(spot, opts, [orb], capital=50000.0, slippage_ticks=2)
    report = build_comparison_report(summaries, expected_sessions=1, min_trades_for_decision=1)

    run_dir = tmp_path / "run_001"
    write_run_artifacts(run_dir, report, manifest={"schema_version": 1, "run_id": "run_001"}, summaries=summaries)
    for fname in ("manifest.json", "decisions.jsonl", "trades.csv", "coverage.json", "equity.csv", "daily.csv", "comparison.json"):
        assert (run_dir / fname).is_file()

    with pytest.raises(FileExistsError):
        write_run_artifacts(run_dir, report, manifest={"schema_version": 1, "run_id": "run_001"})

    rc = main(["compare", "--run", str(run_dir)])
    assert rc == 0
    table_out = capsys.readouterr().out
    assert "orb_nifty_1m" in table_out and "Ranking:" in table_out

    rc_json = main(["compare", "--run", str(run_dir), "--json"])
    assert rc_json == 0
    out = json.loads(capsys.readouterr().out)
    assert out["live_enabled"] is False
    assert "orb_nifty_1m" in out["strategies"]

    # Verify new CSV columns exist.
    trades_hdr = (run_dir / "trades.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "decision_id" in trades_hdr and "order_link" in trades_hdr
    daily_hdr = (run_dir / "daily.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "residual" in daily_hdr and "note_grouping_delta" in daily_hdr
    eq_hdr = (run_dir / "equity.csv").read_text(encoding="utf-8").splitlines()[0]
    for col in ("cash", "reserved", "marked_open", "accrued_charges", "peak", "drawdown_rupees", "mark_missing"):
        assert col in eq_hdr


def test_cli_backtest_prepared_and_mixed_input_refusal(tmp_path: Path) -> None:
    import duckdb

    spot_csv, opts_csv, _ = _write_csv_fixtures(tmp_path)
    spot = pd.read_csv(spot_csv)
    db_path = tmp_path / "m.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT 'NIFTY' AS underlying, * FROM spot")

    prep_dir = tmp_path / "prep"
    rc_prep = main(
        [
            "data",
            "prepare",
            "--database",
            str(db_path),
            "--start",
            "2026-03-09",
            "--end",
            "2026-03-09",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--out",
            str(prep_dir),
        ]
    )
    assert rc_prep == 1
    prep_manifest = json.loads((prep_dir / "manifest.json").read_text(encoding="utf-8"))
    assert prep_manifest["code_fingerprint"]
    assert prep_manifest["source_files"]

    # Mixing --prepared and --spot-csv is refused with exit 2.
    assert (
        main(
            [
                "backtest",
                "--prepared",
                str(prep_dir / "manifest.json"),
                "--spot-csv",
                str(spot_csv),
                "--out",
                str(tmp_path / "mixed_out"),
            ]
        )
        == 2
    )

    # Diagnostic prepared manifest runs and writes INCOMPLETE run dir (exit 1, never ranks).
    run_dir = tmp_path / "run_prep"
    rc_bt = main(
        [
            "backtest",
            "--prepared",
            str(prep_dir / "manifest.json"),
            "--strategies",
            "orb_nifty_1m",
            "--out",
            str(run_dir),
        ]
    )
    assert rc_bt == 1
    cmp_payload = json.loads((run_dir / "comparison.json").read_text(encoding="utf-8"))
    assert list(cmp_payload["strategies"].keys()) == ["orb_nifty_1m"]
    assert cmp_payload["ranking"] is None
    assert cmp_payload["live_enabled"] is False
    assert (run_dir / "manifest.json").is_file()
    run_man = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert run_man["offline_only"] is True
    assert run_man["monthly_sql_reads"] is True
    assert run_man["months_queried"] == 1

    # Existing --out dir refused with exit 2.
    assert (
        main(
            [
                "backtest",
                "--prepared",
                str(prep_dir / "manifest.json"),
                "--strategies",
                "orb_nifty_1m",
                "--out",
                str(run_dir),
            ]
        )
        == 2
    )


def test_prepared_rollover_evidence_and_export(tmp_path):
    import duckdb
    import yaml

    db = tmp_path / "market.duckdb"
    reg = tmp_path / "registry.csv"
    terms = tmp_path / "terms.csv"
    prep = tmp_path / "prepared"
    run = tmp_path / "run"
    cfg = tmp_path / "cfg.yaml"
    config = yaml.safe_load((REPO_ROOT / "config/strategies.yaml").read_text())
    config["strategies"] = config["strategies"][:1]
    cfg.write_text(yaml.safe_dump(config))
    mappings, listings, spots, options = [], [], [], []
    for day, expiry, lot in ((10, "2026-03-10", 65), (11, "2026-03-17", 50)):
        session = f"2026-03-{day}"
        mappings.append([session, "NIFTY", "WEEK", 1, expiry, "VERIFIED", "test_fixture", "ref"])
        listings.append([session, "NIFTY", expiry, 25000, "CE", lot, 0.05, 50, "ref"])
        start = int(datetime(2026, 3, day, 9, 15, tzinfo=IST).timestamp())
        for i in range(375):
            t = start + i * 60
            px = 25000 if i < 15 else 25010
            spots.append(["NIFTY", t, px, px+1, px-1, px, 10])
            options.append(["NIFTY", "WEEK", 1, 0, "CE", t, 25000, px, 100, 101, 99, 100, 50, 15, 100])
    pd.DataFrame(mappings, columns="session_ist underlying expiry_flag expiry_code verified_expiry verification_status evidence_source evidence_ref".split()).to_csv(reg, index=False)
    pd.DataFrame(listings, columns="session_ist underlying expiry strike opt_type lot_size tick_size strike_step evidence_ref".split()).to_csv(terms, index=False)
    spot = pd.DataFrame(spots, columns="underlying ts open high low close volume".split())
    opts = pd.DataFrame(options, columns="underlying expiry_flag expiry_code rel_strike opt_type ts strike spot open high low close volume iv oi".split())
    with duckdb.connect(str(db)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT * FROM spot")
        con.execute("CREATE TABLE opt_rolling_1m AS SELECT * FROM opts")
    args = ["data", "prepare", "--database", str(db), "--config", str(cfg),
            "--start", "2026-03-10", "--end", "2026-03-11", "--expiry-registry", str(reg),
            "--contract-terms", str(terms), "--out", str(prep)]
    assert main(args) == 0
    replay = ["backtest", "--prepared", str(prep / "manifest.json"),
              "--capital", "30000", "--slippage-ticks", "0", "--out", str(run)]
    assert main(replay) == 0
    trades = pd.read_csv(run / "trades.csv")
    assert trades.expiry.tolist() == ["2026-03-10", "2026-03-17"]
    assert trades.qty.tolist() == [65, 50]
    pkg = tmp_path / "package"
    assert main(["export", "--run", str(run), "--strategy", "orb_nifty_1m", "--out", str(pkg)]) == 0
    frozen = yaml.safe_load((pkg / "strategy.yaml").read_text())
    assert frozen["account"]["capital"] == 30000
    assert frozen["execution"]["slippage_ticks"] == 0
    replay[-1] = str(tmp_path / "changed")
    for path in (reg, terms):
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        assert main(replay) == 2
        path.write_bytes(original)
    args[args.index("2026-03-11")] = "2026-03-12"
    args[-1] = str(tmp_path / "missing")
    assert main(args) == 1
    assert "2026-03-12" in json.loads((tmp_path / "missing/coverage.json").read_text())["session_issues"]


def test_cli_phase1_four_commands_help_defaults_and_live_refusal(tmp_path: Path, capsys) -> None:
    import duckdb

    parser = build_parser()
    # Help text lists all four Phase 1 commands.
    help_text = parser.format_help()
    for cmd in ("download", "backtest", "compare", "run"):
        assert cmd in help_text

    # `run` defaults to sandbox mode and refuses live mode with exit 2.
    ns = parser.parse_args(
        ["run", "--config", str(REPO_ROOT / "config" / "strategies.yaml"), "--strategy", "orb_nifty_1m", "--ce-rms-id", "10", "--pe-rms-id", "11"]
    )
    assert ns.mode == "sandbox"

    rc_live = main(
        [
            "run",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--strategy",
            "orb_nifty_1m",
            "--ce-rms-id",
            "10",
            "--pe-rms-id",
            "11",
            "--mode",
            "live",
        ]
    )
    assert rc_live == 2

    # Identical CE/PE RMS IDs refused with exit 2.
    rc_dup_id = main(
        [
            "run",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--strategy",
            "orb_nifty_1m",
            "--ce-rms-id",
            "10",
            "--pe-rms-id",
            "10",
            "--mode",
            "sandbox",
        ]
    )
    assert rc_dup_id == 2

    # `download` validates band and dates before touching creds/network.
    rc_bad_band = main(
        ["download", "--db", str(tmp_path / "d.duckdb"), "--start", "2026-03-09", "--end", "2026-03-09", "--band", "11"]
    )
    assert rc_bad_band == 2
    rc_bad_dates = main(
        ["download", "--db", str(tmp_path / "d.duckdb"), "--start", "2026-03-10", "--end", "2026-03-09", "--band", "10"]
    )
    assert rc_bad_dates == 2

    # `backtest --db --start --end --out` writes report.html, run_manifest.json, sensitivity.json (diagnostic exit 1 without independent expiry evidence).
    spot_csv, _, _ = _write_csv_fixtures(tmp_path)
    spot = pd.read_csv(spot_csv)
    db_path = tmp_path / "p1.duckdb"
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT 'NIFTY' AS underlying, * FROM spot")
    run_out = tmp_path / "bt_db_out"
    rc_bt = main(
        [
            "backtest",
            "--config",
            str(REPO_ROOT / "config" / "strategies.yaml"),
            "--db",
            str(db_path),
            "--start",
            "2026-03-09",
            "--end",
            "2026-03-09",
            "--out",
            str(run_out),
        ]
    )
    assert rc_bt == 1  # unverified / missing options -> diagnostic exit 1
    assert (run_out / "report.html").is_file()
    assert (run_out / "run_manifest.json").is_file()
    assert (run_out / "sensitivity.json").is_file()
    assert (run_out / "coverage.json").is_file()

    # `compare --run DIR` displays coverage and sensitivity summary cleanly.
    capsys.readouterr()
    rc_cmp = main(["compare", "--run", str(run_out)])
    assert rc_cmp == 0
    cmp_out = capsys.readouterr().out.lower()
    assert "coverage" in cmp_out and "sensitivity" in cmp_out

    # `python -m prism.app --help` works with PYTHONPATH=src (frozen offline invocation).
    import os
    import subprocess
    import sys

    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"))
    proc = subprocess.run([sys.executable, "-m", "prism.app", "--help"], capture_output=True, text=True, env=env)
    assert proc.returncode == 0
    assert "download" in proc.stdout and "run" in proc.stdout


def test_review_fixes_backtest_db_multi_expiry_dual_flag_and_run_refuses_unattached(tmp_path: Path) -> None:
    import duckdb
    import yaml

    # Critical #2: multi-expiry DB holding BOTH WEEK and MONTH rows (like download_history writes)
    # plus an external expiry registry must produce exit 0 and trades across BOTH expiries!
    db_path = tmp_path / "dual_exp.duckdb"
    reg_csv = tmp_path / "reg.csv"
    cfg_path = tmp_path / "cfg_one.yaml"
    cfg_data = yaml.safe_load((REPO_ROOT / "config" / "strategies.yaml").read_text(encoding="utf-8"))
    cfg_data["strategies"] = cfg_data["strategies"][:1]
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    spots, opts, regs = [], [], []
    for day, active_flag, other_flag, expiry in (
        ("2026-03-24", "WEEK", "MONTH", "2026-03-24"),
        ("2026-03-25", "MONTH", "WEEK", "2026-03-30"),
    ):
        regs.append(
            {
                "session_ist": day,
                "underlying": "NIFTY",
                "expiry_flag": active_flag,
                "expiry_code": 1,
                "verified_expiry": expiry,
                "verification_status": "VERIFIED",
                "evidence_source": "nse_bhavcopy",
                "evidence_ref": f"sha256:{day}",
            }
        )
        y, m, d = map(int, day.split("-"))
        base = int(datetime(y, m, d, 9, 15, tzinfo=IST).timestamp())
        for i in range(375):
            t = base + i * 60
            px = 25000.0 if i < 15 else 25015.0
            spots.append(("NIFTY", t, px, px + 1.0, px - 1.0, px, 100.0))
            # Active series AND non-active series (just like download_history stores!).
            opts.append(("NIFTY", active_flag, 1, 0, "CE", t, 25000.0, px, 100.0, 102.0, 98.0, 100.0, 50.0, 15.0, 100.0))
            opts.append(("NIFTY", other_flag, 1, 0, "CE", t, 25000.0, px, 300.0, 302.0, 298.0, 300.0, 50.0, 15.0, 100.0))

    pd.DataFrame(regs).to_csv(reg_csv, index=False)
    spot_df = pd.DataFrame(spots, columns="underlying ts open high low close volume".split())
    opts_df = pd.DataFrame(opts, columns="underlying expiry_flag expiry_code rel_strike opt_type ts strike spot open high low close volume iv oi".split())
    with duckdb.connect(str(db_path)) as con:
        con.execute("CREATE TABLE index_1m AS SELECT * FROM spot_df")
        con.execute("CREATE TABLE opt_rolling_1m AS SELECT * FROM opts_df")

    out_dir = tmp_path / "bt_verified_multi"
    rc = main(
        [
            "backtest",
            "--config",
            str(cfg_path),
            "--db",
            str(db_path),
            "--start",
            "2026-03-24",
            "--end",
            "2026-03-25",
            "--expiry-registry",
            str(reg_csv),
            "--out",
            str(out_dir),
        ]
    )
    assert rc == 0
    trades = pd.read_csv(out_dir / "trades.csv")
    assert sorted(trades["expiry"].unique().tolist()) == ["2026-03-24", "2026-03-30"]
    run_man = json.loads((out_dir / "run_manifest.json").read_text(encoding="utf-8"))
    assert "strategies" in run_man and "execution" in run_man and "source_files" in run_man

    assert all("rr" not in row["optimization_parameters"] for row in run_man["strategies"])

    # Without explicit feed opt-in, run stays offline.
    rc_unattached = main(
        [
            "run",
            "--config",
            str(cfg_path),
            "--strategy",
            "orb_nifty_1m",
            "--ce-rms-id",
            "10",
            "--pe-rms-id",
            "11",
            "--mode",
            "sandbox",
            "--expiry",
            "2026-03-30",
        ]
    )
    assert rc_unattached == 2
