"""Accounting red flags used before any factor (方案第 6 节第一层“硬过滤”和第 11 节财务排雷).

* Altman Z (1968, manufacturing, US): Z = 1.2 X1 + 1.4 X2 + 3.3 X3 + 0.6 X4 + 1.0 X5 with X1 working
  capital / assets, X2 retained earnings / assets, X3 EBIT / assets, X4 market equity / total liabilities,
  X5 sales / assets. Distress zone below 1.81.
* Altman Z'' (1995, non-manufacturing and emerging markets): 6.56 X1 + 3.26 X2 + 6.72 X3 + 1.05 X4 with X4
  book equity / total liabilities. Computed WITHOUT the 3.25 emerging-market constant, so the distress
  zone is below 1.1 (with the constant it would be 4.35; the two are the same line).
* Beneish M (1999, eight variables): -4.84 + 0.920 DSRI + 0.528 GMI + 0.404 AQI + 0.892 SGI + 0.115 DEPI
  - 0.172 SGAI + 4.679 TATA - 0.327 LVGI. Above -1.78 is a manipulation warning; we never veto on it
  alone, it sends the name to the forensic reviewer (review flag).

Banks, insurers and brokers are excluded from both scores: their balance sheets break the ratios.
Missing inputs give None (no score), never a guess; the caller decides what "no score" means.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional

from . import pit

FINANCIAL_INDUSTRIES = frozenset({
    "银行", "保险", "证券", "非银金融", "多元金融", "券商", "信托",
    "Banks", "Insurance", "Capital Markets", "Diversified Financials", "Financials", "Financial Services",
})


def is_financial(industry: Optional[str]) -> bool:
    return bool(industry) and any(k.lower() in industry.lower() for k in FINANCIAL_INDUSTRIES)


def _div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def altman_original(wc, re, ebit, mve, tl, sales, ta) -> Optional[float]:
    xs = (_div(wc, ta), _div(re, ta), _div(ebit, ta), _div(mve, tl), _div(sales, ta))
    if any(x is None for x in xs):
        return None
    return 1.2 * xs[0] + 1.4 * xs[1] + 3.3 * xs[2] + 0.6 * xs[3] + 1.0 * xs[4]


def altman_em(wc, re, ebit, book_equity, tl, ta) -> Optional[float]:
    xs = (_div(wc, ta), _div(re, ta), _div(ebit, ta), _div(book_equity, tl))
    if any(x is None for x in xs):
        return None
    return 6.56 * xs[0] + 3.26 * xs[1] + 6.72 * xs[2] + 1.05 * xs[3]


@dataclass(frozen=True)
class Year:
    """One fiscal year of the inputs Beneish needs (flows for the year, balances at its end)."""
    revenue: float
    cost_of_revenue: float
    receivables: float
    current_assets: float
    ppe: float
    securities: float
    total_assets: float
    depreciation: float
    sga: float
    current_liabilities: float
    long_term_debt: float
    net_income: float
    cfo: float


def beneish(t: Year, p: Year) -> Optional[float]:
    """M-score of year ``t`` against the prior year ``p``."""
    try:
        dsri = (t.receivables / t.revenue) / (p.receivables / p.revenue)
        gm_p = (p.revenue - p.cost_of_revenue) / p.revenue
        gm_t = (t.revenue - t.cost_of_revenue) / t.revenue
        gmi = gm_p / gm_t
        aqi = (1 - (t.current_assets + t.ppe + t.securities) / t.total_assets) / \
              (1 - (p.current_assets + p.ppe + p.securities) / p.total_assets)
        sgi = t.revenue / p.revenue
        depi = (p.depreciation / (p.depreciation + p.ppe)) / (t.depreciation / (t.depreciation + t.ppe))
        sgai = (t.sga / t.revenue) / (p.sga / p.revenue)
        lvgi = ((t.current_liabilities + t.long_term_debt) / t.total_assets) / \
               ((p.current_liabilities + p.long_term_debt) / p.total_assets)
        tata = (t.net_income - t.cfo) / t.total_assets
    except ZeroDivisionError:
        return None
    return (-4.84 + 0.920 * dsri + 0.528 * gmi + 0.404 * aqi + 0.892 * sgi + 0.115 * depi
            - 0.172 * sgai + 4.679 * tata - 0.327 * lvgi)


# ---- from the point-in-time store --------------------------------------------------------------------

def _bal(fin: dict, field: str) -> Optional[float]:
    p = pit.latest(fin.get(field))
    return None if p is None else p.value


def _annual(fin: dict, field: str, year_end: date) -> Optional[float]:
    for p in fin.get(field, []):
        if p.period_end == year_end and p.months in (12, 0):
            return p.value
    return None


@dataclass(frozen=True)
class Check:
    symbol: str
    z: Optional[float]
    z_kind: str
    z_floor: float
    m: Optional[float]
    distress: bool          # Z below the floor
    review: bool            # Beneish above the line -> forensic reviewer
    skipped: str = ""       # why a score is missing ("financial", "missing inputs")


def check(store, market: str, symbol: str, day: date, kind: str, floor: float, m_line: Optional[float],
          industry: Optional[str] = None, mcap: Optional[float] = None) -> Check:
    if is_financial(industry):
        return Check(symbol, None, kind, floor, None, False, False, "financial")
    fin = pit.financials(store, market, symbol, day)
    ca, cl, ta = _bal(fin, "current_assets"), _bal(fin, "current_liabilities"), _bal(fin, "total_assets")
    tl, re, eq = _bal(fin, "total_liabilities"), _bal(fin, "retained_earnings"), _bal(fin, "equity")
    wc = None if ca is None or cl is None else ca - cl
    ebit = pit.ttm(fin.get("ebit"))
    sales = pit.ttm(fin.get("revenue"))
    ebit_v = ebit[0] if ebit else None
    if kind == "original":
        z = altman_original(wc, re, ebit_v, mcap, tl, sales[0] if sales else None, ta)
    else:
        z = altman_em(wc, re, ebit_v, eq, tl, ta)
    m = None
    if m_line is not None:
        m = _beneish_from(fin)
    missing = "missing inputs" if z is None else ""
    return Check(symbol, z, kind, floor, m, z is not None and z < floor,
                 m is not None and m_line is not None and m > m_line, missing)


_BENEISH_FIELDS = ("revenue", "cost_of_revenue", "receivables", "current_assets", "ppe", "securities", "total_assets",
                   "depreciation", "sga", "current_liabilities", "long_term_debt", "net_income", "cfo")


def _beneish_from(fin: dict) -> Optional[float]:
    years = sorted({p.period_end for p in fin.get("revenue", []) if p.months == 12})
    if len(years) < 2:
        return None
    t_end, p_end = years[-1], years[-2]
    vals = []
    for end in (t_end, p_end):
        row = {}
        for f in _BENEISH_FIELDS:
            v = _annual(fin, f, end)
            if v is None and f == "securities":
                v = 0.0          # many filers report no separate securities line
            if v is None:
                return None
            row[f] = v
        vals.append(Year(**row))
    return beneish(vals[0], vals[1])
