"""Paper account and positions for one market (handbook: matching and ledger).

- Cash equities: buying pays notional + fees; selling receives notional - fees.
- Futures (plugin.margin_rate not None): long and short; cash moves only by realised P&L and
  fees; margin in use is tracked and must fit in cash.
- T+1: quantity bought today is locked until ``end_of_day`` when the plugin says the instrument
  may not be sold the same day.
- Every fill is appended to ``journal`` so the daily reconciliation can replay it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from ..markets.base import Instrument, MarketPlugin, d, money
from .matcher import Fill


class LedgerError(Exception):
    pass


@dataclass
class Position:
    inst: Instrument
    qty: int = 0                 # signed: negative = short (futures only)
    avg_price: Decimal = Decimal(0)
    locked: int = 0              # bought today and not sellable until tomorrow (T+1)

    @property
    def sellable(self) -> int:
        return max(self.qty - self.locked, 0)


@dataclass
class Account:
    plugin: MarketPlugin
    cash: Decimal
    positions: dict[str, Position] = field(default_factory=dict)
    realized: Decimal = Decimal(0)
    fees_paid: Decimal = Decimal(0)
    journal: list[Fill] = field(default_factory=list)
    snapshots: list[tuple[date, Decimal]] = field(default_factory=list)

    def __post_init__(self):
        self.cash = d(self.cash)

    # ---- queries --------------------------------------------------------------------------
    def position(self, inst: Instrument) -> Position:
        return self.positions.get(inst.symbol) or Position(inst)

    def sellable(self, inst: Instrument) -> int:
        return self.position(inst).sellable

    def _margined(self, inst: Instrument) -> bool:
        return self.plugin.margin_rate(inst) is not None

    def margin_used(self, prices: dict[str, Decimal]) -> Decimal:
        total = Decimal(0)
        for p in self.positions.values():
            if p.qty and self._margined(p.inst):
                px = d(prices.get(p.inst.symbol, p.avg_price))
                total += abs(self.plugin.notional(p.inst, p.qty, px)) * self.plugin.margin_rate(p.inst)
        return total

    def market_value(self, prices: dict[str, Decimal]) -> Decimal:
        """Cash equities: value of holdings. Futures: unrealised P&L."""
        total = Decimal(0)
        for p in self.positions.values():
            if not p.qty:
                continue
            px = d(prices.get(p.inst.symbol, p.avg_price))
            if self._margined(p.inst):
                total += self.plugin.notional(p.inst, p.qty, px - p.avg_price)
            else:
                total += self.plugin.notional(p.inst, p.qty, px)
        return total

    def equity(self, prices: dict[str, Decimal]) -> Decimal:
        return money(self.cash + self.market_value(prices))

    # ---- updates --------------------------------------------------------------------------
    def apply(self, fill: Fill, prices: dict[str, Decimal] | None = None) -> None:
        inst, qty, px = fill.inst, fill.qty, d(fill.price)
        pos = self.positions.setdefault(inst.symbol, Position(inst))
        fee = fill.fees.total
        signed = qty if fill.side == "buy" else -qty

        if fill.side == "sell" and not self.plugin.can_short(inst):
            if qty > pos.sellable:
                raise LedgerError(f"{inst.symbol}: sell {qty} > sellable {pos.sellable}")

        if self._margined(inst):
            self._apply_margined(pos, signed, px, fee, prices or {})
        else:
            notional = self.plugin.notional(inst, qty, px)
            if fill.side == "buy":
                if notional + fee > self.cash:
                    raise LedgerError(f"{inst.symbol}: not enough cash")
                self.cash -= notional + fee
                pos.avg_price = (pos.avg_price * pos.qty + px * qty) / (pos.qty + qty)
                pos.qty += qty
                if not self.plugin.same_day_sell(inst):
                    pos.locked += qty
            else:
                self.cash += notional - fee
                self.realized += self.plugin.notional(inst, qty, px - pos.avg_price)
                pos.qty -= qty
                if pos.qty == 0:
                    pos.avg_price = Decimal(0)
        self.fees_paid += fee
        self.journal.append(fill)
        if pos.qty == 0 and pos.locked == 0:
            self.positions.pop(inst.symbol, None)

    def _apply_margined(self, pos: Position, signed: int, px: Decimal, fee: Decimal, prices) -> None:
        inst = pos.inst
        backup = (pos.qty, pos.avg_price, self.cash, self.realized)
        old = pos.qty
        new = old + signed
        if old == 0 or (old > 0) == (signed > 0):          # open / add
            pos.avg_price = (pos.avg_price * abs(old) + px * abs(signed)) / abs(new)
        else:                                              # reduce / close / flip
            closed = min(abs(signed), abs(old))
            direction = 1 if old > 0 else -1
            pnl = self.plugin.notional(inst, closed, (px - pos.avg_price) * direction)
            self.cash += pnl
            self.realized += pnl
            if abs(signed) > abs(old):                     # flipped: remainder opens at px
                pos.avg_price = px
            elif new == 0:
                pos.avg_price = Decimal(0)
        pos.qty = new
        self.cash -= fee
        prices = dict(prices)
        prices.setdefault(inst.symbol, px)
        if self.margin_used(prices) > self.equity(prices):
            pos.qty, pos.avg_price, self.cash, self.realized = backup
            if pos.qty == 0:
                self.positions.pop(inst.symbol, None)
            raise LedgerError(f"{inst.symbol}: margin exceeds equity")

    def end_of_day(self, day: date, closes: dict[str, Decimal]) -> Decimal:
        """Settle the day: unlock T+1 quantity and record an equity snapshot."""
        for p in self.positions.values():
            p.locked = 0
        eq = self.equity(closes)
        self.snapshots.append((day, eq))
        return eq
