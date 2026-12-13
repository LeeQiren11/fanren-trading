"""Point-in-time data layer for stock selection (方案第 10 节“四条防假规矩”，写进数据层，不靠自觉).

1. Only what was known then: every financial number carries its report period end and the day it was
   announced; it can be used from the trading day AFTER the announcement. A number with no announcement
   day gets the latest legal deadline (A shares: annual report within 4 months of the year end, interim
   within 2 months of the half year, CSRC 《上市公司信息披露管理办法》第十三条; other periods and markets:
   a conservative deadline below) and is marked ``estimated``. A restated number never replaces the
   first reported one: the first insert wins and the restatement is only counted.
2. Delisted names stay: the universe of any past day is rebuilt from listing / delisting days; a
   delisted name carries its last tradable price (or 0 when it was wiped out).
3. Industry, status (ST, suspension, late filing...) and index membership are kept with start / end
   days, so a past day sees the classification of that day, not today's.
4. Prices: ``close`` is the raw price (fills), ``adj`` = close x cumulative adjustment factor (signals).
   Returns are ratios, so the factor's base date does not matter.

Pure SQLite on the shared store; no network. Loaders in ``ingest`` fill these tables.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS sel_listing (
  market TEXT NOT NULL, symbol TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', exchange TEXT NOT NULL DEFAULT '',
  board TEXT NOT NULL DEFAULT 'main', kind TEXT NOT NULL DEFAULT 'common', listed TEXT NOT NULL, delisted TEXT,
  delist_price TEXT, lot_size INTEGER NOT NULL DEFAULT 1, currency TEXT NOT NULL, group_id TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL, PRIMARY KEY (market, symbol)
);
CREATE TABLE IF NOT EXISTS sel_status (
  market TEXT NOT NULL, symbol TEXT NOT NULL, status TEXT NOT NULL, start TEXT NOT NULL, end TEXT,
  source TEXT NOT NULL, PRIMARY KEY (market, symbol, status, start)
);
CREATE TABLE IF NOT EXISTS sel_tags (
  market TEXT NOT NULL, symbol TEXT NOT NULL, tag TEXT NOT NULL, start TEXT NOT NULL, end TEXT,
  source TEXT NOT NULL, PRIMARY KEY (market, symbol, tag, start)
);
CREATE TABLE IF NOT EXISTS sel_industry (
  market TEXT NOT NULL, symbol TEXT NOT NULL, industry TEXT NOT NULL, start TEXT NOT NULL, end TEXT,
  scheme TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY (market, symbol, start)
);
CREATE TABLE IF NOT EXISTS sel_prices (
  market TEXT NOT NULL, symbol TEXT NOT NULL, day TEXT NOT NULL, close TEXT NOT NULL, adj_factor TEXT NOT NULL DEFAULT '1',
  high TEXT NOT NULL, low TEXT NOT NULL, volume INTEGER NOT NULL, amount TEXT NOT NULL, shares TEXT,
  limit_up INTEGER NOT NULL DEFAULT 0, limit_down INTEGER NOT NULL DEFAULT 0, suspended INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL, PRIMARY KEY (market, symbol, day)
);
CREATE INDEX IF NOT EXISTS sel_prices_day ON sel_prices(market, day);
CREATE TABLE IF NOT EXISTS sel_financials (
  market TEXT NOT NULL, symbol TEXT NOT NULL, period_end TEXT NOT NULL, months INTEGER NOT NULL, field TEXT NOT NULL,
  value TEXT NOT NULL, announced TEXT, first_seen TEXT NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (market, symbol, period_end, months, field)
);
CREATE TABLE IF NOT EXISTS sel_restatements (
  market TEXT NOT NULL, symbol TEXT NOT NULL, period_end TEXT NOT NULL, months INTEGER NOT NULL, field TEXT NOT NULL,
  value TEXT NOT NULL, announced TEXT, seen TEXT NOT NULL, source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sel_index (
  market TEXT NOT NULL, code TEXT NOT NULL, day TEXT NOT NULL, close TEXT NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (market, code, day)
);
"""

# Conservative latest-announcement deadlines, in days after the period end, used only when a number has
# no announcement day. Annual = 12-month period ending at the fiscal year end.
DEADLINES = {
    "cn_a": {"annual": 122, "other": 62},   # 4 months / 2 months (CSRC rule 13); quarters use the 2-month bound
    "hk": {"annual": 122, "other": 92},     # conservative: 4 months / 3 months
    "us": {"annual": 122, "other": 62},     # conservative; EDGAR rows always carry the filed day anyway
}

