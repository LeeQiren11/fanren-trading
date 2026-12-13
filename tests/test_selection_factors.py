import math
from datetime import date, timedelta
from statistics import fmean

import pytest

from fanren.selection import config, factors as F, pit, scoring, universe
from fanren.store import Store

D = date(2026, 6, 30)


def P(end, months, value):
    return pit.Point(end, months, value, end, False)


def inputs(fin=None, closes=None, bench=None, mcap=1000.0, vols=None):
    bars = []
    if closes:
        d0 = D - timedelta(days=len(closes) - 1)
        for i, c in enumerate(closes):
            bars.append(pit.PriceRow("X", d0 + timedelta(days=i), c, c, c, (vols or [100] * len(closes))[i], 1.0))
    return F.Inputs("X", fin or {}, bars, bench or [], mcap)


Y1, Y0 = date(2025, 12, 31), date(2024, 12, 31)


def annual(**fields):
    out = {}
    for k, (v0, v1) in fields.items():
        out[k] = [P(Y0, 12 if k in FLOW else 0, v0), P(Y1, 12 if k in FLOW else 0, v1)]
    return out


FLOW = {"net_income", "cfo", "revenue", "cost_of_revenue", "ebit", "dividends_paid", "buyback_net", "issuance", "gross_profit"}


def test_value_factors():
    x = inputs(annual(net_income=(5, 50), ebit=(1, 80), equity=(1, 400), long_term_debt=(0, 300), cash=(0, 100),
                      dividends_paid=(0, -20), buyback_net=(0, -30), issuance=(0, 10)))
    assert F.ep(x) == pytest.approx(0.05)
    assert F.ebit_ev(x) == pytest.approx(80 / 1200)
    assert F.net_payout(x) == pytest.approx(40 / 1000)
    assert F.bp(x) == pytest.approx(0.4)
    assert F.ep(inputs(annual(net_income=(1, 1)), mcap=None)) is None


def test_quality_factors_and_fscore():
    fin = annual(revenue=(100, 130), cost_of_revenue=(70, 80), total_assets=(200, 200), net_income=(5, 12),
                 cfo=(6, 20), long_term_debt=(50, 40), current_assets=(80, 100), current_liabilities=(50, 50),
                 ebit=(8, 20), ppe=(60, 60), equity=(100, 110))
    x = inputs(fin)
    assert F.gpa(x) == pytest.approx(50 / 200)
    assert F.roc(x) == pytest.approx(20 / (50 + 60))
    assert F.accruals(x) == pytest.approx(8 / 200)
    assert F.fscore(x) == 9.0
    assert F.roe_stability(x) is None                         # needs three years


def test_price_factors():
    closes = [100 * (1.001 ** i) for i in range(260)]
    x = inputs(closes=closes)
    assert F.mom_12_1(x) == pytest.approx(closes[-22] / closes[-253] - 1)
    assert F.high_52w(x) == pytest.approx(1.0)
    assert F.rev_1m(x) < 0
    assert F.low_vol(x) == pytest.approx(0.0, abs=1e-9)
    bench = [(b.day, b.close) for b in x.bars]
    assert F.low_beta(inputs(closes=closes, bench=bench)) is None       # zero-variance bench
    noisy = [100 + (i % 7) for i in range(260)]
    xb = inputs(closes=[2 * c for c in noisy], bench=[(D - timedelta(days=259 - i), c) for i, c in enumerate(noisy)])
    assert F.low_beta(xb) < -0.8
    vols = [100] * 240 + [300] * 20
    assert F.low_abn_turnover(inputs(closes=closes, vols=vols)) < F.low_abn_turnover(inputs(closes=closes))
    assert F.mom_12_1(inputs(closes=closes[:100])) is None


def test_growth_from_year_to_date_reports():
    pts = []
    for y in range(2023, 2027):
        for m, v in ((3, 10), (6, 20), (9, 30), (12, 40)):
            if date(y, m, 28) > D:
                break
            bump = 5 if (y, m) == (2026, 6) else 0
            pts.append(P(date(y, m, 30 if m in (6, 9) else 31), m, v + (y - 2023) + bump))
    q = F.single_quarters(pts)
    assert q[date(2026, 6, 30)] == pytest.approx(20 + 3 + 5 - (10 + 3))
    x = inputs({"net_income": pts})
    assert F.earn_accel(x) is not None
    assert F.analyst_up(x) is None and F.inst_13f(x) is None


