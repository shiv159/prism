from collections import Counter

import duckdb

from march_inventory import inventory, manifest, sessions


def test_march_slots_with_complete_partial_and_conflicting_data():
    day, grid, _, _ = next(sessions())
    with duckdb.connect(":memory:") as db:
        db.execute("""
            CREATE TABLE index_1m AS
            SELECT 'NIFTY' underlying, ts, 10 AS open, 12 AS high, 9 AS low,
                   11 AS close, 0 AS volume FROM range(?, ?, 60) t(ts)
        """, [grid.start, grid.stop])
        db.execute("""
            CREATE TABLE opt_rolling_1m AS
            SELECT *, 'WEEK' expiry_flag, 1 expiry_code, 0 rel_strike, 'CE' opt_type,
                   25000 strike, 25001 spot FROM index_1m WHERE ts > ?
        """, [grid.start])
        rows = list(inventory(db))
        planned = list(manifest(rows))
        assert Counter(r["series"] for r in planned) == {"spot": 18, "option": 798}
        assert all(r["status"].startswith("HOLD") for r in planned)
        partial, = [r for r in planned if r["state"] == "partial"]
        assert partial["missing"] == 1 and partial["first_gap_ist"] == "09:15"
        assert partial["session_ist"] == day.isoformat()
        assert partial["strike"] == "ATM" and partial["option_type"] == "CALL"
        db.execute("INSERT INTO index_1m SELECT * FROM index_1m LIMIT 1")
        db.execute("UPDATE opt_rolling_1m SET low = -1")
        rows = list(inventory(db))
        assert sum(r["state"] == "review" for r in rows) == 2
        assert all(r["state"] == "missing" for r in manifest(rows))
