"""AI team V2: roster, four-seat desk meeting, HQ/market morning meetings, seat scoring, safety caps."""
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fanren.ai import client as ai
from fanren.ai import meetings, roster, team
from fanren.data.futures import IBar
from fanren.store import Store

SET = {"ai_base_url": "https://relay.example/v1", "ai_model": "m", "ai_key": "sk-secret-1234", "ai_daily_calls": "600"}
PROP = {"setup": "donchian@1h", "symbol": "au2702", "side": 1, "close": "612", "stop": "609", "team": "1H 团队"}
NOW = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)      # Monday 10:00 Beijing


class Resp:
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): pass


class Script:
    """Answers by the seat named in the system prompt; records which seats were asked and what they saw."""
    def __init__(self, answers): self.answers, self.seen = answers, []
    def open(self, req, timeout=None):
        body = json.loads(req.data)
        sys, user = body["messages"][0]["content"], body["messages"][1]["content"]
        for key, ans in self.answers.items():
            if key in sys:
                self.seen.append((key, user))
                if isinstance(ans, Exception):
                    raise ans
                return Resp(json.dumps({"choices": [{"message": {"content": json.dumps(ans, ensure_ascii=False)}}]}).encode())
        raise AssertionError("unexpected seat: " + sys[:80])


BULL = {"case": "突破年内高点", "p_win": 0.7}
BEAR = {"case": "美元走强", "invalidation": "跌回 610 下方", "invalid_price": 610, "p_win": 0.4}
BLIND = {"premortem": "夜盘流动性差", "risk": "", "check": "", "force_half": False, "p_win": 0.5}
LEAD = {"approve": True, "size": 1, "thesis": "顺势", "bear_case": "美元走强", "invalidation": "跌回 610",
        "invalid_price": 610, "horizon_h": 24, "confidence": 0.6, "p_win": 0.6}


def meeting(store, answers, **kw):
    op = Script(answers)
    rv = team.make_desk_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=op), clock=lambda: NOW, **kw)
    return rv, op


def seats(bull=BULL, bear=BEAR, blind=BLIND, lead=LEAD):
    return {"多方研究员": bull, "反方研究员": bear, "盲点员": blind, "主理人": lead}


def test_roster_counts_and_mapping():
    r = roster.public()
    assert r["ai_seats"] == 85 and len(r["hq"]) == 5 and len(r["markets"]) == 4 and len(r["desks"]) == 15
    groups = {g["id"]: g for g in r["research"]}
    assert [len(groups[k]["seats"]) for k in ("rules", "outlook", "psych")] == [6, 6, 5]
    assert groups["rules"]["active"] and not groups["outlook"]["active"] and not groups["psych"]["active"]
    assert roster.seat_name("rules_bear") == "规则反方" and roster.seat_name("macro") == "宏观策略师"
    assert roster.desk_for("futures_cn", "au")["id"] == roster.desk_for("comex", "MGC")["id"] == "precious"
    assert roster.desk_for("futures_cn", "IF")["name"] == "股指期货组"
    assert roster.market_of("comex")["id"] == "futures"
    views = {s["view"] for d in r["desks"] for s in d["seats"]} | {h["view"] for h in r["hq"]}
    assert {"正面", "反面", "中间", "看不到的", "上帝视角"} <= views


def test_four_independent_calls_full_size_and_thesis():
    store = Store()
    rv, op = meeting(store, seats())
    ok, note, size = rv(PROP)
    assert ok and size == 1.0 and "贵金属组" in note
    asked = [k for k, _ in op.seen]
    assert asked == ["多方研究员", "反方研究员", "盲点员", "主理人"]
    for k, user in op.seen[:3]:                          # independent: no seat sees another's answer
        assert "突破年内高点" not in user and "夜盘流动性差" not in user
    assert "突破年内高点" in op.seen[3][1] and "夜盘流动性差" in op.seen[3][1]
    rows = store.db.execute("SELECT seat, p_win, verdict FROM seat_opinions ORDER BY id").fetchall()
    assert [r[0] for r in rows] == ["bull", "bear", "blind", "lead"] and rows[-1][2] == "放行"
    assert store.db.execute("SELECT count(*) FROM theses").fetchone()[0] == 1