def ensure(store) -> None:
    store.db.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _day(x) -> Optional[str]:
    if x in (None, ""):
        return None
    return x.isoformat() if isinstance(x, date) else date.fromisoformat(str(x)[:10]).isoformat()


# ---- writers -----------------------------------------------------------------------------------------

def add_listing(store, market: str, symbol: str, listed, currency: str, source: str, *, name: str = "",
                exchange: str = "", board: str = "main", kind: str = "common", delisted=None,
                delist_price=None, lot_size: int = 1, group_id: str = "") -> None:
    if not source:
        raise ValueError("上市资料缺来源")
    ensure(store)
    store.db.execute(
        "INSERT INTO sel_listing VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(market,symbol) DO UPDATE SET"
        " name=excluded.name, exchange=excluded.exchange, board=excluded.board, kind=excluded.kind,"
        " listed=excluded.listed, delisted=excluded.delisted, delist_price=excluded.delist_price,"
        " lot_size=excluded.lot_size, currency=excluded.currency, group_id=excluded.group_id, source=excluded.source",
        (market, symbol, name, exchange, board, kind, _day(listed), _day(delisted),
         None if delist_price is None else str(delist_price), int(lot_size), currency, group_id, source))


def _span(store, table: str, col: str, market: str, symbol: str, value: str, start, end, source: str, extra=()) -> None:
    if not source:
        raise ValueError("缺来源")
    ensure(store)
    cols = ", ".join(("market", "symbol", col, "start", "end") + tuple(c for c, _ in extra) + ("source",))
    vals = (market, symbol, value, _day(start), _day(end)) + tuple(v for _, v in extra) + (source,)
    store.db.execute(f"INSERT OR REPLACE INTO {table}({cols}) VALUES({','.join('?' * len(vals))})", vals)


def add_status(store, market, symbol, status, start, end=None, source="") -> None:
    _span(store, "sel_status", "status", market, symbol, status, start, end, source)


def add_tag(store, market, symbol, tag, start, end=None, source="") -> None:
    _span(store, "sel_tags", "tag", market, symbol, tag, start, end, source)


def add_industry(store, market, symbol, industry, start, end=None, scheme="", source="") -> None:
    _span(store, "sel_industry", "industry", market, symbol, industry, start, end, source, (("scheme", scheme),))


@dataclass(frozen=True)
class PriceRow:
    symbol: str
    day: date
    close: float
    high: float
    low: float
    volume: int
    amount: float
    adj_factor: float = 1.0
    shares: Optional[float] = None
    limit_up: bool = False
    limit_down: bool = False
    suspended: bool = False

    @property
    def adj(self) -> float:
        return self.close * self.adj_factor

    @property
    def mcap(self) -> Optional[float]:
        return None if self.shares is None else self.close * self.shares


def add_prices(store, market: str, rows: Iterable[PriceRow], source: str) -> int:
    if not source:
        raise ValueError("行情缺来源")
    ensure(store)
    n = 0
    with store.tx() as db:
        for r in rows:
            if r.close <= 0 or r.adj_factor <= 0 or r.amount < 0 or r.volume < 0:
                raise ValueError(f"{r.symbol} {r.day} 行情数值无效")
            db.execute("INSERT OR REPLACE INTO sel_prices VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (market, r.symbol, r.day.isoformat(), repr(r.close), repr(r.adj_factor), repr(r.high), repr(r.low),
                        int(r.volume), repr(r.amount), None if r.shares is None else repr(r.shares),
                        int(r.limit_up), int(r.limit_down), int(r.suspended), source))
            n += 1
    return n


def add_index(store, market: str, code: str, rows: Iterable[tuple], source: str) -> int:
    ensure(store)
    n = 0
    with store.tx() as db:
        for day, close in rows:
            db.execute("INSERT OR REPLACE INTO sel_index VALUES(?,?,?,?,?)", (market, code, _day(day), repr(float(close)), source))
            n += 1
    return n


@dataclass(frozen=True)
class FinRow:
    symbol: str
    period_end: date
    months: int          # 3 / 6 / 9 / 12 for flows; 0 for balance-sheet points
    field: str
    value: float
    announced: Optional[date] = None


