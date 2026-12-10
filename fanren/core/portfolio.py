"""Portfolio loss latches for an explicitly frozen UTC risk day (single writer).

Equity includes settled and reserved funds; external flows exclude transfers
between portfolio members. The caller supplies a complete marked snapshot.
This module never sends orders or clears a halt.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

D = Decimal


@dataclass(frozen=True)
class Mark:
    account: str
    market: str
    currency: str
    equity: D
    rate: D
    at: datetime
    source: str
    external_cny: D = D(0)  # cumulative since the frozen opening snapshot
    internal_cny: D = D(0)


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS risk_open(day TEXT, account TEXT, market TEXT, currency TEXT, cny TEXT, PRIMARY KEY(day,account))')
    db.execute('CREATE TABLE IF NOT EXISTS risk_halt(day TEXT, scope TEXT, reason TEXT, asof TEXT, PRIMARY KEY(day,scope))')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS active_risk_scope ON risk_halt(scope)')


def active_halt(db, market):
    """Legacy databases have no latches until the first portfolio assessment."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_halt'").fetchone():
        return None
    return db.execute("SELECT scope, reason FROM risk_halt WHERE scope IN ('global', ?) ORDER BY scope LIMIT 1",
                      ('market:'+market,)).fetchone()


def checked(marks, cut):
    rows = list(marks)
    if not rows or cut.utcoffset() != timedelta(0) or len({m.account for m in rows}) != len(rows):
        raise ValueError('empty/duplicate accounts or non-UTC cut')
    for m in rows:
        if (not all((m.account, m.market, m.currency, m.source)) or m.at != cut or
            not all(v.is_finite() for v in (m.equity, m.rate, m.external_cny, m.internal_cny)) or
            m.rate <= 0 or (m.currency == 'CNY' and m.rate != 1)):
            raise ValueError('missing or invalid common-cut valuation or FX')
    if sum(m.internal_cny for m in rows) != 0:
        raise ValueError("unbalanced internal transfers")
    return rows


def freeze_open(store, day, cut, marks):
    rows = checked(marks, cut)
    if day != cut.date().isoformat():
        raise ValueError("opening cut outside risk day")
    if any(m.equity <= 0 or m.external_cny != 0 or m.internal_cny != 0 for m in rows):
        raise ValueError('invalid opening equity/flows')
    with store.tx() as db:
        initialize(db)
        if db.execute('SELECT 1 FROM risk_open WHERE day=?', (day,)).fetchone():
            raise ValueError('opening marks already frozen')
        db.executemany('INSERT INTO risk_open VALUES(?,?,?,?,?)', [(day,m.account,m.market,m.currency,str(m.equity*m.rate)) for m in rows])


def _assess(store, day, cut, marks, limits):
    """Return active blockers. Missing inputs cannot produce an allow decision."""
    with store.tx() as db:
        initialize(db)
        opening = {a:(m,c,D(v)) for a,m,c,v in db.execute('SELECT account,market,currency,cny FROM risk_open WHERE day=?',(day,))}
        rows = checked(marks, cut)
        if {m.account:(m.market,m.currency) for m in rows} != {a:v[:2] for a,v in opening.items()}:
            raise ValueError('incomplete or mismatched portfolio')
        buckets = {}
        for m in rows:
            for scope in ('global', 'market:'+m.market):
                start, now = buckets.get(scope,(D(0),D(0)))
                buckets[scope] = start+opening[m.account][2], now+m.equity*m.rate-m.external_cny-m.internal_cny
        breached = set()
        for scope,(start,now) in buckets.items():
            loss = (start-now)/start
            threshold = limits.global_daily_loss if scope=='global' else limits.market_daily_loss
            if loss >= threshold:
                breached.add(scope)
                db.execute('INSERT OR IGNORE INTO risk_halt VALUES(?,?,?,?)',(day,scope,str(loss),cut.isoformat()))
        start, current = buckets["global"]
        prior = store.get("portfolio_high_water", {})
        if prior and cut.isoformat() < prior["cut"]:
            raise ValueError("out-of-order valuation cut")
        base = D(prior["base"] if prior.get("day") == day else prior.get("index", "1"))
        index = base * current / start
        peak = max(index, D(prior.get("peak", "1")))
        drawdown = (peak - index) / peak
        store.put("portfolio_high_water", dict(day=day, cut=cut.isoformat(), base=str(base), index=str(index),
                                               peak=str(peak), drawdown=str(drawdown)))
        if limits.max_drawdown is not None and drawdown >= limits.max_drawdown:
            breached.add("global")
            db.execute("INSERT OR IGNORE INTO risk_halt VALUES(?,?,?,?)",
                       (day, "global", f"组合回撤 {drawdown}", cut.isoformat()))
        store.put("portfolio_valuation:" + cut.isoformat(), [
            dict(account=m.account, market=m.market, currency=m.currency, equity=str(m.equity),
                 fx=str(m.rate), source=m.source, external_cny=str(m.external_cny), internal_cny=str(m.internal_cny)) for m in rows])
        store.put("portfolio_assessment", dict(day=day, cut=cut.isoformat(), valid=True,
                                              markets=sorted({m.market for m in rows}), breached=sorted(breached)))
        # No implicit release on restart, recovery of prices, or a new local market day.
        return tuple(db.execute('SELECT day,scope,reason FROM risk_halt ORDER BY day,scope'))


def assess(store, day, cut, marks, limits):
    try:
        if day != cut.date().isoformat():
            raise ValueError("valuation cut outside risk day")
        return _assess(store, day, cut, marks, limits)
    except ValueError:
        with store.tx():
            store.put("portfolio_assessment", dict(day=day, cut=cut.isoformat(), valid=False))
        raise


def assessment_blocker(store, market, now, max_age):
    row = store.get("portfolio_assessment", {})
    if (not row.get("valid") or market not in row.get("markets", [])
            or row.get("day") != now.date().isoformat()):
        return "缺少当日有效组合估值"
    if type(max_age) is not int or max_age <= 0:
        return "未配置组合估值有效期"
    age = (now - datetime.fromisoformat(row["cut"])).total_seconds()
    return None if 0 <= age <= max_age else "组合估值过期或切点在未来"
