"""External-repo ports (2026-12-13): the Vibe-Research number gate and the 同花顺金融数据 research adapter.

No network: the Hithink client is driven by a fake opener that answers with the response shapes from the
public REST contract (Hithink-Tech-Org/Financial-API docs/api)."""
import io
import json
import urllib.error
from datetime import date, datetime, timedelta, timezone

import pytest

from fanren.ai import numgate
from fanren.research import desk, sources, ths_finance
from fanren.store import Store

DAY = date(2026, 12, 11)
SH = timezone(timedelta(hours=8))


# --------------------------------------------------------------------------------------------- numgate
EV = [{"close": 1602.61, "ret20": 0.052, "atr_pct": 0.0123, "rsi14": 71.3}, "成交额 54.01亿"]


@pytest.mark.parametrize("text", [
    "600519 收盘 1602.61 元，近 20 日涨 5.2%，RSI14 为 71.3，偏热。",   # code, window, indicator name skipped
    "成交额 54 亿，ATR 占比 1.23%。",                                    # unit scaling + percent as ratio
    "2026-12-12 起第 3 条：近 60 天 3 次放量，MACD(12,26,9) 金叉。",     # dates, ordinals, params, small counts
    "假设明年增长 12%，则 1602.61 × 1.12 = 1794.92 元。",                 # stated assumption + checked arithmetic
])
def test_numgate_keeps_sourced_numbers(text):
    g = numgate.gate(text, EV)
    assert g.masked == 0 and g.text == text


def test_numgate_masks_made_up_numbers_with_unit():
    g = numgate.gate("目标价 1888 元，上涨空间 17.8%。", EV)
    assert g.masked == 2 and g.text == f"目标价 {numgate.MARK}，上涨空间 {numgate.MARK}。"


def test_numgate_wrong_or_unsourced_arithmetic_is_masked():
    assert numgate.gate("1602.61 × 1.12 = 1900 元。", EV).masked == 2        # wrong result, unsourced factor
    assert numgate.gate("1602.61 ÷ 1360 - 1 = 17.84%", EV).masked == 2       # made-up operand poisons the result


def test_numgate_scale_must_match():
    # "54.01亿" does not vouch for "54.01 万"
    assert numgate.gate("成交额 54.01 万元", ["成交额 54.01亿"]).masked == 1
    assert numgate.gate("成交额 540100 万元", ["成交额 54.01亿"]).masked == 0   # same amount, other scale
    assert numgate.gate("成交额 99 亿元", ["成交额 54.01亿"]).masked == 1


def test_desk_claims_are_gated_against_their_own_evidence():
    ev = {"M:cn_a:600519": {"label": "A股 600519 行情", "data": {"close": 1602.61, "ret20": 0.052}, "source": 1},
          "M:us:SPY": {"label": "美股 SPY 行情", "data": {"close": 612.4}, "source": 2}}
    out, dropped = desk._claims([
        {"claim": "茅台收盘 1602.61，20 日涨 5.2%", "evidence": ["M:cn_a:600519"]},
        {"claim": "茅台收盘 612.4", "evidence": ["M:cn_a:600519"]},          # number exists, but in other evidence
        {"claim": "编造", "evidence": ["Z:nope"]}], ev)
    assert dropped == 1
    assert out[0]["claim"] == "茅台收盘 1602.61，20 日涨 5.2%" and "numbers_masked" not in out[0]
    assert out[1]["claim"] == f"茅台收盘 {numgate.MARK}" and out[1]["numbers_masked"] == 1
    # the old call style (a plain id set) is unchanged
    out2, _ = desk._claims([{"claim": "茅台收盘 612.4", "evidence": ["M:cn_a:600519"]}], set(ev))
    assert out2[0]["claim"] == "茅台收盘 612.4"


def test_prompts_tell_the_model_about_the_gate():
    assert numgate.RULE in desk.ANALYST and numgate.RULE in desk.DEBATE


