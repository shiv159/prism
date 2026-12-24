"""Ordered private evidence with a checksum over all pre-completion bytes."""

import hashlib
import json
import os
from pathlib import Path
import re


def _clean(value):
    if isinstance(value, dict):
        return {
            k: _clean(v)
            for k, v in value.items()
            if not re.search(
                "api.?key|secret|token|password|account|authorization|cookie", k, re.I
            )
        }
    if isinstance(value, (tuple, list)):
        return [_clean(v) for v in value]
    return value


class EvidenceWriter:
    def __init__(self, path):
        self.file = Path(path).open("xb")
        self.digest = hashlib.sha256()
        self.count = 0
        self.failed = False

    def __enter__(self):
        return self

    def append(self, event: dict) -> None:
        if self.failed or event.get("type") in (None, "complete"):
            raise ValueError("invalid evidence event or failed writer")
        self._write(event)

    def _write(self, event):
        self.failed = True
        row = dict(_clean(event), version=1, seq=self.count + 1)
        raw = (json.dumps(row, allow_nan=False, sort_keys=True) + "\n").encode()
        self.file.write(raw)
        self.file.flush()
        os.fsync(self.file.fileno())
        self.digest.update(raw)
        self.count += 1
        self.failed = False

    def close(self):
        if self.file.closed:
            return
        try:
            if not self.failed:
                self._write(dict(type="complete", sha256=self.digest.hexdigest()))
        finally:
            self.file.close()

    def __exit__(self, kind, *_):
        if kind:
            self.failed = True
        self.close()


def read_events(path):
    digest = hashlib.sha256()
    rows = []
    with Path(path).open("rb") as stream:
        for seq, raw in enumerate(stream, 1):
            row = json.loads(raw)
            if (
                not raw.endswith(b"\n")
                or not isinstance(row, dict)
                or row.get("version") != 1
                or row.get("seq") != seq
                or not row.get("type")
            ):
                raise ValueError("invalid evidence sequence")
            if row["type"] == "complete":
                if row.get("sha256") != digest.hexdigest() or stream.read(1):
                    raise ValueError("invalid evidence digest or trailing data")
                return rows
            digest.update(raw)
            rows.append(row)
    raise ValueError("incomplete evidence")
