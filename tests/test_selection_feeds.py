"""Daily data import for stock selection (fanren.selection.feeds), with fake AKShare / SEC sources."""
from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta

from fanren.selection import feeds, jobs, pit
from fanren.store import Store

D1, D2 = date(2026, 6, 1), date(2026, 6, 2)


def S(**kw) -> dict:
    s = feeds.settings()
    s.update({"akshare": True, "edgar": False, "identity": "", "pace_seconds": 0, "easyquotation": False})
    s.update(kw)
    return s


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


def spot_row(code, name, close, prev, vol, amt, mcap=None):
    return {"序号": 1, "代码": code, "名称": name, "最新价": close, "昨收": prev, "最高": close, "最低": close,
            "成交量": vol, "成交额": amt, "总市值": mcap if mcap is not None else float("nan")}


class FakeAK:
    """Only the functions a test sets exist, like an AKShare build that lacks some."""

    def __init__(self, **tables):
        self.calls = []
        for name, value in tables.items():
            setattr(self, name, self._fn(name, value))

    def _fn(self, name, value):
        def f(**kw):
            self.calls.append((name, kw))
            if isinstance(value, Exception):
                raise value
            return value(**kw) if callable(value) else value
        return f


def cn_tables(close=10.0, prev=10.0, day=D1):
    return dict(
        stock_zh_a_spot_em=[spot_row("600000", "浦发银行", close, prev, 1000, 1e8, 3e10),
                            spot_row("300001", "特锐德", 12.0, 10.0, 500, 6e7, 1.2e10),   # +20%: limit up
                            spot_row("000002", "*ST万科", 3.0, 3.0, 800, 2e7, 3e9),
                            spot_row("900901", "云赛B股", 0.5, 0.5, 100, 5e4, 1e8),       # B share: skipped
                            spot_row("600001", "停牌股", 5.0, 5.0, 0, 0, 5e9),            # no trade: skipped
                            spot_row("600004", "退市海越", 0.3, 0.31, 100, 3e3, 1e8)],     # in the delisting period
        stock_zh_a_st_em=[{"代码": "000002", "名称": "*ST万科"}, {"代码": "600003", "名称": "ST东北高"}],
        stock_zh_a_stop_em=[{"代码": "600001", "名称": "停牌股"}],
        stock_info_sh_name_code=lambda symbol: [{"证券代码": "600000", "证券简称": "浦发银行", "上市日期": "1999-11-10"},
                                                {"证券代码": "600001", "证券简称": "停牌股", "上市日期": "2000-01-04"}]
        if symbol == "主板A股" else [],
        stock_info_sz_name_code=[{"板块": "主板", "A股代码": "000002", "A股简称": "*ST万科", "A股上市日期": "1991-01-29"},
                                 {"板块": "创业板", "A股代码": "300001", "A股简称": "特锐德", "A股上市日期": "2009-10-30"}],
        stock_info_bj_name_code=[],
        stock_info_sh_delist=[{"公司代码": "600087", "公司简称": "退市长油", "上市日期": "1997-06-12", "暂停上市日期": "2016-06-05"}],
        stock_info_sz_delist=[],
        stock_lrb_em=lambda date: [{"股票代码": "600000", "净利润": 1.0, "公告日期": "2026-04-28"}] if date == "20260331" else [],
        stock_balance_sheet_by_report_em=lambda symbol: [
            {"REPORT_DATE": "2026-03-31 00:00:00", "NOTICE_DATE": "2026-04-28 00:00:00", "TOTAL_ASSETS": 1000.0,
             "TOTAL_CURRENT_ASSETS": 400.0, "TOTAL_CURRENT_LIAB": 300.0, "TOTAL_LIABILITIES": 600.0,
             "UNASSIGN_RPOFIT": 100.0, "TOTAL_PARENT_EQUITY": 380.0, "TOTAL_EQUITY": 400.0}] if symbol == "SH600000" else [],
        stock_profit_sheet_by_report_em=lambda symbol: [
            {"REPORT_DATE": "2026-03-31", "NOTICE_DATE": "2026-04-28", "TOTAL_OPERATE_INCOME": 200.0,
             "OPERATE_PROFIT": 50.0, "PARENT_NETPROFIT": 30.0, "NETPROFIT": 33.0}] if symbol == "SH600000" else [],
        stock_cash_flow_sheet_by_report_em=lambda symbol: [
            {"REPORT_DATE": "2026-03-31", "NOTICE_DATE": "2026-04-28", "NETCASH_OPERATE": 45.0}] if symbol == "SH600000" else [],
        stock_board_industry_name_em=[{"板块名称": "银行"}, {"板块名称": "电网设备"}],
        stock_board_industry_cons_em=lambda symbol: [{"代码": "600000"}] if symbol == "银行" else [{"代码": "300001"}],
        index_zh_daily_em=[{"date": "2026-05-29", "close": 3900.0}, {"date": day.isoformat(), "close": 3950.5}],
    )


