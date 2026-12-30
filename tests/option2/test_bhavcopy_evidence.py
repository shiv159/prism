"""Tests for offline NSE UDiFF F&O BhavCopy expiry and contract-terms generator."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import zipfile

import duckdb
import pytest

from prism.data.bhavcopy import build_evidence_from_bhavcopy
from prism.data.contract_planner import load_contract_terms, load_expiry_registry

_IST = timezone(timedelta(hours=5, minutes=30))
_FIELDS = [
    "TradDt", "BizDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "ISIN",
    "TckrSymb", "SctySrs", "XpryDt", "FininstrmActlXpryDt", "StrkPric",
    "OptnTp", "FinInstrmNm", "OpnPric", "HghPric", "LwPric", "ClsPric",
    "LastPric", "PrvsClsgPric", "UndrlygPric", "SttlmPric", "OpnIntrst",
    "ChngInOpnIntrst", "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd",
    "SsnId", "NewBrdLotQty", "Rmks", "Rsvd1", "Rsvd2", "Rsvd3", "Rsvd4",
]


def _write_bhav_zip(folder: Path, day: str, rows: list[dict[str, str]]) -> Path:
    stamp = day.replace("-", "")
    zp = folder / f"BhavCopy_NSE_FO_0_0_0_{stamp}_F_0000.csv.zip"
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=_FIELDS)
    writer.writeheader()
    for row in rows:
        base = {k: "" for k in _FIELDS}
        base.update(
            TradDt=day, BizDt=day, Sgmt="FO", Src="NSE", FinInstrmTp="IDO",
            TckrSymb="NIFTY",
        )
        base.update(row)
        writer.writerow(base)
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"BhavCopy_NSE_FO_0_0_0_{stamp}_F_0000.csv", buf.getvalue())
    return zp


def _ts(day: str, hh: int, mm: int) -> int:
    y, m, d = map(int, day.split("-"))
    return int(datetime(y, m, d, hh, mm, tzinfo=_IST).timestamp())


def _create_db(path: Path, bars: list[tuple]) -> None:
    with duckdb.connect(str(path)) as db:
        db.execute("""
            CREATE TABLE opt_rolling_1m (
                underlying VARCHAR, ts BIGINT, expiry_flag VARCHAR, expiry_code INT,
                strike DOUBLE, opt_type VARCHAR, open DOUBLE, high DOUBLE,
                low DOUBLE, close DOUBLE, volume DOUBLE, oi DOUBLE
            )
        """)
        db.executemany(
            "INSERT INTO opt_rolling_1m VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", bars
        )


def test_build_evidence_verifies_week_month_and_lot_changes(tmp_path: Path):
    bhav = tmp_path / "bhav"
    bhav.mkdir()
    _write_bhav_zip(
        bhav,
        "2026-03-02",
        [
            {"XpryDt": "2026-03-02", "FininstrmActlXpryDt": "2026-03-02", "StrkPric": "24900.00", "OptnTp": "CE",
             "OpnPric": "100.00", "HghPric": "120.00", "LwPric": "80.00", "ClsPric": "95.00", "LastPric": "95.00",
             "OpnIntrst": "1000", "TtlTradgVol": "500", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-02", "FininstrmActlXpryDt": "2026-03-02", "StrkPric": "24950.00", "OptnTp": "CE",
             "OpnPric": "70.00", "HghPric": "85.00", "LwPric": "55.00", "ClsPric": "60.00", "LastPric": "60.00",
             "OpnIntrst": "900", "TtlTradgVol": "400", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-30", "FininstrmActlXpryDt": "2026-03-30", "StrkPric": "24900.00", "OptnTp": "CE",
             "OpnPric": "310.00", "HghPric": "340.00", "LwPric": "290.00", "ClsPric": "325.00", "LastPric": "325.00",
             "OpnIntrst": "2000", "TtlTradgVol": "800", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-30", "FininstrmActlXpryDt": "2026-03-30", "StrkPric": "24950.00", "OptnTp": "CE",
             "OpnPric": "280.00", "HghPric": "300.00", "LwPric": "260.00", "ClsPric": "275.00", "LastPric": "275.00",
             "OpnIntrst": "1500", "TtlTradgVol": "600", "NewBrdLotQty": "65"},
        ],
    )
    _write_bhav_zip(
        bhav,
        "2024-07-25",
        [
            {"XpryDt": "2024-07-25", "FininstrmActlXpryDt": "2024-07-25", "StrkPric": "24400.00", "OptnTp": "PE",
             "OpnPric": "50.00", "HghPric": "65.00", "LwPric": "40.00", "ClsPric": "42.00", "LastPric": "42.00",
             "OpnIntrst": "5000", "TtlTradgVol": "1000", "NewBrdLotQty": "25"},
            {"XpryDt": "2024-07-25", "FininstrmActlXpryDt": "2024-07-25", "StrkPric": "24450.00", "OptnTp": "PE",
             "OpnPric": "80.00", "HghPric": "95.00", "LwPric": "70.00", "ClsPric": "72.00", "LastPric": "72.00",
             "OpnIntrst": "6000", "TtlTradgVol": "1200", "NewBrdLotQty": "25"},
        ],
    )
    db_path = tmp_path / "m.duckdb"
    _create_db(
        db_path,
        [
            ("NIFTY", _ts("2026-03-02", 9, 15), "WEEK", 1, 24900, "CE", 100, 118, 82, 95, 500, 990),
            ("NIFTY", _ts("2026-03-02", 9, 15), "MONTH", 1, 24900, "call", 310, 338, 292, 325, 800, 1990),
            ("NIFTY", _ts("2024-07-25", 9, 15), "WEEK", 1, 24400, "PE", 50, 64, 41, 42, 1000, 4950),
        ],
    )
    out = tmp_path / "ev"
    summary = build_evidence_from_bhavcopy(
        db_path, [bhav], out, start="2024-07-25", end="2026-03-02", tick_size=0.05
    )
    assert summary["counts"]["VERIFIED"] == 3
    assert summary["counts"]["AMBIGUOUS"] == 0
    assert summary["counts"]["UNVERIFIED"] == 0

    reg = load_expiry_registry(out / "expiry-registry.csv")
    assert reg[("2026-03-02", "NIFTY", "WEEK", 1)].verified_expiry == "2026-03-02"
    assert reg[("2026-03-02", "NIFTY", "MONTH", 1)].verified_expiry == "2026-03-30"
    assert reg[("2024-07-25", "NIFTY", "WEEK", 1)].verified_expiry == "2024-07-25"

    terms = load_contract_terms(out / "contract-terms.csv")
    assert terms[("2026-03-02", "NIFTY", "2026-03-02", 24900.0, "CE")].lot_size == 65
    assert terms[("2024-07-25", "NIFTY", "2024-07-25", 24400.0, "PE")].lot_size == 25

    with pytest.raises(FileExistsError):
        build_evidence_from_bhavcopy(db_path, [bhav], out, start="2024-07-25", end="2026-03-02", tick_size=0.05)


def test_build_evidence_handles_missing_open_and_rejects_ambiguity(tmp_path: Path):
    bhav = tmp_path / "bhav"
    bhav.mkdir()
    # Day 1: missing 09:15 open bar, verified by 3 matched strikes + bounds + close margin.
    _write_bhav_zip(
        bhav,
        "2026-03-27",
        [
            {"XpryDt": "2026-03-30", "FininstrmActlXpryDt": "2026-03-30", "StrkPric": str(s), "OptnTp": "CE",
             "OpnPric": "100.00", "HghPric": "130.00", "LwPric": "80.00", "ClsPric": "110.00", "LastPric": "110.00",
             "OpnIntrst": "1000", "TtlTradgVol": "500", "NewBrdLotQty": "65"}
            for s in (24900, 24950, 25000)
        ] + [
            {"XpryDt": "2026-04-07", "FininstrmActlXpryDt": "2026-04-07", "StrkPric": str(s), "OptnTp": "CE",
             "OpnPric": "220.00", "HghPric": "250.00", "LwPric": "200.00", "ClsPric": "230.00", "LastPric": "230.00",
             "OpnIntrst": "1000", "TtlTradgVol": "500", "NewBrdLotQty": "65"}
            for s in (24900, 24950, 25000)
        ],
    )
    # Day 2: identical prices on two expiries -> AMBIGUOUS (must fail closed).
    _write_bhav_zip(
        bhav,
        "2026-03-28",
        [
            {"XpryDt": exp, "FininstrmActlXpryDt": exp, "StrkPric": str(s), "OptnTp": "CE",
             "OpnPric": "100.00", "HghPric": "130.00", "LwPric": "80.00", "ClsPric": "110.00", "LastPric": "110.00",
             "OpnIntrst": "1000", "TtlTradgVol": "500", "NewBrdLotQty": "65"}
            for exp in ("2026-03-30", "2026-04-07")
            for s in (24900, 24950)
        ],
    )
    db_path = tmp_path / "m.duckdb"
    _create_db(
        db_path,
        [
            ("NIFTY", _ts("2026-03-27", 9, 19), "WEEK", 1, s, "CE", 101, 125, 85, 115.0, 200, 950)
            for s in (24900, 24950, 25000)
        ] + [
            ("NIFTY", _ts("2026-03-27", 15, 29), "WEEK", 1, s, "CE", 112, 114, 108, 110.5, 290, 990)
            for s in (24900, 24950, 25000)
        ] + [
            ("NIFTY", _ts("2026-03-28", 9, 15), "WEEK", 1, 24900, "CE", 100, 120, 85, 110, 490, 990),
        ],
    )
    out = tmp_path / "ev"
    summary = build_evidence_from_bhavcopy(
        db_path, [bhav], out, start="2026-03-27", end="2026-03-28", tick_size=0.05
    )
    assert summary["counts"]["VERIFIED"] == 1
    assert summary["counts"]["AMBIGUOUS"] == 1
    reg = load_expiry_registry(out / "expiry-registry.csv")
    assert reg[("2026-03-27", "NIFTY", "WEEK", 1)].verification_status == "VERIFIED"
    assert reg[("2026-03-27", "NIFTY", "WEEK", 1)].verified_expiry == "2026-03-30"
    assert reg[("2026-03-28", "NIFTY", "WEEK", 1)].verification_status == "AMBIGUOUS"
    assert reg[("2026-03-28", "NIFTY", "WEEK", 1)].verified_expiry is None
    terms = load_contract_terms(out / "contract-terms.csv")
    assert ("2026-03-28", "NIFTY", "2026-03-30", 24900.0, "CE") not in terms


def test_build_evidence_missing_bhavcopy_marks_unverified(tmp_path: Path):
    bhav = tmp_path / "empty"
    bhav.mkdir()
    db_path = tmp_path / "m.duckdb"
    _create_db(
        db_path,
        [("NIFTY", _ts("2026-03-02", 9, 15), "WEEK", 1, 24900, "CE", 100, 110, 90, 105, 100, 500)],
    )
    out = tmp_path / "ev"
    summary = build_evidence_from_bhavcopy(
        db_path, [bhav], out, start="2026-03-02", end="2026-03-02", tick_size=0.05
    )
    assert summary["counts"]["MISSING_BHAVCOPY"] == 1
    assert summary["counts"]["UNVERIFIED"] == 1
    reg = load_expiry_registry(out / "expiry-registry.csv")
    assert reg[("2026-03-02", "NIFTY", "WEEK", 1)].verification_status == "UNVERIFIED"


def test_build_evidence_ignores_zero_volume_carried_forward_bars(tmp_path: Path):
    bhav = tmp_path / "bhav"
    bhav.mkdir()
    _write_bhav_zip(
        bhav,
        "2026-03-04",
        [
            {"XpryDt": "2026-03-30", "FininstrmActlXpryDt": "2026-03-30", "StrkPric": "24300.00", "OptnTp": "CE",
             "OpnPric": "550.00", "HghPric": "769.20", "LwPric": "529.05", "ClsPric": "678.45", "LastPric": "679.00",
             "OpnIntrst": "20000", "TtlTradgVol": "500", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-30", "FininstrmActlXpryDt": "2026-03-30", "StrkPric": "24250.00", "OptnTp": "CE",
             "OpnPric": "602.25", "HghPric": "803.15", "LwPric": "596.25", "ClsPric": "735.60", "LastPric": "701.95",
             "OpnIntrst": "14430", "TtlTradgVol": "594", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-24", "FininstrmActlXpryDt": "2026-03-24", "StrkPric": "24300.00", "OptnTp": "CE",
             "OpnPric": "500.00", "HghPric": "700.00", "LwPric": "480.00", "ClsPric": "620.00", "LastPric": "620.00",
             "OpnIntrst": "5000", "TtlTradgVol": "100", "NewBrdLotQty": "65"},
            {"XpryDt": "2026-03-24", "FininstrmActlXpryDt": "2026-03-24", "StrkPric": "24250.00", "OptnTp": "CE",
             "OpnPric": "530.00", "HghPric": "720.00", "LwPric": "510.00", "ClsPric": "640.00", "LastPric": "640.00",
             "OpnIntrst": "5000", "TtlTradgVol": "100", "NewBrdLotQty": "65"},
        ],
    )
    db_path = tmp_path / "m.duckdb"
    _create_db(
        db_path,
        [
            ("NIFTY", _ts("2026-03-04", 9, 15), "MONTH", 1, 24300, "CE", 550.0, 595.7, 529.1, 585.25, 37375, 17225),
            # Zero-volume bar carried forward from 24300 CE (585.25 < 24250 CE LwPric 596.25).
            ("NIFTY", _ts("2026-03-04", 9, 16), "MONTH", 1, 24250, "CE", 585.25, 585.25, 585.25, 585.25, 0, 17225),
            ("NIFTY", _ts("2026-03-04", 9, 17), "MONTH", 1, 24250, "CE", 602.25, 611.1, 596.25, 611.1, 1170, 3835),
            ("NIFTY", _ts("2026-03-04", 15, 29), "MONTH", 1, 24250, "CE", 700.0, 705.0, 699.0, 701.95, 650, 14430),
            # Stale zero-volume closing bar with wrong price/OI must not corrupt close/OI check.
            ("NIFTY", _ts("2026-03-04", 15, 29), "MONTH", 1, 24300, "CE", 585.25, 585.25, 585.25, 585.25, 0, 99999),
        ],
    )
    out = tmp_path / "ev"
    summary = build_evidence_from_bhavcopy(
        db_path, [bhav], out, start="2026-03-04", end="2026-03-04", tick_size=0.05
    )
    assert summary["counts"]["VERIFIED"] == 1
    assert summary["counts"]["UNVERIFIED"] == 0
    reg = load_expiry_registry(out / "expiry-registry.csv")
    rec = reg[("2026-03-04", "NIFTY", "MONTH", 1)]
    assert rec.verification_status == "VERIFIED"
    assert rec.verified_expiry == "2026-03-30"
    assert "bounds=2/2" in rec.evidence_ref
    assert "open_exact=1/1" in rec.evidence_ref
    terms = load_contract_terms(out / "contract-terms.csv")
    assert ("2026-03-04", "NIFTY", "2026-03-30", 24250.0, "CE") in terms
    assert ("2026-03-04", "NIFTY", "2026-03-30", 24300.0, "CE") in terms
