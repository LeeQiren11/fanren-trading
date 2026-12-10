import random
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from fanren.markets import load_market
from fanren.markets.base import Instrument
from fanren.research.backtest import Costs, Entry, Signals, run_backtest
from fanren.research.book import Book, BudgetExhausted, HoldoutAlreadyUsed
from fanren.research.gates import GateRules, format_gates, g1_prefix, run_gates, tier_for
from fanren.research.stats import deflated_sharpe, newey_west_t, sharpe
from fanren.rules.setups import trend_ma
from fanren.store import Store, StoredBar

A = load_market("cn_a")
S = Instrument("sh600000", "cn_a")


def mk(prices, start=date(2020, 1, 1), sym="sh600000"):
    out, day = [], start
    prev = prices[0]
    for p in prices:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        o = D(str(round(prev, 2)))
        c = D(str(round(p, 2)))
        out.append(StoredBar(sym, day, o, max(o, c) + D("0.05"), min(o, c) - D("0.05"), c, 100000))
        prev, day = p, day + timedelta(days=1)
    return out


def walk(n, seed, drift=0.0):
    rng, p, xs = random.Random(seed), 10.0, []
    for _ in range(n):
        p *= 1 + drift + rng.gauss(0, 0.015)
        xs.append(max(p, 1.0))
    return xs


def test_entry_next_open_and_t1_stop():
    bars = mk([10, 10, 10, 10.2, 9.0, 9.0, 9.0])
    entries = [None] * 7
    entries[2] = Entry(stop=D("9.5"))
    sig = Signals(entries, [False] * 7, 1)
    r = run_backtest(A, S, bars, sig, 1, 7)
    t = r.trades[0]
    assert t.entry_day == bars[3].day                   # bought at the open after the signal
    # bar 3 low 9.95 > stop; bar 4 drops through the stop -> sold that day (bought yesterday, sellable)
    assert t.exit_day == bars[4].day and t.reason == "stop"


def test_stop_on_buy_day_waits_for_t1():
    bars = mk([10, 10, 10, 9.0, 9.0, 9.0])
    entries = [None] * 6
    entries[2] = Entry(stop=D("9.5"))
    r = run_backtest(A, S, bars, Signals(entries, [False] * 6, 1), 1, 6)
    t = r.trades[0]
    assert t.entry_day == bars[3].day
    assert t.exit_day == bars[4].day and t.reason == "exit"   # stop hit on the buy day, sold next open


def test_locked_limit_up_no_entry():
    bars = mk([10, 10, 10])
    bars.append(StoredBar("sh600000", bars[-1].day + timedelta(days=1), D("11"), D("11"), D("11"), D("11"), 5000))
    entries = [None] * 4
    entries[2] = Entry(stop=D("9"))
    sig = Signals(entries, [False] * 4, 1)
    r = run_backtest(A, S, bars, sig, 1, 4, Costs(chase=D("0.2")))
    assert r.trades == []


def test_stress_costs_lower_return():
    bars = mk(walk(400, 3, 0.001))
    sig = trend_ma(bars, n=20)
    base = run_backtest(A, S, bars, sig, 0, len(bars))
    stress = run_backtest(A, S, bars, sig, 0, len(bars), Costs(mult=D(2)))
    assert base.closed_trades > 3 and stress.total_return < base.total_return


def peek(bars, n=5):
    """Cheats: looks at tomorrow's close."""
    entries = [None] * len(bars)
    for i in range(n, len(bars) - 1):
        if bars[i + 1].close > bars[i].close:
            entries[i] = Entry(stop=bars[i].close * D("0.9"))
    return Signals(entries, [False] * len(bars), n)


def test_g1_catches_lookahead():
    bars = mk(walk(300, 1))
    ok, _ = g1_prefix(peek, bars, {})
    assert not ok
    ok, _ = g1_prefix(trend_ma, bars, {"n": 20})
    assert ok


def test_gates_reject_random_walk():
    uni = [(Instrument(f"sh60000{k}", "cn_a"), mk(walk(600, 10 + k), sym=f"sh60000{k}")) for k in range(3)]
    gates = run_gates(A, uni, trend_ma, {"n": 20}, n_trials=12, rules=GateRules(random_runs=10))
    assert [g.code for g in gates] == ["G1", "G2", "G3", "G4", "G5", "G6", "G7", "G8"]
    assert gates[0].passed is True and gates[3].passed is None
    assert tier_for(gates) != "formal"
    assert "=>" in format_gates(gates)


def test_stats():
    rng = random.Random(1)
    pos = [0.002 + rng.gauss(0, 0.01) for _ in range(1000)]
    assert sharpe(pos) > 2
    t, lo, hi = newey_west_t(pos)
    assert t > 3 and lo > 0
    assert deflated_sharpe(pos, 1) > deflated_sharpe(pos, 1000)


def test_book_budget_holdout_failures():
    book = Book(Store(), budget=2)
    from fanren.research.gates import Gate
    bad = [Gate("G1", "无未来数据", "x", "r", True), Gate("G2", "交易量", "12", ">=100", False)]
    day = date(2026, 12, 10)
    assert book.record("cn_a", "trend_a", {"n": 60}, bad, "q_trend", day) == "rejected"
    book.record("cn_a", "trend_b", {"n": 20}, bad, "q_trend", day)
    with pytest.raises(BudgetExhausted):
        book.record("cn_a", "trend_c", {"n": 30}, bad, "q_trend", day)
    assert book.budget_left("cn_a", date(2027, 1, 5)) == 2          # new quarter
    book.claim_holdout("trend_a", {"n": 60})
    with pytest.raises(HoldoutAlreadyUsed):
        book.claim_holdout("trend_a", {"n": 60})
    f = book.failures("cn_a")
    assert f[0]["name"] == "trend_b" and "G2" in f[0]["failed"][0]
    assert book.leaderboard("cn_a")[0]["tier"] == "rejected"


def test_oos_cost_report_reproducible():
    from fanren.research.performance import report
    bars = mk(walk(450, 3, 0.001))
    value = report(A, S, bars, 120)
    assert value == report(A, S, bars, 120)
    assert value["observations"] == 330 and len(value["data_sha256"]) == 64
    base, double, triple = value["results"]
    assert base["closed_trades"] > 0
    assert D(base["net_return"]) > D(double["net_return"]) > D(triple["net_return"])
