from io import BytesIO
import json
from zipfile import ZipFile

from prism.app import Workspace, DEFAULT


def call(app, path="/runs", options=None, origin="http://127.0.0.1:8731"):
    body = json.dumps(options).encode()
    env = dict(
        PATH_INFO=path,
        HTTP_HOST="127.0.0.1:8731",
        HTTP_ORIGIN=origin,
        CONTENT_TYPE="application/json",
        CONTENT_LENGTH=str(len(body)),
        REQUEST_METHOD="POST" if options is not None else "GET",
    )
    env["wsgi.input"] = BytesIO(body)
    status = []
    data = b"".join(app(env, lambda s, h: status.append(int(s.split()[0]))))
    return status[0], data


def test_workspace(tmp_path):
    app = Workspace(tmp_path)
    assert call(app, "/health")[0] == 200
    assert call(app, "/")[0] == 200
    assert call(app, options=DEFAULT, origin="https://other.example")[0] == 403
    assert call(app, options=DEFAULT | {"strategy": "live"})[0] == 400
    assert call(app, options=DEFAULT | {"lots": True})[0] == 400
    assert call(app, options=DEFAULT | {"slip": float("nan")})[0] == 400
    with app.lock:
        assert call(app, options=DEFAULT)[0] == 409
    status, body = call(app, options=DEFAULT | {"capital": 1000})
    assert status == 201
    data = json.loads(body)
    assert data["summary"]["trades"] == 0
    assert data["events"][0][-1] == "rejected"
    restarted = Workspace(tmp_path)
    assert json.loads(call(restarted)[1])[0]["id"] == data["id"]
    path = "/runs/" + data["id"]
    assert call(restarted, path)[1] == body
    archive = ZipFile(BytesIO(call(restarted, path + "/download")[1]))
    assert archive.testzip() is None and "report.html" in archive.namelist()
    assert call(app, "/runs/../secret")[0] == 404
