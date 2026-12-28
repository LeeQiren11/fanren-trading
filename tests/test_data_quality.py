"""行情清洗站：每种坏数据的标记、隔离区留底、改写留记录、开仓只认 A、平仓不受影响。"""
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fanren import alerts
from fanren.data import quality as Q
from fanren.data import station
from fanren.data.futures import IBar
from fanren.store import Store

T0 = datetime(2026, 12, 9, 2, tzinfo=timezone.utc)


def bar(i, o=600, h=601, l=599, c=600, v=100, sym="AU0"):
    return IBar(sym, T0 + timedelta(hours=i), *(D(str(x)) for x in (o, h, l, c)), v)


def flat(n, start=0):
    return [bar(start + i) for i in range(n)]


def grades(vs):
    return [v.grade for v in vs]


# ---- 纯检查 -------------------------------------------------------------------------------------

def test_good_series_is_all_a():
    assert set(grades(Q.inspect_intraday(flat(30)))) == {"A"}


def test_duplicate_and_out_of_order_are_x():
    bars = flat(3) + [bar(1), bar(0)]
    vs = Q.inspect_intraday(bars)
    assert grades(vs) == ["A", "A", "A", "X", "X"]
    assert vs[3].reasons == ["时间重复或乱序"]


def test_impossible_prices_are_x():
    bad = [bar(0, o=0), bar(1, h=599.5, c=600), bar(2, v=-1)]
    vs = Q.inspect_intraday(bad)
    assert grades(vs) == ["X", "X", "X"]
    assert vs[0].reasons == ["价格不是有限正数"]
    assert vs[1].reasons == ["高低价包不住开盘收盘"]
    assert vs[2].reasons == ["成交量无效"]


def test_out_of_session_is_b_not_dropped():
    vs = Q.inspect_intraday(flat(3), in_session=lambda ts: ts != T0 + timedelta(hours=1))
    assert grades(vs) == ["A", "B", "A"]
    assert vs[1].reasons == ["交易时段外"]


def test_flat_zero_volume_is_b():
    vs = Q.inspect_intraday([bar(0), bar(1, 600, 600, 600, 600, 0)])
    assert grades(vs) == ["A", "B"]


def test_reference_mismatch_and_missing_are_b():
    bars = flat(3)
    ref = {bars[0].ts: D("600"), bars[1].ts: D("610")}
    vs = Q.inspect_intraday(bars, reference=ref)
    assert grades(vs) == ["A", "B", "B"]
    assert vs[1].reasons == ["主备两源收盘价不一致"] and vs[2].reasons == ["备用源缺这根"]


def test_jump_waits_then_confirmed_or_spike():
    hist = flat(20)
    jump = bar(20, 600, 640, 600, 640)
    # 最新一根跳变：待确认
    assert grades(Q.inspect_intraday([jump], history=hist)) == ["Q"]
    # 下一根站住：升 A，留说明
    held = Q.inspect_intraday([jump, bar(21, 640, 641, 630, 635)], history=hist)
    assert held[0].grade == "A" and held[0].reasons == ["跳变已由下一根确认"]
    # 下一根回到原位：尖刺，降 X
    spike = Q.inspect_intraday([jump, bar(22, 601, 601, 599, 600)], history=hist)
    assert spike[0].grade == "X" and "尖刺：下一根回到原位" in spike[0].reasons


