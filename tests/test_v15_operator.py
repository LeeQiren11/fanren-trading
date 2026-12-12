import hashlib

import pytest

from fanren.operator import command
from fanren.store import Store
from test_v15_restart import NOW, desk, seed


def test_pause_survives_restart_and_resume_needs_separate_authority(tmp_path):
    path = tmp_path / "desk.sqlite"
    store = Store(path)
    keys = {"oncall":{op: hashlib.sha256(op.encode()).hexdigest() for op in ("pause","resume")}}
    def issue(op, key, ident):
        return command(store, keys, "oncall", key, op, "futures_cn", "incident", ident, NOW)
    with pytest.raises(PermissionError):
        issue("pause", "resume", "p")
    first = issue("pause", "pause", "p")
    seed(store)
    order, = store.get("pending:futures_cn")
    store.put("pending:futures_cn", [dict(order, mode="paper", tag="desk")])
    store.db.close()
    store = Store(path)
    assert issue("pause", "pause", "p") == first
    desk(store).cycle(NOW)
    assert not store.load_fills("futures_cn", "paper")
    assert not store.get("pending:futures_cn")
    with pytest.raises(PermissionError):
        issue("resume", "pause", "r")
    with pytest.raises(ValueError, match="预检"):
        issue("resume", "resume", "r")
    assert store.get("operator_pause:futures_cn") == first


def test_authorized_release_requires_healthy_cut_and_keeps_audit(monkeypatch):
    from fanren.core.portfolio import assess, freeze_open
    from fanren.core.risk import RiskLimits
    from dataclasses import replace
    from decimal import Decimal
    from test_v15_portfolio import CUT, DAY, ROWS
    store = Store()
    keys = {"owner":{"resume":hashlib.sha256(b"r").hexdigest()}}
    monkeypatch.setattr("fanren.trading.futures_desk.load_paper", lambda: {"futures":{"valuation_max_age_seconds":60}})
    freeze_open(store, DAY, CUT, ROWS)
    for mid in ("futures_cn", "us"):
        from fanren.markets import load_market
        day = CUT.astimezone(load_market(mid).tz).date()
        store.claim_job(mid+".preflight", day)
        store.finish_job(mid+".preflight", day, "ok")
        store.put("feed_health:"+mid, {"ok":True, "at":CUT.isoformat()})
        store.put("protection_gaps:"+mid, [])
    assess(store, DAY, CUT, [replace(ROWS[0],equity=Decimal(488000)), ROWS[1]], RiskLimits())
    args = (store, keys, "owner", "r", "resume","global","verified", "r1",CUT)
    with pytest.raises(ValueError, match="超过"):
        command(*args)
    assess(store, DAY, CUT, ROWS,RiskLimits())
    receipt = command(*args)
    assert receipt["actor"] == "owner" and command(*args) == receipt
    assert store.get("risk_release:r1")["previous"][1] == "global"
    assert store.db.execute("SELECT scope FROM risk_halt").fetchall() == [("market:futures_cn",)]
