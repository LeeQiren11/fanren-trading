"""Stage C gates that can be closed offline: T7 preflight, T8 valuation, T13 pause."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fanren.alerts import check, deliver
from fanren.core.portfolio import Mark, assess, freeze_open
from fanren.core.risk import RiskLimits
from fanren.operator import command
from fanren.store import Store
from fanren.trading.futures_desk import Feed, FuturesDesk
from fanren.trading.saxo import write_redacted
from test_v15_restart import NOW, SYMBOL
from test_v15_scheduler_trace import runner

def _marks(path, rows, cut):
    opening_at = datetime(cut.year, cut.month, cut.day, tzinfo=timezone.utc)

    def line(mark, at, equity):
        return dict(account=mark.account, market=mark.market, currency=mark.currency, equity=str(equity),
                    rate=str(mark.rate), source=mark.source, at=at.isoformat(),
                    external_cny="0", internal_cny="0")

    packet = dict(cut=cut.isoformat(),
                  opening=[line(mark, opening_at, opening) for mark, opening, _current in rows],
                  current=[line(mark, cut, current) for mark, _opening, current in rows])
    (path / "portfolio-marks.json").write_text(json.dumps(packet))


def _snapshot(path, balances, captured):
    accounts = [{"Currency": row[0], "IsTrialAccount": True, "AccountKey": "SECRET-" + row[0]} for row in balances]
    payload = []
    for currency, total, cash, state in balances:
        item = {"Currency": currency, "CalculationReliability": state, "OpenPositionsCount": 0, "OrdersCount": 0}
        if total is not None:
            item["TotalValue"] = total
        if cash is not None:
            item["CashBalance"] = cash
        payload.append(item)
    write_redacted(path / "saxo-snapshot.json", accounts, payload, [], [], captured)


def _arm(store, folder, balances, rows):
    r = runner(store, folder)
    r.cfg["futures"]["valuation_max_age_seconds"] = 3600
    r.cfg["portfolio"] = {
        "accounts": {mark.account: [mark.market, mark.currency] for mark, _o, _c in rows},
        "broker_crosscheck": {
            "snapshot": "saxo-snapshot.json", "tolerance": "0",
            "links": {mark.account: {"market": mark.market, "broker_currency": mark.currency, "ledger": False}
                      for mark, _o, _c in rows}}}
    _marks(folder, rows, NOW)
    _snapshot(folder, balances, NOW)
    r.hourly(NOW + timedelta(minutes=3))
    return r


ROWS = (
    (Mark("a", "futures_cn", "CNY", Decimal("500000"), Decimal("1"), NOW, "file"), Decimal("500000"), Decimal("488000")),
    (Mark("b", "us", "USD", Decimal("100000"), Decimal("5"), NOW, "file"), Decimal("100000"), Decimal("100200")),
)


def test_t8_matching_snapshot_keeps_the_halt_and_disagreement_fails_closed(tmp_path):
    store = Store(tmp_path / "match.sqlite")
    _arm(store, tmp_path, [("CNY", Decimal("488000"), Decimal("488000"), "Ok"),
                          ("USD", Decimal("100200"), Decimal("100200"), "Ok")], ROWS)
    assert store.db.execute("SELECT reason FROM risk_halt WHERE scope='global'").fetchone()[0] == "0.011"
    record = store.get("broker_crosscheck:futures_cn")
    assert record["matched"] is True and record["authority"] == "none"
    assert "eod_reconciliation" in record["not_a"] and "日终对账" in record["note"]
    assert store.get("portfolio_assessment")["valid"] is True
    saved = (tmp_path / "saxo-snapshot.json").read_text()
    assert "SECRET" not in saved
    valuation = store.get("portfolio_valuation:" + NOW.isoformat())
    assert valuation[0]["equity"] == "488000"
    desk = FuturesDesk(store, "comex", Feed(lambda _symbol: [], lambda _symbol: []), runner(store, tmp_path).cfg)
    # The second runner() reloads cfg from disk and drops the in-memory portfolio edit.
    # The halt itself is already in the database, which is what blocks the other market.
    assert desk.entry_blocker(NOW + timedelta(minutes=3)).startswith("持续熔断 global")
    assert store.db.execute("SELECT COUNT(*) FROM trade_reconciliation").fetchone()[0] == 0

    other = tmp_path / "miss"
    other.mkdir()
    missed = Store(other / "miss.sqlite")
    _arm(missed, other, [("CNY", Decimal("1"), Decimal("1"), "Ok"),
                        ("USD", Decimal("100200"), Decimal("100200"), "Ok")], ROWS)
    assert missed.get("portfolio_assessment")["valid"] is False
    assert missed.get("broker_crosscheck:futures_cn")["matched"] is False
    assert missed.get("portfolio_valuation:" + NOW.isoformat())[0]["equity"] == "488000"
    assert missed.db.execute("SELECT reason FROM risk_halt WHERE scope='global'").fetchone()[0] == "0.011"


def test_t8_missing_total_and_conditional_reliability_do_not_pass(tmp_path):
    store = Store(tmp_path / "missing.sqlite")
    _arm(store, tmp_path, [("CNY", None, Decimal("488000"), "Ok"),
                          ("USD", Decimal("100200"), Decimal("100200"), "Ok")], ROWS)
    record = store.get("broker_crosscheck:futures_cn")
    assert record["matched"] is False and record["blocked"] is True
    assert any("broker_total" in item or item.startswith("broker_equity") for item in record["missing"])
    assert "0" not in json.dumps(record["differences"])
    conditional = tmp_path / "conditional"
    conditional.mkdir()
    store = Store(conditional / "c.sqlite")
    _arm(store, conditional, [("CNY", Decimal("488000"), Decimal("488000"), "OkWithConditions"),
                             ("USD", Decimal("100200"), Decimal("100200"), "Ok")], ROWS)
    assert store.get("portfolio_assessment")["valid"] is False
    assert store.get("broker_crosscheck:us")["matched"] is False


@pytest.mark.parametrize("case", ["empty", "yesterday", "today_failed"])
def test_t7_preflight_cold_start_opens_nothing(tmp_path, case):
    store = Store(tmp_path / "cold.sqlite")
    r = runner(store, tmp_path)
    day = NOW.astimezone(r.plugins["futures_cn"].tz).date()
    if case == "yesterday":
        prior = day - timedelta(days=1)
        assert store.claim_job("futures_cn.preflight", prior)
        store.finish_job("futures_cn.preflight", prior, "ok")
    elif case == "today_failed":
        assert store.claim_job("futures_cn.preflight", day)
        store.finish_job("futures_cn.preflight", day, "failed")
    order = dict(symbol=SYMBOL, mode="paper", tag="desk", team="1h", setup="fixture", kind="open",
                 side=1, ref="600", stop="596", after=(NOW - timedelta(hours=1)).isoformat())
    r.desk("futures_cn", NOW)._queue(order, NOW)
    r.hourly(NOW + timedelta(minutes=3))
    assert store.load_fills("futures_cn", "paper") == []
    reasons = [row[0] for row in store.db.execute("SELECT reason FROM decisions WHERE action='风控拒绝'")]
    assert any("预检" in reason for reason in reasons)


def test_t13_pause_blocks_old_open_close_still_fills_and_resume_waits_for_crosscheck(tmp_path, monkeypatch):
    from fanren.core.matcher import Fill
    from fanren.markets.base import Fees
    path = tmp_path / "pause.sqlite"
    store = Store(path)
    r = runner(store, tmp_path)
    r.cfg["futures"]["valuation_max_age_seconds"] = 3600
    day = NOW.astimezone(r.plugins["futures_cn"].tz).date()
    store.claim_job("futures_cn.preflight", day)
    store.finish_job("futures_cn.preflight", day, "ok")
    mark = Mark("domestic", "futures_cn", "CNY", Decimal("500000"), Decimal("1"), NOW, "fixture")
    freeze_open(store, NOW.date().isoformat(), NOW, (mark,))
    assess(store, NOW.date().isoformat(), NOW, (mark,), RiskLimits())
    desk = r.desk("futures_cn", NOW)
    meta = dict(symbol=SYMBOL, tag="desk", mode="paper", side=1, protected_qty=2, stop="560",
                setup="fixture", team="1h", entry="600", opened=NOW.isoformat(), checked=NOW.isoformat())
    store.record_fill("futures_cn", Fill(desk.inst(SYMBOL), "buy", 2, Decimal("600"), Fees()),
                      "paper", "desk", ts=NOW - timedelta(hours=2))
    store.put("pos:futures_cn:paper:desk:" + SYMBOL, meta)
    desk._queue(desk._close_order(meta, NOW - timedelta(hours=1)))
    pending = store.get("pending:futures_cn")
    pending.append(dict(symbol=SYMBOL, mode="paper", tag="queued", team="1h", setup="fixture", kind="open",
                        side=1, ref="600", stop="596", after=(NOW - timedelta(hours=1)).isoformat(),
                        client_id="queued-open", reserve_price="600"))
    store.put("pending:futures_cn", pending)
    keys = {"oncall": {op: hashlib.sha256(op.encode()).hexdigest() for op in ("pause", "resume")}}
    command(store, keys, "oncall", "pause", "pause", "futures_cn", "incident", "p1", NOW)
    store.put("broker_crosscheck:futures_cn", {
        "source": "saxo-sim-readonly", "authority": "none",
        "not_a": ["broker_confirmation", "eod_reconciliation", "trading_permission"],
        "note": "Saxo SIM 只读快照交叉核对，不是券商确认，不是日终对账，不授权交易。",
        "market": "futures_cn", "account": "domestic", "asof": NOW.isoformat(),
        "captured_at": NOW.isoformat(), "matched": False, "blocked": True,
        "missing": ["cash"], "differences": [], "reliability": None, "valuation": None, "ledger": None})
    store.db.close()
    store = Store(path)
    r = runner(store, tmp_path)
    r.cfg["futures"]["valuation_max_age_seconds"] = 3600
    at = NOW + timedelta(minutes=3)
    r.hourly(at)
    assert store.get("operator_pause:futures_cn")["action"] == "pause"
    desk_fills = [row[2:4] for row in store.load_fills("futures_cn", "paper", "desk")]
    assert desk_fills == [("buy", 2), ("sell", 2)]
    assert store.load_fills("futures_cn", "paper", "queued") == []
    reasons = [row[0] for row in store.db.execute(
        "SELECT reason FROM decisions WHERE action='风控拒绝' AND mode='paper'")]
    assert any("暂停" in reason for reason in reasons)
    store.put("runner_heartbeat", at.isoformat())
    check(store, at)
    seen = []

    def accept(event):
        seen.append(event)
        return {"accepted": True, "id": event["id"]}

    deliver(store, accept, at)
    assert any(event["kind"].startswith("broker:") for event in seen)
    sla = next(store.get(f"alert_sla:{event['id']}") for event in seen if event["kind"].startswith("broker:"))
    assert sla["within_sla"] is True
    monkeypatch.setattr("fanren.trading.futures_desk.load_paper",
                        lambda: {"futures": {"valuation_max_age_seconds": 3600}})
    with pytest.raises(ValueError, match="交叉核对"):
        command(store, keys, "oncall", "resume", "resume", "futures_cn", "cleared", "r1", at)
    cleared = dict(store.get("broker_crosscheck:futures_cn"), matched=True, blocked=False, missing=[])
    store.put("broker_crosscheck:futures_cn", cleared)
    receipt = command(store, keys, "oncall", "resume", "resume", "futures_cn", "cleared", "r1", at)
    assert receipt["actor"] == "oncall" and store.get("operator_pause:futures_cn") is None
