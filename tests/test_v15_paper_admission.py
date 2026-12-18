"""Use fixed feed/valuation inputs, normal scheduler and a prior approved research trial."""
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal as D
import json

from fanren.core.risk import RiskLimits
from fanren.core.scheduler import tick
from fanren.data.futures import IBar
from fanren.store import Store
from test_v15_scheduler_trace import NOW, SYMBOL, runner
from test_v15_restart import session_hours


def test_paper_cycle_after_seven_observed_sessions(tmp_path, monkeypatch):
    store = Store(tmp_path / "admitted.db")
    r = runner(store, tmp_path)
    r.cfg["capital"]["futures_cn"] = "5000000"
    r.cfg["futures"].update(max_leverage=2, orders_per_hour=4, orders_per_day=8,
                            valuation_max_age_seconds=900)
    r.cfg["portfolio"] = {"accounts":{"domestic":["futures_cn","CNY"]}}
    limits = replace(RiskLimits.load(), max_drawdown=D("0.05"))
    monkeypatch.setattr(RiskLimits, "load", lambda: limits)
    plugin = r.plugins["futures_cn"]
    plugin.apply_calendar(2026, [])
    # The admission test starts with a formal research trial. Its seven sessions are earned below.
    from fanren.research.book import Book
    Book(store)
    store.db.execute("INSERT INTO trials(ts,period,market,name,fingerprint,params,author,gates,tier)"
                     " VALUES(?,?,?,?,?,?,?,?,?)", ((NOW-timedelta(days=20)).isoformat(), "2026Q4", "futures_cn",
                     "donchian@1h","sample-locked-v1","{}","test","[]","formal"))
    feed = r.feeds["futures_cn"]
    signal, contract = feed.signal_1h, feed.contract_1h
    for days_back in (9,8,7,6,3,2,1):
        cut = NOW - timedelta(days=days_back)
        def bars(sym):
            return [IBar(sym,ts,D(600),D(601),D(599),D(600),100) for ts in session_hours(cut,40)]
        feed.signal_1h, feed.contract_1h = bars, bars
        r.hourly(cut+timedelta(minutes=3))
    assert store.db.execute("SELECT count(*) FROM shadow_sessions").fetchone()[0] == 7
    feed.signal_1h, feed.contract_1h = signal, contract
    day = NOW.astimezone(plugin.tz).date()
    jobs = [j for j in r.jobs() if j.name == "futures_cn.preflight"]
    pre, = tick(store, jobs, datetime.combine(day, time(8,41), plugin.tz))
    assert pre.status == "ran", pre.detail
    opening = datetime.combine(NOW.date(),time(),timezone.utc)
    mark = dict(account="domestic",market="futures_cn",currency="CNY",equity="5000000",rate="1",
                source="independent-fixture",at=opening.isoformat())
    for hour in range(3):
        now = NOW + timedelta(hours=hour,minutes=3)
        packet = dict(cut=now.isoformat(),opening=[mark],current=[dict(mark,at=now.isoformat())])
        (tmp_path/"portfolio-marks.json").write_text(json.dumps(packet))
        r.hourly(now)
    fills = store.load_fills("futures_cn","paper","desk")
    assert [(symbol,side,qty,D(px),D(fee)) for _,symbol,side,qty,px,fee,_ in fills] == [
        (SYMBOL,"buy",1,D(603),D(10)), (SYMBOL,"sell",1,D(590),D(10))]
    acct = r.desk("futures_cn").account("paper","desk")
    assert acct.cash == D(4986980) and not acct.positions
    folder = tmp_path/"statements"/"futures_cn"/day.isoformat()
    folder.mkdir(parents=True)
    (folder/"desk.json").write_text(json.dumps(dict(market="futures_cn", mode="paper",tag="desk",day=day.isoformat(),
        source="independent-fixture",fills=[[SYMBOL,"buy",1,"603","10"],[SYMBOL,"sell",1,"590","10"]])))
    reconciled, = tick(store,[j for j in r.jobs() if j.name=="futures_cn.reconciliation"],
                       datetime.combine(day,time(17,46),plugin.tz))
    assert reconciled.status == "ran", reconciled.detail
