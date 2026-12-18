"""Automatic COMEX hourly routing. No daily substitution or interactive login.

Yahoo first. The free fallback is Sina's continuous gold and silver hourlies (no key).
Databento stays off unless both FANREN_COMEX_DATABENTO=1 and DATABENTO_API_KEY are set,
and is never contacted otherwise. Delivery months are not served by the free fallback.
"""
from __future__ import annotations

import base64
import csv
from http.client import HTTPException
import io
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import futures as F

LOG = logging.getLogger(__name__)
HOUR = timedelta(hours=1)
URL = "https://hist.databento.com/v0/timeseries.get_range"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward credentials to another endpoint


def db_symbol(ticker, now):
    if ticker in ("GC=F", "SI=F"):
        return "continuous", ticker[:-2] + ".v.0"
    m = re.fullmatch(r"(MGC|SIL|GC|SI)([FGHJKMNQUVXZ])(\d\d)\.CMX", ticker)
    if not m or not -1 <= int(m[3]) - now.year % 100 <= 4:
        raise F.SourceError("unsupported or ambiguous COMEX delivery month")
    return "raw_symbol", m[1] + m[2] + m[3][-1]


def databento(ticker, now, last=None):
    key = os.environ.get("DATABENTO_API_KEY")
    if not key:
        raise F.SourceError("Databento credentials unavailable")
    stype, symbol = db_symbol(ticker, now)
    start = now - timedelta(days=60)
    if last is not None:
        start = max(start, min(last, now - HOUR * 2))
    params = dict(dataset="GLBX.MDP3", schema="ohlcv-1h", symbols=symbol,
                  stype_in=stype, encoding="csv", pretty_px="true", pretty_ts="true",
                  map_symbols="true", start=start.astimezone(timezone.utc).date().isoformat(),
                  limit=1600)
    auth = base64.b64encode((key + ":").encode()).decode()
    request = Request(URL, urlencode(params).encode(), {"Authorization": "Basic " + auth})
    with build_opener(_NoRedirect()).open(request, timeout=15) as response:
        body = response.read(1024 * 1024)
    if len(body) >= 1024 * 1024:
        raise F.SourceError("oversized response")
    bars = []
    for row in csv.DictReader(io.StringIO(body.decode())):
        # Databento may resolve a continuous series to its underlying futures symbol.
        actual = row["symbol"]
        if actual != symbol and not (stype == "continuous" and re.fullmatch(
                ticker[:-2] + r"[FGHJKMNQUVXZ][0-9]", actual)):
            raise F.SourceError("wrong instrument")
        start = datetime.fromisoformat(row["ts_event"])
        if start.tzinfo is None:
            raise F.SourceError("missing timezone")
        prices = [F._num(row[k], k) for k in ("open", "high", "low", "close")]
        bars.append(F.IBar(ticker, start.astimezone(timezone.utc) + HOUR, *prices, int(row["volume"])))
    return bars


def validated(ticker, bars, now, expected):
    closed = []
    for b in bars:
        if b.ts > now:
            continue
        if (b.symbol != ticker or b.ts.tzinfo is None or b.ts.minute or b.ts.second or
                b.ts.microsecond or b.volume < 0 or b.n != 1 or
                any(not p.is_finite() or p <= 0 for p in (b.open, b.high, b.low, b.close)) or
                (closed and b.ts <= closed[-1].ts)):
            raise F.SourceError("invalid hourly data")
        closed.append(F._check(b))
    if not closed or expected is None or closed[-1].ts != expected:
        raise F.SourceError("missing latest market hour")
    return closed


class Router:
    """Keep cooldowns across desk instances within the runner."""
    def __init__(self, yahoo, sina=None):
        self.yahoo = yahoo
        self.sina = sina or (lambda ticker, now: F.comex_hourly_sina(ticker, now=now))
        self.until = {}

    def read(self, ticker, now, expected, last=None):
        providers = [("yahoo", self.yahoo), ("sina", self.sina)]
        if os.getenv("FANREN_COMEX_DATABENTO") == "1" and os.getenv("DATABENTO_API_KEY"):
            providers.append(("databento", lambda t, at: databento(t, at, last)))
        failures = []
        for name, fetch in providers:
            if any(self.until.get(k, now) > now for k in ((name, ticker), (name, "*"))):
                failures.append(name + ":cooldown")
                continue
            try:
                bars = validated(ticker, fetch(ticker, now), now, expected)
            except (F.SourceError, OSError, ValueError, TypeError, KeyError, IndexError,
                    OverflowError, AttributeError, csv.Error, HTTPException) as exc:
                cause = exc.__cause__ or exc
                code = getattr(cause, "code", None)
                scope = "*" if code in (401, 403, 429) else ticker
                self.until[name, scope] = now + (2 * HOUR if scope == "*" else HOUR)
                failures.append(f"{name}:{code or type(exc).__name__}")
                LOG.warning("COMEX %s rejected %s until %s", ticker, failures[-1], self.until[name, scope])
                continue
            if name == "sina" and bars and all(b.volume == 0 for b in bars):
                LOG.warning("COMEX %s source=sina volume=0; hourly quotes kept; "
                            "paper fills stay blocked because the matcher rejects volume<=0", ticker)
            LOG.info("COMEX %s source=%s skipped=%s", ticker, name, failures)
            return bars, name
        raise F.SourceError(f"{ticker}: no fresh hourly source ({', '.join(failures)})")
