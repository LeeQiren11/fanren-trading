"""Cross-sectional gates for stock-picking factors (方案第 8 节“截面版八道关卡”).

The time-series gates in ``research/gates.py`` test one instrument's entries and exits; a stock-picking
factor is a ranking of many names, so its evidence is a monthly panel: on each rebalance day the
factor ranks the hard-filtered pool, and the panel holds every name's return to the next rebalance day.

G1 point-in-time     the panel was built by ``build_panel`` from the point-in-time store only
G2 enough sections   >= min_sections monthly sections with >= min_names names each
G3 development       top quintile beats the benchmark after costs, and still does at double costs
G4 hold-out          the last (1 - dev_frac) of the sections, opened once per factor fingerprint
G5 stability         >= wf_wins of 6 walk-forward windows win after costs, and quintiles line up
G6 significance      Newey-West t >= min_t on monthly excess returns, or on the monthly rank IC
G7 overfitting       deflated Sharpe >= dsr with the quarter's trial count, and PBO (CSCV) <= pbo
G8 random portfolios beats >= random_beat of random portfolios of the same size and industry mix

Four baselines are reported next to every result: the market index, the equal-weight filtered pool,
Greenblatt's magic formula (EBIT/EV + return on capital) and Blitz & van Vliet's conservative formula
(lowest-volatility half, ranked by net payout + 12-1 momentum). A factor that does not beat the index
and the equal-weight pool cannot be formal. A market without delisted-stock data is capped at
observation (survivorship bias cannot be ruled out).
"""
from __future__ import annotations

import itertools
import math
import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import fmean
from typing import Callable, Optional

from ..research.gates import Gate
from ..research.stats import deflated_sharpe, newey_west_t
from . import factors as F, pit, scoring, universe

PERIODS = 12          # monthly sections


@dataclass
class Section:
    day: date
    signal: dict[str, float]               # symbol -> score (higher = better)
    fwd: dict[str, float]                  # symbol -> return to the next rebalance day (delisting included)
    industry: dict[str, Optional[str]] = field(default_factory=dict)
    bench: Optional[float] = None          # index return over the same month
    extra: dict[str, dict[str, float]] = field(default_factory=dict)   # symbol -> raw values for baselines


@dataclass
class Panel:
    market: str
    sections: list[Section]
    pit: bool = False                      # True only when built from the point-in-time store
    delisted_data: bool = True


@dataclass
class Result:
    name: str
    gates: list[Gate]
    tier: str
    baselines: dict[str, float]            # annualised net return of each baseline and of the factor
    decay: Optional[str] = None
    all_passed: bool = False               # every gate and both must-beat baselines (before the survivorship cap)

    def to_json(self) -> dict:
        from ..research.gates import gates_json
        return {"name": self.name, "tier": self.tier, "all_passed": self.all_passed, "gates": gates_json(self.gates),
                "baselines": {k: round(v, 4) for k, v in self.baselines.items()}, "decay": self.decay}


# ---- one section -------------------------------------------------------------------------------------

