from datetime import date, datetime, time, timedelta
from decimal import Decimal as D

import pytest

from fanren.core.reconciliation import reconcile_trade
from fanren.core.scheduler import tick
from fanren.data.tencent_kline import DailyBar
from fanren.run import Runner
from fanren.store import Store


@pytest.mark.parametrize("mid,symbol,lot,fees", [
    ("cn_a", "sh600000", 100, ("5.04", "6.84")),
    ("hk", "00700", 100, ("21.34", "21.30")),
    ("us", "XYZ", 1, ("2.27", "2.46")),
])
def test_shadow_statement_through_scheduler(tmp_path, mid, symbol, lot, fees):
    store = Store(tmp_path / "equity.sqlite")
    runner = Runner(store, tmp_path)
    plugin = runner.plugins[mid]
    plugin.apply_calendar(2026, [])
    store.put(f"equity_universe:{mid}", [dict(symbol=symbol, currency=plugin.currency, board="main",
                                             capital="100000", lot_size=lot, sector="finance", source="fixture-v1")])
    start = date(2026, 9, 8)
    days = [start + timedelta(days=i) for i in range(105) if (start + timedelta(days=i)).weekday() < 5]
    bars = []
    for i, day in enumerate(days[:64]):
        price = D(10) if i < 60 else [D(11), D(10), D(9), D(9)][i-60]
        bars.append(DailyBar(symbol, day, price, price + D("0.2"), price-D("0.2"), price, 20000, "none"))
    store.upsert_bars(mid, bars, source="offline-unadjusted")
    jobs = [j for j in runner.jobs() if j.name == mid + ".shadow"]
    for bar in bars[60:]:
        result, = tick(store, jobs, datetime.combine(bar.day, time(17, 6), plugin.tz))
        assert result.status == "ran", result.detail
    fills = store.load_fills(mid, "shadow")
    qty = 454 if mid == "us" else 400
    assert [f[2:4] for f in fills] == [("buy", qty), ("sell", qty)]
    decision, = store.db.execute("SELECT id FROM decisions WHERE market=?", (mid,)).fetchone()
    state = store.get(f"equity_shadow:{mid}:{symbol}")
    assert state["net"] == state["protected_qty"] == 0
    # Independent tariff arithmetic for the closing fill:
    # CNY: 5 + 3600*0.0005 + round(3600*0.00001,2).
    # HKD: 15 + ceil(3596*0.001) + 2 + 0.20 exchange + 0.10 levy.
    # USD: 454*0.005 + round(4086*0.0000278 + 454*0.000166,2).
    expected = [("buy", qty, D(10), D(fees[0])), ("sell", qty, D("8.99") if mid=="hk" else D("9.00"), D(fees[1]))]
    assert reconcile_trade(store, decision, bars[-1].day, "fixed-equity-v1", expected)[1] == 1, fills


def test_company_action_replay_and_half_day(tmp_path):
    from fanren.core.matcher import Fill
    from fanren.markets import load_market
    from fanren.markets.base import Fees, Instrument
    from fanren.trading.equity_desk import _account
    store = Store(tmp_path / "actions.db")
    us = load_market("us")
    inst = Instrument("XYZ", "us", currency="USD")
    tag = "trend_ma:XYZ"
    ts = datetime(2026, 12, 7, 10, tzinfo=us.tz)
    store.record_fill("us", Fill(inst, "buy", 10, D(100), Fees()), "shadow", tag, ts)
    store.put("actions:us:XYZ", [
        dict(day="2026-12-08", id="s", kind="split", value="2", source="fixture"),
        dict(day="2026-12-09", id="d", kind="cash", value="0.25", source="fixture")])
    acct, _ = _account(store, us, inst, tag, D(2000), date(2026,12,9))
    assert acct.position(inst).qty == 20 and acct.position(inst).avg_price == D(50)
    assert acct.cash == D(1005)
    hk = load_market("hk")
    hk.cfg["early_closes"] = {"2026-12-24":"12:00"}
    hk.apply_calendar(2026, [date(2026,12,25)])
    assert hk.is_open(datetime(2026,12,24,11,59,tzinfo=hk.tz))
    assert not hk.is_open(datetime(2026,12,24,13,tzinfo=hk.tz))
    assert hk.settlement_day(date(2026,12,24)) == date(2026,12,29)
