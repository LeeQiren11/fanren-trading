from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from fanren.store import Store
from test_v15_restart import desk, seed, NOW, SYMBOL, KEY


@pytest.mark.parametrize('blocked', ['zero','locked','thin'])
def test_trigger_survives_no_counterparty_and_rebound(tmp_path, blocked):
    path = tmp_path/'journal.db'
    s = Store(path)
    seed(s)
    d = desk(s)
    d.cycle(NOW)
    first = d.feed.contract_1h(SYMBOL)[0]
    lower = d.plugin.price_limits(d.inst(SYMBOL), first.close)[0]
    prices = (lower,)*4 if blocked=='locked' else (D('598'),D('600'),D('595'),D('597'))
    bar = replace(first, ts=NOW+timedelta(hours=1), open=prices[0], high=prices[1], low=prices[2], close=prices[3], volume={'zero':0,'locked':80,'thin':1}[blocked])
    d.feed.contract_1h = lambda _: [first,bar]
    d.cycle(bar.ts)
    assert len(s.load_fills('futures_cn','shadow')) == 1
    assert s.get(KEY)['trigger_reason'] == '止损'
    s.db.close()
    s = Store(path)
    d = desk(s)
    # Use a valid rebound above the stop but inside the following session's band.
    rebound = replace(first, ts=bar.ts+timedelta(hours=1), open=D('597'), high=D('597.5'), low=D('596.5'), close=D('597'))
    d.feed.contract_1h = lambda _: [first,bar,rebound]
    d.cycle(rebound.ts)
    d.cycle(rebound.ts)
    fills = s.load_fills('futures_cn','shadow')
    assert [(f[2],f[3]) for f in fills] == [('buy',2),('sell',2)]
    assert D(fills[-1][4]) == rebound.open
    assert s.get(KEY) is None
