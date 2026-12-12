"""AI research team: evidence ids and sources, two-round debate, head verdict, 7-day scoring,
worker write limits, morning meeting / learning / mail / X draft."""
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from fanren.ai.client import AIError
from fanren.data.futures import IBar
from fanren.research import desk, morning, sources
from fanren.store import Store

DAY = date(2026, 12, 14)
NOW = datetime(2026, 12, 13, 23, 30, tzinfo=timezone.utc)
CFG = {"markets": {"us": {"anchor": "SPY", "watch": ["SPY"]}, "futures_cn": {"anchor": "au.c", "watch": ["au.c"]},
                   "cn_a": {"anchor": "600519", "watch": ["600519"]}},
       "sources": {"yfinance": {"enabled": True, "research_only": True, "licence": "Apache-2.0"}},
       "outputs": {"learning_dir": "learning", "email": True, "x_account": ""}}


class Frame:
    def __init__(self, rows):
        self.rows = rows

    def iterrows(self):
        return iter(self.rows)

    def to_dict(self, _):
        return self.rows


class FakeYF:
    class Ticker:
        def __init__(self, sym):
            self.sym = sym

        def history(self, **_):
            d0 = date(2026, 6, 1)
            return Frame([(d0 + timedelta(days=i), {"Open": 500 + i, "High": 502 + i, "Low": 499 + i, "Close": 501 + i,
                                                    "Volume": 1000}) for i in range(120)])


def seed(store):
    sources.refresh(store, CFG, DAY, libs={"yfinance": FakeYF})
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    store.upsert_ibars("futures_cn", [IBar("au.c", t0 + timedelta(hours=i), Decimal(600 - i * 0.1), Decimal(601 - i * 0.1),
                                           Decimal(599 - i * 0.1), Decimal("600") - Decimal(i) / 10, 100, 1000, None)
                                      for i in range(200)], "1h", "test")
    sources.kv_put(store, "fin:cn_a:600519", {"period": "2026-09-30", "raw": {"净利润率": "52.3", "资产负债率": "19.1"},
                                              "source_id": sources.record(store, "akshare", "MIT", "cn_a", "600519",
                                                                          "financials", "stock_financial_abstract_ths", True, 1)})


class Model:
    configured = True
    settings = {"ai_model": "offline"}

    def __init__(self):
        self.roles = []

    def chat_json(self, system, user, market, role):
        self.roles.append(role)
        assert market == "research" and "不能下单" in system
        if role in ("行情分析员", "基本面分析员"):
            return {"findings": [{"claim": "美股在 20 日均线上方", "evidence": ["M:us:SPY"]},
                                 {"claim": "编造的结论", "evidence": ["Z:nope"]},
                                 {"claim": "茅台净利率高", "evidence": ["F:cn_a:600519"]}]}
        if role.endswith("研究员"):
            if role == "空方研究员" and "对方上一轮" in user:
                assert "美股" in user
            return {"args": [{"claim": role + "论点", "evidence": ["M:futures_cn:au.c"]}, {"claim": "无编号", "evidence": []}]}
        assert role == "研究主管"
        return {"headline": "美股偏强，黄金走弱", "markets": [
            {"market": "us", "bias": "bull", "confidence": 4, "p_up_7d": 0.7, "claim": "趋势向上", "evidence": ["M:us:SPY"]},
            {"market": "futures_cn", "bias": "bear", "confidence": 3, "p_up_7d": 0.3, "claim": "金价下行", "evidence": ["M:futures_cn:au.c"]},
            {"market": "cn_a", "bias": "bull", "confidence": 5, "p_up_7d": 0.9, "claim": "没证据", "evidence": []}],
            "points": [{"claim": "美股强", "market": "us", "evidence": ["M:us:SPY"]}],
            "risks": [{"claim": "金价跌", "market": "futures_cn", "evidence": ["M:futures_cn:au.c"]}],
            "bull_best": "趋势", "bear_best": "回撤",
            "rule_idea": {"market": "futures_cn", "setup": "donchian", "period": "4h", "params": {"n": 30}, "why": "突破"},
            "x_post": "美股偏强 +3.2% 见 https://x.com/a #美股", "x_post_en": "US strong @someone"}


