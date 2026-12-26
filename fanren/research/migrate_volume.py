"""research_bars 成交量单位迁移（A 股 AKShare 旧数据：手 -> 股）。

投研任务每次拉数前会自动做一次（做过就不再动），这个命令用来部署时提前做、查看状态或回退：

    python -m fanren.research.migrate_volume --db /opt/fanren/data/fanren.db --check
    python -m fanren.research.migrate_volume --db /opt/fanren/data/fanren.db --apply
    python -m fanren.research.migrate_volume --db /opt/fanren/data/fanren.db --revert   # 只在连代码一起回退时用
"""
from __future__ import annotations

import argparse
import json

from ..store import Store
from . import sources


def status(store: Store) -> dict:
    sources.ensure(store)
    done = sources.kv_get(store, sources.VOLUME_MIGRATION)
    by_src = store.db.execute("SELECT source, COUNT(*) FROM research_bars WHERE market='cn_a' GROUP BY source").fetchall()
    return {"applied": bool(done), "applied_at": (done or {}).get("applied"), "migrated_rows": len((done or {}).get("rows") or []),
            "cn_a_rows_by_source": dict(by_src)}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="research_bars A 股成交量单位迁移（手 -> 股）")
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true", help="只看状态（默认）")
    g.add_argument("--apply", action="store_true", help="迁移（做过就不再动）")
    g.add_argument("--revert", action="store_true", help="按记录回退")
    a = ap.parse_args(argv)
    store = Store(a.db)
    if a.apply:
        out = sources.migrate_volume_to_shares(store)
    elif a.revert:
        out = sources.revert_volume_migration(store)
    else:
        out = status(store)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
