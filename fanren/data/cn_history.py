"""Manual backfill of older domestic-futures hourly bars. Not started by the runner or by deploy.

Sina's continuous codes (CU0, IF0) only return about the last 1023 hours, which is short of the
400-bar 4-hour research gate. Expired contracts still have older 60-minute history. For each day
the contract with the highest daily open interest is the main; its hourly bars are appended to
the continuous series (cu.c, IF.c). Prices are not adjusted across a roll — the live continuous
series is not adjusted either — and each roll is printed. A bar whose end is still in the future
is dropped. Existing hourly bars are kept (a later source does not overwrite them).

    python -m fanren.data.cn_history --db /path/to/a-copy.db
    python -m fanren.data.cn_history --db /path/to/a-copy.db --product cu --product IF
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone

from ..markets import load_market
from ..store import Store
from ..trading.futures_desk import HOURS_FOR_4H, load_paper
from . import futures as F
from .futures import IBar
from .http import PoliteClient, SourceError


def candidate_months(today: date, back: int = 18, ahead: int = 2) -> list[str]:
    """YYMM from ``back`` months ago through ``ahead`` months ahead, oldest first."""
    y, m = today.year, today.month
    for _ in range(back):
        m -= 1
        if m < 1:
            y, m = y - 1, 12
    out = []
    for _ in range(back + ahead + 1):
        out.append(f"{y % 100:02d}{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def mains_from_daily(bars_by_month: dict[str, list[IBar]]) -> dict[date, str]:
    """Trading day -> YYMM of the contract with the highest open interest that day.

    A tie takes the nearer month. Days with no open interest are omitted.
    """
    ranked: dict[date, list[tuple[int, str]]] = {}
    for yymm, bars in bars_by_month.items():
        for b in bars:
            if b.trading_day is None or b.oi is None:
                continue
            ranked.setdefault(b.trading_day, []).append((b.oi, yymm))
    return {day: min(rows, key=lambda r: (-r[0], r[1]))[1] for day, rows in ranked.items()}


def stitch(hourly: dict[str, list[IBar]], mains: dict[date, str], is_trading_day, now: datetime,
           symbol: str) -> tuple[list[tuple[IBar, str]], list[dict]]:
    """Hourly bars of whichever contract was the main that trading day, oldest first.

    Future bars are dropped. The price is the contract's own price: a roll shows up as a gap
    in the returned ``gaps`` list and is not smoothed.
    """
    chosen: list[tuple[IBar, str]] = []
    for yymm, bars in hourly.items():
        for b in F.with_trading_day([b for b in bars if b.ts <= now], is_trading_day):
            if mains.get(b.trading_day) == yymm:
                chosen.append((b, yymm))
    chosen.sort(key=lambda item: item[0].ts)
    out: list[tuple[IBar, str]] = []
    gaps: list[dict] = []
    prev: tuple[IBar, str] | None = None
    seen: set[datetime] = set()
    for bar, yymm in chosen:
        if bar.ts in seen:
            continue
        seen.add(bar.ts)
        if prev is not None and prev[1] != yymm:
            gaps.append({"from": prev[1], "to": yymm, "at": bar.ts.isoformat(),
                         "prev_close": str(prev[0].close), "next_open": str(bar.open)})
        out.append((F.replace(bar, symbol=symbol), yymm))
        prev = (out[-1][0], yymm)
    return out, gaps


def _fetch_daily(product: str, months: list[str], client: PoliteClient) -> dict[str, list[IBar]]:
    out = {}
    for yymm in months:
        code = F.sina_symbol(product, yymm)
        try:
            out[yymm] = F.cn_bars(code, "day", client)
        except SourceError as exc:
            if "0 bars" in str(exc):
                continue
            raise
    return out


def _fetch_hourly(product: str, months: list[str], client: PoliteClient) -> dict[str, list[IBar]]:
    out = {}
    for yymm in months:
        code = F.sina_symbol(product, yymm)
        try:
            out[yymm] = F.cn_bars(code, "60m", client)
        except SourceError as exc:
            if "0 bars" in str(exc):
                continue
            raise
    return out


def backfill_product(store: Store, product_key: str, sina_product: str, now: datetime,
                     client: PoliteClient, is_trading_day, months_back: int = 18) -> dict:
    series = f"{product_key}.c"
    months = candidate_months(now.astimezone(F.SH).date(), months_back)
    daily = _fetch_daily(sina_product, months, client)
    mains = mains_from_daily(daily)
    used = sorted({yymm for yymm in mains.values()})
    hourly = _fetch_hourly(sina_product, used, client)
    stitched, gaps = stitch(hourly, mains, is_trading_day, now, series)
    with store.tx():
        store.db.execute("DELETE FROM ibars WHERE market='futures_cn' AND symbol=? AND ts>?",
                         (series, now.isoformat()))
    oldest = store.db.execute(
        "SELECT min(ts) FROM ibars WHERE market='futures_cn' AND symbol=? AND period='1h'", (series,)).fetchone()[0]
    by_month: dict[str, list[IBar]] = {}
    for bar, yymm in stitched:
        if oldest is not None and bar.ts.isoformat() >= oldest:
            continue
        by_month.setdefault(yymm, []).append(bar)
    written = 0
    for yymm, group in by_month.items():
        written += store.upsert_ibars("futures_cn", group, "1h", f"sina:{F.sina_symbol(sina_product, yymm)}",
                                      preserve=True)
    hourly_all = F.with_trading_day(store.load_ibars("futures_cn", series, "1h", limit=HOURS_FOR_4H), is_trading_day)
    four = F.closed_only(F.cn_4h(hourly_all), now)
    store.upsert_ibars("futures_cn", four, "4h", "built")
    n4 = store.db.execute(
        "SELECT count(*) FROM ibars WHERE market='futures_cn' AND symbol=? AND period='4h'", (series,)).fetchone()[0]
    return {"symbol": series, "contracts": used, "hourly_added": written, "four_hour": n4,
            "rolls": gaps, "oldest_kept": oldest}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="补国内期货更早的小时线（手动运行，部署时不会自动执行）")
    ap.add_argument("--db", required=True, help="要写入的数据库。不要指向生产库，除非你就是要写那一份")
    ap.add_argument("--product", action="append", default=[], help="paper.toml 里的品种键，例如 cu 或 IF")
    ap.add_argument("--months", type=int, default=18, help="向前看多少个月的合约")
    a = ap.parse_args(argv)
    cfg = load_paper()
    products = a.product or ["cu", "IF"]
    plugin = load_market("futures_cn")
    store = Store(a.db)
    client = PoliteClient()
    now = datetime.now(timezone.utc)
    out = []
    for key in products:
        sina = cfg["futures_cn"]["products"][key]
        out.append(backfill_product(store, key, sina, now, client, plugin.is_trading_day, a.months))
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
