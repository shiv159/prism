import pytest
import probe_contracts as cli
import probe_openalgo as rms
import probe_dhan as dhan
import probe_sdk as sdk


def test_offline_research_requires_explicit_live_disable():
    strategy = dict(mode="research")
    cfg = dict(mode_expected="sandbox", account=dict(capital=1), strategies=[strategy])
    with pytest.raises(ValueError):
        cli.validate_config(cfg)
    strategy["live_enabled"] = True
    with pytest.raises(ValueError):
        cli.validate_config(cfg)
    strategy["live_enabled"] = False
    cli.validate_config(cfg)


def test_sdk():
    r = sdk.check_sdk()
    assert r["trades"] == {"Alpha": 6, "Beta": 6}
    assert r["note_rows"] == 1
    assert r["closing_equity"] == pytest.approx(9995.88)


@pytest.mark.parametrize("capital,mode", [(0,"shadow"), (1,"active"), (1,"unknown")])
def test_config(capital, mode):
    with pytest.raises(ValueError):
        cli.validate_config(dict(mode_expected="sandbox", account=dict(capital=capital),
                                 strategies=[dict(mode=mode)]))


def test_budget():
    cases = dhan.manifest()
    assert len(cases) == dhan.simulate(cases, dhan.fixture) == 10
    with pytest.raises(ValueError):
        dhan.simulate(cases * 2, dhan.fixture)


@pytest.mark.parametrize("status", [401,429,502,200,None])
def test_stop(status, capsys):
    calls = []
    def reply(case):
        calls.append(case)
        if status is None:
            raise TimeoutError("secret-canary")
        return status, {"timestamp": [1,1]}
    assert dhan.simulate(dhan.manifest(), reply) == 0
    assert len(calls) == 1
    assert "secret-canary" not in str(capsys.readouterr())


@pytest.mark.parametrize("side,sign", [("CE",1),("PE",-1)])
def test_strikes(side, sign):
    for offset in (-1,0,1):
        assert rms.strike(22000,50,side,offset) == 22000 + sign*offset*50
    assert rms.strike(22025,50,side,0) == (22050 if sign == 1 else 22000)


@pytest.mark.parametrize("kind", ["signal","batch"])
def test_guard(kind):
    contract = ("NIFTY","CE",22050,"2026-03-24",65)
    for mode in ("live",None,"shadow"):
        assert rms.candidate(kind,mode,contract,contract) == "HOLD"
    assert rms.replay()[kind][1] == "HOLD"
    assert rms.candidate(kind,"sandbox",contract,contract,True) in ("long_exit","stop")


@pytest.mark.parametrize("ids,working,qty", [([],False,0),([1],False,0),
                         ([2,3],False,0),([2],True,0),([2],False,-1)])
def test_freeze(ids,working,qty):
    assert rms.recovery(ids,[1],working,qty) == "FREEZE"
    assert rms.recovery([1,2],[1],False,0) == "FLAT"
