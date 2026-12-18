import gzip
import json
import threading
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

from fanren.desk import snapshot
from fanren.desk.demo import demo_store
from fanren.desk.server import serve
from fanren.store import Store

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)  # Wednesday 11:00 Shanghai


def test_snapshot_empty_store():
    snap = snapshot.build(Store(), NOW)
    assert [d["name"] for d in snap["desks"]] == ["A 股", "港股", "美股", "贵金属与期货"]
    assert snap["totals"] == []
    cn = snap["desks"][0]["markets"][0]
    assert cn["equity"] is None and cn["fills"] == [] and cn["budget_left"] == 40
    assert cn["open"] is True  # 11:00 Shanghai on a weekday
    assert snap["ai"]["r_multiples"]["count"] == 0
    assert "止损距离" in snap["ai"]["r_multiples"]["note"]
    page = Path(__file__).parents[1].joinpath("fanren/desk/page.html").read_text(encoding="utf-8")
    assert "待接数据" not in page and "同花顺国内数据端待接" not in page and "待接" not in page.split("选股漏斗")[0]
    assert "研究源未启用" in page and "不是交易终端" in page


def test_snapshot_demo_totals_by_currency():
    snap = snapshot.build(demo_store(date(2026, 12, 9)), NOW)
    cur = {t["currency"] for t in snap["totals"]}
    assert cur == {"CNY", "HKD", "USD"}  # never summed across currencies
    cn = snap["desks"][0]["markets"][0]
    assert len(cn["curve"]) > 30 and cn["fills"] and cn["leaderboard"]
    assert cn["leaderboard"][0]["gates_passed"] == 8
    json.loads(snapshot.to_json(snap))


def test_server_routes():
    srv = serve(demo_store(), port=0, demo=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/biz?x=1").read().decode()
        assert "凡人修仙交易系统" in page
        raw = urllib.request.urlopen(base + "/api/snapshot").read()
        snap = json.loads(gzip.decompress(raw))
        assert snap["demo"] is True and snap["mode"] == "模拟盘"
        try:
            urllib.request.urlopen(base + "/etc/passwd")
            assert False
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        srv.shutdown()


def test_server_refuses_public_bind():
    import pytest
    with pytest.raises(SystemExit):
        serve(Store(), host="0.0.0.0")


def test_read_only_trace_routes():
    store = Store()
    decision = store.log_decision(NOW, "futures_cn", "team", "setup", "au2702", 1, "entry", "shadow", "")
    srv = serve(store, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}/api/"
    try:
        def get(path):
            with urllib.request.urlopen(base + path) as response:
                return json.load(response)
        trace = get(f"decisions/{decision}")
        assert trace["decision"]["id"] == decision and trace["fills"] == []
        assert get("reconciliation") == []
        assert get("health/markets")["futures_cn"]["preflight"] is None
    finally:
        srv.shutdown()
        srv.server_close()


def test_global_pause_and_end_of_day_mismatch_visible_to_operator():
    from fanren.desk.queries import reconciliations
    store = Store()
    store.put("operator_pause:global", dict(actor="oncall", reason="账差"))
    store.put("day_statement:futures_cn:paper:desk:2026-12-09", dict(market="futures_cn", matched=False))
    snap = snapshot.build(store, NOW)
    cn = next(m for d in snap["desks"] for m in d["markets"] if m["id"]=="futures_cn")
    assert cn["health"]["pause"] == {"actor":"oncall","reason":"账差"}
    assert reconciliations(store) == [dict(kind="daily",market="futures_cn",matched=False)]
