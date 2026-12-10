import math
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from fanren.data.futures import IBar
from fanren.markets import load_market
from fanren.research.backtest import Costs, Entry, Signals, run_backtest
from fanren.rules import indicators as ind
from fanren.rules.setups_futures import SETUPS

T0 = datetime(2026, 1, 5, 2, 0, tzinfo=timezone.utc)


def series(closes, sym="AU0"):
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(IBar(sym, T0 + timedelta(hours=i), D(str(round(o, 2))), D(str(round(max(o, c) + 0.5, 2))),
                        D(str(round(min(o, c) - 0.5, 2))), D(str(round(c, 2))), 100))
        prev = c
    return out


def test_short_trade_profits_when_price_falls():
    p = load_market("futures_cn")
    inst = p.instrument("au2702", "au")
    bars = series([600 - i * 0.5 for i in range(40)])
    entries = [None] * 40
    entries[5] = Entry(D("620"), side=-1)
    exits = [False] * 40
    exits[30] = True
    res = run_backtest(p, inst, bars, Signals(entries, exits, 1), 1, 40, Costs(alloc=D("0.5")), capital=D(10_000_000))
    t = res.trades[0]
    assert t.side == -1 and t.exit_px < t.entry_px and t.pnl > 0 and t.ret > 0
    assert res.equity[-1][1] > res.equity[0][1]


def test_short_stop_above_entry():
    p = load_market("futures_cn")
    inst = p.instrument("au2702", "au")
    closes = [600] * 10 + [600 + i * 3 for i in range(1, 15)]
    bars = series(closes)
    entries = [None] * len(bars)
    entries[3] = Entry(D("605"), side=-1)
    res = run_backtest(p, inst, bars, Signals(entries, [False] * len(bars), 1), 1, len(bars), Costs(alloc=D("0.5")), capital=D(10_000_000))
    t = res.trades[0]
    assert t.reason == "stop" and t.exit_px >= D("605") and t.pnl < 0


def test_stocks_refuse_short_entries():
    a = load_market("cn_a")
    from fanren.data.cn_symbols import instrument_for
    bars = series([10 + i * 0.01 for i in range(20)])
    entries = [None] * 20
    entries[3] = Entry(D("11"), side=-1)
    with pytest.raises(ValueError):
        run_backtest(a, instrument_for("600519"), bars, Signals(entries, [False] * 20, 1), 1, 20)


def test_indicators_basic_shapes():
    rng = random.Random(3)
    closes = [100.0]
    for _ in range(300):
        closes.append(closes[-1] * (1 + rng.gauss(0, 0.01)))
    bars = series(closes)
    h, l, c = [b.high for b in bars], [b.low for b in bars], [b.close for b in bars]
    ax = ind.adx(h, l, c)
    assert ax[26] is None or 0 <= ax[26] <= 100
    assert all(x is None or 0 <= x <= 100 for x in ax)
    assert all(x is None or 0 <= x <= 100 for x in ind.stoch_rsi(c))
    assert all(x is None or 0 <= x <= 100 for x in ind.chop(h, l, c))
    line, d = ind.supertrend(h, l, c)
    assert set(d[20:]) <= {1, -1}


def test_trend_up_adx_high_supertrend_up():
    bars = series([100 + i for i in range(120)])
    h, l, c = [b.high for b in bars], [b.low for b in bars], [b.close for b in bars]
    assert ind.adx(h, l, c)[-1] > 50
    assert ind.supertrend(h, l, c)[1][-1] == 1
    assert ind.chop(h, l, c)[-1] < 38.2


@pytest.mark.parametrize("name", sorted(SETUPS))
def test_setups_no_lookahead_and_both_sides(name):
    fn0 = SETUPS[name][0]
    kw = {"adx_max": 101} if name == "rsi_range" else {}   # the synthetic series always trends
    fn = lambda bars: fn0(bars, **kw)
    rng = random.Random(11)
    closes = []
    x = 600.0
    for i in range(1500):
        x *= 1 + 0.004 * math.sin(i / 40) + rng.gauss(0, 0.004)
        closes.append(x)
    bars = series(closes)
    full = fn(bars)
    for cut in (400, 900, 1499):
        part = fn(bars[:cut])
        assert part.entries == full.entries[:cut], name
        assert part.exits == full.exits[:cut], name
    sides = {e.side for e in full.entries if e}
    if name != "adx_stoch_pullback":
        assert sides == {1, -1}, (name, sides)
    for i, e in enumerate(full.entries):
        if e:
            c = float(bars[i].close)
            assert (float(e.stop) < c) if e.side == 1 else (float(e.stop) > c)
