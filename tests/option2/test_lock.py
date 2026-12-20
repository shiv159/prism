"""Tests for the non-unlinking OS advisory lock (Task 1)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from prism.lock import FileLock


def test_file_lock_preserves_inode_and_blocks_contender(tmp_path: Path) -> None:
    lock_path = tmp_path / "prism.lock"

    with FileLock(lock_path, timeout=1.0):
        assert lock_path.exists()
        inode_before = os.stat(lock_path).st_ino

        # Re-entering from another process must time out while held.
        script = (
            "from pathlib import Path\n"
            "from prism.lock import FileLock\n"
            f"p = Path({str(lock_path)!r})\n"
            "try:\n"
            "    with FileLock(p, timeout=0.15):\n"
            "        raise SystemExit(2)\n"
            "except TimeoutError:\n"
            "    raise SystemExit(0)\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0, f"contender rc={proc.returncode} err={proc.stderr}"

    # Non-unlinking: the lock file and inode must remain intact after release.
    assert lock_path.exists()
    assert os.stat(lock_path).st_ino == inode_before

    # Acquiring again after release must succeed immediately.
    with FileLock(lock_path, timeout=0.5):
        assert lock_path.exists()


def test_file_lock_creates_parent_directories(tmp_path: Path) -> None:
    lock_path = tmp_path / "nested" / "dir" / "prism.lock"
    with FileLock(lock_path, timeout=0.5):
        assert lock_path.exists()
    assert lock_path.exists()
