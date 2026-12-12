"""Saxo SIM snapshots cross-check the local book. They are not confirmations."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fanren.core.broker_crosscheck import (
    NOTE, apply_snapshot, crosscheck_ledger, crosscheck_marks, open_blocker, parse_snapshot)
from fanren.core.portfolio import Mark
from fanren.store import Store

NOW = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)


def document(**over):
    body = {
        "source": "saxo-sim-readonly", "authority": "none",
        "not_a": ["broker_confirmation", "eod_reconciliation", "trading_permission"],
        "note": NOTE, "captured_at": NOW.isoformat(),
        "accounts": [{"currency": "CNY", "trial": True}],
        "balances": [{
            "currency": "CNY", "total_value": "500000", "cash": "500000", "reliability": "Ok",
            "open_positions_count": 0, "orders_count": 0}],
        "positions": [], "orders": []}
    body.update(over)
    return body


def parsed(**over):
    return parse_snapshot(document(**over))


def book(**over):
    body = dict(account="domestic", market="futures_cn", currency="CNY", broker_currency="CNY",
                cash=Decimal("500000"), equity=Decimal("500000"), positions=[], open_orders=0, fx=None)
    body.update(over)
    return body


def test_ledger_match_is_not_an_end_of_day_confirmation():
    result = crosscheck_ledger(book(), parsed(), Decimal("0"))
    assert result["matched"] is True and result["reliability"] == "Ok"
    assert result["differences"] == [] and result["missing"] == []


def test_missing_broker_money_is_not_zero_even_when_local_is_flat():
    snap = parsed()
    snap["balances"][0]["total_value"] = None
    snap["balances"][0]["cash"] = None
    flat = book(cash=Decimal("0"), equity=Decimal("0"))
    result = crosscheck_ledger(flat, snap, Decimal("0"))
    assert result["matched"] is False
    assert "broker_cash" in result["missing"] and "broker_equity" in result["missing"]
    assert result["differences"] == []
    assert "0" not in json.dumps(result["differences"])


def test_conditional_reliability_does_not_pass_when_numbers_match():
    snap = parsed()
    snap["balances"][0]["reliability"] = "OkWithConditions"
    result = crosscheck_ledger(book(), snap, Decimal("0"))
    assert result["matched"] is False and "reliability" in result["missing"]


def test_missing_position_is_a_break_not_a_zero():
    raw = document()
    raw["positions"] = [{"symbol": "au2702", "uic": 9, "asset_type": "ContractFutures", "amount": "2"}]
    raw["balances"][0]["open_positions_count"] = 1
    result = crosscheck_ledger(book(), parse_snapshot(raw), Decimal("0"))
    assert result["matched"] is False
    gap = next(row for row in result["differences"] if row["item"] == "position")
    assert gap["local"] is None and gap["broker"] == "2"


def test_unidentified_broker_position_and_missing_counts_fail_closed():
    raw = document()
    raw["positions"] = [{"symbol": None, "uic": None, "asset_type": "Stock", "amount": "1"}]
    raw["balances"][0]["open_positions_count"] = None
    raw["balances"][0]["orders_count"] = None
    result = crosscheck_ledger(book(), parse_snapshot(raw), Decimal("0"))
    assert result["matched"] is False
    assert "broker_position_id" in result["missing"]
    assert "broker_position_count" in result["missing"] and "broker_order_count" in result["missing"]


def test_fx_is_required_when_currencies_differ_and_applied_when_present():
    raw = document()
    raw["accounts"] = [{"currency": "EUR", "trial": True}]
    raw["balances"] = [{
        "currency": "EUR", "total_value": "100", "cash": "40", "reliability": "Ok",
        "open_positions_count": 0, "orders_count": 0}]
    snap = parse_snapshot(raw)
    missing_fx = crosscheck_ledger(book(broker_currency="EUR", equity=Decimal("800"), cash=Decimal("320")), snap, Decimal("0"))
    assert missing_fx["matched"] is False and "fx" in missing_fx["missing"]
    matched = crosscheck_ledger(book(
        broker_currency="EUR", fx="8", equity=Decimal("800"), cash=Decimal("320")), snap, Decimal("0"))
    assert matched["matched"] is True


def test_mark_crosscheck_uses_original_currency_not_the_cny_rate():
    cut = NOW
    marks = (Mark("a", "futures_cn", "CNY", Decimal("488000"), Decimal("1"), cut, "file"),
             Mark("b", "us", "USD", Decimal("100200"), Decimal("5"), cut, "file"))
    raw = document()
    raw["accounts"] = [{"currency": "CNY", "trial": True}, {"currency": "USD", "trial": True}]
    raw["balances"] = [
        {"currency": "CNY", "total_value": "488000", "cash": "488000", "reliability": "Ok",
         "open_positions_count": 0, "orders_count": 0},
        {"currency": "USD", "total_value": "100200", "cash": "100200", "reliability": "Ok",
         "open_positions_count": 0, "orders_count": 0}]
    links = [{"account": "a", "broker_currency": "CNY", "fx": None},
             {"account": "b", "broker_currency": "USD", "fx": None}]
    assert crosscheck_marks(marks, parse_snapshot(raw), links, "0")["matched"] is True
    raw["balances"][1]["reliability"] = "PricePending"
    refused = crosscheck_marks(marks, parse_snapshot(raw), links, "0")
    assert refused["matched"] is False and any(item.startswith("reliability:") for item in refused["missing"])


def test_snapshot_rejects_secrets_live_accounts_and_confirmation_authority():
    raw = document()
    raw["accounts"][0]["AccountKey"] = "SECRET"
    with pytest.raises(ValueError):
        parse_snapshot(raw)
    raw = document()
    raw["accounts"][0]["trial"] = False
    with pytest.raises(ValueError):
        parse_snapshot(raw)
    raw = document()
    raw["authority"] = "broker_confirmation"
    with pytest.raises(ValueError):
        parse_snapshot(raw)


def test_apply_snapshot_invalidates_without_inventing_a_file(tmp_path):
    store = Store(tmp_path / "book.sqlite")
    spec = {"snapshot": "saxo-snapshot.json", "tolerance": "0",
            "links": {"domestic": {"market": "futures_cn", "broker_currency": "CNY", "ledger": False}}}
    apply_snapshot(store, tmp_path, spec, NOW, lambda *_: pytest.fail("ledger not requested"))
    row = store.get("broker_crosscheck:futures_cn")
    assert row["matched"] is False and row["missing"] == ["missing_snapshot"]
    assert row["authority"] == "none" and "日终对账" in row["note"]
    assert store.get("portfolio_assessment")["valid"] is False
    assert store.db.execute("SELECT COUNT(*) FROM trade_reconciliation").fetchone()[0] == 0
    assert open_blocker(store, "futures_cn", NOW) == "券商只读交叉核对未通过"


def test_required_crosscheck_is_absent_until_a_fresh_match_exists():
    store = Store()
    assert open_blocker(store, "futures_cn", NOW, required=True) == "缺少券商只读交叉核对"
    assert open_blocker(store, "futures_cn", NOW, required=False) is None
