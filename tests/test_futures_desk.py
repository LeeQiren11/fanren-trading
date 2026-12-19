import json
from dataclasses import replace
import math
import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fanren.data.futures import IBar
from fanren.research.gates import Gate
from fanren.store import Store
from fanren.trading.futures_desk import Feed, FuturesDesk, load_paper

UTC = timezone.utc
T0 = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)     # Monday


def make_bars(sym, n, start=T0, base=2650.0, seed=5):
    rng = random.Random(seed)
    out, prev, x = [], base, base
    for i in range(n):
        # alternating trends so breakouts happen both ways
        x *= 1 + 0.003 * math.sin(i / 25) + rng.gauss(0, 0.0015)
        o, c = prev, x
        out.append(IBar(sym, start + timedelta(hours=i + 1), D(str(round(o, 1))), D(str(round(max(o, c) + 1, 1))),
                        D(str(round(min(o, c) - 1, 1))), D(str(round(c, 1))), 500))
        prev = x
    return out


class Clock:
    def __init__(self, bars):
        self.bars = bars

    def feed(self):
        return Feed(lambda product: self.bars[product], lambda sym: [replace(x, symbol=sym) for x in self.bars[sym]])


def comex_cfg():
    cfg = load_paper()
    cfg["comex"] = {**cfg["comex"], "products": {"MGC": "GC=F"}}
    return cfg


def run_hours(store, bars_all, hours, cfg, desk=None):
    """Advance one hour at a time; the feed only shows bars that exist by then."""
    out = []
    for h in hours:
        now = T0 + timedelta(hours=h, minutes=3)
        visible = {k: [b for b in v if b.ts <= now] for k, v in bars_all.items()}
        clock = Clock(visible)
        d = FuturesDesk(store, "comex", clock.feed(), cfg)
        out.append(d.cycle(now))
    return out


def test_shadow_only_until_signed_then_paper():
    store = Store()
    cfg = comex_cfg()
    bars = make_bars("MGC", 800)
    allb = {"MGC": bars}
    run_hours(store, allb, range(200, 330), cfg)
    shadow = store.db.execute("SELECT count(*) FROM fills WHERE mode='shadow'").fetchone()[0]
    paper = store.db.execute("SELECT count(*) FROM fills WHERE mode='paper'").fetchone()[0]
    assert shadow > 0 and paper == 0
    tags = {r[0] for r in store.db.execute("SELECT DISTINCT tag FROM fills")}
    assert all("@" in t for t in tags)
    acts = {r[0].split(" ")[0] for r in store.db.execute("SELECT action FROM decisions")}
    assert "进场信号" in acts and "开仓" in acts

    # sign donchian@1h: a formal trial recorded 8 days ago
    store.db.execute("INSERT INTO trials(ts,period,market,name,fingerprint,params,author,gates,tier) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", ((T0 - timedelta(days=8)).isoformat(), "2026Q4", "comex",
                     "donchian@1h", "x", "{}", "test", "[]", "formal"))
    run_hours(store, allb, range(330, 399), cfg)
    assert not store.load_fills("comex", "paper"), "elapsed days alone cannot qualify a strategy"
    run_hours(store, allb, range(399, 790), cfg)
    paper_rows = store.db.execute("SELECT side, qty, tag FROM fills WHERE mode='paper'").fetchall()
    assert paper_rows, "signed setup should trade the paper account"
    assert {r[2] for r in paper_rows} == {"desk"}
    # sizing: one MGC contract risk = stop distance * 10; 0.3% of 100k = 300 USD
    for k, m in [(k, json.loads(v)) for k, v in store.db.execute("SELECT k, v FROM kv WHERE k LIKE 'pos:comex:paper:%'")]:
        assert m["setup"] == "donchian@1h"


def test_stop_fills_at_stop_or_worse_open():
    store = Store()
    cfg = comex_cfg()
    desk = FuturesDesk(store, "comex", Feed(lambda p: [], lambda s: []), cfg)
    bars = make_bars("MGC", 5)
    store.upsert_ibars("comex", bars, "1h", "t")
    from fanren.core.matcher import Fill
    from fanren.markets.base import Fees
    inst = desk.inst("MGC")
    store.record_fill("comex", Fill(inst, "buy", 1, bars[0].close, Fees()), "shadow", "x@1h", ts=bars[0].ts)
    stop = bars[2].low + 1    # bar 2 trades through it
    store.put("pos:comex:shadow:x@1h:MGC", {"symbol": "MGC", "mode": "shadow", "tag": "x@1h", "side": 1,
                                             "stop": str(stop), "take": None, "setup": "x@1h", "team": "t",
                                             "opened": bars[0].ts.isoformat(), "checked": bars[0].ts.isoformat(),
                                             "entry": str(bars[0].close)})
    from fanren.trading.futures_desk import CycleReport
    desk.check_stops(CycleReport())
    rows = store.db.execute("SELECT side, price FROM fills WHERE tag='x@1h' ORDER BY id").fetchall()
    assert len(rows) == 2 and rows[1][0] == "sell" and D(rows[1][1]) <= stop
    assert store.get("pos:comex:shadow:x@1h:MGC") is None
    from fanren.desk.ai_view import r_multiples
    closed = r_multiples(store)
    exit_px = D(rows[1][1])
    want = float((exit_px - bars[0].close) / abs(bars[0].close - stop))
    assert closed["count"] == 1 and closed["trades"][0]["symbol"] == "MGC"
    assert abs(closed["trades"][0]["r"] - want) < 1e-9


