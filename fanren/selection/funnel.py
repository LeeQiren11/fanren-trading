"""Read-only view of the selection funnel for the trading desk (方案第 12 节“交易台的选股漏斗”).

One JSON per equity market, in the order a name travels:

    时点数据 -> 硬过滤（各类剔除原因和数量）-> 因子打分（前 20 名）-> 关卡（每个因子的结论）
    -> AI 选股部（每只的结论和理由）-> 组合（权重、本次交易）-> 选股模拟账本（净值、回撤）

The desk page reads ``/api/selection/funnel``; this module never writes. Nothing here is a trading
instruction: with ``shadow = true`` the list is the shadow list the equity desk does not trade.
"""
from __future__ import annotations

from typing import Optional

from . import config, paper, team

TOP = 20


def _gates(store, market: str) -> list[dict]:
    out = []
    for name, v in sorted((store.get(f"selection:gates:{market}") or {}).items()):
        failed = [g["name"] for g in v.get("gates", []) if not g.get("passed")]
        out.append({"factor": name, "tier": v.get("tier"), "all_passed": bool(v.get("all_passed")), "failed": failed,
                    "baselines": v.get("baselines", {}), "decay": v.get("decay"), "day": v.get("day")})
    return out


def _has(store, table: str) -> bool:
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _ai(store, market: str) -> dict:
    run = team.latest(store, market) if _has(store, "sel_ai_runs") else {}
    names = run.get("names") or {}
    counts = {k: sum(1 for n in names.values() if n.get("verdict") == k) for k in team.VERDICTS}
    return {"day": run.get("day"), "counts": counts, "notes": run.get("notes", []), "debate": run.get("debate"),
            "downgraded": run.get("downgraded", []),
            "names": {s: {k: n.get(k) for k in ("verdict", "seat", "why", "prob_up")} for s, n in names.items()}}


def _book(store, market: str, capital: float) -> dict:
    st = paper.state(store, market, capital)
    nav = st.get("nav") or []
    return {"day": st.get("day"), "start": st.get("start", capital), "nav": paper.nav(st), "cash": st["cash"],
            "holdings": len(st["holdings"]), "drawdown": paper.drawdown(st), "curve": nav[-260:]}


def _feed(store, market_id: str) -> dict:
    v = store.get(f"selection:feed:{market_id}") or {}
    return {k: v.get(k) for k in ("day", "ok", "disabled", "running", "lines", "error_count", "missing_fields", "queue")}


def market(store, market_id: str, cfg: Optional[dict] = None) -> dict:
    cfg = cfg or config.load()
    mc = cfg["markets"][market_id]
    pool = store.get(f"selection:pool:{market_id}") or {}
    scores = store.get(f"selection:scores:{market_id}") or {}
    plan = store.get(f"selection:plan:{market_id}") or {}
    shadow = bool(cfg.get("shadow", True))
    return {
        "market": market_id,
        "shadow": shadow,
        "data": _feed(store, market_id),
        "list_key": f"selection:shadow_universe:{market_id}" if shadow else f"equity_universe:{market_id}",
        "pool": {"day": pool.get("day"), "passed": pool.get("passed"), "removed": pool.get("removed", {}),
                 "review": pool.get("review", [])},
        "scores": {"day": scores.get("day"), "proven": bool(scores.get("proven")), "used": scores.get("used", []),
                   "dropped": scores.get("dropped", {}), "count": len(scores.get("rows") or []),
                   "top": [{"symbol": r["symbol"], "composite": r["composite"], "families": r.get("families", {}),
                            "flags": r.get("flags", [])} for r in (scores.get("rows") or [])[:TOP]]},
        "gates": _gates(store, market_id),
        "ai": _ai(store, market_id),
        "portfolio": {"day": plan.get("day"), "weights": plan.get("weights", {}), "cash": plan.get("cash"),
                      "trades": plan.get("trades", []), "forced": plan.get("forced", {}), "checks": plan.get("checks", {}),
                      "review": plan.get("review", [])},
        "book": _book(store, market_id, float(mc.get("capital", "1000000"))),
    }


def funnel(store, cfg: Optional[dict] = None) -> dict:
    cfg = cfg or config.load()
    budget = team.budget_of(cfg)
    d, w = budget.used(store) if _has(store, "ai_calls") else (0, 0)
    return {"markets": [market(store, m, cfg) for m in config.MARKETS],
            "ai_budget": {"today": d, "per_day": budget.per_day, "week": w, "per_week": budget.per_week,
                          "warning": budget.warning(store) if d or w else ""},
            "seats": {"ai": list(team.AI_SEATS), "program": list(team.PROGRAM_SEATS)}}
