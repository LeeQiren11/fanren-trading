"""A-share sentiment cycle (情绪周期) from the limit-up ladder, and the "main theme" (主线) score.

Ported from tick-stock-panel (MIT, see NOTICE): backend/app/services/market_phase.py and the
main-line formula in docs/market-phase.md. Rewritten on plain Python (no polars); thresholds and rules
kept exactly as upstream calibrated them on 1454 trading days (2020-08 to 2026-08).

Use in this system: a risk-reduction input only (handbook: "情绪温度" for the A-share desk and the
"事件先否决" principle). It never creates a trade. Ebb (退潮) and ice (冰点) are reasons to cut size;
climax (高潮) is a reason not to chase. Six phases: ice 冰点, ignite 启动, rally 主升, climax 高潮,
ebb 退潮, repair 修复 (the fallback, about three quarters of all days upstream).
"""
from __future__ import annotations

from typing import Optional

PHASE_LABELS = {"ice": "冰点", "ignite": "启动", "rally": "主升", "climax": "高潮", "ebb": "退潮", "repair": "修复"}

CLIMAX_GE2, CLIMAX_FIRST_BOARD = 50, 220
RALLY_HEIGHT, RALLY_GE2, RALLY_PROMO = 7, 15, 0.23
RALLY_PROMO_ALT, RALLY_GE2_ALT, RALLY_HEIGHT_ALT = 0.30, 12, 5
EBB_PROMO, EBB_PROMO_STRICT, EBB_SEAL = 0.15, 0.13, 0.57
EBB_RECENT_GE2, EBB_RECENT_HEIGHT = 12, 6
IGNITE_GE2_DELTA, IGNITE_GE2, IGNITE_PROMO = 3, 8, 0.20
IGNITE_HEIGHT_DELTA, IGNITE_HEIGHT, IGNITE_PROMO_SOFT = 1, 5, 0.19
ICE_HEIGHT, ICE_GE2, ICE_FIRST_BOARD = 4, 6, 24
PROMO_MIN_POOL = 10
EMA_ALPHA = 1.0 / 3.0
CONFIRM_DAYS = 2
POSITIVE = frozenset({"climax", "rally", "ignite"})
VETO_STATES = frozenset({"weak", "lean_weak"})

# what the desk does with each phase (our own policy, not upstream's): size multiplier for new longs
SIZE_BY_PHASE = {"ice": 0.5, "ebb": 0.5, "climax": 0.5, "repair": 1.0, "ignite": 1.0, "rally": 1.0}


def ladder_row(consec_today: dict[str, int], consec_prev: dict[str, int], seal_rate: Optional[float]) -> dict:
    """One day's ladder metrics from consecutive limit-up counts per stock (0 = not limit-up today).
    ``consec_prev`` is the previous trading day's counts, for the promotion rate (晋级率)."""
    vals = [v for v in consec_today.values() if v > 0]
    height = max(vals, default=0)
    rungs = len({v for v in vals if v >= 2})
    pool = [s for s, v in consec_prev.items() if v >= 1]
    ok = sum(1 for s in pool if consec_today.get(s, 0) == consec_prev[s] + 1)
    return {
        "max_consecutive": height,
        "first_board": sum(1 for v in vals if v == 1),
        "ge2_count": sum(1 for v in vals if v >= 2),
        "ge3_count": sum(1 for v in vals if v >= 3),
        "ge5_count": sum(1 for v in vals if v >= 5),
        "ladder_completeness": round(rungs / (height - 1), 4) if height >= 3 else 0.0,
        "promo_pool": len(pool),
        "promo_rate": round(ok / len(pool), 4) if len(pool) >= PROMO_MIN_POOL else None,
        "seal_rate": seal_rate,
    }


def _ema(values: list[Optional[float]], alpha: float = EMA_ALPHA) -> list[float]:
    out: list[Optional[float]] = []
    cur = None
    for v in values:
        if v is None or v != v:
            out.append(cur)
            continue
        cur = v if cur is None else cur + alpha * (v - cur)
        out.append(cur)
    first = next((i for i, x in enumerate(out) if x is not None), None)
    if first is None:
        return [0.0] * len(values)
    for i in range(first):
        out[i] = out[first]
    return out  # type: ignore[return-value]


