"""Daily-bar backtest that reuses the live matcher, fees and ledger (handbook: one engine, three modes).

Timeline of one bar i (no look-ahead):
1. at the open: yesterday's exit decision is executed (market sell); then yesterday's entry
   decision is executed as a limit buy at signal close * (1 + chase) - a locked limit-up bar,
   suspension or an open above the limit means no fill and the signal is dropped;
2. during the bar: stop-loss / take-profit on SELLABLE quantity. A-share T+1: a stop hit on the
   buying day cannot be executed and becomes an exit at the next open. A locked limit-down bar
   cannot be sold either;
3. at the close: the strategy's signals for bar i are read and queued for bar i+1.

First version: long only (stocks, ETFs, and long futures). Shorts come with the futures desk.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Callable, Optional, Sequence

from ..core.ledger import Account
from ..core.matcher import Bar, Fill, Order, Reject, match_bar
from ..markets.base import Fees, Instrument, MarketPlugin, d, money, round_price


@dataclass(frozen=True)
class Entry:
    stop: Decimal
    take: Optional[Decimal] = None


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


@dataclass
class Trade:
    entry_day: date
    exit_day: Optional[date]
    entry_px: Decimal
    exit_px: Optional[Decimal]
    qty: int
    pnl: Decimal = Decimal(0)
    reason: str = ""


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
                 capital: Decimal = Decimal(1_000_000)) -> Result:
    if plugin.can_short(inst) is False and any(getattr(e, "side", 1) != 1 for e in sig.entries if e):
        raise ValueError("short entries are not supported in this market")
    acct = Account(plugin, capital)
    res = Result()
    start = max(start, sig.warmup, 1)
    pending_entry: Optional[tuple[Entry, Decimal]] = None
    pending_exit = False
    stop: Optional[Decimal] = None
    take: Optional[Decimal] = None
    open_trade: Optional[Trade] = None

    def close_trade(fill: Fill, day: date, reason: str) -> None:
        nonlocal open_trade, stop, take
        acct.apply(fill)
        if open_trade:
            open_trade.exit_day, open_trade.exit_px, open_trade.reason = day, fill.price, reason
            open_trade.pnl = (fill.price - open_trade.entry_px) * fill.qty * inst.multiplier
            open_trade = None
        stop = take = None

    for i in range(start, end):
        b = bars[i]
        mb = _bar(bars, i)
        pos = acct.position(inst)

        if pos.qty > 0 and pending_exit:
            r = match_bar(plugin, Order(inst, "sell", pos.qty), mb, sellable=pos.sellable)
            if isinstance(r, Fill):
                close_trade(_stressed(plugin, r, costs.mult), b.day, "exit")
                pending_exit = False

        pos = acct.position(inst)
        if pending_entry and pos.qty == 0:
            entry, sig_close = pending_entry
            limit = round_price(sig_close * (1 + costs.chase), inst.tick)
            eq = acct.equity({inst.symbol: d(b.open)})
            qty = int(eq * costs.alloc / (limit * inst.multiplier))
            r = match_bar(plugin, Order(inst, "buy", qty, limit), mb)
            if isinstance(r, Fill):
                f = _stressed(plugin, r, costs.mult)
                if f.price * f.qty + f.fees.total <= acct.cash:
                    acct.apply(f)
                    stop, take = entry.stop, entry.take
                    open_trade = Trade(b.day, None, f.price, None, f.qty)
                    res.trades.append(open_trade)
        pending_entry = None

        pos = acct.position(inst)
        if pos.qty > 0 and stop is not None:
            lim = plugin.price_limits(inst, mb.prev_close)
            locked_down = lim is not None and mb.high <= lim[0]
            hit_stop = mb.low <= stop
            hit_take = take is not None and mb.high >= take
            if (hit_stop or hit_take) and (pos.sellable < pos.qty or locked_down):
                pending_exit = True                       # T+1 or limit-down: try again next open
            elif hit_stop:
                px = max(min(mb.open, stop), lim[0]) if lim else min(mb.open, stop)
                fill = Fill(inst, "sell", pos.qty, px, plugin.fees(inst, "sell", pos.qty, px))
                close_trade(_stressed(plugin, fill, costs.mult), b.day, "stop")
            elif hit_take:
                px = max(mb.open, take)
                fill = Fill(inst, "sell", pos.qty, px, plugin.fees(inst, "sell", pos.qty, px))
                close_trade(_stressed(plugin, fill, costs.mult), b.day, "take")

        pos = acct.position(inst)
        if pos.qty > 0 and sig.exits[i]:
            pending_exit = True
        if pos.qty == 0 and sig.entries[i] is not None:
            pending_entry = (sig.entries[i], d(b.close))

        res.equity.append((b.day, acct.end_of_day(b.day, {inst.symbol: d(b.close)})))
    return res
