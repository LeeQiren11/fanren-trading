import json
import sqlite3
from datetime import date, datetime, time, timedelta, timezone

import pytest

from fanren.ai.client import AIClient
from fanren.selection import config, jobs, pit, team
from fanren.store import Store
from tests.test_selection_portfolio import seed, us_plugin

D = date(2026, 6, 30)
SET = {"ai_base_url": "https://relay.example/v1", "ai_model": "m", "ai_key": "sk-test-0000", "ai_daily_calls": "5000"}


class Resp:
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): pass


class Opener:
    """Answers by seat: the forensic seat vetoes S03 with evidence, the red team vetoes S05 with none,
    analysts pass everything citing E1, the director tries a valid, an invalid and an illegal change."""
    def __init__(self, fail=False): self.users, self.fail = [], fail

    def open(self, req, timeout=None):
        if self.fail:
            raise ConnectionError("down")
        user = json.loads(req.data)["messages"][1]["content"]
        self.users.append(user)
        if user.startswith("你是选股总监"):
            ans = {"changes": [{"symbol": "S01", "verdict": "veto", "why": "现金流弱", "evidence": ["E1"]},
                               {"symbol": "S02", "verdict": "veto", "why": "没证据", "evidence": ["E99"]},
                               {"symbol": "S03", "verdict": "pass", "why": "放宽", "evidence": ["E1"]},
                               {"symbol": "NEW1", "verdict": "veto", "evidence": ["E1"]}]}
        elif user.startswith("你是财务排雷员") and "股票：S03" in user:
            ans = {"verdict": "veto", "prob_up": 0.2, "why": "应计异常", "evidence": ["E2", "E404"]}
        elif user.startswith("你是红队") and "股票：S05" in user:
            ans = {"verdict": "veto", "prob_up": 0.3, "why": "感觉不好", "evidence": []}
        else:
            ans = {"verdict": "pass", "prob_up": 0.6, "why": "ok", "evidence": ["E1"]}
        return Resp(json.dumps({"choices": [{"message": {"content": json.dumps(ans, ensure_ascii=False)}}]}).encode())


def setup(n=12):
    s = Store()
    seed(s, n=n)
    pit.add_listing(s, "us", "S04", date(2000, 1, 3), "USD", "t", name="Acme Widgets")
    s.put("selection:scores:us", {"rows": [{"symbol": f"S{i:02d}", "composite": 1 - i / 10, "families": {"value": 0.5}}
                                           for i in range(n)]})
    return s


def cfg(**ai):
    c = config.load()
    return {**c, "ai": {**c["ai"], **ai}}


def run(s, opener, c=None, **kw):
    return team.review_market(s, AIClient(s, dict(SET), opener), c or cfg(), "us", D, **kw)


def test_sixteen_ai_seats_and_sector_desks():
    assert len(team.AI_SEATS) == 16 and len(team.PROGRAM_SEATS) == 5
    assert sum(x.startswith("行业研究员") for x in team.AI_SEATS) == 9
    assert team.seat_for("us", "Information Technology") == "行业研究员·us·科技通信"
    assert team.seat_for("cn_a", "银行") == "行业研究员·cn_a·金融地产公用"
    assert team.seat_for("hk", None) in team.AI_SEATS


def test_evidence_pack_is_numbered_point_in_time_facts():
    s = setup()
    ev = team.evidence(s, "us", "S04", D, config.load()["markets"]["us"], {"composite": 0.4, "families": {"value": 0.5}})
    assert list(ev)[:2] == ["E1", "E2"]
    text = "\n".join(ev.values())
    assert "近四季营收" in text and "程序打分" in text and "Acme Widgets" in text
    later = team.evidence(s, "us", "S04", date(2026, 1, 20), config.load()["markets"]["us"])
    assert "近四季营收" not in "\n".join(later.values())         # the annual report was not out yet


def test_review_vetoes_with_evidence_softens_without_and_director_only_tightens():
    s = setup()
    op = Opener()
    out = run(s, op)
    names = out["names"]
    assert len(names) == 12 and len(op.users) == 12 * 4 + 1
    assert names["S03"]["verdict"] == "veto" and names["S03"]["seat"] == "财务排雷员·us"
    assert names["S03"]["evidence"] == ["E2"]                       # the made-up id is dropped
    assert names["S05"]["verdict"] == "half"                        # a veto with no evidence becomes half
    assert names["S01"]["verdict"] == "veto" and names["S01"]["seat"] == "选股总监"
    assert names["S02"]["verdict"] == "pass"                        # director cited nothing the seats cited
    assert "NEW1" not in names and names["S00"]["verdict"] == "pass"
    assert out["debate"].startswith("未接入")
    rows = s.db.execute("SELECT COUNT(*) FROM sel_ai_verdicts WHERE market='us' AND day=?", (D.isoformat(),)).fetchone()[0]
    assert rows == 48
    assert team.latest(s, "us")["names"]["S03"]["verdict"] == "veto"


def test_anonymous_reviewer_never_sees_name_or_code():
    s = setup()
    op = Opener()
    run(s, op)
    blind = [u for u in op.users if u.startswith("你是匿名复核员")]
    assert len(blind) == 12
    assert all("S0" not in u and "S1" not in u and "Acme" not in u for u in blind)


def test_debate_hook_adds_seats():
    s = setup(n=2)
    out = run(s, Opener(), debate=lambda st, m, sym, ev: [("V2 股票台", "half", 0.4, "估值贵", ["E1"]), ("坏", "maybe", None, "", [])])
    assert out["names"]["S00"]["verdict"] == "half" and "坏" not in out["names"]["S00"]["seats"]
    assert out["debate"] == "已接入"


