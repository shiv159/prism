import json
import httpx
import pytest
import probe_dhan as dhan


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
