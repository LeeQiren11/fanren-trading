"""AI team roster V2 (config/team.toml): who sits where, what each seat sees and may do.

Three tiers: headquarters (5 seats), market investment managers (4), and 15 single-product desks with
4 AI seats each (bull, bear, blind-spot, lead) = 69 AI seats. Every desk also has 3 program seats
(gates, execution, hard risk) that never call the AI. The roster is data for the meetings and for
the trading desk page (team network graph); changing it never widens what the AI may do.
"""
from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Optional

TEAM = Path(__file__).resolve().parents[2] / "config" / "team.toml"
DESK_SEATS = ("bull", "bear", "blind", "lead")
LAYERS = ("desk", "meeting", "recheck")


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
    budget = cfg.get("budget", {})
    if sum(int(budget.get(k, 0)) for k in LAYERS) > int(budget.get("total", 600)):
        raise ValueError("各层额度之和超过总上限")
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
    for s in cfg["seats"] + cfg["hq"] + cfg["markets"]:
        if s["id"] == seat:
            return s["name"]
    return seat


def layer_limits(total: int, path: Path = TEAM) -> dict:
    """Per-layer daily quotas, scaled up with the operator's total (settings page ai_daily_calls).
    Below the configured total the layers are not split (too few calls to share): only the total applies."""
    b = load(path).get("budget", {})
    base = int(b.get("total", 600)) or 1
    if total < base:
        return {}
    return {k: max(1, int(b.get(k, 0)) * total // base) if int(b.get(k, 0)) else 0 for k in LAYERS}


def layer_of(market: str, role: str) -> str:
    """Which budget layer a call belongs to. Research, HQ and market meetings share 'meeting'.
    The stock-picking department (fanren/selection/team.py, roles "selection:<seat>") is research too,
    so its weekly vetoes never use the single-product desks' share."""
    if role.startswith("selection:"):
        return "meeting"
    if role.startswith("recheck"):
        return "recheck"
    if market in ("research", "hq") or role.startswith(("hq_", "mpm_", "review")):
        return "meeting"
    return "desk"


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
    return dict(version="V2", tiers=["总部", "市场", "单品种组"], hq=hq, markets=pms, desks=desks,
                ai_seats=len(hq) + len(pms) + len(desks) * len(DESK_SEATS),
                program_seats=len(desks) * len(cfg.get("programs", [])), budget=dict(cfg.get("budget", {})))
