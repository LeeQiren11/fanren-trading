from datetime import date, datetime
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from fanren.markets import load_market
from fanren.markets.base import Instrument


@pytest.fixture
def a():
    return load_market("cn_a")


def stock(board="main", **kw):
    return Instrument("600000", "cn_a", board=board, **kw)


def test_a_share_limits_by_board(a):
    assert a.price_limits(stock(), D("10.00")) == (D("9.00"), D("11.00"))
    assert a.price_limits(stock("chinext"), D("10.00")) == (D("8.00"), D("12.00"))
    assert a.price_limits(stock("star"), D("10.00")) == (D("8.00"), D("12.00"))
    assert a.price_limits(stock("bse"), D("10.00")) == (D("7.00"), D("13.00"))
    assert a.price_limits(stock(st=True), D("10.00")) == (D("9.00"), D("11.00"))


def test_a_share_limit_rounds_half_up_to_tick(a):
    # 9.87 * 1.1 = 10.857 -> 10.86 ; 9.87 * 0.9 = 8.883 -> 8.88
    assert a.price_limits(stock(), D("9.87")) == (D("8.88"), D("10.86"))


def test_a_share_lots(a):
    assert a.round_qty(stock(), 250, "buy") == 200
    assert a.round_qty(stock(), 99, "buy") == 0
    assert a.round_qty(stock("star"), 199, "buy") == 0
    assert a.round_qty(stock("star"), 233, "buy") == 233
    # odd lot only leaves as the whole remainder
    assert a.round_qty(stock(), 50, "sell", held=150) == 0
    assert a.round_qty(stock(), 150, "sell", held=150) == 150
    assert a.round_qty(stock(), 120, "sell", held=150) == 100


def test_a_share_t1_and_t0(a):
    assert not a.same_day_sell(stock())
    assert a.same_day_sell(stock(kind="etf", t0=True))
    assert a.same_day_sell(stock(kind="cbond"))
    assert not a.can_short(stock())


def test_a_share_fees_min_commission_and_stamp(a):
    small_buy = a.fees(stock(), "buy", 100, D("10"))        # 1,000 yuan
    assert small_buy.commission == D("5.00")
    assert small_buy.stamp_duty == 0
    assert small_buy.transfer_fee == D("0.01")
    big_sell = a.fees(stock(), "sell", 10000, D("10"))       # 100,000 yuan
    assert big_sell.commission == D("25.00")
    assert big_sell.stamp_duty == D("50.00")
    assert big_sell.transfer_fee == D("1.00")
    etf_sell = a.fees(stock(kind="etf"), "sell", 10000, D("10"))
    assert etf_sell.stamp_duty == 0 and etf_sell.transfer_fee == 0


def test_a_share_session_and_holidays(a):
    tz = ZoneInfo("Asia/Shanghai")
    assert a.is_open(datetime(2026, 12, 9, 10, 0, tzinfo=tz))
    assert not a.is_open(datetime(2026, 12, 9, 12, 0, tzinfo=tz))      # lunch break
    assert not a.is_open(datetime(2026, 12, 12, 10, 0, tzinfo=tz))     # Saturday
    # a Jakarta clock reads one hour earlier
    assert a.is_open(datetime(2026, 12, 9, 8, 45, tzinfo=ZoneInfo("Asia/Jakarta")))
    assert a.prev_trading_day(date(2026, 12, 14)) == date(2026, 12, 11)


def test_hk_lot_and_stamp_rounds_up():
    hk = load_market("hk")
    tencent = Instrument("00700", "hk", lot_size=100, currency="HKD")
    assert hk.round_qty(tencent, 250, "buy") == 200
    assert hk.price_limits(tencent, D("400")) is None
    f = hk.fees(tencent, "buy", 100, D("400.2"))   # 40,020 HKD -> stamp 40.02 -> 41
    assert f.stamp_duty == D("41")
    assert f.commission == D("20.01")


def test_us_fees():
    us = load_market("us")
    aapl = Instrument("AAPL", "us", currency="USD")
    buy = us.fees(aapl, "buy", 10, D("200"))
    assert buy.commission == D("1.00") and buy.regulatory_fee == 0
    sell = us.fees(aapl, "sell", 1000, D("200"))
    assert sell.commission == D("5.00")
    assert sell.regulatory_fee > 0


def test_futures_cn_gold():
    f = load_market("futures_cn")
    au = f.instrument("au2702", "au")
    assert f.can_short(au) and f.same_day_sell(au)
    assert f.margin_rate(au) == D("0.10")
    assert f.fees(au, "buy", 2, D("600")).exchange_fee == D("20.00")
    lo, hi = f.price_limits(au, D("600.00"))
    assert (lo, hi) == (D("564.00"), D("636.00"))
    tz = ZoneInfo("Asia/Shanghai")
    assert f.is_open(datetime(2026, 12, 9, 22, 0, tzinfo=tz), au)       # Wednesday night session
    assert f.is_open(datetime(2026, 12, 12, 1, 0, tzinfo=tz), au)       # Friday night runs past midnight
    IF = f.instrument("IF2612", "IF")
    assert not f.is_open(datetime(2026, 12, 9, 22, 0, tzinfo=tz), IF)   # index futures: no night


def test_comex_globex_week():
    c = load_market("comex")
    gc = c.instrument("GCG7", "GC")
    ny = ZoneInfo("America/New_York")
    assert c.is_open(datetime(2026, 12, 13, 19, 0, tzinfo=ny), gc)      # Sunday evening opens
    assert not c.is_open(datetime(2026, 12, 11, 19, 0, tzinfo=ny), gc)  # Friday evening closed
    assert not c.is_open(datetime(2026, 12, 9, 17, 30, tzinfo=ny), gc)  # daily break
    assert c.price_limits(gc, D("2500")) is None