def test_daily_rules():
    @dataclass
    class Day:
        day: date
        open: D
        high: D
        low: D
        close: D
        volume: int = 100

    def d(n, c, o=None, h=None, l=None, v=100):
        o = o if o is not None else c
        return Day(date(2026, 12, n), D(o), D(h if h is not None else max(o, c)), D(l if l is not None else min(o, c)), D(c), v)

    limits = lambda prev: (prev * D("0.9"), prev * D("1.1"))
    weekday = lambda day: day.weekday() < 5
    bars = [d(7, 10), d(8, 11, 11, 11, 11), d(9, 13), d(12, 12), d(10, 12, v=0), d(11, 12, 12, 12, 12, 0)]
    vs = Q.inspect_daily(bars, is_trading_day=weekday, limits=limits)
    assert vs[0].grade == "A"
    assert vs[1].grade == "A" and vs[1].reasons == ["涨停封板"]
    assert vs[2].grade == "X" and vs[2].reasons == ["收盘越过涨跌停价"]
    assert vs[3].grade == "X" and vs[3].reasons == ["休市日出现 K 线"]
    assert vs[4].grade == "B" and vs[4].reasons == ["无成交（停牌）"]   # 坏数据不算“上一根”
    assert vs[5].grade == "B"
    assert all(v.grade == "B" for v in Q.inspect_daily([d(11, 12, 12, 12, 12, 0)], estimated=True))


# ---- 入库、隔离、改写 ----------------------------------------------------------------------------

def test_bad_bar_goes_to_quarantine_raw_kept(tmp_path):
    s = Store(tmp_path / "q.db")
    bad = bar(1, h=599.5)
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(0), bad, bar(2)], "feed")
    assert res.quarantined == 1 and res.stored == 2
    assert [b.ts for b in s.load_ibars("futures_cn", "AU0", "1h")] == [bar(0).ts, bar(2).ts]
    (payload, reasons), = s.db.execute("SELECT payload, reasons FROM bar_quarantine").fetchall()
    assert '"high": "599.5"' in payload and reasons == "高低价包不住开盘收盘"
    # 下一轮行情源又给了同一根：不重复记
    again = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(0), bad, bar(2)], "feed")
    assert again.quarantined == 0


def test_duplicate_never_removes_stored_copy(tmp_path):
    s = Store(tmp_path / "dup.db")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", flat(3), "feed")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(2), bar(2, c=600.5, h=601)], "feed")
    assert len(s.load_ibars("futures_cn", "AU0", "1h")) == 3


def test_revision_recorded_and_alert_when_used(tmp_path):
    s = Store(tmp_path / "rev.db")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", flat(3), "feed")
    # 改写前没有用过它的决策：记修订，不告警
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(2, c=600.5)], "feed")
    assert s.db.execute("SELECT used FROM bar_revisions").fetchall() == [(0,)]
    assert s.get("data_revision:futures_cn") is None
    s.db.execute("INSERT INTO decisions(ts,market,team,setup,symbol,side,action,mode,reason) VALUES(?,?,?,?,?,?,?,?,?)",
                 ((T0 + timedelta(hours=2)).isoformat(), "futures_cn", "1h", "x", "AU0", 1, "进场信号", "shadow", "t"))
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(2, c=600.8)], "feed")
    assert res.used_revisions == 1
    old, new = s.db.execute("SELECT old, new FROM bar_revisions ORDER BY id DESC").fetchone()
    assert '"close": "600.5"' in old and '"close": "600.8"' in new
    assert s.get("data_revision:futures_cn")["count"] == 1
    alerts.check(s, datetime.now(timezone.utc))
    kinds = [k for k, in s.db.execute("SELECT kind FROM alerts WHERE resolved IS NULL")]
    assert "data_revision:futures_cn" in kinds


def _decision_after(store, ts, symbol="AU0"):
    store.db.execute(
        "INSERT INTO decisions(ts,market,team,setup,symbol,side,action,mode,reason) VALUES(?,?,?,?,?,?,?,?,?)",
        (ts.isoformat(), "futures_cn", "1h", "x", symbol, 1, "进场信号", "shadow", "t"))


def _open_alert_kinds(store):
    alerts.check(store, datetime.now(timezone.utc))
    return [k for k, in store.db.execute("SELECT kind FROM alerts WHERE resolved IS NULL")]


