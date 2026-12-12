from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from fanren.core import preflight
from fanren.core.ledger import Account, LedgerError
from fanren.core.matcher import Bar, Fill, Order, Quote, Reject, match_bar, match_quote
from fanren.core.risk import DayState, RiskLimits, check_breakers, check_order
from fanren.markets import load_market
from fanren.markets.base import Instrument


@pytest.fixture
def a():
    return load_market("cn_a")


S = Instrument("600000", "cn_a", sector="bank")


def bar(o, h, l, c, prev, **kw):
    return Bar(D(o), D(h), D(l), D(c), D(prev), **kw)


# ---- matcher ---------------------------------------------------------------------------
def test_locked_limit_up_cannot_buy(a):
    r = match_bar(a, Order(S, "buy", 1000, D("11.00")), bar("11.00", "11.00", "11.00", "11.00", "10.00"))
    assert isinstance(r, Reject) and "limit-up" in r.reason


def test_locked_limit_down_cannot_sell(a):
    r = match_bar(a, Order(S, "sell", 1000), bar("9.00", "9.00", "9.00", "9.00", "10.00"), sellable=1000)
    assert isinstance(r, Reject) and "limit-down" in r.reason


def test_limit_order_fills_at_better_of_open_and_limit(a):
    r = match_bar(a, Order(S, "buy", 1050, D("10.20")), bar("10.10", "10.50", "10.00", "10.40", "10.00"))
    assert isinstance(r, Fill) and r.price == D("10.10") and r.qty == 1000


def test_limit_not_reached(a):
    r = match_bar(a, Order(S, "buy", 100, D("9.50")), bar("10.10", "10.50", "10.00", "10.40", "10.00"))
    assert isinstance(r, Reject)


def test_suspended_never_trades(a):
    r = match_bar(a, Order(S, "buy", 100), bar("10", "10", "10", "10", "10", suspended=True))
    assert isinstance(r, Reject) and r.reason == "suspended"


def test_market_order_slippage_clamped_to_limit(a):
    r = match_quote(a, Order(S, "buy", 100), Quote(D("10.99"), D("10.00")))
    assert isinstance(r, Fill) and r.price == D("11.00")
    r2 = match_quote(a, Order(S, "buy", 100), Quote(D("11.00"), D("10.00")))
    assert isinstance(r2, Reject)


def test_sell_without_position_rejected(a):
    r = match_quote(a, Order(S, "sell", 100), Quote(D("10"), D("10")), sellable=0)
    assert isinstance(r, Reject) and "T+1" in r.reason


# ---- ledger ----------------------------------------------------------------------------
def test_t1_lock_then_unlock(a):
    acct = Account(a, D("100000"))
    f = match_quote(a, Order(S, "buy", 1000), Quote(D("10"), D("10")))
    acct.apply(f)
    assert acct.sellable(S) == 0
    with pytest.raises(LedgerError):
        acct.apply(Fill(S, "sell", 1000, D("10"), a.fees(S, "sell", 1000, D("10"))))
    acct.end_of_day(date(2026, 12, 9), {S.symbol: D("10.2")})
    assert acct.sellable(S) == 1000
    s = match_quote(a, Order(S, "sell", 1000), Quote(D("10.2"), D("10")), sellable=acct.sellable(S))
    acct.apply(s)
    assert S.symbol not in acct.positions
    assert acct.cash == D("100000") + acct.realized - acct.fees_paid


def test_t0_etf_same_day(a):
    etf = Instrument("518880", "cn_a", kind="etf", t0=True)
    acct = Account(a, D("100000"))
    acct.apply(match_quote(a, Order(etf, "buy", 1000), Quote(D("5"), D("5"))))
    assert acct.sellable(etf) == 1000


def test_not_enough_cash(a):
    acct = Account(a, D("1000"))
    with pytest.raises(LedgerError):
        acct.apply(match_quote(a, Order(S, "buy", 1000), Quote(D("10"), D("10"))))


def test_futures_short_and_pnl():
    f = load_market("futures_cn")
    au = f.instrument("au2702", "au")
    acct = Account(f, D("1000000"))
    acct.apply(Fill(au, "sell", 2, D("600"), f.fees(au, "sell", 2, D("600"))))
    assert acct.position(au).qty == -2
    assert acct.margin_used({au.symbol: D("600")}) == D("120000")
    acct.apply(Fill(au, "buy", 2, D("590"), f.fees(au, "buy", 2, D("590"))))
    assert acct.realized == D("20000")          # 10 yuan/g * 1000 g * 2 lots
    assert acct.cash == D("1000000") + D("20000") - D("40.00")


def test_futures_margin_overflow_rolled_back():
    f = load_market("futures_cn")
    au = f.instrument("au2702", "au")
    acct = Account(f, D("50000"))
    with pytest.raises(LedgerError):
        acct.apply(Fill(au, "buy", 1, D("600"), f.fees(au, "buy", 1, D("600"))))   # needs 60,000 margin
    assert acct.cash == D("50000") and not acct.positions


# ---- risk ------------------------------------------------------------------------------
def test_risk_config_loads():
    lim = RiskLimits.load()
    assert lim.market_daily_loss < lim.global_daily_loss


