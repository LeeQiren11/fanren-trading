"""Indicators on plain lists (oldest first). Values are floats; positions without enough history are None.

Conventions follow the common charting packages (Wilder smoothing for RSI/ATR, EMA seeded with the SMA),
so numbers can be checked against TradingView / 通达信 by eye.
"""
from __future__ import annotations

from typing import Optional, Sequence

Series = list[Optional[float]]


def _f(xs) -> list[float]:
    return [float(x) for x in xs]


def sma(xs: Sequence, n: int) -> Series:
    v = _f(xs)
    out: Series = [None] * len(v)
    s = 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(xs: Sequence, n: int) -> Series:
    v = _f(xs)
    out: Series = [None] * len(v)
    if len(v) < n:
        return out
    k = 2 / (n + 1)
    prev = sum(v[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(v)):
        prev = v[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def _wilder(v: list[float], n: int, first: int) -> Series:
    """Wilder smoothing of v starting at index ``first`` (v[first..first+n-1] seed the average)."""
    out: Series = [None] * len(v)
    if len(v) < first + n:
        return out
    prev = sum(v[first:first + n]) / n
    out[first + n - 1] = prev
    for i in range(first + n, len(v)):
        prev = (prev * (n - 1) + v[i]) / n
        out[i] = prev
    return out


def true_range(high: Sequence, low: Sequence, close: Sequence) -> list[float]:
    h, l, c = _f(high), _f(low), _f(close)
    tr = [h[0] - l[0]]
    for i in range(1, len(c)):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    return tr


def atr(high: Sequence, low: Sequence, close: Sequence, n: int = 14) -> Series:
    tr = true_range(high, low, close)
    return _wilder(tr, n, 1) if len(tr) > n else [None] * len(tr)


def rsi(close: Sequence, n: int = 14) -> Series:
    c = _f(close)
    gains = [0.0] + [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    losses = [0.0] + [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    ag, al = _wilder(gains, n, 1), _wilder(losses, n, 1)
    out: Series = [None] * len(c)
    for i in range(len(c)):
        if ag[i] is None:
            continue
        out[i] = 100.0 if al[i] == 0 else 100 - 100 / (1 + ag[i] / al[i])
    return out


def macd(close: Sequence, fast: int = 12, slow: int = 26, signal: int = 9) -> tuple[Series, Series, Series]:
    """(dif, dea, histogram). Histogram = dif - dea (TradingView style; 通达信 doubles it)."""
    ef, es = ema(close, fast), ema(close, slow)
    dif: Series = [None if a is None or b is None else a - b for a, b in zip(ef, es)]
    start = next((i for i, x in enumerate(dif) if x is not None), None)
    dea: Series = [None] * len(dif)
    if start is not None:
        tail = ema([x for x in dif[start:]], signal)
        dea[start:] = tail
    hist: Series = [None if a is None or b is None else a - b for a, b in zip(dif, dea)]
    return dif, dea, hist


def bias(close: Sequence, n: int) -> Series:
    """Percent distance of close from its n-period SMA (乖离率)."""
    c, m = _f(close), sma(close, n)
    return [None if m[i] is None else (c[i] / m[i] - 1) * 100 for i in range(len(c))]


def highest(xs: Sequence, n: int) -> Series:
    v = _f(xs)
    return [None if i < n - 1 else max(v[i - n + 1:i + 1]) for i in range(len(v))]


def lowest(xs: Sequence, n: int) -> Series:
    v = _f(xs)
    return [None if i < n - 1 else min(v[i - n + 1:i + 1]) for i in range(len(v))]


def adx(high: Sequence, low: Sequence, close: Sequence, n: int = 14) -> Series:
    """Wilder's ADX."""
    h, l = _f(high), _f(low)
    m = len(h)
    pdm = [0.0] + [max(h[i] - h[i - 1], 0.0) if h[i] - h[i - 1] > l[i - 1] - l[i] else 0.0 for i in range(1, m)]
    ndm = [0.0] + [max(l[i - 1] - l[i], 0.0) if l[i - 1] - l[i] > h[i] - h[i - 1] else 0.0 for i in range(1, m)]
    tr = true_range(high, low, close)
    s_tr, s_p, s_n = _wilder(tr, n, 1), _wilder(pdm, n, 1), _wilder(ndm, n, 1)
    dx: list[float] = []
    first = None
    for i in range(m):
        if s_tr[i] is None or s_tr[i] == 0:
            continue
        pdi, ndi = 100 * s_p[i] / s_tr[i], 100 * s_n[i] / s_tr[i]
        if first is None:
            first = i
        dx.append(0.0 if pdi + ndi == 0 else 100 * abs(pdi - ndi) / (pdi + ndi))
    out: Series = [None] * m
    if first is None:
        return out
    sm = _wilder(dx, n, 0)
    for k, v in enumerate(sm):
        out[first + k] = v
    return out


def stoch_rsi(close: Sequence, rsi_n: int = 14, stoch_n: int = 14, k: int = 3) -> Series:
    """StochRSI %K (0-100): position of RSI inside its stoch_n range, smoothed by a k-period SMA."""
    r = rsi(close, rsi_n)
    raw: Series = [None] * len(r)
    for i in range(len(r)):
        win = r[i - stoch_n + 1:i + 1] if i >= stoch_n - 1 else []
        if len(win) == stoch_n and all(x is not None for x in win):
            lo, hi = min(win), max(win)
            raw[i] = 50.0 if hi == lo else 100 * (r[i] - lo) / (hi - lo)
    out: Series = [None] * len(r)
    for i in range(len(r)):
        win = raw[i - k + 1:i + 1] if i >= k - 1 else []
        if len(win) == k and all(x is not None for x in win):
            out[i] = sum(win) / k
    return out


def supertrend(high: Sequence, low: Sequence, close: Sequence, n: int = 10, mult: float = 3.0) -> tuple[Series, list[int]]:
    """(line, direction) with direction 1 up / -1 down / 0 not ready (TradingView definition)."""
    h, l, c = _f(high), _f(low), _f(close)
    a = atr(high, low, close, n)
    line: Series = [None] * len(c)
    dirs = [0] * len(c)
    up = dn = None
    d = 1
    for i in range(len(c)):
        if a[i] is None:
            continue
        mid = (h[i] + l[i]) / 2
        bu, bd = mid - mult * a[i], mid + mult * a[i]
        if up is None:
            up, dn = bu, bd
        else:
            up = max(bu, up) if c[i - 1] > up else bu
            dn = min(bd, dn) if c[i - 1] < dn else bd
            if d == -1 and c[i] > dn:
                d = 1
            elif d == 1 and c[i] < up:
                d = -1
        dirs[i] = d
        line[i] = up if d == 1 else dn
    return line, dirs


def chop(high: Sequence, low: Sequence, close: Sequence, n: int = 14) -> Series:
    """Choppiness index (0-100): high = sideways, low = trending. 61.8 / 38.2 are the usual lines."""
    import math
    tr = true_range(high, low, close)
    hh, ll = highest(high, n), lowest(low, n)
    out: Series = [None] * len(tr)
    for i in range(n, len(tr)):
        rng = hh[i] - ll[i]
        if rng > 0:
            out[i] = 100 * math.log10(sum(tr[i - n + 1:i + 1]) / rng) / math.log10(n)
    return out
