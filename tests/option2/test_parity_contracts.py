from prism.parity.report import compare_decisions


def test_atm_boundary():
    left = dict(ts=60, as_of_ts=120, signal=dict(side="CE", strike=22000))
    right = dict(left, signal=dict(side="CE", strike=22050))
    assert compare_decisions([left], [right])["verdict"] == "FAIL"
