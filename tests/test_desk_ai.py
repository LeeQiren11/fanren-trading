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


def test_team_roster_is_69_ai_seats_and_dark_until_called():
    o = ai_view.build(Store(), NOW)["org"]
    assert o["seats"] == 69 and o["live"] == 0
    assert len(o["hq"]) == 5 and len(o["markets"]) == 4
    assert sum(len(m["groups"]) for m in o["markets"]) == 15
    assert all(len(g["seats"]) == 4 for m in o["markets"] for g in m["groups"])
    assert not any(g["program"][2]["live"] for m in o["markets"] for g in m["groups"])  # no heartbeat, no hard-risk light


def test_a_seat_lights_only_from_its_own_calls():
    from fanren.ai.client import SCHEMA
    from fanren.desk.demo import TEAM_DDL
    s = Store()
    s.db.execute(SCHEMA)
    s.db.executescript(TEAM_DDL)
    for market, role in (("futures_cn", "pm"), ("hq", "hq_redteam"), ("all", "研究主管"), ("futures_cn", "desk_bull")):
        s.db.execute("INSERT INTO ai_calls(ts,day,market,role,model,ok,tokens,detail) VALUES(?,?,?,?,?,?,?,?)",
                     ((NOW).isoformat(), NOW.date().isoformat(), market, role, "m", 1, 10, ""))
    s.db.execute("INSERT INTO seat_opinions(ts,market,desk,seat,meeting,symbol,product,side,setup,ref,p_win,verdict,answer)"
                 " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (NOW.isoformat(), "futures_cn", "precious", "blind", "m1", "au2702", "au", 1, "vegas@4h", "600", 0.4, "意见",
                  '{"premortem": "x", "check": "y", "force_half": true}'))
    s.log_decision(NOW, "futures_cn", "4H 团队", "vegas@4h", "au2702", 1, "风控拒绝", "paper", "超过 0.4%")
    s.log_decision(NOW, "futures_cn", "1H 团队", "donchian@1h", "IF2612", 1, "AI 否决", "paper", "论点：x")
    o = ai_view.build(s, NOW)["org"]
    fut = next(m for m in o["markets"] if m["key"] == "futures")
    # PM (legacy role) + red team + the one blind seat; research roles and per-market desk calls light nothing
    assert fut["pm"]["live"] and o["live"] == 3
    assert next(h for h in o["hq"] if h["key"] == "redteam")["hours"][23] == 1
    metal = next(g for g in fut["groups"] if g["key"] == "precious")
    assert [x["live"] for x in metal["seats"]] == [False, False, True, False]
    assert metal["proposals_7d"] == 1 and next(g for g in fut["groups"] if g["key"] == "index_futures")["proposals_7d"] == 1
    d = metal["detail"]
    assert d["meetings"][0]["seats"]["blind"]["flag"] is True and d["decisions"][0]["symbol"] == "au2702"
    assert dict(d["flow"])["开会"] == 1 and dict(d["flow"])["决策"] == 1
    assert next(g for m in o["markets"] for g in m["groups"] if g["key"] == "cn_trend")["trading"] is False
    f = ai_view.funnel(s, NOW)
    assert f["steps"] == [["进入决策日志", 2], ["AI 这关之后", 1], ["风控这关之后", 0]]
    assert ai_view.risk_reasons(s, NOW) == [{"reason": "超过 0.4%", "n": 1}]
    p = ai_view.pulse(s, NOW)
    assert len(p) == 24 and sum(h["ai"] for h in p) == 4 and sum(h["decisions"] for h in p) == 2
