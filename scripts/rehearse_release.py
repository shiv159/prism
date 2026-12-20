"""Rehearse an isolated mock release and rollback from trusted local Git revisions."""

from contextlib import contextmanager
from pathlib import Path
import io
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import httpx


def git(*args):
    return subprocess.check_output(
        ["git", *args], cwd=Path(__file__).resolve().parents[1]
    )


def stage(base, revision, approved):
    if revision not in approved:
        raise ValueError("Revision not approved for rehearsal")
    folder = base / revision
    raw = git(
        "archive", "--format=zip", revision, "src/prism", "pyproject.toml", "uv.lock"
    )
    with ZipFile(io.BytesIO(raw)) as bundle:
        bundle.extractall(folder)
    return folder


@contextmanager
def running(release, workspace):
    # The child reads no provider credentials and serves only the temporary fixture.
    program = """
import sys
sys.path.insert(0,sys.argv[1])
from src.prism.app import Workspace,DEFAULT
from wsgiref.simple_server import make_server
app=Workspace(sys.argv[2])
if not app.history(): app.execute(DEFAULT)
with make_server('127.0.0.1',0,app) as server:
    print(server.server_port,flush=True)
    server.serve_forever()
"""
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {"WINDIR", "SYSTEMROOT", "PATH", "TEMP", "TMP", "LANG", "LC_ALL"}
    }
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", program, str(release), str(workspace)],
        cwd=release,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        port = int(proc.stdout.readline())
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False
        ) as client:
            if client.get("/health").raise_for_status().json() != {
                "mode": "mock",
                "status": "ok",
            }:
                raise RuntimeError("Incorrect mode")
            yield client
    finally:
        proc.terminate()
        proc.wait(timeout=15)


def drill():
    # No input from hook payloads or untrusted deployment commands.
    current = git("rev-parse", "HEAD").decode().strip()
    previous = git("rev-parse", "HEAD^").decode().strip()
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        approved = {current, previous}
        for denied in ("main", "../data", "HEAD", "shell", "secrets"):
            try:
                stage(base, denied, approved)
            except ValueError:
                continue
            raise RuntimeError("Unexpected release access")
        old = stage(base, previous, approved)
        new = stage(base, current, approved)
        workspace = base / "mock"
        with running(old, workspace) as client:
            saved = client.get("/runs").raise_for_status().json()[0]["id"]
        active = new
        try:
            with running(new, workspace) as client:
                result = client.get("/runs/" + saved).raise_for_status().json()
                if result["id"] != saved:
                    raise RuntimeError("Upgrade lost history")
                # Deliberately require an unavailable canary endpoint.
                client.get("/mock-failed-canary").raise_for_status()
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            active = old
        if active != old:
            raise RuntimeError("Canary did not trigger rollback")
        with running(active, workspace) as client:
            if client.get("/runs/" + saved).raise_for_status().json() != result:
                raise RuntimeError("Rollback changed the saved run")
        return dict(
            mode="MOCK",
            candidate=current,
            restored=previous,
            history_preserved=True,
            denied_inputs=5,
        )


if __name__ == "__main__":
    print(json.dumps(drill()))
