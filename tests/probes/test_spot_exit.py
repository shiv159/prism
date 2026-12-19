from datetime import datetime, date
import pytest
from rms_fixtures import Decision, outcome, qualify


day = date(2026,3,10)
d = Decision("alpha", datetime(2026,3,10,10,25), "NIFTY",day,"CE",1,50,22000,65,21980)


@pytest.mark.parametrize("kind,expected", [("batch","start"),("signal","long_entry")])
def test_frozen_contract(kind,expected):
    def check(leg, **kw):
        return qualify(d,"sandbox",True,kind,leg,day,**kw)
    assert check(d.contract) == expected
    assert check(d.contract,shadow=True) == "SHADOW"
    for index, wrong in enumerate(["BANKNIFTY", date(2026,3,17),"PE",22100,130]):
        leg = list(d.contract)
        leg[index] = wrong
        assert check(tuple(leg)) == "HOLD"
    assert qualify(d,"sandbox",False,kind,d.contract,day) == "HOLD"
    assert qualify(d,"sandbox",True,kind,d.contract,date(2026,3,11)) == "HOLD"


def test_spot_exit_and_late_fill():
    def event(spot, status="PROTECTED", qty=65, working=True, matches=1, halt=False):
        return outcome(d,spot,stop_state=status,remaining=qty,working=working,
                       matched=matches,halted=halt)
    assert event(22010) == "PROTECTED"
    assert event(21980) == event(22010,halt=True) == "WAIT_FOR_RMS"
    assert event(21980,"UNKNOWN") == "FREEZE"
    assert event(21980,"CANCELLED",30,False) == "VERIFY_RMS_EXIT"
    assert event(21980,"FILLED",0,False) == "FLAT"
    assert event(21980,"FILLED",0,True) == "FREEZE"
    for matches in [0,2]:
        assert event(21980,matches=matches) == "FREEZE"
