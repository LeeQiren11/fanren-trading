"""The AI team as the desk draws it: three layers, 69 AI seats (「AI 团队编制方案 V2」), plus what
each single-product desk has been doing (its meetings, what it learned, how it analyses, which setups
it runs on and how they were applied).

The roster comes from the team config (``config/team.toml`` via ``fanren.ai.roster``) when that is
installed; otherwise the desk falls back to its own copy below, which uses the same ids. Nothing here
is invented: a seat lights up only from its own records in the last 24 hours, and a desk's detail is
read from the tables the system already writes. A table that is not there yet gives an empty list.

Where a seat's record comes from:
- desk seats (多方 / 反方 / 盲点员 / 主理人): ``seat_opinions`` (one row per seat per desk meeting);
  the V1.5 council (``council_opinions``) counts for 多方 / 反方 / 主理人 of the desk that owns the product.
- headquarters: ``ai_calls`` with market ``hq`` and role ``hq_<id>`` (复盘评分官: ``review*``), or a
  ``team_memos`` row.
- market managers: ``ai_calls`` role ``mpm_<market>``, or the V1.5 single-call reviewer (role ``pm``).
- program seats: 量化检验 from ``trials``, 执行 from ``fills``, 硬风控 from the runner heartbeat.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

FALLBACK = {  # same ids as config/team.toml (V2)
    "hq": [("cio", "首席投资官", "上帝视角", "只能在你给的上限内调低各市场风险预算"),
           ("macro", "宏观策略师", "上帝视角", "写宏观备忘录给首席投资官和各组"),
           ("redteam", "红队总监", "看不到的", "可让某个组当天暂停新开仓或半仓"),
           ("risk", "风险分析员", "中间", "只解释敞口，硬风控在程序里"),
           ("review", "复盘评分官", "中间", "每周写席位可信度点评")],
    "markets": [("futures", "期货投资经理", ["futures_cn", "comex"]), ("cn_a", "A股投资经理", ["cn_a"]),
                ("hk", "港股投资经理", ["hk"]), ("us", "美股投资经理", ["us"])],
    "desks": [("precious", "贵金属组", "futures", ["futures_cn:au", "futures_cn:ag", "comex:MGC", "comex:SIL"]),
              ("base_metals", "有色金属组", "futures", ["futures_cn:cu"]),
              ("index_futures", "股指期货组", "futures", ["futures_cn:IF"]),
              ("arbitrage", "跨品种套利组", "futures", []),
              ("cn_trend", "趋势龙头组", "cn_a", []), ("cn_value", "价值红利组", "cn_a", []),
              ("cn_rotation", "行业轮动组", "cn_a", []), ("cn_event", "事件驱动组", "cn_a", []),
              ("hk_tech", "恒生科技组", "hk", []), ("hk_dividend", "高股息组", "hk", []),
              ("hk_southbound", "南向与AH价差组", "hk", []),
              ("us_momentum", "纳指动量组", "us", []), ("us_quality", "标普质量价值组", "us", []),
              ("us_earnings", "财报事件组", "us", []), ("us_china", "中概组", "us", [])],
    "seats": [("bull", "多方研究员", "正面", "独立写最有力的看多理由和成功概率"),
              ("bear", "反方研究员", "反面", "独立写最有力的反对理由和反证价"),
              ("blind", "盲点员", "看不到的", "事前验尸；写出可核对的风险时可强制半仓"),
              ("lead", "主理人", "中间", "放行 / 否决 / 半仓，按各席位可信度加权")],
    "programs": [("gates", "量化检验", "八道关卡和影子观察，没过不上线"),
                 ("execution", "执行", "次日开盘窗口限价，超计划价不追"),
                 ("hard_risk", "硬风控", "单笔亏损上限、熔断、总敞口，AI 无权改")],
}
MARKET_NAME = {"futures": "贵金属与期货", "cn_a": "A 股", "hk": "港股", "us": "美股"}
SEAT_KEYS = ("bull", "bear", "blind", "lead")
LEGACY_COUNCIL = {"多方研究员": "bull", "反方研究员": "bear", "主席": "lead"}  # V1.5 council → desk seat


def _rows(store, sql, args=()):
    try:
        return store.db.execute(sql, args).fetchall()
    except Exception:  # a table that is not there yet means no records
        return []


def _loads(raw):
    try:
        v = json.loads(raw) if raw else {}
        return v if isinstance(v, (dict, list)) else {}
    except (TypeError, ValueError):
        return {}


def product_of(symbol: str) -> str:
    m = re.match(r"[A-Za-z]+", symbol or "")
    return m.group(0) if m else ""


def roster() -> dict:
    """The roster in one shape, from the team config when it is installed, else the fallback copy."""
    try:
        from ..ai import roster as team  # lands with the V2 staffing work
        cfg = team.public()
        first = cfg["desks"][0]
        names = {s["role"]: s for s in first["seats"]}
        return {"source": "config/team.toml",
                "hq": [(h["id"], h["name"], h.get("view", ""), h.get("power", "")) for h in cfg["hq"]],
                "markets": [(m["market"], m["name"], list(m["members"])) for m in cfg["markets"]],
                "desks": [(d["id"], d["name"], d["market"], list(d.get("products", []))) for d in cfg["desks"]],
                "seats": [(k, names[k]["name"], names[k]["view"], names[k]["power"]) for k in SEAT_KEYS],
                "programs": [(p["id"], p["name"], p.get("power", "")) for p in first["programs"]]}
    except Exception:  # not installed yet, or the config does not parse: use the copy
        return {"source": "交易台内置副本", **FALLBACK}


def desk_of(r: dict, market: str, symbol: str) -> str | None:
    """Which desk owns a product, from its 市场:品种 list (au2702 on futures_cn → precious)."""
    key = f"{market}:{product_of(symbol)}"
    for did, _n, _m, products in r["desks"]:
        if key in products:
            return did
    return None


def _hour(ts, now: datetime) -> int | None:
    """Which of the last 24 hourly slots a timestamp falls in (23 = the most recent hour)."""
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if t.tzinfo is None and now.tzinfo is not None:
            t = t.replace(tzinfo=now.tzinfo)
        sec = (t - (now - timedelta(hours=24))).total_seconds()
    except (TypeError, ValueError):
        return None
    return min(23, int(sec // 3600)) if 0 <= sec <= 24 * 3600 else None


class _Seat:
    def __init__(self):
        self.calls = self.ok = 0
        self.hours = [0] * 24

    def add(self, ts, ok, now):
        h = _hour(ts, now)
        if h is None:
            return
        self.calls += 1
        self.ok += 1 if ok else 0
        self.hours[h] += 1

    def out(self):
        return {"calls": self.calls, "ok": self.ok, "live": self.calls > 0, "hours": self.hours}


def _text(ans, *keys) -> str:
    if not isinstance(ans, dict):
        return ""
    for k in keys:
        v = ans.get(k)
        if v not in (None, ""):
            return str(v)[:240]
    return ""


def _meetings(store, r, did, products, n=8):
    """The desk's recent meetings: V2 seat meetings first, then V1.5 council sessions on its products."""
    rows = _rows(store, "SELECT meeting, ts, symbol, side, setup, seat, p_win, verdict, answer, hit, brier "
                        "FROM seat_opinions WHERE desk=? ORDER BY ts DESC LIMIT 160", (did,))
    by: dict[str, dict] = {}
    for meeting, ts, sym, side, setup, seat, p, verdict, answer, hit, brier in rows:
        m = by.setdefault(meeting, {"ts": ts, "symbol": sym, "side": side, "setup": setup, "source": "V2 单品种会议",
                                    "seats": {}, "verdict": ""})
        ans = _loads(answer)
        say = {"bull": _text(ans, "case"), "bear": _text(ans, "case"),
               "blind": _text(ans, "premortem", "risk"), "lead": _text(ans, "thesis")}.get(seat, "")
        extra = {"bear": _text(ans, "invalidation"), "blind": _text(ans, "check"), "lead": _text(ans, "bear_case")}.get(seat, "")
        m["seats"][seat] = {"say": say, "extra": extra, "p": p, "hit": hit, "brier": brier, "view": "",
                            "flag": bool(ans.get("force_half")) if seat == "blind" and isinstance(ans, dict) else None}
        if seat == "lead":
            m["verdict"] = verdict
    out = sorted(by.values(), key=lambda x: x["ts"], reverse=True)[:n]
    if len(out) < n and products:
        for fp, ts, mkt, sym, side, setup, action in _rows(
                store, "SELECT r.fingerprint, d.ts, d.market, d.symbol, d.side, d.setup, d.action FROM council_requests r "
                       "JOIN decisions d ON d.id=r.decision_id ORDER BY d.ts DESC LIMIT 40"):
            if len(out) >= n or desk_of(r, mkt, sym) != did:
                continue
            seats = {}
            for role, answer in _rows(store, "SELECT role, answer FROM council_opinions WHERE fingerprint=?", (fp,)):
                k = LEGACY_COUNCIL.get(role)
                if k:
                    a = _loads(answer)
                    seats[k] = {"say": _text(a, "reason"), "extra": _text(a, "invalidation"), "p": None, "hit": None,
                                "brier": None, "view": _text(a, "view"), "flag": None}
            out.append({"ts": ts, "symbol": sym, "side": side, "setup": setup, "source": "V1.5 议事会", "seats": seats,
                        "verdict": action})
    return out


