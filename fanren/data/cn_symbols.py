"""A-share code rules: market prefix, strict ticker normalisation, board and instrument type.

Ported from simonlin1212/a-stock-data (Apache-2.0, SKILL.md "市场前缀规则" and "Ticker 格式归一化",
V3.10.5), see NOTICE. Kept their two safety rules: anchor the whole string (never fish six digits out
of a longer string) and refuse a prefix/suffix that contradicts the code range, because both make a
call silently return ANOTHER stock's data, which is worse than an error.

Added here: ``board_of`` / ``instrument_for`` map a code to our market-plugin Instrument
(main / chinext / star / bse board, ETF / convertible bond / stock, ST flag from the name).
"""
from __future__ import annotations

import re

from decimal import Decimal

from ..markets.base import Instrument

# Shanghai indices that share the 000xxx range with Shenzhen stocks.
SH_INDEX = {"000300", "000905", "000016", "000688", "000852", "000010"}

_TICKER_RE = re.compile(r"^(?:(sh|sz|bj)(\d{6})|(\d{6})(?:\.(sh|sz|bj|xshg|xshe))?)$", re.IGNORECASE)
_JQ_SUFFIX = {"xshg": "sh", "xshe": "sz"}


def get_prefix(code: str) -> str:
    """Six-digit code (optionally with prefix/suffix) -> 'sh' / 'sz' / 'bj'."""
    c = str(code).lower().strip()
    if c.endswith((".sh", ".sz", ".bj")):
        return c[-2:]
    if c.endswith((".xshg", ".xshe")):
        return "sh" if c.endswith(".xshg") else "sz"
    if c.startswith(("sh", "sz", "bj")):
        return c[:2]
    if c.startswith("92"):          # Beijing exchange codes since 2024-10, before the 9x rule
        return "bj"
    if c.startswith(("5", "6", "9", "11")):   # 11x = Shanghai convertible bonds (added here)
        return "sh"
    if c.startswith(("4", "8")):    # old Beijing ranges (mostly migrated to 920xxx)
        return "bj"
    if c in SH_INDEX:
        return "sh"
    return "sz"


def _natural_market(digits: str) -> str:
    if digits.startswith(("4", "8", "92")):
        return "bj"
    if digits[0] in ("5", "6", "9") or digits.startswith("11"):
        return "sh"
    return "sz"


def norm_ticker(code: str, stock_only: bool = False) -> str:
    """Any supported spelling -> six digits. Raises ValueError instead of guessing."""
    raw = str(code).strip()
    m = _TICKER_RE.match(raw)
    if not m:
        raise ValueError(f"cannot parse {code!r} as a six-digit A-share code "
                         "(600519 / SH600519 / 600519.SH / 600519.XSHG; prefix OR suffix, not both)")
    digits = m.group(2) or m.group(3)
    market = _JQ_SUFFIX.get((m.group(1) or m.group(4) or "").lower(), (m.group(1) or m.group(4) or "").lower())
    if market:
        if digits.startswith("000"):
            if market == "bj":
                raise ValueError(f"{code!r}: 000xxx is not a Beijing code")
            if stock_only and market == "sh":
                raise ValueError(f"{code!r} is a Shanghai index, not a stock")
        elif market != _natural_market(digits):
            raise ValueError(f"{code!r}: {digits} belongs to {_natural_market(digits)}, not {market}")
    return digits


def full_symbol(code: str) -> str:
    """'600519' -> 'sh600519' (keeps an explicit prefix for the ambiguous 000xxx range)."""
    return get_prefix(code) + norm_ticker(code)


def kind_of(code: str) -> str:
    """stock / etf / cbond / index / bshare, from the code range."""
    sym = full_symbol(code)
    mkt, d = sym[:2], sym[2:]
    if mkt == "sh":
        if d.startswith(("11",)):
            return "cbond"
        if d.startswith(("51", "52", "56", "58")):
            return "etf"
        if d.startswith("900"):
            return "bshare"
        if d.startswith("000"):
            return "index"
        return "stock"
    if mkt == "sz":
        if d.startswith("12"):
            return "cbond"
        if d.startswith("15") or d.startswith("16"):
            return "etf"
        if d.startswith("399"):
            return "index"
        if d.startswith("20"):
            return "bshare"
        return "stock"
    return "stock"


def board_of(code: str) -> str:
    """main / chinext / star / bse, used by the A-share plugin for price limits and lots."""
    sym = full_symbol(code)
    mkt, d = sym[:2], sym[2:]
    if mkt == "bj":
        return "bse"
    if mkt == "sh" and d.startswith(("688", "689")):
        return "star"
    if mkt == "sz" and d.startswith(("300", "301", "302")):
        return "chinext"
    return "main"


# ETFs that may be sold the day they are bought (cross-border, gold, bond, money-market).
# Filled from the exchange's T+0 list by the data loader; kept as an explicit set, never inferred.
T0_ETFS: set[str] = set()


def instrument_for(code: str, name: str = "", sector: str = "") -> Instrument:
    sym = full_symbol(code)
    kind = kind_of(code)
    if kind in ("index", "bshare"):
        raise ValueError(f"{sym}: {kind} is not tradable in this system")
    st = "ST" in name.upper().replace(" ", "")
    return Instrument(symbol=sym, market="cn_a", kind=kind, board=board_of(code),
                      lot_size=10 if kind == "cbond" else 100,
                      tick=Decimal("0.001") if kind in ("cbond", "etf") else Decimal("0.01"),
                      st=st, t0=(kind == "cbond") or (sym in T0_ETFS), sector=sector)
