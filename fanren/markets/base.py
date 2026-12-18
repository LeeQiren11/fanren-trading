"""Market plugin contract.

The shared brain never hard-codes a market rule. It asks the market's plugin:
can I buy, can I sell, how much does it cost, what is one lot, when is the market open.
Every rate, limit and session lives in config/markets/<id>.toml so a rule change by an
exchange is a config change, not a code change.

Pure module: no network, no database. Plugins are safe to use in backtests and unit tests.
"""
from __future__ import annotations

import tomllib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Literal, Optional
from zoneinfo import ZoneInfo

Side = Literal["buy", "sell"]
CONFIG_DIR = Path(__file__).resolve().parents[2] / "config" / "markets"

CENT = Decimal("0.01")


def d(x) -> Decimal:
    """Decimal from str/int/float without binary float noise."""
    return x if isinstance(x, Decimal) else Decimal(str(x))


def round_price(x: Decimal, tick: Decimal = CENT) -> Decimal:
    return (x / tick).quantize(Decimal(1), rounding=ROUND_HALF_UP) * tick


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def money_up(x: Decimal, unit: Decimal = CENT) -> Decimal:
    return (x / unit).quantize(Decimal(1), rounding=ROUND_CEILING) * unit


class MarketConfigError(Exception):
    pass


@dataclass(frozen=True)
class Instrument:
    """One tradable thing. Data loaders fill board / lot_size / multiplier from the data source."""
    symbol: str
    market: str
    kind: str = "stock"            # stock | etf | cbond | future
    board: str = "main"            # A: main/chinext/star/bse ; futures: product code, e.g. "au"
    lot_size: int = 1              # shares per board lot (HK varies per stock)
    multiplier: Decimal = Decimal(1)   # contract multiplier (futures); 1 for cash equities
    st: bool = False               # A-share risk-warning (ST / *ST)
    t0: bool = False               # A-share instruments that may be sold the day they are bought
    tick: Decimal = CENT
    currency: str = "CNY"
    sector: str = ""


@dataclass(frozen=True)
class Fees:
    commission: Decimal = Decimal(0)
    stamp_duty: Decimal = Decimal(0)
    transfer_fee: Decimal = Decimal(0)
    exchange_fee: Decimal = Decimal(0)
    regulatory_fee: Decimal = Decimal(0)

    @property
    def total(self) -> Decimal:
        return (self.commission + self.stamp_duty + self.transfer_fee
                + self.exchange_fee + self.regulatory_fee)


@dataclass(frozen=True)
class Session:
    start: time
    end: time


def parse_sessions(rows) -> list[Session]:
    return [Session(time.fromisoformat(a), time.fromisoformat(b)) for a, b in rows]


