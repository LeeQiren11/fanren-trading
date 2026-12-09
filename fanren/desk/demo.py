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
    _demo_futures(s)
    return s


def _demo_futures(s: Store) -> None:
    """Futures panels: a paper position, shadow books, the decision log, main contracts."""
    from datetime import timedelta as td
    from ..data.futures import IBar
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    D = Decimal
    for mid, a, b, pa, pb in (("futures_cn", "au.c", "ag.c", 612.4, 7480.0), ("comex", "MGC.c", "SIL.c", 2655.0, 31.2)):
        for sym, px in ((a, pa), (b, pb)):
            s.upsert_ibars(mid, [IBar(sym, now, D(str(px)), D(str(px)), D(str(px)), D(str(px)), 1)], "1h", "demo")
    s.put("roll:futures_cn:au", {"main": "2702"})
    s.put("roll:futures_cn:ag", {"main": "2702"})
    s.put("roll:futures_cn:cu", {"main": "2701"})
    s.put("roll:futures_cn:IF", {"main": "2612"})
    s.upsert_ibars("futures_cn", [IBar("au2702", now, D("612.4"), D("612.4"), D("612.4"), D("612.4"), 1)], "1h", "demo")
    from ..markets import load_market as lm
    fcn = lm("futures_cn")
    au = fcn.instrument("au2702", "au")
    s.record_fill("futures_cn", Fill(au, "buy", 3, D("609.80"), Fees(commission=D("30"))), "paper", "desk", ts=now - td(hours=5))
    s.put("pos:futures_cn:paper:desk:au2702", {"symbol": "au2702", "mode": "paper", "tag": "desk", "side": 1,
          "stop": "606.20", "take": None, "setup": "donchian@4h", "team": "4H 团队",
          "opened": (now - td(hours=5)).isoformat(), "checked": now.isoformat(), "entry": "609.80"})
    s.put("equity_now:futures_cn", {"equity": "3007710", "margin": "183720", "positions": {"au2702": 3}})
    s.put("cycle:futures_cn", {"hour": now.isoformat(), "status": "ok", "detail": "演示", "at": (now + td(minutes=3)).isoformat()})
    s.put("cycle:comex", {"hour": now.isoformat(), "status": "ok", "detail": "演示", "at": (now + td(minutes=3)).isoformat()})
    for tag, px0, px1 in (("vegas@4h", "605.0", "611.2"), ("rsi_range@1h", "613.0", "610.4"), ("supertrend_chop@1h", "608.0", "606.9")):
        s.record_fill("futures_cn", Fill(au, "buy", 2, D(px0), Fees(commission=D("20"))), "shadow", tag, ts=now - td(hours=30))
        s.record_fill("futures_cn", Fill(au, "sell", 2, D(px1), Fees(commission=D("20"))), "shadow", tag, ts=now - td(hours=10))
    rows = [(5, "4H 团队", "donchian@4h", "au2702", 1, "开仓 3 手 @ 609.80", "paper", "AI 复核未接入，按规则放行"),
            (6, "4H 团队", "donchian@4h", "au2702", 1, "进场信号", "paper", ""),
            (9, "1H 团队", "rsi_range@1h", "ag2702", -1, "风控拒绝", "paper", "打到止损会亏 0.52%，超过 0.4%"),
            (12, "1H 团队", "vegas@1h", "cu2701", 1, "跳过", "shadow", "一手的止损亏损超过权益的 0.3%"),
            (20, "4H 团队", "supertrend_chop@4h", "IF2612", -1, "进场信号", "shadow", "影子观察")]
    for h, team, setup, sym, side, act, mode, why in rows:
        s.log_decision(now - td(hours=h), "futures_cn", team, setup, sym, side, act, mode, why)
