"""Loaders that turn free public data into point-in-time rows (方案第 12 节数据来源).

Only parsers live here; they take what a fetch returned (a JSON dict, a list of rows) and write ``pit``
rows with their source. Network fetching is done by the research source layer and stays switched off
(``config/research.toml`` enabled=false) until it has been tested on the server. Licences: SEC EDGAR data
is public; AKShare is MIT; Yahoo terms apply to yfinance data. All three are research-only sources and
drive the simulated equity pool only because ``allow_research_data_for_paper`` is true.

* EDGAR company facts (``https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json``): every fact
  carries the day it was filed, so US numbers are exactly point-in-time. Facts are inserted in filing
  order, so the first filed value wins and later different values are kept aside as restatements.
* AKShare: column names vary by function and version, so the mapper accepts any of several names and
  rejects a table that has none (no silent zeros).
"""
from __future__ import annotations

from datetime import date
from typing import Iterable, Optional

from . import pit

# us-gaap concept -> our field; the first concept present for a (period, months) wins
EDGAR_FLOW = {
    "revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax"),
    "cost_of_revenue": ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold"),
    "gross_profit": ("GrossProfit",),
    "ebit": ("OperatingIncomeLoss",),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "cfo": ("NetCashProvidedByUsedInOperatingActivities",),
    "dividends_paid": ("PaymentsOfDividends", "PaymentsOfDividendsCommonStock"),
    "buyback_net": ("PaymentsForRepurchaseOfCommonStock",),
    "issuance": ("ProceedsFromIssuanceOfCommonStock",),
    "depreciation": ("DepreciationDepletionAndAmortization", "DepreciationAndAmortization", "Depreciation"),
    "sga": ("SellingGeneralAndAdministrativeExpense",),
    "capex": ("PaymentsToAcquirePropertyPlantAndEquipment",),
    "interest_expense": ("InterestExpense",),
}
EDGAR_POINT = {
    "total_assets": ("Assets",),
    "current_assets": ("AssetsCurrent",),
    "current_liabilities": ("LiabilitiesCurrent",),
    "total_liabilities": ("Liabilities",),
    "retained_earnings": ("RetainedEarningsAccumulatedDeficit",),
    "equity": ("StockholdersEquity",),
    "receivables": ("AccountsReceivableNetCurrent",),
    "ppe": ("PropertyPlantAndEquipmentNet",),
    "securities": ("MarketableSecuritiesCurrent", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"),
    "long_term_debt": ("LongTermDebtNoncurrent", "LongTermDebt"),
    "cash": ("CashAndCashEquivalentsAtCarryingValue",),
}


def _months(start: str, end: str) -> Optional[int]:
    d = (date.fromisoformat(end) - date.fromisoformat(start)).days
    for m in (3, 6, 9, 12):
        if abs(d - m * 30.44) <= 12:
            return m
    return None


def edgar_rows(facts: dict, symbol: str) -> list[pit.FinRow]:
    gaap = (facts.get("facts") or {}).get("us-gaap") or {}
    found: dict[tuple, tuple] = {}   # (field, end, months) -> (filed, value, concept rank)
    for table, is_flow in ((EDGAR_FLOW, True), (EDGAR_POINT, False)):
        for fld, concepts in table.items():
            for rank, concept in enumerate(concepts):
                for unit, items in ((gaap.get(concept) or {}).get("units") or {}).items():
                    if unit != "USD":
                        continue
                    for it in items:
                        if it.get("form") not in ("10-K", "10-Q", "10-K/A", "10-Q/A", "20-F", "40-F"):
                            continue
                        end, filed = it.get("end"), it.get("filed")
                        if not end or not filed:
                            continue
                        months = _months(it["start"], end) if is_flow and it.get("start") else (None if is_flow else 0)
                        if months is None:
                            continue
                        key = (fld, end, months)
                        cand = (filed, float(it["val"]), rank)
                        old = found.get(key)
                        # earliest filing wins; at the same filing the preferred concept wins
                        if old is None or (cand[0], cand[2]) < (old[0], old[2]):
                            found[key] = cand
    rows = [pit.FinRow(symbol, date.fromisoformat(end), months, fld, val, date.fromisoformat(filed))
            for (fld, end, months), (filed, val, _r) in found.items()]
    return sorted(rows, key=lambda r: (r.announced, r.period_end, r.field))


def edgar_shares(facts: dict) -> list[tuple[date, float, date]]:
    """(as-of day, shares outstanding, filed day) from the cover page."""
    dei = (facts.get("facts") or {}).get("dei") or {}
    items = ((dei.get("EntityCommonStockSharesOutstanding") or {}).get("units") or {}).get("shares") or []
    return sorted((date.fromisoformat(i["end"]), float(i["val"]), date.fromisoformat(i["filed"]))
                  for i in items if i.get("end") and i.get("filed"))


def load_edgar(store, symbol: str, facts: dict, source: str = "edgar:companyfacts") -> tuple[int, int]:
    rows = edgar_rows(facts, symbol)
    ins = rest = 0
    for r in rows:      # one by one in filing order so "first filed wins" holds across forms
        a, b = pit.add_financials(store, "us", [r], source)
        ins += a
        rest += b
    return ins, rest


# ---- AKShare ------------------------------------------------------------------------------------------

AK_PRICE = {
    "day": ("日期", "date", "交易日期"),
    "close": ("收盘", "close", "收盘价"),
    "high": ("最高", "high", "最高价"),
    "low": ("最低", "low", "最低价"),
    "volume": ("成交量", "volume"),
    "amount": ("成交额", "amount", "成交金额"),
}


def _pick(row: dict, names: tuple[str, ...]):
    for n in names:
        if n in row and row[n] not in (None, "", "-"):
            return row[n]
    return None


def akshare_prices(rows: Iterable[dict], symbol: str, *, adj_factor: float = 1.0, shares: Optional[float] = None,
                   volume_in_lots: bool = True) -> list[pit.PriceRow]:
    """Daily rows (unadjusted ``adjust=""``) into PriceRow. A-share volume from AKShare is in lots of 100
    shares; amount is in yuan. A table without a needed column raises instead of writing zeros."""
    out = []
    for r in rows:
        vals = {k: _pick(r, names) for k, names in AK_PRICE.items()}
        missing = [k for k, v in vals.items() if v is None]
        if missing:
            raise ValueError(f"{symbol} AKShare 行情缺列 {missing}")
        vol = int(float(vals["volume"])) * (100 if volume_in_lots else 1)
        out.append(pit.PriceRow(symbol, date.fromisoformat(str(vals["day"])[:10]), float(vals["close"]), float(vals["high"]),
                                float(vals["low"]), vol, float(vals["amount"]), adj_factor, shares))
    return out


# report-table column -> (field, is_flow). Values in yuan; A-share flows are year-to-date cumulative.
AK_FIN = {
    "营业总收入": ("revenue", True), "营业收入": ("revenue", True), "营业成本": ("cost_of_revenue", True),
    "营业利润": ("ebit", True), "净利润": ("net_income", True), "归属于母公司所有者的净利润": ("net_income", True),
    "扣除非经常性损益后的净利润": ("net_income_deducted", True), "经营活动产生的现金流量净额": ("cfo", True),
    "销售费用": ("sga", True), "管理费用": ("sga_admin", True), "财务费用": ("interest_expense", True),
    "资产总计": ("total_assets", False), "流动资产合计": ("current_assets", False),
    "流动负债合计": ("current_liabilities", False), "负债合计": ("total_liabilities", False),
    "未分配利润": ("retained_earnings", False), "所有者权益(或股东权益)合计": ("equity", False),
    "归属于母公司股东权益合计": ("equity", False), "应收账款": ("receivables", False), "固定资产": ("ppe", False),
    "货币资金": ("cash", False),
}
AK_PERIOD = ("报告日", "报告期", "REPORT_DATE")
AK_ANNOUNCED = ("公告日期", "NOTICE_DATE", "披露日期")


def akshare_financials(rows: Iterable[dict], symbol: str) -> list[pit.FinRow]:
    """Sina / Eastmoney style report tables (one row per period). Rows without an announcement day get
    none and later fall back to the legal deadline in ``pit.usable_from`` (marked estimated)."""
    out = []
    for r in rows:
        pe = _pick(r, AK_PERIOD)
        if pe is None:
            raise ValueError(f"{symbol} AKShare 财报缺报告期列")
        s = str(pe).replace("-", "")[:8]
        pe_d = date(int(s[:4]), int(s[4:6]), int(s[6:8]))
        ann = _pick(r, AK_ANNOUNCED)
        ann_d = None
        if ann is not None:
            a = str(ann).replace("-", "")[:8]
            ann_d = date(int(a[:4]), int(a[4:6]), int(a[6:8]))
        months = {3: 3, 6: 6, 9: 9, 12: 12}.get(pe_d.month)
        if months is None:
            continue
        seen: set[str] = set()
        for col, (fld, is_flow) in AK_FIN.items():
            v = r.get(col)
            if v in (None, "", "-", "--") or fld in seen:
                continue
            try:
                val = float(v)
            except (TypeError, ValueError):
                continue
            seen.add(fld)
            out.append(pit.FinRow(symbol, pe_d, months if is_flow else 0, fld, val, ann_d))
    return out
