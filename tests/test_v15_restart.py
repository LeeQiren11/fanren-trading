"""Crash the real paper desk at a write boundary, never a live data source."""
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from fanren.data.futures import IBar
from fanren.store import Store
from fanren.trading.futures_desk import Feed, FuturesDesk, load_paper

NOW = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
SYMBOL = 'au2702'
KEY = 'pos:futures_cn:shadow:fixture:au2702'


def session_hours(end, n, market='futures_cn'):
    """n bar ends at or before `end`, oldest first, only hours that touch a trading session.

    The cleaning station still grades shut-market bars B (交易时段外). Earlier such bars do
    not block a later in-session entry, but a decision on the shut-market bar itself still does;
    fixtures that need entries still use trading hours."""
    from fanren.markets import load_market
    plugin, out, t = load_market(market), [], end
    while len(out) < n:
        if plugin.bar_in_session(t):
            out.append(t)
        t -= timedelta(hours=1)
    return out[::-1]


def desk(store):
    cfg = load_paper()
    cfg['futures_cn'] = {'products': {'au': 'AU'}}
    bar = IBar(SYMBOL, NOW, *(Decimal(n) for n in ('600', '601', '599', '600')), 80)
    feed = Feed(lambda _: [bar], lambda _: [bar], lambda *_: {'2702': 100})
    return FuturesDesk(store, 'futures_cn', feed, cfg)


def seed(store):
    desk(store)._queue(dict(symbol=SYMBOL, mode='shadow', tag='fixture', team='1h', setup='fixture',
                            kind='open', side=1, ref='600', stop='596', after=(NOW-timedelta(hours=1)).isoformat()))


def test_same_intent_not_enqueued_after_restart_or_fill(tmp_path):
    path = tmp_path / 'intent.sqlite'
    s = Store(path)
    seed(s)
    original, = s.get('pending:futures_cn')
    s.db.close()
    s = Store(path)
    seed(s)
    assert s.get('pending:futures_cn') == [original]
    desk(s).cycle(NOW)
    seed(s)
    assert not s.get('pending:futures_cn')
    assert len(s.load_fills('futures_cn', 'shadow')) == 1
    assert s.get('intent:futures_cn:' + original['client_id'])['signal_cut'] == original['after']


def test_partial_open_close_reloads_remaining_and_protection(tmp_path):
    path = tmp_path / 'partial.sqlite'
    s = Store(path)
    seed(s)
    history = []
    for i, (side, protected) in enumerate([('buy', 1), ('buy', 2), ('sell', 1), ('sell', 0)]):
        d = desk(s)
        now = NOW + timedelta(hours=i)
        history.append(IBar(SYMBOL, now, *(Decimal(n) for n in ('600','601','599','600')), 1))
        d.feed.signal_1h = d.feed.contract_1h = lambda _: history
        if i == 2:
            d._queue(d._close_order(s.get(KEY), now-timedelta(hours=1)))
        d.cycle(now)
        d.cycle(now)
        fills = s.load_fills('futures_cn', 'shadow')
        assert len(fills) == i+1 and fills[-1][2:4] == (side, 1)
        assert (s.get(KEY) or {}).get('protected_qty', 0) == protected
        assert bool(s.get('pending:futures_cn')) == (i % 2 == 0)
        s.db.close()
        s = Store(path)


def test_restart_after_fill(tmp_path):
    path = tmp_path / 'journal.sqlite'
    store = Store(path)
    seed(store)
    store.db.close()
    child = subprocess.run([sys.executable, __file__, str(path)], env={**os.environ,
                            'PYTHONPATH': str(Path(__file__).resolve().parents[1])}, timeout=15)
    assert child.returncode == 73
    recovered = Store(path)
    assert recovered.load_fills('futures_cn', 'shadow') == []
    assert len(recovered.get('pending:futures_cn')) == 1
    desk(recovered).cycle(NOW)
    desk(recovered).cycle(NOW)
    assert len(recovered.load_fills('futures_cn', 'shadow')) == 1
    assert recovered.get(KEY)['stop'] == '596'
    assert recovered.get('pending:futures_cn') == []


if __name__ == '__main__':
    s = Store(sys.argv[1])
    record = s.record_fill
    def crash(*args, **kwargs):
        record(*args, **kwargs)
        os._exit(73)
    s.record_fill = crash
    desk(s).cycle(NOW)
