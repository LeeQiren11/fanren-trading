"""Layer 2, the factor menu (方案第 7 节): 20 published factors in 6 families, read point-in-time.

Each factor is "higher is better" after its sign; a missing input gives None, never 0. Sources:
* value: earnings yield E/P; EBIT / enterprise value (Greenblatt 2005; Gray & Carlisle 2012); net payout
  yield (Boudoukh et al. 2007); book-to-price (Fama & French 1992).
* quality: gross profit / assets (Novy-Marx 2013); return on capital EBIT / (net working capital + net
  fixed assets) (Greenblatt); low accruals, (CFO - net income) / assets (Sloan 1996); Piotroski F-score
  (2000); ROE stability (Asness, Frazzini & Pedersen, "Quality minus junk").
* low_risk: low volatility and low beta (Frazzini & Pedersen 2014 "Betting against beta"; Blitz & van
  Vliet 2007); low leverage.
* momentum: 12-1 month (Jegadeesh & Titman 1993); nearness to the 52-week high (George & Hwang 2004).
* sentiment (A shares): 1-month reversal; low abnormal turnover (Liu, Stambaugh & Yuan 2019 for China).
* growth: standardized unexpected earnings (Bernard & Thomas 1989); earnings acceleration; analyst
  revisions and 13F institutional change are listed but have no free point-in-time data yet, so they
  return None and drop out until a source exists (方案第 12 节).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from statistics import fmean, pstdev
from typing import Callable, Optional

from . import pit

FAMILIES: dict[str, tuple[str, ...]] = {
    "value": ("ep", "ebit_ev", "net_payout", "bp"),
    "quality": ("gpa", "roc", "accruals", "fscore", "roe_stability"),
    "low_risk": ("low_vol", "low_beta", "low_leverage"),
    "momentum": ("mom_12_1", "high_52w"),
    "sentiment": ("rev_1m", "low_abn_turnover"),
    "growth": ("sue", "earn_accel", "analyst_up", "inst_13f"),
}
FACTOR_FAMILY = {f: fam for fam, fs in FAMILIES.items() for f in fs}

NAMES = {
    "ep": "盈利收益率 E/P", "ebit_ev": "EBIT/企业价值", "net_payout": "净派息回购率", "bp": "账面市值比",
    "gpa": "毛利/总资产", "roc": "资本回报率", "accruals": "低应计", "fscore": "Piotroski F 分",
    "roe_stability": "ROE 稳定", "low_vol": "低波动", "low_beta": "低贝塔", "low_leverage": "低杠杆",
    "mom_12_1": "12-1 月动量", "high_52w": "接近 52 周高点", "rev_1m": "1 月反转", "low_abn_turnover": "低异常换手",
    "sue": "业绩超预期 SUE", "earn_accel": "盈利加速", "analyst_up": "分析师上调", "inst_13f": "机构增持",
}


@dataclass
class Inputs:
    """Everything one name needs on one day, loaded once."""
    symbol: str
    fin: dict
    bars: list            # PriceRow up to the day, newest last (up to ~260)
    bench: list           # (day, close) of the market index
    mcap: Optional[float]

    def bal(self, field: str) -> Optional[float]:
        p = pit.latest(self.fin.get(field))
        return None if p is None else p.value

    def ttm(self, field: str) -> Optional[float]:
        t = pit.ttm(self.fin.get(field))
        return None if t is None else t[0]


def load(store, market: str, symbol: str, day: date, bench_code: str, mcap: Optional[float] = None) -> Inputs:
    bars = pit.prices(store, market, symbol, day, 260)
    if mcap is None and bars:
        mcap = bars[-1].mcap
    return Inputs(symbol, pit.financials(store, market, symbol, day), bars,
                  pit.index_closes(store, market, bench_code, day, 260), mcap)


def _div(a, b):
    if a is None or b is None or b <= 0:
        return None
    return a / b


# ---- value ---------------------------------------------------------------------------------------------

def ep(x: Inputs):
    return _div(x.ttm("net_income"), x.mcap)


def ebit_ev(x: Inputs):
    if x.mcap is None:
        return None
    ev = x.mcap + (x.bal("long_term_debt") or 0.0) - (x.bal("cash") or 0.0)
    return _div(x.ttm("ebit"), ev)


def net_payout(x: Inputs):
    div, buy = x.ttm("dividends_paid"), x.ttm("buyback_net")
    if div is None and buy is None:
        return None
    return _div(abs(div or 0.0) + abs(buy or 0.0) - abs(x.ttm("issuance") or 0.0), x.mcap)


def bp(x: Inputs):
    return _div(x.bal("equity"), x.mcap)


# ---- quality -------------------------------------------------------------------------------------------

def _gross(x: Inputs):
    g = x.ttm("gross_profit")
    if g is None:
        r, c = x.ttm("revenue"), x.ttm("cost_of_revenue")
        g = None if r is None or c is None else r - c
    return g


def gpa(x: Inputs):
    return _div(_gross(x), x.bal("total_assets"))


def roc(x: Inputs):
    ca, cl, ppe = x.bal("current_assets"), x.bal("current_liabilities"), x.bal("ppe")
    if None in (ca, cl, ppe):
        return None
    return _div(x.ttm("ebit"), (ca - cl) + ppe)


def accruals(x: Inputs):
    cfo, ni = x.ttm("cfo"), x.ttm("net_income")
    if cfo is None or ni is None:
        return None
    return _div(cfo - ni, x.bal("total_assets"))


def _annual(x: Inputs, field: str) -> dict[date, float]:
    return {p.period_end: p.value for p in x.fin.get(field, []) if p.months in (12, 0) and p.period_end.month == _fy_month(x)}


def _fy_month(x: Inputs) -> int:
    ys = [p.period_end.month for p in x.fin.get("revenue", []) if p.months == 12]
    return ys[-1] if ys else 12


def fscore(x: Inputs):
    """Piotroski's nine 0/1 signals on the last two fiscal years; None if any input is missing."""
    ni, cfo, ta = _annual(x, "net_income"), _annual(x, "cfo"), _annual(x, "total_assets")
    ltd, ca, cl = _annual(x, "long_term_debt"), _annual(x, "current_assets"), _annual(x, "current_liabilities")
    rev, cogs = _annual(x, "revenue"), _annual(x, "cost_of_revenue")
    years = sorted(set(ni) & set(cfo) & set(ta) & set(rev) & set(cogs) & set(ca) & set(cl))
    if len(years) < 2:
        return None
    t, p = years[-1], years[-2]
    roa_t, roa_p = ni[t] / ta[t], ni[p] / ta[p]
    lev_t, lev_p = ltd.get(t, 0.0) / ta[t], ltd.get(p, 0.0) / ta[p]
    cr_t, cr_p = _div(ca[t], cl[t]), _div(ca[p], cl[p])
    gm_t, gm_p = (rev[t] - cogs[t]) / rev[t], (rev[p] - cogs[p]) / rev[p]
    shares = x.fin.get("shares_out", [])
    issued = (len(shares) >= 2 and shares[-1].value > shares[-2].value) or (x.ttm("issuance") or 0.0) > 0
    sig = [roa_t > 0, cfo[t] > 0, roa_t > roa_p, cfo[t] > ni[t], lev_t <= lev_p,
           cr_t is not None and cr_p is not None and cr_t > cr_p, not issued, gm_t > gm_p,
           rev[t] / ta[t] > rev[p] / ta[p]]
    return float(sum(sig))


