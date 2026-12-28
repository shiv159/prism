from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from prism import rms
from prism.core.registry import load_strategy_registry
from prism.plugins import settings


def test_yaml_matches_plugin():
    rule = load_strategy_registry(Path("config/strategies.yaml")).strategies[0]
    assert rms.from_definition(rule) == settings({})


def test_full_page_requires_ordered_boundary():
    day = datetime(2026, 12, 24, 10, tzinfo=rms.IST)
    rows = [dict(strategy_id=1, started_at=day.isoformat()) for _ in range(100)]
    client = Mock()
    client.strategyruns.return_value = dict(status="success", data=rows)
    with pytest.raises(RuntimeError, match="Incomplete"):
        rms.history(client, 1, day.date())
    rows[-1]["started_at"] = (day - timedelta(days=1)).isoformat()
    assert len(rms.history(client, 1, day.date())) == 100
    rows.reverse()
    with pytest.raises(RuntimeError):
        rms.history(client, 1, day.date())


def test_dedicated_pair(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with rms.ownership([1, 2], "2026-12-24", "yaml"):
        with pytest.raises(RuntimeError):
            with rms.ownership([1, 2], "2026-12-24", "yaml"):
                pytest.fail()
    with pytest.raises(RuntimeError):
        with rms.ownership([1, 3], "2026-12-24", "plugin"):
            pytest.fail()


def test_yaml_rejects_smoke_before_waiting(tmp_path, monkeypatch):
    from prism.hosted import analyzer

    rule = load_strategy_registry(Path("config/strategies.yaml")).strategies[0]
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("STRATEGY_ID", "test_yaml")
    day = datetime(2026, 12, 24, 10, tzinfo=rms.IST)
    monkeypatch.setattr(analyzer, "now", day.timestamp)
    monkeypatch.setattr(analyzer, "sleep", lambda _: pytest.fail())
    client = Mock()
    client.strategystatus.return_value = dict(data=dict(name="Prism_smoke_CE"))
    with pytest.raises(RuntimeError, match="diagnostic"):
        analyzer.record_session(
            client, rule, sandbox_session=day.date().isoformat(), rms_ids=[1, 2]
        )
    client.strategystart.assert_not_called()
