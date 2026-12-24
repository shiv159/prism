from pathlib import Path
from datetime import datetime

from prism.core.decisions import IST
from prism.core.registry import load_strategy_registry
from prism.hosted.evidence import EvidenceWriter
from prism.parity.replay import replay_events
from prism.parity.report import compare_decisions, compare_tapes

ORB, EMA = load_strategy_registry(Path("config/strategies.yaml")).strategies[:2]
START = int(datetime(2026, 12, 22, 9, 15, tzinfo=IST).timestamp())


def tape(path, close=22026, extra=()):
    with EvidenceWriter(path) as writer:
        for i in range(16):
            ts = START + i * 60
            c = close if i == 15 else 22000
            writer.append(
                dict(
                    type="bar",
                    ts=ts,
                    available_ts=ts + 60,
                    warmup=i < 14,
                    open=22000,
                    high=max(22001, c),
                    low=min(21999, c),
                    close=c,
                    volume=0,
                )
            )
            if i == 14:
                for event in extra:
                    writer.append(event)
    return path


def test_identical_prefix_100_percent(tmp_path):
    rows = replay_events(tape(tmp_path / "a"), ORB)
    assert [r["signal"] is None for r in rows] == [True, False]
    assert compare_decisions(rows, rows)["match_rate"] == 1


def test_missing_no_signal_minute(tmp_path):
    rows = replay_events(tape(tmp_path / "a"), ORB)
    assert compare_decisions(rows, rows[1:])["first_divergence"] == rows[0]["ts"]
    assert compare_decisions([], [])["verdict"] != "PASS"


def test_restart_same_state(tmp_path):
    assert replay_events(tape(tmp_path / "a"), ORB) == replay_events(
        tape(tmp_path / "b", extra=[dict(type="restart")]), ORB
    )


def test_revision_after_close(tmp_path):
    assert replay_events(tape(tmp_path / "a"), ORB) == replay_events(
        tape(tmp_path / "b", extra=[dict(type="revision", ts=START, high=23000)]), ORB
    )


def test_ema_cross_flip(tmp_path):
    diff = compare_tapes(tape(tmp_path / "up"), tape(tmp_path / "down", 21970), EMA)
    assert diff["first_input_difference"] == diff["first_divergence"] == START + 900
    assert diff["match_rate"] == 0.5


def test_report_requires_logged_minutes(tmp_path):
    import json
    from hashlib import sha256
    from prism.hosted.evidence import read_events
    from prism.parity.report import run

    cfg = Path("config/strategies.yaml").resolve()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            dict(
                config_path=str(cfg), config_sha256=sha256(cfg.read_bytes()).hexdigest()
            )
        )
    )
    bars = tape(tmp_path / "bars")
    assert run(tmp_path, ORB.id, bars, tmp_path / "incomplete") == 1
    rows = iter(replay_events(bars, ORB))
    with EvidenceWriter(tmp_path / "recorded") as writer:
        for bar in read_events(bars):
            writer.append(bar)
            if not bar["warmup"]:
                writer.append(dict(type="decision", **next(rows)))
    out = tmp_path / "out"
    assert run(tmp_path, ORB.id, tmp_path / "recorded", out) == 0
    assert (
        json.loads((out / "report.json").read_text())["verdicts"]["E"] == "UNMEASURED"
    )
    assert run(tmp_path, ORB.id, bars, out) == 2


def test_rebuild_hosted_minutes_from_sdk_ticks():
    import pytest
    from prism.parity.report import _check_recorded_ticks

    def tick(offset, price):
        ts = START + offset
        return dict(type="tick", ts=ts, price=price, receipt_ts=ts, processing_ts=ts)

    rows = [
        tick(-1, 99),  # Excluded partial minute.
        tick(0, 10),
        tick(1, 11),
        tick(2, 9),
        tick(3, 10),
        tick(1, 11),  # Retransmission must not change the close.
        tick(60, 8),
        dict(
            type="bar",
            warmup=False,
            ts=START,
            open=10,
            high=11,
            low=9,
            close=10,
            first_receipt_ts=START,
            last_receipt_ts=START + 3,
            available_ts=START + 60,
            tick_count=4,
            symbol="NIFTY",
            source="live",
            volume=0,
            volume_basis="unavailable",
        ),
    ]
    assert _check_recorded_ticks(rows, "NIFTY") == dict(verified_bars=1, unique_ticks=4)
    with pytest.raises(ValueError, match="closing tick"):
        _check_recorded_ticks(rows[:-2] + rows[-1:], "NIFTY")
    with pytest.raises(ValueError, match="mismatch"):
        _check_recorded_ticks(rows[:3] + rows[4:], "NIFTY")
    with pytest.raises(ValueError, match="mismatch"):
        _check_recorded_ticks(rows[:-1] + [dict(rows[-1], close=11)], "NIFTY")