def test_every_factor_has_a_family_and_a_name():
    assert sum(len(v) for v in F.FAMILIES.values()) == 20
    assert set(F.NAMES) == set(F.FUNCS)
    assert F.active({"families": ["value", "low_risk"]}) == ["ep", "ebit_ev", "net_payout", "bp", "low_vol", "low_beta", "low_leverage"]


# ---- scoring -------------------------------------------------------------------------------------------

def test_winsorize_and_industry_z():
    vals = {str(i): float(i) for i in range(100)}
    vals["99"] = 1e9
    w = scoring.winsorize(vals)
    assert w["99"] == 98.0
    z = scoring.industry_z({"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "x": 100}, {k: "A" for k in "abcde"} | {"x": "B"})
    assert fmean(z[k] for k in "abcde") == pytest.approx(0)
    assert z["x"] > 1                                          # small industry scaled against the whole pool


def test_size_neutral_removes_size_from_the_score():
    mcap = {str(i): math.exp(i) for i in range(30)}
    z = {str(i): i / 10 + (1 if i % 2 else -1) for i in range(30)}
    r = scoring.size_neutral(z, mcap)
    xs = [math.log(mcap[k]) for k in r]
    mx, my = fmean(xs), fmean(r.values())
    assert sum((x - mx) * (v - my) for x, v in zip(xs, r.values())) == pytest.approx(0, abs=1e-6)
    assert r["1"] > r["2"]


def section(allowed=None, n=20):
    raw = {f"S{i}": {"ep": float(i), "bp": float(i), "net_payout": None, "ebit_ev": float(i),
                     "low_vol": float(-i), "low_beta": None, "low_leverage": None} for i in range(n)}
    raw["S0"]["bp"] = raw["S0"]["ebit_ev"] = None                 # misses 3 of 4 value factors
    return scoring.score("us", D, raw, ["value", "low_risk"], {s: f"I{int(s[1:]) % 3}" for s in raw},
                         {s: 1e9 for s in raw}, allowed)


def test_score_marks_missing_family_and_stays_unproven_until_gates():
    sec = section()
    assert not sec.proven
    assert sec.dropped == {"net_payout": "有效数据只有 0 个", "low_beta": "有效数据只有 0 个", "low_leverage": "有效数据只有 0 个"}
    s0 = next(r for r in sec.rows if r.symbol == "S0")
    assert s0.families["value"] == 0.0 and "value 缺数据" in s0.flags
    assert {r.symbol for r in sec.rows} == {f"S{i}" for i in range(20)}
    assert sec.rows[0].composite >= sec.rows[-1].composite
    assert sec.to_json()["rows"][0]["symbol"] == sec.rows[0].symbol


def test_only_gate_passed_factors_enter_the_composite():
    sec = section(allowed={"ep"})
    assert sec.proven and sec.used == ["ep"]
    assert sec.dropped["low_vol"] == "未过关卡"
    assert set(sec.rows[0].families) == {"value"}
    empty = section(allowed=set())
    assert not empty.proven and all(r.composite == 0 for r in empty.rows)


def test_run_scores_the_pool_and_keeps_it_for_the_desk():
    s = Store()
    c = config.load()
    for i in range(12):
        sym = f"S{i:02d}"
        pit.add_listing(s, "us", sym, date(2000, 1, 3), "USD", "test")
        rows = [pit.PriceRow(sym, D - timedelta(days=29 - k), 50.0 + i, 50.0 + i, 50.0 + i, 1000, 1e9, 1.0, 1e8 * (i + 1))
                for k in range(30)]
        pit.add_prices(s, "us", rows, "test")
        for f, v in (("current_assets", 60), ("current_liabilities", 30), ("total_assets", 100), ("total_liabilities", 40),
                     ("retained_earnings", 30), ("equity", 60 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 12, 31), 0, f, float(v), date(2026, 3, 1))], "test")
        for f, v in (("ebit", 12.0 + i), ("revenue", 110.0), ("net_income", 8.0 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 12, 31), 12, f, v, date(2026, 3, 1))], "test")
    pool = universe.hard_filters(s, c, "us", D, research_only=set())
    assert len(pool.passed) == 12
    sec = scoring.run(s, c, "us", D, pool)
    assert "ep" in sec.used and not sec.proven
    assert s.get("selection:scores:us")["rows"][0]["symbol"] == sec.rows[0].symbol