def roe_stability(x: Inputs):
    ni, eq = _annual(x, "net_income"), _annual(x, "equity")
    roe = [ni[y] / eq[y] for y in sorted(set(ni) & set(eq))[-5:] if eq[y] > 0]
    if len(roe) < 3:
        return None
    return -pstdev(roe)


# ---- prices --------------------------------------------------------------------------------------------

def _rets(closes: list[float]) -> list[float]:
    return [b / a - 1 for a, b in zip(closes, closes[1:]) if a > 0]


def low_vol(x: Inputs):
    adj = [b.adj for b in x.bars[-253:]]
    if len(adj) < 200:
        return None
    return -pstdev(_rets(adj)) * math.sqrt(252)


def low_beta(x: Inputs):
    bench = dict(x.bench)
    pairs = [(b.adj, bench[b.day]) for b in x.bars[-253:] if b.day in bench]
    if len(pairs) < 200:
        return None
    rs = _rets([p[0] for p in pairs])
    rm = _rets([p[1] for p in pairs])
    mm = fmean(rm)
    var = sum((r - mm) ** 2 for r in rm)
    if var < 1e-12:
        return None
    ms = fmean(rs)
    return -sum((a - ms) * (b - mm) for a, b in zip(rs, rm)) / var


def low_leverage(x: Inputs):
    v = _div(x.bal("total_liabilities"), x.bal("total_assets"))
    return None if v is None else -v