def classify(rows: list[dict], states: Optional[list[str]] = None) -> list[str]:
    """Phase per day for a date-ordered list of ladder rows (keys as in ``ladder_row``).
    ``states``: optional broad-market state per day ('weak'/'lean_weak' veto positive phases)."""
    def col(k):
        return _ema([None if r.get(k) is None else float(r[k]) for r in rows])
    h, fb, g2, pr, sr = (col(k) for k in ("max_consecutive", "first_board", "ge2_count", "promo_rate", "seal_rate"))

    def raw(i: int) -> str:
        g2p, hp = g2[max(0, i - 5)], h[max(0, i - 5)]
        if g2[i] >= CLIMAX_GE2 or fb[i] >= CLIMAX_FIRST_BOARD:
            return "climax"
        if h[i] >= RALLY_HEIGHT and g2[i] >= RALLY_GE2 and pr[i] >= RALLY_PROMO:
            return "rally"
        if pr[i] >= RALLY_PROMO_ALT and g2[i] >= RALLY_GE2_ALT and h[i] >= RALLY_HEIGHT_ALT:
            return "rally"
        if h[i] <= ICE_HEIGHT and g2[i] <= ICE_GE2 and fb[i] <= ICE_FIRST_BOARD:
            return "ice"
        from_high = g2p >= EBB_RECENT_GE2 or hp >= EBB_RECENT_HEIGHT
        if from_high and pr[i] <= EBB_PROMO and g2[i] < g2p:
            return "ebb"
        if pr[i] <= EBB_PROMO_STRICT and sr[i] <= EBB_SEAL:
            return "ebb"
        if g2[i] - g2p >= IGNITE_GE2_DELTA and g2[i] >= IGNITE_GE2 and pr[i] >= IGNITE_PROMO:
            return "ignite"
        if h[i] - hp >= IGNITE_HEIGHT_DELTA and h[i] >= IGNITE_HEIGHT and pr[i] >= IGNITE_PROMO_SOFT:
            return "ignite"
        return "repair"

    labels: list[str] = []
    current = pending = None
    run = 0
    for i in range(len(rows)):
        r = raw(i)
        if states is not None and r in POSITIVE and states[i] in VETO_STATES:
            r = "repair"
        if current is None or r == current:
            current = r if current is None else current
            pending, run = None, 0
        else:
            run = run + 1 if r == pending else 1
            pending = r
            if run >= CONFIRM_DAYS:
                current, pending, run = r, None, 0
        labels.append(current)
    return labels


def mainline_scores(groups: dict[str, list[tuple[str, int, float]]], min_limit_ups: int = 3) -> list[dict]:
    """Main-theme ranking for one day. groups: concept -> [(symbol, consecutive_limit_ups, amount)] for
    its member stocks that hit limit-up today. Score = 0.35*limit-up count + 0.25*highest board
    + 0.25*ladder rungs + 0.15*2-board width, each as a cross-sectional percentile rank."""
    rows = []
    for name, members in groups.items():
        ups = [m for m in members if m[1] >= 1]
        if len(ups) < min_limit_ups:
            continue
        leader = max(ups, key=lambda m: (m[1], m[2]))
        rows.append({"concept": name, "limit_up_count": len(ups), "max_boards": max(m[1] for m in ups),
                     "rungs_filled": len({m[1] for m in ups if m[1] >= 2}),
                     "ge2_count": sum(1 for m in ups if m[1] >= 2), "leader": leader[0]})
    if not rows:
        return []

    def rank(key):
        vals = sorted(r[key] for r in rows)
        n = len(vals)
        return {id(r): (sum(1 for v in vals if v <= r[key]) / n) for r in rows}
    rk = {k: rank(k) for k in ("limit_up_count", "max_boards", "rungs_filled", "ge2_count")}
    for r in rows:
        r["score"] = round(0.35 * rk["limit_up_count"][id(r)] + 0.25 * rk["max_boards"][id(r)]
                           + 0.25 * rk["rungs_filled"][id(r)] + 0.15 * rk["ge2_count"][id(r)], 4)
    return sorted(rows, key=lambda r: -r["score"])
