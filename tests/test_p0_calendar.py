"""P0: feed health judged on the trading calendar (no false StaleFeed on weekends, breaks, closed hours)."""
from datetime import datetime, timezone

from fanren.markets import load_market
from fanren.trading.futures_desk import FuturesDesk

UTC = timezone.utc


def test_weekend_is_not_stale():
    plugin = load_market("futures_cn")
    sat = datetime(2026, 12, 12, 10, 3, tzinfo=UTC)          # Saturday, market shut
    expected = plugin.expected_bar_end(sat)
    assert expected is not None and expected < sat
    assert expected.weekday() in (4, 5)                       # last bar is from Friday night / Sat 02:xx
    assert FuturesDesk._stale(expected, sat, plugin) is False


def test_missing_bar_during_open_hour_is_stale():
    plugin = load_market("futures_cn")
    wed = datetime(2026, 12, 9, 3, 3, tzinfo=UTC)             # 11:03 Beijing, morning session open
    expected = plugin.expected_bar_end(wed)
    assert expected == datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
    assert FuturesDesk._stale(datetime(2026, 12, 9, 2, 0, tzinfo=UTC), wed, plugin) is True
    assert FuturesDesk._stale(expected, wed, plugin) is False


def test_midday_break_expects_no_new_bar():
    plugin = load_market("futures_cn")
    # 12:40 Beijing, inside the 11:30-13:30 break. The 11:00-12:00 hour is judged by its last minute
    # (11:59, a break), so the newest expected bar is the one ending 11:00 Beijing. Conservative on purpose:
    # a half-open hour never raises a false StaleFeed.
    t = datetime(2026, 12, 9, 4, 40, tzinfo=UTC)
    exp = plugin.expected_bar_end(t)
    assert exp == datetime(2026, 12, 9, 3, 0, tzinfo=UTC)
    assert FuturesDesk._stale(datetime(2026, 12, 9, 3, 0, tzinfo=UTC), t, plugin) is False
