"""Futures plugins: China futures (SHFE gold/silver/copper, CFFEX index futures, via SimNow) and
COMEX metals (via an Interactive Brokers demo account).

Products are configured per code (``[products.au]``): multiplier, tick, daily limit, margin rate,
fee (per lot or by turnover) and trading sessions including night sessions.
Long and short both allowed, same-day close allowed. Quantity is whole contracts.
Instrument.board carries the product code, e.g. Instrument("au2702", "futures_cn", kind="future", board="au").
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from .base import Fees, Instrument, MarketPlugin, Side, d, money, parse_sessions, round_price


@dataclass
class _FuturesBase(MarketPlugin):

    def product(self, inst: Instrument) -> dict:
        try:
            return self.cfg["products"][inst.board]
        except KeyError as e:
            raise KeyError(f"{self.market_id}: product {inst.board!r} not configured") from e

    def instrument(self, symbol: str, product: str) -> Instrument:
        p = self.cfg["products"][product]
        return Instrument(symbol=symbol, market=self.market_id, kind="future", board=product,
                          multiplier=d(p["multiplier"]), tick=d(p["tick"]), currency=self.currency)

    def sessions_for(self, inst: Optional[Instrument] = None):
        if inst is not None and "sessions" in self.cfg["products"].get(inst.board, {}):
            return parse_sessions(self.cfg["products"][inst.board]["sessions"])
        return self.sessions()

    def can_short(self, inst: Instrument) -> bool:
        return True

    def same_day_sell(self, inst: Instrument) -> bool:
        return True

    def price_limits(self, inst: Instrument, prev_close: Decimal):
        p = self.product(inst)
        if "limit" not in p:
            return None
        pct = d(p["limit"])
        prev_close = d(prev_close)
        return round_price(prev_close * (1 - pct), inst.tick), round_price(prev_close * (1 + pct), inst.tick)

    def round_qty(self, inst: Instrument, qty: int, side: Side, held: int = 0) -> int:
        return max(int(qty), 0)

    def margin_rate(self, inst: Instrument) -> Optional[Decimal]:
        return d(self.product(inst)["margin"])

    def fees(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> Fees:
        p = self.product(inst)
        if qty <= 0:
            return Fees()
        if "fee_per_lot" in p:
            exch = d(p["fee_per_lot"]) * qty
        else:
            exch = self.notional(inst, qty, d(price)) * d(p["fee_rate"])
        comm = d(p.get("broker_per_lot", 0)) * qty
        return Fees(commission=money(comm), exchange_fee=money(exch))


@dataclass
class FuturesCNPlugin(_FuturesBase):
    MARKET_ID = "futures_cn"


@dataclass
class ComexPlugin(_FuturesBase):
    MARKET_ID = "comex"
