"""Alert delivery: backoff, escalation, explicit acceptance, and the five-minute window."""
import json
from datetime import timedelta

import pytest

from fanren.alerts import USER_AGENT, check, confirm_body, deliver, make_sender, sla_view, webhook_targets
from fanren.store import Store
from test_v15_restart import NOW


def open_feed(store):
    store.put("runner_heartbeat", NOW.isoformat())
    store.put("feed_health:futures_cn", {"ok": False})
    check(store, NOW)
    return store.db.execute("SELECT id, opened FROM alerts WHERE kind='feed:futures_cn'").fetchone()


def test_retries_back_off_then_escalate_and_do_not_repeat(tmp_path):
    store = Store(tmp_path / "alerts.sqlite")
    ident, opened = open_feed(store)
    primary, escalated = [], []

    def fail(event):
        primary.append(event["id"])
        raise OSError("Bearer secret-token")

    def accept(event):
        escalated.append(event)
        return {"accepted": True, "id": event["id"]}

    deliver(store, fail, NOW, accept)
    deliver(store, fail, NOW + timedelta(seconds=10), accept)
    assert primary == [ident] and escalated == []
    deliver(store, fail, NOW + timedelta(seconds=30), accept)
    assert primary == [ident, ident] and [row["id"] for row in escalated] == [ident]
    assert store.db.execute("SELECT delivered FROM alerts WHERE id=?", (ident,)).fetchone()[0] == (
        NOW + timedelta(seconds=30)).isoformat()
    saved = " ".join(row[0] for row in store.db.execute("SELECT detail FROM alert_deliveries"))
    assert "secret" not in saved and "Bearer" not in saved
    again = []
    deliver(store, again.append, NOW + timedelta(minutes=2), accept)
    assert again == [] and escalated == [escalated[0]]
    view = store.get(f"alert_sla:{ident}")
    assert view["within_sla"] is True and view["breached"] is False
    store.db.close()
    reopened = Store(tmp_path / "alerts.sqlite")
    deliver(reopened, again.append, NOW + timedelta(minutes=3))
    assert again == []


def test_acceptance_body_is_required_and_sla_breaches_at_five_minutes(tmp_path):
    store = Store(tmp_path / "sla.sqlite")
    ident, opened = open_feed(store)

    def reject(event):
        return {"accepted": False, "id": event["id"], "token": "secret-token"}

    deliver(store, reject, NOW)
    assert store.db.execute("SELECT delivered FROM alerts WHERE id=?", (ident,)).fetchone()[0] is None
    assert "secret" not in " ".join(row[0] for row in store.db.execute("SELECT detail FROM alert_deliveries"))
    later = NOW + timedelta(minutes=5)
    check(store, later)
    assert store.db.execute("SELECT reason FROM alerts WHERE kind='alert_delivery' AND resolved IS NULL").fetchone()[0] == (
        "关键告警超过五分钟未确认送达")
    view = store.get(f"alert_sla:{ident}")
    assert view["breached"] is True and view["within_sla"] is False
    assert sla_view(opened, None, later)["breached"] is True
    assert sla_view("not-a-time", None, later)["breached"] is True


def test_webhook_sender_confirms_without_echoing_the_endpoint_or_body(monkeypatch):
    seen = {}

    class Response:
        status = 200

        def read(self, n):
            return json.dumps({"accepted": True, "id": 7, "echo": "secret-body"}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, timeout):
        seen["url"] = req.full_url
        seen["key"] = req.get_header("Idempotency-key")
        seen["body"] = req.data
        return Response()

    monkeypatch.setattr("fanren.alerts.urllib.request.urlopen", fake_open)
    send = make_sender("https://oncall.invalid/hook")
    assert send({"id": 7, "kind": "feed:futures_cn", "reason": "行情中断", "opened": NOW.isoformat()}) == {
        "accepted": True, "id": 7}
    assert seen["key"] == "7" and b"secret" not in seen["body"]
    with pytest.raises(OSError, match="告警未确认$") as bad:
        confirm_body(200, b'{"accepted":true,"id":7,"token":"secret"}', 8)
    assert "secret" not in str(bad.value)
    monkeypatch.setattr("fanren.alerts.urllib.request.urlopen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("socks5h://user:pass@127.0.0.1:1080")))
    with pytest.raises(OSError, match="告警未送达$") as down:
        send({"id": 7, "kind": "feed:futures_cn", "reason": "行情中断", "opened": NOW.isoformat()})
    assert "pass" not in str(down.value) and "oncall.invalid" not in str(down.value)


def test_primary_and_escalation_posts_send_explicit_user_agent(monkeypatch):
    agents = []

    class Response:
        status = 200

        def read(self, n):
            return b'{"accepted": true, "id": 7}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, timeout):
        agents.append(req.get_header("User-agent"))
        return Response()

    monkeypatch.setattr("fanren.alerts.urllib.request.urlopen", fake_open)
    event = {"id": 7, "kind": "feed:futures_cn", "reason": "行情中断", "opened": NOW.isoformat()}
    send, escalate = webhook_targets({
        "FANREN_ALERT_WEBHOOK": "https://oncall.invalid/hook",
        "FANREN_ALERT_ESCALATION_WEBHOOK": "https://oncall.invalid/escalate"})
    assert send(event)["accepted"] is True and escalate(event)["accepted"] is True
    assert agents == [USER_AGENT, USER_AGENT]
    assert USER_AGENT == "fanren-alerts/0.1.0" and "Python-urllib" not in USER_AGENT


def test_targets_stay_unset_until_the_owner_supplies_https_urls():
    assert webhook_targets({}) == (None, None)
    with pytest.raises(ValueError, match="HTTPS"):
        webhook_targets({"FANREN_ALERT_WEBHOOK": "http://oncall.invalid/hook"})
    with pytest.raises(ValueError, match="另一条"):
        webhook_targets({"FANREN_ALERT_ESCALATION_WEBHOOK": "https://oncall.invalid/escalate"})
    with pytest.raises(ValueError, match="HTTPS"):
        webhook_targets({"FANREN_ALERT_WEBHOOK": "https://user:secret@oncall.invalid/hook",
                         "FANREN_ALERT_ESCALATION_WEBHOOK": "https://oncall.invalid/escalate"})
    with pytest.raises(ValueError, match="另一条"):
        webhook_targets({"FANREN_ALERT_WEBHOOK": "https://oncall.invalid/hook",
                         "FANREN_ALERT_ESCALATION_WEBHOOK": "https://oncall.invalid/hook"})
    send, escalate = webhook_targets({"FANREN_ALERT_WEBHOOK": "https://oncall.invalid/hook",
                                      "FANREN_ALERT_ESCALATION_WEBHOOK": "https://oncall.invalid/escalate"})
    assert send is not None and escalate is not None