def add_financials(store, market: str, rows: Iterable[FinRow], source: str) -> tuple[int, int]:
    """Insert; the first reported value wins. Returns (inserted, restatements kept aside)."""
    if not source:
        raise ValueError("财务数据缺来源")
    ensure(store)
    ins = rest = 0
    now = _now()
    with store.tx() as db:
        for r in rows:
            if r.months not in (0, 3, 6, 9, 12):
                raise ValueError(f"{r.symbol} {r.field} 报告期长度 {r.months} 不认识")
            key = (market, r.symbol, r.period_end.isoformat(), r.months, r.field)
            old = db.execute("SELECT value, announced FROM sel_financials WHERE market=? AND symbol=? AND period_end=?"
                             " AND months=? AND field=?", key).fetchone()
            ann = _day(r.announced)
            if old is None:
                db.execute("INSERT INTO sel_financials VALUES(?,?,?,?,?,?,?,?,?)", key + (repr(float(r.value)), ann, now, source))
                ins += 1
            elif float(old[0]) != float(r.value):
                db.execute("INSERT INTO sel_restatements VALUES(?,?,?,?,?,?,?,?,?)",
                           key + (repr(float(r.value)), ann, now, source))
                rest += 1
            elif old[1] is None and ann is not None:
                # same number, now with its announcement day: a fact we lacked, not a restatement
                db.execute("UPDATE sel_financials SET announced=? WHERE market=? AND symbol=? AND period_end=?"
                           " AND months=? AND field=?", (ann,) + key)
    return ins, rest


# ---- point-in-time readers ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Point:
    period_end: date
    months: int
    value: float
    usable_from: date      # first day the number may be used (day after announcement / deadline)
    estimated: bool        # True when the announcement day was derived from the legal deadline


def usable_from(market: str, period_end: date, months: int, announced: Optional[date]) -> tuple[date, bool]:
    if announced is not None:
        return announced + timedelta(days=1), False
    rule = DEADLINES[market]
    lag = rule["annual"] if months == 12 or (months == 0 and period_end.month == 12) else rule["other"]
    return period_end + timedelta(days=lag + 1), True


def financials(store, market: str, symbol: str, as_of: date) -> dict[str, list[Point]]:
    """Every field with the points usable on ``as_of``, oldest first. Nothing announced on or after
    ``as_of`` is returned (strict: a same-day after-close announcement is for tomorrow)."""
    ensure(store)
    out: dict[str, list[Point]] = {}
    for pe, months, field, value, ann in store.db.execute(
            "SELECT period_end, months, field, value, announced FROM sel_financials WHERE market=? AND symbol=?"
            " AND period_end < ? ORDER BY period_end, months", (market, symbol, as_of.isoformat())):
        pe_d = date.fromisoformat(pe)
        start, est = usable_from(market, pe_d, months, date.fromisoformat(ann) if ann else None)
        if start <= as_of:
            out.setdefault(field, []).append(Point(pe_d, months, float(value), start, est))
    return out


def latest(points: list[Point] | None) -> Optional[Point]:
    return points[-1] if points else None


def ttm(points: list[Point] | None) -> Optional[tuple[float, date]]:
    """Trailing twelve months of a flow field, from what was usable; None when it cannot be built
    exactly (never guess). Tried in order:
    1. the newest period is a full year: that year;
    2. year-to-date (A shares, US 10-Q, HK interim): last annual + this YTD - same YTD a year earlier;
    3. four consecutive discrete quarters (3-month periods) summed."""
    if not points:
        return None
    newest = max(p.period_end for p in points)

    def find(end: date, months: int) -> Optional[Point]:
        # US fiscal periods can end on a weekday near the month end (e.g. 52/53-week years)
        best = [p for p in points if p.months == months and abs((p.period_end - end).days) <= 10]
        return min(best, key=lambda p: abs((p.period_end - end).days)) if best else None

    full = find(newest, 12)
    if full and full.period_end == newest:
        return full.value, newest
    for m in (9, 6, 3):
        cur = find(newest, m)
        if cur is None or cur.period_end != newest:
            continue
        year = find(_months_back(_month_end(newest), m), 12)
        prior = find(_months_back(_month_end(newest), 12), m)
        if year and prior:
            return year.value + cur.value - prior.value, newest
    total, end = 0.0, _month_end(newest)
    for _ in range(4):
        q = find(end, 3)
        if q is None:
            return None
        total += q.value
        end = _months_back(_month_end(q.period_end), 3)
    return total, newest


def _month_end(d: date) -> date:
    """Calendar month end nearest to ``d`` (a period ending 2025-09-27 belongs to September;
    one ending 2026-01-02 belongs to December)."""
    if d.day <= 10:
        d = d.replace(day=1) - timedelta(days=1)
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return nxt - timedelta(days=1)


def _months_back(d: date, months: int) -> date:
    """Month end ``months`` before the month end ``d``."""
    y, m = d.year, d.month - months
    while m <= 0:
        m += 12
        y -= 1
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return nxt - timedelta(days=1)


