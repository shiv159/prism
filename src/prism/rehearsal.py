"""Offline operations, shadow parity and mock order-recovery rehearsal."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from . import demo, dhan, paper, operations
from .history import schedule, encode
from .app import Workspace
from .wire import validate_server


def rehearsal(root, days=10):
    if not 1 <= days <= len(schedule()):
        raise ValueError
    with TemporaryDirectory() as folder:
        base = Path(folder)
        app = Workspace(base / "active")
        runs = []
        dates = list(schedule())[:days]
        for i, day in enumerate(dates):
            frame = dhan.download(day, day)
            exported = app.catalog.add(encode(frame, "csv"), "csv")
            result = demo.run(base / day, frame=frame, limit=4, loss=1000)
            trace = json.loads((base / day / "mock/shadow.json").read_bytes())
            if result["summary"]["order_requests"] or any(
                x["mode"] != "SHADOW" for x in trace
            ):
                raise RuntimeError("Shadow isolation failure")
            item = dict(
                date=day, minutes=len(frame), shadow=len(trace), dataset=exported
            )
            if i < 5:
                item["http_checks"] = len(validate_server())
                initial = app.desk.start(
                    dict(
                        action="start",
                        source="options",
                        revision=0,
                        day=day,
                        loss=1000,
                        limit=4,
                    )
                )
                key = initial["id"]
                while initial["cursor"] < 374:
                    initial = app.desk.command(
                        dict(
                            action="advance", id=key, cursor=initial["cursor"], step=30
                        )
                    )
                state = app.desk.read(key)
                visible = paper.sync(app.desk, state, "timeout" if trace else "none")
                restarted = Workspace(base / "active")
                info = paper.sync(restarted.desk, restarted.desk.read(key), "none")[
                    "paper"
                ]
                if (
                    info["status"] != "Synced"
                    or initial["current"]["positions"]
                    or (
                        trace
                        and (
                            info["recovered"] != 1
                            or visible["paper"]["status"] != "Unknown"
                        )
                    )
                ):
                    raise RuntimeError("Paper recovery failure")
                actual = sorted(
                    (
                        o["placed_at"],
                        o["owner"],
                        o["action"],
                        o["symbol"],
                        o["filled_qty"],
                    )
                    for o in info["confirmed"]
                )
                expected = sorted(
                    (
                        o["at"][11:16],
                        o["strategy"],
                        "BUY" if o["action"] == "enter" else "SELL",
                        o["symbol"],
                        o["contract"][-1],
                    )
                    for o in trace
                )
                if actual != expected:
                    raise RuntimeError("Mock parity failure")
                item.update(paper=len(actual), flat=True, recovered=info["recovered"])
            runs.append(item)
        backup = app.monitor.backup(app)
        restored = base / "restored"
        operations.restore(
            base / "active" / "backups" / (backup["id"] + ".zip"), restored
        )
        copy = Workspace(restored)
        if any(
            copy.desk.read(x["id"]) != app.desk.read(x["id"])
            for x in app.desk.history()
        ) or not all(len(copy.catalog.read(x["dataset"])) == 375 for x in runs):
            raise RuntimeError("Restore parity failed")
        result = dict(
            mode="MOCK",
            gate="HOLD",
            created=datetime.now(timezone.utc).isoformat(),
            verified_files=backup["files"],
            sessions=runs,
            provider_verified=False,
            real_sandbox_sessions=0,
        )
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / "rehearsal.tmp"
        tmp.write_text(json.dumps(result, indent=2), encoding="utf8")
        tmp.replace(root / "rehearsal.json")
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(
            os.getenv("PRISM_DATA_DIR")
            or (
                "C:/trading/prism-data"
                if os.name == "nt"
                else Path.home() / ".prism-data"
            )
        ),
    )
    print(json.dumps(rehearsal(parser.parse_args().root)))
