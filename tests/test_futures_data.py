import json
from datetime import date, datetime, timedelta, timezone

import pytest

from fanren.data import futures as F
from fanren.data.http import PoliteClient, SourceError
from fanren.data.roll import RollState, must_leave, next_main
from fanren.markets import load_market
from fanren.store import Store

UTC = timezone.utc


class FakeResp:
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): pass


class FakeOpener:
    def __init__(self, fn): self.fn, self.urls = fn, []
    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        return FakeResp(self.fn(req.full_url))


def client(fn):
    return PoliteClient(min_interval=0, jitter=0, retries=0, opener=FakeOpener(fn))


def sina_rows(rows):
    return ("var _x=(" + json.dumps(rows) + ");").encode()


def test_sina_hourly_parse_end_time_utc():
    rows = [{"d": "2026-12-09 22:00:00", "o": "610", "h": "612", "l": "609", "c": "611", "v": "100", "p": "200000"},
            {"d": "2026-12-09 23:00:00", "o": "611", "h": "613", "l": "610", "c": "612.5", "v": "80", "p": "200100"}]
    bars = F.cn_bars("AU0", "60m", client(lambda u: sina_rows(rows)))
    assert bars[0].ts == datetime(2026, 12, 9, 14, 0, tzinfo=UTC)      # 22:00 Beijing = 14:00 UTC
    assert bars[1].oi == 200100 and str(bars[1].close) == "612.5"


def test_sina_refuses_bad_rows():
    bad = [{"d": "2026-12-09 22:00:00", "o": "610", "h": "605", "l": "609", "c": "611", "v": "1", "p": "1"}]
    with pytest.raises(SourceError):
        F.cn_bars("AU0", "60m", client(lambda u: sina_rows(bad)))
    with pytest.raises(SourceError):
        F.cn_bars("AU0", "60m", client(lambda u: b"<html>blocked</html>"))
    with pytest.raises(SourceError, match="0 bars"):
        F.cn_bars("AU2905", "60m", client(lambda u: b"var _x=(null);"))


def test_sina_global_hourly_is_beijing_bar_end():
    rows = [{"d": "2026-12-18 06:00:00", "o": "4300.1", "h": "4302", "l": "4298", "c": "4301.5", "v": "0", "p": "0"},
            {"d": "2026-12-18 08:00:00", "o": "4301.5", "h": "4304", "l": "4300", "c": "4303", "v": "0", "p": "0"}]
    bars = F.parse_sina_global_hourly(sina_rows(rows), "GC=F")
    assert bars[0].ts == datetime(2026, 12, 17, 22, 0, tzinfo=UTC)   # 06:00 Beijing
    assert bars[1].ts == datetime(2026, 12, 18, 0, 0, tzinfo=UTC)
    assert bars[0].symbol == "GC=F" and bars[0].volume == 0 and str(bars[0].close) == "4301.5"
    with pytest.raises(SourceError):
        F.parse_sina_global_hourly(b"<html>blocked</html>", "SI=F")


def test_sina_hourly_refuses_delivery_month():
    with pytest.raises(SourceError, match="no free COMEX hourly"):
        F.comex_hourly_sina("MGCG27.CMX")


def test_sina_micro_symbols_use_gc_si_and_drop_the_unfinished_bar():
    seen = []

    def body(url):
        seen.append(url)
        return sina_rows([
            {"d": "2026-12-18 20:00:00", "o": "3660", "h": "3662", "l": "3658", "c": "3661", "v": "0"},
            {"d": "2026-12-18 21:00:00", "o": "3661", "h": "3664", "l": "3660", "c": "3663", "v": "0"},
        ])

    now = datetime(2026, 12, 18, 12, 30, tzinfo=UTC)  # 20:30 Beijing; the 21:00 bar is still open
    bars = F.comex_hourly_sina("MGC=F", client(body), now)
    assert "symbol=GC" in seen[0] and "symbol=MGC" not in seen[0]
    assert len(bars) == 1 and bars[0].symbol == "MGC=F" and bars[0].volume == 0
    assert bars[0].ts == datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    F.comex_hourly_sina("SIL=F", client(body), now)
    assert "symbol=SI" in seen[1] and "symbol=SIL" not in seen[1]


def test_yahoo_parse_skips_nulls_and_uses_end_time():
    t0 = int(datetime(2026, 12, 8, 14, 0, tzinfo=UTC).timestamp())
    payload = {"chart": {"result": [{"timestamp": [t0, t0 + 3600, t0 + 7200],
               "indicators": {"quote": [{"open": [2650.1, None, 2652.0], "high": [2655.0, None, 2653.0],
                                         "low": [2649.0, None, 2650.5], "close": [2654.2, None, 2651.0],
                                         "volume": [1200, None, 900]}]}}], "error": None}}
    bars = F.comex_bars("GC=F", "60m", client(lambda u: json.dumps(payload).encode()))
    assert len(bars) == 2
    assert bars[0].ts == datetime(2026, 12, 8, 15, 0, tzinfo=UTC)


