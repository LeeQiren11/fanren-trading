"""Expired-contract hourly backfill: stitch by open interest, keep roll gaps, drop future bars."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fanren.data import cn_history as H
from fanren.data import futures as F
from fanren.data.futures import IBar
from fanren.data.http import PoliteClient

UTC = timezone.utc


def _bar(yymm, day, hour, close, oi=None, daily=False):
    ts = datetime(day.year, day.month, day.day, hour, tzinfo=F.SH).astimezone(UTC)
    trading = day if daily else None
    return IBar(yymm, ts, D(str(close)), D(str(close)) + 1, D(str(close)) - 1, D(str(close)), 10,
                oi, trading)


def test_stitch_follows_open_interest_and_keeps_the_roll_gap():
    d1, d2 = date(2026, 6, 1), date(2026, 6, 2)
    daily = {
        "2606": [_bar("2606", d1, 15, 100, oi=300, daily=True)],
        "2607": [_bar("2607", d1, 15, 80, oi=100, daily=True),
                 _bar("2607", d2, 15, 81, oi=400, daily=True)],
    }
    mains = H.mains_from_daily(daily)
    assert mains[d1] == "2606" and mains[d2] == "2607"
    hourly = {
        "2606": [_bar("2606", d1, 10, 100), _bar("2606", d2, 10, 999)],
        "2607": [_bar("2607", d1, 10, 50), _bar("2607", d2, 10, 81),
                 _bar("2607", date(2099, 1, 5), 10, 1)],
    }
    now = datetime(2026, 6, 3, tzinfo=UTC)
    bars, gaps = H.stitch(hourly, mains, lambda day: day.weekday() < 5, now, "cu.c")
    assert [b.close for b, _m in bars] == [D("100"), D("81")]
    assert [m for _b, m in bars] == ["2606", "2607"]
    assert gaps == [{"from": "2606", "to": "2607", "at": bars[1][0].ts.isoformat(),
                     "prev_close": "100", "next_open": "81"}]
    assert all(b.symbol == "cu.c" for b, _m in bars)


def test_cn_bars_drop_a_future_bar():
    def body(_url):
        return ("var _x=(" + __import__("json").dumps([
            {"d": "2020-01-02 10:00:00", "o": "1", "h": "2", "l": "1", "c": "1.5", "v": "3", "p": "1"},
            {"d": "2099-01-04 10:00:00", "o": "1", "h": "2", "l": "1", "c": "1.5", "v": "3", "p": "1"},
        ]) + ");").encode()

    class Opener:
        def open(self, req, timeout=None):
            class R:
                def read(self):
                    return body(req.full_url)
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False
            return R()

    bars = F.cn_bars("CU0", "60m", PoliteClient(min_interval=0, jitter=0, retries=0, opener=Opener()))
    assert len(bars) == 1 and bars[0].ts.year == 2020
