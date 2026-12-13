"""The AI team as the desk draws it: three layers, 69 AI seats (「AI 团队编制方案 V2」).

This is the desk's copy of the staffing so the network graph has something exact to draw. When the
staffing work lands its own config, this file should read from it instead; until then the seat codes
here are the proposal. A seat lights up only when ``ai_calls`` holds a call whose ``(market, role)``
is one of the seat's codes in the last 24 hours, so a seat nobody has called stays dark. Program
seats (量化检验 / 执行 / 硬风控) are not AI and cost nothing; they light from their own records.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

HQ = [  # key, name, view, duty
    ("cio", "首席投资官", "上帝视角", "分风险预算，跨市场定方向"),
    ("macro", "宏观策略师", "正面与反面", "利率、美元、政策"),
    ("red", "红队总监", "看不到的", "组合层面的事前验尸"),
    ("risk", "风险分析员", "解释敞口", "只解释，硬风控归程序"),
    ("score", "复盘评分官", "中间与基准", "每周算各席位的命中率和权重"),
]
MARKETS = [  # market key, desk name, codes the PM writes into ai_calls.market, groups
    ("futures", "贵金属与期货", ("futures_cn", "comex"),
     [("fut.metal", "贵金属组", "au ag MGC SIL GC SI"), ("fut.base", "有色金属组", "cu al zn ni sn pb HG"),
      ("fut.index", "股指期货组", "IF IH IC IM"), ("fut.arb", "跨品种套利组", "")]),
    ("cn_a", "A 股", ("cn_a",),
     [("cn.trend", "趋势龙头组", ""), ("cn.value", "价值红利组", ""), ("cn.rotate", "行业轮动组", ""), ("cn.event", "事件驱动组", "")]),
    ("hk", "港股", ("hk",),
     [("hk.tech", "恒生科技组", ""), ("hk.div", "高股息组", ""), ("hk.ah", "南向与 AH 价差组", "")]),
    ("us", "美股", ("us",),
     [("us.mom", "纳指动量组", ""), ("us.qv", "标普质量价值组", ""), ("us.earn", "财报事件组", ""), ("us.china", "中概组", "")]),
]
SEATS = [  # key, name, view, power
    ("bull", "多方", "正面：为什么能赚", "只写理由"),
    ("bear", "反方", "反面：为什么会亏", "只写理由"),
    ("blind", "盲点员", "看不到的：事前验尸", "有可核实的风险可强制半仓"),
    ("lead", "主理人", "中间：最后发言", "放行 / 否决 / 半仓"),
]
PROGRAM = [("quant", "量化检验", "八道关卡与影子观察"), ("exec", "执行", "限价，超价不追"), ("hard", "硬风控", "限额与熔断，AI 改不了")]


def _rows(store, sql, args=()):
    try:
        return store.db.execute(sql, args).fetchall()
    except Exception:  # a table that is not there yet means no records
        return []


def group_of(symbol: str) -> str | None:
    """Which futures group a contract belongs to, from its letters (au2702 → fut.metal)."""
    head = re.match(r"[A-Za-z]+", symbol or "")
    if not head:
        return None
    h = head.group(0)
    for _m, _n, _c, groups in MARKETS:
        for key, _name, prefixes in groups:
            if h in prefixes.split() or h.lower() in prefixes.split():
                return key
    return None


def build(store, now: datetime) -> dict:
    since = (now - timedelta(hours=24)).isoformat()
    week = (now - timedelta(days=7)).isoformat()
    calls: dict[tuple[str, str], list[int]] = {}
    for market, role, n, ok in _rows(store, "SELECT market, role, count(*), sum(ok) FROM ai_calls WHERE ts>=? GROUP BY market, role", (since,)):
        calls[(str(market), str(role))] = [n, ok or 0]

    def seat(codes):
        n = sum(calls.get(c, [0, 0])[0] for c in codes)
        ok = sum(calls.get(c, [0, 0])[1] for c in codes)
        return {"calls": n, "ok": ok, "live": n > 0}

    props: dict[str, int] = {}
    for market, symbol in _rows(store, "SELECT market, symbol FROM decisions WHERE ts>=?", (week,)):
        g = group_of(symbol) if str(market) in ("futures_cn", "comex") else None
        if g:
            props[g] = props.get(g, 0) + 1
    trials = {m for (m,) in _rows(store, "SELECT DISTINCT market FROM trials WHERE ts>=?", ((now - timedelta(days=90)).isoformat(),))}
    fills = {m for (m,) in _rows(store, "SELECT DISTINCT market FROM fills WHERE ts>=?", (week,))}
    beat = bool(store.get("runner_heartbeat"))

    hq = [{"key": k, "name": n, "view": v, "duty": d, **seat([("hq", k)])} for k, n, v, d in HQ]
    markets = []
    for mk, name, codes, groups in MARKETS:
        pm = {"key": "pm", "name": "投资经理", **seat([(c, "pm") for c in codes])}
        gs = []
        for gk, gname, _p in groups:
            seats = [{"key": k, "name": n, "view": v, "power": p, **seat([(gk, k)])} for k, n, v, p in SEATS]
            prog = [{"key": "quant", "live": any(c in trials for c in codes)}, {"key": "exec", "live": any(c in fills for c in codes)},
                    {"key": "hard", "live": beat}]
            gs.append({"key": gk, "name": gname, "seats": seats, "program": prog, "proposals_7d": props.get(gk, 0),
                       "calls": sum(s["calls"] for s in seats)})
        markets.append({"key": mk, "name": name, "pm": pm, "groups": gs})
    ai_seats = len(hq) + sum(1 + 4 * len(m["groups"]) for m in markets)
    live = sum(s["live"] for s in hq) + sum(m["pm"]["live"] + sum(s["live"] for g in m["groups"] for s in g["seats"]) for m in markets)
    return {"version": "V2", "seats": ai_seats, "live": live, "hq": hq, "markets": markets,
            "program": [{"key": k, "name": n, "duty": d} for k, n, d in PROGRAM],
            "seat_names": [{"key": k, "name": n, "view": v, "power": p} for k, n, v, p in SEATS]}
