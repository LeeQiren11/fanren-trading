"""Research data sources for the AI research team (research only, never trading signals).

Every fetch is written to ``research_sources`` with provider, licence, the call that was made and the
time, so every number in a report can be traced back (能查来源). Data lands in its own namespace
(daily bars in ``research_bars``; financial abstracts and filings in ``research_kv``), never in the
trading tables, and is never read by the trading desks.

Licences checked 2026-12-12 (commercial use still to be confirmed before resale):
- AKShare: MIT. A-share / HK daily bars and financial abstracts.
- yfinance: Apache-2.0, unofficial Yahoo interface, rate-limited; research only.
- EdgarTools: MIT, data from SEC EDGAR; the SEC asks for an identity, set by the operator.
- OpenBB is AGPL: not imported here; if used, only as a separate service.
- 同花顺金融数据 (Hithink Financial-API, checked 2026-12-13): client code MIT; the data needs the operator's own
  account and API key (env HITHINK_FINANCE_API_KEY); price and resale terms to be confirmed. See ths_finance.py.
- TradingAgents / ai-hedge-fund / daily_stock_analysis / Anthropic financial-services-plugins:
  ideas only, no code copied.

The libraries are optional and imported lazily; a missing library or a failed call is recorded and
skipped, never raised into the research run.
"""
from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Optional

from ..store import Store

