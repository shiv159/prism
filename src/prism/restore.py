"""Local integrity drill limited to generated mock files."""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile
import duckdb

FILES = (
    "fixture.duckdb",
    "trades.parquet",
    "equity.parquet",
    "summary.json",
    "report.html",
    "shadow.json",
)


def drill(folder):
    archive = folder / "mock-backup.zip"
    with ZipFile(archive, "w") as bundle:
        for name in FILES:
            bundle.write(folder / name, arcname=name)
    with TemporaryDirectory(dir=folder) as tmp, ZipFile(archive) as bundle:
        for name in FILES:
            raw = bundle.read(name)
            if sha256(raw).digest() != sha256((folder / name).read_bytes()).digest():
                raise ValueError("mock restore mismatch")
            (Path(tmp) / name).write_bytes(raw)
        with duckdb.connect(str(Path(tmp) / "fixture.duckdb"), read_only=True) as db:
            return db.execute("SELECT count(*) FROM mock_spot").fetchone()[0]
