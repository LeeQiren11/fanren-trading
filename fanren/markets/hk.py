"""Hong Kong stocks plugin (paper trading through an Interactive Brokers demo account).

- No daily price limit (the exchange has a volatility control mechanism instead; not modelled).
- Sold the same day is allowed (settlement is T+2 but trading is not restricted).
- Board lot differs per stock: Instrument.lot_size comes from the data source.
- Fees: broker commission (rate + minimum), stamp duty on both sides rounded UP to a whole
  dollar, exchange trading fee, SFC levy, AFRC levy, settlement fee. Numbers in hk.toml.
- No short selling in the first version.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .base import Fees, Instrument, MarketPlugin, Side, d, money, money_up


@dataclass
class HKPlugin(MarketPlugin):
    MARKET_ID = "hk"

    def can_short(self, inst: Instrument) -> bool:
        return False

    def same_day_sell(self, inst: Instrument) -> bool:
        return True

    def round_qty(self, inst: Instrument, qty: int, side: Side, held: int = 0) -> int:
        if qty <= 0:
            return 0
        lot = max(int(inst.lot_size), 1)
        if side == "sell" and qty >= held:
            return held      # odd lots can only leave as the whole remainder
        return (qty // lot) * lot

    def fees(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> Fees:
        f = self.cfg["fees"]
        amt = self.notional(inst, qty, d(price))
        if amt <= 0:
            return Fees()
        comm = max(amt * d(f["commission"]), d(f["commission_min"]))
        stamp = money_up(amt * d(f["stamp_duty"]), Decimal(1))
        settle = min(max(amt * d(f["settlement_fee"]), d(f["settlement_min"])), d(f["settlement_max"]))
        exch = amt * d(f["trading_fee"])
        reg = amt * (d(f["sfc_levy"]) + d(f["afrc_levy"]))
        return Fees(commission=money(comm), stamp_duty=stamp, transfer_fee=money(settle),
                    exchange_fee=money(exch), regulatory_fee=money(reg))
