"""Fundamental features and red flags for stocks (A-share / HK / US phases).

Idea source: the 25 core financial ratios in DR-lin-eng/stock-scanner (MIT, copyright linzefeng),
in five groups: profitability, solvency, efficiency, growth, valuation. Kept: the catalogue and the
Chinese field names (they match the akshare / East Money financial-abstract columns).

Fixed or dropped against the source:
- missing values were read as 0 and then every 0 thrown away, so a real 0% growth disappeared and a
  missing debt ratio looked fine. Here missing is None and stays visible;
- its fundamental score gave +20 for merely having 15 ratios, +10 for having any valuation and +10
  for having any earnings forecast (even a loss warning). Dropped: having data is not a merit;
- its 0.4/0.4/0.2 technical/fundamental/sentiment weights were never tested. Dropped: features here
  are candidates for setups and must pass the gates like any other rule; the only thing used
  directly is the red-flag list, and only to block or halve, never to open.
"""
from __future__ import annotations

import math
from typing import Optional

GROUPS = {
    "盈利": ("净利润率", "净资产收益率", "总资产收益率", "毛利率", "营业利润率"),
    "偿债": ("流动比率", "速动比率", "资产负债率", "产权比率", "利息保障倍数"),
    "营运": ("总资产周转率", "存货周转率", "应收账款周转率", "流动资产周转率", "固定资产周转率"),
    "成长": ("营收同比增长率", "净利润同比增长率", "总资产增长率", "净资产增长率", "经营现金流增长率"),
    "估值": ("市盈率", "市净率", "市销率", "PEG比率", "股息收益率"),
}
FIELDS = tuple(f for g in GROUPS.values() for f in g)
FINANCIAL_SECTORS = ("银行", "保险", "证券", "多元金融")


def num(x) -> Optional[float]:
    if x is None:
        return None
    s = str(x).strip().replace(",", "").replace("%", "")
    if s.lower() in ("", "nan", "none", "--", "-", "null"):
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def features(raw: dict) -> dict[str, Optional[float]]:
    """The 25 ratios (None when missing) plus a few derived ones the source only half computed."""
    f = {k: num(raw.get(k)) for k in FIELDS}
    rev, ni, ta, eq = (num(raw.get(k)) for k in ("营业收入", "净利润", "总资产", "股东权益"))
    if f["净利润率"] is None and rev and ni is not None:
        f["净利润率"] = ni / rev * 100
    if f["总资产收益率"] is None and ta and ni is not None:
        f["总资产收益率"] = ni / ta * 100
    if f["净资产收益率"] is None and eq and eq > 0 and ni is not None:
        f["净资产收益率"] = ni / eq * 100
    cfo = num(raw.get("经营现金流量净额"))
    f["现金含量"] = cfo / ni if cfo is not None and ni and ni > 0 else None
    ar_g = num(raw.get("应收账款增长率"))
    f["应收快于营收"] = (ar_g - f["营收同比增长率"]) if ar_g is not None and f["营收同比增长率"] is not None else None
    return f


def coverage(f: dict) -> float:
    return sum(f.get(k) is not None for k in FIELDS) / len(FIELDS)


def red_flags(f: dict, sector: str = "") -> list[tuple[str, str]]:
    """(level, reason); level is 'veto' or 'half'. Thresholds are deliberately blunt and few."""
    out = []
    fin = any(s in sector for s in FINANCIAL_SECTORS)
    debt = f.get("资产负债率")
    if debt is not None and not fin and debt > 85:
        out.append(("veto", f"资产负债率 {debt:.0f}% > 85%"))
    elif debt is not None and not fin and debt > 70:
        out.append(("half", f"资产负债率 {debt:.0f}% > 70%"))
    cover = f.get("利息保障倍数")
    if cover is not None and not fin and cover < 1.5:
        out.append(("half", f"利息保障倍数 {cover:.1f} < 1.5"))
    cash = f.get("现金含量")
    if cash is not None and cash < 0:
        out.append(("half", "有利润但经营现金流为负"))
    ar = f.get("应收快于营收")
    if ar is not None and ar > 30:
        out.append(("half", f"应收账款增速比营收快 {ar:.0f} 个百分点"))
    g = f.get("营收同比增长率")
    if g is not None and g < -30:
        out.append(("half", f"营收同比 {g:.0f}%"))
    roe = f.get("净资产收益率")
    if roe is not None and roe < -20:
        out.append(("half", f"净资产收益率 {roe:.0f}%"))
    if coverage(f) < 0.4:
        out.append(("half", "财务数据不全（不足 4 成），按不确定处理"))
    return out


def verdict(f: dict, sector: str = "") -> tuple[float, list[str]]:
    flags = red_flags(f, sector)
    if any(level == "veto" for level, _ in flags):
        return 0.0, [r for _, r in flags]
    return (0.5 if flags else 1.0), [r for _, r in flags]
