"""Integrity checks for Python strategy releases."""

from hashlib import sha256
from pathlib import Path
import re

_FORBIDDEN_SUFFIXES = frozenset({".env", ".duckdb", ".sqlite", ".sqlite3", ".db", ".pem", ".key"})
_SECRET_PATTERNS = (
    re.compile(r"DHAN_ACCESS_TOKEN\s*="),
    re.compile(r"OPENALGO_API_KEY\s*="),
    re.compile(r"BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY"),
)

def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_no_secrets(path: Path, data: bytes) -> None:
    if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
        raise ValueError(f"Forbidden file type in export package: {path.name}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return
    for pat in _SECRET_PATTERNS:
        if pat.search(text):
            raise ValueError(f"Potential embedded secret detected in {path.name}")
