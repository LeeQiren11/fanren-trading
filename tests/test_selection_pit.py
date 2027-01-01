from datetime import date, timedelta

import pytest

from fanren.selection import config, forensic, ingest, pit, universe
from fanren.store import Store

D = date(2026, 6, 30)


def fin(store, market, sym, pe, months, field, value, ann=None, source="test"):
    return pit.add_financials(store, market, [pit.FinRow(sym, pe, months, field, value, ann)], source)


def test_first_reported_value_wins_and_restatement_is_kept_aside():
    s = Store()
    assert fin(s, "us", "AAA", date(2025, 12, 31), 12, "net_income", 100.0, date(2026, 2, 20)) == (1, 0)
    assert fin(s, "us", "AAA", date(2025, 12, 31), 12, "net_income", 80.0, date(2026, 5, 1)) == (0, 1)
    pts = pit.financials(s, "us", "AAA", D)["net_income"]
    assert [p.value for p in pts] == [100.0]
    assert s.db.execute("SELECT COUNT(*) FROM sel_restatements").fetchone()[0] == 1


def test_number_is_usable_only_from_the_day_after_announcement():
    s = Store()
    fin(s, "us", "AAA", date(2025, 12, 31), 12, "revenue", 10.0, date(2026, 2, 20))
    assert pit.financials(s, "us", "AAA", date(2026, 2, 20)) == {}
    assert pit.financials(s, "us", "AAA", date(2026, 2, 21))["revenue"][0].estimated is False


def test_missing_announcement_uses_legal_deadline_and_is_marked_estimated():
    s = Store()
    fin(s, "cn_a", "600000", date(2025, 12, 31), 12, "revenue", 10.0)        # annual: 4 months
    fin(s, "cn_a", "600000", date(2026, 3, 31), 3, "revenue", 3.0)           # quarter: 2-month bound
    assert "revenue" not in pit.financials(s, "cn_a", "600000", date(2026, 4, 30))
    pts = pit.financials(s, "cn_a", "600000", date(2026, 5, 3))["revenue"]
    assert [p.months for p in pts] == [12] and pts[0].estimated
    assert len(pit.financials(s, "cn_a", "600000", date(2026, 6, 2))["revenue"]) == 2


def P(end, months, value):
    return pit.Point(end, months, value, end, False)


def test_ttm_annual_ytd_and_discrete_quarters():
    assert pit.ttm([P(date(2025, 12, 31), 12, 100.0)]) == (100.0, date(2025, 12, 31))
    ytd = [P(date(2025, 12, 31), 12, 100.0), P(date(2025, 9, 30), 9, 70.0), P(date(2026, 9, 30), 9, 85.0)]
    assert pit.ttm(ytd) == (115.0, date(2026, 9, 30))
    q = [P(date(2025, 12, 31), 3, 1.0), P(date(2026, 3, 31), 3, 2.0), P(date(2026, 6, 30), 3, 3.0), P(date(2026, 9, 30), 3, 4.0)]
    assert pit.ttm(q) == (10.0, date(2026, 9, 30))
    assert pit.ttm(q[1:]) is None                          # never guess a missing quarter
    us = [P(date(2025, 9, 27), 12, 400.0), P(date(2024, 12, 28), 3, 120.0), P(date(2025, 12, 27), 3, 130.0)]
    assert pit.ttm(us) == (410.0, date(2025, 12, 27))      # 52/53-week year ends near the month end


def test_delisted_names_stay_in_past_universes():
    s = Store()
    pit.add_listing(s, "us", "GONE", date(2010, 1, 4), "USD", "test", delisted=date(2020, 3, 2), delist_price=0)
    pit.add_listing(s, "us", "LIVE", date(2015, 1, 5), "USD", "test")
    assert [r["symbol"] for r in pit.listed_on(s, "us", date(2019, 1, 2))] == ["GONE", "LIVE"]
    assert [r["symbol"] for r in pit.listed_on(s, "us", date(2021, 1, 4))] == ["LIVE"]


def test_status_industry_and_tags_are_read_for_that_day():
    s = Store()
    pit.add_status(s, "cn_a", "000001", "st", date(2024, 5, 1), date(2025, 4, 30), "test")
    pit.add_industry(s, "cn_a", "000001", "银行", date(2020, 1, 1), date(2024, 12, 31), "sw1", "test")
    pit.add_industry(s, "cn_a", "000001", "非银金融", date(2025, 1, 1), None, "sw1", "test")
    assert pit.status_on(s, "cn_a", "000001", date(2024, 6, 1)) == {"st"}
    assert pit.status_on(s, "cn_a", "000001", date(2025, 6, 1)) == set()
    assert pit.industry_on(s, "cn_a", "000001", date(2024, 6, 1)) == "银行"
    assert pit.industry_on(s, "cn_a", "000001", date(2025, 6, 1)) == "非银金融"


