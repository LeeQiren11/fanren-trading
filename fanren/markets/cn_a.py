"""A-share plugin (Shanghai / Shenzhen / Beijing).

Rules modelled (config/markets/cn_a.toml holds every number):
- T+1 for stocks; listed T+0 products (convertible bonds, cross-border / gold / bond / money ETFs)
  may be sold the same day (Instrument.t0 = True).
- Daily price limits by board: main 10%, ChiNext 20%, STAR 20%, BSE 30%, ST on main board 10%
  (raised from 5% in 2026), convertible bonds 20%. Limit prices rounded to the tick.
- Board lot 100 shares; STAR buys at least 200 then 1-share steps; odd lots may only be sold
  all at once (sell the whole remainder).
- Fees: commission (rate, minimum per order), stamp duty on stock sells only, transfer fee on stocks.
- No short selling in this system.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .base import Fees, Instrument, MarketPlugin, Side, d, money, round_price


@dataclass
class CnAPlugin(MarketPlugin):
    MARKET_ID = "cn_a"

    def can_short(self, inst: Instrument) -> bool:
        return False

    def same_day_sell(self, inst: Instrument) -> bool:
        return bool(inst.t0) or inst.kind == "cbond"

    def limit_pct(self, inst: Instrument) -> Decimal:
        lim = self.cfg["price_limit"]
        if inst.kind == "cbond":
            return d(lim["cbond"])
        if inst.st and inst.board == "main":
            return d(lim["st_main"])
        if inst.board not in lim:
            raise KeyError(f"no price limit configured for board {inst.board!r}")
        return d(lim[inst.board])

    def price_limits(self, inst: Instrument, prev_close: Decimal):
        p = self.limit_pct(inst)
        prev_close = d(prev_close)
        lo = round_price(prev_close * (1 - p), inst.tick)
        hi = round_price(prev_close * (1 + p), inst.tick)
        return lo, hi

    def round_qty(self, inst: Instrument, qty: int, side: Side, held: int = 0) -> int:
        if qty <= 0:
            return 0
        lot = self.cfg["lot"]
        if side == "sell":
            if qty >= held:
                return held                      # odd lots: sell the whole remainder at once
            step = lot["star_step"] if inst.board == "star" else lot["default"]
            if inst.kind == "cbond":
                step = lot["cbond"]
            return (qty // step) * step
        if inst.kind == "cbond":
            return (qty // lot["cbond"]) * lot["cbond"]
        if inst.board == "star":
            return qty if qty >= lot["star_min"] else 0
        return (qty // lot["default"]) * lot["default"]

    def fees(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> Fees:
        f = self.cfg["fees"]
        amt = self.notional(inst, qty, d(price))
        if amt <= 0:
            return Fees()
        kind = inst.kind if inst.kind in ("etf", "cbond") else "stock"
        comm = max(amt * d(f[f"commission_{kind}"]), d(f["commission_min"]))
        stamp = amt * d(f["stamp_duty_sell"]) if (side == "sell" and kind == "stock") else Decimal(0)
        transfer = amt * d(f["transfer_fee"]) if kind == "stock" else Decimal(0)
        return Fees(commission=money(comm), stamp_duty=money(stamp), transfer_fee=money(transfer))
