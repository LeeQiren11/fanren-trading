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


def desk(store):
    cfg = load_paper()
    cfg['futures_cn'] = {'products': {'au': 'AU'}}
    bar = IBar(SYMBOL, NOW, *(Decimal(n) for n in ('600', '601', '599', '600')), 80)
    feed = Feed(lambda _: [bar], lambda _: [bar], lambda *_: {'2702': 100})
    return FuturesDesk(store, 'futures_cn', feed, cfg)


def seed(store):
    desk(store)._queue(dict(symbol=SYMBOL, mode='shadow', tag='fixture', team='1h', setup='fixture',
                            kind='open', side=1, ref='600', stop='596', after=(NOW-timedelta(hours=1)).isoformat()))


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