def mom_12_1(x: Inputs):
    if len(x.bars) < 253:
        return None
    return x.bars[-22].adj / x.bars[-253].adj - 1


def high_52w(x: Inputs):
    if len(x.bars) < 240:
        return None
    hi = max(b.high * b.adj_factor for b in x.bars[-252:])
    return _div(x.bars[-1].adj, hi)


def rev_1m(x: Inputs):
    if len(x.bars) < 22:
        return None
    return -(x.bars[-1].adj / x.bars[-22].adj - 1)


def low_abn_turnover(x: Inputs):
    if len(x.bars) < 250:
        return None
    short = fmean(b.volume for b in x.bars[-20:])
    long_ = fmean(b.volume for b in x.bars[-250:])
    v = _div(short, long_)
    return None if v is None else -v


# ---- growth --------------------------------------------------------------------------------------------

def single_quarters(points: list) -> dict[date, float]:
    """Single-quarter values from discrete quarters or year-to-date reports (YTD(m) - YTD(m-3))."""
    by = {(p.period_end, p.months): p.value for p in points}
    out: dict[date, float] = {}
    for (end, m), v in by.items():
        if m == 3:
            out[end] = v
    for (end, m), v in by.items():
        if m in (6, 9, 12) and end not in out:
            prev = [(e, pm) for (e, pm) in by if pm == m - 3 and 80 <= (end - e).days <= 100]
            if prev:
                out[end] = v - by[prev[0]]
    return out


def _yoy_diffs(x: Inputs) -> list[tuple[date, float]]:
    q = single_quarters(x.fin.get("net_income", []))
    ends = sorted(q)
    out = []
    for e in ends:
        prior = [p for p in ends if 350 <= (e - p).days <= 380]
        if prior:
            out.append((e, q[e] - q[prior[0]]))
    return out


def sue(x: Inputs):
    d = _yoy_diffs(x)
    if len(d) < 5:
        return None
    hist = [v for _, v in d[-9:-1]]
    sd = pstdev(hist)
    return None if sd == 0 else d[-1][1] / sd


def earn_accel(x: Inputs):
    q = single_quarters(x.fin.get("net_income", []))
    ends = sorted(q)

    def growth(e):
        prior = [p for p in ends if 350 <= (e - p).days <= 380]
        if not prior or q[prior[0]] == 0:
            return None
        return (q[e] - q[prior[0]]) / abs(q[prior[0]])
    if len(ends) < 2:
        return None
    g1, g0 = growth(ends[-1]), growth(ends[-2])
    return None if g1 is None or g0 is None else g1 - g0


def analyst_up(x: Inputs):
    return None          # no free point-in-time analyst revisions yet (方案第 12 节)


def inst_13f(x: Inputs):
    return None          # 13F change needs a filed-day holdings table; not loaded yet


FUNCS: dict[str, Callable[[Inputs], Optional[float]]] = {
    "ep": ep, "ebit_ev": ebit_ev, "net_payout": net_payout, "bp": bp, "gpa": gpa, "roc": roc, "accruals": accruals,
    "fscore": fscore, "roe_stability": roe_stability, "low_vol": low_vol, "low_beta": low_beta,
    "low_leverage": low_leverage, "mom_12_1": mom_12_1, "high_52w": high_52w, "rev_1m": rev_1m,
    "low_abn_turnover": low_abn_turnover, "sue": sue, "earn_accel": earn_accel, "analyst_up": analyst_up,
    "inst_13f": inst_13f,
}
assert set(FUNCS) == set(FACTOR_FAMILY)


def compute(x: Inputs, names) -> dict[str, Optional[float]]:
    out = {}
    for n in names:
        try:
            v = FUNCS[n](x)
        except (ZeroDivisionError, ValueError):
            v = None
        out[n] = None if v is None or not math.isfinite(v) else float(v)
    return out


def active(cfg_market: dict) -> list[str]:
    return [f for fam in cfg_market.get("families", []) for f in FAMILIES[fam]]

