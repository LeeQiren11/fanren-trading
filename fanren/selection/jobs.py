"""Scheduler jobs for stock selection, one per equity market (方案第 9 节“节奏”).

Every trading day after the close, first (``feeds.at``) the data import in its own process
(``feeds.daily``), then (``schedule.filters_at``):
* hard filters on today's data; a holding that left the pool (ST, suspension, delisting, accounting
  distress...) is sold at the close if it has a price, and replaced at the next rebalance;
* the selection portfolio's simulated book is marked.
On the last trading day of the month, additionally:
* the pool is scored with the factors that passed the cross-sectional gates;
* if no factor has passed, the scores are kept for the desk and NOTHING is bought (unproven);
* otherwise the portfolio is rebuilt (with the AI team's latest verdicts when there are any) and the
  trades are filled in the simulated book;
* with ``shadow = true`` the resulting list is kept at ``selection:shadow_universe:{market}``; only with
  ``shadow = false`` does it replace ``equity_universe:{market}``, the list the equity desk trades.

No job here talks to a broker.
"""
from __future__ import annotations

from datetime import date, time, timedelta

from ..core.scheduler import Job
from . import config, paper, pit, portfolio, scoring, universe, xgates


def last_of_month(plugin, day: date) -> bool:
    d = day + timedelta(days=1)
    while d.month == day.month:
        if plugin.is_trading_day(d):
            return False
        d += timedelta(days=1)
    return True


def _has_data(store, market: str) -> bool:
    pit.ensure(store)
    return store.db.execute("SELECT 1 FROM sel_listing WHERE market=? LIMIT 1", (market,)).fetchone() is not None


def last_of_week(plugin, day: date) -> bool:
    d = day + timedelta(days=1)
    while d.isocalendar()[:2] == day.isocalendar()[:2]:
        if plugin.is_trading_day(d):
            return False
        d += timedelta(days=1)
    return True


def _verdicts(store, market: str, day: date) -> dict[str, str]:
    """Latest AI verdicts for the market made in the last 10 days (written by the selection team)."""
    from . import team
    v = team.latest(store, market)
    if not v.get("day") or (day - date.fromisoformat(v["day"])).days > 10:
        return {}
    return {s: r["verdict"] for s, r in (v.get("names") or {}).items() if r.get("verdict") in ("pass", "half", "veto")}


def run_day(store, plugin, market: str, day: date, cfg: dict | None = None, research_only=None) -> str:
    cfg = cfg or config.load()
    mc = cfg["markets"][market]
    if not _has_data(store, market):
        return "无选股数据：时点数据还没导入"
    if not pit.days(store, market, day, day):
        # without today's prices every holding would look delisted and be sold: do nothing instead
        return "今天的行情还没导入，选股跳过（持仓不动）"
    capital = float(mc.get("capital", "1000000"))
    cost = float(mc.get("cost_bps", 20))
    pool = universe.hard_filters(store, cfg, market, day, research_only)
    store.put(f"selection:pool:{market}", {"day": day.isoformat(), "passed": len(pool.passed), "removed": pool.counts(),
                                          "review": pool.review})
    st = paper.mark(store, market, day, capital)
    out = [f"股票池 {len(pool.passed)} 只，剔除 {len(pool.removed)} 只"]

    gone = {s: pool.removed.get(s, "已退市") for s in st["holdings"] if s not in pool.passed}
    if gone:
        p = portfolio.Plan(market, day, {}, {}, [{"symbol": s, "side": "sell", "qty": int(st["holdings"][s]["shares"]),
                                                   "reason": f"事件卖出：{gone[s]}"} for s in gone], 0.0, gone)
        r = paper.apply(store, market, p, cost, capital)
        out.append(f"事件卖出 {r['done']} 只（停牌的等复牌）")

    if not last_of_month(plugin, day):
        return "；".join(out)

    allowed = xgates.allowed(store, market)
    sec = scoring.run(store, cfg, market, day, pool, allowed or None)
    if not sec.proven:
        out.append("月末：因子还没过关卡，只出分数不建仓")
        return "；".join(out)
    st = paper.state(store, market, capital)
    vols = {s: -r.raw["low_vol"] for r in sec.rows if r.raw.get("low_vol")}
    plan = portfolio.build(store, cfg, market, day, [r.symbol for r in sec.rows], pool.info, paper.shares(st),
                           paper.nav(st), _verdicts(store, market, day), vols, paper.entries(st))
    r = paper.apply(store, market, plan, cost, capital)
    paper.mark(store, market, day, capital)
    store.put(f"selection:plan:{market}", plan.to_json())
    specs = [{"symbol": s, "capital": f"{w * paper.nav(st):.2f}", "source": "selection", "currency": pool.info[s]["currency"],
              "sector": pool.info[s].get("industry") or "未分类", "lot_size": int(pool.info[s]["lot_size"]),
              "board": pool.info[s].get("board") or "main"} for s, w in plan.weights.items()]
    target = f"selection:shadow_universe:{market}" if cfg.get("shadow", True) else f"equity_universe:{market}"
    store.put(target, specs)
    out.append(f"月末换仓：{len(plan.weights)} 只，成交 {r['done']} 笔，现金 {plan.cash:.0%}，"
               f"{'影子名单' if cfg.get('shadow', True) else '已交给股票交易台'}")
    return "；".join(out)


