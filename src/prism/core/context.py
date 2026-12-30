"""Reproducibility metadata for Python strategy runs."""

from hashlib import sha256
import json
from typing import Any


def source_revision_and_hashes(repo_root=None) -> dict[str, Any]:
    """Capture git revision, dirty status, and sorted SHA-256 hashes of src/prism/**/*.py."""
    from pathlib import Path
    import subprocess

    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[3]
    src_root = root / "src" / "prism"
    file_hashes: dict[str, str] = {}
    if src_root.is_dir():
        for fp in sorted(src_root.rglob("*.py")):
            rel = fp.relative_to(root).as_posix()
            file_hashes[rel] = sha256(fp.read_bytes()).hexdigest()

    revision: str | None = None
    dirty: bool | None = None
    try:
        r_proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r_proc.returncode == 0:
            revision = r_proc.stdout.strip() or None
        s_proc = subprocess.run(
            ["git", "status", "--porcelain", "--", "src/prism"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if s_proc.returncode == 0:
            dirty = bool(s_proc.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        revision = None
        dirty = None

    digest = sha256(
        json.dumps(file_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "git_revision": revision,
        "src_dirty": dirty,
        "code_fingerprint": digest,
        "source_files": file_hashes,
    }
