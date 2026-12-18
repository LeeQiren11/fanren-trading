"""alerts under write contention: bounded retry, no crash, no lost or duplicated state."""
from datetime import datetime, timedelta, timezone

import pytest
import sqlite3

from fanren import alerts
from fanren.store import Store

NOW = datetime(2026, 12, 14, 3, 1, 47, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "t.db")


def _seed(store):
    store.put("runner_heartbeat", NOW.isoformat())
    store.put("feed_health:comex", {"ok": False})       # keeps the issue open between ticks
    store.db.execute("INSERT INTO alerts(kind,reason,opened) VALUES('feed:comex','行情中断',?)",
                     ((NOW - timedelta(minutes=10)).isoformat(),))


def _hold_lock(path, seconds):
    """A second writer holding the database, like the runner's cycle does."""
    other = Store(path)
    other.db.execute("BEGIN IMMEDIATE")
    other.db.execute("INSERT INTO kv VALUES('hold','1','x')")
    return other


def test_check_waits_out_a_short_lock(db, monkeypatch):
    store = Store(db)
    _seed(store)
    other = _hold_lock(db, 0.2)
    # release the writer from another thread while check() retries
    import threading
    threading.Timer(0.2, lambda: (other.db.execute("ROLLBACK"), other.db.close())).start()

    alerts.check(store, NOW)          # must not raise
    kinds = sorted(r[0] for r in store.db.execute("SELECT kind FROM alerts"))
    assert kinds == ["alert_delivery", "feed:comex"]      # breach row is expected too
    sla = store.get("alert_sla:1")
    assert sla is not None and sla["breached"] is True


def test_budget_exhaustion_leaves_work_for_the_next_tick(db, monkeypatch):
    monkeypatch.setattr(alerts, "LOCK_SLEEP", 0.05)
    store = Store(db)
    _seed(store)
    other = _hold_lock(db, 1.0)

    alerts.check(store, NOW)          # lock held past the budget: no exception, no partial write
    assert store.get("alert_sla:1") is None

    other.db.execute("ROLLBACK")
    other.db.close()

    alerts.check(store, NOW + timedelta(seconds=30))     # next tick recovers
    assert store.get("alert_sla:1")["breached"] is True
    alerts.check(store, NOW + timedelta(seconds=60))     # breach row gets its own SLA view
    assert store.get("alert_sla:2") is not None
    assert store.db.execute("SELECT count(*) FROM alerts").fetchone()[0] == 2


def test_same_sla_value_is_not_rewritten(db, monkeypatch):
    store = Store(db)
    _seed(store)
    calls = []
    real_put = store.put
    monkeypatch.setattr(store, "put", lambda k, v: (calls.append(k), real_put(k, v))[1])

    alerts.check(store, NOW)
    alerts.check(store, NOW)          # second tick materialises the breach row's SLA
    calls.clear()
    alerts.check(store, NOW)          # same second, same views: nothing to rewrite
    assert [k for k in calls if k.startswith("alert_sla:")] == []


def test_pending_alert_keeps_moving_elapsed(db):
    store = Store(db)
    _seed(store)
    alerts.check(store, NOW)
    first = store.get("alert_sla:1")["elapsed_seconds"]
    alerts.check(store, NOW + timedelta(seconds=60))
    assert first >= 600 and store.get("alert_sla:1")["elapsed_seconds"] == pytest.approx(first + 60, abs=1)


def test_non_lock_errors_stay_visible(db, monkeypatch):
    store = Store(db)
    _seed(store)

    def broken(*a, **k):
        raise sqlite3.OperationalError("no such table: nope")

    monkeypatch.setattr(store, "put", broken)
    with pytest.raises(sqlite3.OperationalError):
        alerts.check(store, NOW)


def test_delivered_alert_is_not_sent_twice(db):
    store = Store(db)
    _seed(store)
    store.db.execute("UPDATE alerts SET delivered=? WHERE id=1", (NOW.isoformat(),))
    sent = []

    def send(event):
        sent.append(event)
        return {"accepted": True, "id": event["id"]}

    alerts.deliver(store, send, NOW)
    assert sent == []