def test_switched_off_in_research_toml_imports_nothing():
    s = Store()
    ak = FakeAK(**cn_tables())
    out = feeds.daily(s, "cn_a", D1, ak=ak, s=S(akshare=False))
    assert out["disabled"] and not ak.calls and "未启用" in out["lines"][0]
    assert feeds.status_issue(s, "cn_a", D1) == ""


def test_a_share_day_writes_prices_status_listings_statements_industry_and_index():
    s = Store()
    out = feeds.daily(s, "cn_a", D1, ak=FakeAK(**cn_tables()), s=S(), sleep=lambda x: None, clock=Clock())
    assert out["ok"], out["errors"]
    p = pit.price_on(s, "cn_a", "600000", D1)
    assert p.volume == 100000 and p.amount == 1e8 and p.shares == 3e9 and p.adj_factor == 1.0
    assert pit.price_on(s, "cn_a", "300001", D1).limit_up
    assert pit.price_on(s, "cn_a", "900901", D1) is None and pit.price_on(s, "cn_a", "600001", D1) is None
    assert pit.status_on(s, "cn_a", "000002", D1) == {"star_st"}
    assert pit.status_on(s, "cn_a", "600003", D1) == {"st"}
    assert pit.status_on(s, "cn_a", "600001", D1) == {"suspended"}
    assert pit.status_on(s, "cn_a", "600004", D1) == {"delisting"}
    lst = pit.listing(s, "cn_a", "300001")
    assert (lst["board"], lst["exchange"], lst["listed"], lst["lot_size"]) == ("chinext", "szse", "2009-10-30", 100)
    gone = pit.listing(s, "cn_a", "600087")
    assert gone["delisted"] == "2016-06-05" and "600087" not in {r["symbol"] for r in pit.listed_on(s, "cn_a", D1)}
    fin = pit.financials(s, "cn_a", "600000", D1)
    assert fin["net_income"][0].value == 30.0 and fin["net_income"][0].months == 3      # parent profit wins
    assert fin["equity"][0].value == 380.0 and not fin["total_assets"][0].estimated
    assert fin["total_assets"][0].usable_from == date(2026, 4, 29)
    assert pit.industry_on(s, "cn_a", "600000", date(2015, 1, 5)) == "银行"             # first sight: applied back
    assert pit.index_closes(s, "cn_a", "000300", D1)[-1] == (D1, 3950.5)
    assert "A 股收盘快照 4 只" in out["lines"] and out["queue"]["statements"] == 0


def test_adjustment_factor_is_carried_by_the_exchange_previous_close():
    s = Store()
    feeds.daily(s, "cn_a", D1, ak=FakeAK(**cn_tables(10.0, 10.0)), s=S(), sleep=lambda x: None, clock=Clock())
    # ex-dividend of 0.5: the exchange's previous close is 9.5, not our 10.0
    feeds.daily(s, "cn_a", D2, D1, ak=FakeAK(**cn_tables(9.6, 9.5, D2)), s=S(), sleep=lambda x: None, clock=Clock())
    a, b = pit.prices(s, "cn_a", "600000", D2)
    assert abs(b.adj_factor - 10.0 / 9.5) < 1e-12
    assert abs(b.adj / a.adj - 9.6 / 9.5) < 1e-12       # the return is the market's, not a fake -4%


