import random
from datetime import date, timedelta

import pytest

from fanren.research.book import HoldoutAlreadyUsed
from fanren.selection import config, pit, xgates
from fanren.selection.xgates import Panel, Rules, Section
from fanren.store import Store

D0 = date(2020, 1, 31)


def synthetic(months=72, names=150, edge=0.012, seed=1, delisted_data=True):
    rng = random.Random(seed)
    secs = []
    for m in range(months):
        sig = {f"S{i:03d}": rng.gauss(0, 1) for i in range(names)}
        fwd = {s: edge * v + rng.gauss(0, 0.05) for s, v in sig.items()}
        ind = {s: f"I{int(s[1:]) % 5}" for s in sig}
        extra = {s: {"ebit_ev": rng.random(), "roc": rng.random(), "low_vol": -rng.random(),
                     "net_payout": rng.random(), "mom_12_1": rng.random()} for s in sig}
        secs.append(Section(D0 + timedelta(days=30 * m), sig, fwd, ind, None, extra))
    return Panel("us", secs, pit=True, delisted_data=delisted_data)


def gates(res):
    return {g.code: g.passed for g in res.gates}


def test_a_real_edge_passes_every_gate():
    res = xgates.run(synthetic(), "edge", Rules(random_runs=50), 0.0005, 1, lambda: None)
    assert all(gates(res).values()), xgates_format(res)
    assert res.tier == "formal" and res.all_passed
    assert set(res.baselines) == {"index", "ew_pool", "magic_formula", "conservative", "factor"}
    assert res.baselines["factor"] > res.baselines["ew_pool"]


def xgates_format(res):
    return "\n".join(f"{g.code} {g.passed} {g.value}" for g in res.gates)


def test_noise_is_rejected():
    res = xgates.run(synthetic(edge=0.0), "noise", Rules(random_runs=50), 0.0005, 1, lambda: None)
    assert res.tier != "formal" and not gates(res)["G6"]


def test_too_few_sections_fail_g2_and_unproven_panels_fail_g1():
    p = synthetic(months=40)
    p.pit = False
    g = gates(xgates.run(p, "short", Rules(random_runs=10), 0.0005, 1, lambda: None))
    assert g["G1"] is False and g["G2"] is False


def test_survivorship_caps_tier_at_observation_but_keeps_the_verdict():
    res = xgates.run(synthetic(delisted_data=False), "edge", Rules(random_runs=50), 0.0005, 1, lambda: None)
    assert res.all_passed and res.tier == "observation"


def test_holdout_can_be_opened_once():
    def used():
        raise HoldoutAlreadyUsed("x")
    res = xgates.run(synthetic(), "edge", Rules(random_runs=10), 0.0005, 1, used)
    assert gates(res)["G4"] is False and res.tier != "formal"


def test_cscv_pbo():
    rng = random.Random(3)
    noise = [[rng.gauss(0, 1) for _ in range(64)] for _ in range(6)]
    assert 0.2 < xgates.cscv_pbo(noise) < 0.8
    best = [[0.5 + rng.gauss(0, 0.1) for _ in range(64)]] + [[rng.gauss(0, 0.1) for _ in range(64)] for _ in range(5)]
    assert xgates.cscv_pbo(best) == 0.0
    assert xgates.cscv_pbo([[1.0] * 5, [2.0] * 5]) is None


def test_quintiles_and_rank_ic():
    sec = Section(D0, {f"S{i}": float(i) for i in range(20)}, {f"S{i}": i / 100 for i in range(20)})
    q = xgates.quintiles(sec)
    assert [len(x) for x in q] == [4] * 5 and q[4][-1] == "S19"
    assert xgates.rank_ic(sec) == pytest.approx(1.0)


def test_month_ends():
    days = [date(2026, 1, 29), date(2026, 1, 30), date(2026, 2, 2), date(2026, 2, 27), date(2026, 3, 2)]
    assert xgates.month_ends(days) == [date(2026, 1, 30), date(2026, 2, 27)]


def test_forward_return_counts_delisting():
    s = Store()
    pit.add_listing(s, "us", "BUST", date(2010, 1, 4), "USD", "test", delisted=date(2026, 2, 15), delist_price=0)
    pit.add_prices(s, "us", [pit.PriceRow("BUST", date(2026, 1, 30), 10, 10, 10, 1, 1)], "test")
    assert xgates.forward_return(s, "us", "BUST", date(2026, 1, 30), date(2026, 2, 27)) == -1.0
    pit.add_listing(s, "us", "BUY", date(2010, 1, 4), "USD", "test", delisted=date(2026, 2, 15), delist_price=12.5)
    pit.add_prices(s, "us", [pit.PriceRow("BUY", date(2026, 1, 30), 10, 10, 10, 1, 1)], "test")
    assert xgates.forward_return(s, "us", "BUY", date(2026, 1, 30), date(2026, 2, 27)) == pytest.approx(0.25)


def seed_store(n=12):
    s = Store()
    start = date(2025, 10, 1)
    days = [start + timedelta(days=i) for i in range(150)]
    for i in range(n):
        sym = f"S{i:02d}"
        pit.add_listing(s, "us", sym, date(2000, 1, 3), "USD", "test")
        pit.add_industry(s, "us", sym, f"I{i % 3}", date(2000, 1, 1), None, "gics", "test")
        px = [50.0 * (1 + 0.001 * i) ** k for k in range(len(days))]
        pit.add_prices(s, "us", [pit.PriceRow(sym, d, p, p, p, 1000, 1e9, 1.0, 1e8 * (i + 1)) for d, p in zip(days, px)], "test")
        for f, v in (("current_assets", 60), ("current_liabilities", 30), ("total_assets", 100), ("total_liabilities", 40),
                     ("retained_earnings", 30), ("equity", 60 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 6, 30), 0, f, float(v), date(2025, 8, 1))], "test")
        for f, v in (("ebit", 12.0 + i), ("revenue", 110.0), ("net_income", 8.0 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 6, 30), 12, f, v, date(2025, 8, 1))], "test")
    pit.add_index(s, "us", "SPX", [(d, 100 + k) for k, d in enumerate(days)], "test")
    return s


def test_build_panel_from_the_point_in_time_store_and_record_the_verdict():
    s = seed_store()
    c = config.load()
    p = xgates.build_panel(s, c, "us", date(2025, 11, 1), date(2026, 1, 31), xgates.factor_signal("ep"), research_only=set())
    assert p.pit and not p.delisted_data
    # January's month end has no later month end in the data yet, so it has no forward return
    assert [sec.day for sec in p.sections] == [date(2025, 11, 30), date(2025, 12, 31)]
    first = p.sections[0]
    assert len(first.fwd) == 12 and first.bench == pytest.approx(191 / 160 - 1)
    assert first.fwd["S11"] > first.fwd["S00"] and len(first.signal) == 12
    res = xgates.evaluate(s, c, "us", "ep", p, date(2026, 2, 2))
    assert res.tier == "rejected"                                   # two sections are far too few
    v = s.get("selection:gates:us")["ep"]
    assert v["gates"][1]["code"] == "G2" and v["gates"][1]["passed"] is False
    assert s.db.execute("SELECT market, tier FROM trials").fetchall() == [("us:selection", "rejected")]
    assert xgates.allowed(s, "us") == set()
    s.put("selection:gates:us", {"ep": {"all_passed": True, "decay": None}, "bp": {"all_passed": True, "decay": "衰减：x"}})
    assert xgates.allowed(s, "us") == {"ep"}