def test_positive_volume_oi_backfill_on_used_bar_does_not_alert(tmp_path):
    """开高低收不变、成交量仍为正：结算量/持仓量回填只留审计，不告警。"""
    s = Store(tmp_path / "backfill.db")
    first = bar(2, v=71)
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(0), bar(1), first], "feed")
    _decision_after(s, first.ts)
    settled = replace(first, volume=2718, oi=93711)
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [settled], "feed")
    assert res.revised == 1 and res.used_revisions == 0
    used, old, new = s.db.execute("SELECT used, old, new FROM bar_revisions").fetchone()
    assert used == 1
    assert '"open": "600"' in old and '"close": "600"' in old
    assert '"volume": "71"' in old and '"volume": "2718"' in new and '"oi": 93711' in new
    assert s.get("data_revision:futures_cn") is None
    assert "data_revision:futures_cn" not in _open_alert_kinds(s)
    stored = s.load_ibars("futures_cn", "AU0", "1h")[-1]
    assert stored.volume == 2718 and stored.oi == 93711
    assert (stored.open, stored.high, stored.low, stored.close) == (first.open, first.high, first.low, first.close)
    assert s.db.execute(
        "SELECT grade FROM bar_quality WHERE symbol='AU0' AND period='1h' AND ts=?",
        (first.ts.isoformat(),)).fetchone() == ("A",)


def test_ohlc_change_on_used_bar_alerts(tmp_path):
    s = Store(tmp_path / "ohlc.db")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", flat(3), "feed")
    _decision_after(s, bar(2).ts)
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(2, c=600.8, h=601)], "feed")
    assert res.used_revisions == 1
    assert s.db.execute("SELECT used FROM bar_revisions").fetchone() == (1,)
    assert s.get("data_revision:futures_cn")["count"] == 1
    assert "data_revision:futures_cn" in _open_alert_kinds(s)


def test_volume_halt_boundary_on_used_bar_alerts(tmp_path):
    """成交量从 >0 变成 <=0，或从 <=0 变成 >0，都会改变撮合是否拒绝成交，必须告警。"""
    for name, before, after in (("to-halt", 100, 0), ("from-halt", 0, 100)):
        s = Store(tmp_path / f"halt-{name}.db")
        first = bar(2, v=before)
        station.ingest_intraday(s, "futures_cn", "AU0", "1h", [bar(0), bar(1), first], "feed")
        _decision_after(s, first.ts)
        res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [replace(first, volume=after)], "feed")
        assert res.revised == 1 and res.used_revisions == 1, name
        used, old, new = s.db.execute("SELECT used, old, new FROM bar_revisions").fetchone()
        assert used == 1
        assert f'"volume": "{before}"' in old and f'"volume": "{after}"' in new
        assert '"close": "600"' in old and '"close": "600"' in new
        assert s.get("data_revision:futures_cn")["count"] == 1
        assert "data_revision:futures_cn" in _open_alert_kinds(s), name


def test_spike_demotion_removes_bar_and_its_4h(tmp_path):
    s = Store(tmp_path / "spike.db")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", flat(20), "feed")
    jump = bar(20, 600, 640, 600, 640)
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [jump], "feed")
    assert res.grades[jump.ts] == "Q"
    s.upsert_ibars("futures_cn", [replace(jump, ts=jump.ts + timedelta(hours=2))], "4h", "built")
    res = station.ingest_intraday(s, "futures_cn", "AU0", "1h", [jump, bar(21)], "feed")
    assert res.grades[jump.ts] == "X"
    assert jump.ts not in [b.ts for b in s.load_ibars("futures_cn", "AU0", "1h")]
    assert not s.load_ibars("futures_cn", "AU0", "4h")
    assert s.db.execute("SELECT new FROM bar_revisions").fetchone()[0] == "隔离"