def listed_on(store, market: str, day: date) -> list[dict]:
    ensure(store)
    rows = store.db.execute(
        "SELECT symbol,name,exchange,board,kind,listed,delisted,delist_price,lot_size,currency,group_id FROM sel_listing"
        " WHERE market=? AND listed<=? AND (delisted IS NULL OR delisted>?) ORDER BY symbol",
        (market, day.isoformat(), day.isoformat())).fetchall()
    keys = ("symbol", "name", "exchange", "board", "kind", "listed", "delisted", "delist_price", "lot_size", "currency", "group_id")
    return [dict(zip(keys, r)) for r in rows]


def listing(store, market: str, symbol: str) -> Optional[dict]:
    ensure(store)
    r = store.db.execute("SELECT symbol,name,exchange,board,kind,listed,delisted,delist_price,lot_size,currency,group_id"
                         " FROM sel_listing WHERE market=? AND symbol=?", (market, symbol)).fetchone()
    keys = ("symbol", "name", "exchange", "board", "kind", "listed", "delisted", "delist_price", "lot_size", "currency", "group_id")
    return dict(zip(keys, r)) if r else None


def _active(store, table: str, col: str, market: str, symbol: str, day: date) -> list[str]:
    ensure(store)
    return [r[0] for r in store.db.execute(
        f"SELECT {col} FROM {table} WHERE market=? AND symbol=? AND start<=? AND (end IS NULL OR end>=?)",
        (market, symbol, day.isoformat(), day.isoformat()))]


def status_on(store, market: str, symbol: str, day: date) -> set[str]:
    return set(_active(store, "sel_status", "status", market, symbol, day))


def tags_on(store, market: str, symbol: str, day: date) -> set[str]:
    return set(_active(store, "sel_tags", "tag", market, symbol, day))


def last_status_end(store, market: str, symbol: str, status: str, day: date) -> Optional[date]:
    """End of the most recent finished span of ``status`` before ``day`` (e.g. a suspension)."""
    ensure(store)
    r = store.db.execute("SELECT MAX(end) FROM sel_status WHERE market=? AND symbol=? AND status=? AND end<?",
                         (market, symbol, status, day.isoformat())).fetchone()
    return date.fromisoformat(r[0]) if r and r[0] else None


def industry_on(store, market: str, symbol: str, day: date) -> Optional[str]:
    xs = _active(store, "sel_industry", "industry", market, symbol, day)
    return xs[0] if xs else None


def prices(store, market: str, symbol: str, end: date, n: Optional[int] = None) -> list[PriceRow]:
    """Rows up to and including ``end``, oldest first (the newest ``n`` when given)."""
    ensure(store)
    q = ("SELECT day,close,high,low,volume,amount,adj_factor,shares,limit_up,limit_down,suspended FROM sel_prices"
         " WHERE market=? AND symbol=? AND day<=? ORDER BY day DESC")
    args = [market, symbol, end.isoformat()]
    if n:
        q += f" LIMIT {int(n)}"
    rows = store.db.execute(q, args).fetchall()
    return [PriceRow(symbol, date.fromisoformat(r[0]), float(r[1]), float(r[2]), float(r[3]), int(r[4]), float(r[5]),
                     float(r[6]), None if r[7] is None else float(r[7]), bool(r[8]), bool(r[9]), bool(r[10]))
            for r in reversed(rows)]


def price_on(store, market: str, symbol: str, day: date) -> Optional[PriceRow]:
    xs = prices(store, market, symbol, day, 1)
    return xs[0] if xs and xs[0].day == day else None


def days(store, market: str, start: Optional[date] = None, end: Optional[date] = None) -> list[date]:
    """Trading days present in the price table (union over symbols)."""
    ensure(store)
    q, args = "SELECT DISTINCT day FROM sel_prices WHERE market=?", [market]
    if start:
        q += " AND day>=?"
        args.append(start.isoformat())
    if end:
        q += " AND day<=?"
        args.append(end.isoformat())
    return [date.fromisoformat(r[0]) for r in store.db.execute(q + " ORDER BY day", args)]


def index_closes(store, market: str, code: str, end: date, n: Optional[int] = None) -> list[tuple[date, float]]:
    ensure(store)
    q = "SELECT day, close FROM sel_index WHERE market=? AND code=? AND day<=? ORDER BY day DESC"
    if n:
        q += f" LIMIT {int(n)}"
    rows = store.db.execute(q, (market, code, end.isoformat())).fetchall()
    return [(date.fromisoformat(d), float(c)) for d, c in reversed(rows)]