def test_a_missed_trading_day_queues_a_history_reload_instead_of_guessing():
    s = Store()
    feeds.daily(s, "cn_a", D1, ak=FakeAK(**cn_tables()), s=S(), sleep=lambda x: None, clock=Clock())
    d3 = date(2026, 6, 3)
    t = cn_tables(9.6, 9.5, d3)
    t["stock_zh_a_hist_em"] = lambda **kw: []          # reload fails today: stays an error, factor unchanged
    out = feeds.daily(s, "cn_a", d3, D2, ak=FakeAK(**t), s=S(), sleep=lambda x: None, clock=Clock())
    assert pit.price_on(s, "cn_a", "600000", d3).adj_factor == 1.0
    assert any("漏了交易日" in x for x in out["lines"])


def test_spans_open_and_close_and_an_empty_list_changes_nothing():
    s = Store()
    feeds.set_members(s, "sel_status", "cn_a", "st", {"A", "B"}, D1, "t")
    assert feeds.set_members(s, "sel_status", "cn_a", "st", set(), D2, "t") == (0, 0)
    assert feeds.set_members(s, "sel_status", "cn_a", "st", {"B"}, D2, "t") == (0, 1)
    assert pit.status_on(s, "cn_a", "A", D1) == {"st"} and pit.status_on(s, "cn_a", "A", D2) == set()
    assert feeds.set_industry(s, "cn_a", "A", "银行", D1, "em", "t")
    assert not feeds.set_industry(s, "cn_a", "A", "银行", D2, "em", "t")
    assert feeds.set_industry(s, "cn_a", "A", "保险", D2, "em", "t")
    assert pit.industry_on(s, "cn_a", "A", D1) == "银行" and pit.industry_on(s, "cn_a", "A", D2) == "保险"


def test_a_failing_source_is_recorded_and_alerted_never_raised():
    s = Store()
    t = cn_tables()
    t["stock_zh_a_st_em"] = RuntimeError("被限流")
    del t["stock_board_industry_name_em"]
    out = feeds.daily(s, "cn_a", D1, ak=FakeAK(**t), s=S(), sleep=lambda x: None, clock=Clock())
    assert not out["ok"] and out["error_count"] == 2
    assert any("被限流" in e for e in out["errors"]) and any("没有该接口" in e for e in out["errors"])
    assert pit.price_on(s, "cn_a", "600000", D1) is not None
    assert "2 个错误" in feeds.status_issue(s, "cn_a", D1)


def test_no_snapshot_means_no_import():
    s = Store()
    out = feeds.daily(s, "cn_a", D1, ak=FakeAK(stock_zh_a_spot_em=[]), s=S(), sleep=lambda x: None, clock=Clock())
    assert "快照取不到" in out["lines"][0] and not pit.days(s, "cn_a")


def test_pace_and_time_budget():
    s = Store()
    slept = []
    clock = Clock()
    feeds.daily(s, "cn_a", D1, ak=FakeAK(**cn_tables()), s=S(pace_seconds=5), sleep=slept.append, clock=clock)
    assert slept and all(x <= 5 for x in slept)
    s2 = Store()
    out = feeds.daily(s2, "cn_a", D1, ak=FakeAK(**cn_tables()), s=S(minutes=0), sleep=lambda x: None, clock=Clock())
    assert out["queue"]["statements"] == 1        # no time left: the statement waits for tomorrow


def hk_tables():
    return dict(
        stock_hk_spot_em=[spot_row("00700", "腾讯控股", 400.0, 398.0, 1e7, 4e9), spot_row("09988", "阿里巴巴-W", 80.0, 80.0, 2e7, 1.6e9)],
        stock_hk_ggt_components_em=[{"代码": "00700", "名称": "腾讯控股"}],
        stock_hk_security_profile_em=[{"证券代码": "00700.HK", "证券简称": "腾讯控股", "上市日期": "2004-06-16",
                                       "证券类型": "非H股", "每手股数": 100, "年结日": "12-31"}],
        stock_hk_financial_indicator_em=[{"REPORT_DATE": "2026-03-31", "已发行股本-H股(股)": 9.2e9},
                                         {"REPORT_DATE": "2025-12-31", "已发行股本-H股(股)": 9.3e9}],
        stock_financial_hk_report_em=lambda symbol, indicator, period: {
            "资产负债表": [{"报告期": "2025-12-31", "项目名称": "总资产", "金额": 1.8e12},
                      {"报告期": "2025-12-31", "项目名称": "股东权益", "金额": 1.0e12}],
            "利润表": [{"报告期": "2025-12-31", "项目名称": "营业额", "金额": 7e11},
                    {"报告期": "2026-03-31", "项目名称": "营业额", "金额": 1.8e11},
                    {"报告期": "2025-12-31", "项目名称": "股东应占溢利", "金额": 2e11}],
            "现金流量表": [{"报告期": "2025-12-31", "项目名称": "经营业务现金净额", "金额": 2.5e11}]}[indicator],
        index_hk_daily_sina=[{"date": D1, "close": 3800.0}],
    )


