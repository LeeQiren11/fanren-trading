"""Research centre (V2 supplement): world-system rules group, level-5 event cuts, roster of the new groups."""
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from fanren.ai import client as ai
from fanren.ai import meetings, risk_events, roster, rules_lab
from fanren.core.matcher import Fill
from fanren.data.futures import IBar
from fanren.markets.base import Fees
from fanren.research import desk as research_desk
from fanren.research import sources
from fanren.store import Store
from test_ai_team_v2 import SET, Script
from test_v15_restart import NOW, SYMBOL, desk

PAPER_KEY = "pos:futures_cn:paper:fixture:" + SYMBOL
EVENTS = ["2001-09-11", "2003-03-20", "2011-02-21", "2014-06-12", "2019-09-16", "2022-02-24"]


def oil_store(jump=3.0):
    """WTI daily closes rising after each event day, flat otherwise."""
    store = Store()
    sources.ensure(store)
    research_desk.ensure(store)
    rows, px, day = [], 50.0, date(2001, 1, 2)
    events = {date.fromisoformat(e) for e in EVENTS}
    while day < date(2023, 1, 1):
        if day.weekday() < 5:
            if day in events:
                px *= 1 + jump / 100
            rows.append(("world", "WTI", day.isoformat(), str(px), str(px), str(px), str(px), 0, "test"))
        day += timedelta(days=1)
    store.db.executemany("INSERT INTO research_bars VALUES(?,?,?,?,?,?,?,?,?)", rows)
    return store


TARGET = [{"market": "world", "symbol": "WTI", "side": 1, "horizon_days": 5}]


def test_event_study_and_program_grade():
    store = oil_store()
    stats = rules_lab.event_study(store, TARGET, EVENTS)
    h5 = stats["world:WTI:1"]["h5"]
    assert h5["n"] == 6 and h5["hit"] == 1.0 and h5["mean"] == pytest.approx(3.0, abs=0.01)
    assert rules_lab.grade_of(stats, TARGET) == 3                     # 6 cases: verified, not yet grade 4
    short = rules_lab.event_study(store, TARGET, EVENTS[:2])
    assert rules_lab.grade_of(short, TARGET) == 1
    flat = rules_lab.event_study(oil_store(jump=0.0), TARGET, EVENTS)
    assert rules_lab.grade_of(flat, TARGET) == 2                      # enough cases, no edge: stays a draft


def test_save_rule_validates_and_the_program_sets_status():
    store = oil_store()
    rules_lab.ensure(store)
    allowed = {("world", "WTI")}
    base = {"title": "中东供应冲击油价上涨", "event_type": "中东战争", "targets": TARGET, "cases": EVENTS,
            "failure": "美国页岩油快速增产", "bear_view": "样本只有六次", "grade": 5, "status": "verified"}
    assert rules_lab.save_rule(store, "霍尔木兹", {**base, "failure": ""}, allowed, date(2026, 12, 19)) is None
    assert rules_lab.save_rule(store, "霍尔木兹", {**base, "targets": [{"market": "us", "symbol": "XOM", "side": 1}]},
                               allowed, date(2026, 12, 19)) is None
    code = rules_lab.save_rule(store, "霍尔木兹", base, allowed, date(2026, 12, 19))
    grade, status = store.db.execute("SELECT grade, status FROM world_rules WHERE code=?", (code,)).fetchone()
    assert code == "R-0001" and (grade, status) == (3, "verified")          # AI's "grade 5" ignored
    store.db.execute("DELETE FROM research_bars WHERE day>'2019-01-01'")
    assert rules_lab.reverify(store) == ["R-0001 已验证→草稿（等级 3→2）"]
    assert rules_lab.lookup(store, "伊朗与以色列爆发中东战争")[0]["code"] == "R-0001"
    assert rules_lab.retire(store, code, "失效") and not rules_lab.lookup(store, "中东战争")


def test_precursor_warning_goes_to_the_morning_report_only():
    store = oil_store()
    rules_lab.ensure(store)
    rule = {"title": "油价急涨预示通胀交易", "event_type": "供应冲击", "targets": TARGET, "cases": EVENTS,
            "failure": "x", "bear_view": "y",
            "precursors": [{"market": "world", "symbol": "WTI", "metric": "change", "days": 5, "op": ">", "value": 2,
                            "note": "五天涨超 2%"},
                           {"market": "world", "symbol": "WTI", "metric": "bogus", "days": 5, "op": ">", "value": 2}]}
    rules_lab.save_rule(store, "供应冲击", rule, {("world", "WTI")}, date(2023, 1, 1))
    assert len(json.loads(store.db.execute("SELECT precursors FROM world_rules").fetchone()[0])) == 1
    assert rules_lab.check_precursors(store, date(2022, 2, 25))                 # day after a 3% jump
    assert not rules_lab.check_precursors(store, date(2022, 6, 1))
    text = "\n".join(rules_lab.section(store, date(2022, 2, 25)))
    assert "世界体系规则库" in text and "R-0001" in text and "草稿只是提示" in text


