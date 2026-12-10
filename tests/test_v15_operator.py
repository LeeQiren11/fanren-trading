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
