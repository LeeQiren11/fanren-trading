"""Daily data import for stock selection (方案第 12 节数据来源；jay 2026-12-13 “接着做”).

Fills the point-in-time tables in ``pit`` from free public sources, one process per market, started by
the runner after the close (``feeds.at``, before the selection filters at ``schedule.filters_at``) and
again by hand for the one-off history backfill. It never places an order and never calls the AI.

Sources (all research-only; they drive the SIMULATED pool only because ``allow_research_data_for_paper``
is true, and only when switched on in ``config/research.toml``):

* AKShare (MIT; data from Eastmoney / exchanges / Sina): A-share and HK quotes, listings, delistings,
  ST and suspension lists, industry boards, statements, index closes; US quotes and history.
* easyquotation protocol (MIT; Sina / Tencent public quotes), default off: A-share and HK last-quote
  fallback when the AKShare snapshot fails. Not used for US, COMEX, statements, or hourly bars.
* SEC EDGAR company facts (public; the SEC asks for an identity: ``sources.edgartools.identity``):
  US statements with the day each number was filed.

How the four anti-fooling rules are kept:

1. Only what was known then: statements carry the announcement day (A shares: ``NOTICE_DATE``; US: the
   EDGAR filed day). HK statements have none, so ``pit.usable_from`` falls back to the legal deadline and
   marks them estimated. The first reported value wins; later different values are kept as restatements.
2. Delisted names stay: the exchanges' delisting lists set the delisting day; the backfill also loads the
   history of names delisted since ``history_since``, and the last close becomes the delisting price.
3. Status, industry and Stock Connect membership are kept as spans: a name that joins a list opens a span
   on the import day; a name that leaves closes it the day before. Spans never reach back before the day
   they were first seen, except industry on first sight (see limitations).
4. Prices: ``close`` is the raw price; the adjustment factor is AKShare's back-adjusted ("hfq") close over
   the raw close in the backfill, and is carried forward each day by the exchange's previous close
   (``昨收``, already ex-dividend): factor_today = factor_prev x our previous close / 昨收. If a trading
   day was missed, the factor is NOT guessed: the names are queued for a history reload instead.

Known limitations (written down, not hidden):
* Historical market cap in the backfill uses today's share count (free sources give no share history);
  sizes in old cross-sections are approximate.
* ST / suspension history before the first import is not available for free; backtests see only spans
  from the import day on. Industry on first sight is applied back to 1990 (current classification).
* US: free sources have no delisted prices (survivorship bias): US factors stay at observation level
  (``delisted_data = false``, jay 2026-12-13).
* Column names vary by AKShare version. Every mapper accepts several names and the summary counts the
  needed fields that were missing, so the first run on the server shows what to fix.

Pace and budget: one call every ``pace_seconds``; the daily run stops queued work after ``minutes`` and
carries the rest to the next day. A-share statements try Eastmoney first. After one miss, that run
uses Sina for the rest and may go past ``statements_per_day`` until the minute budget is gone.
Failures are recorded in ``selection:feed:{market}`` and raise an alert;
a failed fetch never deletes or zeroes data.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import time as _time
import tomllib
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

from . import config, ingest, pit

DEFAULTS = {"at": "16:40", "minutes": 40, "pace_seconds": 1.2, "statements_per_day": 400, "edgar_per_day": 300,
            "edgar_pace_seconds": 0.5, "us_top": 1500, "us_min_mcap": 300_000_000, "refresh_days": 30, "history_since": "2015-01-01",
            "repair_days": 30}
INDEX = {"cn_a": ("index_zh_daily_em", "sh000300"), "hk": ("index_hk_daily_sina", "HSCI"),
         "us": ("index_us_daily_sina", ".INX")}
INDEX_FALLBACK = {"cn_a": ("index_zh_daily_sina", "sh000300")}
EDGAR_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
EDGAR_TICKERS = "https://www.sec.gov/files/company_tickers.json"
FAR_PAST = date(1990, 1, 1)


# ---- settings ----------------------------------------------------------------------------------------

def settings(cfg: Optional[dict] = None, research_path=config.RESEARCH) -> dict:
    cfg = cfg or config.load()
    out = dict(DEFAULTS)
    out.update({k: v for k, v in (cfg.get("feeds") or {}).items() if k != "index"})
    idx = dict(INDEX)
    for m, v in ((cfg.get("feeds") or {}).get("index") or {}).items():
        idx[m] = (v.get("fn", idx.get(m, ("", ""))[0]), v.get("symbol", idx.get(m, ("", ""))[1]))
    out["index"] = idx
    try:
        with open(research_path, "rb") as f:
            src = tomllib.load(f).get("sources", {})
    except FileNotFoundError:
        src = {}
    ak, ed = src.get("akshare", {}), src.get("edgartools", {})
    eq = src.get("easyquotation", {})
    out["akshare"] = bool(ak.get("enabled"))
    out["edgar"] = bool(ed.get("enabled")) and bool(str(ed.get("identity", "")).strip())
    out["identity"] = str(ed.get("identity", "")).strip()
    # Safe default: off. When on, used only after the AKShare snapshot for that market fails.
    out["easyquotation"] = bool(eq.get("enabled"))
    return out


# ---- small parsers -----------------------------------------------------------------------------------

def _num(v) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return None if (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) else float(v)
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "nan", "None", "NaN"):
        return None
    try:
        x = float(s)
    except ValueError:
        return None
    return None if math.isnan(x) or math.isinf(x) else x


def _date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if hasattr(v, "date") and callable(v.date):          # pandas Timestamp
        try:
            return v.date()
        except (TypeError, ValueError):
            return None
    s = re.sub(r"[^0-9]", "", str(v))[:8]
    if len(s) != 8:
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _blank(v) -> bool:
    if v is None:
        return True
    if isinstance(v, float) and math.isnan(v):
        return True
    return isinstance(v, str) and v.strip() in ("", "-", "--", "nan", "None")


def _pick(row: dict, names: Iterable[str]):
    for n in names:
        if n in row and not _blank(row[n]):
            return row[n]
    return None


def _records(x) -> Optional[list[dict]]:
    if x is None:
        return None
    if hasattr(x, "to_dict"):
        x = x.to_dict("records")
    return [dict(r) for r in x]


def _code(v, width: int) -> str:
    s = str(v or "").strip()
    if s.endswith(".0"):
        s = s[:-2]
    return s.zfill(width) if s.isdigit() else s


# ---- library wrapper ---------------------------------------------------------------------------------

@dataclass
class Lib:
    """AKShare (or a fake in tests) with pacing, a deadline for queued work and an error list."""
    ak: object
    pace: float = 1.2
    sleep: Callable[[float], None] = _time.sleep
    clock: Callable[[], float] = _time.monotonic
    deadline: Optional[float] = None
    calls: int = 0
    errors: list = field(default_factory=list)
    _last: float = -1e9

    def time_left(self) -> bool:
        return self.deadline is None or self.clock() < self.deadline

    def has(self, fn: str) -> bool:
        return getattr(self.ak, fn, None) is not None

    def __call__(self, fn: str, **kw) -> Optional[list[dict]]:
        f = getattr(self.ak, fn, None)
        if f is None:
            self.errors.append(f"{fn}：这个 AKShare 版本没有该接口")
            return None
        wait = self._last + self.pace - self.clock()
        if wait > 0:
            self.sleep(wait)
        self._last = self.clock()
        self.calls += 1
        try:
            return _records(f(**kw))
        except Exception as e:      # noqa: BLE001 - a source failure is recorded, never raised
            args = ",".join(f"{k}={v}" for k, v in kw.items())
            self.errors.append(f"{fn}({args})：{type(e).__name__} {str(e)[:120]}")
            return None


def http_get(url: str, identity: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": identity, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=timeout) as r:     # noqa: S310 - fixed https SEC hosts only
        return r.read()


# ---- spans (status, tags, industry) ------------------------------------------------------------------

SPAN = {"sel_status": "status", "sel_tags": "tag"}


def set_members(store, table: str, market: str, value: str, members: set[str], day: date, source: str) -> tuple[int, int]:
    """Make ``members`` exactly the names with an open ``value`` span. Returns (opened, closed). An empty
    list is treated as a failed fetch (no change), so a broken source never clears ST or Connect flags."""
    if not members:
        return 0, 0
    pit.ensure(store)
    col = SPAN[table]
    d = day.isoformat()
    active = {s: st for s, st in store.db.execute(
        f"SELECT symbol, start FROM {table} WHERE market=? AND {col}=? AND end IS NULL", (market, value))}
    opened = closed = 0
    with store.tx() as db:
        for s in sorted(members - set(active)):
            db.execute(f"INSERT OR REPLACE INTO {table}(market,symbol,{col},start,end,source) VALUES(?,?,?,?,NULL,?)",
                       (market, s, value, d, source))
            opened += 1
        for s, st in active.items():
            if s in members:
                continue
            if st >= d:
                db.execute(f"DELETE FROM {table} WHERE market=? AND symbol=? AND {col}=? AND start=?", (market, s, value, st))
            else:
                db.execute(f"UPDATE {table} SET end=? WHERE market=? AND symbol=? AND {col}=? AND start=?",
                           ((day - timedelta(days=1)).isoformat(), market, s, value, st))
            closed += 1
    return opened, closed


def set_industry(store, market: str, symbol: str, industry: str, day: date, scheme: str, source: str) -> bool:
    pit.ensure(store)
    cur = store.db.execute("SELECT industry, start FROM sel_industry WHERE market=? AND symbol=? AND end IS NULL",
                           (market, symbol)).fetchall()
    if any(i == industry for i, _ in cur):
        return False
    seen = store.db.execute("SELECT 1 FROM sel_industry WHERE market=? AND symbol=? LIMIT 1", (market, symbol)).fetchone()
    start = day if seen else FAR_PAST
    with store.tx() as db:
        for ind, st in cur:
            if st >= day.isoformat():
                db.execute("DELETE FROM sel_industry WHERE market=? AND symbol=? AND start=?", (market, symbol, st))
            else:
                db.execute("UPDATE sel_industry SET end=? WHERE market=? AND symbol=? AND start=?",
                           ((day - timedelta(days=1)).isoformat(), market, symbol, st))
    pit.add_industry(store, market, symbol, industry, start, None, scheme, source)
    return True


# ---- prices ------------------------------------------------------------------------------------------

def _last_row(store, market: str, symbol: str, before: date) -> Optional[pit.PriceRow]:
    xs = pit.prices(store, market, symbol, before - timedelta(days=1), 1)
    return xs[0] if xs else None


def _market_has_day(store, market: str, d: date) -> bool:
    return store.db.execute("SELECT 1 FROM sel_prices WHERE market=? AND day=? LIMIT 1", (market, d.isoformat())).fetchone() is not None


def _market_last_day(store, market: str, before: date) -> Optional[date]:
    r = store.db.execute("SELECT MAX(day) FROM sel_prices WHERE market=? AND day<?", (market, before.isoformat())).fetchone()
    return date.fromisoformat(r[0]) if r and r[0] else None


def carry_factor(prev: Optional[pit.PriceRow], prev_close_ref: Optional[float]) -> float:
    """Adjustment factor for today from our last stored row and the exchange's previous close."""
    if prev is None:
        return 1.0
    if prev_close_ref and prev_close_ref > 0 and abs(prev.close / prev_close_ref - 1) > 1e-4:
        return prev.adj_factor * prev.close / prev_close_ref
    return prev.adj_factor


