"""Content-addressed snapshots of the local Prism market cache."""
import hashlib
import json
import os
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from uuid import uuid4

import duckdb


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sql(value):
    return "'" + str(value).replace("'", "''") + "'"


def key(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def publish(path, payload):
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if attempt == 9:
                raise
            sleep(0.02 * (attempt + 1))


def bounds(start, end):
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    if b < a or (b - a).days > 1830:
        raise ValueError("Choose a date range within five years")
    return a, b


def create_snapshot(root, source, expiry, terms):
    """Copy records to immutable files without modifying the source database."""
    objects = root / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    records = {}
    imported = {}

    def store_object(path, name):
        target = objects / name
        if target.exists():
            if digest(target) != target.stem:
                raise ValueError(f"Stored object has changed: {name}")
            path.unlink()
        else:
            os.replace(path, target)
    with (TemporaryDirectory(dir=root) as temp,
          duckdb.connect(str(source), read_only=True,
                         config={"temp_directory": str(root / "duckdb-temp")}) as db):
        for table in ("index_1m", "opt_rolling_1m"):
            null_ts = db.execute(f"SELECT count(*) FROM {table} WHERE ts IS NULL").fetchone()[0]
            if null_ts:
                raise ValueError(f"Found {null_ts} row(s) with NULL timestamp in {table}")
            month = "strftime(timezone('Asia/Kolkata', to_timestamp(ts)), '%Y-%m')"
            months = db.execute(
                f"SELECT {month}, count(*), min(ts), max(ts) FROM {table} GROUP BY 1 ORDER BY 1"
            ).fetchall()
            imported[table] = [
                {"month": label, "rows": rows, "first_ts": first, "last_ts": last}
                for label, rows, first, last in months
            ]
            if not months:
                raise ValueError(f"No rows in {table}")
            records[table] = {}
            for label, _, _, _ in months:
                path = Path(temp) / "rows.parquet"
                db.execute(f"COPY (SELECT * FROM {table} WHERE {month}={sql(label)} "
                           f"ORDER BY ALL) TO {sql(path.as_posix())} (FORMAT PARQUET, COMPRESSION ZSTD)")
                name = digest(path) + ".parquet"
                store_object(path, name)
                records[table][label] = name
        for label, file in (("expiry", expiry), ("terms", terms)):
            content = file.read_bytes()
            name = hashlib.sha256(content).hexdigest() + ".csv"
            path = Path(temp) / name
            path.write_bytes(content)
            store_object(path, name)
            records[label] = name
    dataset = key(records)
    folder = root / "snapshots" / dataset
    folder.mkdir(parents=True, exist_ok=True)
    publish(folder / "snapshot.json", {"id": dataset, "files": records, "imported": imported,
                                       "months": sorted(set(records["index_1m"]) & set(records["opt_rolling_1m"]))})
    return dataset


def snapshot(root, dataset):
    if len(dataset) != 64 or any(c not in "0123456789abcdef" for c in dataset):
        raise ValueError("Invalid dataset ID")
    path = root / "snapshots" / dataset / "snapshot.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    if record["id"] != dataset or key(record["files"]) != dataset:
        raise ValueError("Dataset manifest has changed")
    return record


def database(root, dataset, start, end, target):
    """Build a small DuckDB catalog referring to checked Parquet objects."""
    _, b = bounds(start, end)
    record = snapshot(root, dataset)["files"]
    objects = root / "objects"

    def checked(name):
        if Path(name).name != name:
            raise ValueError("Invalid object name")
        path = objects / name
        if not path.is_file() or digest(path) != path.stem:
            raise ValueError(f"Dataset file is missing or changed: {name}")
        return path

    refs = [checked(record[k]) for k in ("expiry", "terms")]
    with duckdb.connect(str(target)) as db:
        for table in ("index_1m", "opt_rolling_1m"):
            # Include older partitions for the existing engine's indicator warm-up.
            files = [sql(checked(name).as_posix()) for month, name in record[table].items()
                     if month <= b.strftime("%Y-%m")]
            if not files:
                raise ValueError(f"No data for {table} in requested range")
            db.execute(f"CREATE VIEW {table} AS SELECT * FROM read_parquet([{','.join(files)}])")
    return tuple(refs)
