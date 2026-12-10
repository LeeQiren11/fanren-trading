from datetime import timedelta
from fanren.alerts import check, deliver
from fanren.store import Store
from test_v15_restart import NOW


def test_outage_notification_and_receipt_survive_restart(tmp_path):
    path = tmp_path / "watch.sqlite"
    store = Store(path)
    store.put("runner_heartbeat", NOW.isoformat())
    store.put("feed_health:futures_cn", {"ok":False})
    check(store, NOW)
    def offline(_):
        raise OSError()
    deliver(store, offline, NOW)
    store.db.close()
    store = Store(path)
    received = []
    for minute in (1, 2):
        at = NOW + timedelta(minutes=minute)
        check(store, at)
        deliver(store, received.append, at)
    assert [e["kind"] for e in received] == ["feed:futures_cn"]
    store.put("feed_health:futures_cn", {"ok":True})
    check(store, at)
    assert store.db.execute("SELECT delivered,resolved FROM alerts").fetchone() == (
        (NOW + timedelta(minutes=1)).isoformat(), at.isoformat())
