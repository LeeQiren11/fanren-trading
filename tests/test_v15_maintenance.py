import subprocess
import sys
from contextlib import closing

import pytest

from fanren.maintenance import copy_database, engine_lock
from fanren.store import Store
from test_v15_restart import KEY, NOW, desk, seed


def test_migrate_restore_and_single_engine(tmp_path):
    path = tmp_path / "accounts.db"
    restored = tmp_path / "recovery" / "accounts.db"
    store = Store(path)
    seed(store)
    d = desk(store)
    d.cycle(NOW)
    d._queue(d._close_order(store.get(KEY), NOW))
    expected = (store.load_fills("futures_cn", "shadow"), store.get(KEY), store.get("pending:futures_cn"))
    copy_database(path, restored)
    with pytest.raises(FileExistsError):
        copy_database(path, restored)
    store.db.close()
    with engine_lock(restored):
        second = subprocess.run([sys.executable, "-m", "fanren.maintenance", "migrate", str(restored)],
                                capture_output=True, text=True)
        assert second.returncode != 0 and "已有引擎" in second.stderr
    for _ in range(2):
        subprocess.run([sys.executable, "-m", "fanren.maintenance", "migrate", str(restored)], check=True)
    restored_store = Store(restored)
    with closing(restored_store.db):
        seed(restored_store)
        assert (restored_store.load_fills("futures_cn", "shadow"), restored_store.get(KEY),
                restored_store.get("pending:futures_cn")) == expected


def test_diagnostics_excludes_account_and_operator_values():
    from fanren.diagnostics import summary
    store = Store()
    store.put("operator_pause:us", {"actor":"private-operator", "token":"private-value"})
    report = summary(store.db)
    assert report["integrity_ok"] and report["row_counts"]["fills"] == 0
    assert "private" not in str(report)
