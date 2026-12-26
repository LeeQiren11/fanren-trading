"""同花顺金融数据（Hithink Financial-API）研究数据适配器：只做研究，绝不进交易信号。

来源：https://github.com/Hithink-Tech-Org/Financial-API（客户端代码与接口文档为 MIT 许可，2026-12-13 核对）。
本文件按其公开 REST 契约用标准库重写，没有复制它的代码。数据本身由同花顺提供，需要操作者自己的账号和
API Key；价格、调用额度和能否用于对外销售的产品，仓库里没有写，启用前必须由操作者在官网确认。

接口契约要点（docs/api/README.md）：
- Base URL https://fuyao.aicubes.cn，只有 GET，请求头 ``X-api-key``；
- 响应信封 ``{code, message, request_id, data}``，HTTP 200 且 ``code == 0`` 才算成功；
- 1xxx / 2xxx 是调用方错误，不重试；4001 限流与 5xxx 有界退避重试（最多 3 次）；
- 3002 数据尚未准备：记下 request_id 稍后再查，绝不补零或造数据；
- ``null`` 表示未披露，不能当 0。

接入方式：
- 作为 ``research.sources`` 的一个来源，名字 ``ths_finance``。默认关闭：research.toml 里没有
  ``[sources.ths_finance] enabled = true`` 就什么都不做；
- API Key 只从环境变量读（默认 ``HITHINK_FINANCE_API_KEY``），不写进任何配置文件或仓库；
- A 股日线写进 ``research_bars``（provider=ths_finance），每次调用写一行 ``research_sources``，
  记下 request_id，报告里每个数字都能查回来源；
- 涨停强度统计（封板率、连板家数、晋级率）写进 ``research_kv``，给 A 股情绪周期做旁证；投研任务开盘前跑，
  查的是上一个交易日（本系统交易日历），不是当天；
- 交易日历只用来和本系统的深交所日历对账，发现不一致只报告，不改本系统日历。

行情清洗站（PR #17）合并后，这里落库的日线要先过清洗站的检查和分级，再给研究使用。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from ..data.cn_symbols import get_prefix, norm_ticker
from ..data.http import UA
from . import sources

BASE = "https://fuyao.aicubes.cn"
KEY_ENV = "HITHINK_FINANCE_API_KEY"
PROVIDER = "ths_finance"
LICENCE = "同花顺金融数据：客户端 MIT；数据需账号与 API Key，价格与商用条款待操作者确认"
SHANGHAI = timezone(timedelta(hours=8))

RETRY_CODES = {4001, 5001, 5002, 5003}
CALLER_CODES = range(1000, 3000)          # 1xxx 参数错误，2xxx 认证 / 权限


class ThsError(RuntimeError):
    """接口明确失败。message 带 code 与 request_id，不带密钥。"""

    def __init__(self, code: int, message: str, request_id: str = ""):
        super().__init__(f"code={code} {message} request_id={request_id}")
        self.code, self.request_id = code, request_id


class NotReady(ThsError):
    """3002：数据尚未准备。稍后再查，不能补零。"""


class NoKey(RuntimeError):
    pass


@dataclass
class Reply:
    data: object
    request_id: str


@dataclass
class Client:
    api_key: str
    base: str = BASE
    retries: int = 3
    backoff: float = 1.5
    min_interval: float = 0.5
    timeout: float = 20.0
    opener: object = None                       # 测试注入：带 .open(request, timeout) 的对象
    sleep: Callable[[float], None] = time.sleep
    _last: float = field(default=0.0)

    @classmethod
    def from_env(cls, env: str = KEY_ENV, **kw) -> "Client":
        key = (os.environ.get(env) or "").strip()
        if not key:
            raise NoKey(f"没有设置环境变量 {env}")
        return cls(api_key=key, **kw)

    def _wait(self) -> None:
        gap = time.monotonic() - self._last
        if gap < self.min_interval:
            self.sleep(self.min_interval - gap)
        self._last = time.monotonic()

    def get(self, path: str, params: Optional[dict] = None) -> Reply:
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(url, headers={"User-Agent": UA, "X-api-key": self.api_key,
                                                   "Accept": "application/json"})
        opener = self.opener or urllib.request.build_opener()
        last: Exception | None = None
        for attempt in range(self.retries + 1):
            self._wait()
            try:
                with opener.open(req, timeout=self.timeout) as r:
                    body = json.loads(r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise ThsError(e.code, f"HTTP {e.code}") from e
                last = e
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                last = e
            else:
                if not isinstance(body, dict) or "code" not in body:
                    raise ThsError(-1, "响应不是约定的信封")
                code, rid = int(body.get("code")), str(body.get("request_id") or "")
                if code == 0:
                    return Reply(body.get("data"), rid)
                msg = str(body.get("message") or "")[:120]
                if code == 3002:
                    raise NotReady(code, msg, rid)
                if code in CALLER_CODES or code not in RETRY_CODES:
                    raise ThsError(code, msg, rid)
                last = ThsError(code, msg, rid)
            if attempt < self.retries:
                self.sleep(self.backoff * (2 ** attempt))
        if isinstance(last, ThsError):
            raise last
        raise ThsError(-1, f"重试 {self.retries + 1} 次仍失败：{type(last).__name__}")


# ------------------------------------------------------------------------------------------- helpers
def thscode(symbol: str) -> str:
    """'600519' -> '600519.SH'。不猜：解析不了就抛错（接口文档要求不要猜交易所后缀）。"""
    digits = norm_ticker(symbol)
    return f"{digits}.{get_prefix(symbol).upper()}"


def _ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=SHANGHAI).timestamp() * 1000)


def _day_of_ms(ms) -> Optional[date]:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, SHANGHAI).date()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _client(cfg: dict, client: Optional[Client]) -> Client:
    return client or Client.from_env(cfg.get("key_env") or KEY_ENV)


# ------------------------------------------------------------------------------------------- adapters
def ths_cn_daily(store, market, symbol, cfg, today, client: Optional[Client] = None) -> int:
    """A 股日线（不复权，和交易系统一样用原始价），约 200 个自然日。"""
    if market != "cn_a":
        return 0
    sources.ensure(store)
    c = _client(cfg, client)
    code = thscode(symbol)
    start = today - timedelta(days=int(cfg.get("days", 200)))
    params = {"thscode": code, "interval": "1d", "start": _ms(start), "end": _ms(today) + 86_399_999,
              "adjust": cfg.get("adjust", "none")}
    call = f"GET /api/a-share/prices/historical {code} {start}..{today} adjust={params['adjust']}"
    try:
        rep = c.get("/api/a-share/prices/historical", params)
    except NotReady as e:
        sources.record(store, PROVIDER, cfg.get("licence", LICENCE), market, symbol, "daily", call, False,
                       detail=f"数据尚未准备 request_id={e.request_id}")
        return 0
    items = (rep.data or {}).get("item") or [] if isinstance(rep.data, dict) else []
    rows = []
    for it in items:
        d = _day_of_ms(it.get("date_ms"))
        vals = [it.get(k) for k in ("open_price", "high_price", "low_price", "close_price")]
        if d is None or any(v is None for v in vals) or d > today:
            continue                                   # null = 未披露，不补零
        rows.append((d, *vals, it.get("volume") or 0))   # 已是股（和腾讯日线核对过），不换算；见 sources.py
    n = sources._save_daily(store, market, symbol, rows, PROVIDER)
    sources.record(store, PROVIDER, cfg.get("licence", LICENCE), market, symbol, "daily", call, n > 0, n,
                   detail=f"request_id={rep.request_id} 返回 {len(items)} 根，入库 {n} 根")
    return n


def limit_up_stats(store, day: date, cfg: dict, client: Optional[Client] = None) -> Optional[dict]:
    """涨停强度与晋级统计 -> research_kv['ths:limit_up:<交易日>']。核对返回的交易日，不一致不入库。"""
    c = _client(cfg, client)
    call = f"GET /api/a-share/special-data/limit-up-statistics date={day}"
    try:
        rep = c.get("/api/a-share/special-data/limit-up-statistics", {"date": day.isoformat()})
    except NotReady as e:
        sources.record(store, PROVIDER, cfg.get("licence", LICENCE), "cn_a", "_market", "limit_up", call, False,
                       detail=f"数据尚未准备 request_id={e.request_id}")
        return None
    d = rep.data if isinstance(rep.data, dict) else {}
    if str(d.get("trade_date") or "") != day.isoformat():
        sources.record(store, PROVIDER, cfg.get("licence", LICENCE), "cn_a", "_market", "limit_up", call, False,
                       detail=f"返回交易日 {d.get('trade_date')} 与请求不一致 request_id={rep.request_id}")
        return None
    out = {"trade_date": d["trade_date"], "seal_rate": d.get("seal_rate"),
           "limit_up": d.get("limit_up_stock_count"), "opened": d.get("open_stock_count"),
           "touched": d.get("touched_limit_up_stock_count"),
           "promotion": {b.get("board_level"): b.get("promotion_rate") for b in d.get("page_boards") or []},
           "max_board": max([b.get("board_num") or 0 for b in d.get("exact_boards") or []], default=None)}
    sid = sources.record(store, PROVIDER, cfg.get("licence", LICENCE), "cn_a", "_market", "limit_up", call, True, 1,
                         detail=f"request_id={rep.request_id}")
    out["source_id"] = sid
    sources.kv_put(store, f"ths:limit_up:{day.isoformat()}", out)
    return out


def trading_days(store, cfg: dict, client: Optional[Client] = None) -> list[date]:
    """近一年 A 股交易日（接口固定窗口），存 research_kv['ths:trading_days']。"""
    c = _client(cfg, client)
    rep = c.get("/api/a-share/calendar/trading-days")
    items = (rep.data or {}).get("item") or [] if isinstance(rep.data, dict) else []
    days = sorted({datetime.strptime(str(it["date"]), "%Y%m%d").date() for it in items if it.get("date")})
    sid = sources.record(store, PROVIDER, cfg.get("licence", LICENCE), "cn_a", "_market", "calendar",
                         "GET /api/a-share/calendar/trading-days", bool(days), len(days),
                         detail=f"request_id={rep.request_id}")
    sources.kv_put(store, "ths:trading_days", {"days": [d.isoformat() for d in days], "source_id": sid})
    return days


def calendar_diff(ths_days: list[date], local: dict[date, bool]) -> dict:
    """同花顺交易日 vs 本系统深交所日历（date -> 是否交易日），只比两边都覆盖的日子。只报告，不改日历。"""
    if not ths_days:
        return {"checked": 0, "only_ths": [], "only_local": []}
    lo, hi = min(ths_days), max(ths_days)
    window = {d: v for d, v in local.items() if lo <= d <= hi}
    ths = set(ths_days)
    only_ths = sorted(d for d in ths if d in window and not window[d])
    only_local = sorted(d for d, v in window.items() if v and d not in ths)
    return {"checked": len(window), "only_ths": [d.isoformat() for d in only_ths],
            "only_local": [d.isoformat() for d in only_local]}


def _cn_calendar(store, today: date):
    """本系统的 A 股交易日历：config/markets/cn_a.toml 的休市日，加上库里存的官方日历（holidays:cn_a:<年>）。"""
    from ..markets import load_market
    cal = load_market("cn_a")
    for y in (today.year - 1, today.year):
        days = store.get(f"holidays:cn_a:{y}")
        if days is not None:
            cal.apply_calendar(y, [date.fromisoformat(x) for x in days])
    return cal


def last_session(store, today: date, calendar=None) -> date:
    """涨停统计要查的交易日。投研任务在北京时间 06:30 开盘前跑，当天的涨停数据还没有，
    所以取 today 之前最近的一个 A 股交易日（周一查上周五，节后第一天查节前最后一天）。"""
    cal = calendar or _cn_calendar(store, today)
    return cal.prev_trading_day(today)


def run_market(store, cfg: dict, today: date, client: Optional[Client] = None, calendar=None) -> list[str]:
    """市场级数据（不按标的）：涨停强度、交易日历。sources.refresh 只管按标的的日线，这里补市场级。"""
    if not cfg.get("enabled"):
        return []
    out = []
    try:
        c = _client(cfg, client)
    except NoKey as e:
        return [f"{PROVIDER}: {e}，跳过"]
    try:
        session = last_session(store, today, calendar)
    except Exception as e:  # noqa: BLE001  日历出问题只跳过涨停统计，不回退成查当天
        session = None
        out.append(f"{PROVIDER} limit_up: 交易日历不可用 {type(e).__name__}，跳过")
    jobs = [("calendar", lambda: trading_days(store, cfg, c))]
    if session is not None:
        jobs.insert(0, ("limit_up", lambda: limit_up_stats(store, session, cfg, c)))
    for name, fn in jobs:
        try:
            r = fn()
            out.append(f"{PROVIDER} {name}: {'ok' if r else '无数据'}")
        except Exception as e:  # noqa: BLE001  研究来源失败只记录，不打断研究
            sources.record(store, PROVIDER, cfg.get("licence", LICENCE), "cn_a", "_market", name, name, False,
                           detail=type(e).__name__ + (f" code={e.code}" if isinstance(e, ThsError) else ""))
            out.append(f"{PROVIDER} {name}: 失败 {type(e).__name__}")
    return out
