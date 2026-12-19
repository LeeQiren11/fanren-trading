import io
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import parse_qs

import pytest

from fanren.data import comex_router as R, futures as F
from fanren.store import Store
from fanren.trading.futures_desk import FuturesDesk, load_paper, real_feed, CycleReport

NOW = datetime(2026, 12, 8, 15, tzinfo=timezone.utc)
BAR = F.IBar("GC=F", NOW, *map(Decimal, (3000, 3010, 2990, 3001)), 20)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("DATABENTO_API_KEY", "test-only")
    monkeypatch.setenv("FANREN_COMEX_DATABENTO", "1")


@pytest.fixture(autouse=True)
def no_live_sina(monkeypatch):
    """Unit tests must not call Sina. Tests that want the free fallback replace this."""
    def offline(*args, **kwargs):
        raise F.SourceError("sina off in test")
    monkeypatch.setattr(F, "comex_hourly_sina", offline)


def test_rate_limit_shared_then_primary_recovers(enabled, monkeypatch):
    calls = []

    def primary(ticker, now):
        calls.append(ticker)
        if len(calls) == 1:
            raise F.SourceError("limited") from HTTPError("url", 429, "", {}, None)
        return [replace(BAR, ts=now)]

    monkeypatch.setattr(R, "databento", lambda t, now, last=None: [replace(BAR, symbol=t)])
    router = R.Router(primary)
    for ticker in ("GC=F", "SI=F"):
        assert router.read(ticker, NOW, NOW)[1] == "databento"
    assert calls == ["GC=F"]
    later = NOW + 2 * R.HOUR
    assert router.read("GC=F", later, later)[1] == "yahoo"


@pytest.mark.parametrize("bad", [[], [replace(BAR, ts=NOW-R.HOUR)], [replace(BAR, ts=NOW+R.HOUR)],
                                 [replace(BAR, symbol="SI=F")], [replace(BAR, low=Decimal(4000))],
                                 [BAR, BAR], [replace(BAR, volume=-1)]])
def test_bad_source_switches(enabled, monkeypatch, bad):
    monkeypatch.setattr(R, "databento", lambda t, now, last=None: [BAR])
    assert R.Router(lambda t, now: bad).read("GC=F", NOW, NOW) == ([BAR], "databento")


def test_no_paid_access_by_default(enabled, monkeypatch):
    monkeypatch.delenv("FANREN_COMEX_DATABENTO")
    monkeypatch.setattr(R, "databento", lambda *a: pytest.fail("paid request"))
    with pytest.raises(F.SourceError):
        R.Router(lambda *a: []).read("GC=F", NOW, NOW)


def test_free_sina_fallback_does_not_call_databento(monkeypatch):
    monkeypatch.delenv("FANREN_COMEX_DATABENTO", raising=False)
    monkeypatch.delenv("DATABENTO_API_KEY", raising=False)
    monkeypatch.setattr(R, "databento", lambda *a, **k: pytest.fail("paid request"))
    monkeypatch.setattr(F, "comex_hourly_sina", lambda ticker, client=None, now=None: [replace(BAR, symbol=ticker)])
    assert R.Router(lambda *a: []).read("GC=F", NOW, NOW) == ([BAR], "sina")


def test_sina_bars_keep_source_label(monkeypatch):
    cfg = load_paper()
    store = Store()
    desk = FuturesDesk(store, "comex", real_feed("comex", cfg), cfg)
    monkeypatch.setattr(F, "comex_bars", lambda *a: [])
    monkeypatch.setattr(F, "comex_hourly_sina", lambda ticker, client=None, now=None: [replace(BAR, symbol=ticker, volume=0)])
    monkeypatch.setattr(R, "databento", lambda *a, **k: pytest.fail("paid request"))
    report = CycleReport()
    desk.refresh(NOW, report)
    rows = store.db.execute(
        "SELECT symbol, source, volume FROM ibars WHERE period='1h' ORDER BY symbol").fetchall()
    assert rows == [("MGC.c", "sina", 0), ("SIL.c", "sina", 0)]
    assert any("成交量为 0" in line and "模拟成交仍会被拒绝" in line for line in report.lines)


def test_csv_contract_and_timestamps(enabled, monkeypatch):
    class Opener:
        def open(self, req, timeout):
            params = parse_qs(req.data.decode())
            assert params["symbols"] == ["MGCG7"]
            assert params["schema"] == ["ohlcv-1h"]
            assert params["stype_in"] == ["raw_symbol"]
            return io.BytesIO(b"ts_event,open,high,low,close,volume,symbol\n"
                              b"2026-12-08T14:00:00Z,3000,3010,2990,3001,20,MGCG7\n")

    monkeypatch.setattr(R, "build_opener", lambda *a: Opener())
    assert R.databento("MGCG27.CMX", NOW) == [replace(BAR, symbol="MGCG27.CMX")]
    assert R.db_symbol("SI=F", NOW) == ("continuous", "SI.v.0")


def test_desk_records_sources_and_fails_closed(enabled, monkeypatch):
    cfg = load_paper()
    store = Store()
    feed = real_feed("comex", cfg)
    desk = FuturesDesk(store, "comex", feed, cfg)
    monkeypatch.setattr(F, "comex_bars", lambda *a: [])
    monkeypatch.setattr(R, "databento", lambda t, now, last=None: [replace(BAR, symbol=t)])
    desk.refresh(NOW, CycleReport())
    assert store.db.execute("SELECT count(*) FROM ibars WHERE source='databento'").fetchone()[0] == 2
    monkeypatch.setattr(R, "databento", lambda *a: [])
    with pytest.raises(F.SourceError):
        desk.cycle(NOW + R.HOUR)
    assert store.get("feed_health:comex")["ok"] is False


def test_failback_preserves_previous_provider_history(enabled, monkeypatch):
    cfg = load_paper()
    store = Store()
    desk = FuturesDesk(store, "comex", real_feed("comex", cfg), cfg)
    monkeypatch.setattr(F, "comex_bars", lambda *a: [])
    monkeypatch.setattr(R, "databento", lambda t, now, last: [replace(BAR, symbol=t)])
    desk.refresh(NOW, CycleReport())
    monkeypatch.setattr(F, "comex_bars", lambda t, *a: [
        replace(BAR, symbol=t, volume=999), replace(BAR, symbol=t, ts=NOW+R.HOUR)])
    desk.refresh(NOW + R.HOUR, CycleReport())
    rows = store.db.execute("SELECT source, volume FROM ibars WHERE symbol='MGC.c' AND period='1h' ORDER BY ts")
    assert [tuple(r) for r in rows] == [("databento", 20), ("yahoo", 20)]


def test_daily_and_wrong_contract_rejected():
    for meta in ({"symbol": "GC=F", "dataGranularity": "1d"}, {"symbol": "SI=F"}):
        with pytest.raises(F.SourceError):
            F.parse_yahoo({"chart": {"result": [{"meta": meta}]}}, "GC=F", R.HOUR)
