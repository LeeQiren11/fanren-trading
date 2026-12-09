"""Tencent daily K-line for Shanghai/Shenzhen (no key). Primary A-share bar source.

Ported from simonlin1212/a-stock-data §1.2 ``tencent_kline`` (Apache-2.0), see NOTICE, daily/weekly/
monthly part only. Facts kept from their field testing:
- three entry hosts share one backend but are rate-limited separately (about 600 calls each);
  an empty or broken answer cools that host down for 120 s and the next one is tried;
- at most ~640 bars per request, so long ranges are fetched in windows;
- Tencent "qfq" is the subtractive kind (dividends subtracted), which turns early prices of high
  dividend stocks negative: for backtests take raw prices (adjust="") and apply ratio factors;
  any price <= 0 is refused;
- volume is in shares for STAR (688/689) and in lots of 100 for everything else (convertible bonds:
  lots of 10 bonds) -> we convert to shares/bonds here;
- no turnover amount in this endpoint; Beijing exchange is not supported (use the TDX daily package).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from .cn_symbols import full_symbol, kind_of
from .http import PoliteClient, SourceError

HOSTS = ["https://web.ifzq.gtimg.cn", "https://proxy.finance.qq.com/ifzqgtimg", "https://ifzq.gtimg.cn"]
PATH = "/appstock/app/fqkline/get"
COOLDOWN = 120.0
SPAN_DAYS = {"day": 700, "week": 3650, "month": 18250}
_down_until: dict[str, float] = {}


@dataclass(frozen=True)
class DailyBar:
    symbol: str
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int          # shares (bonds for convertible bonds)
    adjust: str


def _num(v, what: str) -> Decimal:
    if isinstance(v, bool) or v is None:
        raise SourceError(f"bad {what}: {v!r}")
    try:
        x = Decimal(str(v))
    except Exception as e:
        raise SourceError(f"bad {what}: {v!r}") from e
    if not x.is_finite():
        raise SourceError(f"bad {what}: {v!r}")
    return x


def volume_unit(symbol: str) -> int:
    d = symbol[2:]
    if symbol.startswith("sh") and d.startswith(("688", "689")):
        return 1
    if kind_of(symbol) == "cbond":
        return 10
    return 100


def _call(client: PoliteClient, param: str):
    errors = []
    for host in HOSTS:
        if _down_until.get(host, 0) > time.time():
            continue
        try:
            payload = client.get_json(host + PATH, {"param": param}, headers={"Referer": "https://gu.qq.com/"})
        except SourceError as e:
            errors.append(f"{host}: {e}")
            _down_until[host] = time.time() + COOLDOWN
            continue
        if isinstance(payload, dict) and payload.get("msg") == "param error":
            raise ValueError(f"Tencent K-line parameter error: {param}")
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and payload["data"]:
            return payload["data"]
        errors.append(f"{host}: empty")
        _down_until[host] = time.time() + COOLDOWN
    raise SourceError("all Tencent K-line hosts unavailable: " + "; ".join(errors))


def parse_rows(data: dict, symbol: str, period: str, adjust: str, lo: str = "", hi: str = "") -> list[DailyBar]:
    node = data.get(symbol)
    key = adjust + period
    if not isinstance(node, dict) or not isinstance(node.get(key, node.get(period)), list):
        raise SourceError(f"{symbol}: no {key}/{period} list in answer (format changed?)")
    items = node.get(key, node.get(period))
    if key != period and key in node and not items and node.get(period):
        raise SourceError(f"{symbol}: {key} empty while raw {period} has data; refusing raw as adjusted")
    unit = volume_unit(symbol)
    out = []
    try:
        for it in items:
            day = date.fromisoformat(str(it[0])[:10])
            if lo and not lo <= day.isoformat() <= hi:
                raise SourceError(f"{symbol}: asked {lo}~{hi}, got {day}")
            bar = DailyBar(symbol, day, _num(it[1], "open"), _num(it[3], "high"), _num(it[4], "low"),
                           _num(it[2], "close"), int(_num(it[5], "volume") * unit), adjust or "none")
            if min(bar.open, bar.high, bar.low, bar.close) <= 0:
                raise SourceError(f"{symbol}: price <= 0 on {day} (subtractive qfq); use adjust=''")
            out.append(bar)
    except (ValueError, TypeError, IndexError) as e:
        raise SourceError(f"{symbol}: row format changed: {e}") from e
    return out


def daily_bars(code: str, start: date, end: date | None = None, adjust: str = "",
               period: str = "day", client: PoliteClient | None = None) -> list[DailyBar]:
    """Bars from start to end inclusive. adjust: '' (raw, default for backtests) / 'qfq' / 'hfq'."""
    if adjust not in ("", "qfq", "hfq"):
        raise ValueError("adjust must be '', 'qfq' or 'hfq'")
    symbol = full_symbol(code)
    if symbol.startswith("bj"):
        raise ValueError("Tencent K-line does not serve the Beijing exchange")
    end = end or date.today()
    if start > end:
        raise ValueError("start after end")
    client = client or PoliteClient(min_interval=0.3, jitter=0.3)
    by_day: dict[date, DailyBar] = {}
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=SPAN_DAYS[period] - 1), end)
        lo, hi = cur.isoformat(), stop.isoformat()
        data = _call(client, f"{symbol},{period},{lo},{hi},640,{adjust}")
        for b in parse_rows(data, symbol, period, adjust, lo, hi):
            if b.day in by_day:
                raise SourceError(f"{symbol}: duplicate day {b.day}")
            by_day[b.day] = b
        cur = stop + timedelta(days=1)
    if not by_day:
        raise SourceError(f"{symbol}: 0 bars in {start}~{end} (not listed / suspended / wrong code)")
    return [by_day[k] for k in sorted(by_day)]