def test_report_cites_evidence_and_sources():
    s = Store()
    seed(s)
    m = Model()
    out = desk.run(s, m, CFG, DAY, NOW)
    assert out["status"] == "ok"
    assert m.roles == ["行情分析员", "基本面分析员", "多方研究员", "空方研究员", "多方研究员", "空方研究员", "研究主管"]
    rep = desk.latest(s, DAY)
    views = {v["market"]: v for v in rep["report"]["markets"]}
    assert views["us"]["bias"] == "bull" and views["futures_cn"]["bias"] == "bear"
    assert views["cn_a"]["bias"] == "neutral" and views["cn_a"]["p_up_7d"] == 0.5     # no evidence -> neutral
    assert rep["report"]["dropped_claims"] >= 6
    body = rep["body"]
    assert "〔M:us:SPY〕" in body and "编造" not in body
    assert "yfinance（Apache-2.0）" in body and "Ticker(SPY)" in body                    # traceable source
    assert "https" not in rep["x_zh"] and "#" not in rep["x_zh"] and "%" not in rep["x_zh"] and "@" not in rep["x_en"]
    assert "donchian@4h" in rep["report"]["rule_idea"]
    assert s.db.execute("SELECT count(*) FROM research_scores WHERE day=?", (DAY.isoformat(),)).fetchone()[0] == 2
    # research data never lands in the trading tables
    assert s.db.execute("SELECT count(*) FROM bars").fetchone()[0] == 0


def test_ai_missing_or_failing():
    s = Store()
    seed(s)

    class Off:
        configured = False
    assert desk.run(s, Off(), CFG, DAY, NOW)["status"] == "skipped"

    class Broken(Model):
        def chat_json(self, *a):
            raise AIError("HTTP 500")
    assert desk.run(s, Broken(), CFG, DAY, NOW)["status"] == "failed"
    assert desk.latest(s, DAY) is None


def test_scoring_after_seven_days():
    s = Store()
    seed(s)
    desk.run(s, Model(), CFG, DAY, NOW)
    assert desk.score(s, CFG, NOW + timedelta(days=3)) == 0
    later = datetime(2026, 12, 21, 1, tzinfo=timezone.utc)
    s.db.execute("INSERT INTO research_bars VALUES('us','SPY','2026-12-20','700','700','700','700',1,'test')")
    s.upsert_ibars("futures_cn", [IBar("au.c", later - timedelta(hours=2), *(Decimal("500"),) * 4, 1, 1, None)], "1h", "t")
    assert desk.score(s, CFG, later) == 2
    rec = desk.track(s)
    assert rec["scored"] == 2 and rec["hit_rate"] == 1.0
    us = s.db.execute("SELECT hit, brier FROM research_scores WHERE market='us'").fetchone()
    assert us[0] == 1 and abs(us[1] - 0.09) < 1e-9


def test_worker_cannot_touch_trading_tables():
    s = Store()
    desk.ensure(s)
    desk.restrict_worker(s.db)
    desk.ensure(s)
    for q in ("UPDATE fills SET qty=1", "INSERT INTO kv VALUES('a','1','x')", "INSERT INTO bars(market) VALUES('x')",
              "CREATE TABLE evil(x)", "DROP TABLE trials", "DELETE FROM decisions"):
        with pytest.raises(sqlite3.DatabaseError):
            s.db.execute(q)
    sources.kv_put(s, "ok", 1)
    assert sources.kv_get(s, "ok") == 1