def test_weekly_topic_independent_seats_program_grade_and_idea_queue():
    store = oil_store()
    rules_lab.ensure(store)
    answers = {
        "本周最值得做": {"topics": [{"topic": "霍尔木兹海峡封锁", "why": "油运咽喉"}]},
        "因果链推演员": {"chains": [{"steps": ["封锁", "油运中断", "油价涨"],
                                     "assets": [{"market": "world", "symbol": "WTI", "side": 1, "horizon_days": 5},
                                                {"market": "nowhere", "symbol": "X", "side": 1}]}]},
        "历史案例研究员": {"cases": [{"day": d, "event": "冲突"} for d in EVENTS]},
        "博弈与利益分析员": {"players": "伊朗、美国", "endgames": [{"outcome": "短期封锁", "p": 0.3,
                                                              "winners": "产油国", "losers": "进口国"}]},
        "统计验证员。": {"reading": "六次全涨", "weak_points": "样本少"},
        "你是规则反方": {"objections": ["页岩油改变了反应"], "verdict": "keep", "why": "仍有效"},
        "写进规则库的最后决定人": {"rules": [{"title": "海峡封锁油价短期上涨", "event_type": "航运咽喉中断",
                                       "targets": TARGET, "cases": EVENTS, "failure": "封锁一周内解除",
                                       "bear_view": "页岩油削弱反应",
                                       "rule_idea": {"market": "futures_cn", "setup": "donchian", "period": "4h",
                                                     "params": {}, "why": "地缘冲击后的突破"}}]},
    }
    op = Script(answers)
    c = ai.AIClient(store, dict(SET, ai_daily_calls="5000"), opener=op)
    meetings.restrict_worker(store.db, rules_lab.TABLES)
    out = rules_lab.run_weekly(store, c, date(2026, 12, 19))
    assert out["status"] == "ok" and out["rules"] == ["R-0001"]
    asked = [k for k, _ in op.seen]
    assert asked == ["本周最值得做", "因果链推演员", "历史案例研究员", "博弈与利益分析员", "统计验证员。", "你是规则反方",
                     "写进规则库的最后决定人"]
    for _, user in op.seen[1:4]:                                  # chain, cases, game: none sees another
        assert "油运中断" not in user and "2019-09-16" not in user and "产油国" not in user
    assert '"n": 6' in op.seen[4][1]                              # the stats seat reads the program's numbers
    assert store.db.execute("SELECT status FROM world_rules").fetchone()[0] == "verified"
    assert store.db.execute("SELECT count(*) FROM research_ideas").fetchone()[0] == 1
    assert {r for (r,) in store.db.execute("SELECT role FROM ai_calls")} >= {"rules_lead", "rules_bear"}
    with pytest.raises(sqlite3.DatabaseError):                     # the worker can not touch trading tables
        store.db.execute("INSERT INTO decisions(ts,market,team,setup,symbol,side,action,mode,reason) "
                         "VALUES('t','m','t','s','x',1,'a','paper','r')")


def test_inactive_groups_and_unconfigured_ai_make_no_call():
    store = oil_store()
    op = Script({})
    assert rules_lab.run_weekly(store, ai.AIClient(store, {}, opener=op), date(2026, 12, 19))["status"] == "skipped"
    assert not roster.research_active("outlook") and not roster.research_active("psych")


SRC2 = [{"publisher": "Reuters", "url": "https://www.reuters.com/a", "verified": True},
        {"publisher": "AP", "url": "https://apnews.com/b", "verified": True}]


