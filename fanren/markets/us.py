"""US stocks plugin (paper trading through an Interactive Brokers demo account).

- No daily price limit (single-stock pauses and market-wide circuit breakers are not modelled).
- Same-day selling allowed; small-account day-trading limits are the broker's rule and are
  enforced by the risk module setting, not here.
- Lot = 1 share. Fees: per-share commission with minimum and a cap at a share of the trade value
  (IBKR fixed style), SEC fee and FINRA TAF on sells. Numbers in us.toml.
- No short selling in the first version.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .base import Fees, Instrument, MarketPlugin, Side, d, money


@dataclass
class USPlugin(MarketPlugin):
    MARKET_ID = "us"

    def can_short(self, inst: Instrument) -> bool:
        return False

    def same_day_sell(self, inst: Instrument) -> bool:
        return True

    def round_qty(self, inst: Instrument, qty: int, side: Side, held: int = 0) -> int:
        if qty <= 0:
            return 0
        return min(qty, held) if side == "sell" else qty

    def fees(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> Fees:
        f = self.cfg["fees"]
        amt = self.notional(inst, qty, d(price))
        if amt <= 0:
            return Fees()
        comm = max(d(qty) * d(f["per_share"]), d(f["commission_min"]))
        comm = min(comm, amt * d(f["commission_max_frac"]))
        reg = Decimal(0)
        if side == "sell":
            reg = amt * d(f["sec_fee_rate"]) + min(d(qty) * d(f["finra_taf_per_share"]), d(f["finra_taf_max"]))
        return Fees(commission=money(comm), regulatory_fee=money(reg))
