"""Local storage (SQLite, standard library). One file per server, e.g. /opt/fanren/data/fanren.db.

Prices and money are stored as TEXT so Decimal values round-trip exactly.
Tables: bars (daily), ibars (intraday, ts = bar end UTC), calendar, fills, equity, job_runs, kv.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
  market TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL, day TEXT NOT NULL,
  adjust TEXT NOT NULL DEFAULT 'none',
  open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
  volume INTEGER NOT NULL, amount TEXT, source TEXT NOT NULL, estimated INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (market, symbol, period, day, adjust)
);
CREATE TABLE IF NOT EXISTS calendar (
  market TEXT NOT NULL, day TEXT NOT NULL, is_open INTEGER NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (market, day)
);
CREATE TABLE IF NOT EXISTS fills (
  id INTEGER PRIMARY KEY AUTOINCREMENT, market TEXT NOT NULL, ts TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL, qty INTEGER NOT NULL, price TEXT NOT NULL, fees TEXT NOT NULL,
  mode TEXT NOT NULL, tag TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS equity (
  market TEXT NOT NULL, day TEXT NOT NULL, equity TEXT NOT NULL, PRIMARY KEY (market, day)
);
CREATE TABLE IF NOT EXISTS job_runs (
  job TEXT NOT NULL, run_day TEXT NOT NULL, status TEXT NOT NULL,
  started TEXT, finished TEXT, detail TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (job, run_day)
);
CREATE TABLE IF NOT EXISTS ibars (
  market TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL, ts TEXT NOT NULL,
  open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
  volume INTEGER NOT NULL, oi INTEGER, trading_day TEXT, n INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL, PRIMARY KEY (market, symbol, period, ts)
);

CREATE TABLE IF NOT EXISTS theses(
  id INTEGER PRIMARY KEY, market TEXT, product TEXT, symbol TEXT, side INTEGER, setup TEXT,
  opened TEXT, claim TEXT, bear_case TEXT, invalidation TEXT, invalid_price TEXT, proof_by TEXT,
  status TEXT DEFAULT 'open', closed TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS thesis_rows(
  id INTEGER PRIMARY KEY, thesis_id INTEGER, ts TEXT, signal TEXT, fact TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS theses_open ON theses(market, status);

CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, market TEXT NOT NULL, team TEXT NOT NULL,
  setup TEXT NOT NULL, symbol TEXT NOT NULL, side INTEGER NOT NULL, action TEXT NOT NULL,
  mode TEXT NOT NULL, reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS decision_fills (
  fill_id INTEGER PRIMARY KEY REFERENCES fills(id), decision_id INTEGER NOT NULL REFERENCES decisions(id)
);
CREATE INDEX IF NOT EXISTS by_trade_decision ON decision_fills(decision_id);
CREATE TABLE IF NOT EXISTS trade_reconciliation(id INTEGER PRIMARY KEY, decision_id INTEGER NOT NULL, trading_day TEXT NOT NULL, source TEXT NOT NULL, expected TEXT NOT NULL, actual TEXT NOT NULL, matched INTEGER NOT NULL, UNIQUE(decision_id,trading_day,source,expected,actual));
CREATE TABLE IF NOT EXISTS gateway_orders (
  venue TEXT NOT NULL, account TEXT NOT NULL, client TEXT NOT NULL, symbol TEXT NOT NULL,
  side TEXT NOT NULL, qty INTEGER NOT NULL, status TEXT NOT NULL, broker TEXT, last_report TEXT,
  filled INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(venue,account,client), UNIQUE(venue,account,broker)
);
CREATE TABLE IF NOT EXISTS gateway_fills (
  venue TEXT NOT NULL, account TEXT NOT NULL, execution_id TEXT NOT NULL, client TEXT NOT NULL,
  qty INTEGER NOT NULL, price TEXT NOT NULL, fee TEXT NOT NULL, PRIMARY KEY(venue,account,execution_id)
);
CREATE TABLE IF NOT EXISTS shadow_sessions (
  market TEXT NOT NULL, trial INTEGER NOT NULL, fingerprint TEXT NOT NULL, day TEXT NOT NULL,
  observed_at TEXT NOT NULL, PRIMARY KEY(market,trial,fingerprint,day)
);
CREATE TABLE IF NOT EXISTS council_requests (
 fingerprint TEXT PRIMARY KEY, decision_id INTEGER NOT NULL, packet TEXT NOT NULL,
 cutoff TEXT NOT NULL, deadline TEXT NOT NULL, prompt_version TEXT NOT NULL, lease TEXT, completed TEXT
);
CREATE TABLE IF NOT EXISTS council_opinions (
 fingerprint TEXT NOT NULL, role TEXT NOT NULL, model TEXT NOT NULL, prompt_version TEXT NOT NULL,
 received TEXT NOT NULL, status TEXT NOT NULL, answer TEXT, PRIMARY KEY(fingerprint,role)
);
CREATE TABLE IF NOT EXISTS alerts (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, reason TEXT NOT NULL, opened TEXT NOT NULL, delivered TEXT, resolved TEXT
);
CREATE TABLE IF NOT EXISTS alert_deliveries (
 id INTEGER PRIMARY KEY, alert_id INTEGER NOT NULL, channel TEXT NOT NULL,
 attempted TEXT NOT NULL, outcome TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS open_alert_kind ON alerts(kind) WHERE resolved IS NULL;
CREATE TABLE IF NOT EXISTS risk_admissions (
 client TEXT PRIMARY KEY, market TEXT NOT NULL, tag TEXT NOT NULL, day TEXT NOT NULL, at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS admission_account ON risk_admissions(market,tag,at);
CREATE TABLE IF NOT EXISTS bar_quality (
 market TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL, ts TEXT NOT NULL,
 grade TEXT NOT NULL, reasons TEXT NOT NULL DEFAULT '', checked TEXT NOT NULL,
 PRIMARY KEY(market,symbol,period,ts)
);
CREATE TABLE IF NOT EXISTS bar_quarantine (
 id INTEGER PRIMARY KEY, market TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL, ts TEXT NOT NULL,
 source TEXT NOT NULL, payload TEXT NOT NULL, reasons TEXT NOT NULL, at TEXT NOT NULL,
 UNIQUE(market,symbol,period,ts,payload)
);
CREATE TABLE IF NOT EXISTS bar_revisions (
 id INTEGER PRIMARY KEY, market TEXT NOT NULL, symbol TEXT NOT NULL, period TEXT NOT NULL, ts TEXT NOT NULL,
 old TEXT NOT NULL, new TEXT NOT NULL, source TEXT NOT NULL, at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY, v TEXT NOT NULL, updated TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class StoredBar:
    symbol: str
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    estimated: bool = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # ---- bars -------------------------------------------------------------------------
    def upsert_bars(self, market: str, bars: Iterable, period: str = "day", adjust: str = "none",
                    source: str = "", estimated: bool = False) -> int:
        """bars: objects with symbol, day, open, high, low, close, volume (e.g. tencent DailyBar).
        Data from a fallback source is stored with estimated=True; strategies must not open on it."""
        n = 0
        with self.tx() as db:
            for b in bars:
                db.execute(
                    "INSERT INTO bars(market,symbol,period,day,adjust,open,high,low,close,volume,amount,source,estimated)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(market,symbol,period,day,adjust) DO UPDATE SET"
                    " open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,"
                    " volume=excluded.volume, amount=excluded.amount, source=excluded.source, estimated=excluded.estimated",
                    (market, b.symbol, period, b.day.isoformat(), adjust, str(b.open), str(b.high), str(b.low),
                     str(b.close), int(b.volume), str(getattr(b, "amount", "") or "") or None, source, int(estimated)))
                n += 1
        return n

    def load_bars(self, market: str, symbol: str, start: Optional[date] = None, end: Optional[date] = None,
                  period: str = "day", adjust: str = "none") -> list[StoredBar]:
        q = ("SELECT symbol,day,open,high,low,close,volume,estimated FROM bars"
             " WHERE market=? AND symbol=? AND period=? AND adjust=?")
        args: list = [market, symbol, period, adjust]
        if start:
            q += " AND day>=?"
            args.append(start.isoformat())
        if end:
            q += " AND day<=?"
            args.append(end.isoformat())
        rows = self.db.execute(q + " ORDER BY day", args).fetchall()
        return [StoredBar(r[0], date.fromisoformat(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]),
                          Decimal(r[5]), r[6], bool(r[7])) for r in rows]

    def last_bar_day(self, market: str, period: str = "day") -> Optional[date]:
        r = self.db.execute("SELECT MAX(day) FROM bars WHERE market=? AND period=?", (market, period)).fetchone()
        return date.fromisoformat(r[0]) if r and r[0] else None

    # ---- intraday bars (futures) ---------------------------------------------------------
    def upsert_ibars(self, market: str, bars: Iterable, period: str, source: str, *, preserve: bool = False) -> int:
        n = 0
        with self.tx() as db:
            for b in bars:
                cur = db.execute(
                    "INSERT INTO ibars VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(market,symbol,period,ts) DO UPDATE SET"
                    " open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,"
                    " volume=excluded.volume, oi=excluded.oi, trading_day=excluded.trading_day, n=excluded.n,"
                    " source=excluded.source WHERE NOT ?",
                    (market, b.symbol, period, b.ts.isoformat(), str(b.open), str(b.high), str(b.low), str(b.close),
                     int(b.volume), b.oi, b.trading_day.isoformat() if b.trading_day else None,
                     getattr(b, "n", 1), source, preserve))
                n += cur.rowcount
        return n

    def load_ibars(self, market: str, symbol: str, period: str, since: Optional[datetime] = None,
                   limit: Optional[int] = None) -> list:
        from .data.futures import IBar
        q = "SELECT symbol,ts,open,high,low,close,volume,oi,trading_day,n FROM ibars WHERE market=? AND symbol=? AND period=?"
        args: list = [market, symbol, period]
        if since:
            q += " AND ts>=?"
            args.append(since.isoformat())
        q += " ORDER BY ts DESC" + (f" LIMIT {int(limit)}" if limit else "")
        rows = self.db.execute(q, args).fetchall()
        return [IBar(r[0], datetime.fromisoformat(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]), Decimal(r[5]),
                     r[6], r[7], date.fromisoformat(r[8]) if r[8] else None, r[9]) for r in reversed(rows)]

    def load_fills(self, market: str, mode: str, tag: Optional[str] = None) -> list[tuple]:
        q = "SELECT ts,symbol,side,qty,price,fees,tag FROM fills WHERE market=? AND mode=?"
        args: list = [market, mode]
        if tag is not None:
            q += " AND tag=?"
            args.append(tag)
        return self.db.execute(q + " ORDER BY id", args).fetchall()

    def log_decision(self, ts: datetime, market: str, team: str, setup: str, symbol: str, side: int,
                     action: str, mode: str, reason: str = "") -> int:
        return self.db.execute("INSERT INTO decisions(ts,market,team,setup,symbol,side,action,mode,reason) VALUES(?,?,?,?,?,?,?,?,?)",
                        (ts.isoformat(), market, team, setup, symbol, side, action, mode, reason[:500])).lastrowid

    # ---- small state (roll state, last run marks) ------------------------------------------
    def get(self, k: str, default=None):
        import json
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k: str, v) -> None:
        import json
        self.db.execute("INSERT INTO kv VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated=excluded.updated",
                        (k, json.dumps(v, ensure_ascii=False, default=str), _now()))

    # ---- calendar -----------------------------------------------------------------------
    def save_calendar(self, market: str, days: dict[date, bool], source: str) -> None:
        with self.tx() as db:
            for d, is_open in days.items():
                db.execute("INSERT INTO calendar VALUES(?,?,?,?) ON CONFLICT(market,day) DO UPDATE SET"
                           " is_open=excluded.is_open, source=excluded.source",
                           (market, d.isoformat(), int(is_open), source))

    def holidays(self, market: str, year: int) -> Optional[list[date]]:
        """Weekday closures for the year, or None when the year is not fully stored."""
        rows = self.db.execute("SELECT day,is_open FROM calendar WHERE market=? AND day LIKE ?",
                               (market, f"{year}-%")).fetchall()
        expected = (date(year, 12, 31) - date(year, 1, 1)).days + 1
        if len(rows) != expected:
            return None
        return sorted(date.fromisoformat(d) for d, o in rows
                      if not o and date.fromisoformat(d).weekday() < 5)

    # ---- ledger journal -----------------------------------------------------------------
    def record_fill(self, market: str, fill, mode: str, tag: str = "", ts: Optional[datetime] = None, decision_id: Optional[int] = None) -> None:
        if mode not in ("backtest", "shadow", "paper"):
            raise ValueError("mode must be backtest / shadow / paper")
        cursor = self.db.execute("INSERT INTO fills(market,ts,symbol,side,qty,price,fees,mode,tag) VALUES(?,?,?,?,?,?,?,?,?)",
                        (market, ts.isoformat() if ts else _now(), fill.inst.symbol, fill.side, fill.qty, str(fill.price),
                         str(fill.fees.total), mode, tag))
        if decision_id is not None:
            self.db.execute('INSERT INTO decision_fills VALUES(?,?)', (cursor.lastrowid, decision_id))

    def record_equity(self, market: str, day: date, equity: Decimal) -> None:
        self.db.execute("INSERT INTO equity VALUES(?,?,?) ON CONFLICT(market,day) DO UPDATE SET equity=excluded.equity",
                        (market, day.isoformat(), str(equity)))

    # ---- job runs (used by the scheduler) -------------------------------------------------
    def job_status(self, job: str, run_day: date) -> Optional[str]:
        r = self.db.execute("SELECT status FROM job_runs WHERE job=? AND run_day=?",
                            (job, run_day.isoformat())).fetchone()
        return r[0] if r else None

    def claim_job(self, job: str, run_day: date) -> bool:
        """Atomically mark a job as running for the day. False if it already ran / is running."""
        try:
            self.db.execute("INSERT INTO job_runs(job,run_day,status,started) VALUES(?,?,?,?)",
                            (job, run_day.isoformat(), "running", _now()))
            return True
        except sqlite3.IntegrityError:
            return False

    def finish_job(self, job: str, run_day: date, status: str, detail: str = "") -> None:
        self.db.execute("UPDATE job_runs SET status=?, finished=?, detail=? WHERE job=? AND run_day=?",
                        (status, _now(), detail[:2000], job, run_day.isoformat()))

    def mark_missed(self, job: str, run_day: date) -> None:
        self.db.execute("INSERT OR IGNORE INTO job_runs(job,run_day,status,detail) VALUES(?,?,?,?)",
                        (job, run_day.isoformat(), "missed", "window passed"))
