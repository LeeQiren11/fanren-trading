"""Offline replay via Runner.hourly, without inserting an order or a fill."""
import os
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from fanren.data.futures import IBar
from fanren.run import Runner
from fanren.store import Store
from fanren.trading.futures_desk import Feed
from test_v15_restart import NOW, SYMBOL, session_hours


def runner(s, folder):
    def bars(sym):
        history = [(600,601,599,600)]*35 + [(600,604,599,603),(603,604,602,603),(590,591,588,590)]
        hours = session_hours(NOW-timedelta(hours=1), 35) + [NOW+timedelta(hours=h) for h in (0,1,2)]
        return [IBar(sym,ts,*(D(v) for v in row),100) for ts,row in zip(hours,history)]
    feed = Feed(lambda _: bars('AU0'), bars, lambda *_: {'2702':100})
    r = Runner(s,folder,{'futures_cn':feed,'comex':Feed(lambda _:[],lambda _:[])})
    r.cfg['futures_cn']={'products':{'au':'AU'}}
    return r


@pytest.mark.parametrize('crash',[False,True],ids=['normal','restart'])
def test_trace_from_scheduler(tmp_path,crash):
    path=tmp_path/'paper.sqlite'
    s=Store(path)
    runner(s,tmp_path).hourly(NOW+timedelta(minutes=3))
    decision=s.db.execute("SELECT id FROM decisions WHERE setup='donchian@1h' AND action='进场信号' AND symbol=?",(SYMBOL,)).fetchone()[0]
    if crash:
        s.db.close()
        child=subprocess.run([sys.executable,__file__,str(path)],env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])},timeout=20)
        assert child.returncode==73
        s=Store(path)
    r=runner(s,tmp_path)
    for hour in (1,2):
        r.hourly(NOW+timedelta(hours=hour,minutes=3))
        assert s.get('cycle:futures_cn')['status']=='ok'
    rows=s.db.execute('SELECT side,qty,price,fees FROM fills JOIN decision_fills ON fills.id=fill_id WHERE decision_id=? ORDER BY fill_id',(decision,)).fetchall()
    assert [(side,qty,D(px),D(fee)) for side,qty,px,fee in rows]==[('buy',2,D(603),D(20)),('sell',2,D(590),D(20))]
    assert s.get('pos:futures_cn:shadow:donchian@1h:'+SYMBOL) is None
    account=r.desk('futures_cn').account('shadow','donchian@1h')
    from fanren.core.reconciliation import reconcile_trade
    statement=[('buy',2,D(603),D(20)),('sell',2,D(590),D(20))]
    result=reconcile_trade(s,decision,NOW.date(),'fixed-independent-v1',statement)
    assert result[1] == 1
    assert reconcile_trade(s,decision,NOW.date(),'fixed-independent-v1',statement)==result
    assert reconcile_trade(s,decision,NOW.date(),'mismatched-fee',[statement[0],('sell',2,D(590),D(21))])[1]==0
    from datetime import datetime, time
    import json
    from fanren.core.scheduler import tick
    day = NOW.date()
    folder = tmp_path / "statements" / "futures_cn" / day.isoformat()
    folder.mkdir(parents=True)
    (folder / "shadow.json").write_text(json.dumps(dict(market="futures_cn", mode="shadow", tag="donchian@1h",
        day=day.isoformat(), source="fixed-independent-v1", fills=[[SYMBOL,*row] for row in statement]), default=str))
    jobs = [j for j in r.jobs() if j.name=="futures_cn.reconciliation"]
    outcome, = tick(s, jobs, datetime.combine(day, time(17,46), r.plugins["futures_cn"].tz))
    assert outcome.status == "ran", outcome.detail
    from fanren.desk.queries import decision as get_trace
    daily, = get_trace(s, decision)["daily_statements"]
    assert daily["matched"] and len(daily["trace"]) == 2
    print(f'decision_id={decision} reconciliation_id={result[0]} end_equity={account.equity({})} net_qty=0')
    assert account.equity({})==D(3000000)-2*1000*(603-590)-40


if __name__=='__main__':
    p=Path(sys.argv[1]); s=Store(p); record=s.record_fill
    def cut(*args,**kwargs):
        record(*args,**kwargs); os._exit(73)
    s.record_fill=cut
    runner(s,p.parent).hourly(NOW+timedelta(hours=1,minutes=3))


def test_comex_delivery_month_trace(tmp_path):
    s = Store(tmp_path / "comex.sqlite")
    original = runner(s, tmp_path)
    original.cfg["capital"]["comex"] = "30000"
    original.cfg["comex"]["products"] = {"MGC": "GC=F"}
    source = original.feeds["futures_cn"]
    from dataclasses import replace
    # Continuous series is 10% higher. Execution and fees use the month's raw prices.
    def signals(_):
        return [replace(b, symbol="GC=F", open=b.open*D("1.1"), high=b.high*D("1.1"),
                        low=b.low*D("1.1"), close=b.close*D("1.1")) for b in source.signal_1h("au")]
    original.feeds["comex"] = Feed(signals, source.contract_1h, delivery_months={"MGC": "MGC2702"})
    for hour in (0, 1, 2):
        original.hourly(NOW + timedelta(hours=hour, minutes=3))
        assert s.get("cycle:comex")["status"] == "ok"
    decision, = s.db.execute("SELECT id FROM decisions WHERE market='comex' AND setup='donchian@1h' "
                             "AND action='进场信号' AND symbol='MGC2702'").fetchone()
    expected = [("buy", 2, D(603), D("1.70")), ("sell", 2, D(590), D("1.70"))]
    from fanren.core.reconciliation import reconcile_trade
    assert reconcile_trade(s, decision, NOW.date(), "comex-month-v1", expected)[1] == 1
    acct = original.desk("comex").account("shadow", "donchian@1h")
    assert not acct.positions and acct.cash == D("29736.60")
