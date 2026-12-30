from tests.probes.test_native_options import ATM, fixture, run as native_run


def test_zero_volume_option_skipped_in_native_probe():
    s, p = fixture()
    no_vol = p.copy()
    no_vol.iloc[16, no_vol.columns.get_loc("volume")] = 0
    nr, events = native_run(s, p, {ATM: no_vol})
    assert len(nr.trades) == 0
    assert any(ev[2] == "miss" for ev in events)


def test_native_probe_handles_spot_index_named_ts() -> None:
    s, p = fixture()
    nr, _ = native_run(s.rename_axis("ts"), p, {ATM: p})
    assert len(nr.trades) == 1