CONFIG = Path(__file__).resolve().parents[2] / "config" / "research.toml"

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_sources (
  id INTEGER PRIMARY KEY AUTOINCREMENT, fetched TEXT NOT NULL, provider TEXT NOT NULL, licence TEXT NOT NULL,
  market TEXT NOT NULL, symbol TEXT NOT NULL, kind TEXT NOT NULL, call TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
  ok INTEGER NOT NULL, rows INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS research_sources_sym ON research_sources(market, symbol, kind, fetched);
CREATE TABLE IF NOT EXISTS research_bars (
  market TEXT NOT NULL, symbol TEXT NOT NULL, day TEXT NOT NULL, open TEXT NOT NULL, high TEXT NOT NULL,
  low TEXT NOT NULL, close TEXT NOT NULL, volume INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(market, symbol, day)
);
CREATE TABLE IF NOT EXISTS research_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, updated TEXT NOT NULL);
"""

# akshare financial-abstract column -> fundamentals.FIELDS name
AK_FIN = {"销售净利率": "净利润率", "销售毛利率": "毛利率", "净资产收益率": "净资产收益率",
          "资产负债率": "资产负债率", "流动比率": "流动比率", "速动比率": "速动比率",
          "营业总收入同比增长率": "营收同比增长率", "净利润同比增长率": "净利润同比增长率",
          "存货周转率": "存货周转率", "应收账款周转天数": None}


def load_config(path: Path = CONFIG) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def ensure(store: Store) -> None:
    store.db.executescript(SCHEMA)


@dataclass
class Fetched:
    source_id: int
    provider: str
    rows: int


def kv_get(store: Store, k: str, default=None):
    ensure(store)
    r = store.db.execute("SELECT v FROM research_kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kv_put(store: Store, k: str, v) -> None:
    ensure(store)
    store.db.execute("INSERT OR REPLACE INTO research_kv VALUES(?,?,?)",
                     (k, json.dumps(v, ensure_ascii=False, default=str), datetime.now(timezone.utc).isoformat(timespec="seconds")))


def load_bars(store: Store, market: str, symbol: str) -> list:
    from ..store import StoredBar
    ensure(store)
    rows = store.db.execute("SELECT day,open,high,low,close,volume FROM research_bars WHERE market=? AND symbol=?"
                            " ORDER BY day", (market, symbol)).fetchall()
    return [StoredBar(symbol, date.fromisoformat(d), Decimal(o), Decimal(h), Decimal(l), Decimal(c), v)
            for d, o, h, l, c, v in rows]


def record(store: Store, provider: str, licence: str, market: str, symbol: str, kind: str, call: str,
           ok: bool, rows: int = 0, url: str = "", detail: str = "", now: Optional[datetime] = None) -> int:
    ensure(store)
    ts = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    return store.db.execute(
        "INSERT INTO research_sources(fetched,provider,licence,market,symbol,kind,call,url,ok,rows,detail)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (ts, provider, licence, market, symbol, kind, call, url, int(ok), rows, detail[:300])).lastrowid


def latest_source(store: Store, market: str, symbol: str, kind: str) -> Optional[dict]:
    ensure(store)
    r = store.db.execute("SELECT id,fetched,provider,licence,call,url FROM research_sources WHERE market=? AND symbol=?"
                         " AND kind=? AND ok=1 ORDER BY id DESC LIMIT 1", (market, symbol, kind)).fetchone()
    return None if not r else dict(zip(("id", "fetched", "provider", "licence", "call", "url"), r))


def source_rows(store: Store, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    ensure(store)
    q = ",".join("?" * len(ids))
    return [dict(zip(("id", "fetched", "provider", "licence", "call", "url"), r)) for r in store.db.execute(
        f"SELECT id,fetched,provider,licence,call,url FROM research_sources WHERE id IN ({q}) ORDER BY id", ids)]


def _d(x) -> Optional[Decimal]:
    try:
        v = Decimal(str(x))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return v if v.is_finite() else None


def _save_daily(store: Store, market: str, symbol: str, rows: list[tuple], provider: str) -> int:
    """rows: (day, open, high, low, close, volume). Saved in research_bars only."""
    n = 0
    with store.tx() as db:
        for day, o, h, l, c, v in rows:
            vals = [_d(o), _d(h), _d(l), _d(c)]
            if None in vals or not isinstance(day, date):
                continue
            db.execute("INSERT OR REPLACE INTO research_bars VALUES(?,?,?,?,?,?,?,?,?)",
                       (market, symbol, day.isoformat(), *map(str, vals), int(float(v or 0)), provider))
            n += 1
    return n


# ------------------------------------------------------------------------------------------- volume unit
# research_bars.volume 一律是"股"（可转债是"张"），和腾讯日线（fanren/data/tencent_kline.py）、回测里拿成交量
# 限制可成交数量（research/backtest.py）、选股入库（selection/ingest.py）同一个约定。
# 各来源原始单位（2026-12-26 核对）：
# - 同花顺金融数据 A 股日线：股，服务器试拉 600519/300750/000001 和腾讯换算后的成交量相差 1% 以内，不换算；
# - AKShare A 股日线（东方财富 stock_zh_a_hist）：手（100 股），入库时 ×100；
# - AKShare 港股日线：股，不换算；yfinance：股，不换算。
AK_CN_LOT = 100
VOLUME_MIGRATION = "migration:research_bars_volume_shares_v1"


def ak_cn_volume_unit(recs: list[dict]) -> int:
    """AKShare A 股日线成交量换算成股要乘的数。默认按"手"乘 100；同一批里有成交额时用
    成交额 /（成交量 × 收盘价）的中位数核对：接近 1 说明已经是股（接口以后改了单位），就不乘。"""
    ratios = []
    for r in recs:
        amt, vol, close = _d(r.get("成交额")), _d(r.get("成交量")), _d(r.get("收盘"))
        if amt and vol and close and amt > 0 and vol > 0 and close > 0:
            ratios.append(amt / (vol * close))
    if ratios:
        mid = sorted(ratios)[len(ratios) // 2]
        if Decimal("0.5") <= mid <= Decimal("2"):
            return 1
    return AK_CN_LOT


def migrate_volume_to_shares(store: Store) -> dict:
    """一次性把旧代码存下的 AKShare A 股日线成交量（手）改成股。可重复跑：做过一次就不再动。
    改了哪些行、原值和新值记在 research_kv[VOLUME_MIGRATION]，revert_volume_migration 按它精确回退。
    只改 market='cn_a' 且 source='akshare' 的行；同花顺、港股、美股、世界行情不动。"""
    ensure(store)
    done = kv_get(store, VOLUME_MIGRATION)
    if done:
        return {"status": "already", "applied": done.get("applied"), "rows": len(done.get("rows") or [])}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with store.tx() as db:
        rows = db.execute("SELECT symbol, day, volume FROM research_bars WHERE market='cn_a' AND source='akshare'"
                          " ORDER BY symbol, day").fetchall()
        changed = []
        for sym, day, vol in rows:
            new = int(vol) * AK_CN_LOT
            db.execute("UPDATE research_bars SET volume=? WHERE market='cn_a' AND symbol=? AND day=? AND source='akshare'",
                       (new, sym, day))
            changed.append([sym, day, int(vol), new])
        db.execute("INSERT OR REPLACE INTO research_kv VALUES(?,?,?)",
                   (VOLUME_MIGRATION, json.dumps({"applied": now, "factor": AK_CN_LOT, "rows": changed}), now))
    return {"status": "applied", "applied": now, "rows": len(changed)}


def revert_volume_migration(store: Store) -> dict:
    """回退 migrate_volume_to_shares：只把仍是迁移后数值、来源仍是 akshare 的行改回原值（之后被新数据覆盖的行不动），
    再删掉标记。只在连代码一起回退时用；新代码跑起来会再迁移一次。"""
    ensure(store)
    done = kv_get(store, VOLUME_MIGRATION)
    if not done:
        return {"status": "not_applied", "rows": 0}
    n = 0
    with store.tx() as db:
        for sym, day, old, new in done.get("rows") or []:
            n += db.execute("UPDATE research_bars SET volume=? WHERE market='cn_a' AND symbol=? AND day=?"
                            " AND source='akshare' AND volume=?", (old, sym, day, new)).rowcount
        db.execute("DELETE FROM research_kv WHERE k=?", (VOLUME_MIGRATION,))
    return {"status": "reverted", "rows": n, "kept": len(done.get("rows") or []) - n}


def _day(x) -> Optional[date]:
    if isinstance(x, datetime):
        return x.date()
    if isinstance(x, date):
        return x
    try:
        return date.fromisoformat(str(x)[:10])
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------- adapters
def akshare_daily(store, market, symbol, cfg, today, ak=None) -> int:
    ensure(store)
    ak = ak or __import__("akshare")
    start, end = (today - timedelta(days=200)).strftime("%Y%m%d"), today.strftime("%Y%m%d")
    base_fn = "stock_zh_a_hist" if market == "cn_a" else "stock_hk_hist"
    fn = base_fn if hasattr(ak, base_fn) else (f"{base_fn}_em" if hasattr(ak, f"{base_fn}_em") else None)
    if fn is None:
        record(store, "akshare", cfg["licence"], market, symbol, "daily", base_fn, False, detail="missing_api")
        return 0
    df = getattr(ak, fn)(symbol=symbol, period="daily", start_date=start, end_date=end, adjust="")
    recs = df.to_dict("records")
    unit = 1
    if market == "cn_a":
        migrate_volume_to_shares(store)      # 旧的"手"先改成股，再写新的，两种单位不会混在一起
        unit = ak_cn_volume_unit(recs)
    rows = [(_day(r["日期"]), r["开盘"], r["最高"], r["最低"], r["收盘"], float(r["成交量"] or 0) * unit) for r in recs]
    n = _save_daily(store, market, symbol, rows, "akshare")
    record(store, "akshare", cfg["licence"], market, symbol, "daily", f"{fn}({symbol},{start},{end})", n > 0, n,
           detail=f"成交量 ×{unit} 换算成股" if market == "cn_a" else "")
    return n


def akshare_financials(store, market, symbol, cfg, today, ak=None) -> int:
    if market != "cn_a":
        return 0
    ak = ak or __import__("akshare")
    fn = getattr(ak, "stock_financial_abstract_ths", None)
    if fn is None:
        record(store, "akshare", cfg["licence"], market, symbol, "financials",
               f"stock_financial_abstract_ths({symbol})", False, detail="missing_api")
        return 0
    df = fn(symbol=symbol, indicator="按报告期")
    recs = df.to_dict("records")
    if not recs:
        record(store, "akshare", cfg["licence"], market, symbol, "financials", f"stock_financial_abstract_ths({symbol})", False)
        return 0
    last = max(recs, key=lambda r: str(r.get("报告期", "")))
    raw = {AK_FIN[k]: v for k, v in last.items() if AK_FIN.get(k)}
    sid = record(store, "akshare", cfg["licence"], market, symbol, "financials",
                 f"stock_financial_abstract_ths({symbol}) 报告期 {last.get('报告期')}", True, 1)
    kv_put(store, f"fin:{market}:{symbol}", {"period": str(last.get("报告期")), "raw": raw, "source_id": sid})
    return 1


def yfinance_daily(store, market, symbol, cfg, today, yf=None) -> int:
    yf = yf or __import__("yfinance")
    df = yf.Ticker(symbol).history(period="9mo", auto_adjust=False)
    rows = [(_day(ix), r["Open"], r["High"], r["Low"], r["Close"], r["Volume"]) for ix, r in df.iterrows()]
    n = _save_daily(store, market, symbol, rows, "yfinance")
    record(store, "yfinance", cfg["licence"], market, symbol, "daily", f"Ticker({symbol}).history(9mo)", n > 0, n,
           url=f"https://finance.yahoo.com/quote/{symbol}")
    return n


def edgar_filings(store, market, symbol, cfg, today, edgar=None) -> int:
    if market != "us" or not cfg.get("identity"):
        return 0
    edgar = edgar or __import__("edgar")
    edgar.set_identity(cfg["identity"])
    out = []
    for form in ("10-Q", "10-K", "8-K"):
        try:
            f = edgar.Company(symbol).get_filings(form=form).latest()
        except Exception:  # noqa: BLE001  ETFs have no 10-Q
            continue
        if f is None:
            continue
        out.append({"form": form, "filed": str(getattr(f, "filing_date", ""))[:10],
                    "accession": str(getattr(f, "accession_no", "")),
                    "url": str(getattr(f, "homepage_url", "") or getattr(f, "filing_url", ""))})
    if not out:
        return 0
    sid = record(store, "edgartools", cfg["licence"], market, symbol, "filings", f"Company({symbol}).get_filings(latest)",
                 True, len(out), url=out[0]["url"])
    kv_put(store, f"filings:{market}:{symbol}", {"items": out, "source_id": sid})
    return len(out)


def ths_cn_daily(store, market, symbol, cfg, today, client=None) -> int:
    """同花顺金融数据 A 股日线，见 ths_finance.py（默认关闭，Key 只从环境变量读）。"""
    from .ths_finance import ths_cn_daily as fetch
    return fetch(store, market, symbol, cfg, today, client)


ADAPTERS: dict[str, list[tuple[str, Callable]]] = {
    "akshare": [("cn_a", akshare_daily), ("hk", akshare_daily), ("cn_a", akshare_financials)],
    "yfinance": [("us", yfinance_daily)],
    "edgartools": [("us", edgar_filings)],
    "ths_finance": [("cn_a", ths_cn_daily)],
}


def refresh(store: Store, cfg: dict, today: date, libs: Optional[dict] = None) -> list[str]:
    """Fetch research data for every enabled source. Never raises; returns one line per attempt."""
    ensure(store)
    out = []
    try:
        mig = migrate_volume_to_shares(store)
        if mig["status"] == "applied" and mig["rows"]:
            out.append(f"research_bars: A 股 AKShare 旧成交量 {mig['rows']} 行由手换算成股")
    except Exception as e:  # noqa: BLE001  迁移失败不打断研究；akshare_daily 写之前会再试
        out.append(f"research_bars: 成交量单位迁移失败 {type(e).__name__}")
    for provider, items in ADAPTERS.items():
        scfg = (cfg.get("sources") or {}).get(provider) or {}
        if not scfg.get("enabled"):
            continue
        if not scfg.get("research_only", True):
            out.append(f"{provider}: 配置错误，研究来源必须 research_only=true，已跳过")
            continue
        for market, fn in items:
            for symbol in (cfg.get("markets") or {}).get(market, {}).get("watch", []):
                try:
                    kw = {} if libs is None or provider not in libs else {fn.__code__.co_varnames[5]: libs[provider]}
                    n = fn(store, market, symbol, scfg, today, **kw)
                    out.append(f"{provider} {market} {symbol} {fn.__name__}: {n}")
                except Exception as e:  # noqa: BLE001
                    record(store, provider, scfg.get("licence", ""), market, symbol, fn.__name__, fn.__name__, False,
                           detail=type(e).__name__)
                    out.append(f"{provider} {market} {symbol} {fn.__name__}: 失败 {type(e).__name__}")
    ths = (cfg.get("sources") or {}).get("ths_finance") or {}
    if ths.get("enabled") and ths.get("research_only", True):
        from .ths_finance import run_market
        out += run_market(store, ths, today, (libs or {}).get("ths_finance"))
    return out
