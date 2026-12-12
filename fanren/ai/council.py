"""Advisory worker for three independent opinions and a chair's synthesis."""
import argparse
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from ..store import Store
from .client import AIClient, AIError

ROLES = ("多方研究员", "反方研究员", "账户风险研究员", "主席")
PROMPT_VERSION = "council-v1"
SYSTEM = ("依据冻结证据给出研究意见。只输出 JSON，字段 view 为支持、反对或不足，"
          "reason 和 invalidation 均为非空字符串。禁止建议下单、仓位或更改保护。")


def enqueue(store, decision, evidence, cutoff, deadline):
    if deadline <= cutoff:
        raise ValueError("意见有效期须晚于证据切点")
    packet = json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256((PROMPT_VERSION + packet + cutoff.isoformat() + deadline.isoformat()).encode()).hexdigest()
    store.db.execute("INSERT OR IGNORE INTO council_requests VALUES(?,?,?,?,?,?,NULL,NULL)",
                     (fingerprint, decision, packet, cutoff.isoformat(), deadline.isoformat(), PROMPT_VERSION))
    return fingerprint


def run_one(store, client, now=None):
    now = now or (lambda: datetime.now(timezone.utc))
    stamp = now()
    with store.tx() as db:
        row = db.execute("SELECT fingerprint,packet,deadline FROM council_requests WHERE completed IS NULL "
                         "AND (lease IS NULL OR lease<?) ORDER BY cutoff LIMIT 1", (stamp.isoformat(),)).fetchone()
        if not row:
            return False
        key, raw, deadline = row
        lease = (stamp + timedelta(minutes=8)).isoformat()
        db.execute("UPDATE council_requests SET lease=? WHERE fingerprint=?", (lease, key))
    packet = json.loads(raw)
    for role in ROLES:
        if store.db.execute("SELECT 1 FROM council_opinions WHERE fingerprint=? AND role=?", (key, role)).fetchone():
            continue
        prompt = {"role":role, "evidence":packet}
        if role == "主席":
            prompt["opinions"] = store.db.execute("SELECT role,status,answer FROM council_opinions "
                                                 "WHERE fingerprint=? ORDER BY role", (key,)).fetchall()
        answer, status = None, "expired"
        if now() <= datetime.fromisoformat(deadline):
            try:
                opinion = client.chat_json(SYSTEM, json.dumps(prompt, ensure_ascii=False), packet["market"], role)
                if (set(opinion) != {"view","reason","invalidation"} or opinion["view"] not in ("支持","反对","不足")
                        or not all(isinstance(opinion[k], str) and opinion[k].strip() for k in ("reason","invalidation"))):
                    raise ValueError("越权或无效字段")
                answer = json.dumps(opinion, ensure_ascii=False)
                status = "valid" if now() <= datetime.fromisoformat(deadline) else "late"
            except (AIError, ValueError):
                status = "unavailable"
        with store.tx() as db:
            owner = db.execute("SELECT lease FROM council_requests WHERE fingerprint=?", (key,)).fetchone()
            if owner != (lease,):
                return True
            db.execute("INSERT OR IGNORE INTO council_opinions VALUES(?,?,?,?,?,?,?)",
                       (key, role, client.settings.get("ai_model", ""), PROMPT_VERSION, now().isoformat(), status, answer))
    store.db.execute("UPDATE council_requests SET completed=?,lease=NULL WHERE fingerprint=? AND lease=?",
                     (now().isoformat(), key, lease))
    return True


def restrict_worker(db):
    allowed = {"ai_calls", "council_requests", "council_opinions"}
    def guard(action, first, second, schema, trigger):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_FUNCTION):
            return sqlite3.SQLITE_OK
        if first in allowed and action in (sqlite3.SQLITE_READ, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    db.set_authorizer(guard)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    store = Store(args.db)
    client = AIClient(store)
    restrict_worker(store.db)
    while True:
        worked = run_one(store, client)
        if args.once:
            return
        if not worked:
            time.sleep(15)


if __name__ == "__main__":
    main()
