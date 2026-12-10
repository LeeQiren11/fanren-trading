"""Program risk desk (not an AI). Every limit is a fraction of equity, so the system works the
same whatever the paper balance is ("充多少按比例做").

Checks for a NEW-risk order (reduce-only orders are never blocked by size limits):
1. market halted (daily loss over the market cap) or global halt (all markets together);
2. single-instrument notional cap;
3. sector notional cap;
4. overnight worst case: for instruments that cannot be sold the same day (A-share T+1),
   the loss if every such holding opens at its lower limit tomorrow must stay under a cap;
5. futures: margin in use cap, per-product margin cap, and loss-at-stop cap (a stop is required).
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
    futures_name_margin: Decimal = Decimal("0.10")
    trade_risk: Decimal = Decimal("0.004")

    max_drawdown: Decimal | None = None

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
                price: Decimal, prices: dict[str, Decimal], stop: Decimal | None = None) -> Decision:
    plugin = acct.plugin
    inst = order.inst
    price = d(price)
    if type(order.qty) is not int or order.qty <= 0 or order.side not in ('buy', 'sell'):
        return Decision(False, ['委托方向或数量无效'])
    reduces = _reduces(order, acct)
    if order.reduce_only and not reduces:
        return Decision(False, ['减仓方向错误或超过净仓'])
    if reduces:
        if order.side == 'sell' and not plugin.same_day_sell(inst) and order.qty > acct.sellable(inst):
            return Decision(False, ['减仓超过当日可卖数量'])
        return Decision(True)
    reasons: list[str] = []
    if state.global_halted:
        reasons.append("总熔断：今天所有市场暂停开新仓")
    if plugin.market_id in state.halted:
        reasons.append(f"{plugin.market_id} 当日亏损到上限，暂停开新仓")
    if order.side == "sell" and not plugin.can_short(inst):
        reasons.append("这个市场不能做空")

    prices = dict(prices)
    prices[inst.symbol] = price
    equity = acct.equity(prices)
    if equity <= 0:
        return Decision(False, reasons + ["权益为零"])

    pos = acct.position(inst)
    signed = order.qty if order.side == "buy" else -order.qty
    new_qty = pos.qty + signed
    name_notional = abs(plugin.notional(inst, new_qty, price))
    rate = plugin.margin_rate(inst)
    if rate is None and name_notional / equity > limits.single_name:
        reasons.append(f"单个品种超过权益的 {limits.single_name:.0%}")
    if rate is not None:
        if name_notional * rate / equity > limits.futures_name_margin:
            reasons.append(f"单个品种保证金超过权益的 {limits.futures_name_margin:.0%}")
        if stop is None:
            reasons.append("期货开仓没有止损")
        else:
            risk = abs(plugin.notional(inst, order.qty, price - d(stop)))
            if risk / equity > limits.trade_risk:
                reasons.append(f"打到止损会亏 {risk / equity:.2%}，超过 {limits.trade_risk:.1%}")

    if inst.sector:
        sector_total = name_notional
        for p in acct.positions.values():
            if p.inst.sector == inst.sector and p.inst.symbol != inst.symbol:
                sector_total += abs(plugin.notional(p.inst, p.qty, d(prices.get(p.inst.symbol, p.avg_price))))
        if sector_total / equity > limits.sector:
            reasons.append(f"行业 {inst.sector} 超过权益的 {limits.sector:.0%}")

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
            reasons.append(f"T+1 持仓全部跌停的最坏亏损超过 {limits.overnight_worst:.0%}")

    if rate is not None:
        extra = abs(plugin.notional(inst, order.qty, price)) * rate
        if (acct.margin_used(prices) + extra) / equity > limits.margin_used:
            reasons.append(f"保证金占用超过权益的 {limits.margin_used:.0%}")

    return Decision(not reasons, reasons)
