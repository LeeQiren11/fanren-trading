"""Durable order tracking for a replayable external gateway.

The caller supplies a client ID before transmission. A missing acknowledgement is
resolved by lookup. Executions are immutable and scoped to the gateway account.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Protocol

from ..store import Store


@dataclass(frozen=True)
class Intent:
    client: str
    symbol: str
    side: str
    qty: int


@dataclass(frozen=True)
class Execution:
    id: str
    qty: int
    price: Decimal
    fee: Decimal


@dataclass(frozen=True)
class Report:
    client: str
    broker: str
    executions: tuple[Execution, ...] = ()
    cancelled: bool = False


class Gateway(Protocol):
    def submit(self, order: Intent) -> Report: ...
    def lookup(self, client: str) -> Report | None: ...
    def cancel(self, client: str) -> Report: ...


class OrderService:
    def __init__(self, store: Store, gateway: Gateway, venue: str, account: str):
        if not venue or not account:
            raise ValueError("gateway and account required")
        self.store, self.gateway = store, gateway
        self.scope = (venue, account)

    def state(self, client):
        row = self.store.db.execute(
            "SELECT broker,status,qty,filled FROM gateway_orders WHERE venue=? AND account=? AND client=?",
            (*self.scope, client)).fetchone()
        if row is None:
            raise KeyError(client)
        broker, status, qty, filled = row
        return dict(broker=broker, status=status, filled=filled,
                    remaining=0 if status == "cancelled" else qty-filled,
                    cancelled=qty-filled if status == "cancelled" else 0)

    def submit(self, intent: Intent):
        if (not intent.client or not intent.symbol or intent.side not in ("buy", "sell")
                or type(intent.qty) is not int or intent.qty < 1):
            raise ValueError("invalid intent")
        key = (*self.scope, intent.client)
        spec = (intent.symbol, intent.side, intent.qty)
        with self.store.tx() as db:
            previous = db.execute("SELECT symbol,side,qty FROM gateway_orders "
                                  "WHERE venue=? AND account=? AND client=?", key).fetchone()
            if previous and previous != spec:
                raise ValueError("client ID reused with different terms")
            if not previous:
                if db.execute("SELECT 1 FROM gateway_orders WHERE venue=? AND account=? "
                              "AND status='unknown'", self.scope).fetchone():
                    raise ValueError("account has unresolved order")
                db.execute("INSERT INTO gateway_orders(venue,account,client,symbol,side,qty,status) "
                           "VALUES(?,?,?,?,?,?,'unknown')", (*key, *spec))
        if previous:
            return self.recover(intent.client)
        try:
            report = self.gateway.submit(intent)
        except (TimeoutError, ConnectionError):
            return self.recover(intent.client)
        return self.apply(intent.client, report)

    def recover(self, client):
        # Persist uncertainty before network IO, even if this process exits during lookup.
        with self.store.tx() as db:
            db.execute("UPDATE gateway_orders SET status='unknown' WHERE venue=? AND account=? "
                       "AND client=? AND status NOT IN ('filled','cancelled')", (*self.scope, client))
        try:
            report = self.gateway.lookup(client)
        except (TimeoutError, ConnectionError):
            report = None
        return self.apply(client, report) if report else self.state(client)

    def cancel(self, client):
        if self.state(client)["status"] in ("cancelled", "filled"):
            return self.state(client)
        try:
            report = self.gateway.cancel(client)
        except (TimeoutError, ConnectionError):
            return self.recover(client)
        return self.apply(client, report)

    def apply(self, client, report: Report):
        if report.client != client or not report.broker:
            raise ValueError("incorrect report identity")
        key = (*self.scope, client)
        with self.store.tx() as db:
            broker, qty, cancelled = db.execute(
                "SELECT broker,qty,cancelled FROM gateway_orders WHERE venue=? AND account=? AND client=?",
                key).fetchone()
            if broker and broker != report.broker:
                raise ValueError("broker ID changed")
            for fill in report.executions:
                if (not fill.id or type(fill.qty) is not int or fill.qty < 1 or not fill.price.is_finite()
                        or fill.price <= 0 or not fill.fee.is_finite() or fill.fee < 0):
                    raise ValueError("invalid execution")
                existing = db.execute("SELECT client,qty,price,fee FROM gateway_fills "
                                      "WHERE venue=? AND account=? AND execution_id=?",
                                      (*self.scope, fill.id)).fetchone()
                if existing:
                    owner, size, price, fee = existing
                    if (owner, size, Decimal(price), Decimal(fee)) != (client, fill.qty, fill.price, fill.fee):
                        raise ValueError("conflicting execution ID")
                    continue
                db.execute("INSERT INTO gateway_fills VALUES(?,?,?,?,?,?,?)",
                           (*self.scope, fill.id, client, fill.qty, str(fill.price), str(fill.fee)))
            filled = db.execute("SELECT COALESCE(SUM(qty),0) FROM gateway_fills "
                                "WHERE venue=? AND account=? AND client=?", key).fetchone()[0]
            if filled > qty:
                raise ValueError("overfill")
            cancelled = bool(cancelled or report.cancelled)
            status = ("filled" if filled == qty else "cancelled" if cancelled else
                      "partial" if filled else "accepted")
            db.execute("UPDATE gateway_orders SET broker=?,status=?,filled=?,cancelled=?,last_report=? "
                       "WHERE venue=? AND account=? AND client=?",
                       (report.broker, status, filled, int(cancelled), datetime.now(timezone.utc).isoformat(), *key))
        return self.state(client)


class ReplayGateway:
    """Independent in-memory venue. Tests control disconnects and the event tape."""
    def __init__(self):
        self.orders = {}
        self.online = True
        self.lose_ack = False

    def lookup(self, client):
        if not self.online:
            raise ConnectionError("replay venue offline")
        return self.orders.get(client)

    def submit(self, order):
        if not self.online:
            raise ConnectionError("replay venue offline")
        report = self.orders.setdefault(order.client, Report(order.client, f"replay-{order.client}"))
        if self.lose_ack:
            raise TimeoutError("replay acknowledgement lost")
        return report

    def cancel(self, client):
        report = self.lookup(client)
        cancelled = Report(client, report.broker, report.executions, True)
        self.orders[client] = cancelled
        return cancelled