@dataclass
class MarketPlugin(ABC):
    """Base class. Subclasses implement the market-specific rules."""
    market_id: str
    cfg: dict = field(repr=False)

    # ---- construction -------------------------------------------------------------------
    @classmethod
    def load(cls, path: Optional[Path] = None) -> "MarketPlugin":
        mid = cls.MARKET_ID  # type: ignore[attr-defined]
        p = path or CONFIG_DIR / f"{mid}.toml"
        try:
            cfg = tomllib.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError as e:
            raise MarketConfigError(f"missing market config {p}") from e
        if cfg.get("market_id") != mid:
            raise MarketConfigError(f"{p}: market_id must be {mid!r}")
        return cls(market_id=mid, cfg=cfg)

    # ---- identity / clock ---------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.cfg["name"]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.cfg["timezone"])

    @property
    def currency(self) -> str:
        return self.cfg.get("currency", "CNY")

    def sessions(self) -> list[Session]:
        return parse_sessions(self.cfg["sessions"])

    def holidays(self) -> set[date]:
        cfg = {date.fromisoformat(x) for x in self.cfg.get("holidays", {}).get("dates", [])}
        return cfg | self.__dict__.get("_extra_holidays", set())

    def holiday_years(self) -> set[int]:
        cfg = set(self.cfg.get("holidays", {}).get("years_covered", []))
        return cfg | self.__dict__.get("_extra_years", set())

    def apply_calendar(self, year: int, closed_weekdays: list[date]) -> None:
        """Add an official calendar (e.g. from the store, filled by fanren.data.cn_calendar)."""
        self.__dict__.setdefault("_extra_holidays", set()).update(closed_weekdays)
        self.__dict__.setdefault("_extra_years", set()).add(year)

    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self.holidays()

    def prev_trading_day(self, day: date) -> date:
        x = day - timedelta(days=1)
        while not self.is_trading_day(x):
            x -= timedelta(days=1)
        return x

    def sessions_for(self, inst: Optional[Instrument] = None) -> list[Session]:
        """Sessions for one instrument; plugins with per-product hours override this."""
        return self.sessions()

    def sessions_on(self, day, inst=None):
        early = self.cfg.get("early_closes", {}).get(day.isoformat())
        sessions = self.sessions_for(inst)
        if early is None:
            return sessions
        close = time.fromisoformat(early)
        return [Session(s.start, min(s.end, close)) for s in sessions if s.start < close]

    def settlement_day(self, day):
        for _ in range(self.cfg["settlement_days"]):
            day += timedelta(days=1)
            while not self.is_trading_day(day):
                day += timedelta(days=1)
        return day

    def is_open(self, at: datetime, inst: Optional[Instrument] = None) -> bool:
        """True inside a continuous-trading session. Sessions that cross midnight (night
        sessions) are written as start > end and belong to the trading day that follows."""
        local = at.astimezone(self.tz)
        t = local.time()
        for s in self.sessions_on(local.date(), inst):
            if s.start <= s.end:
                if s.start <= t < s.end and self.is_trading_day(local.date()):
                    return True
            elif self.cfg.get("overnight_mode") == "globex":
                # CME style: the evening part belongs to the next calendar day's trade date
                # (Sunday evening opens Monday's session; Friday evening is closed).
                if t >= s.start and self.is_trading_day(local.date() + timedelta(days=1)):
                    return True
                if t < s.end and self.is_trading_day(local.date()):
                    return True
            else:  # China night session: evening of a trading day, runs past midnight
                if t >= s.start and self._night_ok(local.date()):
                    return True
                if t < s.end and self._night_ok(local.date() - timedelta(days=1)):
                    return True
        return False

    def bar_in_session(self, end: datetime, inst: Optional[Instrument] = None) -> bool:
        """一根以 end 收尾的小时线是否碰到过连续交易时段（任意一刻开盘即算）。

        交易所的开收盘都落在 15 分钟整点上，所以在这一小时的四个 15 分钟格里各取一个点看。"""
        return any(self.is_open(end - timedelta(minutes=m), inst) for m in (1, 16, 31, 46))

    def expected_bar_end(self, now: datetime, inst: Optional[Instrument] = None,
                         lookback_h: int = 240) -> Optional[datetime]:
        """End (UTC) of the latest one-hour bar at or before `now` whose hour overlapped a continuous
        session, i.e. the last bar a live feed must already have. Weekends, holidays, the midday break
        and closed hours before a session opens are skipped, so a bar is never expected when the market
        was shut. None if the market was shut for the whole lookback (no staleness can be judged)."""
        end = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        for _ in range(lookback_h):
            if self.is_open(end - timedelta(minutes=1), inst):
                return end
            end -= timedelta(hours=1)
        return None

    def _night_ok(self, evening: date) -> bool:
        # a night session runs on the evening of a trading day that is followed by a trading day
        if not self.is_trading_day(evening):
            return False
        nxt = evening + timedelta(days=1)
        while not self.is_trading_day(nxt):
            nxt += timedelta(days=1)
            if (nxt - evening).days > 3:   # long holiday ahead: no night session
                return False
        return True

    # ---- trading rules ------------------------------------------------------------------
    @abstractmethod
    def can_short(self, inst: Instrument) -> bool: ...

    @abstractmethod
    def same_day_sell(self, inst: Instrument) -> bool:
        """May shares bought today be sold today?"""

    def price_limits(self, inst: Instrument, prev_close: Decimal) -> Optional[tuple[Decimal, Decimal]]:
        """(lower, upper) limit prices, or None when the market has no daily limit."""
        return None

    @abstractmethod
    def round_qty(self, inst: Instrument, qty: int, side: Side, held: int = 0) -> int:
        """Largest legal quantity <= qty. 0 means the order cannot be placed."""

    @abstractmethod
    def fees(self, inst: Instrument, side: Side, qty: int, price: Decimal) -> Fees: ...

    def margin_rate(self, inst: Instrument) -> Optional[Decimal]:
        """Initial margin as a fraction of notional for margined products; None for cash."""
        return None

    def slippage_bps(self) -> Decimal:
        return d(self.cfg.get("slippage_bps", 5))

    def notional(self, inst: Instrument, qty: int, price: Decimal) -> Decimal:
        return d(qty) * price * inst.multiplier
