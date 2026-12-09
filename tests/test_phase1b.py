from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from fanren.core.ledger import Account
from fanren.core.matcher import Order, Quote, match_quote
from fanren.core.scheduler import Job, tick
from fanren.data.tencent_kline import DailyBar
from fanren.markets import load_market
from fanren.markets.base import Instrument
from fanren.rules import contract, indicators as ind
from fanren.store import Store

SH = ZoneInfo("Asia/Shanghai")


# ---- store -------------------------------------------------------------------------------
def test_bars_roundtrip_and_last_day():
    s = Store()
    bars = [DailyBar("sh600519", date(2026, 12, d), D("1500.10"), D("1510"), D("1490"), D("1505.55"), 30000, "none")
            for d in (7, 8)]
    assert s.upsert_bars("cn_a", bars, source="tencent") == 2
    s.upsert_bars("cn_a", bars[-1:], source="tencent")            # idempotent
    got = s.load_bars("cn_a", "sh600519")
    assert len(got) == 2 and got[-1].close == D("1505.55") and not got[-1].estimated
    assert s.last_bar_day("cn_a") == date(2026, 12, 8)


def test_calendar_year_coverage():
    s = Store()
    days = {date(2026, 1, 1) + timedelta(days=i): True for i in range(365)}
    days[date(2026, 10, 1)] = False
    s.save_calendar("cn_a", {k: v for k, v in days.items() if k.month < 12}, "szse")
    assert s.holidays("cn_a", 2026) is None                       # December missing
    s.save_calendar("cn_a", days, "szse")
    assert s.holidays("cn_a", 2026) == [date(2026, 10, 1)]


def test_fill_journal():
    a = load_market("cn_a")
    s = Store()
    f = match_quote(a, Order(Instrument("sh600000", "cn_a"), "buy", 100), Quote(D("10"), D("10")))
    s.record_fill("cn_a", f, "paper", tag="trend")
    with pytest.raises(ValueError):
        s.record_fill("cn_a", f, "live")
    assert s.db.execute("SELECT count(*) FROM fills").fetchone()[0] == 1


# ---- scheduler ---------------------------------------------------------------------------
def _jobs(a, log):
    return [Job("cn_a.buy_window", a, time(9, 31), lambda d: log.append(("buy", d)) or "ok",
                window=timedelta(minutes=29)),
            Job("cn_a.evening_scan", a, time(19, 0), lambda d: log.append(("scan", d)), catch_up=True)]


def test_scheduler_once_per_day_and_missed():
    a, s, log = load_market("cn_a"), Store(), []
    jobs = _jobs(a, log)
    assert tick(s, jobs, datetime(2026, 12, 9, 9, 0, tzinfo=SH)) == []
    r = tick(s, jobs, datetime(2026, 12, 9, 9, 35, tzinfo=SH))
    assert [x.status for x in r] == ["ran"]
    assert tick(s, jobs, datetime(2026, 12, 9, 9, 40, tzinfo=SH)) == []          # once per day
    # server down all day: buy window missed, evening scan still runs late the same evening
    r = tick(s, jobs, datetime(2026, 12, 10, 21, 0, tzinfo=SH))
    assert {x.job: x.status for x in r} == {"cn_a.buy_window": "missed", "cn_a.evening_scan": "ran"}
    assert ("buy", date(2026, 12, 10)) not in log
    assert tick(s, jobs, datetime(2026, 12, 12, 10, 0, tzinfo=SH)) == []         # Saturday


def test_scheduler_failure_is_recorded():
    a, s = load_market("cn_a"), Store()
    boom = Job("cn_a.boom", a, time(15, 30), lambda d: 1 / 0, catch_up=True)
    r = tick(s, [boom], datetime(2026, 12, 9, 15, 31, tzinfo=SH))
    assert r[0].status == "failed" and "ZeroDivisionError" in r[0].detail
    assert s.job_status("cn_a.boom", date(2026, 12, 9)) == "failed"


# ---- rules -------------------------------------------------------------------------------
def test_indicators_basic():
    c = [1, 2, 3, 4, 5, 6]
    assert ind.sma(c, 3)[:3] == [None, None, 2.0] and ind.sma(c, 3)[-1] == 5.0
    assert ind.ema(c, 3)[2] == 2.0 and ind.ema(c, 3)[3] == 3.0
    assert ind.rsi(list(range(1, 30)), 14)[-1] == 100.0
    h, l, cl = [10] * 20, [9] * 20, [9.5] * 20
    assert ind.atr(h, l, cl, 14)[-1] == pytest.approx(1.0)
    dif, dea, hist = ind.macd([float(i) for i in range(60)])
    assert hist[-1] == pytest.approx(0.0, abs=1e-9) and dif[-1] == pytest.approx(7.0)
    assert ind.bias([10, 10, 11], 3)[-1] == pytest.approx((11 / (31 / 3) - 1) * 100)
    assert ind.highest([1, 5, 2], 2) == [None, 5.0, 5.0]


def test_contract_lock():
    core = {"ma_fast": 20, "ma_slow": 60, "bias_max": "0.25"}
    locked = {"trend_a": contract.Contract("trend_a", contract.fingerprint(core))}
    contract.check("trend_a", dict(core), locked)
    contract.check("new_name", {"x": 1}, locked)                   # unlocked names pass
    with pytest.raises(contract.ContractViolation):
        contract.check("trend_a", {**core, "bias_max": "0.30"}, locked)
    assert 'fingerprint = "' in contract.toml_entry("trend_a", core)
    assert contract.load() == {}


def test_calendar_from_store_feeds_plugin_and_preflight():
    from fanren.core import preflight
    a, s = load_market("cn_a"), Store()
    days = {date(2027, 1, 1) + timedelta(days=i): True for i in range(365)}
    for d in (date(2027, 1, 1), date(2027, 2, 8)):
        days[d] = False
    s.save_calendar("cn_a", days, "szse")
    assert not preflight.holidays_covered(a, date(2027, 1, 4)).passed
    a.apply_calendar(2027, s.holidays("cn_a", 2027))
    assert preflight.holidays_covered(a, date(2027, 1, 4)).passed
    assert not a.is_trading_day(date(2027, 2, 8))
    assert a.prev_trading_day(date(2027, 1, 4)) == date(2026, 12, 31)
