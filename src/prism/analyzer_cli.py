"""Explicit local Analyzer operations. Never toggle the server's global mode."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

IST = timezone(timedelta(hours=5, minutes=30))


@contextmanager
def connect():
    host = os.environ.get("OPENALGO_HOST", "http://127.0.0.1:5000")
    key = os.environ.get("OPENALGO_API_KEY", "").strip()
    url = urlsplit(host)
    if (
        not key
        or url.scheme not in ("http", "https")
        or url.hostname not in ("localhost", "127.0.0.1", "::1")
        or not url.port
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
    ):
        raise ValueError("Set a local OPENALGO_HOST and OPENALGO_API_KEY")
    from openalgo import api

    client = api(api_key=key, host=host.rstrip("/"), timeout=5)
    try:
        result = client.analyzerstatus()
        if (
            result.get("status") != "success"
            or result["data"].get("analyze_mode") is not True
            or result["data"].get("mode") != "analyze"
        ):
            raise ValueError("Analyzer mode required")
        yield client
    finally:
        client.client.close()


def find_pair(client, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise ValueError("Invalid RMS binding name")
    reply = client.strategylist()
    if reply["status"] != "success":
        raise ValueError("RMS strategy list unavailable")
    ids = []
    for side in ("CE", "PE"):
        expected = f"Prism_{name}_{side}"
        matches = [r["id"] for r in reply["data"] if r["name"] == expected]
        if len(matches) != 1 or type(matches[0]) is not int or matches[0] <= 0:
            raise ValueError(
                f"Expected exactly one dedicated sandbox strategy named {expected}"
            )
        ids.append(matches[0])
    if ids[0] == ids[1]:
        raise ValueError("Duplicate RMS ID")
    return ids


def bind(args):
    if (
        not args.sandbox_session
        or args.purpose != "analyzer"
        or args.rms_ids
        or args.strategy.casefold() == "smoke"
    ):
        raise ValueError(
            "Discovery requires --sandbox-session, analyzer purpose and no explicit IDs"
        )
    from prism import rms

    root = Path(args.run)
    if (root / "plugin.json").is_file():
        from prism.plugins import discover

        settings = discover(args.plugins)[0][args.strategy][2]["rms"]
    else:
        from prism.core.registry import load_strategy_registry

        manifest = json.loads((root / "manifest.json").read_bytes())
        registry = load_strategy_registry(
            Path(manifest.get("config_path") or root / "strategy.yaml")
        )
        (rule,) = [rule for rule in registry.strategies if rule.id == args.strategy]
        settings = rms.from_definition(rule)
    with connect() as client:
        ids = find_pair(client, args.strategy)
        reason = rms._reconcile(client, ids, settings, args.sandbox_session, None)
        if reason:
            raise ValueError(f"RMS pair unavailable ({reason})")
        args.rms_ids = ids


def register(sub):
    group = sub.add_parser(
        "analyzer", help="Check a sandbox pair, verify a run or test execution."
    )
    commands = group.add_subparsers(dest="action", required=True)
    check = commands.add_parser(
        "pair", help="Look up exact CE/PE names without starting orders."
    )
    check.add_argument("--strategy", required=True)
    verify = commands.add_parser(
        "verify", help="Read run-specific fill and exit evidence."
    )
    verify.add_argument("--strategy-id", required=True, type=int)
    verify.add_argument("--run-id", required=True, type=int)
    smoke = commands.add_parser(
        "smoke", help="Start one sandbox diagnostic and verify its exit."
    )
    smoke.add_argument("--sandbox-session", required=True, type=date.fromisoformat)
    smoke.add_argument("--side", required=True, choices=("CE", "PE"))
    smoke.add_argument("--exit-at", required=True, help="Dedicated pair exit HH:MM IST")


def execute(args):
    if args.action == "smoke" and args.sandbox_session != datetime.now(IST).date():
        raise ValueError("Outside authorized Analyzer session")
    with connect() as client:
        if args.action == "pair":
            return {"ids": find_pair(client, args.strategy)}
        from prism.analyzer_tools import smoke, verify_run

        if args.action == "verify":
            return verify_run(client, args.strategy_id, args.run_id)
        return smoke(
            client,
            find_pair(client, "smoke"),
            args.sandbox_session,
            args.side,
            args.exit_at,
        )