def test_ai_failure_leaves_the_program_list_standing():
    s = setup(n=3)
    out = run(s, Opener(fail=True))
    assert out["names"] == {} and "3 只股票的 AI 调用全部失败" in out["notes"][0]
    out = team.review_market(s, AIClient(s, {}, Opener()), cfg(), "us", D)
    assert out["names"] == {} and out["notes"] == ["AI 未配置，名单只用程序结果"]


def test_budget_caps_the_day_and_warns_at_eighty_percent():
    s = setup()
    out = run(s, Opener(), cfg(calls_per_day=10))
    assert len(out["names"]) == 2 and "AI 次数到上限" in out["notes"][0]
    n = s.db.execute("SELECT COUNT(*) FROM ai_calls WHERE role LIKE 'selection:%'").fetchone()[0]
    assert n == 10
    assert team.Budget(10, 1500, 0.8).warning(s).startswith("选股 AI 调用已用今日 10/10")
    assert team.Budget(400, 1500, 0.8).warning(s) == ""


def test_alert_list_shows_the_budget_warning(monkeypatch):
    from fanren import alerts
    s = setup()
    run(s, Opener(), cfg(calls_per_day=10))
    monkeypatch.setattr(team, "budget_of", lambda c: team.Budget(10, 1500, 0.8))
    alerts.check(s, datetime.now(timezone.utc))
    row = s.db.execute("SELECT reason FROM alerts WHERE kind='selection:ai_budget'").fetchone()
    assert row[0].startswith("选股 AI 调用已用今日 10/10")


def test_settle_scores_verdicts_and_downgrades_a_seat_whose_vetoes_do_not_help():
    s = Store()
    ds = seed(s, n=4)
    pit.add_index(s, "us", "SPX", [(d, 100.0) for d in ds], "t")
    day0 = ds[10]
    team.ensure(s)
    for i, (sym, seat, verdict) in enumerate([("S00", "差席", "veto"), ("S01", "差席", "veto"), ("S02", "差席", "veto"),
                                              ("S03", "好席", "pass")]):
        s.db.execute("INSERT INTO sel_ai_verdicts(market,day,symbol,seat,verdict,prob_up,why,evidence,px,bench)"
                     " VALUES('us',?,?,?,?,0.9,'','[]',40.0,100.0)", (day0.isoformat(), sym, seat, verdict))
    assert team.settle(s, "us", ds[40], "SPX") == 4                  # 20-day results only; 60 days have not passed
    assert team.settle(s, "us", ds[-1], "SPX") == 4
    out60 = s.db.execute("SELECT out60 FROM sel_ai_verdicts WHERE symbol='S00'").fetchone()[0]
    assert out60 == pytest.approx(50 / 40 - 1)
    rep = team.seat_report(s, min_vetoes=3)
    assert rep["差席"]["vetoes"] == 3 and rep["差席"]["downgrade"] is True and rep["差席"]["brier"] == pytest.approx(0.01)
    assert team.downgraded_seats(s, 100) == set()                    # not enough vetoes yet at the real bar


def test_downgraded_seat_veto_counts_as_half(monkeypatch):
    s = setup(n=4)
    monkeypatch.setattr(team, "downgraded_seats", lambda st, n: {"财务排雷员·us"})
    out = run(s, Opener())
    assert out["names"]["S03"]["verdict"] == "half" and out["downgraded"] == ["财务排雷员·us"]


def test_selection_job_reads_recent_team_verdicts_only():
    s = setup(n=6)
    run(s, Opener())
    assert jobs._verdicts(s, "us", D)["S03"] == "veto"
    assert jobs._verdicts(s, "us", D + timedelta(days=11)) == {}


class Runner:
    def __init__(self, s, p): self.store, self.plugins, self.db_path = s, {"us": p}, "/tmp/x.db"


def test_team_starts_on_last_trading_day_of_week_in_its_own_process():
    s, p, cmds = setup(n=2), us_plugin(), []
    assert "不是本周最后一个交易日" in jobs.start_team(Runner(s, p), "us", date(2026, 7, 9), cmds.append)
    assert jobs.start_team(Runner(s, p), "us", date(2026, 7, 10), cmds.append) == "AI 选股部已启动（独立进程）"
    assert cmds[0][2:] == ["fanren.selection.team", "--db", "/tmp/x.db", "--day", "2026-07-10", "--market", "us"]
    assert "还没有选股分数" in jobs.start_team(Runner(Store(), p), "us", date(2026, 7, 10), cmds.append)


def test_runner_has_weekly_team_jobs(tmp_path):
    from fanren.run import Runner as R
    r = R(Store(tmp_path / "x.sqlite"), tmp_path)
    js = [j for j in r.jobs() if j.name.endswith(".selection_team")]
    assert sorted(j.name for j in js) == ["cn_a.selection_team", "hk.selection_team", "us.selection_team"]
    assert all(j.at == time(17, 40) for j in js)


def test_worker_may_write_only_its_own_tables(tmp_path):
    s = Store(tmp_path / "w.sqlite")
    team.ensure(s)
    AIClient(s, dict(SET))
    team.restrict_worker(s.db)
    s.db.execute("INSERT INTO sel_ai_verdicts(market,day,symbol,seat,verdict,evidence) VALUES('us','2026-06-30','A','x','pass','[]')")
    with pytest.raises(sqlite3.DatabaseError):
        s.put("selection:paper:us", {})
    with pytest.raises(sqlite3.DatabaseError):
        s.db.execute("DELETE FROM sel_prices")
