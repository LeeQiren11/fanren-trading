"""Setups (招式). Each is a pure function bars -> Signals, with its core parameters as keyword
arguments so they can be fingerprinted and locked. New setups enter the practice book and must
pass the eight gates per market before any paper money goes near them.
"""
from __future__ import annotations

from decimal import Decimal

from ..research.backtest import Entry, Signals
from . import indicators as ind


def trend_ma(bars, n: int = 60, atr_n: int = 14, atr_mult: float = 2.0) -> Signals:
    """Close crosses above its n-day average: buy next open; stop = close - atr_mult * ATR;
    exit when the close falls back below the average. A plain trend baseline for the gates."""
    close = [b.close for b in bars]
    ma = ind.sma(close, n)
    atr = ind.atr([b.high for b in bars], [b.low for b in bars], close, atr_n)
    entries: list = [None] * len(bars)
    exits = [False] * len(bars)
    warm = max(n, atr_n + 1)
    for i in range(warm, len(bars)):
        c, prev = float(close[i]), float(close[i - 1])
        if ma[i] is None or ma[i - 1] is None or atr[i] is None:
            continue
        if prev <= ma[i - 1] and c > ma[i]:
            entries[i] = Entry(stop=Decimal(str(round(c - atr_mult * atr[i], 3))))
        if c < ma[i]:
            exits[i] = True
    return Signals(entries, exits, warm)
