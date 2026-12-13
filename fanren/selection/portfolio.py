"""Layer 5, from a ranked list to a portfolio (方案第 9 节“组合构建与换仓”).

On the last trading day of each month:
1. forced sells: holdings that left the hard-filtered pool or that the AI team vetoed;
2. buffer: a holding stays while it ranks within 2 x hold_n; new names enter from the top in rank order,
   one name per company group (A+H / ADR dual listings), until hold_n names;
3. weights: equal weight tilted by inverse volatility, kept within tilt_low..tilt_high of equal weight;
   a "half" verdict halves the weight and the freed money stays in cash;
4. caps: single name <= max_weight; industry <= min(industry_max, benchmark share + industry_over_bench);
   two names with 60-day correlation above pair_corr together <= pair_max; excess goes to cash;
5. turnover: one-way turnover (forced sells not counted) at most monthly_turnover, by moving only part
   of the way from the old weights to the new ones;
6. lots: A shares in 100-share lots and no trade under min_trade; HK in each stock's board lot; US 1 share.

Size and beta exposure against the pool are measured and reported (style_band); they are not forced,
because forcing them would override the factor ranks. A holding down review_drawdown from its entry
is sent to the AI team for a forced review.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, median, pstdev
from typing import Optional

from . import pit


@dataclass
class Plan:
    market: str
    day: date
    weights: dict[str, float]                  # target weights after every rule (sum <= 1, rest is cash)
    shares: dict[str, int]                     # target shares after lot rounding
    trades: list[dict]                         # {symbol, side, qty, reason}
    cash: float
    forced: dict[str, str] = field(default_factory=dict)      # symbol -> why it must go
    checks: dict[str, str] = field(default_factory=dict)      # rule -> result in words
    review: list[str] = field(default_factory=list)            # down review_drawdown from entry

    def to_json(self) -> dict:
        return {"market": self.market, "day": self.day.isoformat(),
                "weights": {k: round(v, 5) for k, v in self.weights.items()}, "shares": self.shares,
                "trades": self.trades, "cash": round(self.cash, 5), "forced": self.forced, "checks": self.checks,
                "review": self.review}


def _cap_single(w: dict[str, float], cap: float) -> dict[str, float]:
    """Water-filling: names above the cap are cut to it and the excess goes to the others pro rata,
    repeated until nobody is above the cap (or everyone is at it; then the rest is cash)."""
    w = dict(w)
    total = sum(w.values())
    for _ in range(50):
        over = {k for k, v in w.items() if v > cap + 1e-12}
        if not over:
            break
        free = [k for k in w if k not in over and w[k] < cap - 1e-12]
        excess = sum(w[k] - cap for k in over)
        for k in over:
            w[k] = cap
        base = sum(w[k] for k in free)
        if not free or base <= 0:
            break
        for k in free:
            w[k] += excess * w[k] / base
    scale = min(1.0, total / sum(w.values())) if sum(w.values()) else 1.0
    return {k: v * scale for k, v in w.items()}


def _cap_groups(w: dict[str, float], groups: dict[str, Optional[str]], limit: dict[str, float]) -> dict[str, float]:
    w = dict(w)
    by: dict[str, list[str]] = {}
    for k in w:
        by.setdefault(groups.get(k) or "?", []).append(k)
    for g, ks in by.items():
        tot = sum(w[k] for k in ks)
        cap = limit.get(g, 1.0)
        if tot > cap > 0:
            for k in ks:
                w[k] *= cap / tot
    return w


def correlation(store, market: str, a: str, b: str, day: date, n: int = 60) -> Optional[float]:
    pa = {r.day: r.adj for r in pit.prices(store, market, a, day, n + 1)}
    pb = {r.day: r.adj for r in pit.prices(store, market, b, day, n + 1)}
    days = sorted(set(pa) & set(pb))
    if len(days) < n // 2:
        return None
    ra = [pa[y] / pa[x] - 1 for x, y in zip(days, days[1:])]
    rb = [pb[y] / pb[x] - 1 for x, y in zip(days, days[1:])]
    ma, mb = fmean(ra), fmean(rb)
    sa, sb = pstdev(ra), pstdev(rb)
    if sa == 0 or sb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / len(ra) / (sa * sb)


def build(store, cfg: dict, market: str, day: date, ranked: list[str], info: dict[str, dict],
          prev: dict[str, int], capital: float, verdicts: Optional[dict[str, str]] = None,
          vols: Optional[dict[str, float]] = None, entries: Optional[dict[str, float]] = None) -> Plan:
    """``ranked``: the scored pool, best first (only names that passed the hard filters). ``info``: pool
    info (industry, mcap, close, lot_size, group_id). ``prev``: current shares. ``verdicts``: symbol ->
    pass / half / veto from the AI team. ``vols``: annualised volatility. ``entries``: average cost."""
    mc, pc = cfg["markets"][market], cfg["portfolio"]
    verdicts, vols, entries = verdicts or {}, vols or {}, entries or {}
    hold_n = int(mc["hold_n"])
    rank = {s: i for i, s in enumerate(ranked)}
    plan = Plan(market, day, {}, {}, [], 1.0)

    for s in prev:
        if prev[s] <= 0:
            continue
        if s not in rank:
            plan.forced[s] = "已不在股票池（硬过滤剔除或退市）"
        elif verdicts.get(s) == "veto":
            plan.forced[s] = "AI 团队有证据否决"
        elif entries.get(s) and info.get(s, {}).get("close") and \
                info[s]["close"] <= entries[s] * (1 - float(pc["review_drawdown"])):
            plan.review.append(s)

    chosen: list[str] = []
    groups_used: set[str] = set()

    def take(s: str) -> bool:
        g = info.get(s, {}).get("group_id") or ""
        if g and g in groups_used:
            return False
        chosen.append(s)
        if g:
            groups_used.add(g)
        return True

    for s in sorted((s for s in prev if prev[s] > 0 and s not in plan.forced), key=lambda s: rank[s]):
        if rank[s] < 2 * hold_n:
            take(s)
    for s in ranked:
        if len(chosen) >= hold_n:
            break
        if s not in chosen and verdicts.get(s) != "veto":
            take(s)
    reasons = dict(plan.forced)
    for s in prev:
        if prev[s] > 0 and s not in chosen and s not in plan.forced:
            reasons[s] = f"排名跌出前 {2 * hold_n}" if rank[s] >= 2 * hold_n else "同一公司只留一只"

    if not chosen:
        plan.checks["组合"] = "没有可持有的股票，全部现金"
        plan.trades = [{"symbol": s, "side": "sell", "qty": q, "reason": reasons.get(s, "")} for s, q in prev.items() if q > 0]
        return plan

    # weights: equal, tilted by inverse volatility within the band
    eq = 1.0 / max(hold_n, len(chosen))
    vs = [vols[s] for s in chosen if vols.get(s)]
    mid = median(vs) if vs else None
    w = {}
    for s in chosen:
        tilt = 1.0 if not mid or not vols.get(s) else min(max(mid / vols[s], float(pc["tilt_low"])), float(pc["tilt_high"]))
        w[s] = eq * tilt
    tot = sum(w.values())
    full = min(1.0, len(chosen) * eq)
    w = {s: v / tot * full for s, v in w.items()}
    w = _cap_single(w, float(pc["max_weight"]))

    # industry caps against the pool's market-cap industry shares
    mcaps = {s: info[s].get("mcap") or 0.0 for s in ranked}
    tm = sum(mcaps.values()) or 1.0
    bench: dict[str, float] = {}
    for s, m in mcaps.items():
        ind = info[s].get("industry") or "?"
        bench[ind] = bench.get(ind, 0.0) + m / tm
    limits = {g: min(float(pc["industry_max"]), b + float(pc["industry_over_bench"])) for g, b in bench.items()}
    w = _cap_groups(w, {s: info[s].get("industry") or "?" for s in w}, limits)

    # highly correlated pairs (and same-group names, already one per group) together <= pair_max
    pairs = []
    names = sorted(w)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            c = correlation(store, market, a, b, day)
            if c is not None and c > float(pc["pair_corr"]) and w[a] + w[b] > float(pc["pair_max"]):
                k = float(pc["pair_max"]) / (w[a] + w[b])
                w[a] *= k
                w[b] *= k
                pairs.append(f"{a}/{b} 相关 {c:.2f}")
    if pairs:
        plan.checks["高相关"] = "；".join(pairs)

    for s, v in verdicts.items():
        if v == "half" and s in w:
            w[s] *= 0.5

    # turnover limit, forced sells excluded
    total_cap = capital
    old_w = {s: prev[s] * info.get(s, {}).get("close", 0.0) / total_cap for s in prev
             if prev[s] > 0 and s not in plan.forced and info.get(s, {}).get("close")}
    keys = set(old_w) | set(w)
    turn = sum(max(w.get(k, 0.0) - old_w.get(k, 0.0), 0.0) for k in keys)
    limit = float(pc["monthly_turnover"])
    if old_w and turn > limit:
        lam = limit / turn
        w = {k: old_w.get(k, 0.0) + lam * (w.get(k, 0.0) - old_w.get(k, 0.0)) for k in keys}
        w = {k: v for k, v in w.items() if v > 1e-6}
        plan.checks["换手"] = f"目标换手 {turn:.0%} 超过 {limit:.0%}，本月只走 {lam:.0%}"
    else:
        plan.checks["换手"] = f"单边换手 {turn:.0%}"

    # lots and minimum trade
    min_trade = float(mc.get("min_trade", "0"))
    shares: dict[str, int] = {}
    for s, v in w.items():
        px, lot = info[s].get("close"), int(info[s].get("lot_size") or 1)
        if not px:
            continue
        q = int(v * total_cap / px / lot) * lot
        old = prev.get(s, 0)
        if q != old and abs(q - old) * px < min_trade:
            q = old
        if q > 0:
            shares[s] = q
    plan.shares = shares
    plan.weights = {s: shares[s] * info[s]["close"] / total_cap for s in shares}
    plan.cash = 1.0 - sum(plan.weights.values())
    for s in sorted(set(prev) | set(shares)):
        d = shares.get(s, 0) - prev.get(s, 0)
        if d:
            plan.trades.append({"symbol": s, "side": "buy" if d > 0 else "sell", "qty": abs(d),
                                "reason": reasons.get(s, "新进" if d > 0 and not prev.get(s) else "调权重")})
    plan.checks.update(_style(plan.weights, info, ranked, vols, float(pc["style_band"])))
    return plan


def _style(w: dict[str, float], info: dict[str, dict], pool: list[str], vols: dict[str, float], band: float) -> dict[str, str]:
    out = {}
    tot = sum(w.values())
    if not tot:
        return out
    for label, val in (("规模", lambda s: math.log(info[s]["mcap"]) if info.get(s, {}).get("mcap") else None),
                       ("波动", lambda s: vols.get(s))):
        xs = {s: val(s) for s in pool}
        xs = {k: v for k, v in xs.items() if v is not None}
        if len(xs) < 3:
            continue
        m, sd = fmean(xs.values()), pstdev(xs.values())
        port = sum(w[s] * xs[s] for s in w if s in xs) / sum(w[s] for s in w if s in xs) if any(s in xs for s in w) else m
        z = 0.0 if sd == 0 else (port - m) / sd
        out[label] = f"偏离股票池 {z:+.2f} 个标准差{'（超出 ±' + str(band) + '，只记录）' if abs(z) > band else ''}"
    return out
