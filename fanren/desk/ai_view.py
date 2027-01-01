"""The AI at work, for the desk: what the research team said, how the debate went, what the
investment manager let through or vetoed, how each setup is doing at the eight gates, and a merged
event log. Read only and built only from rows the system already writes; a table that does not exist
yet (a fresh database, or the research desk not run yet) gives an empty panel, never invented data."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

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


_SOURCE_TIER = {
    "sse": ("A", 0.8), "szse": ("A", 0.8), "bse": ("A", 0.8), "edgar": ("A", 0.8),
    "sina": ("B", 0.6), "tencent": ("B", 0.6), "tx": ("B", 0.6), "akshare": ("B", 0.6),
    "easyquotation": ("B", 0.6),
    "databento": ("B", 0.6), "eastmoney": ("B", 0.6), "em": ("B", 0.6),
    "yfinance": ("C", 0.5), "yahoo": ("C", 0.5), "ths": ("B", 0.6),
}

_RETIRE_RULES = [
    {"rule": "模拟盘回撤", "threshold": "超过回测最大回撤 1.5 倍"},
    {"rule": "最近 20 笔平均收益", "threshold": "小于 0 且 t 值低于 -1"},
    {"rule": "信号一致率", "threshold": "低于 80%"},
    {"rule": "实际滑点", "threshold": "连续 2 周超过成本模型 2 倍"},
    {"rule": "累计偏离（CUSUM）", "threshold": "越过 3 个标准差"},
]


def _ths_enabled() -> bool:
    try:
        import tomllib
        from pathlib import Path as _P
        for p in (_P("config/research.toml"), _P("/opt/fanren/app/config/research.toml")):
            if p.exists():
                cfg = tomllib.loads(p.read_text(encoding="utf-8"))
                return bool((cfg.get("sources") or {}).get("ths", {}).get("enabled", False))
    except Exception:
        pass
    return False


def _source_tier(provider: str) -> tuple[str, float]:
    key = (provider or "").lower()
    for k, v in _SOURCE_TIER.items():
        if k in key:
            return v
    return ("C", 0.5)


def learning_evolution(store, now: datetime) -> dict:
    """Real learning, source credibility, data QC, retirement, knowledge, live-vs-backtest, and intel."""
    src_rows = _rows(
        store,
        "SELECT provider, market, kind, COUNT(*) as n, SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END) as ok_n, "
        "COALESCE(SUM(rows), 0) as total_rows, MAX(fetched) as last_f "
        "FROM research_sources GROUP BY provider, market, kind ORDER BY last_f DESC",
    )
    sources_status = []
    cred_map: dict[tuple[str, str], dict] = {}
    for prov, mkt, kind, n, ok_n, total_rows, last_f in src_rows:
        sources_status.append({
            "provider": prov, "market": mkt, "kind": kind,
            "calls": int(n), "ok": int(ok_n), "fail": int(n) - int(ok_n),
            "rows": int(total_rows), "last": last_f,
        })
        k = (str(prov), str(mkt))
        cur = cred_map.setdefault(k, {"provider": str(prov), "market": str(mkt), "calls": 0, "ok": 0, "rows": 0, "last": last_f})
        cur["calls"] += int(n)
        cur["ok"] += int(ok_n)
        cur["rows"] += int(total_rows)
        if last_f and (not cur["last"] or str(last_f) > str(cur["last"])):
            cur["last"] = last_f

    for mkt, src, cnt, last_ts in _rows(
        store,
        "SELECT market, COALESCE(source, 'unknown'), COUNT(*), MAX(ts) FROM ibars GROUP BY market, source",
    ):
        k = (str(src), str(mkt))
        if k not in cred_map:
            cred_map[k] = {"provider": str(src), "market": str(mkt), "calls": 1, "ok": 1, "rows": int(cnt), "last": last_ts}
        else:
            cred_map[k]["rows"] += int(cnt)

    selection_feeds = []
    for mkt in ("cn_a", "hk", "us"):
        fv = store.get(f"selection:feed:{mkt}")
        if isinstance(fv, dict):
            selection_feeds.append({
                "market": mkt,
                "day": fv.get("day"),
                "ok": bool(fv.get("ok")),
                "disabled": bool(fv.get("disabled")),
                "calls": int(fv.get("calls") or 0),
                "error_count": int(fv.get("error_count") or 0),
                "lines": (fv.get("lines") or [])[:5],
                "errors": (fv.get("errors") or [])[:3],
            })
            if not fv.get("disabled"):
                k = ("akshare_selection", mkt)
                calls = max(1, int(fv.get("calls") or 0))
                errs = int(fv.get("error_count") or 0)
                ok_c = max(0, calls - errs)
                cred_map[k] = {
                    "provider": "akshare_selection", "market": mkt,
                    "calls": calls, "ok": ok_c, "rows": 0, "last": fv.get("finished") or fv.get("day"),
                }

    credibility = []
    for (_prov, _mkt), item in sorted(cred_map.items(), key=lambda x: (-x[1]["rows"], x[0])):
        tier, base = _source_tier(item["provider"])
        calls, ok_c = item["calls"], item["ok"]
        rate = (ok_c / calls) if calls > 0 else None
        score = round(base * (0.5 + 0.5 * rate), 3) if rate is not None else base
        if calls == 0:
            status = "待采集"
        elif ok_c == calls:
            status = "正常"
        elif ok_c > 0:
            status = "部分失败"
        else:
            status = "限流/异常"
        credibility.append({
            "provider": item["provider"],
            "market": item["market"],
            "tier": tier,
            "base": base,
            "score": score,
            "ok": ok_c,
            "calls": calls,
            "hit_rate": round(rate, 3) if rate is not None else None,
            "rows": item["rows"],
            "last": item["last"],
            "status": status,
        })

    since_24h = (now - timedelta(hours=24)).isoformat()
    qc_markets = []
    open_feed_alerts = {
        str(k).split(":", 1)[1]: str(r)
        for k, r in _rows(store, "SELECT kind, reason FROM alerts WHERE resolved IS NULL AND kind LIKE 'feed:%'")
    }
    for mkt, total, bad_ohlc, last_ts in _rows(
        store,
        "SELECT market, COUNT(*), "
        "SUM(CASE WHEN high < low OR close <= 0 OR open <= 0 THEN 1 ELSE 0 END), MAX(ts) "
        "FROM ibars GROUP BY market ORDER BY market",
    ):
        recent = _one(store, "SELECT COUNT(*) FROM ibars WHERE market=? AND ts>=?", (mkt, since_24h), 0)
        bad = int(bad_ohlc or 0)
        has_alert = mkt in open_feed_alerts
        qc_markets.append({
            "market": mkt, "source_table": "ibars", "total": int(total), "recent_24h": int(recent or 0),
            "grade_a": max(0, int(total) - bad) if not has_alert else 0,
            "grade_b": max(0, int(total) - bad) if has_alert else 0,
            "grade_q": 0, "grade_x": bad, "last": last_ts,
            "note": open_feed_alerts.get(mkt, "OHLC 校验通过"),
        })
    for mkt, total, last_day in _rows(
        store,
        "SELECT market, COUNT(*), MAX(day) FROM sel_prices GROUP BY market ORDER BY market",
    ):
        bad = _one(
            store,
            "SELECT COUNT(*) FROM sel_prices WHERE market=? AND (high < low OR close <= 0)",
            (mkt,), 0,
        )
        qc_markets.append({
            "market": mkt, "source_table": "sel_prices", "total": int(total), "recent_24h": 0,
            "grade_a": max(0, int(total) - int(bad or 0)), "grade_b": 0, "grade_q": 0, "grade_x": int(bad or 0),
            "last": last_day, "note": "选股日线 PIT 入库",
        })
    for mkt, total, last_day in _rows(
        store,
        "SELECT market, COUNT(*), MAX(day) FROM research_bars GROUP BY market ORDER BY market",
    ):
        qc_markets.append({
            "market": mkt, "source_table": "research_bars", "total": int(total), "recent_24h": 0,
            "grade_a": 0, "grade_b": int(total), "grade_q": 0, "grade_x": 0,
            "last": last_day, "note": "仅用于研究（B 级）",
        })
    quarantine_rows = []
    for tbl in ("bar_quarantine", "quarantine"):
        for r in _rows(store, f"SELECT market, symbol, ts, reason FROM {tbl} ORDER BY rowid DESC LIMIT 10"):
            quarantine_rows.append({"market": r[0], "symbol": r[1], "ts": r[2], "reason": r[3]})
        if quarantine_rows:
            break

    trial_rows = _rows(
        store,
        "SELECT id, ts, period, market, name, author, tier, gates FROM trials ORDER BY id DESC",
    )
    fills_by_setup: dict[tuple[str, str], dict] = {}
    for mkt, setup, mode, cnt in _rows(
        store,
        "SELECT market, setup, mode, COUNT(*) FROM fills GROUP BY market, setup, mode",
    ):
        k = (str(mkt), str(setup or ""))
        d = fills_by_setup.setdefault(k, {"paper": 0, "shadow": 0, "total": 0})
        if mode == "paper":
            d["paper"] += int(cnt)
        elif mode == "shadow":
            d["shadow"] += int(cnt)
        d["total"] += int(cnt)

    retired_items = []
    active_trials = []
    live_vs_bt = []
    for tid, ts, period, mkt, name, author, tier, gates_raw in trial_rows:
        gobj = _loads(gates_raw, {}) or {}
        if isinstance(gobj, list):
            passed = sum(1 for x in gobj if isinstance(x, dict) and x.get("passed"))
            total_g = len(gobj)
        elif isinstance(gobj, dict):
            passed = sum(1 for v in gobj.values() if (isinstance(v, dict) and v.get("passed")) or v is True)
            total_g = len(gobj)
        else:
            passed, total_g = 0, 8
        finfo = fills_by_setup.get((str(mkt), str(name)), {"paper": 0, "shadow": 0, "total": 0})
        rec = {
            "id": tid, "ts": ts, "period": period, "market": mkt, "name": name,
            "author": author, "tier": tier or "unknown",
            "gates_passed": passed, "gates_total": total_g or 8,
            "paper_fills": finfo["paper"], "shadow_fills": finfo["shadow"], "total_fills": finfo["total"],
        }
        if str(tier or "").lower() in ("retired", "rejected", "failed"):
            retired_items.append(rec)
        else:
            active_trials.append(rec)
        live_vs_bt.append({
            **rec,
            "status": "待积累模拟成交" if finfo["total"] == 0 else ("正常运行" if passed >= 6 else "影子观察"),
        })

    flags_count = _one(store, "SELECT COUNT(*) FROM team_flags", (), 0)

    world_rules = []
    for r in _rows(store, "SELECT * FROM world_rules ORDER BY rowid DESC LIMIT 20"):
        world_rules.append([str(x) for x in r[:6]])
    ideas_list = [
        {"id": r[0], "day": r[1], "market": r[2], "setup": r[3], "period": r[4],
         "why": r[5], "status": r[6], "result": r[7]}
        for r in _rows(
            store,
            "SELECT id, day, market, setup, period, why, status, result FROM research_ideas ORDER BY id DESC LIMIT 12",
        )
    ]
    memos_list = [
        {"day": r[0], "seat": r[1], "created": r[2], "body": str(r[3] or "")[:180]}
        for r in _rows(
            store,
            "SELECT day, seat, created, body FROM team_memos ORDER BY rowid DESC LIMIT 8",
        )
    ]
    knowledge = {
        "world_rules_count": _one(store, "SELECT COUNT(*) FROM world_rules", (), 0),
        "rule_topics_count": _one(store, "SELECT COUNT(*) FROM rule_topics", (), 0),
        "ideas_count": _one(store, "SELECT COUNT(*) FROM research_ideas", (), 0),
        "memos_count": _one(store, "SELECT COUNT(*) FROM team_memos", (), 0),
        "theses_count": _one(store, "SELECT COUNT(*) FROM theses", (), 0),
        "world_rules": world_rules,
        "ideas": ideas_list,
        "memos": memos_list,
    }

    reports_list = []
    for day, created, rep_raw, ev_raw in _rows(
        store,
        "SELECT day, created, report, evidence FROM research_reports ORDER BY day DESC LIMIT 6",
    ):
        rep = _loads(rep_raw, {}) or {}
        ev = _loads(ev_raw, {}) or {}
        reports_list.append({
            "day": day,
            "created": created,
            "headline": rep.get("headline") or "",
            "points": [p.get("text") or p.get("claim") or str(p) for p in (rep.get("points") or [])[:3] if p],
            "risks": [p.get("text") or p.get("claim") or str(p) for p in (rep.get("risks") or [])[:2] if p],
            "evidence_count": len(ev),
            "markets": [
                {"market": m.get("market"), "bias": m.get("bias")}
                for m in (rep.get("markets") or []) if isinstance(m, dict)
            ],
        })
    meetings_list = [
        {"day": r[0], "created": r[1], "excerpt": str(r[2] or "")[:160]}
        for r in _rows(store, "SELECT day, created, body FROM meetings ORDER BY day DESC LIMIT 5")
    ]

    return {
        "sources_status": sources_status,
        "selection_feeds": selection_feeds,
        "ths_enabled": _ths_enabled(),
        "source_credibility": credibility,
        "qc": {"markets": qc_markets, "quarantine": quarantine_rows},
        "retired": {
            "items": retired_items,
            "active_count": len(active_trials),
            "flags_count": int(flags_count or 0),
            "rules": _RETIRE_RULES,
            "trials": active_trials[:10],
        },
        "knowledge": knowledge,
        "live_vs_backtest": live_vs_bt,
        "intel": {"reports": reports_list, "meetings": meetings_list},
    }


def r_multiples(store) -> dict:
    """Closed futures trades that kept the opening stop distance. Price R only, fees excluded."""
    note = ("已经平掉的期货单没有留下开仓时的止损距离，所以这里还不能显示赚了或亏了几份风险。"
            "新开并且平掉的期货单会按价格计算：平仓价相对开仓均价，除以开仓止损距离，不含手续费。")
    trades = []
    for (raw,) in _rows(store, "SELECT v FROM kv WHERE k LIKE 'r_trade:%'"):
        try:
            item = json.loads(raw)
            entry, stop, exit_px = Decimal(str(item["entry"])), Decimal(str(item["stop"])), Decimal(str(item["exit"]))
            side = int(item["side"])
            distance = abs(entry - stop)
            if distance <= 0 or side not in (1, -1) or not exit_px.is_finite():
                continue
            multiple = (exit_px - entry) * side / distance
        except (KeyError, TypeError, ValueError, ArithmeticError, json.JSONDecodeError):
            continue
        trades.append({"market": item.get("market"), "symbol": item.get("symbol"), "setup": item.get("setup"),
                       "mode": item.get("mode"), "side": side, "r": float(multiple), "closed": item.get("closed")})
    trades.sort(key=lambda t: t.get("closed") or "", reverse=True)
    if not trades:
        return {"count": 0, "average": None, "trades": [], "note": note}
    return {"count": len(trades), "average": sum(t["r"] for t in trades) / len(trades),
            "trades": trades[:12], "note": note}


def build(store, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    ver = verdicts(store, now)
    use = usage(store, now)
    gate_rows = gates(store)
    return {"research": research(store), "scores": scores(store), "ideas": ideas(store), "meeting": meeting(store),
            "council": council(store), "verdicts": ver, "gates": gate_rows, "usage": use,
            "workflows": _workflows(store, now, ver, use, gate_rows), "log": event_log(store), "alerts": alerts(store),
            "heartbeat": store.get("runner_heartbeat"), "org": org.build(store, now), "funnel": funnel(store, now),
            "pulse": pulse(store, now), "risk_reasons": risk_reasons(store, now),
            "r_multiples": r_multiples(store), "learning": learning_evolution(store, now)}