def start_team(runner, market: str, day: date, spawn=None) -> str:
    """The AI selection team, once a week on the market's last trading day of the week, in its own
    process: its AI calls never hold up the runner loop and it can write only its own tables."""
    if not last_of_week(runner.plugins[market], day):
        return "不是本周最后一个交易日，AI 选股部不开会"
    if not (runner.store.get(f"selection:scores:{market}") or {}).get("rows"):
        return "还没有选股分数，AI 选股部不开会"
    import subprocess
    import sys
    cmd = [sys.executable, "-m", "fanren.selection.team", "--db", str(runner.db_path), "--day", day.isoformat(),
           "--market", market]
    (spawn or (lambda c: subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          start_new_session=True)))(cmd)
    return "AI 选股部已启动（独立进程）"


def start_feed(runner, market: str, day: date, spawn=None, s: dict | None = None) -> str:
    """The daily data import, in its own process: its paced network calls never hold up the runner loop."""
    from . import feeds
    s = s or feeds.settings()
    if not s["akshare"]:
        return "AKShare 未启用（config/research.toml 的 sources.akshare.enabled），选股数据不导入"
    import subprocess
    import sys
    cmd = [sys.executable, "-m", "fanren.selection.feeds", "daily", "--db", str(runner.db_path), "--market", market,
           "--day", day.isoformat(), "--prev-day", runner.plugins[market].prev_trading_day(day).isoformat()]
    (spawn or (lambda c: subprocess.Popen(c, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                          start_new_session=True)))(cmd)
    return "选股数据导入已启动（独立进程）"


def jobs(runner) -> list[Job]:
    cfg = config.load()
    sched = cfg.get("schedule", {})
    at = time.fromisoformat(sched.get("filters_at", "17:20"))
    weekly = time.fromisoformat(sched.get("weekly_at", "17:40"))
    feed_at = time.fromisoformat((cfg.get("feeds") or {}).get("at", "16:40"))
    out = []
    for m in config.MARKETS:
        out.append(Job(f"{m}.selection_data", runner.plugins[m], feed_at,
                       lambda day, m=m: start_feed(runner, m, day), window=timedelta(minutes=30), catch_up=True))
        out.append(Job(f"{m}.selection", runner.plugins[m], at,
                       lambda day, m=m: run_day(runner.store, runner.plugins[m], m, day), catch_up=True))
        out.append(Job(f"{m}.selection_team", runner.plugins[m], weekly,
                       lambda day, m=m: start_team(runner, m, day), window=timedelta(hours=2)))
    return out
