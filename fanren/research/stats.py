"""Statistics for the gates (standard library only)."""
from __future__ import annotations

import math
from statistics import NormalDist, fmean
from typing import Sequence

_N = NormalDist()


def sharpe(rets: Sequence[float], periods: int = 252) -> float:
    if len(rets) < 2:
        return 0.0
    m = fmean(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    return 0.0 if sd == 0 else m / sd * math.sqrt(periods)


def newey_west_t(rets: Sequence[float], lags: int | None = None, periods: int = 252) -> tuple[float, float, float]:
    """HAC t-stat of the mean daily return, and the 95% interval of the annualised mean."""
    n = len(rets)
    if n < 10:
        return 0.0, 0.0, 0.0
    m = fmean(rets)
    e = [r - m for r in rets]
    L = lags if lags is not None else int(4 * (n / 100) ** (2 / 9))
    var = sum(x * x for x in e) / n
    for k in range(1, L + 1):
        cov = sum(e[i] * e[i - k] for i in range(k, n)) / n
        var += 2 * (1 - k / (L + 1)) * cov
    se = math.sqrt(max(var, 0.0) / n)
    t = 0.0 if se == 0 else m / se
    return t, (m - 1.96 * se) * periods, (m + 1.96 * se) * periods


def _moments(rets: Sequence[float]) -> tuple[float, float]:
    n = len(rets)
    m = fmean(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / n) or 1e-12
    skew = sum(((r - m) / sd) ** 3 for r in rets) / n
    kurt = sum(((r - m) / sd) ** 4 for r in rets) / n
    return skew, kurt


def deflated_sharpe(rets: Sequence[float], n_trials: int, sr_var: float | None = None) -> float:
    """Bailey & Lopez de Prado deflated Sharpe ratio (per-period SR). Probability the true SR > 0
    after allowing for ``n_trials`` attempts."""
    T = len(rets)
    if T < 10:
        return 0.0
    sr = sharpe(rets, periods=1)
    var = sr_var if sr_var is not None else 1.0 / T
    n = max(n_trials, 1)
    g = 0.5772156649
    if n > 1:
        sr0 = math.sqrt(var) * ((1 - g) * _N.inv_cdf(1 - 1 / n) + g * _N.inv_cdf(1 - 1 / (n * math.e)))
    else:
        sr0 = 0.0
    skew, kurt = _moments(rets)
    denom = math.sqrt(max(1 - skew * sr + (kurt - 1) / 4 * sr * sr, 1e-12))
    return _N.cdf((sr - sr0) * math.sqrt(T - 1) / denom)


def two_sided_p(t: float) -> float:
    """Normal approximation of the two-sided p-value of a t statistic (large samples)."""
    return 2 * (1 - _N.cdf(abs(t)))


def bh_qvalues(pvals: Sequence[float]) -> list[float]:
    """Benjamini-Hochberg q-values: control the share of false discoveries when many setups are
    tested in one batch (idea from tick-stock-panel stats_v2, see NOTICE)."""
    n = len(pvals)
    order = sorted(range(n), key=lambda i: pvals[i])
    q = [0.0] * n
    prev = 1.0
    for rank in range(n, 0, -1):
        i = order[rank - 1]
        prev = min(prev, pvals[i] * n / rank)
        q[i] = prev
    return q
