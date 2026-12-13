from datetime import date, datetime, time, timedelta

import pytest

from fanren.core.scheduler import tick
from fanren.markets import load_market
from fanren.selection import config, jobs, paper, pit, portfolio
from fanren.store import Store

D = date(2026, 6, 30)


def cfg():
    c = config.load()
    return {**c, "markets": {k: dict(v) for k, v in c["markets"].items()}, "portfolio": dict(c["portfolio"])}


def info(n=60, industries=8, group=None):
    out = {}
    for i in range(n):
        out[f"S{i:02d}"] = {"close": 10.0, "lot_size": 100, "mcap": 1e9 * (n - i), "industry": f"I{i % industries}",
                            "group_id": (group or {}).get(f"S{i:02d}", ""), "currency": "CNY"}
    return out


def ranked(n=60):
    return [f"S{i:02d}" for i in range(n)]


def build(prev=None, **kw):
    inf = kw.pop("info", None) or info()
    return portfolio.build(Store(), kw.pop("cfg", None) or cfg(), "cn_a", D, kw.pop("ranked", None) or ranked(),
                           inf, prev or {}, kw.pop("capital", 1e6), **kw)


def test_fresh_portfolio_has_hold_n_names_in_lots_under_the_caps():
    p = build()
    assert len(p.weights) == 25
    assert max(p.weights.values()) <= 0.05 + 1e-9
    assert all(q % 100 == 0 for q in p.shares.values())
    assert all(t["side"] == "buy" and t["reason"] == "新进" for t in p.trades)
    assert 0 <= p.cash < 0.01
    assert "规模" in p.checks


def test_inverse_vol_tilt_stays_in_band_and_half_verdict_halves():
    vols = {s: 0.2 if int(s[1:]) % 2 else 0.6 for s in ranked()}
    p = build(vols=vols, verdicts={"S01": "half"})
    eq = 1 / 25
    calm, wild = p.weights["S03"], p.weights["S02"]
    assert calm > wild and calm <= 0.05 + 1e-9 and wild >= 0.5 * eq * 0.95
    assert p.weights["S01"] == pytest.approx(p.weights["S03"] / 2, rel=0.05)


def test_buffer_keeps_holdings_within_twice_hold_n_and_sells_the_rest():
    p = build(prev={"S40": 2000, "S55": 2000})
    assert "S40" in p.weights
    sell = next(t for t in p.trades if t["symbol"] == "S55")
    assert sell["side"] == "sell" and sell["reason"] == "排名跌出前 50"


def test_forced_sells_vetoes_and_drawdown_review():
    p = build(prev={"GONE": 1000, "S00": 1000, "S01": 1000}, verdicts={"S00": "veto"}, entries={"S01": 20.0})
    assert p.forced == {"GONE": "已不在股票池（硬过滤剔除或退市）", "S00": "AI 团队有证据否决"}
    assert "S00" not in p.weights and p.review == ["S01"]
    assert any(t["symbol"] == "GONE" and t["side"] == "sell" for t in p.trades)


def test_one_name_per_company_group():
    p = build(info=info(group={"S00": "G1", "S01": "G1"}))
    assert "S00" in p.weights and "S01" not in p.weights and "S25" in p.weights


def test_industry_cap_moves_excess_to_cash():
    inf = info()
    for s in ranked()[:30]:
        inf[s]["industry"] = "HOT"
        inf[s]["mcap"] = 1e6
    p = build(info=inf)
    hot = sum(w for s, w in p.weights.items() if inf[s]["industry"] == "HOT")
    assert hot <= 0.25 + 1e-9 and p.cash > 0.5


def test_turnover_is_limited_when_the_whole_list_changes():
    prev = {f"S{i:02d}": 4000 for i in range(70, 95)}
    inf = info(100)
    p = build(prev=prev, info=inf, ranked=ranked(100))
    bought = sum(t["qty"] * 10 for t in p.trades if t["side"] == "buy") / 1e6
    assert bought <= 0.31 and "本月只走" in p.checks["换手"]


def test_small_trades_below_min_trade_are_skipped():
    p0 = build()
    prev = dict(p0.shares)
    prev["S00"] += 100                      # 1,000 yuan off target: below the 5,000 minimum
    p = build(prev=prev)
    assert not any(t["symbol"] == "S00" for t in p.trades)


def test_cap_single_water_fills():
    w = portfolio._cap_single({"a": 0.5, "b": 0.3, "c": 0.2}, 0.4)
    assert w["a"] == pytest.approx(0.4) and sum(w.values()) == pytest.approx(1.0)
    w = portfolio._cap_single({"a": 0.5, "b": 0.5}, 0.3)
    assert w == {"a": 0.3, "b": 0.3}


# ---- simulated book -------------------------------------------------------------------------------------

