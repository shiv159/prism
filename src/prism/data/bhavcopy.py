"""Offline NSE UDiFF F&O BhavCopy matcher for verified expiry and contract-term CSVs.

No network calls, broker clients, credentials, or DuckDB writes.
Matches Dhan rolling option observations in DuckDB against local NSE UDiFF F&O
BhavCopy files (``.csv.zip`` or ``.csv``), scores candidate expiries conservatively,
and refuses to mark ambiguous or weak matches as ``VERIFIED``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
import csv
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
from typing import Any
import zipfile

import duckdb

from prism.core.reference import reference
from prism.data.contract_planner import load_contract_terms, load_expiry_registry

_IST = timezone(timedelta(hours=5, minutes=30))
_MARKET_OPEN_HHMM = (9, 15)
_MARKET_CLOSE_HHMM = (15, 29)
_DATE_RE = re.compile(r"(20\d{2})(\d{2})(\d{2})")
_DEFAULT_TICK_REF = "NSE/FAOP/67135"
_REQUIRED_BHAV_COLS = frozenset(
    {
        "TradDt",
        "FinInstrmTp",
        "TckrSymb",
        "XpryDt",
        "StrkPric",
        "OptnTp",
        "OpnPric",
        "HghPric",
        "LwPric",
        "ClsPric",
        "LastPric",
        "OpnIntrst",
        "TtlTradgVol",
        "NewBrdLotQty",
    }
)


@dataclass(frozen=True)
class BhavContract:
    session_ist: str
    expiry: str
    actual_expiry: str
    strike: Decimal
    opt_type: str
    open: float
    high: float
    low: float
    close: float
    last: float
    oi: float
    volume: float
    lot_size: int


@dataclass(frozen=True)
class RollingSummary:
    strike: Decimal
    opt_type: str
    first_ts: int
    last_ts: int
    first_open: float
    high: float
    low: float
    last_close: float
    volume_sum: float
    oi_last: float
    bar_count: int
    has_session_open: bool
    has_session_close: bool


@dataclass(frozen=True)
class ExpiryScore:
    expiry: str
    matched: int
    missing: int
    open_checked: int
    open_exact: int
    close_checked: int
    bounds_ok: int
    mean_last_err: float | None
    vol_ratio: float | None
    oi_err_pct: float | None
    actual_exp_diffs: int
    lot_sizes: tuple[int, ...]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_strike(raw: str) -> Decimal:
    return Decimal(str(raw).strip()).normalize()


def _format_strike(val: Decimal) -> str:
    if val == val.to_integral_value():
        return str(int(val))
    return format(val.normalize(), "f")


def _parse_iso_date(raw: str | None) -> str:
    text = str(raw or "").strip()[:10]
    return date.fromisoformat(text).isoformat()


def _ist_hhmm(ts: int) -> tuple[int, int]:
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_IST)
    return dt.hour, dt.minute


def index_bhavcopy_dirs(dirs: Sequence[Path]) -> dict[str, Path]:
    """Index local UDiFF F&O BhavCopy ``.csv.zip`` / ``.csv`` files by ISO trading date."""
    indexed: dict[str, Path] = {}
    for directory in dirs:
        root = Path(directory)
        if not root.is_dir():
            raise FileNotFoundError(f"BhavCopy directory not found: {root}")
        candidates = sorted(
            p for p in root.rglob("*")
            if p.is_file()
            and "bhavcopy" in p.name.lower()
            and (p.name.lower().endswith(".csv.zip") or p.name.lower().endswith(".csv"))
        )
        for path in candidates:
            match = _DATE_RE.search(path.name)
            if not match:
                continue
            y, m, d = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
            try:
                day_iso = date(y, m, d).isoformat()
            except ValueError:
                continue
            prev = indexed.get(day_iso)
            if prev is not None and prev.resolve() != path.resolve():
                if _sha256_file(prev) != _sha256_file(path):
                    raise ValueError(
                        f"Conflicting BhavCopy files for {day_iso}: {prev} vs {path}"
                    )
                continue
            indexed[day_iso] = path
    return indexed


def parse_bhavcopy_file(
    path: Path,
    *,
    expected_session: str,
    underlying: str = "NIFTY",
) -> tuple[dict[str, dict[tuple[Decimal, str], BhavContract]], str]:
    """Parse one NSE UDiFF F&O BhavCopy ZIP/CSV and return contracts grouped by expiry."""
    sha = _sha256_file(path)
    target_u = underlying.strip().upper()
    by_expiry: dict[str, dict[tuple[Decimal, str], BhavContract]] = defaultdict(dict)

    def _consume(stream: io.TextIOBase) -> None:
        reader = csv.DictReader(stream)
        fields = set(reader.fieldnames or ())
        missing = _REQUIRED_BHAV_COLS - fields
        if missing:
            raise ValueError(f"{path.name} missing required UDiFF columns: {sorted(missing)}")
        for row in reader:
            if (row.get("FinInstrmTp") or "").strip().upper() != "IDO":
                continue
            if (row.get("TckrSymb") or "").strip().upper() != target_u:
                continue
            opt_type = (row.get("OptnTp") or "").strip().upper()
            if opt_type not in ("CE", "PE"):
                continue
            trad_dt = _parse_iso_date(row.get("TradDt"))
            if trad_dt != expected_session:
                raise ValueError(
                    f"{path.name} contains TradDt={trad_dt}, expected {expected_session}"
                )
            exp = _parse_iso_date(row.get("XpryDt"))
            raw_act = (row.get("FininstrmActlXpryDt") or "").strip()
            actual_exp = _parse_iso_date(raw_act) if raw_act else exp
            strike = _parse_strike(row["StrkPric"])
            lot_raw = _parse_float(row.get("NewBrdLotQty"))
            opn = _parse_float(row.get("OpnPric"))
            hgh = _parse_float(row.get("HghPric"))
            low = _parse_float(row.get("LwPric"))
            cls = _parse_float(row.get("ClsPric"))
            last = _parse_float(row.get("LastPric"))
            oi = _parse_float(row.get("OpnIntrst")) or 0.0
            vol = _parse_float(row.get("TtlTradgVol")) or 0.0
            if (
                lot_raw is None
                or lot_raw <= 0
                or int(lot_raw) != lot_raw
                or opn is None
                or hgh is None
                or low is None
                or cls is None
                or last is None
            ):
                continue
            contract = BhavContract(
                session_ist=trad_dt,
                expiry=exp,
                actual_expiry=actual_exp,
                strike=strike,
                opt_type=opt_type,
                open=opn,
                high=hgh,
                low=low,
                close=cls,
                last=last,
                oi=oi,
                volume=vol,
                lot_size=int(lot_raw),
            )
            key = (strike, opt_type)
            if key in by_expiry[exp]:
                raise ValueError(f"Duplicate BhavCopy contract {expected_session} {exp} {key}")
            by_expiry[exp][key] = contract

    if path.name.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as zf:
            csv_members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if len(csv_members) != 1:
                raise ValueError(f"Expected 1 CSV inside {path.name}, found {csv_members}")
            with zf.open(csv_members[0]) as raw:
                _consume(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))
    else:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            _consume(fh)

    return dict(by_expiry), sha


def _infer_strike_step(strikes: Iterable[Decimal]) -> int:
    uniq = sorted(set(strikes))
    diffs = [b - a for a, b in zip(uniq, uniq[1:]) if b > a]
    if not diffs:
        raise ValueError("Cannot infer strike_step from fewer than two strikes")
    smallest = min(diffs)
    if smallest <= 0 or smallest != smallest.to_integral_value():
        raise ValueError(f"Non-integer strike step inferred from BhavCopy: {smallest}")
    return int(smallest)


def _score_expiry(
    expiry: str,
    series: Sequence[RollingSummary],
    contracts: dict[tuple[Decimal, str], BhavContract],
    tick_tol: float,
) -> ExpiryScore:
    matched = missing = open_checked = open_exact = close_checked = bounds_ok = 0
    last_errs: list[float] = []
    oi_errs: list[float] = []
    vol_obs = 0.0
    vol_bhav = 0.0
    lot_sizes: set[int] = set()
    actual_diffs = 0
    tol = tick_tol + 1e-6

    for item in series:
        c = contracts.get((item.strike, item.opt_type))
        if c is None:
            missing += 1
            continue
        matched += 1
        lot_sizes.add(c.lot_size)
        if c.actual_expiry != c.expiry:
            actual_diffs += 1
        if item.has_session_open and c.open > 0:
            open_checked += 1
            if abs(item.first_open - c.open) <= tol:
                open_exact += 1
        if item.low >= c.low - tol and item.high <= c.high + tol:
            bounds_ok += 1
        if item.has_session_close:
            close_checked += 1
            ref_last = c.last if c.last > 0 else c.close
            last_errs.append(abs(item.last_close - ref_last))
            if c.oi > 0 and item.oi_last > 0:
                oi_errs.append(abs(item.oi_last - c.oi) / c.oi * 100.0)
        if item.has_session_open and item.has_session_close and c.volume > 0 and item.volume_sum > 0:
            vol_obs += item.volume_sum
            vol_bhav += c.volume

    # Check Dhan rolling volume vs BhavCopy (BhavCopy volume is contracts, Dhan is qty or contracts).
    vol_ratio: float | None = None
    if vol_bhav > 0 and vol_obs > 0:
        ratio = vol_obs / vol_bhav
        if 0.5 <= ratio <= 1.1:
            vol_ratio = round(ratio, 6)
        elif lot_sizes and len(lot_sizes) == 1:
            lot = next(iter(lot_sizes))
            qty_ratio = vol_obs / (vol_bhav * lot)
            if 0.5 <= qty_ratio <= 1.1:
                vol_ratio = round(qty_ratio, 6)

    mean_last = round(sum(last_errs) / len(last_errs), 4) if last_errs else None
    mean_oi = round(sum(oi_errs) / len(oi_errs), 3) if oi_errs else None
    return ExpiryScore(
        expiry=expiry,
        matched=matched,
        missing=missing,
        open_checked=open_checked,
        open_exact=open_exact,
        close_checked=close_checked,
        bounds_ok=bounds_ok,
        mean_last_err=mean_last,
        vol_ratio=vol_ratio,
        oi_err_pct=mean_oi,
        actual_exp_diffs=actual_diffs,
        lot_sizes=tuple(sorted(lot_sizes)),
    )


def _rank_key(score: ExpiryScore) -> tuple:
    # Higher bounds_ok, higher open_exact, higher matched, lower mean_last_err win.
    return (
        score.bounds_ok,
        score.open_exact,
        score.matched,
        -(score.mean_last_err if score.mean_last_err is not None else 1e9),
    )


def match_session_expiry(
    series: Sequence[RollingSummary],
    by_expiry: dict[str, dict[tuple[Decimal, str], BhavContract]],
    *,
    session_ist: str,
    tick_size: float,
) -> tuple[str | None, str, ExpiryScore | None, ExpiryScore | None]:
    """Return ``(verified_expiry, status, best, second)`` failing closed on ambiguity."""
    eligible = [
        _score_expiry(exp, series, contracts, tick_size)
        for exp, contracts in by_expiry.items()
        if exp >= session_ist
    ]
    eligible = [s for s in eligible if s.matched > 0]
    if not eligible:
        return None, "UNVERIFIED", None, None

    eligible.sort(key=_rank_key, reverse=True)
    best = eligible[0]
    second = eligible[1] if len(eligible) > 1 else None

    if best.bounds_ok != best.matched or best.actual_exp_diffs > 0 or len(best.lot_sizes) != 1:
        return None, "UNVERIFIED", best, second

    if best.open_checked >= 1:
        if best.open_exact != best.open_checked:
            return None, "UNVERIFIED", best, second
        runner_up_ties = (
            second is not None
            and second.bounds_ok == second.matched
            and second.bounds_ok >= best.bounds_ok
            and second.open_checked >= 1
            and second.open_exact == second.open_checked
            and (
                second.mean_last_err is None
                or best.mean_last_err is None
                or abs(second.mean_last_err - best.mean_last_err) <= 1.0
            )
        )
        if runner_up_ties:
            return None, "AMBIGUOUS", best, second
        return best.expiry, "VERIFIED", best, second

    # Missing opening bar (e.g., vendor gap at 09:15 IST): demand session-close agreement + bounds margin.
    if (
        best.matched >= 3
        and best.close_checked >= 1
        and best.mean_last_err is not None
        and best.mean_last_err <= 2.5
        and (
            second is None
            or second.bounds_ok < best.bounds_ok * 0.5
            or (
                second.mean_last_err is not None
                and second.mean_last_err > best.mean_last_err + 10.0
            )
        )
    ):
        return best.expiry, "VERIFIED", best, second

    return None, "AMBIGUOUS" if second is not None else "UNVERIFIED", best, second


def _format_evidence_ref(
    file_name: str,
    sha256: str,
    best: ExpiryScore | None,
    second: ExpiryScore | None,
    note: str = "",
) -> str:
    parts = [f"{file_name}", f"sha256={sha256}"]
    if best is not None:
        parts.extend(
            [
                f"open_exact={best.open_exact}/{best.open_checked}",
                f"bounds={best.bounds_ok}/{best.matched}",
                f"volR={best.vol_ratio}",
                f"oi_err_pct={best.oi_err_pct}",
                f"last_err={best.mean_last_err}",
            ]
        )
    if second is not None:
        parts.append(
            f"2nd={second.expiry}(open={second.open_exact}/{second.open_checked},"
            f"bounds={second.bounds_ok}/{second.matched},last_err={second.mean_last_err})"
        )
    if note:
        parts.append(note)
    return " ".join(parts)


def _load_rolling_summaries(
    db_path: Path,
    start: date,
    end: date,
    underlying: str,
) -> dict[tuple[str, str, int], list[RollingSummary]]:
    start_ts = int(datetime.combine(start, datetime.min.time(), tzinfo=_IST).timestamp())
    end_ts = int(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=_IST).timestamp())
    target_u = underlying.strip().upper()
    grouped: dict[tuple[str, str, int], list[RollingSummary]] = defaultdict(list)

    with duckdb.connect(str(db_path), read_only=True) as con:
        rows = con.execute(
            """
            SELECT
                strftime(timezone('Asia/Kolkata', to_timestamp(ts)), '%Y-%m-%d') AS day,
                UPPER(TRIM(expiry_flag)) AS expiry_flag,
                CAST(expiry_code AS INTEGER) AS expiry_code,
                CAST(strike AS DOUBLE) AS strike,
                CASE UPPER(TRIM(opt_type))
                    WHEN 'CALL' THEN 'CE'
                    WHEN 'PUT' THEN 'PE'
                    ELSE UPPER(TRIM(opt_type))
                END AS opt_type,
                MIN(ts) AS first_ts,
                MAX(ts) AS last_ts,
                arg_min(open, ts) AS first_open,
                MAX(high) AS high,
                MIN(low) AS low,
                arg_max(close, ts) AS last_close,
                SUM(volume) AS volume_sum,
                arg_max(oi, ts) AS oi_last,
                COUNT(*) AS bar_count
            FROM opt_rolling_1m
            WHERE UPPER(TRIM(underlying)) = ?
              AND ts >= ? AND ts < ?
              AND isfinite(open) AND isfinite(high) AND isfinite(low) AND isfinite(close)
              AND low > 0 AND volume >= 0 AND isfinite(strike) AND strike > 0
            GROUP BY 1, 2, 3, 4, 5
            ORDER BY 1, 2, 3, 4, 5
            """,
            [target_u, start_ts, end_ts],
        ).fetchall()

    for (
        day,
        flag,
        code,
        strike,
        side,
        first_ts,
        last_ts,
        first_open,
        high,
        low,
        last_close,
        volume_sum,
        oi_last,
        bar_count,
    ) in rows:
        if side not in ("CE", "PE") or flag not in ("WEEK", "MONTH"):
            continue
        grouped[(day, flag, int(code))].append(
            RollingSummary(
                strike=_parse_strike(str(strike)),
                opt_type=side,
                first_ts=int(first_ts),
                last_ts=int(last_ts),
                first_open=float(first_open),
                high=float(high),
                low=float(low),
                last_close=float(last_close),
                volume_sum=float(volume_sum or 0.0),
                oi_last=float(oi_last or 0.0),
                bar_count=int(bar_count),
                has_session_open=_ist_hhmm(int(first_ts)) == _MARKET_OPEN_HHMM,
                has_session_close=_ist_hhmm(int(last_ts)) == _MARKET_CLOSE_HHMM,
            )
        )
    return dict(grouped)


def build_evidence_from_bhavcopy(
    db_path: Path,
    bhavcopy_dirs: Sequence[Path],
    out_dir: Path,
    *,
    start: str | date,
    end: str | date,
    underlying: str = "NIFTY",
    tick_size: float | None = None,
    tick_ref: str = _DEFAULT_TICK_REF,
    all_expiry_strikes: bool = False,
) -> dict[str, Any]:
    """Generate validated ``expiry-registry.csv``, ``contract-terms.csv``, and ``forensics.json``."""
    start_dt = start if isinstance(start, date) else date.fromisoformat(str(start))
    end_dt = end if isinstance(end, date) else date.fromisoformat(str(end))
    if end_dt < start_dt:
        raise ValueError(f"end_date {end_dt} precedes start_date {start_dt}")
    target_u = underlying.strip().upper()
    out = Path(out_dir)
    if out.exists():
        raise FileExistsError(f"Output directory already exists: {out}")

    if tick_size is not None and (isinstance(tick_size, bool) or tick_size <= 0):
        raise ValueError("tick_size must be a positive number")

    bhav_index = index_bhavcopy_dirs(bhavcopy_dirs)
    rolling = _load_rolling_summaries(Path(db_path), start_dt, end_dt, target_u)
    if not rolling:
        raise ValueError(
            f"No opt_rolling_1m rows for {target_u} between {start_dt} and {end_dt}"
        )

    tables = reference.default_tables()
    parsed_cache: dict[str, tuple[dict[str, dict[tuple[Decimal, str], BhavContract]], str, Path]] = {}
    registry_rows: list[dict[str, Any]] = []
    terms_seen: set[tuple[str, str, str, str, str]] = set()
    terms_rows: list[dict[str, Any]] = []
    forensics: list[dict[str, Any]] = []
    counts = {"VERIFIED": 0, "AMBIGUOUS": 0, "UNVERIFIED": 0, "MISSING_BHAVCOPY": 0}

    for (day, flag, code), series in sorted(rolling.items(), key=lambda item: (item[0][1] != "WEEK", item[0][0], item[0][2])):
        bhav_path = bhav_index.get(day)
        if bhav_path is None:
            counts["MISSING_BHAVCOPY"] += 1
            counts["UNVERIFIED"] += 1
            registry_rows.append(
                {
                    "session_ist": day,
                    "underlying": target_u,
                    "expiry_flag": flag,
                    "expiry_code": code,
                    "verified_expiry": "",
                    "verification_status": "UNVERIFIED",
                    "evidence_source": "MISSING_BHAVCOPY",
                    "evidence_ref": f"No local BhavCopy file found for {day}",
                }
            )
            forensics.append({"day": day, "expiry_flag": flag, "expiry_code": code, "status": "MISSING_BHAVCOPY"})
            continue

        if day not in parsed_cache:
            by_exp, sha = parse_bhavcopy_file(bhav_path, expected_session=day, underlying=target_u)
            parsed_cache[day] = (by_exp, sha, bhav_path)
        by_expiry, sha, src_path = parsed_cache[day]

        day_tick = float(
            tick_size
            if tick_size is not None
            else tables.tick_size("NFO", "index_option", day)
        )
        verified_exp, status, best, second = match_session_expiry(
            series, by_expiry, session_ist=day, tick_size=day_tick
        )
        counts[status] += 1
        note = ""
        if verified_exp and best and best.open_checked == 0:
            note = "gap=session_open_missing"
        ref = _format_evidence_ref(src_path.name, sha, best, second, note=note)
        registry_rows.append(
            {
                "session_ist": day,
                "underlying": target_u,
                "expiry_flag": flag,
                "expiry_code": code,
                "verified_expiry": verified_exp or "",
                "verification_status": status,
                "evidence_source": "NSE_UDIFF_FO_BHAVCOPY_MATCH" if status == "VERIFIED" else "NSE_UDIFF_FO_BHAVCOPY_UNRESOLVED",
                "evidence_ref": ref,
            }
        )
        forensics.append(
            {
                "day": day,
                "expiry_flag": flag,
                "expiry_code": code,
                "status": status,
                "verified_expiry": verified_exp,
                "bhavcopy_file": src_path.name,
                "bhavcopy_sha256": sha,
                "best": best.__dict__ if best else None,
                "second": second.__dict__ if second else None,
            }
        )

        if status == "VERIFIED" and verified_exp is not None:
            contracts = by_expiry[verified_exp]
            step = _infer_strike_step(s for s, _ in contracts.keys())
            keys_to_emit = (
                sorted(contracts.keys())
                if all_expiry_strikes
                else sorted({(item.strike, item.opt_type) for item in series if (item.strike, item.opt_type) in contracts})
            )
            for strike, opt_type in keys_to_emit:
                c = contracts[(strike, opt_type)]
                strike_str = _format_strike(strike)
                dedup_key = (day, target_u, verified_exp, strike_str, opt_type)
                if dedup_key in terms_seen:
                    continue
                terms_seen.add(dedup_key)
                terms_rows.append(
                    {
                        "session_ist": day,
                        "underlying": target_u,
                        "expiry": verified_exp,
                        "strike": strike_str,
                        "opt_type": opt_type,
                        "lot_size": c.lot_size,
                        "tick_size": f"{day_tick:g}",
                        "strike_step": step,
                        "evidence_ref": (
                            f"{src_path.name} sha256={sha} "
                            f"NewBrdLotQty={c.lot_size} tick={tick_ref}"
                        ),
                    }
                )

    out.mkdir(parents=True, exist_ok=False)
    expiry_path = out / "expiry-registry.csv"
    terms_path = out / "contract-terms.csv"
    forensics_path = out / "forensics.json"

    _write_csv(
        expiry_path,
        registry_rows,
        [
            "session_ist",
            "underlying",
            "expiry_flag",
            "expiry_code",
            "verified_expiry",
            "verification_status",
            "evidence_source",
            "evidence_ref",
        ],
    )
    _write_csv(
        terms_path,
        terms_rows,
        [
            "session_ist",
            "underlying",
            "expiry",
            "strike",
            "opt_type",
            "lot_size",
            "tick_size",
            "strike_step",
            "evidence_ref",
        ],
    )
    forensics_path.write_text(json.dumps(forensics, indent=2), encoding="utf-8")

    # Round-trip validate generated CSVs with Prism's strict loaders.
    loaded_reg = load_expiry_registry(expiry_path)
    loaded_terms = load_contract_terms(terms_path)
    return {
        "expiry_registry": str(expiry_path),
        "contract_terms": str(terms_path),
        "forensics": str(forensics_path),
        "registry_rows": len(loaded_reg),
        "terms_rows": len(loaded_terms),
        "counts": counts,
    }


def _write_csv(path: Path, rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


__all__ = [
    "BhavContract",
    "ExpiryScore",
    "RollingSummary",
    "build_evidence_from_bhavcopy",
    "index_bhavcopy_dirs",
    "match_session_expiry",
    "parse_bhavcopy_file",
]
