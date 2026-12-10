"""The eight gates, same meaning as the crypto system (handbook V2 section 7.2 + G8), run on a
universe of instruments with the shared backtest engine.

Per instrument: bars after warm-up; the first 70% of its dates = development set, the last 30% =
hold-out. The universe's daily return = equal-weight mean of the instruments' daily returns that day.
G1, G2, G3, G5, G6, G7, G8 use the development set only. G4 touches the hold-out once; the practice
book refuses a second G4 on the same strategy fingerprint.

Market differences: stock strategies trade daily bars on many names, so G2 counts closed trades over
the whole universe (default 100) and G6 uses daily returns of the universe.
"""
from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from statistics import fmean
from typing import Callable, Optional, Sequence

from ..markets.base import Instrument, MarketPlugin, d
from .backtest import Costs, Entry, Result, Signals, run_backtest
from .stats import deflated_sharpe, newey_west_t, sharpe

Universe = Sequence[tuple[Instrument, Sequence]]


@dataclass
class Gate:
    code: str
    name: str
    value: str
    rule: str
    passed: Optional[bool]          # None = not enough evidence (counts as not passed)


@dataclass(frozen=True)
class GateRules:
    min_trades: int = 100
    min_t: float = 3.0
    holdout_sharpe: float = 0.5
    wf_wins: int = 5
    dsr: float = 0.95
    random_runs: int = 100
    random_beat: float = 0.90
    dev_frac: float = 0.7
    periods: int = 252          # bars per year, for annualising (daily 252; see PERIODS for futures)


# bars per year for annualised numbers on intraday futures bars (approximate trading hours)
PERIODS = {("futures_cn", "1h"): 252 * 6, ("futures_cn", "4h"): 252 * 3,
           ("comex", "1h"): 252 * 23, ("comex", "4h"): 252 * 6}


def _split(n: int, warm: int, frac: float) -> tuple[int, int, int]:
    return warm, warm + int((n - warm) * frac), n


def _portfolio(results: list[Result]) -> list[tuple]:
    by_day: dict = defaultdict(list)
    for r in results:
        for day, x in r.daily_returns():
            by_day[day].append(x)
    return [(k, fmean(v)) for k, v in sorted(by_day.items())]


def _cum(rets) -> float:
    eq = 1.0
    for _, r in rets:
        eq *= 1 + r
    return eq - 1


def _run(plugin, universe, fn, params, costs, part: str, rules: GateRules, sigs=None) -> list[Result]:
    out = []
    for k, (inst, bars) in enumerate(universe):
        sig = sigs[k] if sigs else fn(bars, **params)
        warm, dev_end, end = _split(len(bars), sig.warmup, rules.dev_frac)
        a, b = (warm, dev_end) if part == "dev" else (dev_end, end)
        out.append(run_backtest(plugin, inst, bars, sig, a, b, costs))
    return out


def _perturbed(bars: Sequence, cut: int) -> list:
    """Same bars, but every bar from ``cut`` on changed (prices x1.37 and x0.71 alternating), so a
    setup that peeks at the future gives different answers before ``cut``."""
    from dataclasses import replace as _r
    out = list(bars[:cut])
    for k, b in enumerate(bars[cut:]):
        f = Decimal("1.37") if k % 2 == 0 else Decimal("0.71")
        out.append(_r(b, open=b.open * f, high=b.high * f, low=b.low * f, close=b.close * f))
    return out


def g1_prefix(fn: Callable[..., Signals], bars: Sequence, params: dict, step: int = 60) -> tuple[bool, str]:
    """No look-ahead: recomputing on a cut prefix, and on a series whose future is scrambled (idea
    from tick-stock-panel's evidence audit, see NOTICE), must give the same signals before the cut."""
    full = fn(bars, **params)
    checked = 0
    for cut in range(full.warmup + step, len(bars), step):
        part = fn(bars[:cut], **params)
        for i in range(cut):
            if part.entries[i] != full.entries[i] or part.exits[i] != full.exits[i]:
                return False, f"bar {i} differs when cut at {cut}"
        if checked < 3:
            pert = fn(_perturbed(bars, cut), **params)
            for i in range(cut):
                if pert.entries[i] != full.entries[i] or pert.exits[i] != full.exits[i]:
                    return False, f"bar {i} changes when bars after {cut} are altered"
        checked += 1
    return True, f"{checked} cuts, {min(checked, 3)} future perturbations"


