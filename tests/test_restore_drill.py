"""P0-3: backup restore drill check (fanren/ops/restore_check.py)."""
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fanren.ops.restore_check import compare, snapshot
from fanren.store import Store

TS = datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc)


def _make_source(path: Path) -> None:
    s = Store(path)
    s.put("pos:futures_cn:paper:desk:au2702", {"qty": 2, "side": 1})
    s.log_decision(TS, "futures_cn", "1h", "donchian@1h", "au2702", 1, "进场信号", "paper", "测试")
    s.db.close()


def _backup(src: Path, dst: Path) -> None:
    a = sqlite3.connect(str(src))
    b = sqlite3.connect(str(dst))
    a.backup(b)
    b.close()
    a.close()


def test_good_backup_restores_and_matches(tmp_path: Path):
    src, bak, rst = tmp_path / "live.db", tmp_path / "bak.db", tmp_path / "restored.db"
    _make_source(src)
    _backup(src, bak)
    _backup(bak, rst)
    assert snapshot(rst)["integrity"] == "ok"
    assert compare(src, rst) == []
    assert snapshot(src)["tables"]["decisions"]["rows"] == 1


def test_missing_row_and_changed_content_are_caught(tmp_path: Path):
    src, rst = tmp_path / "live.db", tmp_path / "restored.db"
    _make_source(src)
    _backup(src, rst)
    c = sqlite3.connect(str(rst))
    c.execute("UPDATE decisions SET reason='被改过'")          # same row count, different content
    c.commit()
    c.close()
    problems = compare(src, rst)
    assert any("content differs" in p for p in problems)
    c = sqlite3.connect(str(rst))
    c.execute("DELETE FROM decisions")
    c.commit()
    c.close()
    assert any("rows 0 != source 1" in p for p in compare(src, rst))


def test_source_is_never_written(tmp_path: Path):
    src, rst = tmp_path / "live.db", tmp_path / "restored.db"
    _make_source(src)
    _backup(src, rst)
    before = src.read_bytes()
    compare(src, rst)
    assert src.read_bytes() == before
