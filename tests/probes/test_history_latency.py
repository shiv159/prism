from datetime import date
import json

import httpx
import pytest
import probe_history_latency as probe

DAY = date(2026, 12, 24)
START = probe.epoch(DAY, 9, 15)
CLOSE = START + 60
BAR = dict(timestamp=START, open=100, high=102, low=99, close=101, volume=300)
FINAL = probe.closed([BAR], START, CLOSE)


class Clock:
    t = CLOSE - 10

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def run(answers):
    clock = Clock()

    class Source:
        def fetch(self):
            clock.sleep(0.2)
            return next(answers, [BAR])

    capture = probe.sample(
        Source(), START, CLOSE, [], clock.now, clock.sleep, clock.now
    )
    return probe.summary(capture, FINAL, [])


def test_delayed_bar():
    result = run(iter([[], []]))
    assert result["missing_responses"] == 2
    assert result["first_received_s"] == pytest.approx(2, abs=0.001)
    assert result["outcome"] == "within_budget"


def test_revision_after_deadline():
    result = run(iter([[dict(BAR, close=100)]] * 5))
    assert result["revisions"] == 1
    assert result["observed_stable_from_s"] > 5
    assert result["outcome"] == "review"


def test_late_and_absent():
    assert run(iter([[]] * 5))["outcome"] == "review"
    assert run(iter([[]] * 8))["outcome"] == "unobserved"


def test_final_and_forming():
    assert probe.closed([BAR, dict(BAR, timestamp=CLOSE)], START, CLOSE) == FINAL
    with pytest.raises(ValueError):
        probe.closed([BAR, BAR], START, CLOSE)


def test_routes_and_rate_limit():
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if calls[-1].endswith("ping"):
            return httpx.Response(
                200, json={"status": "success", "data": {"broker": "dhan"}}
            )
        assert json.loads(request.content)["source"] == "api"
        return httpx.Response(429)

    from types import SimpleNamespace

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = probe.History(
            client, SimpleNamespace(host="http://localhost", api_key="fixture"), DAY
        )
        api.verify()
        clock = Clock()
        probe.sample(api, START, CLOSE, [], clock.now, clock.sleep, clock.now)
        with pytest.raises(ValueError):
            api.post("orders")
    assert calls == ["/api/v1/ping", "/api/v1/history"]


def test_absent_windows_are_not_a_pass(tmp_path):
    probe.report(tmp_path, DAY, [], None)
    result = json.loads((tmp_path / "report.json").read_text())
    assert len(result["minutes"]) == 60 and result["within_budget"] == 0
    assert not result["replacement_approved"]