def test_window_grade_and_aggregates(tmp_path):
    s = Store(tmp_path / "win.db")
    end = T0 + timedelta(hours=9)
    assert station.window_grade(s, "futures_cn", "AU0", "1h", end, 5) == ("Q", "没有已清洗的 K 线")
    station.ingest_intraday(s, "futures_cn", "AU0", "1h", flat(10), "feed",
                            in_session=lambda ts: ts != T0 + timedelta(hours=2))
    assert station.window_grade(s, "futures_cn", "AU0", "1h", end, 5)[0] == "A"
    # 入库仍保留“交易时段外”的 B。更早的这种 B 不拉低后续窗口；最新一根自己是时段外 B 仍阻断
    stored = dict(s.db.execute("SELECT ts, grade || ':' || reasons FROM bar_quality WHERE period='1h'").fetchall())
    assert stored[bar(2).ts.isoformat()] == "B:交易时段外"
    assert station.window_grade(s, "futures_cn", "AU0", "1h", end, 10)[0] == "A"
    g, why = station.window_grade(s, "futures_cn", "AU0", "1h", bar(2).ts, 1)
    assert g == "B" and "交易时段外" in why
    # 没经过清洗站的 K 线按“未清洗”
    s.upsert_ibars("futures_cn", [bar(10)], "1h", "manual")
    assert station.window_grade(s, "futures_cn", "AU0", "1h", end + timedelta(hours=1), 1) == (
        "Q", f"{bar(10).ts.isoformat()} 未经清洗")
    four = [replace(bar(3), n=4), replace(bar(7), n=4)]
    s.upsert_ibars("futures_cn", four, "4h", "built")
    station.grade_aggregates(s, "futures_cn", "AU0", four)
    rows = dict(s.db.execute("SELECT ts, grade FROM bar_quality WHERE period='4h'").fetchall())
    assert rows == {bar(3).ts.isoformat(): "B", bar(7).ts.isoformat(): "A"}
    assert station.window_grade(s, "futures_cn", "AU0", "4h", bar(7).ts, 2)[0] == "A"
    g, why = station.window_grade(s, "futures_cn", "AU0", "4h", bar(3).ts, 1)
    assert g == "B" and "组成的小时线未全部合格" in why


# ---- 接进期货交易台：开仓只认 A，平仓不受影响 ---------------------------------------------------------

def test_desk_blocks_open_on_unconfirmed_data_but_stops_still_fill(tmp_path):
    from test_v15_restart import NOW, SYMBOL, KEY, desk, seed
    from test_v15_scheduler_trace import runner
    # 1) 信号窗口里有一根待确认的跳变：开仓被挡，决策记录里写明原因
    s = Store(tmp_path / "gate.db")
    r = runner(s, tmp_path)
    feed = r.feeds["futures_cn"]
    original = feed.signal_1h

    def jumpy(sym):
        bars = original(sym)
        i = len([b for b in bars if b.ts <= NOW]) - 2
        bars[i] = replace(bars[i], high=D("660"), close=D("660"))
        return bars
    feed.signal_1h = jumpy
    r.hourly(NOW + timedelta(minutes=3))
    reasons = [row[0] for row in s.db.execute(
        "SELECT reason FROM decisions WHERE setup='donchian@1h' AND action='跳过'")]
    assert any(x.startswith("信号数据 ") for x in reasons), reasons
    assert not s.load_fills("futures_cn", "shadow", "donchian@1h")
    # 2) 已有持仓：最新合约 K 线是 B（无成交），止损照样触发并在下一根成交
    s2 = Store(tmp_path / "exit.db")
    seed(s2)
    d = desk(s2)
    d.cycle(NOW)
    first = d.feed.contract_1h(SYMBOL)[0]
    dead = replace(first, ts=NOW + timedelta(hours=1), open=D(595), high=D(595), low=D(595), close=D(595), volume=0)
    d.feed.contract_1h = lambda _: [first, dead]
    d.cycle(dead.ts)
    assert s2.get(KEY)["trigger_reason"] == "止损"
    assert station.window_grade(s2, "futures_cn", SYMBOL, "1h", dead.ts, 1)[0] == "B"
    nxt = replace(first, ts=dead.ts + timedelta(hours=1), open=D(597), high=D(597.5), low=D(596.5), close=D(597))
    d.feed.contract_1h = lambda _: [first, dead, nxt]
    d.cycle(nxt.ts)
    assert [(f[2], f[3]) for f in s2.load_fills("futures_cn", "shadow")] == [("buy", 2), ("sell", 2)]


