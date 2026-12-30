"""Verify a Python plugin release without running it."""

import ast
from hashlib import sha256
import json
from pathlib import Path

from prism.export import _check_no_secrets, _sha256_file


def verify_single_file(script: Path, receipt: Path) -> dict:
    from prism.release_permissions import release_permissions

    record = json.loads(receipt.read_bytes())
    if (
        record.get("live_enabled") is not False
        or _sha256_file(script) != record.get("sha256")
    ):
        raise ValueError("Invalid offline release or script digest")
    _check_no_secrets(script, script.read_bytes())
    tree = ast.parse(script.read_bytes())
    record_for_validation = record
    launch = next((
        node.value for guard in tree.body if isinstance(guard, ast.If)
        for node in guard.body if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "launch" and len(node.value.args) == 2
    ), None)
    if launch is None:
        raise ValueError("Missing embedded release")
    bundle = ast.literal_eval(launch.args[0])
    if sha256(bundle.encode()).hexdigest() != ast.literal_eval(launch.args[1]):
        raise ValueError("Bad embedded release digest")
    plugin, code = json.loads(bundle)
    embedded = plugin.get("permissions")
    if embedded is None:
        purpose = "analyzer" if "plugin_host" in code else "offline"
        embedded = dict(purpose=purpose, offline_only=purpose == "offline", live_enabled=False,
                        orders_enabled=bool(plugin["session"]), sandbox_session=plugin["session"],
                        rms_ids=plugin["ids"])
        if "offline_only" not in record:
            record_for_validation = record | {"offline_only": record["purpose"] == "offline"}
    if release_permissions(embedded) != release_permissions(record_for_validation):
        raise ValueError("Receipt permissions disagree with embedded release")
    return record
