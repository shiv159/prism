import json
import sys
import pytest
import probe_contracts as cli


def test_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRISM_DATA_DIR",str(tmp_path/"prism-data"))
    monkeypatch.setattr(cli,"ROOT",tmp_path/"project")
    (cli.ROOT/"config").mkdir(parents=True)
    (cli.ROOT/"config/execution.yaml").write_text(
        "mode_expected: sandbox\naccount: {capital: 10}\nroutes: {analyzer: {live_enabled: false}}")
    monkeypatch.setenv("DHAN_ACCESS_TOKEN","secret-canary")
    monkeypatch.setattr(sys,"argv",["probe","--offline"])
    cli.main()
    first = capsys.readouterr().out
    cli.main()
    assert first == capsys.readouterr().out
    assert json.loads(first)["gate"] == "HOLD"
    for name in ("offline.md","offline.json"):
        content = (tmp_path/"prism-data"/name).read_text()
        assert first.strip() in content and "secret-canary" not in content


@pytest.mark.parametrize("flag",["--historical","--sandbox"])
def test_disabled(flag,monkeypatch):
    monkeypatch.setattr(sys,"argv",["probe",flag])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 2



def test_mock_never_qualifies_server():
    result = cli.probe_openalgo.evidence()
    assert result["sdk"] == "2.4.1"
    assert result["server"]["revision"] is None
    assert result["server"]["isolated"] is None
    assert result["selected_route"] is None
    assert result["gate"] == "HOLD"
    for kind in ("signal", "batch"):
        assert result["routes"][kind] == dict.fromkeys(
            ["A1", "A2", "A3", "A4", "A5"], "UNVERIFIED")
