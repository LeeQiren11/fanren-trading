"""Operator queries for the local read-only trading desk."""
import json
from datetime import datetime, timezone

from ..core.portfolio import active_halt
from ..markets import DESKS, load_market


def records(cursor):
    names = [col[0] for col in cursor.description]
    return [dict(zip(names, row)) for row in cursor]


def reconciliations(store, decision_id=None):
    query = "SELECT * FROM trade_reconciliation"
    args = ()
    if decision_id is not None:
        query += " WHERE decision_id=?"
        args = (decision_id,)
    rows = records(store.db.execute(query + " ORDER BY id DESC LIMIT 100", args))
    if decision_id is None:
        rows.extend(dict(kind="daily", **json.loads(value)) for value, in store.db.execute(
            "SELECT v FROM kv WHERE k LIKE 'day_statement:%' ORDER BY updated DESC,k LIMIT 100"))
        rows.extend(dict(kind="broker_crosscheck", key=key, **json.loads(value)) for key, value in store.db.execute(
            "SELECT k,v FROM kv WHERE k LIKE 'broker_crosscheck:%' ORDER BY k LIMIT 100"))
    return rows


def decision(store, number):
    rows = records(store.db.execute("SELECT * FROM decisions WHERE id=?", (number,)))
    if not rows:
        return None
    fills = records(store.db.execute(
        "SELECT f.* FROM decision_fills d JOIN fills f ON f.id=d.fill_id "
        "WHERE d.decision_id=? ORDER BY f.id", (number,)))
    opinions = records(store.db.execute(
        "SELECT r.fingerprint,r.cutoff,r.deadline,o.role,o.model,o.status,o.answer,o.received,o.prompt_version "
        "FROM council_requests r LEFT JOIN council_opinions o USING(fingerprint) WHERE r.decision_id=?", (number,)))
    days = [json.loads(v) for (v,) in store.db.execute(
        "SELECT DISTINCT kv.v FROM kv JOIN json_each(kv.v,'$.trace') t "
        "WHERE kv.k LIKE 'day_statement:%' AND json_extract(t.value,'$.decision_id')=?", (number,))]
    return dict(decision=rows[0], fills=fills, opinions=opinions, daily_statements=days, reconciliation=reconciliations(store, number))


def team_roster():
    """AI team roster V2 for the team network graph and the council hall (read-only)."""
    from ..ai import roster
    return roster.public()


def market_health(store, now=None):
    now = now or datetime.now(timezone.utc)
    markets = {}
    for group in DESKS.values():
        for mid in group:
            day = now.astimezone(load_market(mid).tz).date()
            halt = active_halt(store.db, mid)
            markets[mid] = dict(preflight=store.job_status(mid + ".preflight", day),
                                day=day.isoformat(), pause=store.get("operator_pause:global") or store.get("operator_pause:" + mid),
                                halt=dict(scope=halt[0], reason=halt[1]) if halt else None,
                                cycle=store.get("cycle:" + mid), feed=store.get("feed_health:" + mid),
                                protection_gaps=store.get("protection_gaps:" + mid),
                                portfolio=store.get("portfolio_assessment"),
                                broker_crosscheck=store.get("broker_crosscheck:" + mid))
    return markets
