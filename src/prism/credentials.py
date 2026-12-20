"""Redacted external secrets loader for Dhan and local OpenAlgo credentials."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
from urllib.parse import urlparse

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PLACEHOLDER_PATTERNS = (
    re.compile(r"^your_", re.IGNORECASE),
    re.compile(r"^<.*>$"),
    re.compile(r"changeme|placeholder|replace[_-]?me|example", re.IGNORECASE),
)
_REPO_ROOT = Path(__file__).resolve().parents[2]


class CredentialError(ValueError):
    """Raised when credentials are missing, malformed, unsafe, or inside the repo/data dir."""


@dataclass(frozen=True)
class DhanCreds:
    client_id: str = field(repr=False)
    access_token: str = field(repr=False)

    def __repr__(self) -> str:
        return f"DhanCreds(client_id=<redacted>, access_token=<redacted>, fp={self.fingerprint()})"

    __str__ = __repr__

    def fingerprint(self) -> str:
        raw = f"{self.client_id}:{self.access_token}".encode("utf-8")
        return sha256(raw).hexdigest()[:12]


@dataclass(frozen=True)
class OpenAlgoCreds:
    host: str
    ws_url: str
    api_key: str = field(repr=False)
    webhook_token: str | None = field(default=None, repr=False)

    def __repr__(self) -> str:
        has_wh = bool(self.webhook_token)
        return (
            f"OpenAlgoCreds(host={self.host!r}, ws_url={self.ws_url!r}, "
            f"api_key=<redacted>, webhook_token={'<redacted>' if has_wh else None}, "
            f"fp={self.fingerprint()})"
        )

    __str__ = __repr__

    def fingerprint(self) -> str:
        raw = f"{self.host}|{self.ws_url}|{self.api_key}|{self.webhook_token or ''}".encode("utf-8")
        return sha256(raw).hexdigest()[:12]


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _validate_external_dir(candidate: Path) -> Path:
    resolved = candidate.resolve()
    if _is_within(resolved, _REPO_ROOT):
        raise CredentialError("Secrets directory must not be inside the PRISM repository.")
    data_env = os.environ.get("PRISM_DATA_DIR")
    if data_env:
        data_root = Path(data_env).resolve()
        if _is_within(resolved, data_root):
            raise CredentialError("Secrets directory must not be inside PRISM_DATA_DIR.")
    elif os.name == "nt":
        default_data = Path(r"C:\trading\prism-data")
        if _is_within(resolved, default_data):
            raise CredentialError("Secrets directory must not be inside default prism-data directory.")
    for od_var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od_val = os.environ.get(od_var)
        if od_val and _is_within(resolved, Path(od_val)):
            raise CredentialError(f"Secrets directory must not be inside {od_var} synced storage.")
    return resolved


def secrets_dir() -> Path:
    raw = os.environ.get("PRISM_SECRETS_DIR")
    if raw:
        candidate = Path(raw)
    elif os.name == "nt":
        candidate = Path(r"C:\trading\prism-secrets")
    else:
        candidate = Path.home() / ".config" / "prism-secrets"
    return _validate_external_dir(candidate)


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


def _is_placeholder(value: str) -> bool:
    if not value:
        return True
    return any(p.search(value) for p in _PLACEHOLDER_PATTERNS)


def _validate_loopback_url(url: str, *, schemes: tuple[str, ...], label: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in schemes:
        raise CredentialError(f"{label} must use scheme in {schemes}.")
    if not parsed.hostname or parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        raise CredentialError(f"{label} must bind to a loopback host (127.0.0.1, localhost, or ::1).")
    return url.rstrip("/")


def load_dhan(directory: Path | None = None) -> DhanCreds:
    base = _validate_external_dir(directory) if directory is not None else secrets_dir()
    env_path = base / "dhan.env"
    if not env_path.is_file():
        raise CredentialError("dhan.env not found in external secrets directory.")
    values = _parse_env_file(env_path)
    missing = [k for k in ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN") if not values.get(k)]
    if missing:
        raise CredentialError(f"dhan.env is missing required keys: {', '.join(missing)}.")
    client_id = values["DHAN_CLIENT_ID"]
    token = values["DHAN_ACCESS_TOKEN"]
    if _is_placeholder(client_id) or _is_placeholder(token):
        raise CredentialError("dhan.env contains placeholder values; replace with real credentials locally.")
    return DhanCreds(client_id=client_id, access_token=token)


def load_openalgo(directory: Path | None = None) -> OpenAlgoCreds:
    base = _validate_external_dir(directory) if directory is not None else secrets_dir()
    env_path = base / "openalgo.env"
    if not env_path.is_file():
        raise CredentialError("openalgo.env not found in external secrets directory.")
    values = _parse_env_file(env_path)
    missing = [k for k in ("OPENALGO_HOST", "OPENALGO_WS_URL", "OPENALGO_API_KEY") if not values.get(k)]
    if missing:
        raise CredentialError(f"openalgo.env is missing required keys: {', '.join(missing)}.")
    host = _validate_loopback_url(values["OPENALGO_HOST"], schemes=("http", "https"), label="OPENALGO_HOST")
    ws_url = _validate_loopback_url(values["OPENALGO_WS_URL"], schemes=("ws", "wss"), label="OPENALGO_WS_URL")
    api_key = values["OPENALGO_API_KEY"]
    if _is_placeholder(api_key):
        raise CredentialError("openalgo.env contains a placeholder OPENALGO_API_KEY.")
    webhook_token = values.get("OPENALGO_WEBHOOK_TOKEN") or None
    if webhook_token and _is_placeholder(webhook_token):
        raise CredentialError("openalgo.env contains a placeholder OPENALGO_WEBHOOK_TOKEN.")
    return OpenAlgoCreds(host=host, ws_url=ws_url, api_key=api_key, webhook_token=webhook_token)


def _inspect_env(path: Path, required_keys: tuple[str, ...], loader) -> dict:
    info = {
        "exists": path.is_file(),
        "configured": False,
        "placeholder_detected": False,
        "missing_keys": [],
        "errors": [],
        "fingerprint": None,
    }
    if not path.is_file():
        info["missing_keys"] = list(required_keys)
        return info
    try:
        values = _parse_env_file(path)
    except OSError as exc:
        info["errors"].append(f"unreadable: {type(exc).__name__}")
        return info
    info["missing_keys"] = [k for k in required_keys if not values.get(k)]
    info["placeholder_detected"] = any(
        _is_placeholder(values.get(k, "")) for k in required_keys if k in values
    )
    try:
        creds = loader(path.parent)
    except CredentialError as exc:
        info["errors"].append(str(exc))
        return info
    info["configured"] = True
    info["fingerprint"] = creds.fingerprint()
    return info


def credentials_status(directory: Path | None = None) -> dict:
    """Return strictly redacted metadata about external credential files."""
    try:
        base = _validate_external_dir(directory) if directory is not None else secrets_dir()
    except CredentialError as exc:
        return {
            "external_dir_valid": False,
            "error": str(exc),
            "dhan": {"exists": False, "configured": False, "placeholder_detected": False, "missing_keys": ["DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN"], "errors": [str(exc)], "fingerprint": None},
            "openalgo": {"exists": False, "configured": False, "placeholder_detected": False, "missing_keys": ["OPENALGO_HOST", "OPENALGO_WS_URL", "OPENALGO_API_KEY"], "errors": [str(exc)], "fingerprint": None},
        }
    return {
        "external_dir_valid": True,
        "dhan": _inspect_env(base / "dhan.env", ("DHAN_CLIENT_ID", "DHAN_ACCESS_TOKEN"), load_dhan),
        "openalgo": _inspect_env(
            base / "openalgo.env",
            ("OPENALGO_HOST", "OPENALGO_WS_URL", "OPENALGO_API_KEY"),
            load_openalgo,
        ),
    }