def _scorecard(store, did):
    """How each seat has scored so far (7-day Brier on its p_win): the desk's learning record."""
    out = {}
    for seat, n, hits, brier in _rows(store, "SELECT seat, count(*), sum(hit), avg(brier) FROM seat_opinions "
                                             "WHERE desk=? AND hit IS NOT NULL GROUP BY seat", (did,)):
        out[seat] = {"n": n, "hit_rate": round((hits or 0) / n, 3) if n else None,
                     "brier": round(brier, 3) if brier is not None else None}
    return out


def _detail(store, r, did, mkey, members, products, now):
    week = (now - timedelta(days=7)).isoformat()
    day3 = (now - timedelta(days=3)).date().isoformat()
    prods = {p.split(":", 1)[1] for p in products}

    def mine(m, s):
        return f"{m}:{product_of(s)}" in products

    decisions = [{"ts": ts, "market": m, "symbol": s, "side": side, "setup": setup, "action": act, "mode": mode,
                  "reason": (why or "")[:200]}
                 for ts, m, s, side, setup, act, mode, why in _rows(
                     store, "SELECT ts, market, symbol, side, setup, action, mode, reason FROM decisions "
                            "WHERE ts>=? ORDER BY ts DESC LIMIT 400", (week,)) if mine(m, s)][:12]
    used = {d["setup"] for d in decisions}
    ph = ",".join("?" * len(members))
    trials = []
    for ts, m, name, tier, author, gates in _rows(
            store, f"SELECT ts, market, name, tier, author, gates FROM trials WHERE market IN ({ph}) "
                   f"ORDER BY ts DESC LIMIT 60", tuple(members)):
        g = _loads(gates)
        passed = sum(1 for x in g if isinstance(x, dict) and x.get("passed") is True) if isinstance(g, list) else 0
        trials.append({"ts": ts, "market": m, "name": name, "tier": tier, "author": author, "passed": passed,
                       "used": name in used})
    trials.sort(key=lambda t: (not t["used"], t["tier"] != "formal"))  # stable: newest first within each group
    ideas = [{"day": d, "market": m, "setup": s, "period": p, "why": (w or "")[:160], "status": st, "result": (res or "")[:160]}
             for d, m, s, p, w, st, res in _rows(
                 store, f"SELECT day, market, setup, period, why, status, result FROM research_ideas WHERE market IN ({ph}) "
                        f"ORDER BY day DESC, id DESC LIMIT 8", tuple(members))]
    theses = [{"opened": o, "symbol": s, "side": side, "setup": setup, "claim": c, "bear": b, "invalid": inv,
               "invalid_price": ip, "status": st, "outcome": oc}
              for o, s, side, setup, c, b, inv, ip, st, oc in _rows(
                  store, f"SELECT opened, symbol, side, setup, claim, bear_case, invalidation, invalid_price, status, outcome "
                         f"FROM theses WHERE market IN ({ph}) ORDER BY opened DESC LIMIT 40", tuple(members))
              if product_of(s) in prods][:6]
    fills = [{"ts": ts, "symbol": s, "side": side, "qty": q, "price": px, "mode": mode, "tag": tag}
             for ts, m, s, side, q, px, mode, tag in _rows(
                 store, "SELECT ts, market, symbol, side, qty, price, mode, tag FROM fills WHERE ts>=? "
                        "ORDER BY ts DESC LIMIT 300", (week,)) if mine(m, s)][:8]
    memos = [{"day": d, "seat": seat, "body": (body or "")[:400]}
             for d, seat, body in _rows(store, "SELECT day, seat, body FROM team_memos WHERE day>=? AND seat IN (?,?,?,?) "
                                               "ORDER BY day DESC, seat", (day3, "macro", "redteam", "cio", "pm." + mkey))][:6]
    flags = [{"day": d, "scope": sc, "action": a, "seat": seat, "reason": (why or "")[:200]}
             for d, sc, tgt, a, seat, why in _rows(store, "SELECT day, scope, target, action, seat, reason FROM team_flags "
                                                          "WHERE day>=? ORDER BY day DESC", (day3,))
             if (sc == "desk" and tgt == did) or (sc in ("market", "budget") and tgt == mkey)][:5]
    scores = [{"day": d, "market": m, "bias": b, "p_up": p, "hit": h, "brier": br}
              for d, m, b, p, h, br in _rows(store, f"SELECT day, market, bias, p_up, hit, brier FROM research_scores "
                                                    f"WHERE market IN ({ph}) ORDER BY day DESC LIMIT 8", tuple(members))]
    meetings = _meetings(store, r, did, products)
    card = _scorecard(store, did)
    flow = [["学习", len(ideas)], ["检验", len(trials)], ["签署", sum(t["tier"] == "formal" for t in trials)],
            ["开会", len(meetings)], ["决策", len(decisions)], ["成交", len(fills)],
            ["复盘", sum(v["n"] for v in card.values())]]
    return {"meetings": meetings, "scorecard": card, "ideas": ideas, "trials": trials[:10], "decisions": decisions,
            "theses": theses, "fills": fills, "memos": memos, "flags": flags, "scores": scores, "flow": flow}


