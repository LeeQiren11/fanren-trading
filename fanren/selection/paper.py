"""The selection portfolio's own simulated book (方案第 9 节“单独记账”).

Kept apart from the trading desks so the stock-picking result can be judged on its own: one net asset
value per market, trades at the day's close with the market's one-way cost, holdings valued with
adjusted prices (dividends and splits included), a delisted holding valued at its delisting price.
Nothing here places an order anywhere.
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from . import pit
from .portfolio import Plan

HISTORY = 2500


def key(market: str) -> str:
    return f"selection:paper:{market}"


def state(store, market: str, capital: float) -> dict:
    return store.get(key(market)) or {"cash": capital, "holdings": {}, "nav": [], "day": None, "start": capital}


def _value(store, market: str, sym: str, h: dict, day: date) -> tuple[float, bool]:
    """(value today, still held). A holding without a price today keeps its last value (suspended)."""
    row = pit.listing(store, market, sym)
    if row and row["delisted"] and date.fromisoformat(row["delisted"]) <= day:
        if row["delist_price"] is None:
            return h["value"], False
        return h["shares"] * float(row["delist_price"]), False
    p = pit.price_on(store, market, sym, day)
    if p is None:
        return h["value"], True
    return h["value"] * p.adj / h["adj"], True


def mark(store, market: str, day: date, capital: float) -> dict:
    st = state(store, market, capital)
    if st["day"] and st["day"] >= day.isoformat():
        return st
    for sym in list(st["holdings"]):
        h = st["holdings"][sym]
        v, held = _value(store, market, sym, h, day)
        if not held:
            st["cash"] += v
            del st["holdings"][sym]
            continue
        p = pit.price_on(store, market, sym, day)
        h["value"] = v
        if p is not None:
            h["adj"] = p.adj
            h["close"] = p.close
    nav = st["cash"] + sum(h["value"] for h in st["holdings"].values())
    st["nav"] = (st["nav"] + [[day.isoformat(), round(nav, 2)]])[-HISTORY:]
    st["day"] = day.isoformat()
    store.put(key(market), st)
    return st


def nav(st: dict) -> float:
    return st["cash"] + sum(h["value"] for h in st["holdings"].values())


def shares(st: dict) -> dict[str, int]:
    return {s: int(h["shares"]) for s, h in st["holdings"].items()}


def entries(st: dict) -> dict[str, float]:
    return {s: float(h["entry"]) for s, h in st["holdings"].items()}


def apply(store, market: str, plan: Plan, cost_bps: float, capital: float) -> dict:
    """Fill the plan's trades at today's close (only names with a price today; a suspended name waits).
    Sells go first so their cash pays for the buys."""
    order_trades(plan)
    st = state(store, market, capital)
    cost = cost_bps / 1e4
    done = []
    for t in plan.trades:
        p = pit.price_on(store, market, t["symbol"], plan.day)
        if p is None or p.suspended:
            continue
        h = st["holdings"].get(t["symbol"])
        amount = t["qty"] * p.close
        if t["side"] == "buy":
            if amount * (1 + cost) > st["cash"] + 1e-6:
                continue
            st["cash"] -= amount * (1 + cost)
            if h:
                h["entry"] = (h["entry"] * h["shares"] + amount) / (h["shares"] + t["qty"])
                h["shares"] += t["qty"]
                h["value"] += amount
            else:
                st["holdings"][t["symbol"]] = {"shares": t["qty"], "value": amount, "adj": p.adj, "close": p.close,
                                               "entry": p.close}
        else:
            if not h:
                continue
            q = min(t["qty"], h["shares"])
            part = h["value"] * q / h["shares"]
            st["cash"] += part * (1 - cost)
            h["shares"] -= q
            h["value"] -= part
            if h["shares"] <= 0:
                del st["holdings"][t["symbol"]]
        done.append(t)
    store.put(key(market), st)
    return {"done": len(done), "skipped": len(plan.trades) - len(done)}


def order_trades(plan: Plan) -> Plan:
    plan.trades.sort(key=lambda t: (t["side"] != "sell", t["symbol"]))
    return plan


def drawdown(st: dict) -> Optional[float]:
    vals = [v for _, v in st.get("nav", [])]
    if not vals:
        return None
    peak = max(vals)
    return vals[-1] / peak - 1 if peak else None
