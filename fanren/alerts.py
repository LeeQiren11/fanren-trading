"""Independent watchdog. Deliver incident transitions to an optional HTTPS webhook."""
import argparse
import json
import os
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from .core.portfolio import active_halt
from .store import Store


def check(store, now):
    issues = {}
    heartbeat = store.get("runner_heartbeat")
    if not heartbeat or now - datetime.fromisoformat(heartbeat) >= timedelta(minutes=3):
        issues["heartbeat"] = "交易引擎缺少近期心跳"
    for market in ("futures_cn", "comex"):
        if store.get("feed_health:" + market, {}).get("ok") is False:
            issues["feed:" + market] = "行情中断"
        if store.get("protection_gaps:" + market):
            issues["protection:" + market] = "保护数量差异"
        halt = active_halt(store.db, market)
        if halt:
            issues["halt:" + halt[0]] = "持续风控熔断"
    if store.db.execute("SELECT 1 FROM trade_reconciliation r WHERE matched=0 AND NOT EXISTS "
                        "(SELECT 1 FROM trade_reconciliation n WHERE n.id>r.id AND n.source=r.source "
                        "AND n.trading_day=r.trading_day AND n.decision_id=r.decision_id)").fetchone():
        issues["reconciliation"] = "对账存在差异"
    with store.tx() as db:
        for key, reason in issues.items():
            db.execute("INSERT OR IGNORE INTO alerts(kind,reason,opened) VALUES(?,?,?)",
                       (key, reason, now.isoformat()))
        for rowid, key in db.execute("SELECT id,kind FROM alerts WHERE resolved IS NULL").fetchall():
            if key not in issues:
                db.execute("UPDATE alerts SET resolved=? WHERE id=?", (now.isoformat(), rowid))


def deliver(store, send, now):
    for ident, key, reason, opened in store.db.execute(
            "SELECT id,kind,reason,opened FROM alerts WHERE delivered IS NULL ORDER BY id LIMIT 50").fetchall():
        try:
            send(dict(id=ident, kind=key, reason=reason, opened=opened))
        except OSError:
            continue
        store.db.execute("UPDATE alerts SET delivered=? WHERE id=?", (now.isoformat(), ident))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    url = os.environ.get("FANREN_ALERT_WEBHOOK")
    if url and not url.startswith("https://"):
        raise ValueError("告警地址须使用 HTTPS")
    store = Store(args.db)
    def send(event):
        req = urllib.request.Request(url, json.dumps(event, ensure_ascii=False).encode(),
                                     {"Content-Type":"application/json", "Idempotency-Key":str(event["id"])})
        with urllib.request.urlopen(req, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise OSError("告警未送达")
    while True:
        now = datetime.now(timezone.utc)
        check(store, now)
        if url:
            deliver(store, send, now)
        time.sleep(30)


if __name__ == "__main__":
    main()