def test_hong_kong_connect_tag_profile_shares_and_statements():
    s = Store()
    out = feeds.daily(s, "hk", D1, ak=FakeAK(**hk_tables()), s=S(), sleep=lambda x: None, clock=Clock())
    assert out["ok"], out["errors"]
    assert pit.tags_on(s, "hk", "00700", D1) == {"connect"} and pit.tags_on(s, "hk", "09988", D1) == set()
    lst = pit.listing(s, "hk", "00700")
    assert lst["listed"] == "2004-06-16" and lst["lot_size"] == 100 and lst["kind"] == "common"
    fin = pit.financials(s, "hk", "00700", date(2026, 12, 1))
    assert fin["revenue"][0].months == 12 and {p.months for p in fin["revenue"]} == {3, 12}
    assert fin["total_assets"][0].estimated            # HK has no announcement day: legal deadline
    assert pit.index_closes(s, "hk", "HSCI", D1) == [(D1, 3800.0)]
    # next day the snapshot carries the H-share count from the newest report
    t = hk_tables()
    t["stock_hk_spot_em"] = [spot_row("00700", "腾讯控股", 410.0, 400.0, 1e7, 4e9)]
    feeds.daily(s, "hk", D2, D1, ak=FakeAK(**t), s=S(), sleep=lambda x: None, clock=Clock())
    assert pit.price_on(s, "hk", "00700", D2).shares == 9.2e9


def test_hk_fiscal_year_not_december():
    rows = feeds.hk_statement_rows([[{"报告期": "2026-03-31", "项目名称": "营业额", "金额": 10.0},
                                     {"报告期": "2025-09-30", "项目名称": "营业额", "金额": 4.0}]], "00001", fy_month=3)
    assert {(r.period_end.month, r.months) for r in rows} == {(3, 12), (9, 6)}


def us_tables():
    return dict(
        stock_us_spot_em=[{"代码": "105.AAPL", "名称": "Apple Inc", "最新价": 200.0, "昨收价": 198.0, "最高价": 201.0,
                           "最低价": 197.0, "成交量": 5e7, "成交额": 1e10, "总市值": 3e12},
                          {"代码": "106.SPY", "名称": "SPDR S&P 500 ETF Trust", "最新价": 500.0, "昨收价": 500.0,
                           "最高价": 501.0, "最低价": 499.0, "成交量": 1e7, "成交额": 5e9, "总市值": 5e11},
                          {"代码": "105.ABCDU", "名称": "ABC Acquisition Corp Units", "最新价": 10.0, "昨收价": 10.0,
                           "最高价": 10.0, "最低价": 10.0, "成交量": 1e4, "成交额": 1e5, "总市值": 1e8}],
        index_us_daily_sina=[{"date": "2026-06-01", "close": 6000.0}],
    )


FACTS = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
    {"end": "2026-03-28", "val": 3.5e11, "form": "10-Q", "filed": "2026-05-01"}]}},
    "Revenues": {"units": {"USD": [{"start": "2025-12-28", "end": "2026-03-28", "val": 9.5e10, "form": "10-Q",
                                    "filed": "2026-05-01"}]}}}}}


