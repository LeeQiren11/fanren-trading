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


def test_binding_and_residual_reservation():
    store = Store()
    venue = ReplayGateway()
    with pytest.raises(ValueError, match="路由"):
        OrderService(store, venue, "production", "shadow")
    with pytest.raises(ValueError, match="模式"):
        OrderService(store, venue, "test", "shadow", mode="live")
    assert not venue.orders
    service = OrderService(store, venue, "test", "shadow")
    order = Intent("protected", "au2702", "buy", 10, D(60000), D(596))
    broker = service.submit(order)["broker"]
    assert service.account_state()["reserved"] == 600000
    service.apply(order.client, Report(order.client, broker, (Execution("a", 4, D(600), D(40)),)))
    assert service.account_state() == dict(positions={"au2702":4}, local_stop_quantity={"au2702":4},
                                           fees=D(40), reserved=D(360000), cash_change=D(-2440))
    service.cancel(order.client)
    assert service.account_state()["reserved"] == 0
    venue.online = False
    assert service.state(order.client)["cancelled"] == 6


def test_ten_minute_disconnect_recovers_external_fill_and_checks_cash(tmp_path):
    from datetime import timedelta
    from test_v15_restart import NOW
    venue = ReplayGateway()
    path = tmp_path / "broker.db"
    store = Store(path)
    svc = OrderService(store, venue, "test", "shadow")
    holding = Intent("holding","XYZ","buy",1)
    pending = Intent("limit","XYZ","buy",2,D(10))
    for order in (holding, pending):
        svc.submit(order)
    venue.orders["holding"] = Report("holding","replay-holding",(Execution("first",1,D(10),D(1)),))
    svc.apply("holding", venue.orders["holding"])
    svc.disconnect(NOW)
    venue.online = False
    with pytest.raises(ValueError, match="断线"):
        svc.submit(Intent("another","XYZ","buy",1))
    venue.orders["limit"] = Report("limit","replay-limit",(Execution("second",1,D(9),D(1)),))
    store.db.close()
    svc = OrderService(Store(path), venue, "test", "shadow")
    venue.online = True
    statement = dict(positions={"XYZ":2}, fees=D(2), cash_change=D(-21), reserved=D(10), orders={
        "holding":dict(broker="replay-holding",status="filled",filled=1,remaining=0,cancelled=0),
        "limit":dict(broker="replay-limit",status="partial",filled=1,remaining=1,cancelled=0)})
    now = NOW + timedelta(minutes=10)
    assert not svc.reconnect(now, dict(statement, cash_change=D(0)))
    assert svc.reconnect(now, statement)
    assert svc.reconnect(now, statement)
    assert svc.store.db.execute("SELECT count(*) FROM gateway_fills").fetchone() == (2,)
