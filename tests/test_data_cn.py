from datetime import date
from decimal import Decimal as D

import pytest

from fanren.data import cn_calendar, tencent_kline
from fanren.data.cn_symbols import board_of, full_symbol, instrument_for, kind_of, norm_ticker
from fanren.data.http import SourceError
from fanren.markets import load_market


@pytest.mark.parametrize("raw,want", [
    ("600519", "600519"), ("SH600519", "600519"), ("600519.sh", "600519"),
    ("bj920982", "920982"), ("600519.XSHG", "600519"), ("sz000016", "000016"),
])
def test_norm_ticker_ok(raw, want):
    assert norm_ticker(raw) == want


@pytest.mark.parametrize("bad", ["6005190", "foo600519bar", "茅台", "SH000001.SZ", "SZ600519", "600519.XSHE"])
def test_norm_ticker_refuses(bad):
    with pytest.raises(ValueError):
        norm_ticker(bad)


def test_index_is_not_a_stock():
    with pytest.raises(ValueError):
        norm_ticker("SH000001", stock_only=True)
    assert full_symbol("000001") == "sz000001"      # Ping An Bank by default
    assert full_symbol("sh000001") == "sh000001"    # explicit: SSE Composite


def test_boards_and_kinds():
    assert board_of("600519") == "main" and board_of("300750") == "chinext"
    assert board_of("688981") == "star" and board_of("920982") == "bse"
    assert kind_of("510300") == "etf" and kind_of("159915") == "etf"
    assert kind_of("113050") == "cbond" and kind_of("123001") == "cbond"
    assert kind_of("sh000300") == "index"


def test_instrument_feeds_plugin_rules():
    a = load_market("cn_a")
    st = instrument_for("600001", name="*ST 某某")
    assert st.st and a.price_limits(st, D("10")) == (D("9.00"), D("11.00"))
    star = instrument_for("688981")
    assert a.round_qty(star, 150, "buy") == 0
    cb = instrument_for("113050")
    assert a.same_day_sell(cb)
    with pytest.raises(ValueError):
        instrument_for("sh000300")


def _cal_rows(year, month, closed=()):
    import calendar as c
    rows = []
    for i in range(1, c.monthrange(year, month)[1] + 1):
        d = date(year, month, i)
        is_open = d.weekday() < 5 and d not in closed
        rows.append({"jyrq": d.isoformat(), "jybz": "1" if is_open else "0"})
    return {"data": rows}


def test_calendar_parse_strict():
    oct1 = date(2026, 10, 1)
    out = cn_calendar.parse_month(_cal_rows(2026, 10, closed={oct1}), 2026, 10)
    assert out[oct1] is False and out[date(2026, 10, 9)] is True
    short = _cal_rows(2026, 10)
    short["data"].pop()
    with pytest.raises(SourceError):
        cn_calendar.parse_month(short, 2026, 10)
    with pytest.raises(SourceError):
        cn_calendar.parse_month({"data": []}, 2026, 11)


class FakeClient:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def get_json(self, url, params=None, headers=None):
        self.calls.append((url, params))
        p = self.payloads.pop(0)
        if isinstance(p, Exception):
            raise p
        return p


def test_tencent_daily_parse_and_units(monkeypatch):
    tencent_kline._down_until.clear()
    data = {"data": {"sh688981": {"day": [["2026-12-08", "100", "101", "102", "99", "12345"]]}}}
    bars = tencent_kline.daily_bars("688981", date(2026, 12, 8), date(2026, 12, 8), client=FakeClient([data]))
    assert bars[0].volume == 12345 and bars[0].close == D("101")
    data2 = {"data": {"sh600519": {"day": [["2026-12-08", "1500", "1510", "1520", "1490", "300"]]}}}
    bars = tencent_kline.daily_bars("600519", date(2026, 12, 8), date(2026, 12, 8), client=FakeClient([data2]))
    assert bars[0].volume == 30000


def test_tencent_host_failover_and_guards():
    tencent_kline._down_until.clear()
    good = {"data": {"sz000001": {"day": [["2026-12-08", "10", "10.1", "10.2", "9.9", "1"]]}}}
    c = FakeClient([SourceError("boom"), {}, good])
    bars = tencent_kline.daily_bars("000001", date(2026, 12, 8), date(2026, 12, 8), client=c)
    assert len(bars) == 1 and len(c.calls) == 3
    tencent_kline._down_until.clear()
    negative = {"data": {"sh600519": {"qfqday": [["2015-01-05", "-5", "1", "2", "-6", "1"]]}}}
    with pytest.raises(SourceError):
        tencent_kline.daily_bars("600519", date(2015, 1, 5), date(2015, 1, 5), adjust="qfq",
                                 client=FakeClient([negative]))
    tencent_kline._down_until.clear()
    outside = {"data": {"sh600519": {"day": [["2026-11-01", "1", "1", "1", "1", "1"]]}}}
    with pytest.raises(SourceError):
        tencent_kline.daily_bars("600519", date(2026, 12, 8), date(2026, 12, 8), client=FakeClient([outside]))
    with pytest.raises(ValueError):
        tencent_kline.daily_bars("920982", date(2026, 12, 8))
