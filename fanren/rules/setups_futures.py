"""Futures setups (招式): long and short, for 1-hour and 4-hour bars. Pure functions bars -> Signals.

Every setup is only a candidate: it enters the practice book and must pass the eight gates on each
market and bar period before paper money goes near it. Three families map to the three researchers:
trend (趋势), range (区间) and rotation (轮动, ranks products against each other: see rotation.py later).
The selected ideas from the "ten indicators" article are here as candidates too: Vegas tunnel,
SuperTrend with a chop filter, ADX + StochRSI pullback (1-hour futures only).
"""
from __future__ import annotations

from decimal import Decimal

from ..research.backtest import Entry, Signals
from . import indicators as ind


def _ohlc(bars):
    return ([b.high for b in bars], [b.low for b in bars], [b.close for b in bars])


def _px(x: float) -> Decimal:
    return Decimal(str(round(x, 4)))


def donchian(bars, n: int = 20, exit_n: int = 10, atr_n: int = 14, atr_mult: float = 2.0) -> Signals:
    """趋势: close breaks the previous n-bar high (long) or low (short); exit on the opposite
    exit_n-bar channel; stop atr_mult ATR away."""
    h, l, c = _ohlc(bars)
    hh, ll = ind.highest(h, n), ind.lowest(l, n)
    xh, xl = ind.highest(h, exit_n), ind.lowest(l, exit_n)
    a = ind.atr(h, l, c, atr_n)
    m = len(bars)
    entries: list = [None] * m
    exits = [False] * m
    warm = max(n, exit_n, atr_n) + 1
    side = 0
    for i in range(warm, m):
        ci = float(c[i])
        if a[i] is None or hh[i - 1] is None:
            continue
        if side == 1 and ci < xl[i - 1] or side == -1 and ci > xh[i - 1]:
            exits[i], side = True, 0
        if ci > hh[i - 1]:
            entries[i], side = Entry(_px(ci - atr_mult * a[i])), 1
        elif ci < ll[i - 1]:
            entries[i], side = Entry(_px(ci + atr_mult * a[i]), side=-1), -1
    return Signals(entries, exits, warm)


def supertrend_chop(bars, n: int = 10, mult: float = 3.0, chop_n: int = 14, chop_max: float = 50.0,
                    atr_mult: float = 2.5) -> Signals:
    """趋势: SuperTrend flips, taken only when the choppiness index says the market trends
    (chop < chop_max); exit on the opposite flip."""
    h, l, c = _ohlc(bars)
    _, d = ind.supertrend(h, l, c, n, mult)
    ch = ind.chop(h, l, c, chop_n)
    a = ind.atr(h, l, c, n)
    m = len(bars)
    entries: list = [None] * m
    exits = [False] * m
    warm = max(n, chop_n) + 2
    for i in range(warm, m):
        if d[i] == 0 or d[i - 1] == 0 or a[i] is None:
            continue
        if d[i] != d[i - 1]:
            exits[i] = True
            if ch[i] is not None and ch[i] < chop_max:
                ci = float(c[i])
                entries[i] = Entry(_px(ci - d[i] * atr_mult * a[i]), side=d[i])
    return Signals(entries, exits, warm)


def rsi_range(bars, rsi_n: int = 14, lo: float = 25, hi: float = 75, adx_n: int = 14, adx_max: float = 20,
              atr_mult: float = 1.5) -> Signals:
    """区间: when ADX says there is no trend, buy RSI climbing back above lo and sell short RSI
    falling back below hi; exit when RSI crosses 50."""
    h, l, c = _ohlc(bars)
    r = ind.rsi(c, rsi_n)
    ax = ind.adx(h, l, c, adx_n)
    a = ind.atr(h, l, c, adx_n)
    m = len(bars)
    entries: list = [None] * m
    exits = [False] * m
    warm = 2 * adx_n + 2
    for i in range(warm, m):
        if None in (r[i], r[i - 1], ax[i], a[i]):
            continue
        if (r[i - 1] < 50 <= r[i]) or (r[i - 1] > 50 >= r[i]):
            exits[i] = True
        if ax[i] >= adx_max:
            continue
        ci = float(c[i])
        if r[i - 1] < lo <= r[i]:
            entries[i] = Entry(_px(ci - atr_mult * a[i]))
        elif r[i - 1] > hi >= r[i]:
            entries[i] = Entry(_px(ci + atr_mult * a[i]), side=-1)
    return Signals(entries, exits, warm)


