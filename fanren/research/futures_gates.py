"""Monthly gate run for the futures setups (handbook: workflow 3 "检验" and 4 "签署上线").

For each market and bar period, every setup in ``setups_futures.SETUPS`` runs the eight gates on the
continuous series of all the market's products (the universe), and the result goes into the
practice book under the name ``setup@period``. That counts against the trial budget (40 per market
per quarter), so this runs at most once a month. The hold-out (G4) is never spent here: a setup that
passes G1-G3 and G5-G8 is "observation"; the operator decides when to spend the single hold-out run.
A "formal" result plus 7 days in shadow is what lets the desk trade a setup on the paper account.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from ..markets import load_market
from ..rules.setups_futures import SETUPS
from ..store import Store
from .backtest import Costs
from .book import Book, BudgetExhausted
from .gates import PERIODS, GateRules, format_gates, run_gates
from .stats import bh_qvalues, two_sided_p

COSTS = Costs(alloc=Decimal("0.3"), capital=Decimal(100_000_000))
MIN_BARS = {"1h": 800, "4h": 400}


def universe(store: Store, market: str, products: list[str], period: str):
    plugin = load_market(market)
    out = []
    for p in products:
        bars = store.load_ibars(market, f"{p}.c", period)
        if len(bars) >= MIN_BARS[period]:
            out.append((plugin.instrument(f"{p}.c", p), bars))
    return plugin, out


def run_all(store: Store, market: str, products: list[str], day: date, author: str = "monthly") -> list[str]:
    book = Book(store)
    lines = []
    tstats: list[tuple[str, float]] = []
    for period in ("1h", "4h"):
        plugin, uni = universe(store, market, products, period)
        if not uni:
            lines.append(f"{period}: 历史不够（每个品种至少 {MIN_BARS[period]} 根），下月再跑")
            continue
        rules = GateRules(periods=PERIODS[(market, period)])
        for name, (fn, family, periods) in SETUPS.items():
            if period not in periods:
                continue
            full = f"{name}@{period}"
            n_trials = store.db.execute("SELECT count(*) FROM trials WHERE market=?", (market,)).fetchone()[0] + 1
            gates = run_gates(plugin, uni, fn, {}, n_trials=n_trials, holdout_allowed=False, rules=rules, costs=COSTS)
            try:
                tier = book.record(market, full, {}, gates, author, day)
            except BudgetExhausted:
                lines.append("本季度试验预算用完，停止")
                return lines
            passed = sum(1 for g in gates if g.passed is True)
            lines.append(f"{full} {tier} 过 {passed}/8")
            g6 = next(g for g in gates if g.code == "G6")
            try:
                tstats.append((full, float(g6.value.split("t=")[1].split("，")[0])))
            except (IndexError, ValueError):
                pass
    if tstats:
        q = bh_qvalues([two_sided_p(t) for _, t in tstats])
        keep = [n for (n, t), qq in zip(tstats, q) if qq < 0.05 and t > 0]
        lines.append(f"本批 {len(tstats)} 个按 FDR 5% 校正后仍显著：{', '.join(keep) or '无'}（仅参考）")
    return lines


def report(store: Store, market: str, products: list[str], day: date) -> str:
    return "；".join(run_all(store, market, products, day))
