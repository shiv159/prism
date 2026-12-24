"""Tests for the redacted external credentials loader (Task 1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prism.credentials import (
    CredentialError,
    DhanCreds,
    credentials_status,
    load_dhan,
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


def test_redacts_dhan_secrets_in_repr_str_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PRISM_DATA_DIR", str(tmp_path / "data"))
    sec = tmp_path / "secrets"
    raw_dhan_token = "DHAN_SECRET_TOKEN_9876543210_ABCDEF"
    _write_env(
        sec / "dhan.env",
        {"DHAN_CLIENT_ID": "1100223344", "DHAN_ACCESS_TOKEN": raw_dhan_token},
    )

    dhan = load_dhan(sec)
    assert isinstance(dhan, DhanCreds)
    for secret in (raw_dhan_token, "1100223344"):
        assert secret not in repr(dhan)
        assert secret not in str(dhan)

    status = credentials_status(sec)
    dumped = json.dumps(status)
    for secret in (raw_dhan_token, "1100223344"):
        assert secret not in dumped
    assert status["dhan"]["configured"] is True
    assert status["dhan"]["fingerprint"]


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
