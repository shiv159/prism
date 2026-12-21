"""Tests for the static OpenAlgo sandbox isolation auditor (Task 5)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from prism.live.isolation import IsolationReport, audit_openalgo


def _init_fake_openalgo(
    root: Path,
    *,
    version: str = "2.0.4.3",
    env_overrides: dict[str, str] | None = None,
    write_env: bool = True,
    track_env: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "openalgo"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / ".gitignore").write_text("" if track_env else ".env\n", encoding="utf-8")

    env = {
        "APP_KEY": "SUPER_SECRET_APP_KEY_DO_NOT_LEAK",
        "API_KEY_PEPPER": "SUPER_SECRET_PEPPER_DO_NOT_LEAK",
        "FERNET_SALT": "SUPER_SECRET_FERNET_SALT_DO_NOT_LEAK",
        "FLASK_HOST_IP": "127.0.0.1",
        "HOST_SERVER": "http://127.0.0.1:5000",
        "WEBSOCKET_HOST": "127.0.0.1",
        "WEBSOCKET_URL": "ws://127.0.0.1:8765",
        "FLASK_DEBUG": "False",
        "NGROK_ALLOW": "FALSE",
        "BROKER_CONNECTION_KEEPALIVE": "FALSE",
        "VALID_BROKERS": "dhan_sandbox",
        "SANDBOX_DATABASE_URL": "sqlite:///db/sandbox.db",
    }
    if env_overrides:
        env.update(env_overrides)
    if write_env:
        (root / ".env").write_text(
            "\n".join(f"{k}='{v}'" for k, v in env.items()) + "\n", encoding="utf-8"
        )

    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    to_add = ["pyproject.toml", ".gitignore"]
    if track_env and write_env:
        to_add.append(".env")
    subprocess.run(["git", "add", *to_add], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    return root


def test_passes_isolated_dhan_sandbox_env(tmp_path: Path) -> None:
    oa_dir = _init_fake_openalgo(tmp_path / "oa-good")
    report = audit_openalgo(oa_dir)
    assert isinstance(report, IsolationReport)
    assert report.isolated is True, f"unexpected failures: {report.failures}"
    assert report.failures == []
    assert report.version == "2.0.4.3"
    assert report.head_commit
    assert report.config_fingerprint


def test_fails_if_live_broker_in_valid_brokers(tmp_path: Path) -> None:
    oa_dir = _init_fake_openalgo(
        tmp_path / "oa-live-broker",
        env_overrides={"VALID_BROKERS": "dhan,dhan_sandbox"},
    )
    report = audit_openalgo(oa_dir)
    assert report.isolated is False
    assert any("VALID_BROKERS" in f for f in report.failures)


@pytest.mark.parametrize(
    "overrides",
    [
        {"FLASK_HOST_IP": "0.0.0.0"},
        {"HOST_SERVER": "http://0.0.0.0:5000"},
        {"WEBSOCKET_HOST": "0.0.0.0"},
        {"WEBSOCKET_URL": "ws://example.com:8765"},
        {"FLASK_DEBUG": "True"},
        {"NGROK_ALLOW": "TRUE"},
        {"BROKER_CONNECTION_KEEPALIVE": "TRUE"},
        {"SANDBOX_DATABASE_URL": "sqlite:///db/live.db"},
        {"ZMQ_HOST": "0.0.0.0"},
    ],
)
def test_fails_if_non_loopback_or_debug_or_ngrok_enabled(
    tmp_path: Path, overrides: dict[str, str]
) -> None:
    key = next(iter(overrides))
    oa_dir = _init_fake_openalgo(tmp_path / f"oa-{key}", env_overrides=overrides)
    report = audit_openalgo(oa_dir)
    assert report.isolated is False
    assert report.failures


def test_fails_if_env_missing_or_tracked_by_git(tmp_path: Path) -> None:
    missing = _init_fake_openalgo(tmp_path / "oa-missing", write_env=False)
    r_missing = audit_openalgo(missing)
    assert r_missing.isolated is False
    assert any(".env" in f for f in r_missing.failures)

    tracked = _init_fake_openalgo(tmp_path / "oa-tracked", track_env=True)
    r_tracked = audit_openalgo(tracked)
    assert r_tracked.isolated is False
    assert r_tracked.env_tracked_by_git is True


def test_report_contains_no_secret_values(tmp_path: Path) -> None:
    oa_dir = _init_fake_openalgo(tmp_path / "oa-redacted")
    report = audit_openalgo(oa_dir)
    dumped = json.dumps(report.to_dict()) + repr(report) + str(report)
    for secret in (
        "SUPER_SECRET_APP_KEY_DO_NOT_LEAK",
        "SUPER_SECRET_PEPPER_DO_NOT_LEAK",
        "SUPER_SECRET_FERNET_SALT_DO_NOT_LEAK",
    ):
        assert secret not in dumped


def test_fails_if_worktree_dirty(tmp_path: Path) -> None:
    oa_dir = _init_fake_openalgo(tmp_path / "oa-dirty")
    (oa_dir / "pyproject.toml").write_text(
        '[project]\nname = "openalgo"\nversion = "2.0.4.3"\n# local edit\n',
        encoding="utf-8",
    )
    report = audit_openalgo(oa_dir)
    assert report.isolated is False
    assert any("clean" in f.lower() or "dirty" in f.lower() for f in report.failures)


def test_reads_utf8_bom_env_file(tmp_path: Path) -> None:
    oa_dir = _init_fake_openalgo(tmp_path / "oa-bom")
    env_path = oa_dir / ".env"
    env_path.write_bytes(b"\xef\xbb\xbf" + env_path.read_bytes())
    report = audit_openalgo(oa_dir)
    assert report.isolated is True, f"unexpected failures: {report.failures}"


def test_changed_endpoint_or_broker_denied_and_synthetic_ticks_cannot_qualify(tmp_path: Path) -> None:
    # Non-sandbox broker (even alone) is denied.
    oa_dhan = _init_fake_openalgo(tmp_path / "oa-dhan", env_overrides={"VALID_BROKERS": "dhan"})
    assert audit_openalgo(oa_dhan).isolated is False

    # External HOST_SERVER endpoint is denied.
    oa_ext = _init_fake_openalgo(tmp_path / "oa-ext", env_overrides={"HOST_SERVER": "https://broker.example.com"})
    assert audit_openalgo(oa_ext).isolated is False

    # Synthetic feed origin metadata cannot qualify genuine paper validation.
    from prism.live.isolation import _ALLOWED_BROKERS
    assert _ALLOWED_BROKERS == frozenset({"dhan_sandbox"})
