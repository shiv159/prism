import pytest
from probe_sdk import portfolio


@pytest.mark.parametrize("capital,slots", [(150,1), (10000,2)])
def test_competing_entries(capital, slots):
    if slots == 1:
        with pytest.warns(Warning, match="account_margin"):
            p = portfolio(capital)
    else:
        p = portfolio(capital)
    assert p.orders.reject_code.eq("account_margin").sum() == (2-slots)*6
    assert p.trades.strategy.value_counts().to_dict() == {
        k:6 for k in ("Alpha","Beta")[:slots]}
    for time, row in p.account.iterrows():
        held = 9 <= time.hour <= 14 and 17 <= time.minute <= 20
        margin = slots * 100 if held else 0
        assert row.margin_rupees == margin
        assert row.free_cash_rupees == pytest.approx(row.equity_rupees - margin)
    assert p.account.iloc[0].free_cash_rupees == capital