def test_us_snapshot_kinds_and_edgar_statements():
    s = Store()
    urls = []

    def http(url):
        urls.append(url)
        if url.endswith("company_tickers.json"):
            return json.dumps({"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple"}}).encode()
        return json.dumps(FACTS).encode()

    out = feeds.daily(s, "us", D1, ak=FakeAK(**us_tables()), http=http, s=S(edgar=True, identity="ops x@y"),
                      sleep=lambda x: None, clock=Clock())
    assert out["ok"], out["errors"]
    assert pit.price_on(s, "us", "AAPL", D1).shares == 3e12 / 200.0
    assert {r["symbol"]: r["kind"] for r in pit.listed_on(s, "us", D1)} == {"AAPL": "common"}   # funds, SPACs left out
    assert feeds.us_kind("SPDR S&P 500 ETF Trust") == "fund" and feeds.us_kind("ABC Acquisition Corp Units") == "spac"
    assert feeds.us_kind("Microsoft Corp") == "common" and feeds.us_kind("Wells Fargo 7.5% Preferred") == "preferred"
    assert pit.listing(s, "us", "AAPL")["exchange"] == "nasdaq"
    fin = pit.financials(s, "us", "AAPL", D1)
    assert fin["total_assets"][0].value == 3.5e11 and fin["revenue"][0].months == 3
    assert urls[-1].endswith("CIK0000320193.json") and len(urls) == 2      # funds and SPACs are not looked up
    # without an SEC identity the US statements are skipped, and the summary says why
    out = feeds.daily(Store(), "us", D1, ak=FakeAK(**us_tables()), s=S(), sleep=lambda x: None, clock=Clock())
    assert any("EDGAR 未启用" in x for x in out["lines"])


def hist(rows):
    def f(symbol, period, start_date, end_date, adjust):
        return [{"日期": d, "开盘": c, "收盘": c * (2.0 if adjust == "hfq" else 1.0), "最高": c, "最低": c, "成交量": 10,
                 "成交额": 1000.0} for d, c in rows]
    return f


def test_backfill_is_resumable_and_sets_factor_listing_and_delisting_price():
    s = Store()
    t = cn_tables()
    t["stock_zh_a_hist_em"] = hist([("2015-01-05", 5.0), ("2015-01-06", 5.5)])
    feeds.daily(s, "cn_a", D1, ak=FakeAK(**t), s=S(), sleep=lambda x: None, clock=Clock())
    lib = feeds.Lib(FakeAK(**t), 0, lambda x: None, Clock())
    lib.deadline = lib.clock() + 6            # room for about one name
    first = feeds.backfill(s, "cn_a", lib, date(2015, 1, 1), D1, S())
    assert first["this_run"] >= 1 and not first["finished"]
    lib2 = feeds.Lib(FakeAK(**t), 0, lambda x: None, Clock())
    second = feeds.backfill(s, "cn_a", lib2, date(2015, 1, 1), D1, S())
    assert second["finished"] and second["this_run"] == second["total"] - first["this_run"]
    rows = pit.prices(s, "cn_a", "600000", date(2015, 1, 6))
    assert [r.adj_factor for r in rows] == [2.0, 2.0] and rows[0].shares == 3e9 and rows[0].volume == 1000
    assert pit.listing(s, "cn_a", "600087")["delist_price"] == "5.5"


def test_runner_starts_the_import_before_the_filters_and_skips_a_day_without_prices(tmp_path, monkeypatch):
    from fanren.core.scheduler import tick
    from fanren.run import Runner
    disabled = {**S(), "akshare": False, "edgar": False}
    monkeypatch.setattr(feeds, "settings", lambda *a, **k: disabled)
    r = Runner(Store(tmp_path / "x.sqlite"), tmp_path)
    js = [j for j in r.jobs() if j.name.endswith(".selection_data")]
    assert sorted(j.name for j in js) == ["cn_a.selection_data", "hk.selection_data", "us.selection_data"]
    assert all(j.at == time(16, 40) and j.catch_up for j in js)
    r.plugins["us"].apply_calendar(2026, [])
    res, = tick(r.store, [j for j in js if j.name == "us.selection_data"], datetime.combine(D2, time(16, 41), r.plugins["us"].tz))
    assert res.status == "ran" and "未启用" in res.detail
    cmds = []
    assert "已启动" in jobs.start_feed(r, "hk", D2, spawn=cmds.append, s=S())
    assert cmds[0][2:4] == ["fanren.selection.feeds", "daily"] and cmds[0][-2:] == ["--prev-day", "2026-06-01"]
    # data exists but not for today: the selection job does nothing rather than selling everything
    pit.add_listing(r.store, "us", "AAA", date(2000, 1, 3), "USD", "t")
    pit.add_prices(r.store, "us", [pit.PriceRow("AAA", D1, 10.0, 10.0, 10.0, 1, 1.0)], "t")
    assert jobs.run_day(r.store, r.plugins["us"], "us", D2, research_only=set()) == "今天的行情还没导入，选股跳过（持仓不动）"


