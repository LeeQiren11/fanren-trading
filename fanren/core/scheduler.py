"""Trading-calendar scheduler (handbook: core modules, "调度").

Rules (adapted from the AJstock auto mode idea, re-implemented):
- a job belongs to one market and runs on that market's trading days, at a local time;
- each job runs at most once per trading day (claimed atomically in the store);
- an intraday job whose window has passed is recorded as "missed" and never run late
  (no buying after the open window, no selling after the close);
- an after-close job (catch_up=True, e.g. the evening scan and next-day plan) may still run
  late the same evening if the server was down at the scheduled time;
- a crashing job is recorded as "failed" with the error and never takes the scheduler down.

``tick(now)`` is called every minute by the service loop; it is pure apart from the store.
"""
from __future__ import annotations

import traceback
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable

from ..markets.base import MarketPlugin
from ..store import Store


@dataclass(frozen=True)
class Job:
    name: str
    plugin: MarketPlugin
    at: time                    # local market time
    fn: Callable[[date], str | None]
    window: timedelta = timedelta(minutes=10)
    catch_up: bool = False      # may run late the same day (after-close work only)
    latest: time = time(23, 30) # catch-up jobs do not start after this local time


@dataclass(frozen=True)
class TickResult:
    job: str
    status: str                 # ran / failed / missed / skipped
    detail: str = ""


def tick(store: Store, jobs: list[Job], now: datetime) -> list[TickResult]:
    out: list[TickResult] = []
    for job in jobs:
        local = now.astimezone(job.plugin.tz)
        today = local.date()
        if not job.plugin.is_trading_day(today):
            continue
        if store.job_status(job.name, today) is not None:
            continue
        start = datetime.combine(today, job.at, tzinfo=job.plugin.tz)
        if local < start:
            continue
        in_window = local < start + job.window
        if not in_window and not (job.catch_up and local.time() <= job.latest):
            store.mark_missed(job.name, today)
            out.append(TickResult(job.name, "missed"))
            continue
        if not store.claim_job(job.name, today):
            continue
        try:
            detail = job.fn(today) or ""
            store.finish_job(job.name, today, "ok", detail)
            out.append(TickResult(job.name, "ran", detail))
        except Exception as e:  # recorded, shown red on the desk; never stops other jobs
            store.finish_job(job.name, today, "failed", f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")
            out.append(TickResult(job.name, "failed", f"{type(e).__name__}: {e}"))
    return out
