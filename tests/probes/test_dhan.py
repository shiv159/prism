import json
import httpx
import pytest
import probe_dhan as dhan
import validate_dhan as cli


@pytest.mark.parametrize("fail_at", [None, 1, 2])
def test_verify_only_never_stores_market_data(tmp_path, monkeypatch, fail_at):
    paths = []

    def handle(req):
        paths.append(req.url.path)
        assert req.url.host == "api.dhan.co"
        assert json.loads(req.content)["fromDate"] == "2026-03-09"
        if len(paths) == fail_at:
            raise httpx.ConnectError("offline")
        return cli._mock_handler(req)

    def probe(*args, **kwargs):
        return run(*args, **kwargs, transport=httpx.MockTransport(handle), check_market_hours=False)

    run = cli.run_probe
    monkeypatch.setattr(cli, "run_probe", probe)
    monkeypatch.setattr(cli, "load_dhan", lambda: cli.DhanCreds("mock", "secret-test-token"))
    monkeypatch.setattr(cli, "store_raw_duckdb", lambda *args: pytest.fail("unexpected write"))
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path))
    assert cli.main(["--verify-only"]) == 2
    assert cli.main(["--verify-only", "--confirm-read-only-budget", "2"]) == int(bool(fail_at))
    assert paths == ["/v2/charts/intraday", "/v2/charts/rollingoption"][:fail_at]
    assert not (tmp_path / "market.duckdb").exists()
    assert "secret-test-token" not in next(tmp_path.rglob("report.json")).read_text()


def test_batch(tmp_path):
    pauses = []
    calls = []

    def handler(req):
        calls.append(req)
        body = json.loads(req.content)
        assert req.url.host == "api.dhan.co"
        assert req.method == "POST"
        _, row = dhan.fixture(None)
        if req.url.path == "/v2/charts/rollingoption":
            key = {"CALL":"ce","PUT":"pe"}[body["drvOptionType"]]
            row = {"data": {key: row}}
        else:
            assert req.url.path == "/v2/charts/intraday"
        return httpx.Response(200, json=row)

    path = dhan.mock_batch(tmp_path, handler, pauses.append)
    assert len(calls) == 10
    assert pauses == [0.26]*9
    assert path.read_text().count('"observed"') == 10
    assert "mock-canary" not in path.read_text()
    with pytest.raises(FileExistsError):
        dhan.mock_batch(tmp_path, handler, pauses.append)
    assert len(calls) == 10


@pytest.mark.parametrize("code", [200, 307, 401, 429, 502, None])
def test_stop_without_retry(tmp_path, code):
    def handler(req):
        if not code:
            raise httpx.ReadTimeout("mock-canary")
        return httpx.Response(code, headers={"Location":"https://invalid.example"},
                              json={"error":"mock-canary"})
    text = dhan.mock_batch(tmp_path, handler, lambda _: pytest.fail("retry")).read_text()
    assert "mock-canary" not in text and '"stop"' in text
    assert text.count('"attempt"') == 1
