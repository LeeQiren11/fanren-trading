from datetime import timedelta
import sqlite3

import pytest
from fanren.ai.council import ROLES, enqueue, restrict_worker, run_one
from fanren.store import Store
from test_v15_restart import NOW


def test_asynchronous_committee_permissions_and_dedup():
    s = Store()
    args = (s, 7, {"market":"futures_cn","strategy_version":"fixture"}, NOW, NOW+timedelta(hours=1))
    assert enqueue(*args) == enqueue(*args)
    restrict_worker(s.db)
    class Model:
        settings = {"ai_model":"offline-v1"}
        def chat_json(self, system, user, market, role):
            if role == ROLES[1]:
                return {"size":2}
            return {"view":"不足","reason":"样本不足","invalidation":"新数据到达"}
    assert run_one(s, Model(), lambda: NOW)
    assert not run_one(s, Model(), lambda: NOW)
    assert dict(s.db.execute("SELECT role,status FROM council_opinions")) == {
        role: "unavailable" if role == ROLES[1] else "valid" for role in ROLES}
    with pytest.raises(sqlite3.DatabaseError):
        s.db.execute("UPDATE fills SET qty=2")