def test_level_five_needs_two_independent_verified_sources():
    store = Store()
    one = [SRC2[0], {"publisher": "reuters", "url": "https://uk.reuters.com/c", "verified": True}]
    assert risk_events.independent_sources(one) == 1
    assert risk_events.independent_sources([SRC2[0], {**SRC2[1], "verified": False}]) == 1
    r = risk_events.raise_event(store, 5, "海峡封锁", ["futures_cn:au"], one, "单一来源", now=NOW)
    assert r["level"] == 4 and "两个独立来源" in r["note"]
    r = risk_events.raise_event(store, 5, "海峡封锁", ["futures_cn:au", "nowhere:x"], SRC2, "已证实", now=NOW)
    assert r["level"] == 5 and r["targets"] == ["futures_cn:au"]
    assert r["expires"] == "2026-12-10T23:00:00+00:00"           # next 07:00 Beijing HQ meeting
    assert risk_events.blocks(store, "futures_cn", "au", NOW + timedelta(hours=1))
    assert not risk_events.blocks(store, "futures_cn", "cu", NOW)
    assert not risk_events.blocks(store, "futures_cn", "au", NOW + timedelta(days=1))
    with pytest.raises(ValueError):
        risk_events.raise_event(store, 5, "x", [], SRC2, "", now=NOW)


def _paper_position(store, qty):
    d = desk(store)
    store.record_fill("futures_cn", Fill(d.inst(SYMBOL), "buy", qty, D("600"), Fees()), "paper", "fixture",
                      ts=NOW - timedelta(hours=2))
    store.put(PAPER_KEY, {"symbol": SYMBOL, "mode": "paper", "tag": "fixture", "side": 1, "stop": "590", "take": None,
                          "setup": "fixture", "team": "1h", "opened": NOW.isoformat(), "checked": NOW.isoformat(),
                          "entry": "600", "protected_qty": qty})
    return d


def test_level_five_halves_paper_position_once_and_blocks_entries():
    store = Store()
    d = _paper_position(store, 5)
    risk_events.raise_event(store, 5, "海峡封锁", ["futures_cn:au"], SRC2, "已证实", now=NOW - timedelta(minutes=5))
    d.cycle(NOW)
    pend = store.get("pending:futures_cn")
    assert [(o["kind"], o["reduce_qty"]) for o in pend] == [("close", 3)]
    history = [IBar(SYMBOL, NOW, *(D(n) for n in ("600", "601", "599", "600")), 80),
               IBar(SYMBOL, NOW + timedelta(hours=1), *(D(n) for n in ("600", "601", "599", "600")), 80)]
    d = desk(store)
    d.feed.signal_1h = d.feed.contract_1h = lambda _: history
    d.cycle(NOW + timedelta(hours=1))
    d.cycle(NOW + timedelta(hours=1))                             # same event: never a second cut
    fills = store.load_fills("futures_cn", "paper")
    assert [(f[2], f[3]) for f in fills] == [("buy", 5), ("sell", 3)]
    assert store.get(PAPER_KEY)["protected_qty"] == 2 and store.get(PAPER_KEY)["stop"] == "590"
    assert not store.get("pending:futures_cn")
    assert store.db.execute("SELECT qty_before, qty_cut FROM risk_event_cuts").fetchall() == [(5, 3)]
    d._queue(dict(symbol=SYMBOL, mode="paper", tag="new", team="1h", setup="fixture", kind="open", side=1,
                  ref="600", stop="596", after=NOW.isoformat()), NOW + timedelta(hours=1))
    assert not store.get("pending:futures_cn")
    assert store.db.execute("SELECT action, reason FROM decisions WHERE action='风控拒绝'").fetchone()[1].startswith("重大事件")
    risk_events.raise_event(store, 5, "海峡封锁", ["futures_cn:au"], SRC2, "再次确认", now=NOW + timedelta(hours=1))
    d.cycle(NOW + timedelta(hours=1))
    assert store.db.execute("SELECT count(*) FROM risk_event_cuts").fetchone()[0] == 1
    text = "\n".join(risk_events.section(store, NOW.date()))
    assert "5 手减 3 手" in text


def test_one_lot_is_closed_and_shadow_is_untouched():
    store = Store()
    d = _paper_position(store, 1)
    store.record_fill("futures_cn", Fill(d.inst(SYMBOL), "buy", 2, D("600"), Fees()), "shadow", "fixture",
                      ts=NOW - timedelta(hours=2))
    store.put("pos:futures_cn:shadow:fixture:" + SYMBOL, {**store.get(PAPER_KEY), "mode": "shadow", "protected_qty": 2})
    risk_events.raise_event(store, 5, "海峡封锁", ["futures_cn:au"], SRC2, "已证实", now=NOW - timedelta(minutes=5))
    d.cycle(NOW)
    assert [(o["mode"], o["reduce_qty"]) for o in store.get("pending:futures_cn")] == [("paper", 1)]


def test_roster_public_lists_the_research_centre_and_caps():
    r = roster.public()
    assert r["tiers"][1] == "研究中心" and r["budget"]["hour"] == 500 and r["program_seats"] == 15 * 3 + 2
    assert [s["id"] for s in r["research"][0]["seats"]][0] == "rules_lead"
