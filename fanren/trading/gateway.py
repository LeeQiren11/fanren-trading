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
    reserve_unit: Decimal = Decimal(0)
    stop: Decimal | None = None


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
    def identity(self) -> tuple[str, str, str]: ...
    def submit(self, order: Intent) -> Report: ...
    def lookup(self, client: str) -> Report | None: ...
    def cancel(self, client: str) -> Report: ...
    def subscribe(self) -> None: ...
    def reports(self) -> tuple[Report, ...]: ...


class OrderService:
    def __init__(self, store: Store, gateway: Gateway, venue: str, account: str, mode="replay"):
        if not venue or not account:
            raise ValueError("gateway and account required")
        if gateway.identity() != (mode, venue, account) or mode != "replay":
            raise ValueError("账户模式或路由不匹配")
        self.store, self.gateway = store, gateway
        self.scope = (venue, account)

    @property
    def gap_key(self):
        return "gateway_gap:" + repr(self.scope)

    def disconnect(self, now):
        if not self.store.get(self.gap_key):
            self.store.put(self.gap_key, dict(since=now.isoformat()))

    def reconnect(self, now, expected):
        """Subscribe before polling; remain frozen until independent balances match."""
        self.disconnect(now)
        self.gateway.subscribe()
        reports = self.gateway.reports()
        clients = {r[0] for r in self.store.db.execute(
            "SELECT client FROM gateway_orders WHERE venue=? AND account=?", self.scope)}
        if clients != {report.client for report in reports}:
            return False
        for report in reports:
            self.apply(report.client, report)
        actual = self.account_state()
        orders = {client: self.state(client) for client in clients}
        if expected != dict(positions=actual["positions"], fees=actual["fees"], reserved=actual["reserved"],
                            cash_change=actual["cash_change"], orders=orders):
            return False
        with self.store.tx():
            gap = self.store.get(self.gap_key)
            self.store.put("gateway_reconciliation:" + repr(self.scope),
                           dict(since=gap["since"], at=now.isoformat(), clients=sorted(clients)))
            self.store.put(self.gap_key, None)
        return True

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
        reserve = intent.reserve_unit
        if (not reserve.is_finite() or reserve < 0 or
                (intent.stop is not None and (not intent.stop.is_finite() or intent.stop <= 0))):
            raise ValueError("invalid reservation or stop")
        spec = (intent.symbol, intent.side, intent.qty)
        terms = dict(unit=str(reserve), stop=None if intent.stop is None else str(intent.stop))

        with self.store.tx() as db:
            previous = db.execute("SELECT symbol,side,qty FROM gateway_orders "
                                  "WHERE venue=? AND account=? AND client=?", key).fetchone()
            terms_key = "gateway_terms:" + repr(key)
            if previous and (previous != spec or self.store.get(terms_key, dict(unit="0",stop=None)) != terms):
                raise ValueError("client ID reused with different terms")
            if not previous:
                if self.store.get(self.gap_key):
                    raise ValueError("账户等待断线核对")
                if db.execute("SELECT 1 FROM gateway_orders WHERE venue=? AND account=? "
                              "AND status='unknown'", self.scope).fetchone():
                    raise ValueError("account has unresolved order")
                self.store.put(terms_key, terms)
                db.execute("INSERT INTO gateway_orders(venue,account,client,symbol,side,qty,status) "
                           "VALUES(?,?,?,?,?,?,'unknown')", (*key, *spec))
        if previous:
            return self.recover(intent.client)
        try:
            report = self.gateway.submit(intent)
        except (TimeoutError, ConnectionError):
            return self.recover(intent.client)
        return self.apply(intent.client, report)

    def account_state(self):
        """Rebuild the replay account quantities, charges and active reservations."""
        from decimal import Decimal as D
        positions, protected, frozen, fees = {}, {}, D(0), D(0)
        for client, symbol, side, qty, filled, cancelled in self.store.db.execute(
                "SELECT client,symbol,side,qty,filled,cancelled FROM gateway_orders WHERE venue=? AND account=?",
                self.scope):
            terms = self.store.get("gateway_terms:" + repr((*self.scope, client)), {})
            signed = filled if side == "buy" else -filled
            positions[symbol] = positions.get(symbol, 0) + signed
            if terms.get("stop"):
                protected[symbol] = protected.get(symbol, 0) + signed
            if not cancelled:
                frozen += (qty-filled)*D(terms.get("unit", "0"))
        cash_change = D(0)
        for side, qty, price, fee in self.store.db.execute(
                "SELECT o.side,f.qty,f.price,f.fee FROM gateway_fills f JOIN gateway_orders o "
                "USING(venue,account,client) WHERE venue=? AND account=?", self.scope):
            fees += D(fee)
            # The replay protocol uses a unit-multiplier cash instrument for external cash checks.
            cash_change += (1 if side == "sell" else -1) * qty * D(price) - D(fee)
        return dict(positions=positions, local_stop_quantity={sym:min(abs(q), max(0, protected.get(sym,0) * (1 if q>0 else -1)))
                    for sym,q in positions.items()}, fees=fees, reserved=frozen, cash_change=cash_change)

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
        with self.store.tx() as db:
            db.execute("UPDATE gateway_orders SET status='cancel_pending' WHERE venue=? AND account=? AND client=? "
                       "AND status NOT IN ('filled','cancelled')", (*self.scope, client))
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
    def __init__(self, venue="test", account="shadow"):
        self.binding = ("replay", venue, account)
        self.orders = {}
        self.online = True
        self.lose_ack = False

    def subscribe(self):
        if not self.online:
            raise ConnectionError("replay venue offline")

    def reports(self):
        if not self.online:
            raise ConnectionError("replay venue offline")
        return tuple(self.orders.values())

    def identity(self):
        return self.binding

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
