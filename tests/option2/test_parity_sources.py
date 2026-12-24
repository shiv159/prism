import hashlib
import json

import pandas as pd
import pytest

from prism.parity.compare import compare_bars, run
from prism.parity.sources import read_snapshot

TS = int(pd.Timestamp("2026-12-21T03:45Z").timestamp())
BAR = dict(ts=TS * 1000, open=100, high=102, low=99, close=101)


def snapshot(root, name, rows, **kwargs):
    data = root / (name + ".csv")
    pd.DataFrame(rows).to_csv(data, index=False)
    manifest = root / (name + ".json")
    meta = dict(
        file=data.name,
        sha256=hashlib.sha256(data.read_bytes()).hexdigest(),
        source_kind="fixture",
        broker=None,
        adapter_revision="1",
        symbol="NIFTY",
        security_id=None,
        exchange="NSE_INDEX",
        instrument="NIFTY",
        time_unit="ms",
        timezone="UTC",
        bar_label="open",
        interval_s=60,
        revision="1",
        retrieved_at="2026-12-22T00:00Z",
    )
    manifest.write_text(json.dumps(meta | kwargs))
    return manifest


def test_epoch_ms_ist_open(tmp_path):
    df = read_snapshot(snapshot(tmp_path, "a", [BAR]))
    assert df.ts.tolist() == [TS]
    assert df.session_ist.tolist() == ["2026-12-21"]
    with pytest.raises(ValueError):
        read_snapshot(snapshot(tmp_path, "b", [BAR], time_unit="unknown"))


@pytest.mark.parametrize("suffix", ["duckdb", "parquet"])
def test_native_spot_snapshot(tmp_path, suffix):
    import duckdb

    path = snapshot(tmp_path, "spot", [dict(BAR, underlying="NIFTY")])
    data = path.with_suffix("." + suffix)
    with duckdb.connect(str(data) if suffix == "duckdb" else ":memory:") as db:
        db.execute(
            "create table index_1m as select * from read_csv_auto(?)",
            [str(path.with_suffix(".csv"))],
        )
        if suffix == "parquet":
            db.execute("copy index_1m to ? (format parquet)", [str(data)])
    meta = json.loads(path.read_text())
    meta.update(
        table="index_1m",
        file=data.name,
        sha256=hashlib.sha256(data.read_bytes()).hexdigest(),
    )
    path.write_text(json.dumps(meta))
    assert read_snapshot(path).ts.tolist() == [TS]


def test_shifted_source_is_not_autofixed(tmp_path):
    a = snapshot(tmp_path, "a", [BAR])
    b = snapshot(tmp_path, "b", [BAR], bar_label="close")
    out = tmp_path / "out"
    assert run(a, b, out) == 0
    assert len(pd.read_csv(out / "differences.csv")) == 2
    with pytest.raises(FileExistsError):
        run(a, b, out)


def test_duplicate_revision(tmp_path):
    df = read_snapshot(
        snapshot(tmp_path, "a", [BAR, BAR | dict(close=102, revision=2)])
    )
    result = compare_bars(df, df)
    assert result["left"]["duplicates"] == result["left"]["conflicts"] == 1
    assert result["exact_ohlc"] == 0


def test_zero_vs_missing_oi(tmp_path):
    a = read_snapshot(snapshot(tmp_path, "a", [BAR | dict(oi=0)]))
    b = read_snapshot(snapshot(tmp_path, "b", [BAR]))
    assert compare_bars(a, b)["oi"]["unavailable"] == 1


def test_publication_lag_is_measured_only_when_available(tmp_path):
    a = read_snapshot(snapshot(tmp_path, "api", [dict(BAR, available_at=TS + 66)]))
    b = read_snapshot(snapshot(tmp_path, "db", [BAR]))
    summary = compare_bars(a, b)
    assert summary["left"]["publication_lag_s"]["over_five_seconds"] == 1
    assert summary["left"]["publication_lag_s"]["p99"] == 6
    assert summary["right"]["publication_lag_s"]["p95"] is None


def test_held_contract_outside_band(tmp_path):
    option = BAR | dict(
        underlying="NIFTY", expiry="2026-12-22", opt_type="CE", strike=25000
    )
    a = read_snapshot(snapshot(tmp_path, "a", [option], exchange="NFO"))
    b = read_snapshot(
        snapshot(tmp_path, "b", [option | dict(strike=25050)], exchange="NFO")
    )
    assert compare_bars(a, b)["missing"] == 1


def test_rolling_exact_contract(tmp_path):
    (tmp_path / "expiry.csv").write_text(
        "session_ist,underlying,expiry_flag,expiry_code,verified_expiry,verification_status,evidence_source,evidence_ref\n"
        "2026-12-21,NIFTY,WEEK,1,2026-12-22,VERIFIED,test_fixture,ref\n"
    )
    (tmp_path / "terms.csv").write_text(
        "session_ist,underlying,expiry,strike,opt_type,lot_size,tick_size,strike_step,evidence_ref\n"
        "2026-12-21,NIFTY,2026-12-22,25000,CE,65,0.05,50,ref\n"
    )
    option = dict(BAR, underlying="NIFTY", strike=25000, opt_type="CE")
    rolling = snapshot(
        tmp_path,
        "rolling",
        [dict(option, expiry_flag="WEEK", expiry_code=1)],
        exchange="NFO",
        expiry_registry="expiry.csv",
        contract_terms="terms.csv",
    )
    fixed = snapshot(
        tmp_path, "fixed", [dict(option, expiry="2026-12-22")], exchange="NFO"
    )
    assert compare_bars(read_snapshot(rolling), read_snapshot(fixed))["exact_ohlc"] == 1
