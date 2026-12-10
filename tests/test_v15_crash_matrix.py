"""T7: kill a separate OS process immediately after SQLite row mutation.

All enabled boundaries run 50 times each. SQL triggers are connection-local;
no crash code or production database is shipped or required by the runner.
"""
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from test_v15_restart import KEY, NOW, SYMBOL, desk, seed
from fanren.data.futures import IBar
from fanren.store import Store

QUEUE = 'pending:futures_cn'
BOUNDARIES = {
    'open': [('insert', 'fills', '1'), ('insert', 'kv', f"NEW.k='{KEY}'"),
             ('insert', 'decisions', '1'), ('update', 'kv', f"NEW.k='{QUEUE}'")],
    'close': [('insert', 'fills', '1'), ('delete', 'kv', f"OLD.k='{KEY}'"),
              ('insert', 'decisions', '1'), ('update', 'kv', f"NEW.k='{QUEUE}'")],
    'stop': [('insert', 'fills', '1'), ('delete', 'kv', f"OLD.k='{KEY}'"),
             ('insert', 'decisions', "NEW.action='止损触发'"), ('insert', 'decisions', "NEW.action='止损'")],
}

for writes in BOUNDARIES.values():
    writes.extend([("insert", "decision_fills", "1"), ("insert", "kv", "NEW.k LIKE 'bar_volume:%'")])


def cycle(s, scenario):
    d = desk(s)
    now = NOW if scenario == 'open' else NOW + timedelta(hours=1)
    if scenario != 'open':
        low = '594' if scenario == 'stop' else '599'
        bar = IBar(SYMBOL, now, *(Decimal(n) for n in ('600', '601', low, '600')), 80)
        d.feed.signal_1h = d.feed.contract_1h = lambda _: [bar]
    d.cycle(now)


def prepare(path, scenario):
    s = Store(path)
    with closing(s.db):
        seed(s)
        order, = s.get(QUEUE)
        order["decision_id"] = s.log_decision(NOW-timedelta(hours=1), "futures_cn", "1h", "fixture",
                                              SYMBOL, 1, "进场信号", "shadow", "crash-matrix")
        s.put(QUEUE, [order])
        if scenario != 'open':
            cycle(s, 'open')
            if scenario == 'close':
                d = desk(s)
                d._queue(d._close_order(s.get(KEY), NOW))


def state(s):
    fills = s.load_fills('futures_cn', 'shadow')
    meta = s.get(KEY)
    return fills, meta, s.get(QUEUE), s.db.execute('SELECT ts,action,reason FROM decisions ORDER BY id').fetchall()


def copy_db(source, dest):
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)


@pytest.mark.parametrize('scenario,index', [(k, i) for k, v in BOUNDARIES.items() for i in range(len(v))])
def test_crash_matrix(tmp_path, scenario, index):
    base = tmp_path / 'before.sqlite'
    reference = tmp_path / 'reference.sqlite'
    prepare(base, scenario)
    copy_db(base, reference)
    s = Store(reference)
    with closing(s.db):
        cycle(s, scenario)
        truth = state(s)
        assert [row[2:4] for row in truth[0]] == ([('buy', 2)] if scenario == 'open' else [('buy', 2), ('sell', 2)])
        assert (truth[1] is not None) == (scenario == 'open')
        assert truth[2] == []
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
    for attempt in range(50):
        path = tmp_path / f'attempt-{attempt}.sqlite'
        copy_db(base, path)
        child = subprocess.run([sys.executable, __file__, str(path), scenario, str(index)], env=env, timeout=20)
        assert child.returncode == 73, (scenario, index, attempt, child.returncode)
        recovered = Store(path)
        with closing(recovered.db):
            fills, meta, _, _ = state(recovered)
            net = sum(r[3] if r[2]=='buy' else -r[3] for r in fills)
            assert abs(net) == (meta or {}).get("protected_qty", 0), (scenario, index, attempt)
            assert bool(net) == bool(meta), (scenario, index, attempt)
            cycle(recovered, scenario)
            cycle(recovered, scenario)
            assert state(recovered) == truth, (scenario, index, attempt)


if __name__ == '__main__':
    path, scenario, index = sys.argv[1:]
    s = Store(path)
    event, table, predicate = BOUNDARIES[scenario][int(index)]
    s.db.create_function('interrupt_process', 0, lambda: os._exit(73))
    s.db.execute(f'CREATE TEMP TRIGGER crash_boundary AFTER {event} ON {table} WHEN {predicate} BEGIN SELECT interrupt_process(); END')
    cycle(s, scenario)
