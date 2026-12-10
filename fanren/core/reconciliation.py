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
        db.execute('CREATE TABLE IF NOT EXISTS trade_reconciliation(id INTEGER PRIMARY KEY, decision_id INTEGER NOT NULL, trading_day TEXT NOT NULL, source TEXT NOT NULL, expected TEXT NOT NULL, actual TEXT NOT NULL, matched INTEGER NOT NULL, UNIQUE(decision_id,trading_day,source,expected,actual))')
        if not db.execute('SELECT 1 FROM decisions WHERE id=?',(decision_id,)).fetchone():
            raise ValueError('unknown decision')
        actual = [normalize(row) for row in db.execute('SELECT side,qty,price,fees FROM decision_fills JOIN fills ON fills.id=fill_id WHERE decision_id=? ORDER BY fill_id',(decision_id,))]
        reference = [normalize(row) for row in expected]
        key = (decision_id, trading_day.isoformat(), source, json.dumps(reference,default=str),json.dumps(actual,default=str))
        db.execute('INSERT OR IGNORE INTO trade_reconciliation(decision_id,trading_day,source,expected,actual,matched) VALUES(?,?,?,?,?,?)',(*key,int(reference==actual)))
        return db.execute('SELECT id,matched FROM trade_reconciliation WHERE decision_id=? AND trading_day=? AND source=? AND expected=? AND actual=?',key).fetchone()
