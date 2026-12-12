"""Daily-bar backtest that reuses the live matcher, fees and ledger (handbook: one engine, three modes).

Timeline of one bar i (no look-ahead):
1. at the open: yesterday's exit decision is executed (market sell); then yesterday's entry
   decision is executed as a limit buy at signal close * (1 + chase) - a locked limit-up bar,
   suspension or an open above the limit means no fill and the signal is dropped;
2. during the bar: stop-loss / take-profit on SELLABLE quantity. A-share T+1: a stop hit on the
   buying day cannot be executed and becomes an exit at the next open. A locked limit-down bar
   cannot be sold either;
3. at the close: the strategy's signals for bar i are read and queued for bar i+1.

Longs everywhere; shorts (Entry.side = -1) only where the plugin allows them (futures). Bars may be
daily bars (``.day`` a date) or intraday bars (``.day`` the bar-end datetime): the engine only orders
them. For short trades every rule is mirrored: stop above, take below, a locked limit-up bar cannot be
bought back.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Callable, Optional, Sequence

from ..core.ledger import Account, LedgerError
from ..core.matcher import Bar, Fill, Order, Reject, match_bar
from ..markets.base import Fees, Instrument, MarketPlugin, d, money, round_price


@dataclass(frozen=True)
class Entry:
    stop: Decimal
    take: Optional[Decimal] = None
    side: int = 1          # 1 long, -1 short


@dataclass
class Signals:
    entries: list[Optional[Entry]]
    exits: list[bool]
    warmup: int


StrategyFn = Callable[..., Signals]


@dataclass(frozen=True)
class Costs:
    mult: Decimal = Decimal(1)          # 2 = fees and extra slippage doubled (gate G3 stress)
    chase: Decimal = Decimal("0.02")    # do not pay more than signal close + 2%
    alloc: Decimal = Decimal("0.10")    # notional per position as a share of equity
    capital: Decimal = Decimal(1_000_000)   # futures gates use a large book so one contract is a small step

    pending_bars: int = 2


@dataclass
class Trade:
    entry_day: date
    exit_day: Optional[date]
    entry_px: Decimal
    exit_px: Optional[Decimal]
    qty: int
    pnl: Decimal = Decimal(0)
    reason: str = ""
    side: int = 1
    fees: Decimal = Decimal(0)

    @property
    def ret(self) -> Optional[float]:
        if self.exit_px is None:
            return None
        return float(self.exit_px / self.entry_px - 1) * self.side


@dataclass
class Result:
    equity: list[tuple[date, Decimal]] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)

    @property
    def closed_trades(self) -> int:
        return sum(1 for t in self.trades if t.exit_day is not None)

    def daily_returns(self) -> list[tuple[date, float]]:
        out = []
        for (d0, e0), (d1, e1) in zip(self.equity, self.equity[1:]):
            out.append((d1, float(e1 / e0 - 1) if e0 else 0.0))
        return out

    @property
    def total_return(self) -> float:
        if len(self.equity) < 2 or not self.equity[0][1]:
            return 0.0
        return float(self.equity[-1][1] / self.equity[0][1] - 1)


def _stressed(plugin: MarketPlugin, fill: Fill, mult: Decimal) -> Fill:
    if mult == 1:
        return fill
    extra = plugin.slippage_bps() * (mult - 1) / Decimal(10000)
    px = fill.price * (1 + extra) if fill.side == "buy" else fill.price * (1 - extra)
    px = round_price(px, fill.inst.tick)
    f = plugin.fees(fill.inst, fill.side, fill.qty, px)
    f = Fees(*(money(getattr(f, k) * mult) for k in
               ("commission", "stamp_duty", "transfer_fee", "exchange_fee", "regulatory_fee")))
    return replace(fill, price=px, fees=f)


def _bar(bars, i) -> Bar:
    b = bars[i]
    prev = bars[i - 1].close if i > 0 else b.open
    return Bar(d(b.open), d(b.high), d(b.low), d(b.close), d(prev), volume=int(b.volume),
               suspended=int(b.volume) <= 0)


def run_backtest(plugin: MarketPlugin, inst: Instrument, bars: Sequence, sig: Signals,
                 start: int, end: int, costs: Costs = Costs(),
                 capital: Optional[Decimal] = None) -> Result:
    if not plugin.can_short(inst) and any(e.side != 1 for e in sig.entries if e):
        raise ValueError("short entries are not supported in this market")
    margined = plugin.margin_rate(inst) is not None
    acct = Account(plugin, costs.capital if capital is None else capital)
    res = Result()
    start = max(start, sig.warmup, 1)
    pending_entry: Optional[tuple[Entry, Decimal, int]] = None
    pending_exit = False
    stop: Optional[Decimal] = None
    take: Optional[Decimal] = None
    open_trade: Optional[Trade] = None

    def close_trade(fill: Fill, day, reason: str) -> None:
        nonlocal open_trade, stop, take
        acct.apply(fill)
        if open_trade:
            open_trade.exit_day, open_trade.exit_px, open_trade.reason = day, fill.price, reason
            open_trade.fees += fill.fees.total
            open_trade.pnl = (fill.price - open_trade.entry_px) * fill.qty * inst.multiplier * open_trade.side - open_trade.fees
            open_trade = None
        stop = take = None

    for i in range(start, end):
        b = bars[i]
        mb = _bar(bars, i)
        pos = acct.position(inst)
        held = abs(pos.qty)
        out_side = "sell" if pos.qty > 0 else "buy"

        if held and pending_exit and mb.volume >= held:
            r = match_bar(plugin, Order(inst, out_side, held), mb, sellable=pos.sellable)
            if isinstance(r, Fill):
                close_trade(_stressed(plugin, r, costs.mult), b.day, "exit")
                pending_exit = False

        pos = acct.position(inst)
        if pending_entry and pos.qty == 0:
            entry, sig_close, attempts_left = pending_entry
            pending_entry = (entry, sig_close, attempts_left-1) if attempts_left > 1 else None
            limit = round_price(sig_close * (1 + costs.chase * entry.side), inst.tick)
            eq = acct.equity({inst.symbol: d(b.open)})
            qty = min(mb.volume, int(eq * costs.alloc / (limit * inst.multiplier)))
            r = match_bar(plugin, Order(inst, "buy" if entry.side == 1 else "sell", qty, limit), mb)
            if isinstance(r, Fill):
                f = _stressed(plugin, r, costs.mult)
                ok = margined or f.price * f.qty + f.fees.total <= acct.cash
                if ok:
                    try:
                        acct.apply(f)
                    except LedgerError:
                        ok = False
                if ok:
                    stop, take = entry.stop, entry.take
                    pending_entry = None
                    open_trade = Trade(b.day, None, f.price, None, f.qty, side=entry.side, fees=f.fees.total)
                    res.trades.append(open_trade)

        pos = acct.position(inst)
        if pos.qty and stop is not None:
            long_ = pos.qty > 0
            lim = plugin.price_limits(inst, mb.prev_close)
            locked = lim is not None and ((long_ and mb.high <= lim[0]) or (not long_ and mb.low >= lim[1]))
            hit_stop = mb.low <= stop if long_ else mb.high >= stop
            hit_take = take is not None and (mb.high >= take if long_ else mb.low <= take)
            side = "sell" if long_ else "buy"
            if (hit_stop or hit_take) and (pos.sellable < abs(pos.qty) and not plugin.can_short(inst) or locked or mb.volume < abs(pos.qty)):
                pending_exit = True                       # T+1 or locked limit: try again next open
            elif hit_stop:
                px = min(mb.open, stop) if long_ else max(mb.open, stop)
                if lim:
                    px = min(max(px, lim[0]), lim[1])
                fill = Fill(inst, side, abs(pos.qty), px, plugin.fees(inst, side, abs(pos.qty), px))
                close_trade(_stressed(plugin, fill, costs.mult), b.day, "stop")
            elif hit_take:
                px = max(mb.open, take) if long_ else min(mb.open, take)
                fill = Fill(inst, side, abs(pos.qty), px, plugin.fees(inst, side, abs(pos.qty), px))
                close_trade(_stressed(plugin, fill, costs.mult), b.day, "take")

        pos = acct.position(inst)
        if pos.qty and sig.exits[i]:
            pending_exit = True
        if pos.qty == 0 and pending_entry is None and sig.entries[i] is not None:
            pending_entry = (sig.entries[i], d(b.close), costs.pending_bars)

        res.equity.append((b.day, acct.end_of_day(b.day, {inst.symbol: d(b.close)})))
    return res