def test_comex_flat_window():
    store = Store()
    desk = FuturesDesk(store, "comex", Feed(lambda p: [], lambda s: []), comex_cfg())
    # MGC Feb active month: last trading day of January 2027 is Fri 29th; window 26th .. Feb 2nd
    assert desk.comex_flat_window(date(2027, 1, 27), "MGC")
    assert desk.comex_flat_window(date(2027, 2, 2), "MGC")
    assert not desk.comex_flat_window(date(2027, 1, 15), "MGC")
    assert not desk.comex_flat_window(date(2026, 12, 10), "MGC")


def test_cn_roll_closes_old_and_reopens_in_new_main():
    store = Store()
    cfg = load_paper()
    cfg["futures_cn"] = {"products": {"au": "AU"}}
    cfg["capital"] = {**cfg["capital"], "futures_cn": "100000000"}
    sh = timezone(timedelta(hours=8))
    start = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    old = make_bars("au2702", 30, start, 600.0)
    new = make_bars("au2704", 30, start, 603.0)
    sig = make_bars("AU0", 30, start, 600.0)
    oi = {"v": {"2702": 100, "2704": 50}}
    feed = Feed(lambda p: [b for b in sig if b.ts <= now[0]],
                lambda s: [b for b in {"au2702": old, "au2704": new}[s] if b.ts <= now[0]],
                lambda p, day: oi["v"])
    now = [start + timedelta(hours=10, minutes=3)]
    desk = FuturesDesk(store, "futures_cn", feed, cfg)
    desk.cycle(now[0])
    assert desk.traded("au") == "au2702"
    from fanren.core.matcher import Fill
    from fanren.markets.base import Fees
    inst = desk.inst("au2702")
    store.record_fill("futures_cn", Fill(inst, "buy", 1, D("600"), Fees()), "shadow", "t@1h", ts=start)
    store.put("pos:futures_cn:shadow:t@1h:au2702", {"symbol": "au2702", "mode": "shadow", "tag": "t@1h", "side": 1,
              "stop": "560", "take": None, "setup": "t@1h", "team": "1H 团队", "opened": start.isoformat(),
              "checked": now[0].isoformat(), "entry": "600"})
    from fanren.trading.futures_desk import CycleReport
    oi["v"] = {"2702": 50, "2704": 100}
    for k in range(2):                       # two days of the new leader
        desk.update_roll("au", date(2026, 12, 10 + k), CycleReport())
    assert desk.traded("au") == "au2704"
    for h in (11, 12, 13):
        now[0] = start + timedelta(hours=h, minutes=3)
        desk.cycle(now[0])
    rows = store.db.execute("SELECT symbol, side FROM fills WHERE tag='t@1h' ORDER BY id").fetchall()
    assert rows[:3] == [("au2702", "buy"), ("au2702", "sell"), ("au2704", "buy")]
    assert store.get("pos:futures_cn:shadow:t@1h:au2704")["side"] == 1


def test_4h_rebuild_keeps_hours_beyond_the_old_800_cap():
    from fanren.trading.futures_desk import CycleReport, HOURS_FOR_4H
    end = datetime(2026, 12, 8, 15, tzinfo=UTC)
    bars = [IBar("MGC", end - timedelta(hours=999 - i), D("3000"), D("3001"), D("2999"), D("3000"), 10)
            for i in range(1000)]
    store = Store()
    desk = FuturesDesk(store, "comex", Feed(lambda product: bars, lambda sym: [], delivery_months={}), comex_cfg())
    desk.refresh(end + timedelta(minutes=3), CycleReport())
    n1 = store.db.execute("SELECT count(*) FROM ibars WHERE symbol='MGC.c' AND period='1h'").fetchone()[0]
    n4 = store.db.execute("SELECT count(*) FROM ibars WHERE symbol='MGC.c' AND period='4h'").fetchone()[0]
    assert HOURS_FOR_4H >= 1600 and n1 == 1000 and n4 >= 220


def test_monthly_gates_record_trials():
    from fanren.research.futures_gates import run_all
    store = Store()
    store.upsert_ibars("comex", [replace(b, symbol="MGC.c") for b in make_bars("MGC", 900)], "1h", "t")
    lines = run_all(store, "comex", ["MGC"], date(2026, 12, 9))
    assert any(l.startswith("4h") and "历史不够" in l for l in lines)
    names = {r[0] for r in store.db.execute("SELECT name FROM trials WHERE market='comex'")}
    assert names == {"donchian@1h", "supertrend_chop@1h", "vegas@1h", "rsi_range@1h", "adx_stoch_pullback@1h"}