def test_idea_must_use_known_setup():
    s = Store()
    desk.ensure(s)
    assert desk.queue_idea(s, {"market": "futures_cn", "setup": "magic", "period": "1h"}, DAY) is None
    assert desk.queue_idea(s, {"market": "us", "setup": "donchian"}, DAY) is None
    assert desk.queue_idea(s, {"market": "comex", "setup": "vegas", "period": "4h", "params": {"fast": "x"}}, DAY) is None
    assert desk.queue_idea(s, {"market": "us", "setup": "trend_ma", "params": {"n": 50}}, DAY)
    assert desk.queue_idea(s, {"market": "us", "setup": "trend_ma", "params": {"n": 50}}, DAY) is None   # duplicate


def test_failed_source_is_recorded_not_raised():
    s = Store()

    class Bad:
        class Ticker:
            def __init__(self, _):
                raise ConnectionError("rate limited")
    lines = sources.refresh(s, CFG, DAY, libs={"yfinance": Bad})
    assert "失败 ConnectionError" in lines[0]
    assert s.db.execute("SELECT ok, detail FROM research_sources").fetchone() == (0, "ConnectionError")
    bad = {**CFG, "sources": {"yfinance": {"enabled": True, "research_only": False}}}
    assert "research_only" in sources.refresh(s, bad, DAY, libs={"yfinance": FakeYF})[0]


def test_morning_meeting_learning_mail_and_x(tmp_path):
    s = Store()
    seed(s)
    desk.run(s, Model(), CFG, DAY, NOW)
    s.record_equity("futures_cn", DAY - timedelta(days=1), Decimal("2999980"))
    sent = []

    class SMTP:
        def __init__(self, host, port):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def login(self, u, p):
            assert p == "pw"

        def send_message(self, msg):
            sent.append(msg)

    out = morning.meeting(s, tmp_path, CFG, DAY, settings={}, smtp_factory=SMTP)
    assert "X 账号未定" in out and "发信未配置" in out
    body = s.db.execute("SELECT body FROM meetings WHERE day=?", (DAY.isoformat(),)).fetchone()[0]
    assert body.index("AI 投研团队汇报") < body.index("各市场情况") and "2999980" in body
    learn = (tmp_path / "learning" / f"{DAY}.md").read_text()
    assert "2999980" not in learn and "证据与来源" in learn                       # no account numbers
    assert "美股偏强" in (tmp_path / "learning" / "index.md").read_text()
    x = s.db.execute("SELECT status, body FROM outbox WHERE channel='x'").fetchone()
    assert x[0] == "needs_account" and json.loads(x[1])["position"] == "after_morning_brief"
    assert s.db.execute("SELECT status FROM outbox WHERE channel='email'").fetchone()[0] == "held"

    mail = {"mail_host": "smtp.example", "mail_port": "465", "mail_user": "u", "mail_pass": "pw",
            "mail_from": "a@example.com", "mail_to": "b@example.com"}
    cfg = {**CFG, "outputs": {**CFG["outputs"], "x_account": "research-account"}}
    out = morning.meeting(s, tmp_path, cfg, DAY, settings=mail, smtp_factory=SMTP)
    assert "早报已发出" in out and len(sent) == 1
    assert sent[0].get_content().index("AI 投研团队") < sent[0].get_content().index("各市场情况")
    assert s.db.execute("SELECT status, account FROM outbox WHERE channel='x'").fetchone() == ("ready", "research-account")
    assert "无需发送" == morning.send_mail(s, DAY, mail, SMTP)                     # never sent twice


def test_meeting_without_report_still_runs(tmp_path):
    s = Store()
    out = morning.meeting(s, tmp_path, CFG, DAY, settings={})
    assert "早会已记录" in out
    body = s.db.execute("SELECT body FROM meetings").fetchone()[0]
    assert "今天没有研究报告" in body


def test_runner_registers_research_jobs(tmp_path):
    from fanren.run import Runner
    r = Runner(Store(), tmp_path, feeds={"futures_cn": None, "comex": None})
    names = {j.name: j for j in r.jobs()}
    assert names["research.desk"].at < names["research.meeting"].at
    assert names["research.desk"].plugin.market_id == "cn_a"