def test_paper_book_trades_at_close_marks_with_adjusted_prices_and_handles_delisting():
    s = Store()
    for sym in ("A", "B"):
        pit.add_listing(s, "us", sym, date(2000, 1, 3), "USD", "t", delisted=date(2026, 7, 2) if sym == "B" else None,
                        delist_price=5.0 if sym == "B" else None)
    pit.add_prices(s, "us", [pit.PriceRow("A", D, 10, 10, 10, 1, 1), pit.PriceRow("B", D, 10, 10, 10, 1, 1),
                             pit.PriceRow("A", date(2026, 7, 1), 10, 10, 10, 1, 1, adj_factor=1.1)], "t")
    plan = portfolio.Plan("us", D, {}, {}, [{"symbol": "A", "side": "buy", "qty": 100, "reason": ""},
                                            {"symbol": "B", "side": "buy", "qty": 100, "reason": ""}], 0.0)
    assert paper.apply(s, "us", plan, 0, 10000) == {"done": 2, "skipped": 0}
    assert paper.mark(s, "us", D, 10000)["nav"][-1] == ["2026-06-30", 10000.0]
    st = paper.mark(s, "us", date(2026, 7, 1), 10000)
    assert paper.nav(st) == pytest.approx(8000 + 1100 + 1000)          # A's dividend/split factor counted
    st = paper.mark(s, "us", date(2026, 7, 2), 10000)
    assert "B" not in st["holdings"] and st["cash"] == pytest.approx(8500)
    assert paper.drawdown(st) < 0


# ---- the daily job --------------------------------------------------------------------------------------

def seed(s, n=12, start=date(2026, 1, 5), days=190):
    ds = [start + timedelta(days=i) for i in range(days) if (start + timedelta(days=i)).weekday() < 5]
    for i in range(n):
        sym = f"S{i:02d}"
        pit.add_listing(s, "us", sym, date(2000, 1, 3), "USD", "t")
        pit.add_industry(s, "us", sym, f"I{i % 3}", date(2000, 1, 1), None, "gics", "t")
        pit.add_prices(s, "us", [pit.PriceRow(sym, d, 50.0, 50.0, 50.0, 1000, 1e9, 1.0, 1e8 * (i + 1)) for d in ds], "t")
        for f, v in (("current_assets", 60), ("current_liabilities", 30), ("total_assets", 100),
                     ("total_liabilities", 40), ("retained_earnings", 30), ("equity", 60 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 12, 31), 0, f, float(v), date(2026, 2, 1))], "t")
        for f, v in (("ebit", 12.0 + i), ("revenue", 110.0), ("net_income", 8.0 + i)):
            pit.add_financials(s, "us", [pit.FinRow(sym, date(2025, 12, 31), 12, f, v, date(2026, 2, 1))], "t")
    return ds


def us_plugin():
    p = load_market("us")
    p.apply_calendar(2026, [])
    return p


def test_job_without_data_says_so():
    assert jobs.run_day(Store(), us_plugin(), "us", D) == "无选股数据：时点数据还没导入"


def test_month_end_without_proven_factors_scores_but_buys_nothing():
    s = Store()
    seed(s)
    out = jobs.run_day(s, us_plugin(), "us", D, research_only=set())
    assert "只出分数不建仓" in out
    assert s.get("selection:scores:us")["proven"] is False
    assert not paper.state(s, "us", 150000)["holdings"]
    assert s.get("selection:pool:us")["passed"] == 12


def test_month_end_with_a_proven_factor_builds_the_shadow_list_only():
    s = Store()
    seed(s)
    s.put("selection:gates:us", {"ep": {"all_passed": True, "decay": None}})
    out = jobs.run_day(s, us_plugin(), "us", D, research_only=set())
    assert "月末换仓：12 只" in out and "影子名单" in out
    specs = s.get("selection:shadow_universe:us")
    assert len(specs) == 12 and specs[0]["source"] == "selection" and specs[0]["currency"] == "USD"
    assert s.get("equity_universe:us") is None                      # shadow: the trading desk is untouched
    assert len(paper.state(s, "us", 150000)["holdings"]) == 12
    assert jobs.run_day(s, us_plugin(), "us", date(2026, 6, 29), research_only=set()).startswith("股票池 12 只")


def test_event_sale_when_a_holding_leaves_the_pool():
    s = Store()
    seed(s)
    s.put("selection:gates:us", {"ep": {"all_passed": True, "decay": None}})
    jobs.run_day(s, us_plugin(), "us", date(2026, 5, 29), research_only=set())
    pit.add_status(s, "us", "S05", "investigation", date(2026, 6, 1), None, "t")
    out = jobs.run_day(s, us_plugin(), "us", date(2026, 6, 1), research_only=set())
    assert "事件卖出 1 只" in out and "S05" not in paper.state(s, "us", 150000)["holdings"]


def test_runner_schedules_one_selection_job_per_equity_market(tmp_path):
    from fanren.run import Runner
    r = Runner(Store(tmp_path / "x.sqlite"), tmp_path)
    js = [j for j in r.jobs() if j.name.endswith(".selection")]
    assert sorted(j.name for j in js) == ["cn_a.selection", "hk.selection", "us.selection"]
    assert all(j.at == time(17, 20) and j.catch_up for j in js)
    r.plugins["us"].apply_calendar(2026, [])
    res, = tick(r.store, [j for j in js if j.name == "us.selection"], datetime.combine(D, time(17, 21), r.plugins["us"].tz))
    assert res.status == "ran" and "无选股数据" in res.detail
