"""Replay legacy inconsistencies at startup; never manufacture missing stops."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fanren.core.matcher import Fill
from fanren.markets.base import Fees
from fanren.store import Store
from test_v15_scheduler_trace import runner
from test_v15_restart import NOW, SYMBOL, seed


@pytest.mark.parametrize('fault', ['missing', 'wrong_qty', 'wrong_side', 'legacy', 'stale'])
def test_restart_blocks_old_open_but_allows_exit(tmp_path, fault):
    path = tmp_path / 'old.sqlite'
    s = Store(path)
    r = runner(s,tmp_path)
    d = r.desk('futures_cn')
    # A separate account tag ensures the candidate isn't rejected merely because it holds the same symbol.
    key = 'pos:futures_cn:paper:legacy:'+SYMBOL
    m = dict(symbol=SYMBOL, tag='legacy', mode='paper', side=1, protected_qty=2,
             stop='560', setup='fixture', team='1h', entry='600', opened=NOW.isoformat(), checked=NOW.isoformat())
    if fault != 'stale':
        s.record_fill('futures_cn',Fill(d.inst(SYMBOL),'buy',2,Decimal('600'),Fees()),'paper','legacy',ts=NOW)
    if fault=='wrong_qty': m['protected_qty']=1
    if fault=='wrong_side': m['side']=-1
    if fault=='legacy': del m['protected_qty']
    if fault!='missing': s.put(key,m)
    seed(s)
    q=s.get('pending:futures_cn'); q[0].update(mode='paper',tag='desk'); s.put('pending:futures_cn',q)
    s.db.close()
    s=Store(path); r=runner(s,tmp_path)
    day=NOW.astimezone(r.plugins['futures_cn'].tz).date()
    s.claim_job('futures_cn.preflight', day); s.finish_job('futures_cn.preflight', day, 'ok')
    from datetime import timedelta
    r.hourly(NOW+timedelta(minutes=3))
    assert s.get('cycle:futures_cn')['status']=='ok'
    assert s.get('protection_gaps:futures_cn')[0]['symbol']==SYMBOL
    assert not s.load_fills('futures_cn','paper','desk')
    assert s.db.execute("SELECT COUNT(*) FROM decisions WHERE reason='成交净仓与保护记录不符'").fetchone()[0]==1
    if fault!='stale':
        r.desk('futures_cn')._queue(d._close_order(m,NOW))
        r.hourly(NOW+timedelta(hours=1,minutes=3))
        assert [row[2:4] for row in s.load_fills('futures_cn','paper','legacy')]==[('buy',2),('sell',2)]
        assert not s.get('protection_gaps:futures_cn')