def run_gates(plugin: MarketPlugin, universe: Universe, fn: Callable[..., Signals], params: dict | None = None,
              n_trials: int = 1, holdout_allowed: bool = False, rules: GateRules = GateRules(),
              costs: Costs = Costs(), sr_var: float | None = None, seed: int = 7) -> list[Gate]:
    params = params or {}
    out: list[Gate] = []
    sigs = [fn(bars, **params) for _, bars in universe]

    ok, info = True, "0 cuts"
    for _, bars in universe[:3]:
        ok, info = g1_prefix(fn, bars, params)
        if not ok:
            break
    out.append(Gate("G1", "无未来数据", info, "前缀重算逐根一致", ok))

    dev = _run(plugin, universe, fn, params, costs, "dev", rules, sigs)
    n = sum(r.closed_trades for r in dev)
    out.append(Gate("G2", "交易量", str(n), f"开发集闭合交易 >= {rules.min_trades}", n >= rules.min_trades))

    pr = _portfolio(dev)
    base = _cum(pr)
    stress = _cum(_portfolio(_run(plugin, universe, fn, params, replace(costs, mult=costs.mult * 2), "dev", rules, sigs)))
    out.append(Gate("G3", "交易成本", f"基准 {base:+.2%} / 成本翻倍 {stress:+.2%}", "两者都 > 0",
                    base > 0 and stress > 0))

    if holdout_allowed:
        ho = _portfolio(_run(plugin, universe, fn, params, costs, "hold", rules, sigs))
        ret, sr = _cum(ho), sharpe([x for _, x in ho], rules.periods)
        out.append(Gate("G4", "最终保留集", f"收益 {ret:+.2%} 夏普 {sr:.2f}",
                        f"净收益 > 0 且夏普 >= {rules.holdout_sharpe}", ret > 0 and sr >= rules.holdout_sharpe))
    else:
        out.append(Gate("G4", "最终保留集", "未运行", "冻结后只运行一次", None))

    if len(pr) >= 7:
        seg = len(pr) // 7
        wins, detail = 0, []
        for k in range(1, 7):
            window = pr[k * seg:(k + 1) * seg] if k < 6 else pr[k * seg:]
            r = _cum(window)
            detail.append(f"{r:+.1%}")
            wins += r > 0
        rs = sorted(float(x[:-1]) / 100 for x in detail)
        robust = 0.6 * (rs[2] + rs[3]) / 2 + 0.4 * rs[0]     # 0.6 x median + 0.4 x worst (tick-stock-panel)
        out.append(Gate("G5", "滚动前推", f"{wins}/6 ({', '.join(detail)})；稳健分 {robust:+.1%}",
                        f">= {rules.wf_wins}/6 窗口盈利", wins >= rules.wf_wins))
    else:
        out.append(Gate("G5", "滚动前推", f"{len(pr)} 天", "数据不足", None))

    rets = [x for _, x in pr]
    t, lo, hi = newey_west_t(rets, periods=rules.periods)
    out.append(Gate("G6", "统计显著性", f"t={t:.2f}，年化均值 95% 区间 [{lo:+.1%}, {hi:+.1%}]，{len(rets)} 根",
                    f"HAC t > {rules.min_t}", t > rules.min_t))

    dsr = deflated_sharpe(rets, n_trials, sr_var)
    out.append(Gate("G7", "多重试验", f"DSR={dsr:.3f}（试验 {n_trials} 次）", f"DSR >= {rules.dsr}；试验 < 10 次证据不足",
                    None if n_trials < 10 else dsr >= rules.dsr))

    out.append(_g8(plugin, universe, sigs, costs, rules, _per_trade(dev), seed))
    return out


def _per_trade(results: list[Result]) -> float:
    """Mean return per closed trade. G8 compares this, not the total: random entries can overlap an
    open position and get skipped, so totals would favour the strategy for the wrong reason."""
    xs = [t.ret for r in results for t in r.trades if t.exit_px is not None]
    return fmean(xs) if xs else 0.0


def _g8(plugin, universe, sigs, costs, rules: GateRules, real: float, seed: int) -> Gate:
    """Same number of entries per instrument, same relative stop/take distances, on random dev-set bars."""
    rng = random.Random(seed)
    plans = []
    total = 0
    for (inst, bars), sig in zip(universe, sigs):
        warm, dev_end, _ = _split(len(bars), sig.warmup, rules.dev_frac)
        rel = []
        for i in range(warm, dev_end):
            e = sig.entries[i]
            if e is not None:
                c = d(bars[i].close)
                rel.append(((c - e.stop) / c, None if e.take is None else (e.take - c) / c, e.side))
        total += len(rel)
        plans.append((inst, bars, sig, warm, dev_end, rel))
    if total < 20:
        return Gate("G8", "随机进场基准", f"进场 {total} 次", f"跑赢 {rules.random_beat:.0%} 的随机进场", None)
    beaten = 0
    for _ in range(rules.random_runs):
        results = []
        for inst, bars, sig, warm, dev_end, rel in plans:
            entries: list = [None] * len(bars)
            # only bars where the strategy's own exit rule would let a position stay open; otherwise a
            # state-based exit (e.g. "close below the average") kills random trades at once and the
            # benchmark becomes too easy to beat
            span = [i for i in range(max(warm, 1), dev_end - 1) if not sig.exits[i]]
            for k, (sd, td, side) in zip(rng.sample(span, min(len(rel), len(span))), rel):
                c = d(bars[k].close)
                entries[k] = Entry(c * (1 - sd), None if td is None else c * (1 + td), side)
            rs = Signals(entries, sig.exits, sig.warmup)
            results.append(run_backtest(plugin, inst, bars, rs, warm, dev_end, costs))
        beaten += real > _per_trade(results)
    share = beaten / rules.random_runs
    return Gate("G8", "随机进场基准", f"跑赢 {share:.0%} 的随机进场（{rules.random_runs} 次）",
                f">= {rules.random_beat:.0%}（按每笔平均收益比；同样止损止盈和出场，只是随机挑进场点）", share >= rules.random_beat)


def tier_for(gates: list[Gate]) -> str:
    """formal = all gates passed; observation = G1-G3 passed; else rejected."""
    by = {g.code: g.passed for g in gates}
    if all(by.get(c) is True for c in ("G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8")):
        return "formal"
    if all(by.get(c) is True for c in ("G1", "G2", "G3")):
        return "observation"
    return "rejected"


def format_gates(gates: list[Gate]) -> str:
    mark = {True: "通过", False: "未过", None: "不足"}
    return "\n".join(f"{mark[g.passed]}  {g.code} {g.name}  {g.value}  [{g.rule}]" for g in gates) + \
        f"\n=> {tier_for(gates)}"


def gates_json(gates: list[Gate]) -> list[dict]:
    return [asdict(g) for g in gates]