def test_writers_require_a_source_and_valid_prices():
    s = Store()
    with pytest.raises(ValueError):
        pit.add_listing(s, "us", "X", date(2020, 1, 1), "USD", "")
    with pytest.raises(ValueError):
        pit.add_prices(s, "us", [pit.PriceRow("X", D, -1.0, 1, 1, 1, 1)], "test")


def test_altman_and_beneish_known_values():
    z = forensic.altman_original(wc=20, re=30, ebit=10, mve=100, tl=50, sales=120, ta=100)
    assert z == pytest.approx(1.2 * .2 + 1.4 * .3 + 3.3 * .1 + 0.6 * 2 + 1.0 * 1.2)
    assert forensic.altman_em(wc=-30, re=-40, ebit=-5, book_equity=10, tl=90, ta=100) < 1.1
    assert forensic.altman_original(1, 1, 1, 1, 0, 1, 1) is None
    y = forensic.Year(100, 60, 10, 40, 30, 0, 100, 5, 10, 20, 10, 8, 8)
    assert forensic.beneish(y, y) == pytest.approx(-4.84 + 0.920 + 0.528 + 0.404 + 0.892 + 0.115 - 0.172 - 0.327)
    hot = forensic.Year(150, 80, 40, 60, 30, 0, 120, 5, 10, 30, 20, 20, 2)   # receivables jump, accruals
    assert forensic.beneish(hot, y) > -1.78
    assert forensic.is_financial("银行") and not forensic.is_financial("食品饮料")


# ---- hard filters --------------------------------------------------------------------------------------

def bars(s, market, sym, close, amount, shares, n=30, end=D, source="test", suspended_last=False):
    rows = []
    d = end - timedelta(days=n - 1)
    for i in range(n):
        rows.append(pit.PriceRow(sym, d + timedelta(days=i), close, close, close, 1000, amount, 1.0, shares,
                                 suspended=suspended_last and i == n - 1))
    pit.add_prices(s, market, rows, source)


def healthy(s, market, sym, pe=date(2025, 12, 31)):
    for f, v in (("current_assets", 60), ("current_liabilities", 30), ("total_assets", 100), ("total_liabilities", 40),
                 ("retained_earnings", 30), ("equity", 60)):
        fin(s, market, sym, pe, 0, f, float(v), date(2026, 3, 1))
    for f, v in (("ebit", 12.0), ("revenue", 110.0)):
        fin(s, market, sym, pe, 12, f, v, date(2026, 3, 1))


def cn(s, sym, *, listed=date(2015, 1, 5), board="main", close=10.0, amount=1e8, shares=1e9, source="test"):
    pit.add_listing(s, "cn_a", sym, listed, "CNY", source, board=board, lot_size=100)
    pit.add_industry(s, "cn_a", sym, "食品饮料", date(2010, 1, 1), None, "sw1", "test")
    bars(s, "cn_a", sym, close, amount, shares, source=source)
    healthy(s, "cn_a", sym)


def cfg(**over):
    c = config.load()
    c = {**c, "markets": {k: dict(v) for k, v in c["markets"].items()}}
    for k, v in over.items():
        c[k] = v
    return c


def test_cn_hard_filters_with_reasons():
    s = Store()
    for i in range(10):
        cn(s, f"60000{i}", shares=1e9 * (i + 1))
    pit.add_status(s, "cn_a", "600009", "st", date(2026, 1, 1), None, "test")
    cn(s, "300001", listed=D - timedelta(days=100), shares=5e10)
    cn(s, "830001", board="bse", shares=5e10)
    cn(s, "600100", amount=1e6, shares=5e10)
    cn(s, "600200", shares=5e10)
    fin(s, "cn_a", "600200", date(2026, 3, 31), 0, "retained_earnings", -500.0, date(2026, 4, 25))
    pool = universe.hard_filters(s, cfg(), "cn_a", D, research_only=set())
    r = pool.removed
    assert r["600009"].startswith("状态排除")
    assert r["300001"].startswith("上市太短")
    assert r["830001"].startswith("板块不符")
    assert r["600100"].startswith("成交太少")
    assert r["600200"].startswith("财务困境")
    assert r["600000"].startswith("市值太小")                    # smallest 30% of what is left
    assert "600008" in pool.passed and pool.info["600008"]["lot_size"] == 100
    assert set(pool.passed) | set(r) == {row["symbol"] for row in pit.listed_on(s, "cn_a", D)}
    assert pool.counts()["市值太小"] >= 1


def test_research_only_data_is_refused_unless_jay_allowed_it_for_paper():
    s = Store()
    cn(s, "600000", source="akshare:stock_zh_a_hist")
    off = universe.hard_filters(s, cfg(allow_research_data_for_paper=False), "cn_a", D, research_only={"akshare"})
    assert off.removed["600000"].startswith("数据只限研究")
    on = universe.hard_filters(s, cfg(allow_research_data_for_paper=True), "cn_a", D, research_only={"akshare"})
    assert "600000" not in on.removed or not on.removed["600000"].startswith("数据只限研究")