# --------------------------------------------------------------------------------------- ths_finance
class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Opener:
    """Answers queued envelopes in order; records the requests."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def open(self, req, timeout=None):
        self.requests.append(req)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return Resp(json.dumps(a).encode())


def ms(d):
    return int(datetime(d.year, d.month, d.day, tzinfo=SH).timestamp() * 1000)


def bars_env(n=3, rid="rid-1", null_last=False):
    items = [{"date_ms": ms(DAY - timedelta(days=n - 1 - i)), "open_price": 10 + i, "high_price": 11 + i,
              "low_price": 9 + i, "close_price": 10.5 + i, "volume": 1000.0 * (i + 1), "turnover": 1e6} for i in range(n)]
    if null_last:
        items[-1]["close_price"] = None
    return {"code": 0, "message": "success", "request_id": rid, "data": {"timestamp": ms(DAY), "item": items}}


def client(*answers):
    return ths_finance.Client(api_key="k-test", opener=Opener(*answers), sleep=lambda s: None, min_interval=0)


def test_thscode_does_not_guess():
    assert ths_finance.thscode("600519") == "600519.SH"
    assert ths_finance.thscode("300750") == "300750.SZ"
    assert ths_finance.thscode("920001") == "920001.BJ"
    with pytest.raises(ValueError):
        ths_finance.thscode("00700")


def test_daily_bars_saved_with_provenance_and_nulls_skipped(tmp_path):
    st = Store(tmp_path / "f.db")
    c = client(bars_env(null_last=True))
    n = ths_finance.ths_cn_daily(st, "cn_a", "600519", {"licence": "test"}, DAY, c)
    assert n == 2                                              # the null close is not filled with zero
    req = c.opener.requests[0]
    assert req.get_header("X-api-key") == "k-test"
    assert "thscode=600519.SH" in req.full_url and "adjust=none" in req.full_url
    rows = st.db.execute("SELECT day, close, source FROM research_bars ORDER BY day").fetchall()
    assert rows == [((DAY - timedelta(days=2)).isoformat(), "10.5", "ths_finance"),
                    ((DAY - timedelta(days=1)).isoformat(), "11.5", "ths_finance")]
    src = sources.latest_source(st, "cn_a", "600519", "daily")
    assert src["provider"] == "ths_finance" and "historical" in src["call"]
    detail = st.db.execute("SELECT detail FROM research_sources WHERE id=?", (src["id"],)).fetchone()[0]
    assert "rid-1" in detail


def test_rate_limit_retries_then_succeeds(tmp_path):
    c = client({"code": 4001, "message": "limited", "request_id": "r0", "data": None}, bars_env())
    assert ths_finance.ths_cn_daily(Store(tmp_path / "f.db"), "cn_a", "600519", {}, DAY, c) == 3
    assert len(c.opener.requests) == 2


def test_server_errors_bounded_retries():
    c = client(*([{"code": 5001, "message": "upstream", "request_id": "r", "data": None}] * 4))
    with pytest.raises(ths_finance.ThsError) as e:
        c.get("/api/x")
    assert e.value.code == 5001 and len(c.opener.requests) == 4


@pytest.mark.parametrize("code", [1002, 2003, 3001])
def test_caller_errors_not_retried(code):
    c = client({"code": code, "message": "bad", "request_id": "r", "data": None})
    with pytest.raises(ths_finance.ThsError):
        c.get("/api/x")
    assert len(c.opener.requests) == 1


def test_http_403_not_retried():
    c = client(urllib.error.HTTPError("u", 403, "forbidden", {}, None))
    with pytest.raises(ths_finance.ThsError):
        c.get("/api/x")
    assert len(c.opener.requests) == 1


def test_not_ready_records_and_returns_zero(tmp_path):
    st = Store(tmp_path / "f.db")
    c = client({"code": 3002, "message": "not ready", "request_id": "r9", "data": None})
    assert ths_finance.ths_cn_daily(st, "cn_a", "600519", {}, DAY, c) == 0
    assert st.db.execute("SELECT COUNT(*) FROM research_bars").fetchone()[0] == 0
    ok, detail = st.db.execute("SELECT ok, detail FROM research_sources").fetchone()
    assert ok == 0 and "r9" in detail


def test_limit_up_stats_checks_trade_date(tmp_path):
    st = Store(tmp_path / "f.db")
    data = {"timestamp": 1, "trade_date": DAY.isoformat(), "seal_rate": 0.6479, "open_stock_count": 25,
            "limit_up_stock_count": 46, "touched_limit_up_stock_count": 71,
            "page_boards": [{"board_level": "one", "stock_count": 28, "promotion_rate": None},
                            {"board_level": "two", "stock_count": 14, "promotion_rate": 0.25}],
            "exact_boards": [{"board_num": 10, "stock_count": 1}, {"board_num": 2, "stock_count": 14}]}
    out = ths_finance.limit_up_stats(st, DAY, {}, client({"code": 0, "request_id": "a", "data": data}))
    assert out["seal_rate"] == 0.6479 and out["max_board"] == 10 and out["promotion"]["one"] is None
    assert sources.kv_get(st, f"ths:limit_up:{DAY}")["limit_up"] == 46
    wrong = {**data, "trade_date": "2026-12-10"}
    assert ths_finance.limit_up_stats(st, DAY, {}, client({"code": 0, "request_id": "b", "data": wrong})) is None


def test_calendar_diff_reports_only():
    ths = [date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 11)]
    local = {date(2026, 12, 8): True, date(2026, 12, 9): True, date(2026, 12, 10): True, date(2026, 12, 11): True,
             date(2026, 12, 12): False}
    d = ths_finance.calendar_diff(ths, local)
    assert d == {"checked": 4, "only_ths": [], "only_local": ["2026-12-10"]}


def test_trading_days_stored(tmp_path):
    st = Store(tmp_path / "f.db")
    env = {"code": 0, "request_id": "c", "data": {"timestamp": 1, "item": [{"date_ms": 1, "date": "20261211"},
                                                                         {"date_ms": 2, "date": "20261210"}]}}
    days = ths_finance.trading_days(st, {}, client(env))
    assert days == [date(2026, 12, 10), date(2026, 12, 11)]
    assert sources.kv_get(st, "ths:trading_days")["days"] == ["2026-12-10", "2026-12-11"]


def test_off_by_default_and_key_only_from_env(tmp_path, monkeypatch):
    st = Store(tmp_path / "f.db")
    cfg = {"markets": {"cn_a": {"watch": ["600519"]}}, "sources": {}}
    assert sources.refresh(st, cfg, DAY) == []                       # not configured -> nothing, no network
    monkeypatch.delenv(ths_finance.KEY_ENV, raising=False)
    with pytest.raises(ths_finance.NoKey):
        ths_finance.Client.from_env()
    assert ths_finance.run_market(st, {"enabled": True}, DAY) == [f"ths_finance: 没有设置环境变量 {ths_finance.KEY_ENV}，跳过"]


def test_refresh_runs_symbol_and_market_calls(tmp_path):
    st = Store(tmp_path / "f.db")
    prev = DAY - timedelta(days=1)          # the morning run asks for the previous trading day (Thu 12-10)
    stats = {"code": 0, "request_id": "s", "data": {"trade_date": prev.isoformat(), "seal_rate": 0.5,
                                                     "page_boards": [], "exact_boards": []}}
    cal = {"code": 0, "request_id": "c", "data": {"item": [{"date": "20261211"}]}}
    c = client(bars_env(), stats, cal)
    cfg = {"markets": {"cn_a": {"watch": ["600519"]}, "us": {"watch": ["SPY"]}},
           "sources": {"ths_finance": {"enabled": True, "research_only": True, "licence": "t"}}}
    lines = sources.refresh(st, cfg, DAY, libs={"ths_finance": c})
    assert lines == ["ths_finance cn_a 600519 ths_cn_daily: 3", "ths_finance limit_up: ok", "ths_finance calendar: ok"]
    assert f"date={prev.isoformat()}" in c.opener.requests[1].full_url


def test_research_only_flag_enforced(tmp_path):
    cfg = {"markets": {"cn_a": {"watch": ["600519"]}},
           "sources": {"ths_finance": {"enabled": True, "research_only": False}}}
    lines = sources.refresh(Store(tmp_path / "f.db"), cfg, DAY, libs={"ths_finance": client()})
    assert lines == ["ths_finance: 配置错误，研究来源必须 research_only=true，已跳过"]
