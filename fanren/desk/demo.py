"""Demo data for screenshots and for checking the page before real data exists. Clearly fake."""
from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ..core.matcher import Fill
from ..markets import load_market
from ..markets.base import Fees, Instrument
from ..research.book import Book
from ..research.gates import Gate
from ..store import Store

START = {"cn_a": 1_000_000, "hk": 1_000_000, "us": 150_000, "futures_cn": 1_000_000, "comex": 150_000}


def demo_store(today: date | None = None) -> Store:
    s = Store()
    rng = random.Random(42)
    today = today or datetime.now(timezone.utc).date()
    for mid, cap in START.items():
        eq = float(cap)
        day = today - timedelta(days=90)
        while day <= today:
            if day.weekday() < 5:
                eq *= 1 + rng.gauss(0.0006, 0.006)
                s.record_equity(mid, day, Decimal(str(round(eq, 2))))
            day += timedelta(days=1)
    examples = [("cn_a", "sh600519", "buy", 100, "1502.30", "trend"), ("cn_a", "sz300750", "sell", 200, "268.10", "rotation"),
                ("hk", "00700", "buy", 200, "418.40", "tech"), ("us", "NVDA", "buy", 30, "182.55", "momentum"),
                ("futures_cn", "au2702", "sell", 1, "612.80", "range"), ("comex", "MGCG7", "buy", 2, "2655.1", "trend")]
    for mid, sym, side, qty, px, tag in examples:
        s.record_fill(mid, Fill(Instrument(sym, mid), side, qty, Decimal(px), Fees(commission=Decimal("5"))),
                      "paper", tag)
    book = Book(s)
    for mid in START:
        for k, (name, ok) in enumerate([("trend_ma60", 3), ("vegas_tunnel", 8), ("macd_triple_div", 5)]):
            gates = [Gate(f"G{i}", "", "", "", i <= ok) for i in range(1, 9)]
            book.record(mid, name, {"n": k}, gates, "demo", today)
    p = {m: load_market(m) for m in START}
    for mid, plugin in p.items():
        local = datetime.now(timezone.utc).astimezone(plugin.tz).date().isoformat()
        for job, st in (("preflight", "ok"), ("open_buy", "ok"), ("intraday_exit", "running"), ("evening_scan", "missed")):
            s.db.execute("INSERT OR IGNORE INTO job_runs(job,run_day,status,detail) VALUES(?,?,?,?)",
                         (f"{mid}.{job}", local, st, "演示数据"))
    return s
