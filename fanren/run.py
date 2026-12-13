"""The trading service: one process, a loop every minute (systemd unit fanren-runner).

- hourly, 3 minutes after each hour: one futures desk cycle per futures market (data, pending orders,
  stops, rolls, signals, equity). Errors are recorded per market and never stop the loop;
- daily (scheduler, by each market's trading calendar): preflight before the session, contract
  roll check after the China close, end-of-day equity, official China holiday calendar refresh.

    python3 -m fanren.run --db /opt/fanren/data/fanren.db
    python3 -m fanren.run --once        # one cycle now, print the report (for checks)
"""
from __future__ import annotations

import argparse
import time as _time
import traceback
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from .core import preflight
from .core.scheduler import Job, tick
from .data import cn_calendar
from .markets import load_market
from .store import Store
from .trading.futures_desk import FuturesDesk, load_paper, real_feed

FUTURES = ("futures_cn", "comex")


class Runner:
    def __init__(self, store: Store, data_dir: Path, feeds: dict | None = None, db_path: Path | None = None):
        self.store, self.data_dir = store, data_dir
        self.db_path = db_path or data_dir / "fanren.db"
        self.cfg = load_paper()
        self.plugins = {m: load_market(m) for m in (*FUTURES, "cn_a", "hk", "us")}
        self.feeds = feeds or {m: real_feed(m, self.cfg) for m in FUTURES}
        self.apply_calendars()

    # ---- calendars ---------------------------------------------------------------------------
    def apply_calendars(self) -> None:
        for m, p in self.plugins.items():
            if m in ("cn_a", "hk", "us"):
                p.cfg["early_closes"] = self.store.get(f"early_closes:{m}", {})
            for y in (date.today().year, date.today().year + 1):
                days = self.store.get(f"holidays:{m}:{y}")
                if days is not None:
                    p.apply_calendar(y, [date.fromisoformat(x) for x in days])

    def refresh_cn_calendar(self, today: date) -> str:
        out = []
        for y in (today.year, today.year + 1):
            if self.store.get(f"holidays:futures_cn:{y}") is not None:
                continue
            try:
                days = cn_calendar.year_holidays(y)
            except Exception as e:      # next year is published in December; keep trying daily
                out.append(f"{y} 未取到：{type(e).__name__}")
                continue
            for m in ("futures_cn", "cn_a"):
                self.store.put(f"holidays:{m}:{y}", [x.isoformat() for x in days])
            out.append(f"{y} 休市日 {len(days)} 天")
        self.apply_calendars()
        return "；".join(out) or "已是最新"

    # ---- desks ---------------------------------------------------------------------------------
    def desk(self, m: str, now: datetime | None = None) -> FuturesDesk:
        p = self.plugins[m]
        today = (now or datetime.now(timezone.utc)).astimezone(p.tz).date()
        pre = self.store.job_status(f"{m}.preflight", today)
        from .ai import roster
        from .ai.futures_team import make_reviewer
        from .rules.setups_futures import SETUPS
        if roster.settings().get("reviewer", "desk_meeting") == "desk_meeting":
            from .ai.team import make_desk_reviewer as make_reviewer    # V2: four-seat single-product desk meeting
        reviewer = make_reviewer(self.store, m, policy=self.cfg["futures"].get("manager_policy", "optional"), family_of=lambda s: SETUPS[s][1] if s in SETUPS else "trend")
        return FuturesDesk(self.store, m, self.feeds[m], self.cfg, plugin=p, paper_allowed=pre == "ok",
                           reviewer=reviewer, require_portfolio=True)

    def hourly(self, now: datetime) -> None:
        hour = now.replace(minute=0, second=0, microsecond=0)
        if now.minute < 3:
            return
        if members := self.cfg.get("portfolio", {}).get("accounts"):
            from .core.valuation import refresh
            from .core.risk import RiskLimits
            try:
                limits = RiskLimits.load()
            except (OSError, ValueError, ArithmeticError, TypeError, KeyError) as exc:
                self.store.put("portfolio_assessment", dict(valid=False, cut=now.isoformat(), error=type(exc).__name__))
            else:
                refresh(self.store, self.data_dir / "portfolio-marks.json", members, now,
                        self.cfg["futures"].get("valuation_max_age_seconds"), limits)
        self.apply_broker_crosscheck(now)
        for m in FUTURES:
            key = f"cycle:{m}"
            last = self.store.get(key, {})
            if last.get("hour") == hour.isoformat():
                continue
            try:
                detail = self.desk(m, now).cycle(now)
                status = "ok"
            except Exception as e:
                detail, status = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", "failed"
            self.store.put(key, {"hour": hour.isoformat(), "status": status, "detail": detail[:2000],
                                 "at": now.isoformat(timespec="seconds")})

    def preflight_fn(self, m: str):
        p = self.plugins[m]

        def fresh(plugin, day):
            clock = time(8, 40) if m == "futures_cn" else time(8)
            cut = datetime.combine(day, clock, plugin.tz).astimezone(timezone.utc)
            previous = plugin.prev_trading_day(day)
            missing = []
            for product in self.cfg[m]["products"]:
                row = self.store.db.execute(
                    "SELECT max(ts) FROM ibars WHERE market=? AND symbol=? AND period='1h' AND ts<=?",
                    (m, product+".c", cut.isoformat())).fetchone()
                if not row[0] or datetime.fromisoformat(row[0]).astimezone(plugin.tz).date() < previous:
                    missing.append(product)
            return preflight.CheckResult("data_fresh", not missing, "缺前交易日行情：" + ",".join(missing)
                                         if missing else "各品种行情覆盖前交易日")

        def run(day: date) -> str:
            rep = preflight.run(p, day, [preflight.holidays_covered, fresh, preflight.disk_free(self.data_dir, 2.0)])
            text = "；".join(f"{r.key}:{'通过' if r.passed else '未通过'} {r.detail}" for r in rep.results)
            if not rep.passed:
                raise RuntimeError("预检未通过：" + text)
            return text
        return run

    def apply_broker_crosscheck(self, now: datetime) -> None:
        """Compare the valuation file and paper book with a recorded Saxo SIM snapshot.

        The snapshot is read from disk. This method does not contact Saxo and does not
        treat the snapshot as an end-of-day confirmation.
        """
        spec = (self.cfg.get("portfolio") or {}).get("broker_crosscheck")
        if not spec:
            return
        from .core.broker_crosscheck import apply_snapshot

        def book_for(market, link):
            return self.desk(market, now).paper_book(link["account"], link["broker_currency"], link.get("fx"))

        apply_snapshot(self.store, self.data_dir, spec, now, book_for)

    def statements(self, market, day):
        import json
        from .core.reconciliation import reconcile_day
        folder = self.data_dir / "statements" / market / day.isoformat()
        if not folder.is_dir() or not (files := sorted(folder.glob("*.json"))):
            raise ValueError("缺少独立日终对账单")
        results = [reconcile_day(self.store, market, day, json.loads(path.read_text())) for path in files]
        if not all(row["matched"] for row in results):
            raise ValueError("独立日终对账存在差异")
        return f"已核对 {len(results)} 份独立账户成交流水"

    def jobs(self) -> list[Job]:
        cn, cx = self.plugins["futures_cn"], self.plugins["comex"]
        desk_cn = lambda: self.desk("futures_cn")

        def rolls(day: date) -> str:
            d = desk_cn()
            from .trading.futures_desk import CycleReport
            rep = CycleReport()
            for p in d.products:
                d.update_roll(p, day, rep)
            return str(rep)

        def research(m: str):
            def fn(day: date) -> str:
                key = f"research:{m}"
                if self.store.get(key) == day.strftime("%Y-%m"):
                    return "本月已跑"
                from .research.futures_gates import report
                out = report(self.store, m, list(self.cfg[m]["products"]), day)
                if "历史不够" not in out or "@" in out:
                    self.store.put(key, day.strftime("%Y-%m"))
                return out
            return fn

        from .trading.equity_desk import run_day
        equity_jobs = [Job(m + ".shadow", self.plugins[m], time(17, 5),
                           lambda day, p=self.plugins[m]: run_day(self.store, p, day), catch_up=True)
                       for m in ("cn_a", "hk", "us")]
        statement_jobs = [Job(m + ".reconciliation", p, time(17, 45),
                              lambda day, mid=m: self.statements(mid, day), catch_up=True)
                          for m, p in self.plugins.items()]
        from .selection.jobs import jobs as selection_jobs
        return equity_jobs + statement_jobs + self.research_jobs() + selection_jobs(self) + [
            Job("futures_cn.research", cn, time(16, 30), research("futures_cn"), catch_up=True),
            Job("comex.research", cx, time(17, 30), research("comex"), catch_up=True),
            Job("futures_cn.calendar", cn, time(8, 0), self.refresh_cn_calendar, catch_up=True),
            Job("futures_cn.preflight", cn, time(8, 40), self.preflight_fn("futures_cn"), catch_up=True),
            Job("futures_cn.equity", cn, time(15, 35), lambda day: desk_cn().record_day(day), catch_up=True),
            Job("futures_cn.roll", cn, time(15, 40), rolls, catch_up=True),
            Job("comex.preflight", cx, time(8, 0), self.preflight_fn("comex"), catch_up=True),
            Job("comex.equity", cx, time(17, 10), lambda day: self.desk("comex").record_day(day), catch_up=True),
        ]

    def research_jobs(self) -> list[Job]:
        """AI research team (research only): its own process before the morning meeting, so the AI calls
        never hold up this loop and the worker can only write research tables; then the meeting."""
        from .research import morning, sources
        cfg = sources.load_config()
        sched = cfg.get("schedule") or {}
        cn = self.plugins["cn_a"]

        def start_desk(day: date) -> str:
            import subprocess
            import sys
            subprocess.Popen([sys.executable, "-m", "fanren.research.desk", "--db", str(self.db_path), "--day", day.isoformat()],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return "投研团队已启动（独立进程）"

        def start_team(day: date) -> str:
            import subprocess
            import sys
            subprocess.Popen([sys.executable, "-m", "fanren.ai.meetings", "--db", str(self.db_path), "--day", day.isoformat()],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return "总部与市场经理早会已启动（独立进程）"

        def score(day: date) -> str:
            from .ai.team import score as score_seats
            return score_seats(self.store)

        def rules_watch(day: date) -> str:
            from .ai import rules_lab
            rules_lab.ensure(self.store)
            hits = rules_lab.check_precursors(self.store, day)
            return f"规则库先兆预警 {len(hits)} 条"

        def start_rules(day: date) -> str:
            import subprocess
            import sys
            if day.weekday() != 5:
                return "规则组深度专题只在周六开"
            subprocess.Popen([sys.executable, "-m", "fanren.ai.rules_lab", "--db", str(self.db_path), "--day", day.isoformat()],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return "规则组深度专题已启动（独立进程）"

        every_day = _EveryDay(cn.tz)        # the weekly topic meets on Saturday, not an exchange day

        return [Job("research.desk", cn, time.fromisoformat(sched.get("desk_at", "07:30")), start_desk, window=timedelta(minutes=30)),
                Job("team.meeting", cn, time.fromisoformat(sched.get("team_at", "07:00")), start_team, window=timedelta(minutes=30)),
                Job("team.score", cn, time.fromisoformat(sched.get("score_at", "16:00")), score, catch_up=True),
                Job("rules.watch", cn, time.fromisoformat(sched.get("rules_watch_at", "06:00")), rules_watch, catch_up=True,
                    latest=time(7, 15)),
                Job("rules.weekly", every_day, time.fromisoformat(sched.get("rules_weekly_at", "09:00")), start_rules,
                    window=timedelta(hours=2)),
                Job("research.meeting", cn, time.fromisoformat(sched.get("meeting_at", "08:20")),
                    lambda day: morning.meeting(self.store, self.data_dir, cfg, day), catch_up=True, latest=time(11, 30))]

    def loop(self) -> None:
        jobs = self.jobs()
        while True:
            now = datetime.now(timezone.utc)
            try:
                self.store.put("runner_heartbeat", now.isoformat())
                tick(self.store, jobs, now)
                self.hourly(now)
            except Exception:
                traceback.print_exc()
            _time.sleep(60 - datetime.now(timezone.utc).second + 1)


class _EveryDay:
    """A calendar on which every day counts, for research jobs that meet on weekends."""
    def __init__(self, tz):
        self.tz = tz

    @staticmethod
    def is_trading_day(_day: date) -> bool:
        return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    from .maintenance import engine_lock
    with engine_lock(a.db):
        store = Store(a.db)
        r = Runner(store, Path(a.db).parent, db_path=Path(a.db))
        if a.once:
            print(r.refresh_cn_calendar(date.today()))
            for m in FUTURES:
                try:
                    print(m, r.desk(m).cycle())
                except Exception as e:
                    print(m, "FAILED", type(e).__name__, e)
            return
        r.loop()


if __name__ == "__main__":
    main()