def test_blind_spot_forces_half_only_with_checkable_risk():
    store = Store()
    vague = dict(BLIND, force_half=True)                 # asks for half but names nothing to check
    assert meeting(store, seats(blind=vague))[0](PROP)[2] == 1.0
    concrete = dict(BLIND, force_half=True, risk="周五非农", check="看 21:30 公布值")
    ok, note, size = meeting(store, seats(blind=concrete))[0](PROP)
    assert ok and size == 0.5 and "盲点员要求半仓" in note


def test_absent_seat_or_missing_bear_halves_and_veto_stands():
    store = Store()
    import urllib.error
    ok, note, size = meeting(store, seats(bear=urllib.error.URLError("x")))[0](PROP)
    assert ok and size == 0.5 and "缺席" in note
    lead = dict(LEAD, bear_case="", invalidation="")
    assert meeting(store, seats(bear={"p_win": 0.5}, lead=lead))[0](PROP)[2] == 0.5
    assert meeting(store, seats(lead=dict(LEAD, approve=False)))[0](PROP)[0] is False
    assert meeting(store, seats(lead=dict(LEAD, size=2)))[0](PROP)[0] is False


def test_lead_failure_falls_back_like_before():
    store = Store()
    import urllib.error
    ok, note, size = meeting(store, seats(lead=urllib.error.URLError("x")))[0](PROP)
    assert ok and size == 0.5 and "按规则半仓" in note
    assert not meeting(store, seats(lead=urllib.error.URLError("x")), policy="required")[0](PROP)[0]
    rv = team.make_desk_reviewer(store, "futures_cn", ai.AIClient(store, {}), clock=lambda: NOW)
    assert rv(PROP) == (True, "AI 未配置，按规则放行", 1.0)


def test_day_flags_pause_and_half():
    store = Store()
    team.ensure(store)
    day = "2026-12-14"
    store.db.execute("INSERT INTO team_flags(day,scope,target,action,seat,reason,created) VALUES(?,?,?,?,?,?,?)",
                     (day, "budget", "futures", "half", "cio", "地缘风险升温", "x"))
    ok, note, size = meeting(store, seats())[0](PROP)
    assert ok and size == 0.5 and "地缘风险升温" in note
    store.db.execute("INSERT INTO team_flags(day,scope,target,action,seat,reason,created) VALUES(?,?,?,?,?,?,?)",
                     (day, "desk", "precious", "pause", "redteam", "交割月流动性", "x"))
    rv, op = meeting(store, seats())
    ok, note, _ = rv(PROP)
    assert not ok and "暂停新开仓" in note and op.seen == []      # paused before any AI call
    other = dict(PROP, symbol="cu2702")                           # other desk unaffected by the pause
    assert meeting(store, seats())[0](other)[0] is True


def test_scoring_and_believability_feed_the_lead():
    store = Store()
    rv, _ = meeting(store, seats())
    rv(PROP)
    bar = IBar("au.c", NOW + timedelta(days=7, hours=1), D("615"), D("616"), D("614"), D("615"), 1)
    store.upsert_ibars("futures_cn", [bar], "1h", "test")
    assert team.score(store, NOW + timedelta(days=8)) == "席位意见评分 4 条"
    b = team.believability(store, "precious")
    assert abs(b["bull"][0] - 0.09) < 1e-9 and abs(b["bear"][0] - 0.36) < 1e-9
    assert "1 次会议" in team.base_rate(store, "futures_cn", "donchian@1h")
    rv, op = meeting(store, seats())
    rv(PROP)
    assert "多方 Brier 0.09" in op.seen[-1][1]


