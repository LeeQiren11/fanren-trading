"""A-share and HK snapshot quotes using the public endpoints behind easyquotation.

easyquotation (https://github.com/shidenggui/easyquotation, MIT, last PyPI release 0.7.7)
wraps Sina ``hq.sinajs.cn``, Tencent ``qt.gtimg.cn`` / ``sqt.gtimg.cn``, Jisilu, HK daily
K-line and Bank of China FX. This module reimplements only the quote mapping we need, on
the standard library and :class:`~fanren.data.http.PoliteClient`:

* no ``requests`` / ``easyutils`` / ``six`` dependency (this package stays stdlib-only);
* serial polite requests instead of a thread pool;
* HTTPS, TLS verification on, Sina ``Referer`` set;
* STAR (688/689) Tencent volume kept in shares (easyquotation multiplies every Tencent
  volume by 100, which would inflate STAR 100-fold);
* missing or zero volume is left as zero and never estimated.

Coverage checked against the library sources (2026-01-01):

* A-share last quote: Sina and Tencent (price, previous close, high, low, volume, amount).
* HK last quote: Tencent ``hkquote`` (needs a code list; there is no full-market dump).
* HK daily K-line: Tencent ``daykline`` defaults to forward-adjusted (``qfq``) bars, so it
  is not used for selection raw prices.
* Jisilu: ETF / QDII / convertible bonds; full lists want a browser cookie. Not used.
* US stocks: not offered.
* COMEX gold/silver: not offered. Sina ``hf_GC`` / ``hf_SI`` last quotes exist on the same
  host but are not part of easyquotation, are snapshots rather than hourly bars, and the
  live sample reported volume 0. They cannot replace COMEX hourly volume.
* No source here provides real hourly volume.

The selection import uses this only as a fallback, and only when
``config/research.toml`` has ``sources.easyquotation.enabled = true``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Iterable, Optional

from .http import Banned, PoliteClient, SourceError

SINA_URL = "https://hq.sinajs.cn/list="
TENCENT_URL = "https://qt.gtimg.cn/q="
HK_URL = "https://sqt.gtimg.cn/utf8/q="
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/"}
TENCENT_HEADERS = {"Referer": "https://finance.qq.com/"}
SINA_BATCH = 80
TENCENT_BATCH = 60
HK_BATCH = 60

SINA_LINE = re.compile(r'hq_str_(\w+)="([^"]*)"')
TENCENT_LINE = re.compile(r'v_(\w+)="([^"]*)"')
HK_LINE = re.compile(r'v_r_hk(\d+)="([^"]*)"')


@dataclass(frozen=True)
class Quote:
    symbol: str
    name: str
    close: float
    prev: Optional[float]
    high: float
    low: float
    volume: int          # shares; 0 means no trade or unknown — never filled in
    amount: float
    mcap: Optional[float]
    day: Optional[date]
    suspended: bool


def _float(v) -> Optional[float]:
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--"):
        return None
    try:
        x = float(s)
    except ValueError:
        return None
    return x if x == x and abs(x) != float("inf") else None


def _int_shares(v) -> int:
    x = _float(v)
    if x is None or x <= 0:
        return 0
    return int(x)


def _day_sina(v: str) -> Optional[date]:
    s = (v or "").strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _day_tencent(v: str) -> Optional[date]:
    s = re.sub(r"[^0-9]", "", v or "")[:8]
    if len(s) != 8:
        return None
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _day_hk(v: str) -> Optional[date]:
    s = (v or "").strip()[:10].replace("/", "-")
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def cn_prefix(code: str) -> Optional[str]:
    """``sh`` / ``sz`` / ``bj`` + 6-digit code, or None if the code is not an A share."""
    c = str(code or "").strip().lower()
    explicit = None
    if c[:2] in ("sh", "sz", "bj") and c[2:].isdigit():
        explicit, c = c[:2], c[2:]
    if not c.isdigit():
        return None
    c = c.zfill(6)
    if c.startswith(("688", "689", "600", "601", "603", "605")):
        board = "sh"
    elif c.startswith(("000", "001", "002", "003", "300", "301")):
        board = "sz"
    elif c.startswith(("43", "83", "87", "88", "92")):
        board = "bj"
    else:
        return None
    if explicit and explicit != board:
        return None
    return board + c


def hk_code(code: str) -> Optional[str]:
    """HK codes are 5 digits with leading zeros (``700`` -> ``00700``)."""
    s = str(code or "").strip().upper().replace(".HK", "")
    if s.startswith("R_HK"):
        s = s[4:]
    if s.startswith("HK"):
        s = s[2:]
    if not s.isdigit():
        return None
    return s.zfill(5)


def tencent_volume_unit(code: str) -> int:
    """Tencent spot volume is shares for STAR (688/689) and lots of 100 otherwise."""
    c = code[2:] if code[:2] in ("sh", "sz", "bj") else code
    return 1 if c.startswith(("688", "689")) else 100


def parse_sina(body: bytes) -> list[Quote]:
    text = body.decode("gb18030", "replace")
    out = []
    for m in SINA_LINE.finditer(text):
        raw, payload = m.group(1), m.group(2)
        pref = cn_prefix(raw)
        if not pref or not payload:
            continue
        parts = payload.split(",")
        if len(parts) < 32:
            continue
        name = parts[0].strip()
        prev, close = _float(parts[2]), _float(parts[3])
        high, low = _float(parts[4]), _float(parts[5])
        volume = _int_shares(parts[8])          # Sina field 8 is shares
        amount = _float(parts[9]) or 0.0        # Sina field 9 is yuan
        day = _day_sina(parts[30])
        status = parts[32].strip() if len(parts) > 32 else ""
        suspended = volume <= 0 or not close or close <= 0 or status in ("03", "-3")
        if close is None:
            close = 0.0
        out.append(Quote(pref[2:], name, close or 0.0, prev, high or close or 0.0, low or close or 0.0,
                         volume, amount, None, day, suspended))
    return out


def parse_tencent(body: bytes) -> list[Quote]:
    text = body.decode("gbk", "replace")
    out = []
    for m in TENCENT_LINE.finditer(text):
        raw, payload = m.group(1), m.group(2)
        pref = cn_prefix(raw)
        if not pref or not payload:
            continue
        parts = payload.split("~")
        if len(parts) < 38:
            continue
        name = parts[1].strip()
        close, prev = _float(parts[3]), _float(parts[4])
        high, low = _float(parts[33]) if len(parts) > 33 else close, _float(parts[34]) if len(parts) > 34 else close
        unit = tencent_volume_unit(pref)
        volume = _int_shares(parts[6]) * unit
        amount = 0.0
        packed = parts[35] if len(parts) > 35 else ""
        bits = packed.split("/")
        if len(bits) >= 3:
            amount = _float(bits[2]) or 0.0
        if amount <= 0:
            wan = _float(parts[37]) if len(parts) > 37 else None
            amount = (wan or 0.0) * 10_000.0
        mcap_yi = _float(parts[45]) if len(parts) > 45 else None
        mcap = mcap_yi * 100_000_000.0 if mcap_yi and mcap_yi > 0 else None
        day = _day_tencent(parts[30] if len(parts) > 30 else "")
        flag = parts[40].strip().upper() if len(parts) > 40 else ""
        suspended = volume <= 0 or not close or close <= 0 or flag in ("D", "S", "C")
        out.append(Quote(pref[2:], name, close or 0.0, prev, high or close or 0.0, low or close or 0.0,
                         volume, amount, mcap, day, suspended))
    return out


def parse_hk(body: bytes) -> list[Quote]:
    text = body.decode("utf-8", "replace")
    out = []
    for m in HK_LINE.finditer(text):
        code = hk_code(m.group(1))
        payload = m.group(2)
        if not code or not payload:
            continue
        parts = payload.split("~")
        if len(parts) < 38:
            continue
        name = parts[1].strip()
        close, prev = _float(parts[3]), _float(parts[4])
        high = _float(parts[33]) if len(parts) > 33 else close
        low = _float(parts[34]) if len(parts) > 34 else close
        volume = _int_shares(parts[6])          # HK field 6 is already shares
        amount = _float(parts[37]) or 0.0       # field 37 is turnover in HKD
        mcap_yi = _float(parts[45]) if len(parts) > 45 else None
        mcap = mcap_yi * 100_000_000.0 if mcap_yi and mcap_yi > 0 else None
        day = _day_hk(parts[30] if len(parts) > 30 else "")
        suspended = volume <= 0 or not close or close <= 0
        out.append(Quote(code, name, close or 0.0, prev, high or close or 0.0, low or close or 0.0,
                         volume, amount, mcap, day, suspended))
    return out


def _chunks(items: list[str], n: int) -> Iterable[list[str]]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _fetch(client: PoliteClient, url: str, headers: dict) -> bytes:
    try:
        return client.get(url, headers=headers)
    except Banned:
        raise
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001 - mapped to SourceError for the caller
        raise SourceError(f"{url.split('?', 1)[0]}: {type(e).__name__} {e}") from e


def _collect(client: PoliteClient, codes: list[str], batch: int, build_url: Callable[[list[str]], str],
             headers: dict, parse: Callable[[bytes], list[Quote]]) -> tuple[list[Quote], list[str]]:
    quotes, errors = [], []
    if not codes:
        return quotes, ["没有可查询的代码"]
    for chunk in _chunks(codes, batch):
        url = build_url(chunk)
        try:
            body = _fetch(client, url, headers)
        except Banned as e:
            errors.append(str(e))
            break
        except SourceError as e:
            errors.append(str(e)[:160])
            continue
        if not body:
            errors.append(f"{url.split('=', 1)[0]}: 空响应")
            continue
        quotes.extend(parse(body))
    return quotes, errors


def cn_quotes(codes: Iterable[str], client: Optional[PoliteClient] = None, *,
              prefer: str = "tencent") -> tuple[list[Quote], str, list[str]]:
    """A-share last quotes. Tencent first (Sina selection feeds already time out in production)."""
    client = client or PoliteClient()
    prefixed = [p for p in (cn_prefix(c) for c in codes) if p]
    order = ("tencent", "sina") if prefer != "sina" else ("sina", "tencent")
    errors: list[str] = []
    for src in order:
        if src == "tencent":
            quotes, err = _collect(client, prefixed, TENCENT_BATCH,
                                   lambda xs: TENCENT_URL + ",".join(xs), TENCENT_HEADERS, parse_tencent)
        else:
            quotes, err = _collect(client, prefixed, SINA_BATCH,
                                   lambda xs: SINA_URL + ",".join(xs), SINA_HEADERS, parse_sina)
        errors.extend(err)
        traded = [q for q in quotes if not q.suspended and q.volume > 0 and q.close > 0]
        if traded:
            return quotes, src, errors
    return [], "", errors


def hk_quotes(codes: Iterable[str], client: Optional[PoliteClient] = None) -> tuple[list[Quote], list[str]]:
    client = client or PoliteClient()
    padded = [c for c in (hk_code(x) for x in codes) if c]
    return _collect(client, padded, HK_BATCH,
                    lambda xs: HK_URL + ",".join("r_hk" + c for c in xs), TENCENT_HEADERS, parse_hk)


def quotes_for_day(quotes: list[Quote], day: date) -> tuple[list[Quote], list[Quote]]:
    """Split into (same-day quotes, others). A quote with no date is kept only when every dated
    quote is ``day``; otherwise undated rows are dropped so a stale print cannot be stored as today."""
    dated = [q for q in quotes if q.day is not None]
    if dated and all(q.day != day for q in dated):
        return [], quotes
    same = [q for q in quotes if q.day is None or q.day == day]
    other = [q for q in quotes if q.day is not None and q.day != day]
    return same, other
