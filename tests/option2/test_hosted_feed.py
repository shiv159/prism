from datetime import datetime

import pandas as pd
import pytest

from prism.core.context import DataRequirements
from prism.hosted.evidence import EvidenceWriter, read_events
from prism.hosted.feed import iter_closed_bars

T = int(datetime.fromisoformat("2026-12-23T09:15:00+05:30").timestamp())


class Client:
    def __init__(self, offsets, start):
        self.offsets = offsets
        self.now = T + start

    def subscribe_ltp(self, instruments, on_data_received):
        self.receive = on_data_received

    def clock(self):
        if hasattr(self, "receive") and not getattr(self, "busy", False):
            if getattr(self, "fresh", False):
                self.fresh = False
                return self.now
            self.busy = True
            if self.offsets:
                self.fresh = True
                offset = self.offsets.pop(0)
                self.now = max(self.now, T + offset)
                self.receive(
                    dict(
                        symbol="NIFTY",
                        exchange="NSE_INDEX",
                        timestamp=T + offset,
                        ltp=100 + offset,
                        volume=1000 - offset,
                    )
                )
            elif getattr(self, "idle", False):
                self.now += 181
            else:
                self.idle = True
            self.busy = False
        return self.now

    def history(self, **kwargs):
        return pd.DataFrame(
            [[100] * 4],
            columns="open high low close".split(),
            index=pd.to_datetime([T], unit="s", utc=True),
        )


def run(offsets, start=0):
    client = Client(offsets, start)
    events = []
    bars = list(iter_closed_bars(client, DataRequirements(), client.clock, events))
    return bars, events


def test_overlap_one_close():
    bars, _ = run([60, 120], 60)
    assert [bar.ts for bar in bars] == [T + 60]


def test_midminute_start():
    bars, events = run([30, 60], 30)
    assert not bars and any(e["type"] == "bar" and e["warmup"] for e in events)


def test_late_tick_frozen_close():
    bars, _ = run([0, 60, 59])
    assert bars[0].close == 100


def test_reconnect_gap():
    bars, events = run([0, 120])
    assert not bars and events[-1]["type"] == "halt"


def test_missing_last_tick():
    assert not run([0])[0]


def test_silence_without_callback():
    assert run([])[1][-1]["reason"] == "feed_silence"


def test_cumulative_volume_reset():
    assert run([0, 60])[0][0].volume == 0


def test_tape(tmp_path):
    path = tmp_path / "events.jsonl"
    with EvidenceWriter(path) as writer:
        writer.append(dict(type="decision", api_key="hidden"))
    assert "hidden" not in path.read_text()
    assert read_events(path)[0]["seq"] == 1
    path.write_bytes(path.read_bytes()[:-2])
    with pytest.raises(ValueError):
        read_events(path)