def test_safety_caps_stop_research_first_and_keep_a_trading_reserve():
    store = Store()
    assert roster.caps() == {"day": 5000, "hour": 500, "reserve_day": 1000, "reserve_hour": 100}
    assert roster.caps(600)["reserve_day"] == 120
    assert roster.layer_of("hq", "hq_macro") == roster.layer_of("research", "rules_chain") == "research"
    assert roster.layer_of("futures_cn", "desk_lead") == "trading"
    c = ai.AIClient(store, dict(SET), opener=Script({"": {"x": 1}}))
    now = datetime.now(timezone.utc)
    day, old = now.date().isoformat(), (now - timedelta(hours=3)).isoformat(timespec="seconds")
    store.db.executemany("INSERT INTO ai_calls(ts,day,market,role,model,ok) VALUES(?,?,?,?,?,1)",
                         [(old, day, "hq", "hq_macro", "m")] * 480)         # 600 a day, 120 kept for trading
    try:
        c.chat_json("s", "u", "research", "rules_lead")
        raise AssertionError("research should stop at the trading reserve")
    except ai.AIError as e:
        assert "留给交易决策" in str(e)
    assert c.chat_json("s", "u", "futures_cn", "desk_lead") == {"x": 1}
    store2 = Store()
    c2 = ai.AIClient(store2, dict(SET, ai_daily_calls="5000"), opener=Script({"": {"x": 1}}))
    recent = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    store2.db.executemany("INSERT INTO ai_calls(ts,day,market,role,model,ok) VALUES(?,?,?,?,?,1)",
                          [(recent, day, "futures_cn", "desk_bull", "m")] * 400)
    try:
        c2.chat_json("s", "u", "hq", "hq_cio")
        raise AssertionError("research should stop at 400 an hour")
    except ai.AIError:
        pass
    assert c2.chat_json("s", "u", "futures_cn", "desk_bear") == {"x": 1}
    store2.db.executemany("INSERT INTO ai_calls(ts,day,market,role,model,ok) VALUES(?,?,?,?,?,1)",
                          [(recent, day, "futures_cn", "desk_bull", "m")] * 99)
    try:
        c2.chat_json("s", "u", "futures_cn", "desk_lead")
        raise AssertionError("everything stops at 500 an hour")
    except ai.AIError as e:
        assert "一小时" in str(e)


def test_hq_meeting_writes_memos_flags_and_report_section():
    store = Store()
    ans = {"宏观策略师": {"memo": "中东局势紧张"},
           "红队总监": {"memo": "注意交割", "actions": [{"desk": "precious", "action": "half", "reason": "交割月", "check": "看持仓量"},
                                                {"desk": "nope", "action": "pause", "reason": "x", "check": "y"},
                                                {"desk": "base_metals", "action": "pause", "reason": "没有核对方法", "check": ""}]},
           "首席投资官": {"memo": "期货降一半", "budgets": {"futures": 0.5, "us": 2}},
           "投资经理": {"memo": "照常", "action": "none", "reason": ""},
           "复盘评分官": {"memo": "多方偏乐观"}}
    op = Script(ans)
    out = meetings.run(store, ai.AIClient(store, dict(SET), opener=op), date(2026, 12, 14))
    assert out["status"] == "ok" and out["flags"] == 2
    flags = store.db.execute("SELECT scope, target, action, seat FROM team_flags").fetchall()
    assert flags == [("desk", "precious", "half", "redteam"), ("budget", "futures", "half", "cio")]
    assert len(op.seen) == 3 + 4 + 1                                 # Monday adds the weekly review
    text = "\n".join(meetings.section(store, date(2026, 12, 14)))
    assert "中东局势紧张" in text and "贵金属组半仓" in text and "交割月" in text


def test_meeting_worker_cannot_touch_trading_tables(tmp_path):
    import sqlite3
    store = Store(tmp_path / "f.db")
    team.ensure(store)
    meetings.restrict_worker(store.db)
    store.db.execute("INSERT INTO team_memos VALUES('d','cio','t','b')")
    try:
        store.db.execute("INSERT INTO decisions(ts,market,team,setup,symbol,side,action,mode) VALUES('t','m','t','s','x',1,'a','p')")
        raise AssertionError("must be denied")
    except sqlite3.DatabaseError:
        pass


def test_selection_department_calls_count_as_research():
    from fanren.ai import roster
    assert roster.layer_of("cn_a", "selection:选股总监") == "research"
    assert roster.layer_of("us", "selection:行业研究员·us·科技通信") == "research"
    assert roster.layer_of("futures", "desk_bull") == "trading"