def _gold():
    from fanren.markets import load_market
    plugin = load_market("futures_cn")
    return plugin, plugin.instrument("au2702", "au")


def _in_session_hours(end, n):
    plugin, inst = _gold()
    out, t = [], end
    while len(out) < n:
        if plugin.bar_in_session(t, inst):
            out.append(t)
        t -= timedelta(hours=1)
    return out[::-1]


def _session_bar(ts, sym="au.c", v=100, flat=False):
    px = D("600")
    if flat:
        return IBar(sym, ts, px, px, px, px, 0)
    return IBar(sym, ts, px, D("601"), D("599"), px, v)


def test_weekend_outside_session_does_not_block_entry_window(tmp_path):
    """周末/时段外 B 留在库里，但重新开市后不应挡住本来全是 A 的开仓窗口。"""
    from fanren.trading.futures_desk import Feed, FuturesDesk, load_paper

    plugin, inst = _gold()
    s = Store(tmp_path / "weekend.db")
    reopen = datetime(2026, 12, 21, 1, 30, tzinfo=timezone.utc)   # 周一 09:30 北京，黄金日盘第一根
    hours = _in_session_hours(reopen, 22)
    weekend = [
        datetime(2026, 12, 19, 1, 30, tzinfo=timezone.utc),     # 周六 09:30
        datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc),      # 周一 00:00，周日夜盘不开
    ]
    assert all(plugin.bar_in_session(ts, inst) for ts in hours)
    assert all(not plugin.bar_in_session(ts, inst) for ts in weekend)

    def series(sym):
        bars = [_session_bar(ts, sym) for ts in hours]
        bars += [_session_bar(ts, sym) for ts in weekend]
        return sorted(bars, key=lambda b: b.ts)

    in_session = lambda ts: plugin.bar_in_session(ts, inst)
    station.ingest_intraday(s, "futures_cn", "au.c", "1h", series("au.c"), "feed", in_session=in_session)
    station.ingest_intraday(s, "futures_cn", "au2702", "1h", series("au2702"), "feed", in_session=in_session)
    weekend_grade = s.db.execute(
        "SELECT grade, reasons FROM bar_quality WHERE symbol='au.c' AND period='1h' AND ts=?",
        (weekend[0].isoformat(),)).fetchone()
    assert weekend_grade == ("B", "交易时段外")

    hourly = s.load_ibars("futures_cn", "au.c", "1h")
    from fanren.data.futures import cn_4h, with_trading_day
    four = cn_4h(with_trading_day(hourly, plugin.is_trading_day))
    s.upsert_ibars("futures_cn", four, "4h", "built")
    station.grade_aggregates(s, "futures_cn", "au.c", four)
    mixed = [b for b in four if b.ts == weekend[0] or b.ts == weekend[1]]
    assert mixed, four
    stored_4h = {ts: (g, r) for ts, g, r in s.db.execute(
        "SELECT ts, grade, reasons FROM bar_quality WHERE symbol='au.c' AND period='4h'")}
    assert any(stored_4h[b.ts.isoformat()][0] == "B" for b in mixed)

    cfg = load_paper()
    cfg["futures_cn"] = {"products": {"au": "AU"}}
    desk = FuturesDesk(s, "futures_cn", Feed(lambda _: [], lambda _: []), cfg)
    assert desk.quality_blocker("au.c", "1h", reopen, "au2702") is None
    assert desk.quality_blocker("au.c", "4h", four[-1].ts, "au2702") is None
    # 决定开仓的那一根自己若是周末/时段外线，信号窗口和合约最新根都要挡住
    weekend_block = desk.quality_blocker("au.c", "1h", weekend[0], "au2702")
    assert weekend_block and "交易时段外" in weekend_block
    weekend_4h = next(b for b in four if b.ts == weekend[0] or b.ts == weekend[1])
    weekend_4h_block = desk.quality_blocker("au.c", "4h", weekend_4h.ts, "au2702")
    assert weekend_4h_block and weekend_4h_block.startswith("信号数据 ")


