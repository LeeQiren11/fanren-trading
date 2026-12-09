from datetime import datetime, timedelta, timezone
from pathlib import Path

from fanren.run import Runner
from fanren.store import Store
from fanren.trading.futures_desk import Feed

UTC = timezone.utc


def test_hourly_once_per_hour_and_failures_recorded(tmp_path: Path):
    calls = []

    def boom(product):
        calls.append(product)
        raise RuntimeError("source down")

    feeds = {m: Feed(boom, lambda s: []) for m in ("futures_cn", "comex")}
    store = Store()
    r = Runner(store, tmp_path, feeds)
    t = datetime(2026, 12, 9, 3, 5, tzinfo=UTC)
    r.hourly(t)
    r.hourly(t + timedelta(minutes=20))          # same hour: not again
    st = store.get("cycle:comex")
    assert st["status"] == "failed" and "source down" in st["detail"]
    n = len(calls)
    r.hourly(t + timedelta(hours=1))
    assert len(calls) == 2 * n
    r.hourly(datetime(2026, 12, 9, 6, 1, tzinfo=UTC))   # before minute 3: wait
    assert len(calls) == 2 * n


def test_calendar_from_store_applies(tmp_path: Path):
    store = Store()
    y = datetime.now(UTC).year
    store.put(f"holidays:futures_cn:{y}", [f"{y}-10-01"])
    r = Runner(store, tmp_path, {m: Feed(lambda p: [], lambda s: []) for m in ("futures_cn", "comex")})
    assert y in r.plugins["futures_cn"].holiday_years()
    from datetime import date
    assert not r.plugins["futures_cn"].is_trading_day(date(y, 10, 1)) or date(y, 10, 1).weekday() >= 5
