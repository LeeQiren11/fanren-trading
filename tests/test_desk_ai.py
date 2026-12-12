"""The desk's AI panels only read what the system already wrote down."""
from datetime import date, datetime, timezone

from fanren.desk import ai_view, snapshot
from fanren.desk.demo import demo_store
from fanren.store import Store

NOW = datetime(2026, 12, 9, 3, 0, tzinfo=timezone.utc)


def test_verdict_follows_the_real_decision_log_wording():
    v = ai_view.verdict
    assert v("AI 否决", "论点：x｜反方：y｜反证：z｜信心 0.4") == "veto"
    assert v("风控拒绝", "单笔亏损超过 0.4%") == "risk"
    assert v("跳过", "已有持仓") == "skip"
    assert v("进场信号", "论点：突破｜反方：量能不足｜反证：跌破 600｜信心 0.6") == "pass"
    assert v("进场信号", "论点：突破｜反方：未写，减半｜反证：未写，减半｜信心 0.5") == "half"
    assert v("进场信号", "AI 不可用（AI 未配置），按规则半仓") == "fallback"
    assert v("进场信号", "AI 复核未接入，按规则放行") == "rules"
    assert v("进场信号", "影子观察") == "signal"
    assert v("开仓", "") == "other"


def test_empty_store_gives_empty_panels_not_made_up_numbers():
    ai = ai_view.build(Store(), NOW)
    assert ai["research"] is None and ai["meeting"] is None
    assert ai["council"] == [] and ai["gates"] == [] and ai["alerts"] == []
    assert ai["usage"]["calls"] == 0 and ai["scores"]["hit_rate"] is None
    assert sum(ai["verdicts"]["counts"].values()) == 0
    assert [w["en"] for w in ai["workflows"]] == ["INTEL", "IDEAS", "GATES", "SIGN-OFF", "TEAM", "RISK", "EXEC", "REVIEW"]
    assert all(w["status"] in ("idle", "bad") for w in ai["workflows"])


def test_demo_snapshot_carries_ai_section_marked_as_demo():
    snap = snapshot.build(demo_store(date(2026, 12, 9)), NOW)
    ai = snap["ai"]
    assert "演示" in ai["research"]["headline"] and "演示" in ai["meeting"]["body"]
    assert ai["usage"]["calls"] >= ai["usage"]["ok"] > 0
    assert ai["council"] and {o["role"] for o in ai["council"][0]["opinions"]} >= {"主席"}
    assert all(len(g["gates"]) == 8 for g in ai["gates"])
    cited = set(ai["research"]["evidence"])
    for side in ("bull", "bear"):
        for rnd in ai["research"][side]:
            for point in rnd:
                assert set(point.get("evidence", [])) <= cited
    kinds = {e["kind"] for e in ai["log"]}
    assert {"fill", "ai"} <= kinds
    assert ai["log"] == sorted(ai["log"], key=lambda e: e["ts"], reverse=True)


def test_ai_unavailable_fallback_is_counted_apart_from_ai_passes():
    s = Store()
    s.log_decision(NOW, "futures_cn", "1H 团队", "donchian@1h", "cu2701", 1, "进场信号", "paper",
                   "AI 不可用（AI 未配置），按规则半仓")
    ver = ai_view.verdicts(s, NOW)
    assert ver["counts"]["fallback"] == 1 and ver["counts"]["pass"] == 0
    team = next(w for w in ai_view.build(s, NOW)["workflows"] if w["en"] == "TEAM")
    assert dict(team["metrics"])["AI 放行"] == 0
