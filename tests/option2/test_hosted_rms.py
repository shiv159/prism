from copy import deepcopy
from datetime import datetime

import pytest

from prism.core.decisions import IST
from prism.hosted.guard import HostedGuard
from prism.hosted.rms import BASELINE, config_digest, reconcile_pair, request_start


class Fake:
    day = "2026-12-23"
    now = datetime(2026, 12, 23, 10, tzinfo=IST).timestamp()

    def __init__(self, path):
        self.path = path
        cfg = dict(
            BASELINE,
            expiry="2026-12-29",
            lot_size=65,
            quantity=65,
            tick_size=0.05,
            slippage_reserve=10,
        )
        ids = dict(CE=1, PE=2)
        self.binding = dict(
            account_alias="fixture",
            rms_ids=ids,
            config=cfg,
            rms_config_digest=config_digest(cfg),
        )
        self.data = dict(
            complete=True,
            owner="hosted",
            mode="sandbox",
            account_alias="fixture",
            session_date=self.day,
            runs=[],
            orders=[],
            fills=[],
            events=[],
            positions=[],
            status={
                i: dict(
                    side=s, mode="sandbox", config=deepcopy(cfg), active_run_id=None
                )
                for s, i in ids.items()
            },
        )
        self.calls = []
        self.direct = 0
        self.drift = 0
        self.timeout = False

    def guard(self):
        return HostedGuard(self.path, lambda: self.now, lambda d, b: True)

    def snapshot(self, *args):
        return deepcopy(dict(self.data, as_of=self.now))

    def decision(self, side="CE"):
        return dict(
            ts=self.now,
            feed_ts=self.now,
            decision_id=f"{side}-{self.now}",
            contract=dict(
                underlying="NIFTY",
                expiry="2026-12-29",
                strike=24000,
                opt_type=side,
                quantity=65,
                lot_size=65,
                tick_size=0.05,
                exchange="NFO",
                product="MIS",
            ),
        )

    def placeorder(self, **kwargs):
        self.direct += 1

    def batch_start(self, *, strategy_id, mode, decision_id):
        self.calls.append((strategy_id, mode))
        if self.timeout:
            raise TimeoutError
        contract = self.decision("CE" if strategy_id == 1 else "PE")["contract"]
        ack = dict(
            rms_strategy_id=strategy_id,
            rms_run_id=len(self.calls),
            mode=mode,
            decision_id=decision_id,
        )
        self.data["runs"].append(
            dict(
                ack,
                session_date=self.day,
                owner="hosted",
                status="active",
                expected_contract=contract,
                contract=dict(contract, strike=24000 + self.drift),
            )
        )
        return ack

    def start(self, side="CE"):
        return request_start(self.decision(side), self.binding, self, self.guard())

    def state(self):
        return reconcile_pair(self, self.binding, self.day, self.guard())

    def close(self, loss=0):
        self.data["runs"][-1].update(status="closed", gross_pnl=-loss, costs=50)
        self.now += 60


@pytest.mark.parametrize("change", [{"mode": "live"}, {"side": "PE"}, {"config": {}}])
def test_wrong_mode_or_config(tmp_path, change):
    f = Fake(tmp_path / "guard")
    f.data["status"][1].update(change)
    assert f.start("PE")["status"] == "blocked"
    assert not f.calls and not f.direct


def test_truncated_runs(tmp_path):
    f = Fake(tmp_path / "guard")
    f.data["complete"] = False
    assert not f.state()["eligible"]
    f.start()
    assert not f.calls


@pytest.mark.parametrize(("loss", "starts"), [(2440, 2), (2441, 1)])
def test_ce_pe_shared_budget(tmp_path, loss, starts):
    f = Fake(tmp_path / "guard")
    assert f.start()["status"] == "started"
    f.close(loss)
    f.start("PE")
    if starts == 2:
        f.close()
    f.start()
    assert f.calls == [(1, "sandbox"), (2, "sandbox")][:starts]
    assert not f.direct


def test_wrong_contract(tmp_path):
    f = Fake(tmp_path / "guard")
    f.drift = 50
    result = f.start()
    assert result["alerts"] == ["contract_mismatch"]
    assert not result["exact_match"]
    f.close()
    f.start("PE")
    assert len(f.calls) == 1


def test_require_pre_entry(tmp_path):
    f = Fake(tmp_path / "guard")
    f.binding["require_exact_pre_entry"] = True
    f.start()
    assert not f.calls


def test_recheck_authority(tmp_path):
    f = Fake(tmp_path / "guard")
    g = f.guard()
    approvals = iter([True, False])
    g.authority = lambda d, b: next(approvals)
    request_start(f.decision(), f.binding, f, g)
    assert not f.calls
