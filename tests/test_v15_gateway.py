from decimal import Decimal as D

import pytest

from fanren.store import Store
from fanren.trading.gateway import Execution, Intent, OrderService, ReplayGateway, Report


ORDER = Intent("decision-31", "au2702", "buy", 10)


def test_ack_loss_restart_lookup_and_external_fill(tmp_path):
    path = tmp_path / "account.sqlite"
    store = Store(path)
    venue = ReplayGateway()
    service = OrderService(store, venue, "test", "shadow")
    venue.lose_ack = True
    assert service.submit(ORDER)["status"] == "accepted"
    venue.online = False
    assert service.recover(ORDER.client)["status"] == "unknown"
    store.db.close()
    service = OrderService(Store(path), venue, "test", "shadow")
    with pytest.raises(ValueError, match="unresolved"):
        service.submit(Intent("new", "au2702", "buy", 1))
    venue.online = True
    report = venue.lookup(ORDER.client)
    venue.orders[ORDER.client] = Report(report.client, report.broker, (Execution("e1", 4, D(600), D(40)),))
    assert service.submit(ORDER)["remaining"] == 6
    assert len(venue.orders) == 1
    assert service.cancel(ORDER.client)["cancelled"] == 6


@pytest.mark.parametrize("cancel_first", [True, False])
def test_execution_replay_and_cancel_race(tmp_path, cancel_first):
    store = Store(tmp_path / "gateway.sqlite")
    venue = ReplayGateway()
    service = OrderService(store, venue, "test", "shadow")
    broker = service.submit(ORDER)["broker"]
    fills = (Execution("B", 3, D(602), D(30)), Execution("A", 1, D(600), D(10)))
    if cancel_first:
        service.cancel(ORDER.client)
    for fill in (*fills, *fills):
        service.apply(ORDER.client, Report(ORDER.client, broker, (fill,)))
    end = service.cancel(ORDER.client)
    assert end == dict(broker=broker, status="cancelled", filled=4, remaining=0, cancelled=6)
    rows = store.db.execute("SELECT qty,price,fee FROM gateway_fills").fetchall()
    assert sum(q*D(p) for q,p,_ in rows) == D(2406)
    assert sum(D(f) for _,_,f in rows) == D(40)
    with pytest.raises(ValueError, match="conflicting"):
        service.apply(ORDER.client, Report(ORDER.client, broker, (Execution("A", 2, D(600), D(10)),)))
    assert service.state(ORDER.client) == end