CN_LIMIT = {"main": 0.10, "chinext": 0.20, "star": 0.20, "bj": 0.30}


def cn_board(code: str) -> Optional[tuple[str, str]]:
    """(board, exchange) for an A-share code; None for B shares, funds and anything else."""
    if code.startswith("688") or code.startswith("689"):
        return "star", "sse"
    if code.startswith(("600", "601", "603", "605")):
        return "main", "sse"
    if code.startswith(("000", "001", "002", "003")):
        return "main", "szse"
    if code.startswith(("300", "301")):
        return "chinext", "szse"
    if code.startswith(("43", "83", "87", "88", "92")):
        return "bj", "bse"
    return None


def em_code(code: str) -> str:
    b = cn_board(code)
    return {"sse": "SH", "szse": "SZ", "bse": "BJ"}[b[1]] + code if b else code


def sina_code(code: str) -> str:
    b = cn_board(code)
    return {"sse": "sh", "szse": "sz", "bse": "bj"}[b[1]] + code if b else code


def _limits(prev: Optional[float], close: float, pct: float) -> tuple[bool, bool]:
    if not prev:
        return False, False
    up, down = round(prev * (1 + pct) + 1e-9, 2), round(prev * (1 - pct) + 1e-9, 2)
    return close >= up - 1e-6, close <= down + 1e-6


@dataclass
class Snap:
    symbol: str
    name: str
    close: float
    prev: Optional[float]
    high: float
    low: float
    volume: int
    amount: float
    mcap: Optional[float]


SPOT = {"code": ("代码", "symbol"), "name": ("名称", "name"), "close": ("最新价", "收盘", "close"),
        "prev": ("昨收", "昨收价"), "high": ("最高", "最高价"), "low": ("最低", "最低价"), "volume": ("成交量",),
        "amount": ("成交额",), "mcap": ("总市值",)}


def parse_spot(rows: list[dict], width: int, volume_in_lots: bool) -> list[Snap]:
    out = []
    for r in rows:
        code = _code(_pick(r, SPOT["code"]), width)
        close = _num(_pick(r, SPOT["close"]))
        vol = _num(_pick(r, SPOT["volume"]))
        amt = _num(_pick(r, SPOT["amount"]))
        if not code or not close or close <= 0 or not vol or vol <= 0 or amt is None:
            continue        # no trade today (suspended or not yet trading): no price row, never a zero
        high = _num(_pick(r, SPOT["high"])) or close
        low = _num(_pick(r, SPOT["low"])) or close
        out.append(Snap(code, str(_pick(r, SPOT["name"]) or ""), close, _num(_pick(r, SPOT["prev"])), max(high, close),
                        min(low, close), int(vol) * (100 if volume_in_lots else 1), amt, _num(_pick(r, SPOT["mcap"]))))
    return out


def parse_spot_tx(rows: list[dict]) -> tuple[list[Snap], set[str], set[str], set[str], set[str]]:
    """Parse AKShare Tencent A-share spot (stock_zh_a_spot_tx).
    Units: volume in lots (x100 shares), turnover in 万元 (x1e4), zsz in 亿元 (x1e8).
    Returns (snaps, star_st, st, suspended, delisting)."""
    snaps: list[Snap] = []
    star_st: set[str] = set()
    st_set: set[str] = set()
    suspended: set[str] = set()
    delisting: set[str] = set()
    for r in rows:
        raw_code = str(r.get("code") or "").strip().lower()
        for pre in ("sh", "sz", "bj"):
            if raw_code.startswith(pre):
                raw_code = raw_code[len(pre):]
                break
        code = _code(raw_code, 6)
        if not code or cn_board(code) is None:
            continue
        name = str(r.get("name") or "").strip()
        up_name = name.upper()
        if up_name.startswith("*ST"):
            star_st.add(code)
        elif "ST" in up_name:
            st_set.add(code)
        if name.startswith("退"):
            delisting.add(code)
        state = str(r.get("state") or "").strip().upper()
        vol = _num(r.get("volume"))
        if state == "S" or (vol is not None and vol == 0):
            suspended.add(code)
        close = _num(r.get("zxj"))
        turnover = _num(r.get("turnover"))
        if not close or close <= 0 or not vol or vol <= 0 or turnover is None:
            continue
        zd = _num(r.get("zd"))
        prev = round(close - zd, 4) if zd is not None and close - zd > 0 else None
        mcap_yi = _num(r.get("zsz"))
        mcap = mcap_yi * 100_000_000.0 if mcap_yi and mcap_yi > 0 else None
        snaps.append(Snap(code, name, close, prev, close, close, int(round(vol * 100)), turnover * 10_000.0, mcap))
    return snaps, star_st, st_set, suspended, delisting


def snaps_from_quotes(quotes) -> tuple[list[Snap], set[str], set[str], set[str], set[str]]:
    """Map easyquotation-protocol quotes onto Snap. Volume stays in shares; zero-volume names
    are omitted from the price list and, when the quote is marked suspended, recorded as such."""
    snaps: list[Snap] = []
    star_st: set[str] = set()
    st_set: set[str] = set()
    suspended: set[str] = set()
    delisting: set[str] = set()
    for q in quotes:
        name = str(q.name or "").strip()
        up_name = name.upper()
        if up_name.startswith("*ST"):
            star_st.add(q.symbol)
        elif "ST" in up_name:
            st_set.add(q.symbol)
        if name.startswith("退") or name.endswith("退"):
            delisting.add(q.symbol)
        if q.suspended or q.volume <= 0 or q.close <= 0:
            if q.suspended or q.volume <= 0:
                suspended.add(q.symbol)
            continue
        high = q.high if q.high and q.high > 0 else q.close
        low = q.low if q.low and q.low > 0 else q.close
        snaps.append(Snap(q.symbol, name, q.close, q.prev, max(high, q.close), min(low, q.close),
                          int(q.volume), float(q.amount or 0.0), q.mcap))
    return snaps, star_st, st_set, suspended, delisting


def _listed_symbols(store, market: str, day: date) -> list[str]:
    return [r["symbol"] for r in pit.listed_on(store, market, day)]


def _hk_quote_codes(store, day: date) -> list[str]:
    codes = set(_listed_symbols(store, "hk", day))
    pit.ensure(store)
    for (sym,) in store.db.execute(
            "SELECT DISTINCT symbol FROM sel_tags WHERE market='hk' AND tag='connect' AND (end IS NULL OR end>=?)",
            (day.isoformat(),)):
        codes.add(sym)
    meta = store.get("selection:feed:hk_meta") or {}
    codes.update(meta)
    return sorted(c for c in codes if c)


