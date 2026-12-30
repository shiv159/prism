"""NIFTY opening-range breakout on completed one-minute session bars."""

from datetime import datetime, timedelta, timezone

STRATEGY = {
    "id": "orb_nifty_1m",
    "version": "2.0",
    "underlying": "NIFTY",
    "timeframe": "1m",
}
PARAMS = {"range_minutes": 15}
RMS = {
    "strike": "ATM",
    "lots": 1,
    "stop_loss_pct": 20,
    "target_pct": 40,
    "entry_until": "15:00",
    "exit_at": "15:05",
    "max_trades_per_day": 2,
    "overall_stop_loss": 2400,
    "max_daily_loss": 5000,
}


def calculate_signals(df):
    minutes = PARAMS["range_minutes"]
    if type(minutes) is not int or minutes < 1:
        raise ValueError("range_minutes must be a positive integer")
    if len(df) <= minutes:
        return None
    ist = timezone(timedelta(hours=5, minutes=30))
    current = datetime.fromtimestamp(int(df.ts.iat[-1]), ist)
    if current.strftime("%H:%M") >= RMS["exit_at"]:
        return None

    opening = df.iloc[:minutes]
    if not opening.ts.diff().iloc[1:].eq(60).all():
        return None
    high, low = opening.high.max(), opening.low.min()
    # A close back inside the range re-arms both sides. A direct reversal
    # also qualifies, even without an intervening close inside the range.
    previous, close = df.close.iat[-2], df.close.iat[-1]
    if previous <= high < close:
        return "CE"
    if previous >= low > close:
        return "PE"
    return None
