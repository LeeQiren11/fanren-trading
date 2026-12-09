"""Program risk desk (not an AI). Every limit is a fraction of equity, so the system works the
same whatever the paper balance is ("充多少按比例做").

Checks for a NEW-risk order (reduce-only orders are never blocked by size limits):
1. market halted (daily loss over the market cap) or global halt (all markets together);
2. single-instrument notional cap;
3. sector notional cap;
4. overnight worst case: for instruments that cannot be sold the same day (A-share T+1),
   the loss if every such holding opens at its lower limit tomorrow must stay under a cap;
5. margin in use cap for futures.
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from ..markets.base import d
from .ledger import Account
from .matcher import Order

RISK_CONFIG = Path(__file__).resolve().parents[2] / "config" / "risk.toml"


@dataclass(frozen=True)
class RiskLimits:
    market_daily_loss: Decimal = Decimal("0.008")    # one market's desk, like the crypto team cap
    global_daily_loss: Decimal = Decimal("0.01")     # all markets together: the account breaker
    single_name: Decimal = Decimal("0.10")
    sector: Decimal = Decimal("0.30")
    overnight_worst: Decimal = Decimal("0.03")
    margin_used: Decimal = Decimal("0.30")

    @classmethod
    def load(cls, path: Path = RISK_CONFIG) -> "RiskLimits":
        raw = tomllib.loads(path.read_text(encoding="utf-8"))["limits"]
        lim = cls(**{k: d(v) for k, v in raw.items()})
        if lim.market_daily_loss >= lim.global_daily_loss:
            raise ValueError("market daily loss cap must stay below the global breaker")
        return lim


@dataclass
class Decision:
    ok: bool
    reasons: list[str] = field(default_factory=list)


@dataclass
class DayState:
    """Start-of-day equity per market, used for the daily loss checks."""
    start_equity: dict[str, Decimal] = field(default_factory=dict)
    halted: set[str] = field(default_factory=set)
    global_halted: bool = False


def check_breakers(limits: RiskLimits, state: DayState, equity_now: dict[str, Decimal]) -> DayState:
    """Update halts from current equity. A halted market stays halted for the rest of the day."""
    total_start = sum(state.start_equity.values(), Decimal(0))
    total_now = sum(equity_now.get(m, e) for m, e in state.start_equity.items())
    for m, start in state.start_equity.items():
        if start > 0 and (start - equity_now.get(m, start)) / start >= limits.market_daily_loss:
            state.halted.add(m)
    if total_start > 0 and (total_start - total_now) / total_start >= limits.global_daily_loss:
        state.global_halted = True
    return state


def _reduces(order: Order, acct: Account) -> bool:
    pos = acct.position(order.inst)
    if order.side == "sell":
        return pos.qty > 0 and order.qty <= pos.qty
    return pos.qty < 0 and order.qty <= -pos.qty


def check_order(limits: RiskLimits, state: DayState, acct: Account, order: Order,
                price: Decimal, prices: dict[str, Decimal]) -> Decision:
    plugin = acct.plugin
    inst = order.inst
    price = d(price)
    if order.reduce_only or _reduces(order, acct):
        return Decision(True)               # closing risk is always allowed
    reasons: list[str] = []
    if state.global_halted:
        reasons.append("global breaker: all markets halted today")
    if plugin.market_id in state.halted:
        reasons.append(f"{plugin.market_id}: market daily loss cap hit")
    if order.side == "sell" and not plugin.can_short(inst):
        reasons.append("short selling not allowed in this market")

    prices = dict(prices)
    prices[inst.symbol] = price
    equity = acct.equity(prices)
    if equity <= 0:
        return Decision(False, reasons + ["no equity"])

    pos = acct.position(inst)
    signed = order.qty if order.side == "buy" else -order.qty
    new_qty = pos.qty + signed
    name_notional = abs(plugin.notional(inst, new_qty, price))
    if name_notional / equity > limits.single_name:
        reasons.append(f"single-name cap {limits.single_name:%}")

    if inst.sector:
        sector_total = name_notional
        for p in acct.positions.values():
            if p.inst.sector == inst.sector and p.inst.symbol != inst.symbol:
                sector_total += abs(plugin.notional(p.inst, p.qty, d(prices.get(p.inst.symbol, p.avg_price))))
        if sector_total / equity > limits.sector:
            reasons.append(f"sector cap {limits.sector:%} ({inst.sector})")

    if not plugin.same_day_sell(inst) and order.side == "buy":
        worst = Decimal(0)
        for p in list(acct.positions.values()) + [pos.__class__(inst, order.qty)]:
            if p.qty <= 0 or plugin.same_day_sell(p.inst):
                continue
            px = d(prices.get(p.inst.symbol, p.avg_price))
            lim = plugin.price_limits(p.inst, px)
            drop = (px - lim[0]) if lim else px * Decimal("0.10")
            worst += plugin.notional(p.inst, p.qty, drop)
        if worst / equity > limits.overnight_worst:
            reasons.append(f"overnight worst case over {limits.overnight_worst:%} (T+1 positions at limit-down)")

    rate = plugin.margin_rate(inst)
    if rate is not None:
        extra = abs(plugin.notional(inst, order.qty, price)) * rate
        if (acct.margin_used(prices) + extra) / equity > limits.margin_used:
            reasons.append(f"margin in use over {limits.margin_used:%}")

    return Decision(not reasons, reasons)
