"""Futures bars (stdlib only): hourly and daily, from free sources, plus 4-hour aggregation.

Sources (none needs an account; none is reachable from the dev sandbox, so formats are checked on
the server with ``python -m fanren.data.futures --probe``):

- China futures: Sina ``InnerFuturesNewService`` (the source akshare uses).
  ``getFewMinLine?symbol=AU0&type=60`` -> rows {d, o, h, l, c, v, p}; ``p`` is open interest.
  ``getDailyKLine?symbol=AU2702`` -> rows {d, o, h, l, c, v, p, s}.
  ``AU0`` is Sina's main continuous series (not adjusted); ``AU2702`` a single contract.
  The hourly ``d`` is the bar's END time in Beijing time.
- COMEX: Yahoo chart API (``GC=F``, ``SI=F``, ``MGC=F``): timestamps are bar STARTS (UTC).
  Backup for daily bars: Sina ``GlobalFuturesService.getGlobalFuturesDailyKLine?symbol=GC``.
  Backup for gold and silver hourly bars: Sina ``GlobalService.getMink`` (``GC`` / ``SI``).
  Those timestamps are bar ENDs in Beijing time. The feed reports volume as 0.

Every bar is stored with ``ts`` = bar END in UTC, so "bar closed" is simply ``now >= ts``.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from .http import PoliteClient, SourceError

SH = ZoneInfo("Asia/Shanghai")
SINA = "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_x=/"
SINA_GLOBAL_MIN = "https://gu.sina.cn/ft/api/jsonp.php/var%20_x=/GlobalService.getMink"
YAHOO = "https://query1.finance.yahoo.com/v8/finance/chart/"
HEAD_SINA = {"Referer": "https://finance.sina.com.cn/"}
# Sina symbol MGC stops in 2019 and SIL is empty, so those codes are never requested.
# The desk stores the continuous quotes as MGC.c and SIL.c (paper.toml: MGC = GC=F, SIL = SI=F).
# MGC=F / SIL=F therefore use the same GC / SI hourlies. A delivery month is still refused.
COMEX_FREE_HOURLY = {"GC=F": "GC", "MGC=F": "GC", "SI=F": "SI", "SIL=F": "SI"}


@dataclass(frozen=True)
class IBar:
    symbol: str
    ts: datetime          # bar END, UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    oi: Optional[int] = None
    trading_day: Optional[date] = None
    n: int = 1            # hourly bars merged into this one (4-hour bars)

    @property
    def day(self):       # backtest/gates read .day; for intraday bars that is the end time
        return self.ts


def _num(v, what: str) -> Decimal:
    try:
        x = Decimal(str(v))
    except Exception as e:
        raise SourceError(f"bad {what}: {v!r}") from e
    if not x.is_finite() or x <= 0:
        raise SourceError(f"bad {what}: {v!r}")
    return x


def _check(bar: IBar) -> IBar:
    if not (bar.low <= min(bar.open, bar.close) and bar.high >= max(bar.open, bar.close)):
        raise SourceError(f"{bar.symbol} {bar.ts}: high/low do not contain open/close")
    return bar


def _jsonp(body: bytes):
    text = body.decode("utf-8", "replace")
    m = re.search(r"\((\[.*\]|null)\)\s*;?\s*$", text, re.S)
    if not m:
        raise SourceError("Sina answer is not JSONP (format changed?)")
    return json.loads(m.group(1)) or []


def sina_symbol(product: str, contract: str = "0") -> str:
    """('au', '2702') -> 'AU2702'; ('au', '0') -> 'AU0' (main continuous)."""
    return product.upper() + contract


# ---- China futures (Sina) ------------------------------------------------------------------

def parse_sina_rows(rows, symbol: str, daily: bool) -> list[IBar]:
    out = []
    try:
        for r in rows:
            if daily:
                day = date.fromisoformat(r["d"][:10])
                ts = datetime(day.year, day.month, day.day, 15, 0, tzinfo=SH).astimezone(timezone.utc)
            else:
                ts = datetime.strptime(r["d"][:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH).astimezone(timezone.utc)
                day = None
            oi = int(Decimal(str(r["p"]))) if r.get("p") not in (None, "") else None
            out.append(_check(IBar(symbol, ts, _num(r["o"], "open"), _num(r["h"], "high"), _num(r["l"], "low"),
                                   _num(r["c"], "close"), int(Decimal(str(r.get("v") or 0))), oi, day)))
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(f"{symbol}: Sina row format changed: {e}") from e
    if [b.ts for b in out] != sorted({b.ts for b in out}):
        raise SourceError(f"{symbol}: rows out of order or duplicated")
    return out


def cn_bars(symbol: str, period: str = "60m", client: PoliteClient | None = None) -> list[IBar]:
    """symbol in Sina form ('AU0', 'AU2702'); period '60m' (about the last 1000 hours) or 'day'."""
    client = client or PoliteClient()
    if period == "60m":
        body = client.get(SINA + "InnerFuturesNewService.getFewMinLine", {"symbol": symbol, "type": 60}, HEAD_SINA)
    elif period == "day":
        body = client.get(SINA + "InnerFuturesNewService.getDailyKLine", {"symbol": symbol}, HEAD_SINA)
    else:
        raise ValueError("period must be '60m' or 'day'")
    bars = parse_sina_rows(_jsonp(body), symbol, period == "day")
    # Sina has returned a bar dated after the real clock (CU0 60m labeled a future midnight).
    bars = [b for b in bars if b.ts <= datetime.now(timezone.utc)]
    if not bars:
        raise SourceError(f"{symbol}: 0 bars (not listed, wrong code, or only a future bar)")
    return bars


def contract_months(today: date, ahead: int = 12) -> list[str]:
    """YYMM for this month and the next ``ahead`` months: candidate contracts to look for."""
    out, y, m = [], today.year, today.month
    for _ in range(ahead + 1):
        out.append(f"{y % 100:02d}{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def open_interest(product: str, today: date, client: PoliteClient | None = None) -> dict[str, int]:
    """Latest daily open interest of each listed contract of a product, e.g. {'2702': 210345, ...}.
    Contracts with no data are skipped (not listed); a source failure is raised, never hidden."""
    client = client or PoliteClient()
    out = {}
    for yymm in contract_months(today):
        try:
            bars = cn_bars(sina_symbol(product, yymm), "day", client)
        except SourceError as e:
            if "0 bars" in str(e):
                continue
            raise
        last = bars[-1]
        if last.oi is not None and (today - last.trading_day).days <= 7:
            out[yymm] = last.oi
    return out


# ---- COMEX (Yahoo, Sina backup) -----------------------------------------------------------

def comex_contract_ticker(symbol: str, products) -> str:
    """Translate a local product + YYMM into a Yahoo CME delivery-month ticker."""
    match = re.fullmatch(r"([A-Z]+)([0-9]{2})(0[1-9]|1[0-2])", symbol)
    if not match or match[1] not in products:
        raise SourceError(f"{symbol}: expected configured COMEX product and delivery month")
    product, year, month = match.groups()
    letter = "FGHJKMNQUVXZ"[int(month) - 1]
    return f"{product}{letter}{year}.CMX"


def parse_yahoo(payload, symbol: str, step: timedelta) -> list[IBar]:
    try:
        res = payload["chart"]["result"][0]
        meta = res.get("meta") or {}
        if not isinstance(meta, dict):
            raise SourceError("invalid Yahoo metadata")
        if (symbol.endswith(".CMX") or "symbol" in meta) and meta.get("symbol") != symbol:
            raise SourceError(f"{symbol}: response contract identity mismatch")
        if step == timedelta(hours=1) and meta.get("dataGranularity", "1h") not in ("60m", "1h"):
            raise SourceError("unexpected Yahoo interval")
        ts = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
    except (KeyError, TypeError, IndexError) as e:
        err = (payload or {}).get("chart", {}).get("error") if isinstance(payload, dict) else None
        raise SourceError(f"{symbol}: Yahoo format changed or error {err}") from e
    out = []
    for i, t in enumerate(ts):
        vals = [q[k][i] for k in ("open", "high", "low", "close")]
        if any(v is None for v in vals):      # Yahoo pads gaps with nulls: skip, never invent
            continue
        o, h, l, c = (_num(round(v, 6), k) for v, k in zip(vals, ("open", "high", "low", "close")))
        end = datetime.fromtimestamp(t, timezone.utc) + step
        out.append(_check(IBar(symbol, end, o, max(h, o, c), min(l, o, c), c, int(q["volume"][i] or 0))))
    dedup = {b.ts: b for b in out}
    return [dedup[k] for k in sorted(dedup)]


def comex_bars(symbol: str, period: str = "60m", client: PoliteClient | None = None) -> list[IBar]:
    """symbol: 'GC=F', 'SI=F', 'MGC=F'. period '60m' (last 60 days) or 'day' (10 years)."""
    client = client or PoliteClient()
    if period == "60m":
        params, step = {"interval": "60m", "range": "60d"}, timedelta(hours=1)
    elif period == "day":
        params, step = {"interval": "1d", "range": "10y"}, timedelta(days=1)
    else:
        raise ValueError("period must be '60m' or 'day'")
    bars = parse_yahoo(client.get_json(YAHOO + symbol, params), symbol, step)
    if not bars:
        raise SourceError(f"{symbol}: 0 bars from Yahoo")
    return bars


def parse_sina_global_hourly(body: bytes, ticker: str) -> list[IBar]:
    """Sina global minute rows. ``d`` is the bar END in Beijing; volume is reported and often 0."""
    out = []
    try:
        for r in _jsonp(body):
            ts = datetime.strptime(str(r["d"])[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH).astimezone(timezone.utc)
            if ts.minute or ts.second or ts.microsecond:
                raise SourceError(f"{ticker}: Sina bar {r['d']} is not an exact hour")
            out.append(_check(IBar(ticker, ts, _num(r["o"], "open"), _num(r["h"], "high"), _num(r["l"], "low"),
                                   _num(r["c"], "close"), int(Decimal(str(r["v"]))))))
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(f"{ticker}: Sina global hourly format changed: {e}") from e
    if [b.ts for b in out] != sorted({b.ts for b in out}):
        raise SourceError(f"{ticker}: rows out of order or duplicated")
    if not out:
        raise SourceError(f"{ticker}: 0 hourly bars from Sina")
    return out


def comex_hourly_sina(ticker: str, client: PoliteClient | None = None,
                      now: datetime | None = None) -> list[IBar]:
    """Free hourly bars for the GC and SI continuous quotes. No key and no paid request.

    ``MGC=F`` and ``SIL=F`` are the same Sina series as ``GC=F`` and ``SI=F``. The returned
    bars keep the requested ticker so the router can label them. Volume is stored as Sina
    reports it, which is 0; nothing is invented. The newest bar is often still forming
    (its end is in the future) and is dropped when ``now`` is passed. Delivery months are refused.
    """
    product = COMEX_FREE_HOURLY.get(ticker)
    if product is None:
        raise SourceError(f"{ticker}: no free COMEX hourly series")
    client = client or PoliteClient(retries=0)
    body = client.get(SINA_GLOBAL_MIN, {"symbol": product, "type": 60}, HEAD_SINA)
    bars = parse_sina_global_hourly(body, ticker)
    if now is not None:
        bars = [b for b in bars if b.ts <= now]
    if not bars:
        raise SourceError(f"{ticker}: 0 closed hourly bars from Sina")
    return bars


def comex_daily_sina(product: str, client: PoliteClient | None = None) -> list[IBar]:
    """Backup daily bars from Sina global futures (fields date/open/high/low/close/volume)."""
    client = client or PoliteClient()
    body = client.get(SINA + "GlobalFuturesService.getGlobalFuturesDailyKLine", {"symbol": product}, HEAD_SINA)
    out = []
    try:
        for r in _jsonp(body):
            day = date.fromisoformat(r["date"][:10])
            ts = datetime(day.year, day.month, day.day, 17, 0, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
            out.append(_check(IBar(product, ts, _num(r["open"], "open"), _num(r["high"], "high"),
                                   _num(r["low"], "low"), _num(r["close"], "close"),
                                   int(Decimal(str(r.get("volume") or 0))), None, day)))
    except (KeyError, TypeError, ValueError) as e:
        raise SourceError(f"{product}: Sina global row format changed: {e}") from e
    return out


# ---- trading day and 4-hour bars ------------------------------------------------------------

def cn_trading_day(ts_utc: datetime, is_trading_day) -> date:
    """China futures: a night-session bar (ends 20:00-04:00 Beijing) belongs to the next trading day."""
    local = ts_utc.astimezone(SH)
    base = local.date()
    if local.hour < 4 or (local.hour == 4 and local.minute == 0):
        base -= timedelta(days=1)
    elif local.hour < 20:
        return base
    nxt = base + timedelta(days=1)
    while not is_trading_day(nxt):
        nxt += timedelta(days=1)
    return nxt


def with_trading_day(bars: Iterable[IBar], is_trading_day) -> list[IBar]:
    return [b if b.trading_day else replace(b, trading_day=cn_trading_day(b.ts, is_trading_day)) for b in bars]


def _merge(group: list[IBar]) -> IBar:
    return IBar(group[0].symbol, group[-1].ts, group[0].open, max(b.high for b in group),
                min(b.low for b in group), group[-1].close, sum(b.volume for b in group),
                group[-1].oi, group[-1].trading_day, sum(b.n for b in group))


def cn_4h(bars: list[IBar]) -> list[IBar]:
    """China futures 4-hour bars: groups of up to 4 hourly bars inside one trading day, never
    mixing the night session with the day session. Only complete groups and the last group of a
    finished session are emitted by the caller's choice: here every group is emitted, and the
    caller drops the newest one while its session is still running (see ``closed_only``)."""
    out, group, key = [], [], None
    for b in bars:
        night = b.ts.astimezone(SH).hour >= 20 or b.ts.astimezone(SH).hour < 4
        k = (b.trading_day, night)
        if group and (k != key or len(group) == 4):
            out.append(_merge(group))
            group = []
        group.append(b)
        key = k
    if group:
        out.append(_merge(group))
    return out


def comex_4h(bars: list[IBar]) -> list[IBar]:
    """COMEX 4-hour bars on UTC 00/04/08/12/16/20 boundaries (bar end = last hour's end)."""
    out, group, key = [], [], None
    for b in bars:
        start = b.ts - timedelta(hours=1)
        k = (start.date(), start.hour // 4)
        if group and k != key:
            out.append(_merge(group))
            group = []
        group.append(b)
        key = k
    if group:
        out.append(_merge(group))
    return out


def closed_only(bars4: list[IBar], now: datetime, wait: timedelta = timedelta(minutes=70)) -> list[IBar]:
    """Drop the newest 4-hour bar while more hourly bars may still join it: it is final once it has
    4 hourly bars, or once no new hourly bar has arrived for ``wait`` after its end (session ended)."""
    if bars4 and bars4[-1].n < 4 and now < bars4[-1].ts + wait:
        return bars4[:-1]
    return bars4


# ---- server probe ----------------------------------------------------------------------------

def probe() -> int:
    """Fetch one series from every source and print a short report. Run on the server."""
    c = PoliteClient()
    checks = [
        ("新浪 黄金主连 1小时", lambda: cn_bars("AU0", "60m", c)),
        ("新浪 黄金主连 日线", lambda: cn_bars("AU0", "day", c)),
        ("新浪 白银主连 1小时", lambda: cn_bars("AG0", "60m", c)),
        ("新浪 铜主连 1小时", lambda: cn_bars("CU0", "60m", c)),
        ("新浪 沪深300股指主连 1小时", lambda: cn_bars("IF0", "60m", c)),
        ("Yahoo COMEX 黄金 1小时", lambda: comex_bars("GC=F", "60m", c)),
        ("Yahoo COMEX 白银 1小时", lambda: comex_bars("SI=F", "60m", c)),
        ("新浪 COMEX 黄金 1小时(备用)", lambda: comex_hourly_sina("GC=F", c)),
        ("新浪 COMEX 白银 1小时(备用)", lambda: comex_hourly_sina("SI=F", c)),
        ("新浪 COMEX 黄金 日线(备用)", lambda: comex_daily_sina("GC", c)),
    ]
    bad = 0
    for name, fn in checks:
        try:
            bars = fn()
            last = bars[-1]
            print(f"OK   {name}: {len(bars)} 根，最新 {last.ts.isoformat()} 收 {last.close} 持仓 {last.oi}")
        except Exception as e:  # report everything, keep going
            bad += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
    try:
        oi = open_interest("au", datetime.now(SH).date(), c)
        print(f"OK   黄金各合约持仓量: {oi}")
    except Exception as e:
        bad += 1
        print(f"FAIL 黄金各合约持仓量: {e}")
    print(f"FUTURES_SOURCES_OK={len(checks) + 1 - bad}/{len(checks) + 1}")
    return 1 if bad else 0


if __name__ == "__main__":
    import sys
    if "--probe" in sys.argv:
        raise SystemExit(probe())
    print("usage: python -m fanren.data.futures --probe")
