"""Cross-check local marks and the paper book against a redacted Saxo SIM snapshot.

A match is an independent observation. It is not a broker confirmation, not an
end-of-day reconciliation, and not permission to trade. Missing figures stay
missing; they are never substituted with zero.
"""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

SOURCE = "saxo-sim-readonly"
AUTHORITY = "none"
NOT_A = ("broker_confirmation", "eod_reconciliation", "trading_permission")
NOTE = "Saxo SIM 只读快照交叉核对，不是券商确认，不是日终对账，不授权交易。"
RELIABILITY = frozenset({
    "ApproximatedPrice", "CurrencyConversionFailed", "FailedToCalculateCollateral",
    "NoMarketAccess", "Ok", "OkWithConditions", "PricePending", "SystemError", "UnknownPrice"})
_CODES = frozenset({"tolerance", "links", "snapshot", "fx", "authority"})
_SECRET_KEYS = frozenset({
    "accountkey", "clientkey", "accountid", "clientid", "token", "authorization",
    "password", "secret", "access_token", "refresh_token"})


def _aware(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if stamp.utcoffset() != timedelta(0):
        return None
    return stamp


def _decimal(value, name):
    if value is None or isinstance(value, bool) or isinstance(value, float):
        raise ValueError(name)
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(name) from None
    if not amount.is_finite():
        raise ValueError(name)
    return amount


def _optional_decimal(value, name):
    if value is None:
        return None
    return _decimal(value, name)


def _reject_secrets(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).replace("-", "_").lower() in _SECRET_KEYS:
                raise ValueError("snapshot")
            _reject_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _reject_secrets(item)


def _section(matched, missing, differences, reliability=None):
    missing, differences = list(missing), list(differences)
    ok = bool(matched) and not missing and not differences
    return {"matched": ok, "missing": missing, "differences": differences, "reliability": reliability}


def parse_snapshot(data):
    """Validate a redacted snapshot document. Money stays Decimal; secrets are refused."""
    if not isinstance(data, dict):
        raise ValueError("snapshot")
    _reject_secrets(data)
    if (data.get("source") != SOURCE or data.get("authority") != AUTHORITY or data.get("note") != NOTE
            or set(data.get("not_a") or []) != set(NOT_A)):
        raise ValueError("snapshot")
    if _aware(data.get("captured_at")) is None:
        raise ValueError("snapshot")
    accounts = data.get("accounts")
    balances = data.get("balances")
    positions = data.get("positions")
    orders = data.get("orders")
    if not isinstance(accounts, list) or not accounts or not isinstance(balances, list):
        raise ValueError("snapshot")
    if not isinstance(positions, list) or not isinstance(orders, list):
        raise ValueError("snapshot")
    parsed_accounts = []
    for row in accounts:
        if not isinstance(row, dict) or row.get("trial") is not True or not isinstance(row.get("currency"), str):
            raise ValueError("snapshot")
        if not row["currency"]:
            raise ValueError("snapshot")
        parsed_accounts.append({"currency": row["currency"], "trial": True})
    parsed_balances = []
    for row in balances:
        if not isinstance(row, dict) or not isinstance(row.get("currency"), str) or not row["currency"]:
            raise ValueError("snapshot")
        if row.get("reliability") not in RELIABILITY:
            raise ValueError("snapshot")
        count_positions = row.get("open_positions_count")
        count_orders = row.get("orders_count")
        for count in (count_positions, count_orders):
            if count is not None and (isinstance(count, bool) or type(count) is not int or count < 0):
                raise ValueError("snapshot")
        parsed_balances.append({
            "currency": row["currency"],
            "total_value": _optional_decimal(row.get("total_value"), "snapshot"),
            "cash": _optional_decimal(row.get("cash"), "snapshot"),
            "reliability": row["reliability"],
            "open_positions_count": count_positions,
            "orders_count": count_orders,
        })
    parsed_positions = []
    for row in positions:
        if not isinstance(row, dict) or not isinstance(row.get("asset_type"), str):
            raise ValueError("snapshot")
        symbol = row.get("symbol")
        if symbol is not None and (not isinstance(symbol, str) or not symbol):
            raise ValueError("snapshot")
        uic = row.get("uic")
        if uic is not None and (isinstance(uic, bool) or type(uic) is not int):
            raise ValueError("snapshot")
        amount = _decimal(row.get("amount"), "snapshot")
        if amount == 0:
            raise ValueError("snapshot")
        parsed_positions.append({"symbol": symbol, "uic": uic, "asset_type": row["asset_type"], "amount": amount})
    parsed_orders = []
    for row in orders:
        if not isinstance(row, dict) or not isinstance(row.get("status"), str) or not row["status"]:
            raise ValueError("snapshot")
        parsed_orders.append({"status": row["status"]})
    return {
        "source": SOURCE, "authority": AUTHORITY, "not_a": list(NOT_A), "note": NOTE,
        "captured_at": data["captured_at"], "accounts": parsed_accounts, "balances": parsed_balances,
        "positions": parsed_positions, "orders": parsed_orders,
    }


def _balance(snapshot, currency):
    rows = [row for row in snapshot["balances"] if row["currency"] == currency]
    if len(rows) != 1:
        return None
    return rows[0]


def _scale(local_currency, broker_currency, fx):
    if local_currency == broker_currency:
        if fx is not None:
            raise ValueError("fx")
        return Decimal(1)
    if fx is None:
        return None
    rate = _decimal(fx, "fx")
    if rate <= 0:
        raise ValueError("fx")
    return rate


def _money_gap(item, local, broker, tolerance, missing, differences):
    if local is None:
        missing.append("local_" + item)
    if broker is None:
        missing.append("broker_" + item)
    if local is None or broker is None:
        return
    if (local - broker).copy_abs() > tolerance:
        differences.append({"item": item, "local": format(local, "f"), "broker": format(broker, "f")})


def crosscheck_marks(marks, snapshot, links, tolerance):
    """Compare each linked account's marked equity with Saxo TotalValue. Does not rewrite marks."""
    tolerance = _decimal(tolerance, "tolerance")
    if tolerance < 0:
        raise ValueError("tolerance")
    missing, differences = [], []
    reliability = None
    if not marks:
        return _section(False, ["valuation"], [])
    by_account = {}
    for mark in marks:
        if mark.account in by_account:
            missing.append("duplicate_account")
        by_account[mark.account] = mark
    link_accounts = [item["account"] for item in links]
    if len(set(link_accounts)) != len(link_accounts) or set(by_account) != set(link_accounts):
        missing.append("account_coverage")
    for item in links:
        mark = by_account.get(item["account"])
        if mark is None:
            continue
        row = _balance(snapshot, item["broker_currency"])
        if row is None:
            missing.append("broker_balance:" + item["account"])
            continue
        reliability = row["reliability"]
        if row["reliability"] != "Ok":
            missing.append("reliability:" + item["account"])
        scale = _scale(mark.currency, item["broker_currency"], item.get("fx"))
        broker = None if row["total_value"] is None or scale is None else row["total_value"] * scale
        if scale is None:
            missing.append("fx:" + item["account"])
        if row["total_value"] is None:
            missing.append("broker_total:" + item["account"])
        _money_gap("equity:" + item["account"], mark.equity, broker, tolerance, missing, differences)
    return _section(not missing and not differences, missing, differences, reliability)


def _position_maps(local_rows, broker_rows):
    missing = []
    local, broker = {}, {}
    if local_rows is None:
        missing.append("local_positions")
        local_rows = []
    if not isinstance(local_rows, list):
        raise ValueError("snapshot")
    for row in local_rows:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or not row["symbol"]:
            missing.append("local_position_id")
            continue
        if row["symbol"] in local:
            missing.append("duplicate_position")
        qty = row.get("qty")
        if isinstance(qty, bool) or type(qty) is not int:
            missing.append("local_position_qty")
            continue
        local[row["symbol"]] = Decimal(qty)
    for row in broker_rows:
        if row.get("symbol") is None:
            missing.append("broker_position_id")
            continue
        if row["symbol"] in broker:
            missing.append("duplicate_position")
        broker[row["symbol"]] = row["amount"]
    return local, broker, missing


def crosscheck_ledger(book, snapshot, tolerance):
    """Compare an explicit local book with one Saxo currency. Absent quantities are not zeros."""
    tolerance = _decimal(tolerance, "tolerance")
    if tolerance < 0:
        raise ValueError("tolerance")
    if not isinstance(book, dict):
        return _section(False, ["local_book"], [])
    missing, differences = [], []
    row = _balance(snapshot, book.get("broker_currency"))
    reliability = None if row is None else row["reliability"]
    if row is None:
        missing.append("broker_balance")
        row = {"total_value": None, "cash": None, "reliability": None,
               "open_positions_count": None, "orders_count": None}
    elif row["reliability"] != "Ok":
        missing.append("reliability")
    scale = None
    if book.get("currency") and book.get("broker_currency"):
        try:
            scale = _scale(book["currency"], book["broker_currency"], book.get("fx"))
        except ValueError:
            missing.append("fx")
    else:
        missing.append("currency")
    if scale is None and "fx" not in missing and "currency" not in missing:
        missing.append("fx")
    def converted(amount):
        if amount is None or scale is None:
            return None
        return amount * scale
    cash = book.get("cash")
    equity = book.get("equity")
    if cash is not None:
        cash = _decimal(cash, "snapshot")
    if equity is not None:
        equity = _decimal(equity, "snapshot")
    _money_gap("cash", cash, converted(row["cash"]), tolerance, missing, differences)
    _money_gap("equity", equity, converted(row["total_value"]), tolerance, missing, differences)
    local_pos, broker_pos, pos_missing = _position_maps(book.get("positions"), snapshot["positions"])
    missing.extend(pos_missing)
    if book.get("positions") is not None:
        for symbol in sorted(set(local_pos) | set(broker_pos)):
            left, right = local_pos.get(symbol), broker_pos.get(symbol)
            if left is None or right is None or left != right:
                differences.append({
                    "item": "position", "symbol": symbol,
                    "local": None if left is None else format(left, "f"),
                    "broker": None if right is None else format(right, "f")})
    declared = row["open_positions_count"]
    if declared is None:
        missing.append("broker_position_count")
    elif book.get("positions") is not None and "broker_position_id" not in missing and declared != len(snapshot["positions"]):
        differences.append({"item": "broker_position_count", "local": len(snapshot["positions"]), "broker": declared})
    orders = book.get("open_orders")
    declared_orders = row["orders_count"]
    if orders is None:
        missing.append("local_open_orders")
    elif isinstance(orders, bool) or type(orders) is not int or orders < 0:
        missing.append("local_open_orders")
    if declared_orders is None:
        missing.append("broker_order_count")
    elif declared_orders != len(snapshot["orders"]):
        differences.append({"item": "broker_order_count", "local": len(snapshot["orders"]), "broker": declared_orders})
    elif type(orders) is int and orders != declared_orders:
        differences.append({"item": "open_orders", "local": orders, "broker": declared_orders})
    return _section(not missing and not differences, missing, differences, reliability)


def _links(spec):
    raw = spec.get("links") if isinstance(spec, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise ValueError("links")
    items = []
    for account, item in raw.items():
        if not isinstance(account, str) or not account or not isinstance(item, dict):
            raise ValueError("links")
        market, currency = item.get("market"), item.get("broker_currency")
        if not isinstance(market, str) or not market or not isinstance(currency, str) or not currency:
            raise ValueError("links")
        ledger = item.get("ledger", True)
        if type(ledger) is not bool:
            raise ValueError("links")
        items.append({"account": account, "market": market, "broker_currency": currency,
                      "fx": item.get("fx", None), "ledger": ledger})
    return items


def _tolerance(spec):
    if not isinstance(spec, dict) or "tolerance" not in spec:
        raise ValueError("tolerance")
    amount = _decimal(spec["tolerance"], "tolerance")
    if amount < 0:
        raise ValueError("tolerance")
    return amount


def _snapshot_path(data_dir, spec):
    name = spec.get("snapshot") if isinstance(spec, dict) else None
    if not isinstance(name, str) or not name or name.startswith(("/", "\\")):
        raise ValueError("snapshot")
    parts = Path(name).parts
    if not parts or ".." in parts:
        raise ValueError("snapshot")
    root = Path(data_dir).resolve()
    path = (root / name).resolve()
    if path != root and root not in path.parents:
        raise ValueError("snapshot")
    return path


def _marks(store):
    from .portfolio import Mark
    assessment = store.get("portfolio_assessment") or {}
    if assessment.get("valid") is not True or not assessment.get("cut"):
        return None
    cut = _aware(assessment["cut"])
    rows = store.get("portfolio_valuation:" + assessment["cut"])
    if cut is None or not isinstance(rows, list) or not rows:
        return None
    marks = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        try:
            external = _decimal(row["external_cny"], "snapshot") if "external_cny" in row else None
            internal = _decimal(row["internal_cny"], "snapshot") if "internal_cny" in row else None
            if external is None or internal is None or "equity" not in row or row.get("fx") is None:
                return None
            marks.append(Mark(row["account"], row["market"], row["currency"], _decimal(row["equity"], "snapshot"),
                              _decimal(row["fx"], "snapshot"), cut, row["source"], external, internal))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return None
    return marks


def _blocked(market, now, code, captured_at=None):
    return {
        "source": SOURCE, "authority": AUTHORITY, "not_a": list(NOT_A), "note": NOTE,
        "market": market, "account": None, "asof": now.isoformat(), "captured_at": captured_at,
        "matched": False, "blocked": True, "missing": [code], "differences": [],
        "reliability": None, "valuation": None, "ledger": None,
    }


def _record(market, account, now, snapshot, valuation, ledger):
    missing = list(valuation["missing"])
    differences = list(valuation["differences"])
    if ledger is not None:
        missing.extend(ledger["missing"])
        differences.extend(ledger["differences"])
    matched = valuation["matched"] and (ledger is None or ledger["matched"])
    return {
        "source": SOURCE, "authority": AUTHORITY, "not_a": list(NOT_A), "note": NOTE,
        "market": market, "account": account, "asof": now.isoformat(),
        "captured_at": snapshot["captured_at"], "matched": matched, "blocked": not matched,
        "missing": missing, "differences": differences,
        "reliability": valuation.get("reliability") if valuation.get("reliability") is not None else (
            None if ledger is None else ledger.get("reliability")),
        "valuation": valuation, "ledger": ledger,
    }


def persist(store, market, result):
    if not isinstance(market, str) or not market or result.get("authority") != AUTHORITY:
        raise ValueError("authority")
    if result.get("source") != SOURCE or result.get("note") != NOTE:
        raise ValueError("authority")
    store.put("broker_crosscheck:" + market, result)


def _invalidate(store, now, code):
    row = dict(store.get("portfolio_assessment") or {})
    row["valid"] = False
    row["broker_crosscheck"] = code
    row.setdefault("cut", now.isoformat())
    row.setdefault("day", now.astimezone(timezone.utc).date().isoformat())
    store.put("portfolio_assessment", row)


def _failure_code(exc):
    if isinstance(exc, ValueError) and str(exc) in _CODES:
        return str(exc)
    return type(exc).__name__


def apply_snapshot(store, data_dir, spec, now, book_for):
    """Persist one cross-check per linked market and invalidate valuation when it does not pass.

    ``book_for(market, link)`` returns the explicit local book, or is skipped when the link
    sets ledger to false. Network access is not used.
    """
    failure, snapshot, links = None, None, []
    try:
        tolerance = _tolerance(spec)
        links = _links(spec)
        path = _snapshot_path(data_dir, spec)
        if not path.is_file():
            failure = "missing_snapshot"
        else:
            snapshot = parse_snapshot(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        failure = _failure_code(exc)
        tolerance = None
    markets = sorted({item["market"] for item in links}) or ["unset"]
    if failure or snapshot is None:
        for market in markets:
            persist(store, market, _blocked(market, now, failure or "missing_snapshot"))
        _invalidate(store, now, failure or "missing_snapshot")
        return
    try:
        marks = _marks(store)
        valuation = crosscheck_marks(marks, snapshot, links, tolerance) if marks is not None else _section(
            False, ["valuation"], [])
    except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
        valuation = _section(False, [_failure_code(exc)], [])
    passed = valuation["matched"]
    for market in markets:
        market_links = [item for item in links if item["market"] == market]
        ledger = None
        if any(item["ledger"] for item in market_links):
            sections = []
            for item in market_links:
                if not item["ledger"]:
                    continue
                try:
                    sections.append(crosscheck_ledger(book_for(market, item), snapshot, tolerance))
                except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
                    sections.append(_section(False, [_failure_code(exc)], []))
            missing, differences = [], []
            reliability = None
            ok = True
            for section in sections:
                missing.extend(section["missing"])
                differences.extend(section["differences"])
                ok = ok and section["matched"]
                if section.get("reliability") is not None:
                    reliability = section["reliability"]
            ledger = _section(ok, missing, differences, reliability)
        account = market_links[0]["account"] if len(market_links) == 1 else ",".join(
            item["account"] for item in market_links)
        record = _record(market, account, now, snapshot, valuation, ledger)
        persist(store, market, record)
        passed = passed and record["matched"]
    if not passed:
        _invalidate(store, now, "broker_crosscheck")


def open_blocker(store, market, now, *, required=False, max_age=None):
    """Return a refusal reason. A missing required snapshot does not count as flat or reconciled."""
    row = store.get("broker_crosscheck:" + market)
    if row is None:
        return "缺少券商只读交叉核对" if required else None
    if (row.get("authority") != AUTHORITY or row.get("source") != SOURCE or row.get("note") != NOTE
            or row.get("matched") is not True or row.get("blocked") is not False):
        return "券商只读交叉核对未通过"
    if not required:
        return None
    if type(max_age) is not int or max_age <= 0:
        return "未配置交叉核对有效期"
    captured = _aware(row.get("captured_at"))
    if captured is None:
        return "交叉核对缺少有效切点"
    age = (now - captured).total_seconds()
    if not 0 <= age <= max_age:
        return "券商只读交叉核对过期或切点在未来"
    return None