def test_funnel_shows_the_import_status():
    from fanren.selection import funnel
    s = Store()
    feeds.daily(s, "cn_a", D1, ak=FakeAK(**cn_tables()), s=S(), sleep=lambda x: None, clock=Clock())
    d = funnel.market(s, "cn_a")["data"]
    assert d["day"] == D1.isoformat() and d["ok"] and d["lines"]


def test_period_tables_store_announcement_dates_without_per_symbol_calls():
    s = Store()
    tables = cn_tables()
    tables["stock_zcfz_em"] = lambda date: [{
        "股票代码": "600000", "公告日期": "2026-04-28", "资产-总资产": 1000.0, "负债-总负债": 400.0,
        "股东权益合计": 600.0,
    }] if date == "20260331" else []
    tables["stock_lrb_em"] = lambda date: [{
        "股票代码": "600000", "公告日期": "2026-04-28", "营业总收入": 200.0, "净利润": 30.0,
    }] if date == "20260331" else []
    tables["stock_xjll_em"] = lambda date: [{
        "股票代码": "600000", "公告日期": "2026-04-28", "经营性现金流-现金流量净额": 45.0,
    }] if date == "20260331" else []
    tables["stock_balance_sheet_by_report_em"] = RuntimeError("per-symbol balance should not be called")
    tables["stock_profit_sheet_by_report_em"] = RuntimeError("per-symbol income should not be called")
    tables["stock_cash_flow_sheet_by_report_em"] = RuntimeError("per-symbol cashflow should not be called")
    ak = FakeAK(**tables)
    out = feeds.daily(s, "cn_a", D1, ak=ak, s=S(), sleep=lambda x: None, clock=Clock())
    assert out["ok"], out["errors"]
    assert not any(name.startswith("stock_balance_sheet") or name.startswith("stock_profit_sheet")
                   or name.startswith("stock_cash_flow") for name, _kw in ak.calls)
    fin = pit.financials(s, "cn_a", "600000", date(2026, 4, 29))
    assert fin["revenue"][0].value == 200.0 and fin["revenue"][0].estimated is False
    assert fin["total_assets"][0].value == 1000.0 and fin["cfo"][0].value == 45.0
    assert any("东财按报告期合计" in ln for ln in out["lines"])


def test_eastmoney_statement_miss_uses_sina_for_the_rest_of_the_queue():
    s = Store()
    tables = cn_tables()
    tables["stock_lrb_em"] = lambda date: (
        [{"股票代码": "600000", "公告日期": "2026-04-28"},
         {"股票代码": "600519", "公告日期": "2026-04-28"}] if date in ("20251231", "20260331") else [])
    tables["stock_balance_sheet_by_report_em"] = RuntimeError("push2 limited")
    tables["stock_profit_sheet_by_report_em"] = RuntimeError("push2 limited")
    tables["stock_cash_flow_sheet_by_report_em"] = RuntimeError("push2 limited")
    tables["stock_financial_report_sina"] = [{
        "报告日": "20260331", "公告日期": "20260428", "资产总计": 20.0,
        "归属于母公司所有者的净利润": 2.0, "营业总收入": 10.0,
    }]
    ak = FakeAK(**tables)
    out = feeds.daily(s, "cn_a", D1, ak=ak, s=S(statements_per_day=1), sleep=lambda x: None, clock=Clock())
    em_calls = [c for c in ak.calls if c[0] in feeds.CN_SHEETS]
    assert len(em_calls) == 3, em_calls
    names = {r[0] for r in s.db.execute("SELECT DISTINCT symbol FROM sel_financials WHERE market='cn_a'")}
    assert names == {"600000", "600519"}
    assert any("财报导入 2 只" in ln for ln in out["lines"])