def test_us_top_by_mcap_and_min_price():
    s = Store()
    c = cfg()
    c["markets"]["us"]["top_by_mcap"] = 2
    for i, sym in enumerate(("AAA", "BBB", "CCC", "PENNY")):
        pit.add_listing(s, "us", sym, date(2000, 1, 3), "USD", "test")
        bars(s, "us", sym, 3.0 if sym == "PENNY" else 50.0, 1e9, 1e8 * (i + 1))
        healthy(s, "us", sym)
    pool = universe.hard_filters(s, c, "us", D, research_only=set())
    assert pool.removed["PENNY"].startswith("价格太低")
    assert pool.removed["AAA"].startswith("市值太小")
    assert sorted(pool.passed) == ["BBB", "CCC"]


def test_hk_needs_connect_tag_and_waits_after_resumption():
    s = Store()
    for sym in ("00001", "00002", "00003"):
        pit.add_listing(s, "hk", sym, date(2005, 1, 3), "HKD", "test", lot_size=500)
        bars(s, "hk", sym, 20.0, 1e8, 1e9)
        healthy(s, "hk", sym)
    pit.add_tag(s, "hk", "00001", "connect", date(2014, 11, 17), None, "test")
    pit.add_tag(s, "hk", "00002", "connect", date(2014, 11, 17), None, "test")
    pit.add_status(s, "hk", "00002", "suspended", date(2026, 3, 1), D - timedelta(days=5), "test")
    c = cfg()
    c["markets"]["hk"]["drop_smallest_share"] = 0
    pool = universe.hard_filters(s, c, "hk", D, research_only=set())
    assert pool.removed["00003"].startswith("不在范围")
    assert pool.removed["00002"].startswith("复牌不久")
    assert pool.passed == ["00001"] and pool.info["00001"]["lot_size"] == 500


# ---- loaders -------------------------------------------------------------------------------------------

FACTS = {"facts": {
    "us-gaap": {
        "Revenues": {"units": {"USD": [
            {"start": "2025-01-01", "end": "2025-12-31", "val": 1000, "form": "10-K", "filed": "2026-02-20"},
            {"start": "2025-01-01", "end": "2025-12-31", "val": 990, "form": "10-K", "filed": "2027-02-19"},
            {"start": "2026-01-01", "end": "2026-03-31", "val": 260, "form": "10-Q", "filed": "2026-05-01"},
            {"start": "2025-01-01", "end": "2025-12-31", "val": 1000, "form": "8-K", "filed": "2026-01-30"},
        ]}},
        "Assets": {"units": {"USD": [{"end": "2025-12-31", "val": 5000, "form": "10-K", "filed": "2026-02-20"}]}},
    },
    "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [
        {"end": "2026-02-10", "val": 1e9, "filed": "2026-02-20"}]}}},
}}


def test_edgar_facts_are_point_in_time_and_first_filed_wins():
    rows = ingest.edgar_rows(FACTS, "AAA")
    rev = [(r.period_end, r.months, r.value, r.announced) for r in rows if r.field == "revenue"]
    assert (date(2025, 12, 31), 12, 1000.0, date(2026, 2, 20)) in rev        # 8-K ignored, later 10-K comparative ignored
    assert (date(2026, 3, 31), 3, 260.0, date(2026, 5, 1)) in rev
    assert [(r.months, r.value) for r in rows if r.field == "total_assets"] == [(0, 5000.0)]
    assert ingest.edgar_shares(FACTS) == [(date(2026, 2, 10), 1e9, date(2026, 2, 20))]
    s = Store()
    assert ingest.load_edgar(s, "AAA", FACTS) == (3, 0)


def test_akshare_mappers_reject_missing_columns_and_read_ytd_reports():
    rows = [{"日期": "2026-06-30", "收盘": "10.5", "最高": "10.8", "最低": "10.1", "成交量": "12000", "成交额": "12600000"}]
    p = ingest.akshare_prices(rows, "600000", shares=1e9)[0]
    assert p.volume == 1_200_000 and p.amount == 12_600_000 and p.mcap == 10.5e9
    with pytest.raises(ValueError):
        ingest.akshare_prices([{"日期": "2026-06-30"}], "600000")
    rep = [{"报告日": "20260331", "营业总收入": "300", "资产总计": "9000", "公告日期": "2026-04-28", "净利润": "--"}]
    out = {(r.field, r.months): r for r in ingest.akshare_financials(rep, "600000")}
    assert out[("revenue", 3)].announced == date(2026, 4, 28)
    assert out[("total_assets", 0)].value == 9000.0 and ("net_income", 3) not in out


def test_config_has_every_market_and_reads_research_only_providers():
    c = config.load()
    assert set(c["markets"]) == set(config.MARKETS)
    assert c["shadow"] is True
    assert c["markets"]["us"]["delisted_data"] is False
    assert {"akshare", "yfinance", "edgartools", "edgar", "easyquotation"} <= config.research_only_providers()
