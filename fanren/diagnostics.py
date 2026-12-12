"""Print an allowlisted diagnostic summary. Excludes order data, event text and identifiers."""
import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def summary(db):
    checks = db.execute("PRAGMA quick_check").fetchall()
    counts = {}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("fills","decisions","gateway_orders","alerts","trade_reconciliation","council_requests"):
        if table in tables:
            counts[table] = db.execute("SELECT count(*) FROM " + table).fetchone()[0]
    return dict(sqlite=sqlite3.sqlite_version, integrity_ok=checks == [("ok",)], row_counts=counts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.db.resolve(strict=True).as_uri()+"?mode=ro", uri=True)) as db:
        print(json.dumps(summary(db), indent=2))


if __name__ == "__main__":
    main()
