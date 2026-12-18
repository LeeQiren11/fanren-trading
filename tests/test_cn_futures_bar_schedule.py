"""Tests for China futures Sina 60-minute bar close schedules and AKShare 1.20+ research fallbacks."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fanren.markets import load_market
from fanren.research import sources
from fanren.store import Store
from fanren.trading.futures_desk import FuturesDesk

SH = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc


def _bjt(y, m, d, H, M=0):
    return datetime(y, m, d, H, M, tzinfo=SH).astimezone(UTC)


def test_cn_futures_daytime_1003_no_false_stale():
    plugin = load_market("futures_cn")
    now = _bjt(2026, 12, 16, 10, 3)  # Wednesday 10:03 BJT

    au = plugin.instrument("au", "au")
    ag = plugin.instrument("ag", "ag")
    cu = plugin.instrument("cu", "cu")
    if_ = plugin.instrument("IF", "IF")

    assert plugin.expected_bar_end(now, au) == _bjt(2026, 12, 16, 9, 30)
    assert plugin.expected_bar_end(now, ag) == _bjt(2026, 12, 16, 9, 30)
    assert plugin.expected_bar_end(now, cu) == _bjt(2026, 12, 16, 10, 0)
    assert plugin.expected_bar_end(now, if_) == _bjt(2026, 12, 15, 15, 0)

    assert FuturesDesk._stale(_bjt(2026, 12, 16, 9, 30), now, plugin, au) is False
    assert FuturesDesk._stale(_bjt(2026, 12, 16, 10, 0), now, plugin, cu) is False
    assert FuturesDesk._stale(_bjt(2026, 12, 15, 15, 0), now, plugin, if_) is False


def test_cn_futures_full_daytime_schedule_and_real_outage():
    plugin = load_market("futures_cn")
    au = plugin.instrument("au", "au")
    cu = plugin.instrument("cu", "cu")
    if_ = plugin.instrument("IF", "IF")

    # au/ag daytime closes: 09:30, 10:45, 13:45, 14:45, 15:00
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 11, 3), au) == _bjt(2026, 12, 16, 10, 45)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 14, 3), au) == _bjt(2026, 12, 16, 13, 45)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 14, 50), au) == _bjt(2026, 12, 16, 14, 45)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 15, 3), au) == _bjt(2026, 12, 16, 15, 0)

    # cu daytime closes: 10:00, 11:15, 14:15, 15:00
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 11, 3), cu) == _bjt(2026, 12, 16, 10, 0)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 11, 20), cu) == _bjt(2026, 12, 16, 11, 15)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 14, 20), cu) == _bjt(2026, 12, 16, 14, 15)

    # IF daytime closes: 10:30, 11:30, 14:00, 15:00
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 10, 35), if_) == _bjt(2026, 12, 16, 10, 30)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 11, 35), if_) == _bjt(2026, 12, 16, 11, 30)
    assert plugin.expected_bar_end(_bjt(2026, 12, 16, 14, 5), if_) == _bjt(2026, 12, 16, 14, 0)

    # Real outage must still alert:
    assert FuturesDesk._stale(_bjt(2026, 12, 16, 2, 0), _bjt(2026, 12, 16, 10, 3), plugin, au) is True
    assert FuturesDesk._stale(_bjt(2026, 12, 16, 10, 0), _bjt(2026, 12, 16, 11, 20), plugin, cu) is True
    assert FuturesDesk._stale(_bjt(2026, 12, 15, 15, 0), _bjt(2026, 12, 16, 10, 35), plugin, if_) is True


def test_cn_futures_friday_night_and_saturday():
    plugin = load_market("futures_cn")
    au = plugin.instrument("au", "au")
    cu = plugin.instrument("cu", "cu")
    if_ = plugin.instrument("IF", "IF")

    sat_early = _bjt(2026, 12, 19, 1, 26)
    assert plugin.expected_bar_end(sat_early, au) == _bjt(2026, 12, 19, 1, 0)
    assert plugin.expected_bar_end(sat_early, cu) == _bjt(2026, 12, 19, 1, 0)
    assert plugin.expected_bar_end(sat_early, if_) == _bjt(2026, 12, 18, 15, 0)

    sat_day = _bjt(2026, 12, 19, 10, 3)
    assert plugin.expected_bar_end(sat_day, au) == _bjt(2026, 12, 19, 2, 0)
    assert plugin.expected_bar_end(sat_day, cu) == _bjt(2026, 12, 19, 1, 0)
    assert plugin.expected_bar_end(sat_day, if_) == _bjt(2026, 12, 18, 15, 0)


def test_akshare_120_research_fallback_and_guard(tmp_path):
    store = Store(tmp_path / "r.db")
    sources.ensure(store)
    cfg = {"licence": "MIT"}

    class FakeDF:
        def to_dict(self, orient):
            return [{"日期": "2026-12-18", "开盘": 10, "最高": 11, "最低": 9, "收盘": 10.5, "成交量": 1000}]

    ak_new = SimpleNamespace(stock_zh_a_hist_em=lambda **kw: FakeDF())
    assert sources.akshare_daily(store, "cn_a", "600519", cfg, date(2026, 12, 18), ak=ak_new) == 1
    assert sources.akshare_financials(store, "cn_a", "600519", cfg, date(2026, 12, 18), ak=ak_new) == 0
