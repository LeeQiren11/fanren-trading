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
    g, why = station.window_grade(s, "futures_cn", "AU0", "1h", end, 10)
    assert g == "B" and "交易时段外" in why
    # 没经过清洗站的 K 线按“未清洗”
    s.upsert_ibars("futures_cn", [bar(10)], "1h", "manual")
    assert station.window_grade(s, "futures_cn", "AU0", "1h", end + timedelta(hours=1), 1) == (
        "Q", f"{bar(10).ts.isoformat()} 未经清洗")
    four = [replace(bar(3), n=4), replace(bar(7), n=4)]
    station.grade_aggregates(s, "futures_cn", "AU0", four)
    rows = dict(s.db.execute("SELECT ts, grade FROM bar_quality WHERE period='4h'").fetchall())
    assert rows == {bar(3).ts.isoformat(): "B", bar(7).ts.isoformat(): "A"}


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