def vegas(bars, fast: int = 144, slow: int = 169, trig: int = 12, atr_n: int = 14, atr_mult: float = 3.0) -> Signals:
    """趋势: Vegas tunnel (EMA 144/169). Long on the bar where close and EMA12 first both stand above
    the tunnel; short mirrored; exit when the close crosses back through the tunnel's near side."""
    h, l, c = _ohlc(bars)
    ef, es, et = ind.ema(c, fast), ind.ema(c, slow), ind.ema(c, trig)
    a = ind.atr(h, l, c, atr_n)
    m = len(bars)
    entries: list = [None] * m
    exits = [False] * m
    warm = slow + 1
    for i in range(warm, m):
        if None in (ef[i], es[i], et[i], ef[i - 1], es[i - 1], a[i]):
            continue
        top, bot = max(ef[i], es[i]), min(ef[i], es[i])
        ptop, pbot = max(ef[i - 1], es[i - 1]), min(ef[i - 1], es[i - 1])
        ci, cp = float(c[i]), float(c[i - 1])
        up_now, up_prev = ci > top and et[i] > top, cp > ptop and et[i - 1] is not None and et[i - 1] > ptop
        dn_now, dn_prev = ci < bot and et[i] < bot, cp < pbot and et[i - 1] is not None and et[i - 1] < pbot
        if (cp >= pbot and ci < bot) or (cp <= ptop and ci > top):
            exits[i] = True
        if up_now and not up_prev:
            entries[i] = Entry(_px(ci - atr_mult * a[i]))
        elif dn_now and not dn_prev:
            entries[i] = Entry(_px(ci + atr_mult * a[i]), side=-1)
    return Signals(entries, exits, warm)


def adx_stoch_pullback(bars, adx_n: int = 14, adx_min: float = 50, ema_n: int = 50, k_lo: float = 20,
                       k_hi: float = 80, atr_mult: float = 2.0) -> Signals:
    """趋势回调（只给期货 1 小时）: in a strong trend (ADX >= adx_min, close on the trend side of the
    EMA), enter when StochRSI turns back up from below k_lo (long) or down from above k_hi (short);
    exit when the close crosses the EMA."""
    h, l, c = _ohlc(bars)
    ax = ind.adx(h, l, c, adx_n)
    e = ind.ema(c, ema_n)
    k = ind.stoch_rsi(c)
    a = ind.atr(h, l, c, adx_n)
    m = len(bars)
    entries: list = [None] * m
    exits = [False] * m
    warm = max(2 * adx_n, ema_n, 32) + 1
    for i in range(warm, m):
        if None in (ax[i], e[i], e[i - 1], k[i], k[i - 1], a[i]):
            continue
        ci, cp = float(c[i]), float(c[i - 1])
        if (cp >= e[i - 1]) != (ci >= e[i]):
            exits[i] = True
        if ax[i] < adx_min:
            continue
        if ci > e[i] and k[i - 1] < k_lo <= k[i]:
            entries[i] = Entry(_px(ci - atr_mult * a[i]))
        elif ci < e[i] and k[i - 1] > k_hi >= k[i]:
            entries[i] = Entry(_px(ci + atr_mult * a[i]), side=-1)
    return Signals(entries, exits, warm)


# name -> (function, family, periods it may be tested on)
SETUPS = {
    "donchian": (donchian, "trend", ("1h", "4h")),
    "supertrend_chop": (supertrend_chop, "trend", ("1h", "4h")),
    "vegas": (vegas, "trend", ("1h", "4h")),
    "rsi_range": (rsi_range, "range", ("1h", "4h")),
    "adx_stoch_pullback": (adx_stoch_pullback, "trend", ("1h",)),
}
