"""Local, credential-free commands for mock systemd units and offline restore."""

import argparse
from datetime import datetime, time, timedelta
import json
from pathlib import Path

import httpx
from openalgo.backtest import calendar
from .operations import restore
from .data import IST


def schedule(now):
    local = now.astimezone(IST)
    day = local.date()
    sessions = calendar.Calendar().sessions(
        "NFO", str(day), str(day + timedelta(days=15))
    )
    dates = list(sessions.date)
    if not dates:
        return "calendar unknown"
    if dates[0] != day:
        return f"holiday · next session {dates[0]}"
    if local.time() < time(9, 15):
        return "pre-open · verify mock isolation and feed readiness"
    if local.time() >= time(15, 45, 30):
        return "post-close · confirm paper positions are flat"
    return "session checks"


def run(command):
    base = "http://127.0.0.1:8731"
    with httpx.Client(base_url=base, trust_env=False, timeout=180) as client:
        health = client.get("/health").raise_for_status().json()
        if health != {"mode": "mock", "status": "ok"}:
            raise RuntimeError("Unexpected service identity")
        if command == "backup":
            result = (
                client.post("/ops/backup", json={}, headers={"Origin": base})
                .raise_for_status()
                .json()
            )
            if result.get("verified") is not True:
                raise RuntimeError("Restore check failed")
            return result
        report = client.get("/ops/state").raise_for_status().json()
        if report["mode"] != "MOCK" or report["gate"] != "HOLD":
            raise RuntimeError("Unexpected mode")
        phase = schedule(datetime.now(IST))
        alerts = report["alerts"]
        if phase.startswith(("post-close", "holiday")) and (
            report["open"] or report["unfinished"]
        ):
            alerts.append("CRITICAL · review unfinished mock streams or exposure")
        return dict(phase=phase, feed=report["feed"], alerts=alerts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("check", "backup"):
        commands.add_parser(action)
    recovery = commands.add_parser("restore")
    recovery.add_argument("backup", type=Path)
    recovery.add_argument("destination", type=Path)
    args = parser.parse_args()
    if args.command == "restore":
        print(json.dumps(dict(files=restore(args.backup, args.destination))))
    else:
        result = run(args.command)
        print(json.dumps(result, ensure_ascii=False))
        if any(x.startswith("CRITICAL") for x in result.get("alerts", [])):
            raise SystemExit(2)
