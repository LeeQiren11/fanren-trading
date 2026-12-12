"""V1.5 tests for dependency ordering of simulated futures legs."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from fanren.store import Store
from test_v15_restart import KEY, NOW, SYMBOL, desk, seed


def test_roll_waits_for_complete_exit_and_never_backfills(tmp_path):
    path = tmp_path / 'roll.sqlite'
    new_symbol = 'au2704'
    s = Store(path)
    seed(s)
    d = desk(s)
    original = d.feed.contract_1h(SYMBOL)[0]
    d.cycle(NOW)
    s.put('roll:futures_cn:au', {'main': '2704'})
    for hour in range(5):
        visible = NOW + timedelta(hours=hour)
        d = desk(s)
        old = [replace(original, ts=NOW + timedelta(hours=i), volume=(80, 0, 1, 1, 80)[i])
               for i in range(hour + 1)]
        new = [replace(original, symbol=new_symbol, ts=b.ts) for b in old]
        d.feed.signal_1h = lambda _: new
        d.feed.contract_1h = lambda symbol: old if symbol == SYMBOL else new
        d.cycle(visible)
        fills = s.load_fills('futures_cn', 'shadow', 'fixture')
        expected = [(SYMBOL, 'buy', 2)]
        if hour >= 2:
            expected.append((SYMBOL, 'sell', 1))
        if hour >= 3:
            expected.append((SYMBOL, 'sell', 1))
        if hour >= 4:
            expected.append((new_symbol, 'buy', 2))
        assert [row[1:4] for row in fills] == expected
        assert (s.get(KEY) or {}).get('protected_qty', 0) == (2 if hour < 2 else 1 if hour == 2 else 0)
        if hour == 4:
            assert Decimal(fills[-1][5]) == Decimal('20')
            assert s.get(f'pos:futures_cn:shadow:fixture:{new_symbol}')['protected_qty'] == 2
        s.db.close()
        s = Store(path)
    s.db.close()