def test_stuck_import_is_alerted():
    s = Store()
    old = (datetime.now().astimezone() - timedelta(hours=5)).isoformat()
    s.put("selection:feed:us", {"day": D1.isoformat(), "started": old, "running": True})
    assert "还没结束" in feeds.status_issue(s, "us", D1)
    s.put("selection:feed:us", {"day": "2026-05-20", "ok": True})
    assert "超过 4 天" in feeds.status_issue(s, "us", D1)


def test_cn_a_falls_back_to_tencent_and_sina_when_eastmoney_rate_limited():
    """When Eastmoney push2 fails on HK server, daily_cn seamlessly switches to Tencent + Sina free sources."""
    s = Store()
    ak = FakeAK(
        stock_zh_a_spot_em=RuntimeError("RemoteDisconnected: push2 rate limited"),
        stock_zh_a_spot_tx=[
            {"code": "sh600519", "name": "贵州茅台", "zxj": "1500.0", "zd": "15.0", "volume": "30000", "turnover": "450000", "zsz": "18800.0", "state": ""},
            {"code": "sz000001", "name": "*ST测试", "zxj": "5.0", "zd": "-0.1", "volume": "1000", "turnover": "500", "zsz": "50.0", "state": ""},
            {"code": "sh603213", "name": "停牌股", "zxj": "14.0", "zd": "0.0", "volume": "0.0", "turnover": "0.0", "zsz": "30.0", "state": "S"},
        ],
        index_zh_daily_sina=[{"date": "2026-12-18", "close": 3990.696}],
        stock_info_sh_name_code=[{"证券代码": "600519", "证券简称": "贵州茅台", "上市日期": "2001-08-27"}],
        stock_info_sz_name_code=[{"A股代码": "000001", "A股简称": "*ST测试", "A股上市日期": "1991-04-03"}],
        stock_info_bj_name_code=[],
        stock_info_sh_delist=[],
        stock_info_sz_delist=[],
        stock_sector_spot=[{"label": "hangye_ZC15", "板块": "酿酒行业"}],
        stock_sector_detail=[{"code": "600519", "name": "贵州茅台"}],
        stock_financial_report_sina=[{
            "报告日": "20260930", "公告日期": "20261031",
            "营业总收入": 133e9, "营业成本": 13e9, "营业利润": 88e9,
            "归属于母公司所有者的净利润": 64e9, "经营活动产生的现金流量净额": 84e9,
            "资产总计": 318e9, "流动资产合计": 269e9, "流动负债合计": 37e9,
            "负债合计": 38e9, "归属于母公司股东权益合计": 271e9,
        }],
        stock_zh_a_hist_tx=[{"date": "2026-12-18", "open": 1490.0, "high": 1520.0, "low": 1485.0, "close": 1500.0, "volume": 3000000.0, "amount": 4.5e9}],
    )
    out = feeds.daily(s, "cn_a", date(2026, 12, 18), ak=ak, s=S(statements_per_day=10), sleep=lambda x: None, clock=Clock())
    assert out["ok"] and out["error_count"] == 0
    assert any("腾讯/新浪" in ln for ln in out["lines"])
    p = pit.price_on(s, "cn_a", "600519", date(2026, 12, 18))
    assert p is not None and p.close == 1500.0 and p.volume == 3_000_000 and p.amount == 4_500_000_000.0
    assert pit.status_on(s, "cn_a", "000001", date(2026, 12, 18)) == {"star_st"}
    assert pit.status_on(s, "cn_a", "603213", date(2026, 12, 18)) == {"suspended"}
    assert pit.industry_on(s, "cn_a", "600519", date(2026, 12, 18)) == "酿酒行业"
    assert s.db.execute("SELECT COUNT(*) FROM sel_index WHERE market='cn_a'").fetchone()[0] == 1
    fin = s.db.execute("SELECT field, announced FROM sel_financials WHERE market='cn_a' AND symbol='600519'").fetchall()
    fields = {r[0] for r in fin}
    assert set(feeds.NEEDED) <= fields
    assert all(r[1] == "2026-10-31" for r in fin)