def test_single_name_cap_and_reduce_only(a):
    lim = RiskLimits()
    acct = Account(a, D("100000"))
    st = DayState()
    big = check_order(lim, st, acct, Order(S, "buy", 2000), D("10"), {})
    assert not big.ok and any("单个品种超过" in r for r in big.reasons)
    ok = check_order(lim, st, acct, Order(S, "buy", 500), D("10"), {})
    assert ok.ok


def test_overnight_worst_case_blocks_t1_stack(a):
    lim = RiskLimits(single_name=D("1"), sector=D("1"), overnight_worst=D("0.03"))
    acct = Account(a, D("100000"))
    # 4,000 yuan per 10% drop per 40,000 position -> 40,000 position worst case 4% > 3%
    d = check_order(lim, DayState(), acct, Order(S, "buy", 4000), D("10"), {})
    assert not d.ok and any("跌停的最坏亏损" in r for r in d.reasons)


def test_halts_block_new_risk_but_not_closing(a):
    lim = RiskLimits()
    acct = Account(a, D("100000"))
    acct.apply(match_quote(a, Order(S, "buy", 500), Quote(D("10"), D("10"))))
    acct.end_of_day(date(2026, 12, 9), {S.symbol: D("10")})
    st = DayState(start_equity={"cn_a": D("100000"), "hk": D("100000")})
    check_breakers(lim, st, {"cn_a": D("99000"), "hk": D("100000")})
    assert "cn_a" in st.halted and not st.global_halted
    assert not check_order(lim, st, acct, Order(S, "buy", 100), D("10"), {}).ok
    assert check_order(lim, st, acct, Order(S, "sell", 500), D("10"), {}).ok
    check_breakers(lim, st, {"cn_a": D("99000"), "hk": D("98900")})
    assert st.global_halted


def test_reduce_only_requires_available_opposite_position(a):
    acct = Account(a, D('100000'))
    st = DayState(global_halted=True)
    def allowed(side, qty):
        return check_order(RiskLimits(), st, acct, Order(S, side, qty, reduce_only=True), D('10'), {}).ok
    assert not allowed('buy', 100) and not allowed('sell', 100)
    acct.apply(match_quote(a, Order(S, 'buy', 500), Quote(D('10'), D('10'))))
    assert not allowed('sell', 100)  # locked until settlement
    acct.end_of_day(date(2026, 12, 9), {S.symbol: D('10')})
    assert allowed('sell', 500) and allowed('sell', 100)
    assert not any(allowed(side, qty) for side, qty in [('sell', 501), ('buy', 100), ('sell', 0), ('sell', -1)])


def test_futures_margin_cap():
    f = load_market("futures_cn")
    au = f.instrument("au2702", "au")
    acct = Account(f, D("1000000"))
    lim = RiskLimits(futures_name_margin=D("1"), trade_risk=D("1"))
    assert check_order(lim, DayState(), acct, Order(au, "buy", 2), D("600"), {}, stop=D("590")).ok
    d = check_order(lim, DayState(), acct, Order(au, "buy", 6), D("600"), {}, stop=D("590"))   # 360k margin > 30%
    assert not d.ok and any("保证金占用" in r for r in d.reasons)


def test_futures_name_margin_stop_and_trade_risk():
    f = load_market("futures_cn")
    au = f.instrument("au2702", "au")
    acct = Account(f, D("1000000"))
    lim = RiskLimits()
    assert check_order(lim, DayState(), acct, Order(au, "buy", 1), D("600"), {}, stop=D("597")).ok   # 3k = 0.3%
    d = check_order(lim, DayState(), acct, Order(au, "buy", 1), D("600"), {})
    assert not d.ok and any("没有止损" in r for r in d.reasons)
    d = check_order(lim, DayState(), acct, Order(au, "sell", 1), D("600"), {}, stop=D("606"))   # 6k = 0.6%
    assert not d.ok and any("打到止损" in r for r in d.reasons)
    d = check_order(lim, DayState(), acct, Order(au, "buy", 2), D("600"), {}, stop=D("599"))    # 120k margin = 12%
    assert not d.ok and any("单个品种保证金" in r for r in d.reasons)


# ---- preflight -------------------------------------------------------------------------
def test_preflight(a, tmp_path: Path):
    day = date(2026, 12, 9)
    good = preflight.run(a, day, [preflight.data_fresh(lambda m: date(2026, 12, 8)),
                                  preflight.disk_free(tmp_path, 0.0),
                                  preflight.probe("broker", lambda: True)])
    assert good.passed
    stale = preflight.run(a, day, [preflight.data_fresh(lambda m: date(2026, 12, 5)),
                                   preflight.probe("ai", lambda: 1 / 0),
                                   preflight.holidays_covered])
    assert not stale.passed
    assert {r.key for r in stale.failed} == {"data_fresh", "ai", "holidays_covered"}
    weekend = preflight.run(a, date(2026, 12, 12), [])
    assert not weekend.passed


def test_empty_required_preflight_cannot_allow():
    from datetime import date
    from fanren.core.preflight import CheckResult, PreflightReport
    report = PreflightReport("futures_cn", date(2026, 12, 10))
    assert not report.passed
    report.results.append(CheckResult("optional", True, required=False))
    assert not report.passed
