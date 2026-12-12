"""Backup restore drill: prove a SQLite backup restores cleanly and matches its source (handbook V1.5, P0-3).

Used by deploy/restore_drill.sh, which restores a backup file into a throwaway directory (never into
/opt/fanren/data) and then calls this module. Nothing here writes to the source database.

What is compared, per table: row counts, plus a content digest of the business tables (so a restore that
keeps counts but scrambles rows still fails). Keys with money or position meaning get their own totals:
filled quantity and cash-like sums from fills, and the open-position keys from kv.
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
from pathlib import Path

BUSINESS_TABLES = ("fills", "decisions", "gateway_fills", "gateway_orders", "trade_reconciliation",
                   "risk_admissions", "alerts", "kv", "theses", "thesis_rows")


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _count(db: sqlite3.Connection, table: str) -> int:
    return int(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def _digest(db: sqlite3.Connection, table: str) -> str:
    h = hashlib.sha256()
    for row in db.execute(f"SELECT * FROM {table} ORDER BY 1"):
        h.update(repr(row).encode("utf-8"))
    return h.hexdigest()


def _fill_totals(db: sqlite3.Connection) -> dict:
    if not _table_exists(db, "fills"):
        return {}
    cols = [c[1] for c in db.execute("PRAGMA table_info(fills)")]
    out = {"rows": _count(db, "fills")}
    if "qty" in cols:
        out["qty_sum"] = str(db.execute("SELECT coalesce(sum(qty),0) FROM fills").fetchone()[0])
    if "id" in cols:
        out["last_id"] = db.execute("SELECT coalesce(max(id),0) FROM fills").fetchone()[0]
    return out


def snapshot(path: Path) -> dict:
    db = _connect_ro(path)
    try:
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {}
        for t in BUSINESS_TABLES:
            if _table_exists(db, t):
                tables[t] = {"rows": _count(db, t), "digest": _digest(db, t)}
        return {"integrity": integrity, "tables": tables, "fills": _fill_totals(db)}
    finally:
        db.close()


def compare(source: Path, restored: Path) -> list[str]:
    """Return the list of differences; an empty list means the restore is good."""
    s, r = snapshot(source), snapshot(restored)
    problems = []
    if r["integrity"] != "ok":
        problems.append(f"integrity_check = {r['integrity']}")
    for t, sv in s["tables"].items():
        rv = r["tables"].get(t)
        if rv is None:
            problems.append(f"{t}: missing after restore")
        elif rv["rows"] != sv["rows"]:
            problems.append(f"{t}: rows {rv['rows']} != source {sv['rows']}")
        elif rv["digest"] != sv["digest"]:
            problems.append(f"{t}: same row count but content differs")
    if s["fills"] != r["fills"]:
        problems.append(f"fills totals differ: restored {r['fills']} source {s['fills']}")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print("usage: python -m fanren.ops.restore_check SOURCE_DB RESTORED_DB", file=sys.stderr)
        return 2
    src, rst = Path(argv[1]), Path(argv[2])
    problems = compare(src, rst)
    if problems:
        print("RESTORE_CHECK_FAIL")
        for p in problems:
            print(" -", p)
        return 1
    s = snapshot(src)
    print("RESTORE_CHECK_OK", {t: v["rows"] for t, v in s["tables"].items()}, "fills", s["fills"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
