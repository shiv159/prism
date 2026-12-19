import pandas as pd
from probe_sdk import reference_checks, report, metrics


def test_sdk_regression_only():
    observed = reference_checks()
    assert [(v["NIFTY"], v["BANKNIFTY"]) for v in observed["lots"].values()] == [
        (75,25),(50,25),(50,15),(25,15),(75,30),(75,35),(65,30)]
    assert observed["nifty_shift"] == ["2025-08-28","2025-09-02","2025-09-09"]
    assert observed["bank_nov"] == ["2024-11-06","2024-11-13","2024-11-27"]
    assert "15:45:00" in observed["nfo_close"]


def test_reporting():
    report.Layout()
    equity = pd.Series([100.,110.,105.,130.],
                       index=pd.date_range("2026-03-09",periods=4,tz="Asia/Kolkata"))
    corr = metrics.return_correlation({"alpha": equity,"beta": equity.copy()})
    assert abs(corr.iloc[0,1] - 1) < 1e-8
