"""Example for testing plugin mechanics. No performance claim."""

STRATEGY = {
    "id": "momentum",
    "version": "1.0",
    "underlying": "NIFTY",
    "timeframe": "1m",
}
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
PERSISTENT_STATE = {"last_direction": None}


def evaluate(client, df, state, now):
    if len(df) < 21:
        return None
    fast = df.close.ewm(span=9, adjust=False).mean().iloc[-1]
    slow = df.close.ewm(span=21, adjust=False).mean().iloc[-1]
    direction = "CE" if fast > slow else "PE" if fast < slow else None
    if direction is None or direction == state["last_direction"]:
        return None
    book = client.positionbook()
    if book["status"] != "success":
        raise ValueError("Position data unavailable")
    state["last_direction"] = direction
    if not any(int(p["quantity"]) for p in book["data"]):
        return direction
    return None
