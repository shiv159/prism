"""Static isolation auditor for the local OpenAlgo Server checkout."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tomllib
from urllib.parse import urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ALLOWED_BROKERS = frozenset({"dhan_sandbox"})
_MIN_VERSION = (2, 0, 4, 2)
_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})

_POLICY_KEYS = (
    "FLASK_HOST_IP",
    "HOST_SERVER",
    "WEBSOCKET_HOST",
    "WEBSOCKET_URL",
    "ZMQ_HOST",
    "FLASK_DEBUG",
    "NGROK_ALLOW",
    "BROKER_CONNECTION_KEEPALIVE",
    "VALID_BROKERS",
    "SANDBOX_DATABASE_URL",
)


@dataclass(frozen=True)
class IsolationReport:
    isolated: bool
    checks: dict[str, bool]
    failures: list[str]
    version: str | None
    head_commit: str | None
    config_fingerprint: str | None
    env_tracked_by_git: bool | None

    def to_dict(self) -> dict:
        return asdict(self)


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", raw)]
    while len(nums) < 4:
        nums.append(0)
    return tuple(nums[:4])


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip().strip("'\"")
        values[key] = val
    return values


def _is_loopback_host(value: str | None) -> bool:
    return bool(value and value.strip().lower() in _LOOPBACK_HOSTS)


def _is_loopback_url(value: str | None, *, schemes: tuple[str, ...]) -> bool:
    if not value:
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in schemes and _is_loopback_host(parsed.hostname)


def _git_output(cwd: Path, *args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def audit_openalgo(openalgo_dir: Path | str) -> IsolationReport:
    """Inspect OpenAlgo Server configuration without returning or printing any secrets."""
    root = Path(openalgo_dir)
    checks: dict[str, bool] = {}
    failures: list[str] = []

    def record(name: str, ok: bool, message: str) -> None:
        checks[name] = ok
        if not ok:
            failures.append(message)

    record("dir_exists", root.is_dir(), f"OpenAlgo directory not found: {root}")

    # Version check from pyproject.toml
    oa_version: str | None = None
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            oa_version = str(data.get("project", {}).get("version", "")) or None
        except (OSError, tomllib.TOMLDecodeError):
            oa_version = None
    version_ok = bool(oa_version and _parse_version_tuple(oa_version) >= _MIN_VERSION)
    record(
        "version_supported",
        version_ok,
        f"OpenAlgo version must be >= 2.0.4.2 (found {oa_version or 'unknown'}).",
    )

    # Git commit, cleanliness & .env tracking check (fail closed on git error)
    head_rc, head_sha = _git_output(root, "rev-parse", "--short", "HEAD")
    head_commit = head_sha if head_rc == 0 and head_sha else None
    has_git = (root / ".git").exists()
    env_tracked: bool | None = None
    worktree_clean = True
    if has_git:
        env_rc, _ = _git_output(root, "ls-files", "--error-unmatch", ".env")
        if env_rc == 0:
            env_tracked = True
        elif env_rc == 1:
            env_tracked = False
        else:
            env_tracked = None
        status_rc, status_out = _git_output(root, "status", "--porcelain")
        worktree_clean = (status_rc == 0 and status_out == "")
    record(
        "env_not_tracked_by_git",
        (env_tracked is False) if has_git else True,
        "OpenAlgo .env is tracked by Git or git verification failed.",
    )
    record(
        "worktree_clean",
        worktree_clean,
        "OpenAlgo git worktree is dirty or git status failed; expected clean checkout.",
    )

    env_path = root / ".env"
    if not env_path.is_file():
        record("env_exists", False, f"Missing OpenAlgo .env at {env_path}.")
        return IsolationReport(
            isolated=False,
            checks=checks,
            failures=failures,
            version=oa_version,
            head_commit=head_commit,
            config_fingerprint=None,
            env_tracked_by_git=env_tracked,
        )
    record("env_exists", True, "")

    values = _parse_env_file(env_path)

    # Loopback-only network checks
    record(
        "flask_host_loopback",
        _is_loopback_host(values.get("FLASK_HOST_IP")),
        "FLASK_HOST_IP must be a loopback address (127.0.0.1, localhost, or ::1).",
    )
    record(
        "host_server_loopback",
        _is_loopback_url(values.get("HOST_SERVER"), schemes=("http", "https")),
        "HOST_SERVER must point to a loopback http/https URL.",
    )
    record(
        "ws_host_loopback",
        _is_loopback_host(values.get("WEBSOCKET_HOST")),
        "WEBSOCKET_HOST must be a loopback address (127.0.0.1, localhost, or ::1).",
    )
    record(
        "ws_url_loopback",
        _is_loopback_url(values.get("WEBSOCKET_URL"), schemes=("ws", "wss")),
        "WEBSOCKET_URL must point to a loopback ws/wss URL.",
    )
    zmq_host = values.get("ZMQ_HOST")
    record(
        "zmq_host_loopback",
        (zmq_host is None or zmq_host.strip() == "" or _is_loopback_host(zmq_host)),
        "ZMQ_HOST must be a loopback address (127.0.0.1, localhost, or ::1).",
    )

    # Safety flags
    flask_debug = values.get("FLASK_DEBUG", "").strip().lower()
    record(
        "flask_debug_disabled",
        flask_debug in _FALSE_VALUES,
        "FLASK_DEBUG must be False for sandbox isolation.",
    )
    ngrok_allow = values.get("NGROK_ALLOW", "").strip().lower()
    record(
        "ngrok_disabled",
        ngrok_allow in _FALSE_VALUES,
        "NGROK_ALLOW must be FALSE for sandbox isolation.",
    )
    keepalive = values.get("BROKER_CONNECTION_KEEPALIVE", "").strip().lower()
    record(
        "keepalive_disabled",
        keepalive in _FALSE_VALUES,
        "BROKER_CONNECTION_KEEPALIVE must be FALSE for sandbox isolation.",
    )

    # Broker allowlist: strictly subset of {"dhan_sandbox"}
    raw_brokers = values.get("VALID_BROKERS", "")
    brokers = {b.strip().lower() for b in raw_brokers.split(",") if b.strip()}
    record(
        "valid_brokers_sandbox_only",
        bool(brokers) and brokers.issubset(_ALLOWED_BROKERS),
        "VALID_BROKERS must be restricted strictly to dhan_sandbox (no live brokers).",
    )

    # Sandbox DB check
    sandbox_db = values.get("SANDBOX_DATABASE_URL", "").strip()
    record(
        "sandbox_db_isolated",
        sandbox_db == "sqlite:///db/sandbox.db",
        "SANDBOX_DATABASE_URL must be sqlite:///db/sandbox.db.",
    )

    # Non-secret policy fingerprint
    policy_snapshot = {k: values.get(k, "") for k in _POLICY_KEYS}
    fingerprint = sha256(json.dumps(policy_snapshot, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    return IsolationReport(
        isolated=all(checks.values()),
        checks=checks,
        failures=failures,
        version=oa_version,
        head_commit=head_commit,
        config_fingerprint=fingerprint,
        env_tracked_by_git=env_tracked,
    )
