import pytest

from prism.app import build_parser, main
from prism.core.execution import load_execution_config


@pytest.mark.parametrize("command", ["run", "paper", "approve-observation"])
def test_cli_does_not_manage_openalgo(command):
    with pytest.raises(SystemExit):
        build_parser().parse_args([command])


@pytest.mark.parametrize("args", [
    ["backtest", "--prepared", "plan", "--out", "run"],
    ["backtest", "--strategies", "old", "--prepared", "plan", "--out", "run"],
    ["backtest", "--strategy", "x", "--prepared", "plan", "--out", "run", "--config", "old.yaml"],
    ["parity", "replay"],
])
def test_removed_strategy_routes(args):
    with pytest.raises(SystemExit):
        build_parser().parse_args(args)


def test_reject_strategy_definitions(tmp_path):
    path = tmp_path / "execution.yaml"
    path.write_text("mode_expected: sandbox\naccount: {capital: 100}\nstrategies: []")
    with pytest.raises(ValueError, match="strategies"):
        load_execution_config(path)


def test_missing_plugin_fails_closed(tmp_path):
    assert main(["backtest", "--plugins", str(tmp_path), "--strategy", "ema_nifty_1m",
                 "--prepared", "plan", "--out", str(tmp_path / "out")]) == 2
    assert not (tmp_path / "out").exists()
