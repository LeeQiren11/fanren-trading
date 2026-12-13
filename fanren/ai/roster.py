"""AI team roster V2 (config/team.toml): who sits where, what each seat sees and may do.

Three tiers: headquarters (5 seats), market investment managers (4), and 15 single-product desks with
4 AI seats each (bull, bear, blind-spot, lead) = 69 AI seats. Every desk also has 3 program seats
(gates, execution, hard risk) that never call the AI. Under HQ the research centre (V2 supplement)
adds three groups with 16 new AI seats (85 in all): world-system rules, macro and geopolitical
outlook, behavioural finance. A group with active=false is on the roster but makes no AI call yet.
The roster is data for the meetings and for the trading desk page (team network graph); changing it
never widens what the AI may do.
"""
from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Optional

TEAM = Path(__file__).resolve().parents[2] / "config" / "team.toml"
DESK_SEATS = ("bull", "bear", "blind", "lead")
RESEARCH_GROUPS = ("rules", "outlook", "psych")


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    cfg = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    seats = [s["id"] for s in cfg.get("seats", [])]
    if tuple(seats) != DESK_SEATS:
        raise ValueError(f"组内席位必须是 {DESK_SEATS}")
    ids = [d["id"] for d in cfg.get("desks", [])]
    if len(ids) != len(set(ids)):
        raise ValueError("组名重复")
    owner: dict[str, str] = {}
    for d in cfg["desks"]:
        for p in d.get("products", []):
            if p in owner:
                raise ValueError(f"{p} 同时属于 {owner[p]} 和 {d['id']}")
            owner[p] = d["id"]
    b = cfg.get("budget", {})
    if int(b.get("reserve_trading_day", 0)) >= int(b.get("day_total", 5000)) or \
            int(b.get("reserve_trading_hour", 0)) >= int(b.get("hour_total", 500)):
        raise ValueError("交易决策预留额度必须小于总上限")
    groups = [g["id"] for g in cfg.get("research", [])]
    if any(g not in RESEARCH_GROUPS for g in groups) or len(groups) != len(set(groups)):
        raise ValueError(f"研究中心的组只能是 {RESEARCH_GROUPS}，且不能重复")
    rs = [x["id"] for g in cfg.get("research", []) for x in g["seats"]]
    if len(rs) != len(set(rs)):
        raise ValueError("研究中心席位重复")
    return cfg


def load(path: Path = TEAM) -> dict:
    return _load(str(path))


def settings(path: Path = TEAM) -> dict:
    return dict(load(path).get("team", {}))


def desk_for(market: str, product: str, path: Path = TEAM) -> Optional[dict]:
    key = f"{market}:{product}"
    for d in load(path)["desks"]:
        if key in d.get("products", []):
            return d
    return None


def market_of(market: str, path: Path = TEAM) -> Optional[dict]:
    """The market-manager group (futures / cn_a / hk / us) a trading market belongs to."""
    for m in load(path)["markets"]:
        if market in m["members"]:
            return m
    return None


def seat_name(seat: str, path: Path = TEAM) -> str:
    cfg = load(path)
    for s in cfg["seats"] + cfg["hq"] + cfg["markets"] + [x for g in cfg.get("research", []) for x in g["seats"]]:
        if s["id"] == seat:
            return s["name"]
    return seat


def caps(day_limit: int | None = None, path: Path = TEAM) -> dict:
    """Runaway-safety caps (jay, 2026-12-13): per hour and per day, with a share kept back for trading
    decisions so research and meetings stop first. The operator's daily number (settings page
    ai_daily_calls) replaces day_total; the trading reserve scales with it."""
    b = load(path).get("budget", {})
    base = int(b.get("day_total", 5000)) or 1
    day = int(day_limit) if day_limit is not None else base
    return dict(day=day, hour=int(b.get("hour_total", 500)),
                reserve_day=int(b.get("reserve_trading_day", 0)) * day // base,
                reserve_hour=int(b.get("reserve_trading_hour", 0)))


def layer_of(market: str, role: str) -> str:
    """'trading' (desk meetings and rechecks: decisions on a live proposal) or 'research' (HQ and market
    meetings, the research desk, the research centre, weekly review). Research stops first.
    The stock-picking department (fanren/selection/team.py, roles "selection:<seat>") is research too:
    its weekly vetoes must never use the quota kept for live trading decisions."""
    if role.startswith("selection:"):
        return "research"
    if role.startswith(("desk_", "recheck")) or role in ("pm", "council"):
        return "trading"
    if market in ("research", "hq") or role.startswith(("hq_", "mpm_", "review", "rules_", "outlook_", "psych_")):
        return "research"
    return "trading"


def research_groups(path: Path = TEAM) -> list[dict]:
    return [dict(g) for g in load(path).get("research", [])]


def research_active(group: str, path: Path = TEAM) -> bool:
    return any(g["id"] == group and g.get("active", False) for g in load(path).get("research", []))


def public(path: Path = TEAM) -> dict:
    """The roster for the trading desk page: tiers, seats, names, views, powers, counts."""
    cfg = load(path)
    seat = {s["id"]: s for s in cfg["seats"]}
    desks = [dict(id=d["id"], name=d["name"], market=d["market"], products=list(d.get("products", [])),
                  trading=bool(d.get("products")),
                  seats=[dict(id=f"{d['id']}.{k}", role=k, name=seat[k]["name"], view=seat[k]["view"],
                              power=seat[k]["power"]) for k in DESK_SEATS],
                  programs=[dict(p) for p in cfg.get("programs", [])]) for d in cfg["desks"]]
    hq = [dict(h) for h in cfg["hq"]]
    pms = [dict(id="pm." + m["id"], market=m["id"], name=m["name"], members=list(m["members"]), power=m["power"])
           for m in cfg["markets"]]
    research = [dict(id=g["id"], name=g["name"], question=g["question"], horizon=g["horizon"],
                     active=bool(g.get("active")), power=g["power"],
                     seats=[dict(x) for x in g["seats"]], programs=[dict(x) for x in g.get("programs", [])])
                for g in cfg.get("research", [])]
    new_research = sum(1 for g in research for x in g["seats"] if not x.get("existing"))
    return dict(version="V2", tiers=["总部", "研究中心", "市场", "单品种组"], hq=hq, research=research,
                markets=pms, desks=desks,
                ai_seats=len(hq) + len(pms) + len(desks) * len(DESK_SEATS) + new_research,
                program_seats=len(desks) * len(cfg.get("programs", [])) + sum(len(g["programs"]) for g in research),
                budget=caps(path=path))
