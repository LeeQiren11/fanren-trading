"""Futures plugins: China futures (SHFE gold/silver/copper, CFFEX index futures, via SimNow) and
COMEX metals (via an Interactive Brokers demo account).

Products are configured per code (``[products.au]``): multiplier, tick, daily limit, margin rate,
fee (per lot or by turnover) and trading sessions including night sessions.
Long and short both allowed, same-day close allowed. Quantity is whole contracts.
Instrument.board carries the product code, e.g. Instrument("au2702", "futures_cn", kind="future", board="au").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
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

    def _cn_day_bar_ends(self, trade_day: date, inst: Instrument) -> list[datetime]:
        """Sina 60-minute bar close timestamps (UTC) for one China futures trading day.

        Sina builds 60-minute bars by accumulating 60 trading minutes across continuous sessions
        (starting from the previous evening's night session when active), closing any partial bar
        at the end of the day session (15:00 Beijing).
        """
        if not self.is_trading_day(trade_day):
            return []
        sessions = self.sessions_for(inst)
        night = [s for s in sessions if s.start > s.end]
        day = sorted((s for s in sessions if s.start <= s.end), key=lambda s: s.start)
        intervals: list[tuple[datetime, datetime]] = []
        if night:
            prev: Optional[date] = trade_day - timedelta(days=1)
            while prev is not None and not self.is_trading_day(prev):
                prev -= timedelta(days=1)
                if (trade_day - prev).days > 10:
                    prev = None
            if prev is not None and self._night_ok(prev):
                for s in night:
                    a = datetime.combine(prev, s.start, tzinfo=self.tz)
                    b = datetime.combine(prev + timedelta(days=1), s.end, tzinfo=self.tz)
                    intervals.append((a, b))
        for s in day:
            a = datetime.combine(trade_day, s.start, tzinfo=self.tz)
            b = datetime.combine(trade_day, s.end, tzinfo=self.tz)
            intervals.append((a, b))
        if not intervals:
            return []
        ends: list[datetime] = []
        rem = 60
        for a, b in intervals:
            cur = a
            while cur < b:
                avail = int((b - cur).total_seconds() // 60)
                if avail >= rem:
                    cur = cur + timedelta(minutes=rem)
                    ends.append(cur.astimezone(timezone.utc))
                    rem = 60
                else:
                    rem -= avail
                    cur = b
        if rem < 60:
            last_end = intervals[-1][1].astimezone(timezone.utc)
            if not ends or ends[-1] != last_end:
                ends.append(last_end)
        return ends

    def expected_bar_end(self, now: datetime, inst: Optional[Instrument] = None,
                         lookback_h: int = 240) -> Optional[datetime]:
        if inst is None:
            return super().expected_bar_end(now, None, lookback_h)
        now_utc = now.astimezone(timezone.utc)
        local_today = now.astimezone(self.tz).date()
        lookback_days = max(lookback_h // 24 + 5, 14)
        best: Optional[datetime] = None
        for delta in range(4, -lookback_days - 1, -1):
            d_cand = local_today + timedelta(days=delta)
            for end in self._cn_day_bar_ends(d_cand, inst):
                if end <= now_utc and (best is None or end > best):
                    best = end
            if best is not None and (local_today - d_cand).days >= 2:
                break
        return best


@dataclass
class ComexPlugin(_FuturesBase):
    MARKET_ID = "comex"