def quintiles(sec: Section) -> list[list[str]]:
    names = sorted((s for s in sec.signal if s in sec.fwd), key=lambda s: (sec.signal[s], s))
    n = len(names)
    return [names[n * q // 5: n * (q + 1) // 5] for q in range(5)]          # [0] worst ... [4] best


def _ew(sec: Section, names) -> float:
    xs = [sec.fwd[s] for s in names if s in sec.fwd]
    return fmean(xs) if xs else 0.0


def _bench(sec: Section) -> float:
    return sec.bench if sec.bench is not None else _ew(sec, sec.fwd)


def rank_ic(sec: Section) -> Optional[float]:
    names = [s for s in sec.signal if s in sec.fwd]
    if len(names) < 10:
        return None
    return _spearman([sec.signal[s] for s in names], [sec.fwd[s] for s in names])


def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            r[order[k]] = (i + j) / 2
        i = j + 1
    return r


def _spearman(a: list[float], b: list[float]) -> Optional[float]:
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = fmean(ra), fmean(rb)
    sa = math.sqrt(sum((x - ma) ** 2 for x in ra))
    sb = math.sqrt(sum((x - mb) ** 2 for x in rb))
    if sa == 0 or sb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / (sa * sb)


def top_series(panel: Panel, cost: float, pick: Callable[[Section], list[str]] | None = None) -> list[float]:
    """Monthly excess return of the chosen names over the benchmark, minus cost x two-way turnover."""
    pick = pick or (lambda s: quintiles(s)[4])
    out, prev = [], set()
    for sec in panel.sections:
        names = set(pick(sec))
        if not names:
            out.append(0.0)
            continue
        turnover = 1.0 if not prev else len(names - prev) / len(names)
        out.append(_ew(sec, names) - _bench(sec) - 2 * cost * turnover)
        prev = names
    return out


def _ann(rets: list[float]) -> float:
    return fmean(rets) * PERIODS if rets else 0.0


# ---- the gates ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Rules:
    min_sections: int = 60
    min_names: int = 100
    min_t: float = 3.0
    dsr: float = 0.95
    pbo: float = 0.2
    wf_wins: int = 5
    random_runs: int = 200
    random_beat: float = 0.90
    dev_frac: float = 0.7

    @classmethod
    def from_cfg(cls, g: dict) -> "Rules":
        return cls(**{k: type(getattr(cls(), k))(g[k]) for k in cls.__dataclass_fields__ if k in g})


def run(panel: Panel, name: str, rules: Rules, cost: float, n_trials: int, claim_holdout: Callable[[], None],
        seed: int = 7) -> Result:
    secs = panel.sections
    gates: list[Gate] = []
    gates.append(Gate("G1", "只用当时能知道的数据", "时点数据层" if panel.pit else "不是时点数据层构建",
                      "必须由 build_panel 从时点数据层构建", True if panel.pit else False))
    small = sum(1 for s in secs if len(s.fwd) < rules.min_names)
    ok2 = len(secs) >= rules.min_sections and small == 0
    gates.append(Gate("G2", "样本够多", f"{len(secs)} 个月截面，{small} 个不足 {rules.min_names} 只",
                      f">= {rules.min_sections} 个月，每月 >= {rules.min_names} 只", ok2))
    cut = int(len(secs) * rules.dev_frac)
    dev = Panel(panel.market, secs[:cut], panel.pit)
    hold = Panel(panel.market, secs[cut:], panel.pit)
    ex1, ex2 = top_series(dev, cost), top_series(dev, 2 * cost)
    gates.append(Gate("G3", "开发期跑赢基准", f"年化超额 {_ann(ex1):+.2%}，双倍成本 {_ann(ex2):+.2%}",
                      "成本后 > 0 且双倍成本后 > 0", bool(ex1) and _ann(ex1) > 0 and _ann(ex2) > 0))
    try:
        claim_holdout()
        hx = top_series(hold, cost)
        gates.append(Gate("G4", "留出期只用一次", f"年化超额 {_ann(hx):+.2%}（{len(hx)} 个月）", "成本后 > 0",
                          bool(hx) and _ann(hx) > 0))
    except Exception as e:  # noqa: BLE001  (HoldoutAlreadyUsed)
        gates.append(Gate("G4", "留出期只用一次", f"已用过：{e}", "每个因子指纹只能看一次", False))
    allx = top_series(panel, cost)
    wins, mono = _walk_forward(allx), _monotonic(panel)
    gates.append(Gate("G5", "分段稳定且分组有序", f"{wins}/6 段赢，五分组秩相关 {mono:+.2f}",
                      f">= {rules.wf_wins}/6 段赢，且五分组秩相关 >= 0.9", wins >= rules.wf_wins and mono >= 0.9))
    t_ex = newey_west_t(allx, lags=3, periods=PERIODS)[0]
    ics = [x for x in (rank_ic(s) for s in secs) if x is not None]
    t_ic = newey_west_t(ics, lags=3, periods=PERIODS)[0] if ics else 0.0
    gates.append(Gate("G6", "统计显著", f"超额 t={t_ex:.2f}，秩 IC t={t_ic:.2f}（均值 {fmean(ics) if ics else 0:+.3f}）",
                      f"Newey-West t >= {rules.min_t}（任一）", max(t_ex, t_ic) >= rules.min_t))
    dsr = deflated_sharpe(allx, max(n_trials, 1)) if len(allx) >= 10 else 0.0
    pbo = cscv_pbo(_variants(panel, cost))
    gates.append(Gate("G7", "排除过拟合", f"DSR {dsr:.3f}（{n_trials} 次试验），PBO {'无' if pbo is None else f'{pbo:.2f}'}",
                      f"DSR >= {rules.dsr} 且 PBO <= {rules.pbo}", dsr >= rules.dsr and pbo is not None and pbo <= rules.pbo))
    share = random_beat(panel, cost, rules.random_runs, seed)
    gates.append(Gate("G8", "跑赢随机组合", f"跑赢 {share:.0%} 的随机组合",
                      f">= {rules.random_beat:.0%}（同样只数、同样行业构成）", share >= rules.random_beat))
    base = baselines(panel, cost)
    base["factor"] = _ann([x + _bench(s) for x, s in zip(allx, secs)])
    tier = _tier(gates, base, panel.delisted_data)
    full = _tier(gates, base, True) == "formal"
    return Result(name, gates, tier, base, decay(panel), full)


def _tier(gates: list[Gate], base: dict[str, float], delisted_data: bool) -> str:
    by = {g.code: g.passed for g in gates}
    tier = "rejected"
    if all(by.get(c) is True for c in ("G1", "G2", "G3")):
        tier = "observation"
        beats = base["factor"] > base.get("index", -1e9) and base["factor"] > base.get("ew_pool", -1e9)
        if all(by.get(f"G{i}") is True for i in range(1, 9)) and beats:
            tier = "formal"
    if tier == "formal" and not delisted_data:
        tier = "observation"        # survivorship bias cannot be ruled out without delisted names
    return tier


def _walk_forward(xs: list[float], k: int = 6) -> int:
    if len(xs) < k:
        return 0
    n = len(xs)
    return sum(1 for i in range(k) if fmean(xs[n * i // k: n * (i + 1) // k]) > 0)


def _monotonic(panel: Panel) -> float:
    q = [[] for _ in range(5)]
    for sec in panel.sections:
        for i, names in enumerate(quintiles(sec)):
            if names:
                q[i].append(_ew(sec, names))
    means = [fmean(x) if x else 0.0 for x in q]
    return _spearman([0, 1, 2, 3, 4], means) or 0.0


def _variants(panel: Panel, cost: float) -> list[list[float]]:
    """Configurations a researcher could have picked: top 10/20/30% and a one-month delay."""
    out = []
    for frac in (0.1, 0.2, 0.3):
        def pick(s, frac=frac):
            names = sorted((n for n in s.signal if n in s.fwd), key=lambda n: (-s.signal[n], n))
            return names[:max(1, int(len(names) * frac))]
        out.append(top_series(panel, cost, pick))
        lag = [0.0] + top_series(Panel(panel.market, _delayed(panel.sections)), cost, pick)[1:]
        out.append(lag)
    return out


def _delayed(secs: list[Section]) -> list[Section]:
    out = [secs[0]] if secs else []
    for a, b in zip(secs, secs[1:]):
        out.append(Section(b.day, a.signal, b.fwd, b.industry, b.bench))
    return out


def cscv_pbo(variants: list[list[float]], blocks: int = 8) -> Optional[float]:
    """Probability of backtest overfitting (Bailey, Borwein, Lopez de Prado & Zhu 2017) by combinatorially
    symmetric cross-validation: the share of in-sample/out-of-sample splits where the best in-sample
    configuration ranks in the bottom half out of sample."""
    if len(variants) < 2:
        return None
    t = min(len(v) for v in variants)
    if t < blocks * 2:
        return None
    size = t // blocks
    idx = [list(range(b * size, (b + 1) * size)) for b in range(blocks)]
    bad = total = 0
    for ins in itertools.combinations(range(blocks), blocks // 2):
        i_rows = [i for b in ins for i in idx[b]]
        o_rows = [i for b in range(blocks) if b not in ins for i in idx[b]]
        perf_in = [fmean(v[i] for i in i_rows) for v in variants]
        perf_out = [fmean(v[i] for i in o_rows) for v in variants]
        best = max(range(len(variants)), key=lambda j: perf_in[j])
        rank = sum(1 for p in perf_out if p < perf_out[best]) / (len(variants) - 1)
        total += 1
        bad += rank < 0.5
    return bad / total


def random_beat(panel: Panel, cost: float, runs: int, seed: int) -> float:
    """Share of random portfolios (same number of names and same industry counts as the top quintile,
    each month) whose net excess the factor beats."""
    rng = random.Random(seed)
    real = _ann(top_series(panel, cost))
    plans = []
    for sec in panel.sections:
        top = quintiles(sec)[4]
        need: dict[Optional[str], int] = {}
        for s in top:
            need[sec.industry.get(s)] = need.get(sec.industry.get(s), 0) + 1
        by_ind: dict[Optional[str], list[str]] = {}
        for s in sec.fwd:
            by_ind.setdefault(sec.industry.get(s), []).append(s)
        plans.append((need, {k: sorted(v) for k, v in by_ind.items()}))
    if not runs:
        return 0.0
    beat = 0
    for _ in range(runs):
        picks = iter([[n for ind, k in need.items() for n in rng.sample(pool.get(ind, []), min(k, len(pool.get(ind, []))))]
                      for need, pool in plans])
        if real > _ann(top_series(panel, cost, lambda s: next(picks))):
            beat += 1
    return beat / runs


def baselines(panel: Panel, cost: float) -> dict[str, float]:
    secs = panel.sections
    out = {"index": _ann([_bench(s) for s in secs]),
           "ew_pool": _ann([_ew(s, s.fwd) for s in secs])}
    for name, fn in (("magic_formula", _magic), ("conservative", _conservative)):
        if all(s.extra for s in secs):
            ex = top_series(panel, cost, fn)
            out[name] = _ann([x + _bench(s) for x, s in zip(ex, secs)])
    return out


def _rank_of(sec: Section, key: str) -> dict[str, int]:
    names = sorted((s for s in sec.extra if sec.extra[s].get(key) is not None), key=lambda s: -sec.extra[s][key])
    return {s: i for i, s in enumerate(names)}


def _magic(sec: Section) -> list[str]:
    a, b = _rank_of(sec, "ebit_ev"), _rank_of(sec, "roc")
    both = sorted(set(a) & set(b) & set(sec.fwd), key=lambda s: (a[s] + b[s], s))
    return both[:max(1, len(both) // 5)]


def _conservative(sec: Section) -> list[str]:
    vol = sorted((s for s in sec.extra if sec.extra[s].get("low_vol") is not None and s in sec.fwd),
                 key=lambda s: -sec.extra[s]["low_vol"])
    calm = vol[: len(vol) // 2]
    sub = Section(sec.day, {}, {}, extra={s: sec.extra[s] for s in calm})
    a, b = _rank_of(sub, "net_payout"), _rank_of(sub, "mom_12_1")
    both = sorted(set(a) & set(b), key=lambda s: (a[s] + b[s], s))
    return both[:max(1, len(sec.fwd) // 5)]


def decay(panel: Panel) -> Optional[str]:
    ics = [x for x in (rank_ic(s) for s in panel.sections) if x is not None]
    if len(ics) < 24:
        return None
    full, last = fmean(ics), fmean(ics[-12:])
    if full > 0 and last <= 0:
        return f"衰减：近 12 个月秩 IC {last:+.3f}，全期 {full:+.3f}"
    if full > 0 and last < full / 2:
        return f"变弱：近 12 个月秩 IC {last:+.3f}，全期 {full:+.3f}"
    return None


# ---- building the panel from the point-in-time store -------------------------------------------------

def month_ends(days: list[date]) -> list[date]:
    out = []
    for a, b in zip(days, days[1:]):
        if a.month != b.month:
            out.append(a)
    return out


def forward_return(store, market: str, symbol: str, d0: date, d1: date) -> Optional[float]:
    p0 = pit.price_on(store, market, symbol, d0)
    if p0 is None:
        return None
    row = pit.listing(store, market, symbol)
    if row and row["delisted"] and date.fromisoformat(row["delisted"]) <= d1:
        last = pit.prices(store, market, symbol, date.fromisoformat(row["delisted"]), 1)
        exit_px = float(row["delist_price"]) if row["delist_price"] is not None else (last[-1].close if last else 0.0)
        factor = last[-1].adj_factor if last else p0.adj_factor
        return exit_px * factor / p0.adj - 1
    p1 = pit.prices(store, market, symbol, d1, 1)
    if not p1:
        return None
    return p1[-1].adj / p0.adj - 1


def build_panel(store, cfg: dict, market: str, start: date, end: date,
                signal: Callable[[scoring.Section], dict[str, float]], research_only: Optional[set[str]] = None) -> Panel:
    """Monthly panel: on each month-end trading day, hard filters -> factor scores -> ``signal``; forward
    returns to the next month end. ``signal`` maps a scored section to symbol -> score, e.g. one factor's
    neutral z (``factor_signal('ep')``) or the composite."""
    mc = cfg["markets"][market]
    ends = month_ends(pit.days(store, market, start, end + timedelta(days=40)))
    ends = [d for d in ends if start <= d <= end] + [d for d in ends if d > end][:1]
    names = F.active(mc) + [f for f in ("ebit_ev", "roc", "low_vol", "net_payout", "mom_12_1") if f not in F.active(mc)]
    bench_code = str(mc.get("index", ""))
    secs = []
    for d0, d1 in zip(ends, ends[1:]):
        pool = universe.hard_filters(store, cfg, market, d0, research_only)
        raw = {s: F.compute(F.load(store, market, s, d0, bench_code, pool.info[s].get("mcap")), names) for s in pool.passed}
        sec = scoring.score(market, d0, raw, list(F.FAMILIES), {s: pool.info[s].get("industry") for s in raw},
                            {s: pool.info[s].get("mcap") for s in raw})
        fwd = {}
        for s in pool.passed:
            r = forward_return(store, market, s, d0, d1)
            if r is not None:
                fwd[s] = r
        idx = pit.index_closes(store, market, bench_code, d1)
        i0 = dict(idx)
        bench = (i0[d1] / i0[d0] - 1) if d0 in i0 and d1 in i0 and i0[d0] > 0 else None
        secs.append(Section(d0, signal(sec), fwd, {s: pool.info[s].get("industry") for s in pool.passed}, bench,
                            {s: {k: v for k, v in raw[s].items() if v is not None} for s in raw}))
    return Panel(market, secs, pit=True, delisted_data=bool(mc.get("delisted_data", True)))


def factor_signal(name: str) -> Callable[[scoring.Section], dict[str, float]]:
    def fn(sec: scoring.Section) -> dict[str, float]:
        return {r.symbol: r.factors[name] for r in sec.rows if r.factors.get(name) is not None}
    return fn


def composite_signal(sec: scoring.Section) -> dict[str, float]:
    return {r.symbol: r.composite for r in sec.rows}



# ---- recording ---------------------------------------------------------------------------------------

def evaluate(store, cfg: dict, market: str, name: str, panel: Panel, day: date, author: str = "selection") -> Result:
    """Run the gates on one factor (or the composite), count it against the market's selection trial
    budget, record it in the practice book and keep the latest verdict for the desk and for scoring."""
    from ..research.book import Book
    g = cfg.get("gates", {})
    book = Book(store, budget=int(g.get("budget", 40)))
    key = f"{market}:selection"
    book.check_budget(key, day)
    params = {"factor": name, "market": market, "sections": len(panel.sections)}
    cost = float(cfg["markets"][market].get("cost_bps", 20)) / 1e4
    res = run(panel, name, Rules.from_cfg(g), cost, book.used(key, day) + 1,
              lambda: book.claim_holdout(f"selection:{market}:{name}", {"factor": name, "market": market}))
    book.record(key, f"selection:{name}", params, res.gates, author, day)
    # the book's own rule is the time-series one; keep the cross-sectional tier (baselines, survivorship cap)
    store.db.execute("UPDATE trials SET tier=? WHERE id=(SELECT MAX(id) FROM trials WHERE market=?)", (res.tier, key))
    verdicts = store.get(f"selection:gates:{market}") or {}
    verdicts[name] = {**res.to_json(), "day": day.isoformat()}
    store.put(f"selection:gates:{market}", verdicts)
    return res


def allowed(store, market: str) -> set[str]:
    """Factors that may enter the composite: every gate passed and both must-beat baselines beaten.
    A market without delisted data still uses them for the simulated pool, labelled observation."""
    verdicts = store.get(f"selection:gates:{market}") or {}
    return {n for n, v in verdicts.items() if v.get("all_passed") and n in F.FACTOR_FAMILY and not
            (v.get("decay") or "").startswith("衰减")}
