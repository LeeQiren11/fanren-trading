"""Local operator CLI. Provision separate token hashes for pause and resume in
/etc/fanren/operators.json, keyed by operator name, then by action.
"""
import argparse
import getpass
import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

from .core.portfolio import assessment_blocker
from .markets import load_market
from .store import Store


KEYS = Path("/etc/fanren/operators.json")


def authorize(keys, actor, action, token):
    expected = keys.get(actor, {}).get(action)
    if not token or not isinstance(expected, str) or not hmac.compare_digest(
            hashlib.sha256(token.encode()).hexdigest(), expected):
        raise PermissionError("操作凭据无效")


def command(store, keys, actor, token, action, market, reason, request_id, now=None):
    if action not in ("pause", "resume") or market not in ("futures_cn", "comex", "global"):
        raise ValueError("无效的操作或市场")
    if not all(isinstance(v, str) and v.strip() for v in (actor, reason, request_id)):
        raise ValueError("须填写操作者、原因及请求编号")
    authorize(keys, actor, action, token)
    now = now or datetime.now(timezone.utc)
    payload = dict(actor=actor, action=action, market=market, reason=reason, id=request_id)
    with store.tx() as db:
        receipt = store.get("operator_command:" + request_id)
        if receipt:
            if any(receipt[k] != v for k, v in payload.items()):
                raise ValueError("幂等编号已用于其他操作")
            return receipt
        if action == "resume":
            from .trading.futures_desk import load_paper
            valuation = store.get("portfolio_assessment", {})
            scope = "global" if market == "global" else "market:" + market
            markets = valuation.get("markets", []) if market == "global" else [market]
            if not markets:
                raise ValueError("缺少可复核的估值账户")
            for mid in markets:
                day = now.astimezone(load_market(mid).tz).date()
                gaps = store.get("protection_gaps:" + mid)
                feed = store.get("feed_health:" + mid, {})
                if (gaps != [] or store.job_status(mid+".preflight", day) != "ok"
                        or not feed.get("ok") or not 0 <= (now - datetime.fromisoformat(feed["at"])).total_seconds() < 3600):
                    raise ValueError("须完成当前预检、行情与保护核对")
                blocked = assessment_blocker(store, mid, now, load_paper()["futures"].get("valuation_max_age_seconds"))
                if blocked:
                    raise ValueError(blocked)
                if db.execute("SELECT 1 FROM decisions d JOIN trade_reconciliation r ON d.id=r.decision_id "
                              "WHERE d.market=? AND d.mode='paper' AND r.matched=0 AND NOT EXISTS "
                              "(SELECT 1 FROM trade_reconciliation newer WHERE newer.decision_id=r.decision_id "
                              "AND newer.source=r.source AND newer.trading_day=r.trading_day AND newer.id>r.id)",
                              (mid,)).fetchone():
                    raise ValueError("存在尚未销账的对账差异")
                if db.execute("SELECT 1 FROM kv WHERE k LIKE ? AND json_extract(v,'$.matched')=0 LIMIT 1",
                              (f"day_statement:{mid}:paper:%",)).fetchone():
                    raise ValueError("日终对账差异未销账")
                from .core.broker_crosscheck import open_blocker
                spec = (load_paper().get("portfolio") or {}).get("broker_crosscheck") or {}
                links = spec.get("links") or {}
                required = any(isinstance(item, dict) and item.get("market") == mid for item in links.values())
                blocked_broker = open_blocker(
                    store, mid, now, required=required,
                    max_age=load_paper()["futures"].get("valuation_max_age_seconds"))
                if blocked_broker:
                    raise ValueError(blocked_broker)
            if scope in valuation.get("breached", []):
                raise ValueError("组合或市场仍超过风控额度")
            if db.execute("SELECT 1 FROM gateway_orders WHERE status='unknown'").fetchone():
                raise ValueError("存在状态未知的委托")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='risk_halt'").fetchone():
                halt = db.execute("SELECT day,scope,reason,asof FROM risk_halt WHERE scope=?", (scope,)).fetchone()
                if halt:
                    if "breached" not in valuation:
                        raise ValueError("需要重新计算风险阈值")
                    store.put("risk_release:" + request_id, dict(previous=halt, operator=actor, reason=reason))
                    db.execute("DELETE FROM risk_halt WHERE scope=?", (scope,))
        receipt = dict(payload, at=now.isoformat())
        store.put("operator_pause:" + market, receipt if action == "pause" else None)
        store.put("operator_command:" + request_id, receipt)
        return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("pause", "resume"))
    for field in ("market", "actor", "reason", "id", "db"):
        parser.add_argument("--" + field, required=True)
    args = parser.parse_args()
    keys = json.loads(KEYS.read_text())
    store = Store(Path(args.db).resolve(strict=True))
    try:
        result = command(store, keys, args.actor, getpass.getpass("操作令牌："),
                         args.action, args.market, args.reason, args.id)
        print(json.dumps(result, ensure_ascii=False))
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
