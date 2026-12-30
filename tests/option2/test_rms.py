from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from prism import rms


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
    with rms.ownership([1, 2], "2026-12-24", "plugin:one"):
        with pytest.raises(RuntimeError):
            with rms.ownership([1, 2], "2026-12-24", "plugin:one"):
                pytest.fail()
    with pytest.raises(RuntimeError):
        with rms.ownership([1, 3], "2026-12-24", "plugin"):
            pytest.fail()
