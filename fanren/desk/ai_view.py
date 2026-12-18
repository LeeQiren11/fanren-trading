"""The AI at work, for the desk: what the research team said, how the debate went, what the
investment manager let through or vetoed, how each setup is doing at the eight gates, and a merged
event log. Read only and built only from rows the system already writes; a table that does not exist
yet (a fresh database, or the research desk not run yet) gives an empty panel, never invented data."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from ..core.portfolio import active_halt
from ..markets import DESKS
from . import org

MARKET_ZH = {"cn_a": "A股", "hk": "港股", "us": "美股", "futures_cn": "国内期货", "comex": "COMEX"}
GATE_CODES = ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8")


def _rows(store, sql: str, args=()) -> list[tuple]:
    try:
        return store.db.execute(sql, args).fetchall()
    except sqlite3.OperationalError:          # table not created yet: nothing to show
        return []


def _one(store, sql: str, args=(), default=None):
    r = _rows(store, sql, args)
    return r[0][0] if r and r[0][0] is not None else default


def _loads(raw, default=None):
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def verdict(action: str, reason: str) -> str:
    """Sort one decision-log row into what the AI / risk layer did with it."""
    reason = reason or ""
    if action == "AI 否决":
        return "veto"
    if action == "风控拒绝":
        return "risk"
    if action == "跳过":
        return "skip"
    if action == "进场信号":
        if reason.startswith("论点"):
            # "减半" here means the PM left out the bear case or the invalidation, so size was forced to half.
            # A PM that chose size 0.5 itself is not visible in the log and counts as a plain pass.
            return "half" if "减半" in reason else "pass"
        if reason.startswith("AI 不可用"):
            return "fallback"
        if "规则" in reason or "未配置" in reason or "未接入" in reason:
            return "rules"
        return "signal"
    return "other"


def research(store) -> dict | None:
    r = _rows(store, "SELECT day, created, report, evidence, debate, x_zh FROM research_reports ORDER BY day DESC LIMIT 1")
    if not r:
        return None
    day, created, report, evidence, debate, x_zh = r[0]
    rep, ev, deb = _loads(report, {}), _loads(evidence, {}), _loads(debate, {})
    cited = set()
    for group in (rep.get("markets", []), rep.get("points", []), rep.get("risks", [])):
        for p in group:
            cited.update(p.get("evidence", []))
    for side in ("bull", "bear"):
        for rnd in deb.get(side, []):
            for p in rnd:
                cited.update(p.get("evidence", []))
    for f in (deb.get("analysts") or {}).values():
        for p in f or []:
            cited.update(p.get("evidence", []))
    return {"day": day, "created": created, "headline": rep.get("headline"), "markets": rep.get("markets", []),
            "points": rep.get("points", [])[:6], "risks": rep.get("risks", [])[:6],
            "bull_best": rep.get("bull_best"), "bear_best": rep.get("bear_best"),
            "dropped": rep.get("dropped_claims", 0), "record": rep.get("record"), "rule_idea": rep.get("rule_idea"),
            "analysts": deb.get("analysts") or {}, "bull": deb.get("bull", []), "bear": deb.get("bear", []),
            "evidence": {k: v for k, v in ev.items() if k in cited}, "evidence_total": len(ev), "x_zh": x_zh}


def scores(store, n: int = 30) -> dict:
    rows = _rows(store, "SELECT day, market, bias, p_up, ret, hit, brier FROM research_scores ORDER BY day DESC, market LIMIT ?", (n,))
    done = [r for r in rows if r[5] is not None]
    return {"rows": [dict(zip(("day", "market", "bias", "p_up", "ret", "hit", "brier"), r)) for r in rows],
            "scored": len(done), "hit_rate": sum(r[5] for r in done) / len(done) if done else None,
            "brier": sum(r[6] for r in done) / len(done) if done else None}


def ideas(store, n: int = 8) -> list[dict]:
    return [dict(zip(("day", "market", "setup", "period", "why", "status", "result"), r)) for r in _rows(
        store, "SELECT day, market, setup, period, why, status, result FROM research_ideas ORDER BY id DESC LIMIT ?", (n,))]


def meeting(store) -> dict | None:
    r = _rows(store, "SELECT day, created, body FROM meetings WHERE kind='morning' ORDER BY day DESC LIMIT 1")
    return {"day": r[0][0], "created": r[0][1], "body": r[0][2][:6000]} if r else None


def council(store, n: int = 6) -> list[dict]:
    out = []
    for fp, did, completed in _rows(store, "SELECT fingerprint, decision_id, completed FROM council_requests "
                                           "ORDER BY cutoff DESC LIMIT ?", (n,)):
        d = _rows(store, "SELECT ts, market, setup, symbol, side, action FROM decisions WHERE id=?", (did,))
        ops = []
        for role, status, answer in _rows(store, "SELECT role, status, answer FROM council_opinions WHERE fingerprint=?", (fp,)):
            a = _loads(answer, {}) or {}
            ops.append({"role": role, "status": status, "view": a.get("view"), "reason": a.get("reason"),
                        "invalidation": a.get("invalidation")})
        row = dict(zip(("ts", "market", "setup", "symbol", "side", "action"), d[0])) if d else {}
        out.append({"decision_id": did, "completed": completed, **row, "opinions": ops})
    return out


def verdicts(store, now: datetime, days: int = 7) -> dict:
    since = (now - timedelta(days=days)).isoformat()
    counts = {k: 0 for k in ("pass", "half", "fallback", "veto", "risk", "skip", "rules", "signal", "other")}
    for action, reason in _rows(store, "SELECT action, reason FROM decisions WHERE ts>=?", (since,)):
        counts[verdict(action, reason)] += 1
    recent = []
    for row in _rows(store, "SELECT id, ts, market, team, setup, symbol, side, action, mode, reason FROM decisions "
                            "ORDER BY id DESC LIMIT 14"):
        d = dict(zip(("id", "ts", "market", "team", "setup", "symbol", "side", "action", "mode", "reason"), row))
        d["verdict"] = verdict(d["action"], d["reason"])
        recent.append(d)
    return {"days": days, "counts": counts, "recent": recent}


def gates(store, n: int = 14) -> list[dict]:
    seen, out = set(), []
    for market, name, tier, raw, ts in _rows(store, "SELECT market, name, tier, gates, ts FROM trials ORDER BY id DESC LIMIT 400"):
        if (market, name) in seen:
            continue
        seen.add((market, name))
        by = {g.get("code"): g for g in _loads(raw, []) or []}
        out.append({"market": market, "name": name, "tier": tier, "ts": ts,
                    "gates": [{"code": c, "name": (by.get(c) or {}).get("name") or "", "passed": by[c].get("passed") if c in by else None,
                               "value": (by.get(c) or {}).get("value"), "rule": (by.get(c) or {}).get("rule")}
                              for c in GATE_CODES]})
    rank = {"formal": 0, "observation": 1, "rejected": 2}
    out.sort(key=lambda g: (rank.get(g["tier"], 3), -sum(x["passed"] is True for x in g["gates"])))
    return out[:n]


def usage(store, now: datetime) -> dict:
    since = (now - timedelta(hours=24)).isoformat()
    roles = [{"role": r, "calls": n, "ok": k or 0, "tokens": t or 0} for r, n, k, t in _rows(
        store, "SELECT role, count(*), sum(ok), sum(tokens) FROM ai_calls WHERE ts>=? GROUP BY role ORDER BY count(*) DESC", (since,))]
    return {"calls": sum(r["calls"] for r in roles), "ok": sum(r["ok"] for r in roles),
            "tokens": sum(r["tokens"] for r in roles), "roles": roles}


def _workflows(store, now: datetime, ver: dict, use: dict, gate_rows: list[dict]) -> list[dict]:
    day = (now - timedelta(hours=24)).isoformat()
    week = (now - timedelta(days=7)).isoformat()
    src = _one(store, "SELECT count(*) FROM research_sources WHERE fetched>=?", (day,), 0)
    src_bad = _one(store, "SELECT count(*) FROM research_sources WHERE fetched>=? AND ok=0", (day,), 0)
    rep_day = _one(store, "SELECT max(day) FROM research_reports")
    queued = _one(store, "SELECT count(*) FROM research_ideas WHERE status='queued'", (), 0)
    tested = _one(store, "SELECT count(*) FROM research_ideas WHERE status!='queued'", (), 0)
    trials_q = _one(store, "SELECT count(*) FROM trials WHERE ts>=?", ((now - timedelta(days=90)).isoformat(),), 0)
    tiers = {t: n for t, n in _rows(store, "SELECT tier, count(DISTINCT market||name) FROM trials GROUP BY tier")}
    shadow_days = _one(store, "SELECT count(DISTINCT day) FROM shadow_sessions", (), 0)
    c = ver["counts"]
    council_pending = _one(store, "SELECT count(*) FROM council_requests WHERE completed IS NULL", (), 0)
    halts = [m for g in DESKS.values() for m in g if active_halt(store.db, m)]
    paused = bool(store.get("operator_pause:global")) or any(store.get("operator_pause:" + m) for g in DESKS.values() for m in g)
    fills_d = {mode: n for mode, n in _rows(store, "SELECT mode, count(*) FROM fills WHERE ts>=? GROUP BY mode", (day,))}
    pending = sum(len(store.get(f"pending:{m}", []) or []) for m in ("futures_cn", "comex"))
    closed_th = _one(store, "SELECT count(*) FROM theses WHERE status='closed'", (), 0)
    open_th = _one(store, "SELECT count(*) FROM theses WHERE status='open'", (), 0)
    sc = scores(store)

    def st(active: bool, bad: bool = False) -> str:
        return "bad" if bad else "ok" if active else "idle"

    hit = "—" if sc["hit_rate"] is None else f"{sc['hit_rate']:.0%}"
    return [
        {"n": 1, "name": "情报学习", "en": "INTEL", "status": st(src > 0, src_bad > 0 and src_bad == src),
         "metrics": [["24h 资料", src], ["失败", src_bad], ["最新报告", rep_day or "—"]],
         "out": "证据包（每条带编号）"},
        {"n": 2, "name": "招式研究", "en": "IDEAS", "status": st(queued + tested > 0),
         "metrics": [["排队", queued], ["已检验", tested]], "out": "可检验的规则想法"},
        {"n": 3, "name": "八道关卡", "en": "GATES", "status": st(trials_q > 0),
         "metrics": [["90 天试验", trials_q], ["招式", len(gate_rows)]], "out": "正式 / 观察 / 未过关"},
        {"n": 4, "name": "签署上线", "en": "SIGN-OFF", "status": st(tiers.get("formal", 0) > 0),
         "metrics": [["正式", tiers.get("formal", 0)], ["观察", tiers.get("observation", 0)], ["影子天数", shadow_days]],
         "out": "影子观察 7 天后才进模拟盘"},
        {"n": 5, "name": "团队决策", "en": "TEAM", "status": st(sum(c.values()) > 0),
         "metrics": [["7 天提案", sum(c.values())], ["AI 放行", c["pass"] + c["half"]], ["待议", council_pending]],
         "out": "放行 / 半仓 / 否决 + 论点"},
        {"n": 6, "name": "风控", "en": "RISK", "status": st(bool(store.get("runner_heartbeat")), bool(halts) or paused),
         "metrics": [["7 天拒绝", c["risk"]], ["熔断", len(halts)], ["暂停", "是" if paused else "否"]],
         "out": "单笔 ≤0.4% · 熔断 · 暂停"},
        {"n": 7, "name": "执行", "en": "EXEC", "status": st(sum(fills_d.values()) > 0 or pending > 0),
         "metrics": [["24h 模拟成交", fills_d.get("paper", 0)], ["影子", fills_d.get("shadow", 0)], ["在途", pending]],
         "out": "限价 · 不追 · 错过不补"},
        {"n": 8, "name": "复盘", "en": "REVIEW", "status": st(closed_th + sc["scored"] > 0),
         "metrics": [["论点在跑", open_th], ["已结束", closed_th], ["研究命中", hit]],
         "out": "教训回到情报学习"},
    ]


def event_log(store, n: int = 40) -> list[dict]:
    ev = []
    for ts, market, team, setup, symbol, side, action, reason in _rows(
            store, "SELECT ts, market, team, setup, symbol, side, action, reason FROM decisions ORDER BY id DESC LIMIT 20"):
        ev.append({"ts": ts, "kind": verdict(action, reason),
                   "text": f"{MARKET_ZH.get(market, market)} {team} {setup} {symbol} {'多' if side == 1 else '空'} → {action}"
                           + (f"｜{reason[:90]}" if reason else "")})
    for ts, market, symbol, side, qty, price, mode in _rows(
            store, "SELECT ts, market, symbol, side, qty, price, mode FROM fills ORDER BY id DESC LIMIT 12"):
        ev.append({"ts": ts, "kind": "fill",
                   "text": f"{MARKET_ZH.get(market, market)} {'模拟盘' if mode == 'paper' else '影子'}成交 {symbol} "
                           f"{'买' if side == 'buy' else '卖'} {qty} @ {price}"})
    for job, status, started, finished, detail in _rows(
            store, "SELECT job, status, started, finished, detail FROM job_runs WHERE coalesce(finished, started) IS NOT NULL "
                   "ORDER BY coalesce(finished, started) DESC LIMIT 12"):
        ev.append({"ts": finished or started, "kind": "job" if status in ("ok", "running") else "warn",
                   "text": f"任务 {job} {status}" + (f"｜{detail[:80]}" if detail else "")})
    for ts, market, role, model, ok, tokens, detail in _rows(
            store, "SELECT ts, market, role, model, ok, tokens, detail FROM ai_calls ORDER BY id DESC LIMIT 12"):
        ev.append({"ts": ts, "kind": "ai" if ok else "warn",
                   "text": f"AI {role} · {MARKET_ZH.get(market, market)} · {'完成' if ok else '失败'}"
                           + (f" · {tokens} tokens" if tokens else "") + (f"｜{detail[:60]}" if detail and not ok else "")})
    for kind, reason, opened, resolved in _rows(
            store, "SELECT kind, reason, opened, resolved FROM alerts ORDER BY id DESC LIMIT 6"):
        ev.append({"ts": opened, "kind": "ok" if resolved else "warn",
                   "text": f"告警 {kind}{'（已恢复）' if resolved else ''}｜{reason[:80]}"})
    ev.sort(key=lambda e: str(e["ts"]), reverse=True)
    return ev[:n]


def alerts(store) -> list[dict]:
    return [dict(zip(("kind", "reason", "opened"), r)) for r in _rows(
        store, "SELECT kind, reason, opened FROM alerts WHERE resolved IS NULL ORDER BY id DESC LIMIT 8")]


def funnel(store, now: datetime) -> dict:
    """Last 24 hours, from the decision log and fills: how many signals made it through each step."""
    since = (now - timedelta(hours=24)).isoformat()
    c: dict[str, int] = {}
    for action, reason in _rows(store, "SELECT action, reason FROM decisions WHERE ts>=?", (since,)):
        k = verdict(action, reason)
        c[k] = c.get(k, 0) + 1
    total = sum(c.values())
    after_ai = total - c.get("veto", 0)
    after_risk = after_ai - c.get("risk", 0) - c.get("skip", 0)
    fills = {m: n for m, n in _rows(store, "SELECT mode, count(*) FROM fills WHERE ts>=? GROUP BY mode", (since,))}
    return {"steps": [["进入决策日志", total], ["AI 这关之后", after_ai], ["风控这关之后", after_risk]],
            "blocked": [["AI 否决", c.get("veto", 0)], ["风控拒绝", c.get("risk", 0)], ["跳过", c.get("skip", 0)]],
            "reviewed": sum(c.get(k, 0) for k in ("pass", "half", "veto", "fallback")),
            "paper_fills": fills.get("paper", 0),
            "shadow_fills": fills.get("shadow", 0)}


def pulse(store, now: datetime) -> list[dict]:
    """24 hourly buckets, oldest first: decisions, AI calls and fills in each hour."""
    start = now - timedelta(hours=24)
    out = [{"h": (start + timedelta(hours=i + 1)).isoformat()[:13], "decisions": 0, "ai": 0, "fills": 0} for i in range(24)]

    def put(ts, key):
        try:
            t = datetime.fromisoformat(str(ts))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
        except ValueError:
            return
        sec = (t - start).total_seconds()
        if 0 <= sec <= 24 * 3600:
            out[min(23, int(sec // 3600))][key] += 1
    iso = start.isoformat()
    for (ts,) in _rows(store, "SELECT ts FROM decisions WHERE ts>=?", (iso,)):
        put(ts, "decisions")
    for (ts,) in _rows(store, "SELECT ts FROM ai_calls WHERE ts>=?", (iso,)):
        put(ts, "ai")
    for (ts,) in _rows(store, "SELECT ts FROM fills WHERE ts>=?", (iso,)):
        put(ts, "fills")
    return out


def risk_reasons(store, now: datetime, days: int = 7) -> list[dict]:
    """Why the risk program said no in the last week, most common first."""
    since = (now - timedelta(days=days)).isoformat()
    c: dict[str, int] = {}
    for action, reason in _rows(store, "SELECT action, reason FROM decisions WHERE ts>=?", (since,)):
        if verdict(action, reason) in ("risk", "skip"):
            k = str(reason or "未写原因")[:60]
            c[k] = c.get(k, 0) + 1
    return [{"reason": k, "n": n} for k, n in sorted(c.items(), key=lambda x: -x[1])][:8]


def build(store, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    ver = verdicts(store, now)
    use = usage(store, now)
    gate_rows = gates(store)
    return {"research": research(store), "scores": scores(store), "ideas": ideas(store), "meeting": meeting(store),
            "council": council(store), "verdicts": ver, "gates": gate_rows, "usage": use,
            "workflows": _workflows(store, now, ver, use, gate_rows), "log": event_log(store), "alerts": alerts(store),
            "heartbeat": store.get("runner_heartbeat"), "org": org.build(store, now), "funnel": funnel(store, now),
            "pulse": pulse(store, now), "risk_reasons": risk_reasons(store, now)}
