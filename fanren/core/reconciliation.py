"""Reconcile an independently supplied close statement for one decision.

A statement is an ordered list of (side, quantity, raw price, total fee).
An empty or unavailable reference is never treated as a successful comparison.
"""
import json
from decimal import Decimal


def reconcile_trade(store, decision_id, trading_day, source, expected):
    if not source or not expected:
        raise ValueError('independent reference required')
    def normalize(row):
        side, qty, price, fees = row
        price, fees = Decimal(price), Decimal(fees)
        if side not in ('buy','sell') or type(qty) is not int or qty <= 0 or not price.is_finite() or not fees.is_finite():
            raise ValueError('invalid statement row')
        return side, qty, price, fees
    with store.tx() as db:
        if not db.execute('SELECT 1 FROM decisions WHERE id=?',(decision_id,)).fetchone():
            raise ValueError('unknown decision')
        actual = [normalize(row) for row in db.execute('SELECT side,qty,price,fees FROM decision_fills JOIN fills ON fills.id=fill_id WHERE decision_id=? ORDER BY fill_id',(decision_id,))]
        reference = [normalize(row) for row in expected]
        key = (decision_id, trading_day.isoformat(), source, json.dumps(reference,default=str),json.dumps(actual,default=str))
        db.execute('INSERT OR IGNORE INTO trade_reconciliation(decision_id,trading_day,source,expected,actual,matched) VALUES(?,?,?,?,?,?)',(*key,int(reference==actual)))
        return db.execute('SELECT id,matched FROM trade_reconciliation WHERE decision_id=? AND trading_day=? AND source=? AND expected=? AND actual=?',key).fetchone()


def reconcile_day(store, market, day, statement):
    """Compare all fills in one account on this market day with a separately supplied statement."""
    from datetime import datetime
    from ..markets import load_market
    from ..data.futures import cn_trading_day
    from datetime import timedelta

    plugin = load_market(market)
    mode, tag, source = (statement[k] for k in ("mode", "tag", "source"))
    if (mode not in ("paper", "shadow") or not tag or not source or statement["market"] != market
            or statement["day"] != day.isoformat() or not isinstance(statement["fills"], list)):
        raise ValueError("对账账户或日期不匹配")
    def normalize(row):
        symbol, side, qty, price, fee = row
        price, fee = Decimal(price), Decimal(fee)
        if (not symbol or side not in ("buy","sell") or type(qty) is not int or qty <= 0 or not price.is_finite()
                or price <= 0 or not fee.is_finite() or fee < 0):
            raise ValueError("无效对账行")
        return symbol, side, qty, price, fee
    reference = [normalize(row) for row in statement["fills"]]
    with store.tx() as db:
        actual, ids = [], []
        for fid, ts, symbol, side, qty, px, fee, decision in db.execute(
                "SELECT f.id,f.ts,f.symbol,f.side,f.qty,f.price,f.fees,d.decision_id FROM fills f "
                "LEFT JOIN decision_fills d ON f.id=d.fill_id WHERE f.market=? AND f.mode=? AND f.tag=? ORDER BY f.id",
                (market, mode, tag)):
            stamp = datetime.fromisoformat(ts)
            local = stamp.astimezone(plugin.tz)
            trading_day = local.date()
            if market == "futures_cn":
                trading_day = cn_trading_day(stamp, plugin.is_trading_day)
            if market == "comex" and local.hour >= 18:
                trading_day += timedelta(days=1)
            if trading_day == day:
                actual.append(normalize((symbol,side,qty,px,fee)))
                ids.append(dict(fill_id=fid, decision_id=decision))
        record = dict(market=market, mode=mode, tag=tag, day=day.isoformat(), source=source,
                      actual=json.loads(json.dumps(actual, default=str)), expected=statement["fills"],
                      matched=actual == reference, trace=ids)
        store.put(f"day_statement:{market}:{mode}:{tag}:{day.isoformat()}", record)
        return record
