from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from fanren.data.futures import SourceError
from fanren.store import Store
from test_v15_restart import NOW, KEY, SYMBOL, desk, seed


@pytest.mark.parametrize('contract_available', [True, False])
def test_signal_failure_cannot_block_exit_or_open_old_queue(tmp_path, contract_available):
    s = Store(tmp_path/'outage.sqlite')
    seed(s)
    d = desk(s)
    first = d.feed.contract_1h(SYMBOL)[0]
    d.cycle(NOW)
    order = dict(symbol=SYMBOL, mode='shadow', tag='second', team='1h', setup='second',
                 kind='open', side=1, ref='600', stop='596', after=NOW.isoformat())
    d._queue(order)
    def offline(_):
        raise SourceError('offline fixture')
    d.feed.signal_1h = offline
    last = replace(first, ts=NOW+timedelta(hours=1), open=Decimal(590), high=Decimal(591), low=Decimal(588), close=Decimal(590))
    d.feed.contract_1h = (lambda _: [first,last]) if contract_available else offline
    with pytest.raises(SourceError):
        d.cycle(last.ts)
    assert not s.load_fills('futures_cn','shadow','second')
    assert not s.get('pending:futures_cn')
    assert s.get('feed_health:futures_cn')['ok'] is False
    fills = s.load_fills('futures_cn','shadow','fixture')
    assert len(fills) == (2 if contract_available else 1)
    assert bool(s.get(KEY)) is not contract_available
    with pytest.raises(SourceError):
        d.cycle(last.ts)
    assert s.load_fills('futures_cn','shadow','fixture') == fills


def test_unavailable_risk_does_not_interrupt_protection(tmp_path, monkeypatch):
    from fanren.core.risk import RiskLimits
    from test_v15_scheduler_trace import runner
    store = Store(tmp_path / "risk-outage.db")
    r = runner(store, tmp_path)
    for hour in (0, 1):
        r.hourly(NOW + timedelta(hours=hour, minutes=3))
    assert len(store.load_fills("futures_cn", "shadow", "donchian@1h")) == 1
    def offline():
        raise OSError("risk file unavailable")
    monkeypatch.setattr(RiskLimits, "load", offline)
    r.cfg["portfolio"] = {"accounts":{"a":["futures_cn","CNY"]}}
    r.hourly(NOW + timedelta(hours=2, minutes=3))
    assert not store.get("portfolio_assessment")["valid"]
    assert store.get("cycle:futures_cn")["status"] == "ok"
    assert [row[2] for row in store.load_fills("futures_cn","shadow","donchian@1h")] == ["buy", "sell"]