def build(store, now: datetime) -> dict:
    r = roster()
    since = (now - timedelta(hours=24)).isoformat()
    week = (now - timedelta(days=7)).isoformat()
    hq = {k: _Seat() for k, *_ in r["hq"]}
    pm = {k: _Seat() for k, *_ in r["markets"]}
    desk = {d[0]: {k: _Seat() for k in SEAT_KEYS} for d in r["desks"]}
    member = {c: k for k, _n, codes in r["markets"] for c in codes}

    for ts, market, role, ok in _rows(store, "SELECT ts, market, role, ok FROM ai_calls WHERE ts>=?", (since,)):
        market, role = str(market), str(role)
        if market == "hq" and role.startswith("hq_") and role[3:] in hq:
            hq[role[3:]].add(ts, ok, now)
        elif role.startswith("review") and "review" in hq:
            hq["review"].add(ts, ok, now)
        elif role.startswith("mpm_") and role[4:] in pm:
            pm[role[4:]].add(ts, ok, now)
        elif role == "pm" and market in member:  # the V1.5 single-call investment manager
            pm[member[market]].add(ts, ok, now)
    for seat, created in _rows(store, "SELECT seat, created FROM team_memos WHERE created>=?", (since,)):
        if seat in hq:
            hq[seat].add(created, 1, now)
    for ts, did, seat in _rows(store, "SELECT ts, desk, seat FROM seat_opinions WHERE ts>=?", (since,)):
        if did in desk and seat in desk[did]:
            desk[did][seat].add(ts, 1, now)
    for ts, mkt, sym, role, status in _rows(
            store, "SELECT o.received, d.market, d.symbol, o.role, o.status FROM council_opinions o "
                   "JOIN council_requests q ON q.fingerprint=o.fingerprint JOIN decisions d ON d.id=q.decision_id "
                   "WHERE o.received>=?", (since,)):
        k, did = LEGACY_COUNCIL.get(role), desk_of(r, mkt, sym)
        if k and did in desk:
            desk[did][k].add(ts, status == "valid", now)

    props: dict[str, int] = {}
    for market, symbol in _rows(store, "SELECT market, symbol FROM decisions WHERE ts>=?", (week,)):
        did = desk_of(r, str(market), symbol)
        if did:
            props[did] = props.get(did, 0) + 1
    trials = {m for (m,) in _rows(store, "SELECT DISTINCT market FROM trials WHERE ts>=?", ((now - timedelta(days=90)).isoformat(),))}
    filled = {f"{m}:{product_of(s)}" for m, s in _rows(store, "SELECT DISTINCT market, symbol FROM fills WHERE ts>=?", (week,))}
    beat = bool(store.get("runner_heartbeat"))

    hq_out = [{"key": k, "name": n, "view": v, "duty": d, **hq[k].out()} for k, n, v, d in r["hq"]]
    markets = []
    for mk, pm_name, codes in r["markets"]:
        groups = []
        for did, dname, dm, products in r["desks"]:
            if dm != mk:
                continue
            seats = [{"key": k, "name": n, "view": v, "power": p, **desk[did][k].out()} for k, n, v, p in r["seats"]]
            prog = [{"key": r["programs"][0][0], "live": bool(products) and any(c in trials for c in codes)},
                    {"key": r["programs"][1][0], "live": any(p in filled for p in products)},
                    {"key": r["programs"][2][0], "live": bool(products) and beat}]
            groups.append({"key": did, "name": dname, "products": products, "trading": bool(products),
                           "seats": seats, "program": prog, "proposals_7d": props.get(did, 0),
                           "calls": sum(s["calls"] for s in seats),
                           "detail": _detail(store, r, did, mk, codes, products, now)})
        markets.append({"key": mk, "name": MARKET_NAME.get(mk, mk),
                        "pm": {"key": "pm." + mk, "name": pm_name, **pm[mk].out()}, "groups": groups})
    ai_seats = len(hq_out) + sum(1 + len(r["seats"]) * len(m["groups"]) for m in markets)
    live = sum(s["live"] for s in hq_out) + sum(m["pm"]["live"] + sum(s["live"] for g in m["groups"] for s in g["seats"])
                                               for m in markets)
    return {"version": "V2", "source": r["source"], "seats": ai_seats, "live": live, "hq": hq_out, "markets": markets,
            "program": [{"key": k, "name": n, "duty": d} for k, n, d in r["programs"]],
            "seat_names": [{"key": k, "name": n, "view": v, "power": p} for k, n, v, p in r["seats"]]}
