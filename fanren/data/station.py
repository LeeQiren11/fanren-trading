"""行情清洗站的入库端：检查（fanren.data.quality）→ 坏数据进隔离区 → 改写留修订记录 → 合格数据入库并记质量标记。

- 原始数据永远留底：被隔离的 K 线原样存进 bar_quarantine；同一根 K 线数值变了，旧值记进 bar_revisions，不悄悄覆盖。
- 曾经入库、后来确认是尖刺的 K 线（Q 降 X）从行情表移出，并删掉包含它的 4 小时线，下一轮重建。
  重复或乱序的那一份只进隔离区，不动已入库的那一份。
- 被改写的 K 线如果已经被交易决策用过（同一市场在它之后有决策记录），修订行仍标记 used。
  只有改写会影响交易决策或成交时，才在 kv 里留 data_revision 告警，由 fanren.alerts 发出：
  开高低收任一价格变化，或成交量跨越 <=0 的停牌/不成交边界。开高低收不变、成交量仍为正数时
  补上结算成交量或持仓量，只留修订记录，不告警。
- 开仓只认 A：``window_grade`` 给出信号窗口里最差的标记，缺标记按“未清洗”处理。
  仅因“交易时段外”被标成 B 的更早 K 线仍保留原标记，开市后不单独阻断开仓窗口；
  正在判断的最新一根若本身是时段外 B，仍然阻断。无成交、缺数、跳变待确认等其他 B/Q 仍然阻断。
  4 小时线若只是组成小时线里夹了时段外的 B，也只在它不是最新判断根时忽略。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Optional, Sequence

from . import quality as Q

PRICE_FIELDS = ("open", "high", "low", "close")
FIELDS = PRICE_FIELDS + ("volume",)


@dataclass
class IngestResult:
    stored: int = 0
    quarantined: int = 0
    revised: int = 0
    used_revisions: int = 0                         # 已用于决策、且会影响成交或信号的改写
    grades: dict = field(default_factory=dict)      # ts -> grade

    def summary(self) -> str:
        bits = []
        if self.quarantined:
            bits.append(f"隔离 {self.quarantined} 根")
        if self.revised:
            bits.append(f"改写 {self.revised} 根")
        pending = sum(1 for g in self.grades.values() if g == "Q")
        if pending:
            bits.append(f"待确认 {pending} 根")
        return "，".join(bits)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _payload(bar) -> dict:
    return {k: str(getattr(bar, k)) for k in FIELDS} | {"oi": getattr(bar, "oi", None)}


def _volume_halted(volume) -> bool:
    """撮合在 volume <= 0 时拒绝成交。读不出的成交量按这条边界处理。"""
    try:
        return Decimal(str(volume)) <= 0
    except (InvalidOperation, ValueError, TypeError):
        return True


def _material_revision(old, new) -> bool:
    """已用于决策的改写，只有会影响交易时才告警。

    开高低收任一价格变化、整根被移出，或成交量跨越 <=0 的停牌边界，都算会影响交易。
    开高低收不变、成交量仍在同一侧（都 >0 或都 <=0）时，只是结算量或持仓量回填。
    """
    if new is None:
        return True
    if tuple(str(x) for x in old[:4]) != tuple(str(getattr(new, k)) for k in PRICE_FIELDS):
        return True
    return _volume_halted(old[4]) != _volume_halted(getattr(new, "volume", None))


def ingest_intraday(store, market: str, symbol: str, period: str, bars: Sequence, source: str, *,
                    in_session: Optional[Callable[[datetime], bool]] = None,
                    reference: Optional[dict] = None, atr_mult=None, now: Optional[datetime] = None,
                    preserve: bool = False) -> IngestResult:
    """清洗一批小时线并入库。bars 按 ts 升序（行情源每次返回最近一段，可与已入库部分重叠）。

    preserve=True（COMEX 路由）：已经入库的小时线不改价格、不改来源标记，只补质量标记。
    判成坏数据的仍然移出。preserve=False 时，数值变化记入修订并更新行情表。
    """
    res = IngestResult()
    bars = list(bars)
    if not bars:
        return res
    hist = _load_before(store, market, symbol, period, bars[0].ts, 60)
    kwargs = {} if atr_mult is None else {"atr_mult": atr_mult}
    verdicts = Q.inspect_intraday(bars, in_session=in_session, reference=reference, history=hist, **kwargs)
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    keep = []
    with store.tx() as db:
        for b, v in zip(bars, verdicts):
            ts = b.ts.isoformat()
            res.grades[b.ts] = v.grade
            reasons = "；".join(v.reasons)
            old = db.execute("SELECT open,high,low,close,volume FROM ibars WHERE market=? AND symbol=? AND period=? AND ts=?",
                             (market, symbol, period, ts)).fetchone()
            if v.grade == "X":
                cur = db.execute("INSERT OR IGNORE INTO bar_quarantine(market,symbol,period,ts,source,payload,reasons,at)"
                                 " VALUES(?,?,?,?,?,?,?,?)",
                                 (market, symbol, period, ts, source, json.dumps(_payload(b), sort_keys=True), reasons, at))
                res.quarantined += cur.rowcount
                if old is not None and "时间重复或乱序" not in v.reasons:
                    _revise(db, market, symbol, period, ts, old, None, source, at, res)
                    db.execute("DELETE FROM ibars WHERE market=? AND symbol=? AND period=? AND ts=?",
                               (market, symbol, period, ts))
                    if period == "1h":
                        db.execute("DELETE FROM ibars WHERE market=? AND symbol=? AND period='4h' AND ts>=? AND ts<?",
                                   (market, symbol, ts, (b.ts + timedelta(hours=4)).isoformat()))
                        db.execute("DELETE FROM bar_quality WHERE market=? AND symbol=? AND period='4h' AND ts>=? AND ts<?",
                                   (market, symbol, ts, (b.ts + timedelta(hours=4)).isoformat()))
                _grade(db, market, symbol, period, ts, v.grade, reasons, at)
                continue
            if old is not None and preserve:
                _grade(db, market, symbol, period, ts, v.grade, reasons, at)
                continue
            if old is not None and tuple(str(x) for x in old) != tuple(str(getattr(b, k)) for k in FIELDS):
                _revise(db, market, symbol, period, ts, old, b, source, at, res)
            _grade(db, market, symbol, period, ts, v.grade, reasons, at)
            keep.append(b)
    res.stored = store.upsert_ibars(market, keep, period, source, preserve=preserve) if keep else 0
    if res.used_revisions:
        store.put(f"data_revision:{market}", {"at": at, "symbol": symbol, "count": res.used_revisions})
    return res


def _load_before(store, market, symbol, period, first, n):
    from .futures import IBar
    from decimal import Decimal
    from datetime import date
    rows = store.db.execute(
        "SELECT symbol,ts,open,high,low,close,volume,oi,trading_day,n FROM ibars WHERE market=? AND symbol=? AND period=?"
        " AND ts<? ORDER BY ts DESC LIMIT ?", (market, symbol, period, first.isoformat(), n)).fetchall()
    return [IBar(r[0], datetime.fromisoformat(r[1]), Decimal(r[2]), Decimal(r[3]), Decimal(r[4]), Decimal(r[5]),
                 r[6], r[7], date.fromisoformat(r[8]) if r[8] else None, r[9]) for r in reversed(rows)]


def _grade(db, market, symbol, period, ts, grade, reasons, at):
    db.execute("INSERT INTO bar_quality VALUES(?,?,?,?,?,?,?) ON CONFLICT(market,symbol,period,ts) DO UPDATE SET"
               " grade=excluded.grade, reasons=excluded.reasons, checked=excluded.checked",
               (market, symbol, period, ts, grade, reasons, at))


def _revise(db, market, symbol, period, ts, old, new, source, at, res):
    used = db.execute("SELECT 1 FROM decisions WHERE market=? AND ts>=? LIMIT 1", (market, ts)).fetchone() is not None
    db.execute("INSERT INTO bar_revisions(market,symbol,period,ts,old,new,source,at,used) VALUES(?,?,?,?,?,?,?,?,?)",
               (market, symbol, period, ts, json.dumps(dict(zip(FIELDS, (str(x) for x in old)))),
                json.dumps(_payload(new)) if new is not None else "隔离", source, at, int(used)))
    res.revised += 1
    if used and _material_revision(old, new):
        res.used_revisions += 1


def grade_aggregates(store, market: str, symbol: str, built: Sequence, hourly_period: str = "1h",
                     period: str = "4h", now: Optional[datetime] = None) -> None:
    """4 小时线的标记 = 组成它的小时线里最差的一个（缺标记按 Q：未清洗）。"""
    at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    with store.tx() as db:
        prev = None
        for b in built:
            lo = prev.ts if prev is not None else b.ts - timedelta(hours=b.n + 4)
            rows = db.execute("SELECT q.grade FROM ibars i LEFT JOIN bar_quality q ON q.market=i.market AND"
                              " q.symbol=i.symbol AND q.period=i.period AND q.ts=i.ts WHERE i.market=? AND i.symbol=?"
                              " AND i.period=? AND i.ts>? AND i.ts<=?",
                              (market, symbol, hourly_period, lo.isoformat(), b.ts.isoformat())).fetchall()
            g = Q.worst((r[0] or "Q") for r in rows) if rows else "Q"
            _grade(db, market, symbol, period, b.ts.isoformat(), g, "" if g == "A" else "组成的小时线未全部合格", at)
            prev = b


def _reason_list(reasons: Optional[str]) -> list[str]:
    return [part for part in (reasons or "").split("；") if part]


def outside_session_only(grade: Optional[str], reasons: Optional[str]) -> bool:
    """B 级且唯一原因是“交易时段外”。日历标记要留着；只有更早的这种 B 才不挡开仓窗口。"""
    return (grade or "Q") == "B" and _reason_list(reasons) == ["交易时段外"]


def _aggregate_outside_session_only(store, market: str, symbol: str, ts: str, n: int) -> bool:
    """4 小时线被标 B，只是因为组成它的小时线里有“仅交易时段外”的 B。"""
    prev = store.db.execute(
        "SELECT ts FROM ibars WHERE market=? AND symbol=? AND period='4h' AND ts<? ORDER BY ts DESC LIMIT 1",
        (market, symbol, ts)).fetchone()
    if prev:
        lo = prev[0]
    else:
        lo = (datetime.fromisoformat(ts) - timedelta(hours=int(n or 1) + 4)).isoformat()
    rows = store.db.execute(
        "SELECT q.grade, q.reasons FROM ibars i LEFT JOIN bar_quality q ON q.market=i.market AND"
        " q.symbol=i.symbol AND q.period=i.period AND q.ts=i.ts WHERE i.market=? AND i.symbol=?"
        " AND i.period='1h' AND i.ts>? AND i.ts<=?",
        (market, symbol, lo, ts)).fetchall()
    if not rows:
        return False
    saw_outside = False
    for grade, reasons in rows:
        grade = grade or "Q"
        if grade == "A":
            continue
        if outside_session_only(grade, reasons):
            saw_outside = True
            continue
        return False
    return saw_outside


def window_grade(store, market: str, symbol: str, period: str, end: datetime, n: int) -> tuple[str, str]:
    """信号窗口（截至 end 的最近 n 根）里最差的标记和原因。缺标记按 Q（未清洗）。

    入库标记不改写。判断开仓窗口时，仅因“交易时段外”被标成 B、且早于当前最新判断根的
    小时线忽略不计；4 小时线若组成小时线除此之外全部合格，同样只忽略更早的那一根。
    最新判断根自己若是时段外 B，仍然阻断，避免在休市 K 线上开仓。无成交、备用源不一致、
    未清洗、跳变待确认等仍然按原等级阻断。
    """
    rows = store.db.execute(
        "SELECT i.ts, q.grade, q.reasons, i.n FROM ibars i LEFT JOIN bar_quality q ON q.market=i.market AND q.symbol=i.symbol"
        " AND q.period=i.period AND q.ts=i.ts WHERE i.market=? AND i.symbol=? AND i.period=? AND i.ts<=?"
        " ORDER BY i.ts DESC LIMIT ?", (market, symbol, period, end.isoformat(), int(n))).fetchall()
    if not rows:
        return "Q", "没有已清洗的 K 线"
    newest = rows[0][0]
    g, why = "A", ""
    for ts, grade, reasons, bar_n in rows:
        grade = grade or "Q"
        earlier = ts != newest
        if earlier and outside_session_only(grade, reasons):
            continue
        if earlier and period != "1h" and grade != "A" and _aggregate_outside_session_only(
                store, market, symbol, ts, bar_n):
            continue
        if Q.RANK[grade] > Q.RANK[g]:
            g, why = grade, f"{ts} {reasons or '未经清洗'}"
    return g, why
