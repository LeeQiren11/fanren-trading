"""One matching engine for backtest, shadow and paper trading (handbook: core modules).

Two entry points share the same rules:
- ``match_bar``  : daily/intraday bar, used by backtests and by the self-built A-share paper desk.
- ``match_quote``: a live quote snapshot, used by the paper desk during the session.

What makes A-share results honest (the most common backtest mistake):
- a buy is refused when the bar is locked at the upper limit (all trades at the limit price),
  a sell is refused when locked at the lower limit;
- suspended instruments never trade;
- quantities are rounded to legal lots; fees use the market plugin (minimum commission etc.);
- T+1 sellable quantity is enforced by the ledger, which the caller passes as ``sellable``.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from ..markets.base import Fees, Instrument, MarketPlugin, Side, d, round_price


@dataclass(frozen=True)
class Order:
    inst: Instrument
    side: Side
    qty: int
    limit: Optional[Decimal] = None     # None = market order (fills at open/last plus slippage)
    reduce_only: bool = False           # closes existing exposure only; never blocked by size limits
    tag: str = ""                       # who/why, for the decision log


@dataclass(frozen=True)
class Bar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    prev_close: Decimal
    volume: int = 1
    suspended: bool = False


@dataclass(frozen=True)
class Quote:
    last: Decimal
    prev_close: Decimal
    bid: Optional[Decimal] = None
    ask: Optional[Decimal] = None
    suspended: bool = False


@dataclass(frozen=True)
class Fill:
    inst: Instrument
    side: Side
    qty: int
    price: Decimal
    fees: Fees


@dataclass(frozen=True)
class Reject:
    reason: str


def _slip(plugin: MarketPlugin, side: Side, px: Decimal, inst: Instrument) -> Decimal:
    bps = plugin.slippage_bps() / Decimal(10000)
    raw = px * (1 + bps) if side == "buy" else px * (1 - bps)
    return round_price(raw, inst.tick)


def _clamp(px: Decimal, limits) -> Decimal:
    if limits is None:
        return px
    lo, hi = limits
    return min(max(px, lo), hi)


def _check_qty(plugin: MarketPlugin, order: Order, sellable: int):
    if order.side == "sell" and not plugin.can_short(order.inst):
        if sellable <= 0:
            return Reject("no sellable quantity (T+1 lock or no position)")
        qty = plugin.round_qty(order.inst, min(order.qty, sellable), "sell", held=sellable)
    else:
        qty = plugin.round_qty(order.inst, order.qty, order.side, held=sellable)
    if qty <= 0:
        return Reject("quantity below one legal lot")
    return qty


def match_bar(plugin: MarketPlugin, order: Order, bar: Bar, sellable: int = 0) -> Fill | Reject:
    inst = order.inst
    if bar.suspended or bar.volume <= 0:
        return Reject("suspended")
    q = _check_qty(plugin, order, sellable)
    if isinstance(q, Reject):
        return q
    limits = plugin.price_limits(inst, d(bar.prev_close))
    if limits is not None:
        lo, hi = limits
        if order.side == "buy" and bar.low >= hi:
            return Reject("locked limit-up: cannot buy")
        if order.side == "sell" and bar.high <= lo:
            return Reject("locked limit-down: cannot sell")
    if order.limit is None:
        px = _clamp(_slip(plugin, order.side, d(bar.open), inst), limits)
    elif order.side == "buy":
        if bar.low > order.limit:
            return Reject("limit price not reached")
        px = min(d(bar.open), d(order.limit))
    else:
        if bar.high < order.limit:
            return Reject("limit price not reached")
        px = max(d(bar.open), d(order.limit))
    return Fill(inst, order.side, q, px, plugin.fees(inst, order.side, q, px))


def match_quote(plugin: MarketPlugin, order: Order, quote: Quote, sellable: int = 0) -> Fill | Reject:
    inst = order.inst
    if quote.suspended:
        return Reject("suspended")
    q = _check_qty(plugin, order, sellable)
    if isinstance(q, Reject):
        return q
    limits = plugin.price_limits(inst, d(quote.prev_close))
    ref = d(quote.ask if order.side == "buy" and quote.ask else
            quote.bid if order.side == "sell" and quote.bid else quote.last)
    if limits is not None:
        lo, hi = limits
        # at the limit there is (conservatively) no counterparty for us
        if order.side == "buy" and ref >= hi:
            return Reject("at limit-up: no fill")
        if order.side == "sell" and ref <= lo:
            return Reject("at limit-down: no fill")
    px = _clamp(_slip(plugin, order.side, ref, inst), limits)
    if order.limit is not None:
        if order.side == "buy" and px > order.limit:
            return Reject("price above limit")
        if order.side == "sell" and px < order.limit:
            return Reject("price below limit")
    return Fill(inst, order.side, q, px, plugin.fees(inst, order.side, q, px))
