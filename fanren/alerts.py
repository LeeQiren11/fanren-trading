"""Independent watchdog. Deliver incident transitions to optional HTTPS webhooks.

Primary and escalation URLs come from the environment. Neither is invented here.
Delivery records attempts, requires an explicit acceptance body, and measures the
five-minute on-call window. Response bodies and webhook URLs are not stored.
"""
import argparse
import json
import logging
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import __version__
from .core.portfolio import active_halt
from .store import Store

LOG = logging.getLogger(__name__)
USER_AGENT = f"fanren-alerts/{__version__}"

SLA = timedelta(minutes=5)
LOCK_ATTEMPTS = 3          # bounded retry for SQLITE_BUSY / SQLITE_LOCKED only
LOCK_SLEEP = 0.25
ESCALATE_AFTER = timedelta(minutes=2)
PRIMARY_BACKOFF = (0, 30, 90, 210)


def _aware(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if stamp.utcoffset() is None:
        return None
    return stamp


def sla_view(opened, confirmed, now):
    """Measure one alert against the five-minute window. An unreadable open time is a breach."""
    start = opened if isinstance(opened, datetime) else _aware(opened)
    end = None if confirmed is None else (confirmed if isinstance(confirmed, datetime) else _aware(confirmed))
    if start is None or (confirmed is not None and end is None):
        return {"elapsed_seconds": None, "within_sla": False, "pending": False, "breached": True}
    if end is not None:
        elapsed = (end - start).total_seconds()
        within = timedelta(0) <= end - start <= SLA
        return {"elapsed_seconds": elapsed, "within_sla": within, "pending": False, "breached": not within}
    elapsed = (now - start).total_seconds()
    pending = timedelta(0) <= now - start < SLA
    return {"elapsed_seconds": elapsed, "within_sla": False, "pending": pending, "breached": not pending}


def _put_sla(store, ident, opened, confirmed, now, skip_same=False):
    view = sla_view(opened, confirmed, now)
    view.update(opened=opened if isinstance(opened, str) else opened.isoformat(),
                confirmed=None if confirmed is None else (
                    confirmed if isinstance(confirmed, str) else confirmed.isoformat()))
    key = f"alert_sla:{ident}"
    if skip_same and store.get(key) == view:      # same value: no write at all
        return view
    store.put(key, view)
    return view


def _lock_error(exc):
    return isinstance(exc, sqlite3.OperationalError) and getattr(exc, "sqlite_errorcode", None) in (5, 6)


def _retry_locked(work, what, attempts=LOCK_ATTEMPTS):
    """Run one unit of writing inside its own transaction, retrying only SQLITE_BUSY/LOCKED.

    Anything that is not a lock error is re-raised: a broken statement must stay visible.
    Returns (True, value) on success and (False, None) once the budget is spent, so the
    caller can leave the rest of this tick to the next 30s round instead of dying.
    """
    for attempt in range(1, attempts + 1):
        try:
            return True, work()
        except sqlite3.OperationalError as exc:
            if not _lock_error(exc):
                raise
            if attempt == attempts:
                LOG.warning("%s: 锁等待超预算，放弃本轮写入 code=%s/%s（下一轮恢复）",
                            what, getattr(exc, "sqlite_errorcode", "?"),
                            getattr(exc, "sqlite_errorname", "?"))
                return False, None
            time.sleep(LOCK_SLEEP * attempt)
    raise AssertionError("unreachable")


def check(store, now):
    issues = {}
    heartbeat = store.get("runner_heartbeat")
    try:
        stamp = datetime.fromisoformat(heartbeat) if heartbeat else None
        heartbeat_bad = stamp is None or stamp.utcoffset() is None or not timedelta(0) <= now-stamp < timedelta(minutes=3)
    except (ValueError, TypeError):
        heartbeat_bad = True
    if heartbeat_bad:
        issues["heartbeat"] = "交易引擎缺少近期有效心跳"
    for market in ("futures_cn", "comex", "cn_a", "hk", "us"):
        if store.get("feed_health:" + market, {}).get("ok") is False:
            issues["feed:" + market] = "行情中断"
        revision = store.get("data_revision:" + market) or {}
        try:
            revised_at = datetime.fromisoformat(revision["at"]) if revision.get("at") else None
        except (TypeError, ValueError):
            revised_at = now
        if revised_at is not None and now - revised_at < timedelta(hours=24):
            issues["data_revision:" + market] = "已用于交易决策的K线被数据源改写"
        if store.get("protection_gaps:" + market):
            issues["protection:" + market] = "保护数量差异"
        halt = active_halt(store.db, market)
        if halt:
            issues["halt:" + halt[0]] = "持续风控熔断"
    if store.db.execute("SELECT 1 FROM trade_reconciliation r WHERE matched=0 AND NOT EXISTS "
                        "(SELECT 1 FROM trade_reconciliation n WHERE n.id>r.id AND n.source=r.source "
                        "AND n.trading_day=r.trading_day AND n.decision_id=r.decision_id)").fetchone():
        issues["reconciliation"] = "对账存在差异"
    for key, raw in store.db.execute("SELECT k,v FROM kv WHERE k LIKE 'day_statement:%'"):
        try:
            statement = json.loads(raw)
            if statement.get('matched') is not True:
                issues['reconciliation:' + key] = '日终对账未核平'
        except (ValueError, TypeError, AttributeError):
            issues['reconciliation:' + key] = '日终对账记录不可解析'
    for key, raw in store.db.execute("SELECT k,v FROM kv WHERE k LIKE 'broker_crosscheck:%'"):
        try:
            row = json.loads(raw)
            if row.get("matched") is not True or row.get("authority") != "none":
                issues["broker:" + key] = "券商只读交叉核对未通过"
        except (ValueError, TypeError, AttributeError):
            issues["broker:" + key] = "券商只读交叉核对不可解析"
    try:            # AI 选股部调用量接近上限（选股方案第 11 节）
        from .selection import team as _sel_team
        warn = _sel_team.budget_warning(store)
        if warn:
            issues["selection:ai_budget"] = warn
    except Exception as e:      # noqa: BLE001 - an alert check must never break the other alerts
        issues["selection:ai_budget"] = f"选股 AI 调用量检查失败 {type(e).__name__}"
    try:            # 选股数据导入失败或停更（选股方案第 12 节）
        from .selection import config as _sel_cfg, feeds as _sel_feeds
        for _m in _sel_cfg.MARKETS:
            msg = _sel_feeds.status_issue(store, _m, datetime.now(timezone.utc).date())
            if msg:
                issues[f"selection:feed:{_m}"] = msg
    except Exception as e:      # noqa: BLE001
        issues["selection:feed"] = f"选股数据导入检查失败 {type(e).__name__}"
    breach = False
    # Read every row first and close the cursor: never write while a SELECT cursor is live.
    open_alerts = store.db.execute(
        "SELECT id, opened, delivered, resolved FROM alerts").fetchall()
    for ident, opened, delivered, resolved in open_alerts:
        if resolved is not None:
            continue
        ok, view = _retry_locked(
            lambda ident=ident, opened=opened, delivered=delivered:
            _put_sla(store, ident, opened, delivered, now, skip_same=True), "alert_sla")
        if not ok:
            return                  # lock budget spent: this tick's remaining writes wait
        if delivered is None and view["breached"]:
            breach = True
    if breach:
        issues["alert_delivery"] = "关键告警超过五分钟未确认送达"

    def flush():
        with store.tx() as db:
            for key, reason in issues.items():
                db.execute("INSERT OR IGNORE INTO alerts(kind,reason,opened) VALUES(?,?,?)",
                           (key, reason, now.isoformat()))
            for rowid, key in db.execute("SELECT id,kind FROM alerts WHERE resolved IS NULL").fetchall():
                if key not in issues:
                    db.execute("UPDATE alerts SET resolved=? WHERE id=?", (now.isoformat(), rowid))

    _retry_locked(flush, "alerts_flush")


def _accepted(result, ident):
    if result is None:
        return True
    return isinstance(result, dict) and result.get("accepted") is True and result.get("id") == ident


def _primary_due(opened, now, failures):
    if opened is None:
        return True
    if failures < len(PRIMARY_BACKOFF):
        due = opened + timedelta(seconds=PRIMARY_BACKOFF[failures])
    else:
        due = opened + timedelta(seconds=PRIMARY_BACKOFF[-1] + 120 * (failures - len(PRIMARY_BACKOFF) + 1))
    return now >= due


def _escalation_due(opened, now, failures, last):
    if not (opened is None or failures >= 2 or now - opened >= ESCALATE_AFTER):
        return False
    return last is None or now - last >= timedelta(seconds=30)


def _attempt(store, ident, channel, send, event, now, opened):
    outcome, detail = "confirmed", ""
    try:
        if not _accepted(send(event), ident):
            raise OSError("告警未确认")
    except OSError:
        outcome, detail = "failed", "OSError"
    with store.tx() as db:
        db.execute("INSERT INTO alert_deliveries(alert_id,channel,attempted,outcome,detail) VALUES(?,?,?,?,?)",
                   (ident, channel, now.isoformat(), outcome, detail))
        if outcome == "confirmed":
            db.execute("UPDATE alerts SET delivered=? WHERE id=? AND delivered IS NULL", (now.isoformat(), ident))
    if outcome == "confirmed":
        _put_sla(store, ident, opened, now.isoformat(), now)
    return outcome == "confirmed"


def deliver(store, send, now, escalate=None):
    """Try due primary retries and, once those fail or two minutes pass, the escalation channel.

    ``send`` returning None keeps the previous contract. A mapping must carry
    ``accepted: true`` and the same alert id. Exception text is not stored.
    """
    rows = store.db.execute(
        "SELECT id,kind,reason,opened FROM alerts WHERE delivered IS NULL ORDER BY id LIMIT 50").fetchall()
    for ident, key, reason, opened in rows:
        start = _aware(opened)
        event = dict(id=ident, kind=key, reason=reason, opened=opened)
        failures = store.db.execute(
            "SELECT COUNT(*) FROM alert_deliveries WHERE alert_id=? AND channel='primary' AND outcome='failed'",
            (ident,)).fetchone()[0]
        if _primary_due(start, now, failures):
            _attempt(store, ident, "primary", send, event, now, opened)
        if escalate is None:
            continue
        if store.db.execute("SELECT delivered FROM alerts WHERE id=?", (ident,)).fetchone()[0] is not None:
            continue
        failures = store.db.execute(
            "SELECT COUNT(*) FROM alert_deliveries WHERE alert_id=? AND channel='primary' AND outcome='failed'",
            (ident,)).fetchone()[0]
        last = store.db.execute(
            "SELECT attempted FROM alert_deliveries WHERE alert_id=? AND channel='escalation' ORDER BY id DESC LIMIT 1",
            (ident,)).fetchone()
        last_at = _aware(last[0]) if last else None
        if _escalation_due(start, now, failures, last_at):
            _attempt(store, ident, "escalation", escalate, event, now, opened)


def _https(url):
    if not isinstance(url, str):
        raise ValueError("告警地址须使用 HTTPS")
    parsed = urllib.parse.urlparse(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment):
        raise ValueError("告警地址须使用 HTTPS")
    return url


def confirm_body(status, raw, event_id):
    """Accept only a small JSON acknowledgement. The body is not returned or logged."""
    if not isinstance(status, int) or not 200 <= status < 300:
        raise OSError("告警未送达")
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, TypeError):
        raise OSError("告警未确认") from None
    if not isinstance(body, dict) or body.get("accepted") is not True or body.get("id") != event_id:
        raise OSError("告警未确认")
    return {"accepted": True, "id": event_id}