def write_snapshot(store, market: str, day: date, snaps: list[Snap], source: str, *, prev_day: Optional[date],
                   shares: Optional[dict] = None, limit_pct: Optional[Callable[[Snap], Optional[float]]] = None,
                   keep: Optional[Callable[[Snap], bool]] = None) -> tuple[int, list[str]]:
    """Write today's rows. Returns (rows written, names whose factor could not be carried because a trading
    day is missing in our table; they are queued for a history reload)."""
    gap = prev_day is not None and _market_last_day(store, market, day) is not None and not _market_has_day(store, market, prev_day)
    rows, stale = [], []
    for s in snaps:
        if keep and not keep(s):
            continue
        prev = _last_row(store, market, s.symbol, day)
        if gap and prev is not None:
            factor = prev.adj_factor
            stale.append(s.symbol)
        else:
            factor = carry_factor(prev, s.prev)
        sh = s.mcap / s.close if s.mcap else (shares or {}).get(s.symbol)
        pct = limit_pct(s) if limit_pct else None
        lu, ld = _limits(s.prev, s.close, pct) if pct else (False, False)
        rows.append(pit.PriceRow(s.symbol, day, s.close, s.high, s.low, s.volume, s.amount, factor,
                                 None if sh is None else float(sh), lu, ld, False))
    n = pit.add_prices(store, market, rows, source) if rows else 0
    return n, stale


