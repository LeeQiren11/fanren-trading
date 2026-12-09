"""A-share trading calendar from the Shenzhen Stock Exchange (official, no key).

Ported from simonlin1212/a-stock-data §12 ``trading_calendar`` (Apache-2.0), see NOTICE. Strict on
purpose: an unpublished month or a month with missing days raises instead of being read as
"closed all month", because a wrong calendar breaks the scheduler and the preflight check.

``year_holidays`` turns a whole year into the weekday-closure list that config/markets/cn_a.toml
(and futures_cn.toml, same exchange holidays) keeps under [holidays].
"""
from __future__ import annotations

import calendar
from datetime import date, datetime

from .http import PoliteClient, SourceError

SZSE_CAL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"


def _iso(v: str) -> str:
    v = str(v).strip()
    fmt = "%Y%m%d" if len(v) == 8 and v.isdigit() else "%Y-%m-%d"
    return datetime.strptime(v, fmt).date().isoformat()


def parse_month(payload, year: int, month: int) -> dict[date, bool]:
    data = (payload or {}).get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or not data:
        raise SourceError(f"SZSE calendar {year}-{month:02d} not published yet")
    out: dict[date, bool] = {}
    for rec in data:
        flag, day = str(rec.get("jybz")), rec.get("jyrq")
        if flag not in ("0", "1") or not day:
            raise SourceError("SZSE calendar: unexpected fields")
        d = date.fromisoformat(_iso(day))
        if d in out:
            raise SourceError(f"SZSE calendar: duplicate day {d}")
        out[d] = flag == "1"
    last = calendar.monthrange(year, month)[1]
    if set(out) != {date(year, month, i) for i in range(1, last + 1)}:
        raise SourceError(f"SZSE calendar {year}-{month:02d}: days missing or month mismatch")
    return out


def trading_calendar(year: int, month: int, client: PoliteClient | None = None) -> dict[date, bool]:
    client = client or PoliteClient(min_interval=1.0)
    payload = client.get_json(SZSE_CAL, {"month": f"{year}-{month}"},
                              headers={"Referer": "https://www.szse.cn/"})
    return parse_month(payload, year, month)


def year_holidays(year: int, client: PoliteClient | None = None) -> list[date]:
    """Weekdays on which the exchange is closed, for the whole year. Raises if any month is missing."""
    closed: list[date] = []
    for m in range(1, 13):
        for d, is_open in sorted(trading_calendar(year, m, client).items()):
            if not is_open and d.weekday() < 5:
                closed.append(d)
    return closed