def test_halt_bar_still_blocks_entry_window(tmp_path):
    """无成交是真质量问题：即使窗口里还有时段外 B，开仓仍要挡住。"""
    from fanren.trading.futures_desk import Feed, FuturesDesk, load_paper

    plugin, inst = _gold()
    s = Store(tmp_path / "halt.db")
    halt = datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc)     # 周四 15:00 北京，au.c 曾因无成交被标 B
    reopen = datetime(2026, 12, 21, 1, 30, tzinfo=timezone.utc)
    hours = _in_session_hours(reopen, 16)          # 让周四无成交那根仍落在最近 20 根窗口里
    weekend = datetime(2026, 12, 19, 1, 30, tzinfo=timezone.utc)
    in_session = lambda ts: plugin.bar_in_session(ts, inst)

    def series(sym):
        stamps = sorted(set(hours) | {halt, weekend})
        return [_session_bar(ts, sym, flat=(ts == halt)) for ts in stamps]

    station.ingest_intraday(s, "futures_cn", "au.c", "1h", series("au.c"), "feed", in_session=in_session)
    station.ingest_intraday(s, "futures_cn", "au2702", "1h", series("au2702"), "feed", in_session=in_session)
    halt_grade = s.db.execute(
        "SELECT grade, reasons FROM bar_quality WHERE symbol='au.c' AND period='1h' AND ts=?",
        (halt.isoformat(),)).fetchone()
    assert halt_grade == ("B", "无成交（停牌或无报价）")

    cfg = load_paper()
    cfg["futures_cn"] = {"products": {"au": "AU"}}
    desk = FuturesDesk(s, "futures_cn", Feed(lambda _: [], lambda _: []), cfg)
    blocked = desk.quality_blocker("au.c", "1h", reopen, "au2702")
    assert blocked and "无成交" in blocked
    latest_halt = desk.quality_blocker("au.c", "1h", halt, "au2702")
    assert latest_halt and "无成交" in latest_halt
    from fanren.data.futures import cn_4h, with_trading_day
    four = cn_4h(with_trading_day(s.load_ibars("futures_cn", "au.c", "1h"), plugin.is_trading_day))
    s.upsert_ibars("futures_cn", four, "4h", "built")
    station.grade_aggregates(s, "futures_cn", "au.c", four)
    blocked_4h = desk.quality_blocker("au.c", "4h", four[-1].ts, "au2702")
    assert blocked_4h and blocked_4h.startswith("信号数据 ")


def test_outside_session_bar_does_not_block_protective_exit(tmp_path):
    """已有持仓：最新合约线即使是时段外 B，止损仍触发并在下一根成交。"""
    from test_v15_restart import NOW, SYMBOL, KEY, desk, seed

    s = Store(tmp_path / "exit-weekend.db")
    seed(s)
    d = desk(s)
    d.cycle(NOW)
    first = d.feed.contract_1h(SYMBOL)[0]
    weekend = datetime(2026, 12, 19, 1, 30, tzinfo=timezone.utc)
    plugin, inst = _gold()
    assert not plugin.bar_in_session(weekend, inst)
    dead = replace(first, ts=weekend, open=D(595), high=D(595), low=D(595), close=D(595), volume=80)
    d.feed.contract_1h = lambda _: [first, dead]
    d.cycle(dead.ts)
    g, why = station.window_grade(s, "futures_cn", SYMBOL, "1h", dead.ts, 1)
    assert g == "B" and "交易时段外" in why
    stored = s.db.execute(
        "SELECT grade, reasons FROM bar_quality WHERE symbol=? AND period='1h' AND ts=?",
        (SYMBOL, dead.ts.isoformat())).fetchone()
    assert stored == ("B", "交易时段外")
    # 最新一根是时段外 B 会挡开仓，但不挡平仓：这根有成交量，止损当场成交
    assert s.get(KEY) is None
    assert [(f[2], f[3]) for f in s.load_fills("futures_cn", "shadow")] == [("buy", 2), ("sell", 2)]