def history_rows(lib: Lib, fn: str, symbol: str, code: str, since: date, end: date, *, lots: bool,
                 shares: Optional[float], use_period: bool = True) -> Optional[list[pit.PriceRow]]:
    """Raw daily rows with the back-adjusted factor (hfq close / raw close)."""
    kw = {"symbol": code, "start_date": since.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")}
    if use_period:
        kw["period"] = "daily"
    raw = lib(fn, adjust="", **kw)
    if not raw:
        return None
    hfq = lib(fn, adjust="hfq", **kw) or []
    adj = {}
    for r in hfq:
        d, c = _date(_pick(r, ingest.AK_PRICE["day"])), _num(_pick(r, ingest.AK_PRICE["close"]))
        if d and c:
            adj[d] = c
    out = []
    try:
        rows = ingest.akshare_prices(raw, symbol, shares=shares, volume_in_lots=lots)
    except ValueError as e:
        lib.errors.append(str(e))
        return None
    last = 1.0
    for r in rows:
        if r.close <= 0 or r.volume <= 0:
            continue
        f = adj[r.day] / r.close if r.day in adj and r.close > 0 else last
        last = f
        out.append(pit.PriceRow(r.symbol, r.day, r.close, max(r.high, r.close), min(r.low, r.close), r.volume,
                                r.amount, f, r.shares))
    return out


# ---- statements --------------------------------------------------------------------------------------

# Eastmoney A-share statements (by report period; flows year-to-date). First column present wins.
CN_FIN = {
    "TOTAL_OPERATE_INCOME": ("revenue", True), "OPERATE_INCOME": ("revenue", True),
    "OPERATE_COST": ("cost_of_revenue", True), "OPERATE_PROFIT": ("ebit", True),
    "PARENT_NETPROFIT": ("net_income", True), "NETPROFIT": ("net_income", True),
    "DEDUCT_PARENT_NETPROFIT": ("net_income_deducted", True), "SALE_EXPENSE": ("sga", True),
    "MANAGE_EXPENSE": ("sga_admin", True), "FE_INTEREST_EXPENSE": ("interest_expense", True),
    "NETCASH_OPERATE": ("cfo", True), "CONSTRUCT_LONG_ASSET": ("capex", True),
    "ASSIGN_DIVIDEND_PORFIT": ("dividends_paid", True), "ACCEPT_INVEST_CASH": ("issuance", True),
    "FA_IR_DEPR": ("depreciation", True),
    "TOTAL_ASSETS": ("total_assets", False), "TOTAL_CURRENT_ASSETS": ("current_assets", False),
    "TOTAL_CURRENT_LIAB": ("current_liabilities", False), "TOTAL_LIABILITIES": ("total_liabilities", False),
    "UNASSIGN_RPOFIT": ("retained_earnings", False), "TOTAL_PARENT_EQUITY": ("equity", False),
    "TOTAL_EQUITY": ("equity", False), "ACCOUNTS_RECE": ("receivables", False), "FIXED_ASSET": ("ppe", False),
    "MONETARYFUNDS": ("cash", False), "LONG_LOAN": ("long_term_debt", False),
    "TRADE_FINASSET_NOTFVTPL": ("securities", False),
}
CN_SHEETS = ("stock_balance_sheet_by_report_em", "stock_profit_sheet_by_report_em", "stock_cash_flow_sheet_by_report_em")
NEEDED = ("revenue", "net_income", "total_assets", "current_assets", "current_liabilities", "total_liabilities",
          "equity", "cfo")

# Eastmoney HK statements come long (one row per item); item names below, several spellings each.
HK_ITEMS = {
    "revenue": (("营业额", "营运收入", "收入总额", "经营收入总额"), True),
    "cost_of_revenue": (("销售成本", "营运支出"), True),
    "gross_profit": (("毛利",), True),
    "ebit": (("经营溢利",), True),
    "net_income": (("股东应占溢利", "持续经营业务税后利润", "除税后溢利"), True),
    "interest_expense": (("融资成本",), True),
    "cfo": (("经营业务现金净额",), True),
    "capex": (("购建固定资产",), True),
    "dividends_paid": (("已付股息(融资)", "已付股息"), True),
    "total_assets": (("总资产",), False),
    "current_assets": (("流动资产合计",), False),
    "current_liabilities": (("流动负债合计",), False),
    "total_liabilities": (("总负债",), False),
    "retained_earnings": (("保留溢利(累计亏损)", "保留溢利"), False),
    "equity": (("股东权益", "总权益"), False),
    "receivables": (("应收帐款", "应收账款"), False),
    "ppe": (("物业厂房及设备",), False),
    "cash": (("现金及等价物",), False),
}


def _months(period_end: date, fy_month: int) -> Optional[int]:
    m = (period_end.month - fy_month) % 12 or 12
    return m if m in (3, 6, 9, 12) else None


def cn_statement_rows(sheets: list[list[dict]], symbol: str) -> list[pit.FinRow]:
    out: dict[tuple, pit.FinRow] = {}
    for rows in sheets:
        for r in rows:
            pe = _date(r.get("REPORT_DATE"))
            if pe is None:
                continue
            months = _months(pe, 12)
            if months is None:
                continue
            ann = _date(r.get("NOTICE_DATE"))
            for col, (fld, flow) in CN_FIN.items():
                v = _num(r.get(col))
                key = (pe, months if flow else 0, fld)
                if v is None or key in out:
                    continue
                out[key] = pit.FinRow(symbol, pe, key[1], fld, v, ann)
    return sorted(out.values(), key=lambda x: (x.period_end, x.field))


# Sina A-share statements (stock_financial_report_sina, preserving 报告日 & 公告日期).
CN_FIN_SINA = {
    "营业总收入": ("revenue", True), "营业收入": ("revenue", True),
    "营业成本": ("cost_of_revenue", True), "营业利润": ("ebit", True),
    "归属于母公司所有者的净利润": ("net_income", True), "净利润": ("net_income", True),
    "销售费用": ("sga", True), "管理费用": ("sga_admin", True),
    "利息费用": ("interest_expense", True), "利息支出": ("interest_expense", True),
    "经营活动产生的现金流量净额": ("cfo", True),
    "购建固定资产、无形资产和其他长期资产所支付的现金": ("capex", True),
    "分配股利、利润或偿付利息所支付的现金": ("dividends_paid", True),
    "吸收投资收到的现金": ("issuance", True),
    "资产总计": ("total_assets", False), "流动资产合计": ("current_assets", False),
    "流动负债合计": ("current_liabilities", False), "负债合计": ("total_liabilities", False),
    "未分配利润": ("retained_earnings", False),
    "归属于母公司股东权益合计": ("equity", False), "所有者权益(或股东权益)合计": ("equity", False),
    "应收账款": ("receivables", False), "应收票据及应收账款": ("receivables", False),
    "固定资产及清理合计": ("ppe", False), "固定资产净额": ("ppe", False), "固定资产": ("ppe", False),
    "货币资金": ("cash", False), "长期借款": ("long_term_debt", False),
    "交易性金融资产": ("securities", False),
}
CN_SHEETS_SINA = ("资产负债表", "利润表", "现金流量表")


def cn_statement_rows_sina(sheets: list[list[dict]], symbol: str) -> list[pit.FinRow]:
    out: dict[tuple, pit.FinRow] = {}
    for rows in sheets:
        for r in rows:
            pe = _date(r.get("报告日"))
            if pe is None:
                continue
            months = _months(pe, 12)
            if months is None:
                continue
            ann = _date(r.get("公告日期"))
            for col, (fld, flow) in CN_FIN_SINA.items():
                v = _num(r.get(col))
                key = (pe, months if flow else 0, fld)
                if v is None or key in out:
                    continue
                out[key] = pit.FinRow(symbol, pe, key[1], fld, v, ann)
    return sorted(out.values(), key=lambda x: (x.period_end, x.field))


def hk_statement_rows(sheets: list[list[dict]], symbol: str, fy_month: int = 12) -> list[pit.FinRow]:
    names = {n: (fld, flow) for fld, (ns, flow) in HK_ITEMS.items() for n in ns}
    rank = {n: i for fld, (ns, _f) in HK_ITEMS.items() for i, n in enumerate(ns)}
    best: dict[tuple, tuple] = {}
    for rows in sheets:
        for r in rows:
            item = str(r.get("项目名称") or r.get("STD_ITEM_NAME") or "").strip()
            if item not in names:
                continue
            pe = _date(r.get("报告期") or r.get("REPORT_DATE"))
            v = _num(r.get("金额") if "金额" in r else r.get("AMOUNT"))
            if pe is None or v is None:
                continue
            fld, flow = names[item]
            months = _months(pe, fy_month) if flow else 0
            if months is None:
                continue
            key = (pe, months, fld)
            if key not in best or rank[item] < best[key][0]:
                best[key] = (rank[item], v)
    return sorted((pit.FinRow(symbol, pe, mo, fld, v, None) for (pe, mo, fld), (_r, v) in best.items()),
                  key=lambda x: (x.period_end, x.field))


def _missing(rows: list[pit.FinRow]) -> list[str]:
    have = {r.field for r in rows}
    return [f for f in NEEDED if f not in have]


# ---- queues and state --------------------------------------------------------------------------------

def _q(store, market: str) -> dict:
    return store.get(f"selection:feed:queue:{market}") or {}


def _enqueue(store, market: str, kind: str, items: Iterable[str]) -> int:
    q = _q(store, market)
    cur = q.get(kind, [])
    seen = set(cur)
    add = [i for i in items if i not in seen and not seen.add(i)]
    q[kind] = cur + add
    store.put(f"selection:feed:queue:{market}", q)
    return len(add)


def _drain(store, market: str, kind: str, lib: Lib, limit: int | Callable[[], int], work: Callable[[str], None]) -> int:
    done = 0
    while done < (limit() if callable(limit) else limit) and lib.time_left():
        q = _q(store, market)
        items = q.get(kind, [])
        if not items:
            break
        item = items[0]
        work(item)
        q = _q(store, market)
        q[kind] = [i for i in q.get(kind, []) if i != item]
        store.put(f"selection:feed:queue:{market}", q)
        done += 1
    return done


def _due(store, key: str, day: date, days: int) -> bool:
    last = store.get(key)
    return not last or (day - date.fromisoformat(last)).days >= days


@dataclass
class Report:
    store: object
    market: str
    day: date
    lines: list = field(default_factory=list)
    missing: dict = field(default_factory=dict)

    def add(self, line: str) -> None:
        self.lines.append(line)

    def to_json(self, lib: Lib, started: str) -> dict:
        return {"day": self.day.isoformat(), "started": started,
                "finished": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ok": not lib.errors,
                "calls": lib.calls, "lines": self.lines, "errors": lib.errors[:30], "error_count": len(lib.errors),
                "missing_fields": self.missing, "queue": {k: len(v) for k, v in _q(self.store, self.market).items()}}


def _note_missing(rep: Report, rows: list[pit.FinRow]) -> None:
    for f in _missing(rows):
        rep.missing[f] = rep.missing.get(f, 0) + 1


# ---- index -------------------------------------------------------------------------------------------

def load_index(store, market: str, lib: Lib, s: dict, code: str, *, prefer_fallback: bool = False) -> int:
    fn, sym = s["index"][market]
    fb = INDEX_FALLBACK.get(market)
    rows = None
    used_fn = fn
    if prefer_fallback and fb and lib.has(fb[0]):
        used_fn = fb[0]
        rows = lib(fb[0], symbol=fb[1])
    if not rows:
        err_before = len(lib.errors)
        used_fn = fn
        rows = lib(fn, symbol=sym)
        if not rows and fb and lib.has(fb[0]):
            fb_rows = lib(fb[0], symbol=fb[1])
            if fb_rows:
                del lib.errors[err_before:len(lib.errors)]
                rows = fb_rows
                used_fn = fb[0]
    if not rows:
        return 0
    pts = []
    for r in rows:
        d, c = _date(_pick(r, ("date", "日期"))), _num(_pick(r, ("close", "收盘", "收盘价")))
        if d and c and c > 0:
            pts.append((d, c))
    return pit.add_index(store, market, code, pts, f"akshare:{used_fn}") if pts else 0


# ---- A shares ----------------------------------------------------------------------------------------

def _cn_limit(s: Snap) -> Optional[float]:
    b = cn_board(s.symbol)
    if not b:
        return None
    return 0.05 if "ST" in s.name.upper() and b[0] == "main" else CN_LIMIT[b[0]]


def cn_listings(store, lib: Lib, rep: Report) -> None:
    n = 0
    for fn, kw, code_col, date_col, name_col in (
            ("stock_info_sh_name_code", {"symbol": "主板A股"}, "证券代码", "上市日期", "证券简称"),
            ("stock_info_sh_name_code", {"symbol": "科创板"}, "证券代码", "上市日期", "证券简称"),
            ("stock_info_sz_name_code", {"symbol": "A股列表"}, "A股代码", "A股上市日期", "A股简称"),
            ("stock_info_bj_name_code", {}, "证券代码", "上市日期", "证券简称")):
        for r in lib(fn, **kw) or []:
            code = _code(r.get(code_col), 6)
            b, listed = cn_board(code), _date(r.get(date_col))
            if not b or not listed:
                continue
            old = pit.listing(store, "cn_a", code)
            pit.add_listing(store, "cn_a", code, listed, "CNY", f"akshare:{fn}", name=str(r.get(name_col) or ""),
                            exchange=b[1], board=b[0], kind="common", lot_size=100,
                            delisted=old["delisted"] if old else None, delist_price=old["delist_price"] if old else None)
            n += 1
    for fn, kw, code_col, date_col, end_col in (
            ("stock_info_sh_delist", {"symbol": "全部"}, "公司代码", "上市日期", "暂停上市日期"),
            ("stock_info_sz_delist", {"symbol": "终止上市公司"}, "证券代码", "上市日期", "终止上市日期")):
        for r in lib(fn, **kw) or []:
            code = _code(r.get(code_col), 6)
            b, listed, gone = cn_board(code), _date(r.get(date_col)), _date(r.get(end_col))
            if not b or not listed or not gone:
                continue
            old = pit.listing(store, "cn_a", code)
            last = _last_row(store, "cn_a", code, gone + timedelta(days=1))
            pit.add_listing(store, "cn_a", code, listed, "CNY", f"akshare:{fn}", name=(old or {}).get("name", ""),
                            exchange=b[1], board=b[0], kind="common", lot_size=100, delisted=gone,
                            delist_price=(old or {}).get("delist_price") or (last.close if last else None))
            n += 1
    rep.add(f"上市/退市名单 {n} 条")


def cn_industry(store, lib: Lib, day: date, rep: Report, budget: int = 200, *, prefer_sina: bool = False) -> None:
    changed = 0
    if not prefer_sina:
        err_before = len(lib.errors)
        boards = [str(r.get("板块名称")) for r in lib("stock_board_industry_name_em") or [] if r.get("板块名称")]
        if boards:
            for b in boards[:budget]:
                if not lib.time_left():
                    break
                for r in lib("stock_board_industry_cons_em", symbol=b) or []:
                    code = _code(r.get("代码"), 6)
                    if cn_board(code) and set_industry(store, "cn_a", code, b, day, "em_board", "akshare:stock_board_industry_cons_em"):
                        changed += 1
            rep.add(f"行业板块 {len(boards)} 个，分类变化 {changed} 只")
            return
        if not lib.has("stock_sector_spot"):
            rep.add("行业板块 0 个，分类变化 0 只")
            return
        del lib.errors[err_before:len(lib.errors)]
    if not lib.has("stock_sector_spot") or not lib.has("stock_sector_detail"):
        rep.add("行业板块 0 个，分类变化 0 只")
        return
    sectors = [
        (str(r.get("label")), str(r.get("板块")))
        for r in lib("stock_sector_spot", indicator="行业") or []
        if r.get("label") and r.get("板块")
    ]
    for label, bname in sectors[:budget]:
        if not lib.time_left():
            break
        for r in lib("stock_sector_detail", sector=label) or []:
            code = _code(r.get("code") or r.get("代码"), 6)
            if cn_board(code) and set_industry(store, "cn_a", code, bname, day, "sina_sector", "akshare:stock_sector_detail"):
                changed += 1
    rep.add(f"新浪行业板块 {len(sectors)} 个，分类变化 {changed} 只")


# One call per sheet per report period covers every listed name. The per-symbol Eastmoney
# report functions are a different API and are not used once these three exist.
EM_PERIOD = (
    ("stock_zcfz_em", {
        "资产-总资产": ("total_assets", False), "负债-总负债": ("total_liabilities", False),
        "股东权益合计": ("equity", False), "资产-货币资金": ("cash", False),
        "资产-应收账款": ("receivables", False),
    }),
    ("stock_lrb_em", {
        "营业总收入": ("revenue", True), "净利润": ("net_income", True), "营业利润": ("ebit", True),
    }),
    ("stock_xjll_em", {
        "经营性现金流-现金流量净额": ("cfo", True),
    }),
)


def cn_period_statements(store, lib: Lib, day: date, rep: Report) -> Optional[int]:
    """Store the Eastmoney period tables (all names in a few calls). None if those functions are absent.

    Announcement dates are kept. A row with no announcement day is still stored and later marked
    estimated by the point-in-time layer. This does not walk the per-symbol statement APIs.
    """
    if not all(lib.has(fn) for fn, _cols in EM_PERIOD):
        return None
    symbols: set[str] = set()
    dated = 0
    skipped = 0
    for period in _report_periods(day):
        months = _months(period, 12)
        rows: list[pit.FinRow] = []
        seen: set[str] = set()
        for fn, cols in EM_PERIOD:
            if not lib.has(fn):
                continue
            for r in lib(fn, date=period.strftime("%Y%m%d")) or []:
                code = _code(_pick(r, ("股票代码", "SECURITY_CODE", "代码")), 6)
                if not cn_board(code):
                    skipped += 1
                    continue
                ann = _date(_pick(r, ("公告日期", "NOTICE_DATE", "披露日期")))
                if ann is not None:
                    dated += 1
                wrote = False
                for col, (field, flow) in cols.items():
                    value = _num(r.get(col))
                    if value is None:
                        continue
                    span = months if flow else 0
                    if span is None:
                        continue
                    rows.append(pit.FinRow(code, period, span, field, value, ann))
                    wrote = True
                if wrote:
                    seen.add(code)
        if rows:
            pit.add_financials(store, "cn_a", rows, "akshare:em_period_statements")
            symbols |= seen
            rep.add(f"东财 {period.isoformat()} 报告期写入 {len(seen)} 只")
    rep.add(f"东财按报告期合计 {len(symbols)} 只，带公告日的字段行 {dated}，跳过无代码 {skipped}")
    return len(symbols)


def cn_statements(store, lib: Lib, symbol: str, rep: Report, *, prefer_sina: bool = False) -> str:
    """Import one name. Returns ``em``, ``sina``, or ``""`` when nothing was stored."""
    if not prefer_sina:
        err_before = len(lib.errors)
        sheets = [lib(fn, symbol=em_code(symbol)) or [] for fn in CN_SHEETS]
        rows = cn_statement_rows(sheets, symbol)
        if rows:
            pit.add_financials(store, "cn_a", rows, "akshare:em_statements")
            _note_missing(rep, [r for r in rows if r.period_end == max(x.period_end for x in rows)])
            return "em"
        if not lib.has("stock_financial_report_sina"):
            return ""
        del lib.errors[err_before:len(lib.errors)]
    if not lib.has("stock_financial_report_sina"):
        return ""
    sc = sina_code(symbol)
    sheets = [lib("stock_financial_report_sina", symbol=sc, indicator=ind) or [] for ind in CN_SHEETS_SINA]
    rows = cn_statement_rows_sina(sheets, symbol)
    if rows:
        pit.add_financials(store, "cn_a", rows, "akshare:sina_statements")
        _note_missing(rep, [r for r in rows if r.period_end == max(x.period_end for x in rows)])
        return "sina"
    return ""


def _report_periods(day: date) -> list[date]:
    ends = [date(day.year - 1, 12, 31), date(day.year, 3, 31), date(day.year, 6, 30), date(day.year, 9, 30)]
    return [p for p in ends if p < day][-2:]


def cn_announcements(store, lib: Lib, day: date, *, prefer_sina: bool = False) -> list[str]:
    """Names that published a statement for one of the last two periods that we do not hold yet."""
    new = []
    if not prefer_sina:
        err_before = len(lib.errors)
        for p in _report_periods(day):
            for r in lib("stock_lrb_em", date=p.strftime("%Y%m%d")) or []:
                code = _code(r.get("股票代码"), 6)
                if not cn_board(code) or not _date(r.get("公告日期")):
                    continue
                have = store.db.execute("SELECT 1 FROM sel_financials WHERE market='cn_a' AND symbol=? AND period_end=? LIMIT 1",
                                        (code, p.isoformat())).fetchone()
                if not have:
                    new.append(code)
        if new or not lib.has("stock_financial_report_sina"):
            return new
        del lib.errors[err_before:len(lib.errors)]
    latest_p = _report_periods(day)[-1].isoformat()
    last_day = _market_last_day(store, "cn_a", day + timedelta(days=1))
    if last_day:
        rows = store.db.execute(
            "SELECT p.symbol FROM sel_prices p "
            "WHERE p.market='cn_a' AND p.day=? "
            "AND NOT EXISTS (SELECT 1 FROM sel_financials f WHERE f.market='cn_a' AND f.symbol=p.symbol AND f.period_end=?) "
            "ORDER BY COALESCE(CAST(p.close AS REAL)*CAST(p.shares AS REAL), 0) DESC",
            (last_day.isoformat(), latest_p),
        ).fetchall()
        return [r[0] for r in rows]
    return new


def _cn_easyquotation_spot(store, lib: Lib, day: date, s: dict, rep: Report, eq_client) -> Optional[tuple]:
    """Fallback A-share snapshot. Returns (snaps, meta, source) or None."""
    if not s.get("easyquotation"):
        return None
    from ..data import easyquotation as eq
    codes = [c for c in _listed_symbols(store, "cn_a", day) if cn_board(c)]
    if not codes:
        cn_listings(store, lib, rep)
        codes = [c for c in _listed_symbols(store, "cn_a", day) if cn_board(c)]
    if not codes:
        lib.errors.append("easyquotation：没有 A 股名单，无法拉备用快照")
        return None
    try:
        quotes, src, errors = eq.cn_quotes(codes, eq_client)
    except Exception as e:      # noqa: BLE001
        lib.errors.append(f"easyquotation A 股快照：{type(e).__name__} {str(e)[:120]}")
        return None
    lib.errors.extend(errors)
    same, stale = eq.quotes_for_day(quotes, day)
    if stale and not same:
        lib.errors.append(f"easyquotation A 股快照日期不是 {day.isoformat()}，今天不导入")
        return None
    snaps, star_st, st_set, stop, tidy = snaps_from_quotes(same)
    if not snaps:
        lib.errors.append("easyquotation A 股快照没有成交记录")
        return None
    source = f"easyquotation:{src or 'tencent'}"
    rep.add(f"东方财富/AKShare 快照受限，已改用 easyquotation {src or 'tencent'} 备用源")
    return snaps, (star_st, st_set, stop, tidy), source


def daily_cn(store, lib: Lib, day: date, prev_day: Optional[date], s: dict, rep: Report, eq_client=None) -> None:
    em_blocked = False
    err_before = len(lib.errors)
    spot = lib("stock_zh_a_spot_em")
    tx_meta = None
    spot_source = "akshare:stock_zh_a_spot_em"
    if spot:
        snaps = parse_spot(spot, 6, volume_in_lots=True)
    elif lib.has("stock_zh_a_spot_tx"):
        spot_tx = lib("stock_zh_a_spot_tx")
        if spot_tx:
            del lib.errors[err_before:len(lib.errors)]
            snaps, star_st, st_set, stop_tx, tidy_tx = parse_spot_tx(spot_tx)
            tx_meta = (star_st, st_set, stop_tx, tidy_tx)
            em_blocked = True
            spot_source = "akshare:stock_zh_a_spot_tx"
            rep.add("东方财富快照受限，已自动切换腾讯/新浪免费源")
        else:
            fb = _cn_easyquotation_spot(store, lib, day, s, rep, eq_client)
            if not fb:
                rep.add("A 股快照取不到，今天不导入")
                return
            snaps, tx_meta, spot_source = fb
            em_blocked = True
            kept = [e for e in lib.errors[err_before:] if str(e).startswith("easyquotation")]
            del lib.errors[err_before:]
            lib.errors.extend(kept)
    else:
        fb = _cn_easyquotation_spot(store, lib, day, s, rep, eq_client)
        if not fb:
            rep.add("A 股快照取不到，今天不导入")
            return
        snaps, tx_meta, spot_source = fb
        em_blocked = True
        kept = [e for e in lib.errors[err_before:] if str(e).startswith("easyquotation")]
        del lib.errors[err_before:]
        lib.errors.extend(kept)

    n, stale = write_snapshot(store, "cn_a", day, snaps, spot_source, prev_day=prev_day,
                              limit_pct=_cn_limit, keep=lambda x: cn_board(x.symbol) is not None)
    rep.add(f"A 股收盘快照 {n} 只")

    if tx_meta is not None:
        star_st, st_set, stop, tidy = tx_meta
        o1, c1 = set_members(store, "sel_status", "cn_a", "star_st", star_st, day, spot_source)
        o2, c2 = set_members(store, "sel_status", "cn_a", "st", st_set, day, spot_source)
        o3, c3 = set_members(store, "sel_status", "cn_a", "suspended", stop, day, spot_source)
        set_members(store, "sel_status", "cn_a", "delisting", tidy, day, spot_source)
        rep.add(f"ST 名单 {len(star_st) + len(st_set)} 只（新增 {o1 + o2}，摘帽 {c1 + c2}），停牌 {len(stop)} 只（新停 {o3}，复牌 {c3}）")
    else:
        st = [(_code(r.get("代码"), 6), str(r.get("名称") or "")) for r in lib("stock_zh_a_st_em") or []]
        o1, c1 = set_members(store, "sel_status", "cn_a", "star_st", {c for c, nm in st if nm.upper().startswith("*ST")}, day,
                             "akshare:stock_zh_a_st_em")
        o2, c2 = set_members(store, "sel_status", "cn_a", "st", {c for c, nm in st if not nm.upper().startswith("*ST")}, day,
                             "akshare:stock_zh_a_st_em")
        stop = {_code(r.get("代码"), 6) for r in lib("stock_zh_a_stop_em") or []}
        o3, c3 = set_members(store, "sel_status", "cn_a", "suspended", stop, day, "akshare:stock_zh_a_stop_em")
        tidy = {x.symbol for x in snaps if x.name.startswith("退")}     # 退市整理期
        set_members(store, "sel_status", "cn_a", "delisting", tidy, day, spot_source)
        rep.add(f"ST 名单 {len(st)} 只（新增 {o1 + o2}，摘帽 {c1 + c2}），停牌 {len(stop)} 只（新停 {o3}，复牌 {c3}）")

    if stale:
        rep.add(f"漏了交易日 {prev_day}：{len(stale)} 只的复权因子等补历史行情后再算")
        _enqueue(store, "cn_a", "history", stale)
    load_index(store, "cn_a", lib, s, str(config.load()["markets"]["cn_a"].get("index", "000300")), prefer_fallback=em_blocked)
    if _due(store, "selection:feed:listings:cn_a", day, 7) or not pit.listed_on(store, "cn_a", day):
        cn_listings(store, lib, rep)
        store.put("selection:feed:listings:cn_a", day.isoformat())
    # The bulk income sheet used to be only a name list. `if new: return new` then stopped,
    # so a short list finished the statement step with no error and the job moved on to
    # industry while the figures in that sheet were never stored. Write the period tables
    # first. Names they do not cover fall through to Sina, still inside the daily cap.
    bulk = cn_period_statements(store, lib, day, rep)
    if bulk is None:
        added = _enqueue(store, "cn_a", "statements", cn_announcements(store, lib, day, prefer_sina=em_blocked))
        rep.add(f"新公告财报 {added} 只排队")
        state = {"prefer": em_blocked, "cap": int(s["statements_per_day"])}

        def one_statement(code: str) -> None:
            got = cn_statements(store, lib, code, rep, prefer_sina=state["prefer"])
            if got == "em":
                return
            state["prefer"] = True
            if lib.has("stock_financial_report_sina"):
                state["cap"] = max(state["cap"], len(_q(store, "cn_a").get("statements", [])))

        done = _drain(store, "cn_a", "statements", lib, lambda: state["cap"], one_statement)
        rep.add(f"财报导入 {done} 只")
    else:
        latest = _report_periods(day)[-1].isoformat()
        last_day = _market_last_day(store, "cn_a", day + timedelta(days=1))
        missing: list[str] = []
        if last_day and lib.has("stock_financial_report_sina"):
            missing = [r[0] for r in store.db.execute(
                "SELECT p.symbol FROM sel_prices p WHERE p.market='cn_a' AND p.day=? "
                "AND NOT EXISTS (SELECT 1 FROM sel_financials f WHERE f.market='cn_a' AND f.symbol=p.symbol AND f.period_end=?)",
                (last_day.isoformat(), latest)).fetchall()]
        added = _enqueue(store, "cn_a", "statements", missing)
        rep.add(f"报告期表未覆盖 {added} 只，改走新浪")
        done = _drain(store, "cn_a", "statements", lib, int(s["statements_per_day"]),
                      lambda c: cn_statements(store, lib, c, rep, prefer_sina=True))
        rep.add(f"新浪补齐财报 {done} 只")
    since = day - timedelta(days=int(s["repair_days"]))
    _drain(store, "cn_a", "history", lib, 10 ** 6,
           lambda c: _history(store, lib, "cn_a", c, since, day, prefer_fallback=em_blocked))
    if _due(store, "selection:feed:industry:cn_a", day, 7) and lib.time_left():
        cn_industry(store, lib, day, rep, prefer_sina=em_blocked)
        store.put("selection:feed:industry:cn_a", day.isoformat())


# ---- Hong Kong ---------------------------------------------------------------------------------------

def hk_profile(store, lib: Lib, symbol: str, day: date, rep: Report) -> None:
    prof = lib("stock_hk_security_profile_em", symbol=symbol) or []
    ind = lib("stock_hk_financial_indicator_em", symbol=symbol) or []
    meta = store.get("selection:feed:hk_meta") or {}
    m = dict(meta.get(symbol) or {})
    if prof:
        p = prof[0]
        listed = _date(p.get("上市日期"))
        kind_txt = str(p.get("证券类型") or "")
        kind = "fund" if re.search(r"基金|信托|REIT|权证|牛熊|ETF", kind_txt, re.I) else "common"
        lot = int(_num(p.get("每手股数")) or 0) or 1
        fy = str(p.get("年结日") or "12-31")
        digits = re.sub(r"[^0-9]", "", fy)
        m["fy_month"] = int(digits[:2]) if len(digits) >= 4 and 1 <= int(digits[:2]) <= 12 else 12
        if listed:
            pit.add_listing(store, "hk", symbol, listed, "HKD", "akshare:stock_hk_security_profile_em",
                            name=str(p.get("证券简称") or ""), exchange="hkex", board="main", kind=kind, lot_size=lot)
    if ind:
        latest = max(ind, key=lambda r: str(r.get("REPORT_DATE") or r.get("报告期") or ""))
        sh = _num(latest.get("已发行股本-H股(股)")) or _num(latest.get("HK_COMMON_SHARES")) \
            or _num(latest.get("已发行股本(股)")) or _num(latest.get("ISSUED_COMMON_SHARES"))
        if sh:
            m["shares"] = sh
        rd = _date(latest.get("REPORT_DATE") or latest.get("报告期"))
        if rd and m.get("report") != rd.isoformat():
            m["report"] = rd.isoformat()
            _enqueue(store, "hk", "statements", [symbol])
    m["seen"] = day.isoformat()
    meta[symbol] = m
    store.put("selection:feed:hk_meta", meta)


def hk_statements(store, lib: Lib, symbol: str, rep: Report) -> None:
    fy = int(((store.get("selection:feed:hk_meta") or {}).get(symbol) or {}).get("fy_month", 12))
    sheets = [lib("stock_financial_hk_report_em", symbol=symbol, indicator=i, period="报告期") or []
              for i in ("资产负债表", "利润表", "现金流量表")]
    rows = hk_statement_rows(sheets, symbol, fy)
    if rows:
        pit.add_financials(store, "hk", rows, "akshare:stock_financial_hk_report_em")
        _note_missing(rep, [r for r in rows if r.period_end == max(x.period_end for x in rows)])


def _hk_easyquotation_spot(store, lib: Lib, day: date, s: dict, rep: Report, eq_client) -> Optional[tuple]:
    if not s.get("easyquotation"):
        return None
    from ..data import easyquotation as eq
    codes = _hk_quote_codes(store, day)
    if not codes:
        lib.errors.append("easyquotation：没有港股名单，无法拉备用快照")
        return None
    try:
        quotes, errors = eq.hk_quotes(codes, eq_client)
    except Exception as e:      # noqa: BLE001
        lib.errors.append(f"easyquotation 港股快照：{type(e).__name__} {str(e)[:120]}")
        return None
    lib.errors.extend(errors)
    same, stale = eq.quotes_for_day(quotes, day)
    if stale and not same:
        lib.errors.append(f"easyquotation 港股快照日期不是 {day.isoformat()}，今天不导入")
        return None
    snaps, _star, _st, stop, _tidy = snaps_from_quotes(same)
    if not snaps:
        lib.errors.append("easyquotation 港股快照没有成交记录")
        return None
    rep.add("东方财富港股快照受限，已改用 easyquotation 腾讯港股备用源")
    return snaps, stop, "easyquotation:hkquote"


def daily_hk(store, lib: Lib, day: date, prev_day: Optional[date], s: dict, rep: Report, eq_client=None) -> None:
    err_before = len(lib.errors)
    spot = lib("stock_hk_spot_em")
    hk_stop = None
    spot_source = "akshare:stock_hk_spot_em"
    if spot:
        snaps = parse_spot(spot, 5, volume_in_lots=False)
    else:
        fb = _hk_easyquotation_spot(store, lib, day, s, rep, eq_client)
        if not fb:
            rep.add("港股快照取不到，今天不导入")
            return
        snaps, hk_stop, spot_source = fb
        kept = [e for e in lib.errors[err_before:] if str(e).startswith("easyquotation")]
        del lib.errors[err_before:]
        lib.errors.extend(kept)
    meta = store.get("selection:feed:hk_meta") or {}
    shares = {k: v["shares"] for k, v in meta.items() if v.get("shares")}
    n, stale = write_snapshot(store, "hk", day, snaps, spot_source,
                              prev_day=prev_day, shares=shares)
    if hk_stop:
        set_members(store, "sel_status", "hk", "suspended", hk_stop, day, spot_source)
    rep.add(f"港股收盘快照 {n} 只")
    if stale:
        rep.add(f"漏了交易日 {prev_day}：{len(stale)} 只等补历史行情")
        _enqueue(store, "hk", "history", stale)
    conn = {_code(r.get("代码"), 5) for r in lib("stock_hk_ggt_components_em") or []}
    o, c = set_members(store, "sel_tags", "hk", "connect", conn, day, "akshare:stock_hk_ggt_components_em")
    rep.add(f"港股通 {len(conn)} 只（调入 {o}，调出 {c}）")
    load_index(store, "hk", lib, s, str(config.load()["markets"]["hk"].get("index", "HSCI")))
    due = [x for x in sorted(conn) if not (meta.get(x) or {}).get("seen")
           or (day - date.fromisoformat(meta[x]["seen"])).days >= int(s["refresh_days"])]
    _enqueue(store, "hk", "profile", due)
    done = _drain(store, "hk", "profile", lib, 10 ** 6, lambda x: hk_profile(store, lib, x, day, rep))
    rep.add(f"港股资料/股本更新 {done} 只")
    done = _drain(store, "hk", "statements", lib, int(s["statements_per_day"]), lambda x: hk_statements(store, lib, x, rep))
    rep.add(f"港股财报导入 {done} 只")
    since = day - timedelta(days=int(s["repair_days"]))
    _drain(store, "hk", "history", lib, 10 ** 6, lambda x: _history(store, lib, "hk", x, since, day))


# ---- United States -----------------------------------------------------------------------------------

US_EXCH = {"105": "nasdaq", "106": "nyse", "107": "amex"}
US_OTHER = re.compile(r"\b(ETF|ETN|ETP|FUND|TRUST|WARRANTS?|WTS?|UNITS?|RIGHTS?|PREFERRED|PFD|PREF|NOTES?|DEBENTURES?|"
                      r"ACQUISITION CORP|ACQUISITION CO|SPAC|BOND|INDEX|PROSHARES|ISHARES|DIREXION)\b", re.I)


def us_kind(name: str) -> str:
    m = US_OTHER.search(name or "")
    if not m:
        return "common"
    w = m.group(1).upper()
    if w.startswith("ACQUISITION") or w == "SPAC":
        return "spac"
    if w in ("PREFERRED", "PFD", "PREF"):
        return "preferred"
    return "fund" if w in ("ETF", "ETN", "ETP", "FUND", "TRUST", "INDEX", "PROSHARES", "ISHARES", "DIREXION") else "other"


def daily_us(store, lib: Lib, day: date, prev_day: Optional[date], s: dict, rep: Report,
             http: Optional[Callable[[str], bytes]] = None) -> None:
    spot = lib("stock_us_spot_em")
    if not spot:
        rep.add("美股快照取不到，今天不导入")
        return
    codes = store.get("selection:feed:us_codes") or {}
    snaps, exch = [], {}
    for sn in parse_spot(spot, 0, volume_in_lots=False):
        pre, _, tick = sn.symbol.partition(".")
        if not tick or pre not in US_EXCH:
            continue
        codes[tick] = sn.symbol
        exch[tick] = US_EXCH[pre]
        snaps.append(Snap(tick, sn.name, sn.close, sn.prev, sn.high, sn.low, sn.volume, sn.amount, sn.mcap))
    store.put("selection:feed:us_codes", codes)
    floor = float(s["us_min_mcap"])
    snaps = [x for x in snaps if us_kind(x.name) == "common" and ((x.mcap or 0) >= floor or _last_row(store, "us", x.symbol, day))]
    n, stale = write_snapshot(store, "us", day, snaps, "akshare:stock_us_spot_em", prev_day=prev_day)
    rep.add(f"美股收盘快照 {n} 只")
    new = 0
    for sn in snaps:
        if pit.listing(store, "us", sn.symbol) is None:
            pit.add_listing(store, "us", sn.symbol, day, "USD", "akshare:stock_us_spot_em", name=sn.name,
                            exchange=exch[sn.symbol], kind=us_kind(sn.name), lot_size=1)
            new += 1
    rep.add(f"新出现的美股 {new} 只（上市日按第一次见到记，补历史后改为第一根 K 线）")
    if stale:
        rep.add(f"漏了交易日 {prev_day}：{len(stale)} 只等补历史行情")
        _enqueue(store, "us", "history", [x for x in stale if x in top_us(store, day, int(s["us_top"]))])
    load_index(store, "us", lib, s, str(config.load()["markets"]["us"].get("index", "SPX")))
    since = day - timedelta(days=int(s["repair_days"]))
    _drain(store, "us", "history", lib, 10 ** 6, lambda x: _history(store, lib, "us", x, since, day))
    if not s["edgar"]:
        rep.add("SEC EDGAR 未启用（research.toml 的 edgartools.enabled / identity），美股财报不更新")
        return
    get = http or (lambda url: http_get(url, s["identity"]))
    seen = store.get("selection:feed:edgar_seen") or {}
    due = [x for x in top_us(store, day, int(s["us_top"]))
           if not seen.get(x) or (day - date.fromisoformat(seen[x])).days >= 7]
    _enqueue(store, "us", "edgar", due)
    edgar = Lib(None, float(s["edgar_pace_seconds"]), lib.sleep, lib.clock, lib.deadline)
    done = _drain(store, "us", "edgar", edgar, int(s["edgar_per_day"]), lambda x: us_edgar(store, edgar, get, x, day, rep))
    lib.errors += edgar.errors
    lib.calls += edgar.calls
    rep.add(f"美股 EDGAR 财报更新 {done} 只")


def top_us(store, day: date, n: int) -> list[str]:
    last = _market_last_day(store, "us", day + timedelta(days=1))
    if not last:
        return []
    rows = store.db.execute("SELECT p.symbol FROM sel_prices p JOIN sel_listing l ON l.market=p.market AND l.symbol=p.symbol"
                            " WHERE p.market='us' AND p.day=? AND l.kind='common' AND p.shares IS NOT NULL"
                            " ORDER BY CAST(p.close AS REAL)*CAST(p.shares AS REAL) DESC LIMIT ?",
                            (last.isoformat(), n)).fetchall()
    return [r[0] for r in rows]


def _cik_map(store, edgar: Lib, get, day: date) -> dict:
    cached = store.get("selection:feed:edgar_ciks") or {}
    if cached.get("day") and (day - date.fromisoformat(cached["day"])).days < 7:
        return cached["map"]
    raw = _paced_get(edgar, get, EDGAR_TICKERS)
    if raw is None:
        return cached.get("map", {})
    try:
        data = json.loads(raw)
        m = {str(v["ticker"]).upper(): int(v["cik_str"]) for v in data.values()}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        edgar.errors.append(f"SEC 代码表解析失败：{type(e).__name__}")
        return cached.get("map", {})
    store.put("selection:feed:edgar_ciks", {"day": day.isoformat(), "map": m})
    return m


def _paced_get(edgar: Lib, get, url: str) -> Optional[bytes]:
    wait = edgar._last + edgar.pace - edgar.clock()
    if wait > 0:
        edgar.sleep(wait)
    edgar._last = edgar.clock()
    edgar.calls += 1
    try:
        return get(url)
    except Exception as e:      # noqa: BLE001
        edgar.errors.append(f"SEC {url.rsplit('/', 1)[-1]}：{type(e).__name__} {str(e)[:100]}")
        return None


def us_edgar(store, edgar: Lib, get, symbol: str, day: date, rep: Report) -> None:
    ciks = _cik_map(store, edgar, get, day)
    cik = ciks.get(symbol.upper().replace(".", "-")) or ciks.get(symbol.upper())
    seen = store.get("selection:feed:edgar_seen") or {}
    seen[symbol] = day.isoformat()
    store.put("selection:feed:edgar_seen", seen)
    if not cik:
        return      # foreign filers without US-GAAP facts, or no SEC registration
    raw = _paced_get(edgar, get, EDGAR_FACTS.format(cik=cik))
    if raw is None:
        return
    try:
        facts = json.loads(raw)
    except ValueError:
        edgar.errors.append(f"SEC {symbol} 公司数据不是 JSON")
        return
    ingest.load_edgar(store, symbol, facts)
    rows = ingest.edgar_rows(facts, symbol)
    if rows:
        _note_missing(rep, [r for r in rows if r.period_end == max(x.period_end for x in rows)])


# ---- history (backfill and gap repair) ---------------------------------------------------------------

HIST = {"cn_a": ("stock_zh_a_hist_em", True), "hk": ("stock_hk_hist_em", False), "us": ("stock_us_hist_em", False)}


def _history(store, lib: Lib, market: str, symbol: str, since: date, end: date, *, prefer_fallback: bool = False) -> int:
    fn, lots = HIST[market]
    code = symbol
    if market == "us":
        code = (store.get("selection:feed:us_codes") or {}).get(symbol)
        if not code:
            return 0
    last = _last_row(store, market, symbol, end + timedelta(days=1))
    shares = last.shares if last else None
    rows = None
    used_fn = fn
    candidates: list[tuple[str, str, bool, bool]] = []
    if market == "cn_a":
        sc = sina_code(symbol)
        if not prefer_fallback and lib.has(fn):
            candidates.append((fn, code, lots, True))
        if lib.has("stock_zh_a_hist_tx"):
            candidates.append(("stock_zh_a_hist_tx", sc, False, False))
        if lib.has("stock_zh_a_hist_sina"):
            candidates.append(("stock_zh_a_hist_sina", sc, False, True))
        if not candidates:
            candidates.append((fn, code, lots, True))
    else:
        candidates.append((fn, code, lots, True))
    for cand_fn, cand_code, cand_lots, use_period in candidates:
        err_before = len(lib.errors)
        rows = history_rows(lib, cand_fn, symbol, cand_code, since, end, lots=cand_lots, shares=shares, use_period=use_period)
        if rows:
            used_fn = cand_fn
            break
        if len(candidates) > 1 and cand_fn != candidates[-1][0]:
            del lib.errors[err_before:len(lib.errors)]
    if not rows:
        return 0
    n = pit.add_prices(store, market, rows, f"akshare:{used_fn}")
    lst = pit.listing(store, market, symbol)
    if lst:
        first = rows[0].day if rows[0].day.isoformat() < lst["listed"] else lst["listed"]
        dprice = lst["delist_price"]
        if lst["delisted"] and dprice is None:
            dprice = rows[-1].close     # last tradable price (方案第 10 节第 2 条)
        if first != lst["listed"] or dprice != lst["delist_price"]:
            pit.add_listing(store, market, symbol, first, lst["currency"], f"akshare:{used_fn}", name=lst["name"],
                            exchange=lst["exchange"], board=lst["board"], kind=lst["kind"], delisted=lst["delisted"],
                            delist_price=dprice, lot_size=lst["lot_size"], group_id=lst["group_id"])
    return n


def backfill(store, market: str, lib: Lib, since: date, end: date, s: dict,
             http: Optional[Callable[[str], bytes]] = None) -> dict:
    """One-off history load, resumable: names already done are skipped on the next run."""
    key = f"selection:backfill:{market}"
    st = store.get(key) or {}
    if st.get("since") != since.isoformat():
        st = {"since": since.isoformat(), "done": []}
    done = set(st["done"])
    rep = Report(store, market, end)
    if market == "cn_a":
        if not pit.listed_on(store, "cn_a", end):
            cn_listings(store, lib, rep)
        names = [r[0] for r in store.db.execute(
            "SELECT symbol FROM sel_listing WHERE market='cn_a' AND (delisted IS NULL OR delisted>=?) ORDER BY symbol",
            (since.isoformat(),))]
    elif market == "hk":
        names = sorted({r[0] for r in store.db.execute(
            "SELECT DISTINCT symbol FROM sel_tags WHERE market='hk' AND tag='connect' AND (end IS NULL OR end>=?)",
            (since.isoformat(),))})
    else:
        names = top_us(store, end, int(s["us_top"]))
    get = http or (lambda url: http_get(url, s["identity"]))
    edgar = Lib(None, float(s["edgar_pace_seconds"]), lib.sleep, lib.clock, lib.deadline)
    n = 0
    prefer_sina = False
    for sym in names:
        if sym in done:
            continue
        if not lib.time_left():
            break
        _history(store, lib, market, sym, since, end)
        if market == "cn_a":
            got = cn_statements(store, lib, sym, rep, prefer_sina=prefer_sina)
            if got != "em":
                prefer_sina = True
        elif market == "hk":
            hk_profile(store, lib, sym, end, rep)
            hk_statements(store, lib, sym, rep)
        elif s["edgar"]:
            us_edgar(store, edgar, get, sym, end, rep)
        done.add(sym)
        st["done"] = sorted(done)
        store.put(key, st)
        n += 1
    load_index(store, market, lib, s, str(config.load()["markets"][market].get("index", "")))
    lib.errors += edgar.errors
    out = {"market": market, "since": since.isoformat(), "this_run": n, "done": len(done), "total": len(names),
           "finished": len(done) >= len(names), "errors": lib.errors[:30], "error_count": len(lib.errors),
           "missing_fields": rep.missing}
    st["last"] = out
    store.put(key, st)
    return out


# ---- entry points ------------------------------------------------------------------------------------

DAILY = {"cn_a": daily_cn, "hk": daily_hk, "us": daily_us}


def daily(store, market: str, day: date, prev_day: Optional[date] = None, *, ak=None, http=None,
          s: Optional[dict] = None, sleep=_time.sleep, clock=_time.monotonic, eq_client=None) -> dict:
    """The daily import for one market. Never raises: the outcome is kept at ``selection:feed:{market}``."""
    s = s or settings()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    pit.ensure(store)
    rep = Report(store, market, day)
    lib = Lib(ak, float(s["pace_seconds"]), sleep, clock)
    if not s["akshare"]:
        out = {"day": day.isoformat(), "started": started, "ok": True, "disabled": True, "calls": 0, "errors": [],
               "lines": ["AKShare 未启用（config/research.toml 的 sources.akshare.enabled），选股数据不导入"]}
        store.put(f"selection:feed:{market}", out)
        return out
    if lib.ak is None:
        try:
            lib.ak = __import__("akshare")
        except Exception as e:      # noqa: BLE001
            lib.errors.append(f"AKShare 没装好：{type(e).__name__} {e}")
    lib.deadline = clock() + float(s["minutes"]) * 60
    store.put(f"selection:feed:{market}", {"day": day.isoformat(), "started": started, "running": True})
    if lib.ak is not None:
        try:
            if market == "us":
                daily_us(store, lib, day, prev_day, s, rep, http)
            else:
                DAILY[market](store, lib, day, prev_day, s, rep, eq_client)
        except Exception as e:      # noqa: BLE001 - recorded and alerted, never crashes the caller
            lib.errors.append(f"导入中断：{type(e).__name__} {str(e)[:160]}")
    out = rep.to_json(lib, started)
    store.put(f"selection:feed:{market}", out)
    return out


def status_issue(store, market: str, today: date) -> str:
    """Alert text when the last import failed or is more than 4 days old while switched on."""
    v = store.get(f"selection:feed:{market}")
    if not v or v.get("disabled"):
        return ""
    if v.get("running"):
        started = datetime.fromisoformat(v["started"]) if v.get("started") else None
        if started and datetime.now(timezone.utc) - started > timedelta(hours=3):
            return f"选股数据导入（{market}）{v.get('day')} 开始后 3 小时还没结束，进程可能已中断"
        return ""
    if not v.get("ok"):
        return f"选股数据导入（{market}）{v.get('day')} 有 {v.get('error_count', 0)} 个错误：{(v.get('errors') or [''])[0][:80]}"
    if v.get("day") and (today - date.fromisoformat(v["day"])).days > 4:
        return f"选股数据导入（{market}）最近一次是 {v['day']}，已超过 4 天"
    return ""


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="选股数据导入（只做研究和模拟，不下单）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("daily")
    d.add_argument("--db", default="/opt/fanren/data/fanren.db")
    d.add_argument("--market", choices=config.MARKETS, required=True)
    d.add_argument("--day", required=True)
    d.add_argument("--prev-day", default="")
    b = sub.add_parser("backfill", help="一次性补历史行情和财报，可断点续跑")
    b.add_argument("--db", default="/opt/fanren/data/fanren.db")
    b.add_argument("--market", choices=config.MARKETS, required=True)
    b.add_argument("--since", default="")
    b.add_argument("--end", default="")
    b.add_argument("--hours", type=float, default=0.0, help="本次最多跑几小时，0 = 跑完为止")
    a = ap.parse_args(argv)
    from ..store import Store
    store = Store(a.db)
    pit.ensure(store)
    s = settings()
    if a.cmd == "daily":
        out = daily(store, a.market, date.fromisoformat(a.day), date.fromisoformat(a.prev_day) if a.prev_day else None, s=s)
    else:
        if not s["akshare"]:
            raise SystemExit("AKShare 未启用：先在 config/research.toml 把 sources.akshare.enabled 改为 true")
        lib = Lib(__import__("akshare"), float(s["pace_seconds"]))
        if a.hours:
            lib.deadline = lib.clock() + a.hours * 3600
        end = date.fromisoformat(a.end) if a.end else date.today() - timedelta(days=1)
        out = backfill(store, a.market, lib, date.fromisoformat(a.since or s["history_since"]), end, s)
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