def make_sender(url):
    target = _https(url)

    def send(event):
        payload = {field: event[field] for field in ("id", "kind", "reason", "opened")}
        req = urllib.request.Request(
            target, json.dumps(payload, ensure_ascii=False).encode(),
            {"Content-Type": "application/json", "Idempotency-Key": str(event["id"]),
             "User-Agent": USER_AGENT}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                raw = response.read(4096)
                status = response.status
        except OSError:
            raise OSError("告警未送达") from None
        return confirm_body(status, raw, event["id"])

    return send


def webhook_targets(env=None):
    """Build senders from the process environment. No default endpoint is assumed."""
    env = os.environ if env is None else env
    primary = env.get("FANREN_ALERT_WEBHOOK")
    escalation = env.get("FANREN_ALERT_ESCALATION_WEBHOOK")
    send = make_sender(primary) if primary else None
    escalate = None
    if escalation:
        if not primary or _https(escalation) == _https(primary):
            raise ValueError("升级地址须是另一条 HTTPS")
        escalate = make_sender(escalation)
    return send, escalate


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    send, escalate = webhook_targets()
    store = Store(args.db)
    while True:
        now = datetime.now(timezone.utc)
        check(store, now)
        if send:
            deliver(store, send, now, escalate)
        time.sleep(30)


if __name__ == "__main__":
    main()
