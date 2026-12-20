"""Offline Dhan probe fixtures (re-exports prism.data.dhan_manifest)."""

import json
import os
from pathlib import Path
import sys

import httpx

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from prism.data.dhan_manifest import manifest, request, validate  # noqa: F401, E402


def simulate(cases, reply):
    if len(cases) > 10:
        raise ValueError("budget exceeded")
    confirmed = 0
    for case in cases:
        try:
            status, row = reply(case)
            if status != 200:
                break
            validate(row, case["route"] == "rollingoption")
        except (ValueError, KeyError, TypeError, TimeoutError):
            break
        confirmed += 1
    return confirmed


def fixture(case):
    return 200, dict(
        timestamp=[1710000000],
        open=[100],
        high=[101],
        low=[99],
        close=[100],
        volume=[5],
        strike=[22000],
        spot=[22010],
        iv=[15],
        oi=[10],
    )


def mock_batch(directory, handler, pause):
    path = Path(directory) / "mock-batch.jsonl"
    with (
        path.open("x", encoding="utf8") as ledger,
        httpx.Client(
            transport=httpx.MockTransport(handler),
            trust_env=False,
            follow_redirects=False,
            timeout=15,
        ) as client,
    ):
        def record(**fields):
            print(json.dumps(fields, sort_keys=True), file=ledger, flush=True)
            os.fsync(ledger.fileno())

        for i, case in enumerate(manifest()[:10], 1):
            if i > 1:
                pause(0.26)
            url, body = request(case)
            record(attempt=i, params=body)
            try:
                reply = client.post(url, json=body, headers={"access-token": "mock-canary"})
                if reply.status_code != 200:
                    record(stop="HTTP", status=reply.status_code)
                    break
                row = reply.json()
                if "side" in case:
                    row = row["data"][case["side"].lower()]
                validate(row, "side" in case)
                times = row["timestamp"]
                record(observed=i, rows=len(times), first=times[0], last=times[-1])
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                record(stop="transport or schema mismatch")
                break
    return path