def test_trading_day_night_session():
    p = load_market("futures_cn")
    # Friday 2026-12-11 22:00 Beijing -> Monday 2026-12-14
    fri_night = datetime(2026, 12, 11, 14, 0, tzinfo=UTC)
    assert F.cn_trading_day(fri_night, p.is_trading_day) == date(2026, 12, 14)
    # Saturday 01:00 Beijing (still Friday's night session) -> Monday
    sat_early = datetime(2026, 12, 11, 17, 0, tzinfo=UTC)
    assert F.cn_trading_day(sat_early, p.is_trading_day) == date(2026, 12, 14)
    # Wednesday 10:00 Beijing -> same day
    assert F.cn_trading_day(datetime(2026, 12, 9, 2, 0, tzinfo=UTC), p.is_trading_day) == date(2026, 12, 9)


def _hour(sym, ts_local_str, px):
    from decimal import Decimal as D
    ts = datetime.strptime(ts_local_str, "%Y-%m-%d %H:%M").replace(tzinfo=F.SH).astimezone(UTC)
    return F.IBar(sym, ts, D(px), D(px) + 1, D(px) - 1, D(px), 10, 5)


def test_cn_4h_never_mixes_night_and_day():
    p = load_market("futures_cn")
    hours = ["2026-12-09 22:00", "2026-12-09 23:00", "2026-12-10 00:00", "2026-12-10 01:00", "2026-12-10 02:00",
             "2026-12-10 02:30", "2026-12-10 10:00", "2026-12-10 11:00", "2026-12-10 11:30", "2026-12-10 14:00",
             "2026-12-10 15:00"]
    bars = F.with_trading_day([_hour("AU0", h, 600 + i) for i, h in enumerate(hours)], p.is_trading_day)
    four = F.cn_4h(bars)
    assert [b.n for b in four] == [4, 2, 4, 1]
    assert four[0].open == 600 and four[0].close == 603 and four[0].high == 604
    assert {b.trading_day for b in four} == {date(2026, 12, 10)}
    # the last group (1 bar) is still open right after its end, final 70 minutes later
    assert len(F.closed_only(four, four[-1].ts + timedelta(minutes=5))) == 3
    assert len(F.closed_only(four, four[-1].ts + timedelta(minutes=75))) == 4


def test_comex_4h_utc_buckets():
    from decimal import Decimal as D
    start = datetime(2026, 12, 8, 1, 0, tzinfo=UTC)
    hours = [F.IBar("GC=F", start + timedelta(hours=i + 1), D(2600 + i), D(2601 + i), D(2599 + i), D(2600 + i), 1)
             for i in range(6)]   # starts 01..06 UTC
    four = F.comex_4h(hours)
    assert [b.n for b in four] == [3, 3]          # 01-04 bucket 0, 04-07 bucket 1


def test_roll_forward_only_and_confirmed():
    s = RollState()
    s = next_main(s, {"2702": 100, "2704": 50}, date(2026, 12, 1))
    assert s.main == "2702"
    s = next_main(s, {"2702": 100, "2704": 120}, date(2026, 12, 2))
    assert s.main == "2702" and s.streak == 1           # needs two days
    s = next_main(s, {"2702": 90, "2704": 130}, date(2026, 12, 3))
    assert s.main == "2704"
    s = next_main(s, {"2702": 500, "2704": 130}, date(2026, 12, 4))
    assert s.main == "2704"                              # never back to a nearer month


def test_roll_forced_before_delivery_month():
    assert not must_leave("2702", date(2027, 1, 14)) and must_leave("2702", date(2027, 1, 15))
    s = next_main(RollState("2702"), {"2702": 900, "2704": 100}, date(2027, 1, 16))
    assert s.main == "2704"


def test_store_ibars_roundtrip():
    s = Store()
    bars = [_hour("AU0", "2026-12-10 10:00", 600), _hour("AU0", "2026-12-10 11:00", 601)]
    s.upsert_ibars("futures_cn", bars, "1h", "sina")
    back = s.load_ibars("futures_cn", "AU0", "1h")
    assert [b.close for b in back] == [b.close for b in bars] and back[0].ts == bars[0].ts
    assert s.load_ibars("futures_cn", "AU0", "1h", limit=1)[0].ts == bars[1].ts
    s.put("roll:au", {"main": "2702"})
    assert s.get("roll:au") == {"main": "2702"} and s.get("x", 1) == 1
