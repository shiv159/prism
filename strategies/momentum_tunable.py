"""Example for testing plugin mechanics. No performance claim."""

STRATEGY = {
    "id": "momentum_tunable",
    "version": "1.1",
    "require_flat_account": True,
    "underlying": "NIFTY",
    "timeframe": "1m",
}
PARAMS = {"fast": 9, "slow": 21}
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
    if not 0 < PARAMS["fast"] < PARAMS["slow"]:
        raise ValueError("Require 0 < fast < slow")
    if len(df) < PARAMS["slow"]:
        return None
    fast = df.close.ewm(span=PARAMS["fast"], adjust=False).mean().iloc[-1]
    slow = df.close.ewm(span=PARAMS["slow"], adjust=False).mean().iloc[-1]
    direction = "CE" if fast > slow else "PE" if fast < slow else None
    if direction is None or direction == state["last_direction"]:
        return None
    state["last_direction"] = direction
    return direction
