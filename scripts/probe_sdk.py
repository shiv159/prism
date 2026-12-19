import pandas as pd
import openalgo.backtest as bt
from openalgo import ta
from openalgo.indicators import causality
from openalgo.backtest import reference, costs, calendar, resample, metrics, report


class Alpha(bt.Strategy):
    symbol = "RELIANCE"
    exchange = "NSE"
    interval = "1m"

    def on_bar(self, bar):
        if self.now.minute == 16:
            self.buy(qty=1)
        if self.now.minute == 20:
            self.exit()


class Beta(Alpha):
    pass


def portfolio(capital=10000):
    times = pd.date_range("2026-03-10 09:15", periods=375, freq="min", tz="Asia/Kolkata")
    bars = pd.DataFrame(dict(open=100., high=101., low=99., close=100., volume=1000), index=times)
    return bt.backtest([Alpha, Beta], capital=capital, account_capital=capital, data=bars)


def check_sdk():
    result = portfolio()
    trades = result.trades.rename(columns={
        "direction": "side", "entry_units": "quantity",
        **{name + "_rupees": name for name in
           ("entry_price", "exit_price", "gross_pnl", "net_pnl", "costs")}
    })
    trades["side"] = trades.side.map({"long":"BUY","short":"SELL"})
    performance = metrics.analyse(result.equity, exchanges="NSE", trades=trades,
                                  opening_wealth=10000)
    metrics.monte_carlo(performance, simulations=10, resample="trades", seed=42)
    charges = costs.trade_costs(["BUY", "SELL"], [100., 102.], [65, 65],
                                "2026-03-10", "NFO_OPT", brokerage=costs.flat(20))
    note = costs.contract_note(charges)
    return {"trades": trades.groupby("strategy").size().to_dict(),
            "closing_equity": float(result.equity.iloc[-1]), "note_rows": len(note)}


def reference_checks():
    """Plan hypotheses, not independent exchange evidence."""
    t = reference.default_tables()
    c = calendar.Calendar()
    observations = {}
    for expiry in ("2021-06-24", "2021-09-30", "2023-09-28", "2024-07-25",
                   "2025-03-27", "2025-09-30", "2026-03-30"):
        observations[expiry] = {
            name: t.lot_size(name, "NFO", expiry, expiry)
            for name in ("NIFTY","BANKNIFTY")
        }
    end = c.session("NFO", "2026-12-18")[1]
    return dict(lots=observations,
                nifty_shift=list(map(str,t.expiries("NIFTY","NFO","2025-08-28","2025-09-09",c))),
                bank_nov=list(map(str,t.expiries("BANKNIFTY","NFO","2024-11-01","2024-11-30",c))),
                nfo_close=str(pd.Timestamp(end,tz="Asia/Kolkata")))
