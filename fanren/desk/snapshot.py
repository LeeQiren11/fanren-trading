"""Read model for the trading desk: one JSON snapshot built from the store. Read only."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal

from ..ai import thesis as ledger
from ..markets import DESKS, load_market
from ..research.book import Book
from ..store import Store
from . import ai_view

TITLE = "凡人修仙交易系统"


def _equity_rows(store: Store, market: str, n: int = 60) -> list[tuple[str, float]]:
    rows = store.db.execute("SELECT day, equity FROM equity WHERE market=? ORDER BY day DESC LIMIT ?",
                            (market, n)).fetchall()
    return [(d, float(Decimal(e))) for d, e in reversed(rows)]


def _jobs(store: Store, prefix: str, day: str) -> list[dict]:
    rows = store.db.execute("SELECT job, status, detail FROM job_runs WHERE job LIKE ? AND run_day=? ORDER BY job",
                            (prefix + ".%", day)).fetchall()
    return [{"job": j.split(".", 1)[1], "status": s, "detail": (dt or "")[:200]} for j, s, dt in rows]


def _futures(store: Store, mid: str) -> dict:
    """Futures-only panels: paper positions and margin, main contracts, last hourly cycle, the
    decision log, and each setup's shadow record (P&L of its own shadow account)."""
    import json
    eq_now = store.get(f"equity_now:{mid}") or {}
    metas = [json.loads(v) for (v,) in store.db.execute("SELECT v FROM kv WHERE k LIKE ?", (f"pos:{mid}:%",))]
    rolls = {k.split(":")[-1]: json.loads(v).get("main")
             for k, v in store.db.execute("SELECT k, v FROM kv WHERE k LIKE ?", (f"roll:{mid}:%",))}
    cyc = store.get(f"cycle:{mid}") or {}
    dec = store.db.execute("SELECT ts, team, setup, symbol, side, action, mode, reason FROM decisions "
                           "WHERE market=? ORDER BY id DESC LIMIT 15", (mid,)).fetchall()
    from ..trading.futures_desk import Feed, FuturesDesk
    desk = FuturesDesk(store, mid, Feed(lambda p: [], lambda s: []))
    board = []
    for (tag,) in store.db.execute("SELECT DISTINCT tag FROM fills WHERE market=? AND mode='shadow'", (mid,)).fetchall():
        acct = desk.account("shadow", tag)
        prices = {}
        for sym in acct.positions:
            last = store.load_ibars(mid, sym, "1h", limit=1)
            if last:
                prices[sym] = last[-1].close
        n = store.db.execute("SELECT count(*) FROM fills WHERE market=? AND mode='shadow' AND tag=?", (mid, tag)).fetchone()[0]
        pnl = float(acct.equity(prices) / desk.capital - 1)
        board.append({"tag": tag, "fills": n, "pnl": pnl, "open": len(acct.positions)})
    ratio = None
    pair = ("au.c", "ag.c", 1000) if mid == "futures_cn" else ("MGC.c", "SIL.c", 1)
    a = store.load_ibars(mid, pair[0], "1h", limit=1)
    b = store.load_ibars(mid, pair[1], "1h", limit=1)
    if a and b and b[-1].close:
        ratio = round(float(a[-1].close) * pair[2] / float(b[-1].close), 2)
    return {
        "equity_now": eq_now.get("equity"), "margin": eq_now.get("margin"),
        "positions": [m for m in metas if m.get("mode") == "paper"],
        "shadow_positions": len([m for m in metas if m.get("mode") == "shadow"]),
        "mains": rolls, "cycle": {k: cyc.get(k) for k in ("at", "status", "detail")},
        "orders": store.get(f"pending:{mid}", []),
        "net_positions": eq_now.get("positions", {}),
        "pending": len(store.get(f"pending:{mid}", [])),
        "decisions": [dict(zip(("ts", "team", "setup", "symbol", "side", "action", "mode", "reason"), r)) for r in dec],
        "shadow_board": sorted(board, key=lambda x: -x["pnl"])[:10],
        "gold_silver": ratio,
        "theses": ledger.board(store, mid),
        "thesis_score": ledger.scorecard(store, mid),
    }


def build(store: Store, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    from .queries import market_health
    health = market_health(store, now)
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
                "health": health[mid],
                "feed_health": store.get(f"feed_health:{mid}"),
                "protection_gaps": store.get(f"protection_gaps:{mid}"),
                "curve": eq,
                "jobs": _jobs(store, mid, local.date().isoformat()),
                "preflight": None if pre is None else {"ok": pre[0] == "ok", "detail": pre[1]},
                "fills": [dict(zip(("ts", "symbol", "side", "qty", "price", "mode", "tag"), r)) for r in fills],
                "leaderboard": book.leaderboard(mid)[:8],
                "budget_left": book.budget_left(mid, local.date()),
                "futures": _futures(store, mid) if mid in ("futures_cn", "comex") else None,
            })
        desks.append({"name": desk, "markets": markets,
                      "open": any(m["open"] for m in markets)})
    return {
        "title": TITLE, "generated": now.isoformat(timespec="seconds"),
        "mode": "模拟盘", "desks": desks,
        "totals": [{"currency": c, "equity": n, "change": n / pv - 1 if pv else None}
                   for c, (n, pv) in sorted(totals.items())],
        "ai": ai_view.build(store, now),
    }


def to_json(snap: dict) -> bytes:
    return json.dumps(snap, ensure_ascii=False, default=str).encode()
