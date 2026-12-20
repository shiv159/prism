"""Tests for the redacted external credentials loader (Task 1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prism import operations
from prism.credentials import (
    CredentialError,
    DhanCreds,
    OpenAlgoCreds,
    credentials_status,
    load_dhan,
    load_openalgo,
    secrets_dir,
)


def _write_env(path: Path, lines: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"{k}={v}" for k, v in lines.items()) + "\n", encoding="utf-8")
    return path


def test_rejects_secrets_dir_inside_repo_or_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("PRISM_SECRETS_DIR", str(repo_root / "private-secrets"))
    with pytest.raises(CredentialError):
        secrets_dir()

    data_dir = tmp_path / "prism-data"
    data_dir.mkdir()
    monkeypatch.setenv("PRISM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("PRISM_SECRETS_DIR", str(data_dir / "secrets"))
    with pytest.raises(CredentialError):
        secrets_dir()

    # Valid external sibling directory succeeds.
    external = tmp_path / "prism-secrets"
    monkeypatch.setenv("PRISM_SECRETS_DIR", str(external))
    assert secrets_dir() == external.resolve()


@pytest.mark.parametrize(
    "host,ws_url",
    [
        ("http://0.0.0.0:5000", "ws://127.0.0.1:8765"),
        ("http://127.0.0.1:5000", "ws://example.com:8765"),
        ("https://example.com:5000", "ws://127.0.0.1:8765"),
        ("ftp://127.0.0.1:5000", "ws://127.0.0.1:8765"),
        ("http://127.0.0.1:5000", "http://127.0.0.1:8765"),
    ],
)
def test_rejects_non_loopback_openalgo_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: str, ws_url: str
) -> None:
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    sec = tmp_path / "secrets"
    _write_env(
        sec / "openalgo.env",
        {
            "OPENALGO_HOST": host,
            "OPENALGO_WS_URL": ws_url,
            "OPENALGO_API_KEY": "a" * 40,
        },
    )
    with pytest.raises(CredentialError):
        load_openalgo(sec)


def test_redacts_secrets_in_repr_str_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    sec = tmp_path / "secrets"
    raw_dhan_token = "DHAN_SECRET_TOKEN_9876543210_ABCDEF"
    raw_oa_key = "OPENALGO_API_KEY_9876543210_ZYXWVU"
    raw_webhook = "WEBHOOK_TOKEN_SECRET_1234567890"
    _write_env(
        sec / "dhan.env",
        {"DHAN_CLIENT_ID": "1100223344", "DHAN_ACCESS_TOKEN": raw_dhan_token},
    )
    _write_env(
        sec / "openalgo.env",
        {
            "OPENALGO_HOST": "http://127.0.0.1:5000",
            "OPENALGO_WS_URL": "ws://127.0.0.1:8765",
            "OPENALGO_API_KEY": raw_oa_key,
            "OPENALGO_WEBHOOK_TOKEN": raw_webhook,
        },
    )

    dhan = load_dhan(sec)
    oa = load_openalgo(sec)
    assert isinstance(dhan, DhanCreds)
    assert isinstance(oa, OpenAlgoCreds)
    for secret in (raw_dhan_token, "1100223344"):
        assert secret not in repr(dhan)
        assert secret not in str(dhan)
    for secret in (raw_oa_key, raw_webhook):
        assert secret not in repr(oa)
        assert secret not in str(oa)

    status = credentials_status(sec)
    dumped = json.dumps(status)
    for secret in (raw_dhan_token, raw_oa_key, raw_webhook, "1100223344"):
        assert secret not in dumped
    assert status["dhan"]["configured"] is True
    assert status["openalgo"]["configured"] is True
    assert status["dhan"]["fingerprint"]
    assert status["openalgo"]["fingerprint"]


def test_detects_placeholder_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    sec = tmp_path / "secrets"
    _write_env(
        sec / "dhan.env",
        {"DHAN_CLIENT_ID": "your_client_id", "DHAN_ACCESS_TOKEN": "your_access_token"},
    )
    with pytest.raises(CredentialError):
        load_dhan(sec)
    status = credentials_status(sec)
    assert status["dhan"]["placeholder_detected"] is True
    assert status["dhan"]["configured"] is False


def test_operations_allowed_excludes_secret_files() -> None:
    for bad in (
        "dhan.env",
        "openalgo.env",
        "dhan_token.json",
        "secrets/dhan.env",
        "secrets/openalgo.env",
        "sessions/" + "a" * 32 + "/dhan.env",
    ):
        assert operations.ALLOWED.fullmatch(bad) is None


def test_reads_utf8_bom_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    sec = tmp_path / "secrets"
    sec.mkdir(parents=True, exist_ok=True)
    content = "DHAN_CLIENT_ID=1100223344\nDHAN_ACCESS_TOKEN=TOKEN_AFTER_BOM_123456\n"
    (sec / "dhan.env").write_bytes(b"\xef\xbb\xbf" + content.encode("utf-8"))
    creds = load_dhan(sec)
    assert creds.client_id == "1100223344"


def test_rejects_secrets_dir_inside_onedrive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    od = tmp_path / "CloudSync"
    od.mkdir()
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OneDrive", str(od))
    monkeypatch.setenv("PRISM_SECRETS_DIR", str(od / "prism-secrets"))
    with pytest.raises(CredentialError):
        secrets_dir()
