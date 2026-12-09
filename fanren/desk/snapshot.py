"""Read model for the trading desk: one JSON snapshot built from the store. Read only."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

from ..markets import DESKS, load_market
from ..research.book import Book
from ..store import Store

TITLE = "凡人修仙交易系统"


def _equity_rows(store: Store, market: str, n: int = 60) -> list[tuple[str, float]]:
    rows = store.db.execute("SELECT day, equity FROM equity WHERE market=? ORDER BY day DESC LIMIT ?",
                            (market, n)).fetchall()
    return [(d, float(Decimal(e))) for d, e in reversed(rows)]


def _jobs(store: Store, prefix: str, day: str) -> list[dict]:
    rows = store.db.execute("SELECT job, status, detail FROM job_runs WHERE job LIKE ? AND run_day=? ORDER BY job",
                            (prefix + ".%", day)).fetchall()
    return [{"job": j.split(".", 1)[1], "status": s, "detail": (dt or "")[:200]} for j, s, dt in rows]


def build(store: Store, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    book = Book(store)
    desks = []
    totals: dict[str, list[float]] = {}   # currency -> [now, prev]; never add CNY to USD
    for desk, mids in DESKS.items():
        markets = []
        for mid in mids:
            p = load_market(mid)
            local = now.astimezone(p.tz)
            eq = _equity_rows(store, mid)
            last = eq[-1][1] if eq else None
            prev = eq[-2][1] if len(eq) > 1 else None
            if last is not None:
                t = totals.setdefault(p.currency, [0.0, 0.0])
                t[0] += last
                t[1] += prev if prev is not None else last
            fills = store.db.execute(
                "SELECT ts, symbol, side, qty, price, mode, tag FROM fills WHERE market=? ORDER BY id DESC LIMIT 8",
                (mid,)).fetchall()
            pre = store.db.execute("SELECT status, detail FROM job_runs WHERE job=? ORDER BY run_day DESC LIMIT 1",
                                   (f"{mid}.preflight",)).fetchone()
            markets.append({
                "id": mid, "name": p.name, "currency": p.currency,
                "open": p.is_open(now), "trading_day": p.is_trading_day(local.date()),
                "local_time": local.strftime("%m-%d %H:%M"), "tz": p.cfg["timezone"],
                "equity": last, "day_change": None if last is None or prev is None else last / prev - 1,
                "curve": eq,
                "jobs": _jobs(store, mid, local.date().isoformat()),
                "preflight": None if pre is None else {"ok": pre[0] == "ok", "detail": pre[1]},
                "fills": [dict(zip(("ts", "symbol", "side", "qty", "price", "mode", "tag"), r)) for r in fills],
                "leaderboard": book.leaderboard(mid)[:8],
                "budget_left": book.budget_left(mid, local.date()),
            })
        desks.append({"name": desk, "markets": markets,
                      "open": any(m["open"] for m in markets)})
    return {
        "title": TITLE, "generated": now.isoformat(timespec="seconds"),
        "mode": "模拟盘", "desks": desks,
        "totals": [{"currency": c, "equity": n, "change": n / pv - 1 if pv else None}
                   for c, (n, pv) in sorted(totals.items())],
    }


def to_json(snap: dict) -> bytes:
    return json.dumps(snap, ensure_ascii=False, default=str).encode()
