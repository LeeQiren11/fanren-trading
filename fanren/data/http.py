"""Polite HTTP for free data sources (stdlib only).

Lessons taken from simonlin1212/a-stock-data (Apache-2.0, "东财防封铁律"), see NOTICE:
- serial requests per host with a minimum interval plus random jitter (Eastmoney bans an IP at about
  5 requests/s, 10 concurrent or 200 per minute);
- retry connection errors, 429 and 5xx with exponential backoff; never retry 403 (a ban signal:
  retrying makes it worse);
- keep TLS verification ON (the upstream file turns it off for a few hosts; we do not).
"""
from __future__ import annotations

import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


class SourceError(RuntimeError):
    """The source failed or answered something we cannot trust. Never treated as 'no data'."""


class Banned(SourceError):
    pass


@dataclass
class PoliteClient:
    min_interval: float = 0.6
    jitter: float = 0.4
    retries: int = 3
    backoff: float = 1.5
    timeout: float = 20.0
    _last: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    opener: object = None          # tests inject a fake with .open(request, timeout)

    def _wait(self, host: str) -> None:
        with self._lock:
            gap = time.monotonic() - self._last.get(host, 0.0)
            need = self.min_interval + random.uniform(0, self.jitter)
            if gap < need:
                time.sleep(need - gap)
            self._last[host] = time.monotonic()

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> bytes:
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        host = urllib.parse.urlsplit(url).netloc
        req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
        opener = self.opener or urllib.request.build_opener()
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            self._wait(host)
            try:
                with opener.open(req, timeout=self.timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    raise Banned(f"{host}: HTTP 403 (rate-limit ban signal; slow down, do not retry)") from e
                if e.code != 429 and e.code < 500:
                    raise SourceError(f"{host}: HTTP {e.code}") from e
                last_exc = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                last_exc = e
            if attempt < self.retries:
                time.sleep(self.backoff * (2 ** attempt))
        raise SourceError(f"{host}: failed after {self.retries + 1} attempts: {last_exc}")

    def get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        body = self.get(url, params, headers).decode("utf-8", "replace").strip()
        if not body:
            return None
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise SourceError(f"not JSON from {url[:80]}") from e
