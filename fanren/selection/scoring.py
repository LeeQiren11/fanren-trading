"""Layer 3, the scoring (方案第 7 节“打分方法”). Plain, fixed and checkable:

1. each factor across the day's pool: clip at the 1st / 99th percentile (winsorize);
2. z-score inside the industry (industries with fewer than 5 names use the whole pool);
3. remove size: regress the z-scores on log market cap and keep the residual, re-scaled to unit spread;
4. family score = mean of the family's available factors; a name missing more than half of a family's
   factors gets 0 for that family and a flag (missing is neutral, not good and not bad);
5. composite = equal-weight mean of family scores, using ONLY factors that passed the cross-sectional
   gates (``allowed``). Until a factor has passed, scores are computed and shown but marked unproven,
   and nothing downstream may trade on them.

No weights are fitted: equal weights cannot overfit, and every weight change would have to go through
the gates again under a new name.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, pstdev
from typing import Iterable, Optional

from . import factors as F

MIN_VALID = 10
MIN_INDUSTRY = 5


def winsorize(vals: dict[str, float], p: float = 0.01) -> dict[str, float]:
    xs = sorted(vals.values())
    if len(xs) < 3:
        return dict(vals)
    lo = xs[int(math.ceil(p * (len(xs) - 1)))]
    hi = xs[int(math.floor((1 - p) * (len(xs) - 1)))]
    return {k: min(max(v, lo), hi) for k, v in vals.items()}


def _z(vals: dict[str, float]) -> dict[str, float]:
    if len(vals) < 2:
        return {k: 0.0 for k in vals}
    m, sd = fmean(vals.values()), pstdev(vals.values())
    return {k: 0.0 if sd == 0 else (v - m) / sd for k, v in vals.items()}


def industry_z(vals: dict[str, float], industry: dict[str, Optional[str]]) -> dict[str, float]:
    groups: dict[str, dict[str, float]] = {}
    for k, v in vals.items():
        groups.setdefault(industry.get(k) or "?", {})[k] = v
    small = {k: v for g, xs in groups.items() if len(xs) < MIN_INDUSTRY or g == "?" for k, v in xs.items()}
    out: dict[str, float] = {}
    for g, xs in groups.items():
        if len(xs) >= MIN_INDUSTRY and g != "?":
            out.update(_z(xs))
    if small:
        # small industries are scaled against the whole pool so one-name industries do not get 0
        m, sd = fmean(vals.values()), pstdev(vals.values())
        out.update({k: 0.0 if sd == 0 else (v - m) / sd for k, v in small.items()})
    return out


def size_neutral(z: dict[str, float], mcap: dict[str, Optional[float]]) -> dict[str, float]:
    pts = [(k, math.log(mcap[k]), v) for k, v in z.items() if mcap.get(k) and mcap[k] > 0]
    if len(pts) < 3:
        return dict(z)
    mx = fmean(p[1] for p in pts)
    my = fmean(p[2] for p in pts)
    sxx = sum((p[1] - mx) ** 2 for p in pts)
    b = 0.0 if sxx == 0 else sum((p[1] - mx) * (p[2] - my) for p in pts) / sxx
    res = {k: v - my - b * (x - mx) for k, x, v in pts}
    sd = pstdev(res.values())
    res = {k: 0.0 if sd == 0 else v / sd for k, v in res.items()}
    for k in z:                     # no market cap: keep the industry z (cannot be size-adjusted)
        res.setdefault(k, z[k])
    return res


@dataclass
class Row:
    symbol: str
    composite: float
    families: dict[str, float]
    factors: dict[str, Optional[float]]       # neutralized z, None when missing
    raw: dict[str, Optional[float]]
    flags: list[str] = field(default_factory=list)


@dataclass
class Section:
    market: str
    day: date
    rows: list[Row]                            # best first
    used: list[str]                            # factors that entered the composite
    dropped: dict[str, str]                    # factor -> why it was left out today
    proven: bool                               # True only when every used factor passed the gates

    def to_json(self) -> dict:
        return {"market": self.market, "day": self.day.isoformat(), "proven": self.proven, "used": self.used,
                "dropped": self.dropped,
                "rows": [{"symbol": r.symbol, "composite": round(r.composite, 4),
                          "families": {k: round(v, 4) for k, v in r.families.items()},
                          "factors": {k: None if v is None else round(v, 4) for k, v in r.factors.items()},
                          "flags": r.flags} for r in self.rows]}


def score(market: str, day: date, raw: dict[str, dict[str, Optional[float]]], families: Iterable[str],
          industry: dict[str, Optional[str]], mcap: dict[str, Optional[float]],
          allowed: Optional[set[str]] = None) -> Section:
    """``raw``: symbol -> factor -> raw value. ``allowed``: factors that passed the gates (None = none yet,
    so every menu factor is scored but the section is unproven)."""
    fams = [f for f in families if f in F.FAMILIES]
    menu = [f for fam in fams for f in F.FAMILIES[fam]]
    use = [f for f in menu if allowed is None or f in allowed]
    dropped: dict[str, str] = {f: "未过关卡" for f in menu if f not in use}
    neutral: dict[str, dict[str, float]] = {}
    for f in use:
        vals = {s: v[f] for s, v in raw.items() if v.get(f) is not None}
        if len(vals) < MIN_VALID:
            dropped[f] = f"有效数据只有 {len(vals)} 个"
            continue
        neutral[f] = size_neutral(industry_z(winsorize(vals), industry), mcap)
    used = [f for f in use if f in neutral]
    rows = []
    for s in raw:
        fam_scores, flags, fz = {}, [], {}
        for fam in fams:
            fs = [f for f in F.FAMILIES[fam] if f in neutral]
            if not fs:
                continue
            have = [neutral[f][s] for f in fs if s in neutral[f]]
            for f in fs:
                fz[f] = neutral[f].get(s)
            if len(have) * 2 < len(fs):
                fam_scores[fam] = 0.0
                flags.append(f"{fam} 缺数据")
            else:
                fam_scores[fam] = fmean(have)
        comp = fmean(fam_scores.values()) if fam_scores else 0.0
        rows.append(Row(s, comp, fam_scores, fz, dict(raw[s]), flags))
    rows.sort(key=lambda r: (-r.composite, r.symbol))
    return Section(market, day, rows, used, dropped, allowed is not None and bool(used))


def run(store, cfg: dict, market: str, day: date, pool, allowed: Optional[set[str]] = None) -> Section:
    """Score the hard-filtered pool of the day and keep it for the desk and the portfolio step."""
    mc = cfg["markets"][market]
    names = F.active(mc)
    raw = {}
    for s in pool.passed:
        x = F.load(store, market, s, day, str(mc.get("index", "")), pool.info.get(s, {}).get("mcap"))
        raw[s] = F.compute(x, names)
    sec = score(market, day, raw, mc.get("families", []), {s: pool.info.get(s, {}).get("industry") for s in raw},
                {s: pool.info.get(s, {}).get("mcap") for s in raw}, allowed)
    store.put(f"selection:scores:{market}", sec.to_json())
    return sec
