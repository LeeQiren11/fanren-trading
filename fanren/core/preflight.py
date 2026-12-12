"""Readiness check before a market's session (handbook: deployment and operations).

If any required check fails, that market only watches today: no new orders, the desk shows red,
an email goes out. Checks are small callables so the server wiring (data store, broker gateway,
AI endpoint) can plug in real probes later; built-ins cover what needs no network.
"""
from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable

from ..markets.base import MarketPlugin


@dataclass(frozen=True)
class CheckResult:
    key: str
    passed: bool
    detail: str = ""
    required: bool = True


@dataclass
class PreflightReport:
    market: str
    day: date
    results: list[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        required = [r for r in self.results if r.required]
        return bool(required) and all(r.passed for r in required)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.required and not r.passed]


Check = Callable[[MarketPlugin, date], CheckResult]


def holidays_covered(plugin: MarketPlugin, day: date) -> CheckResult:
    ok = day.year in plugin.holiday_years()
    return CheckResult("holidays_covered", ok,
                       "" if ok else f"{plugin.market_id}: {day.year} holiday calendar not filled in config")


def data_fresh(last_bar_day: Callable[[str], date | None]) -> Check:
    """last_bar_day(market_id) -> date of the newest stored daily bar."""
    def check(plugin: MarketPlugin, day: date) -> CheckResult:
        want = plugin.prev_trading_day(day)
        have = last_bar_day(plugin.market_id)
        ok = have is not None and have >= want
        return CheckResult("data_fresh", ok, f"newest bar {have}, expected {want}")
    return check


def disk_free(path: Path, min_gb: float = 5.0) -> Check:
    def check(plugin: MarketPlugin, day: date) -> CheckResult:
        free = shutil.disk_usage(path).free / 1e9
        return CheckResult("disk_free", free >= min_gb, f"{free:.1f} GB free")
    return check


def probe(key: str, fn: Callable[[], bool], required: bool = True) -> Check:
    """Wrap any yes/no probe (broker gateway logged in, AI endpoint reachable...)."""
    def check(plugin: MarketPlugin, day: date) -> CheckResult:
        try:
            return CheckResult(key, bool(fn()), required=required)
        except Exception as e:  # a probe that crashes counts as a failure, never as a pass
            return CheckResult(key, False, f"{type(e).__name__}: {e}", required=required)
    return check


def run(plugin: MarketPlugin, day: date, checks: list[Check]) -> PreflightReport:
    rep = PreflightReport(plugin.market_id, day)
    if not plugin.is_trading_day(day):
        rep.results.append(CheckResult("trading_day", False, "not a trading day"))
        return rep
    for c in checks:
        rep.results.append(c(plugin, day))
    return rep
