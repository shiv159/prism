"""Causal Black-76 option series reconstruction (P0 Fix #2 + dated contract identity #3)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import math

import pandas as pd

_IST = timezone(timedelta(hours=5, minutes=30))
_EXPIRY_CLOSE_IST = time(15, 30)
_PRICE_FLOOR = 0.05
_SECONDS_PER_YEAR = 365.0 * 86400.0
_SQRT_2 = math.sqrt(2.0)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _intrinsic(forward: float, strike: float, opt_type: str) -> float:
    side = opt_type.upper()
    if side == "CE":
        return max(0.0, forward - strike)
    if side == "PE":
        return max(0.0, strike - forward)
    raise ValueError(f"opt_type must be 'CE' or 'PE', got {opt_type!r}")


def black76_price(forward: float, strike: float, t_years: float, sigma: float, opt_type: str) -> float:
    """Undiscounted Black-76 option price with 0.05 minimum tick floor."""
    intr = _intrinsic(forward, strike, opt_type)
    if forward <= 0.0 or strike <= 0.0 or t_years <= 0.0 or sigma <= 0.0:
        return max(_PRICE_FLOOR, intr)
    vol_sqrt_t = sigma * math.sqrt(t_years)
    d1 = (math.log(forward / strike) + 0.5 * vol_sqrt_t * vol_sqrt_t) / vol_sqrt_t
    d2 = d1 - vol_sqrt_t
    side = opt_type.upper()
    if side == "CE":
        price = forward * _norm_cdf(d1) - strike * _norm_cdf(d2)
    else:
        price = strike * _norm_cdf(-d2) - forward * _norm_cdf(-d1)
    return max(_PRICE_FLOOR, float(price))


def calibrate_sigma_eff(
    last_price: float,
    spot: float,
    strike: float,
    t_years: float,
    opt_type: str,
    iv_fallback: float | None = None,
) -> float | None:
    """Solve effective Black-76 volatility strictly from the last observed real print."""
    intr = _intrinsic(spot, strike, opt_type)
    if not (math.isfinite(last_price) and math.isfinite(spot) and spot > 0.0 and strike > 0.0):
        return None
    if t_years <= 0.0 or last_price <= intr + 1e-6:
        return None

    low, high = 1e-4, 5.0
    p_low = black76_price(spot, strike, t_years, low, opt_type)
    p_high = black76_price(spot, strike, t_years, high, opt_type)
    if last_price >= p_low and last_price <= p_high:
        for _ in range(60):
            mid = 0.5 * (low + high)
            p_mid = black76_price(spot, strike, t_years, mid, opt_type)
            if abs(p_mid - last_price) <= 1e-4:
                return mid
            if p_mid < last_price:
                low = mid
            else:
                high = mid
        return 0.5 * (low + high)

    if iv_fallback is not None and math.isfinite(iv_fallback) and iv_fallback > 0.0:
        return float(iv_fallback)
    return None


def quarantine_spikes(frame: pd.DataFrame, spot_frame: pd.DataFrame) -> pd.DataFrame:
    """Flag single-minute option spikes: high > 3 * max(open, close) while Spot moved < 0.2%."""
    out = frame.copy()
    if out.empty:
        out["quarantined"] = pd.Series(dtype=bool)
        return out

    spot_lookup = spot_frame[["ts", "open", "close"]].drop_duplicates(subset=["ts"], keep="last").copy()
    spot_lookup["spot_move_pct"] = (spot_lookup["close"] - spot_lookup["open"]).abs() / spot_lookup["open"].replace(0.0, float("nan"))
    merged = out.merge(spot_lookup[["ts", "spot_move_pct"]], on="ts", how="left")
    body_max = merged[["open", "close"]].max(axis=1)
    is_spike = (merged["high"] > 3.0 * body_max) & (merged["spot_move_pct"].fillna(0.0) < 0.002)
    out["quarantined"] = is_spike.to_numpy(dtype=bool)
    return out


def _expiry_epoch(expiry_date: date) -> int:
    return int(datetime.combine(expiry_date, _EXPIRY_CLOSE_IST, tzinfo=_IST).timestamp())


def rebuild_contract(
    raw_rolling: pd.DataFrame,
    spot: pd.DataFrame,
    expiry_date: date,
    strike: float,
    opt_type: str,
    *,
    underlying: str | None = None,
) -> pd.DataFrame:
    """Rebuild one dated contract strictly causally from its first valid real bar onward."""
    side = opt_type.upper()
    expiry_iso = expiry_date.isoformat()
    cols = [
        "ts", "underlying", "expiry", "open", "high", "low", "close",
        "volume", "strike", "opt_type", "fill_source", "estimated",
    ]
    if raw_rolling.empty or spot.empty:
        return pd.DataFrame(columns=cols)

    mask = (
        (raw_rolling["strike"].astype(float) == float(strike))
        & (raw_rolling["opt_type"].str.upper() == side)
    )
    # Finding #3: isolate exact dated contract when expiry/underlying columns exist.
    expiry_col = "expiry" if "expiry" in raw_rolling.columns else ("expiry_date" if "expiry_date" in raw_rolling.columns else None)
    if expiry_col is not None:
        mask &= raw_rolling[expiry_col].astype(str) == expiry_iso
    if underlying is not None and "underlying" in raw_rolling.columns:
        mask &= raw_rolling["underlying"].astype(str).str.upper() == underlying.upper()

    filtered = raw_rolling[mask].copy()
    if filtered.empty:
        return pd.DataFrame(columns=cols)

    inferred_underlying = (
        underlying.upper()
        if underlying is not None
        else (str(filtered["underlying"].iloc[0]).upper() if "underlying" in filtered.columns else "NIFTY")
    )

    if "rel_strike" in filtered.columns:
        filtered["_abs_rel"] = filtered["rel_strike"].astype(float).abs()
        filtered = filtered.sort_values(["ts", "_abs_rel"], kind="mergesort").drop_duplicates(subset=["ts"], keep="first")
        filtered = filtered.drop(columns=["_abs_rel"])
    else:
        filtered = filtered.sort_values("ts", kind="mergesort").drop_duplicates(subset=["ts"], keep="first")

    cleaned = quarantine_spikes(filtered, spot)
    real_by_ts = {
        int(row["ts"]): row
        for _, row in cleaned.iterrows()
        if not bool(row["quarantined"])
    }
    if not real_by_ts:
        return pd.DataFrame(columns=cols)

    expiry_ts = _expiry_epoch(expiry_date)
    spot_sorted = spot.sort_values("ts", kind="mergesort").drop_duplicates(subset=["ts"], keep="last")

    started = False
    last_sigma: float | None = None
    output_rows: list[dict] = []

    for _, srow in spot_sorted.iterrows():
        ts = int(srow["ts"])
        spot_close = float(srow["close"])
        t_years = max(0.0, (expiry_ts - ts) / _SECONDS_PER_YEAR)

        real = real_by_ts.get(ts)
        if real is not None:
            started = True
            close_price = max(_PRICE_FLOOR, float(real["close"]))
            iv_raw = real.get("iv")
            iv_dec = None
            if pd.notna(iv_raw):
                iv_val = float(iv_raw)
                if math.isfinite(iv_val) and iv_val > 0.0:
                    # Confirmed against live Dhan v2 rollingoption: IV is always in percent units.
                    iv_dec = iv_val / 100.0
            calibrated = calibrate_sigma_eff(
                close_price,
                float(real.get("spot", spot_close)),
                float(strike),
                t_years,
                side,
                iv_fallback=iv_dec,
            )
            if calibrated is not None:
                last_sigma = calibrated
            output_rows.append(
                {
                    "ts": ts,
                    "underlying": inferred_underlying,
                    "expiry": expiry_iso,
                    "open": float(real["open"]),
                    "high": float(real["high"]),
                    "low": float(real["low"]),
                    "close": close_price,
                    "volume": float(real["volume"]),
                    "strike": float(strike),
                    "opt_type": side,
                    "fill_source": "REAL",
                    "estimated": False,
                }
            )
            continue

        if not started:
            continue

        synth_price = black76_price(
            spot_close,
            float(strike),
            t_years,
            last_sigma if last_sigma is not None else 0.0,
            side,
        )
        output_rows.append(
            {
                "ts": ts,
                "underlying": inferred_underlying,
                "expiry": expiry_iso,
                "open": synth_price,
                "high": synth_price,
                "low": synth_price,
                "close": synth_price,
                "volume": 0.0,
                "strike": float(strike),
                "opt_type": side,
                "fill_source": "B76_SYNTH",
                "estimated": True,
            }
        )

    return pd.DataFrame(output_rows, columns=cols)
