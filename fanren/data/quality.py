"""行情清洗站：每根 K 线入库前先检查、打质量标记，坏数据进隔离区，不覆盖、不插值。

质量标记（只有 A 能触发开仓；平仓和止损任何时候都放行，风险只降不升）：

- A 可交易：全部检查通过。
- B 只研究：疑似无成交或停牌、与备用源对不上、来自降级源、落在交易时段外。可研究、可平仓。
  无成交、备用源对不上、降级源不能开仓；仅“交易时段外”的 B 保留标记。开市后，更早的这种 B
  不单独阻断开仓窗口；若正在判断的最新一根就是时段外 B，仍然不能开仓。
- Q 待确认：价格跳变，等下一根 K 线确认。确认站住升 A，回到原位降 X。
- X 坏数据：时间重复或乱序、价格不合理、高低价包不住开收、尖刺。不入行情表，进隔离区。

时段外的 K 线记 B 而不是 X：它可能是日历没跟上的真实成交，删掉会让止损和平仓看不到价格。

本模块只做纯计算（不读写数据库），入库和隔离见 ``fanren.data.station``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Iterable, Optional, Sequence

RANK = {"A": 0, "B": 1, "Q": 2, "X": 3}


def worst(grades: Iterable[str]) -> str:
    """最差的标记；没有标记时按 A。"""
    out = "A"
    for g in grades:
        if RANK[g] > RANK[out]:
            out = g
    return out


@dataclass
class Verdict:
    key: object                      # 小时线为 ts（UTC 结束时间），日线为 day
    grade: str = "A"
    reasons: list[str] = field(default_factory=list)

    def flag(self, grade: str, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)
        if RANK[grade] > RANK[self.grade]:
            self.grade = grade


def _finite_positive(x) -> bool:
    try:
        v = Decimal(str(x))
    except Exception:
        return False
    return v.is_finite() and v > 0


def _basic(bar, v: Verdict) -> bool:
    """格式和价格自洽。返回 False 表示这根已是坏数据，后面的检查不用再做。"""
    prices = (bar.open, bar.high, bar.low, bar.close)
    if not all(_finite_positive(p) for p in prices):
        v.flag("X", "价格不是有限正数")
        return False
    try:
        vol = int(bar.volume)
    except (TypeError, ValueError):
        vol = -1
    if vol < 0:
        v.flag("X", "成交量无效")
        return False
    if not (bar.low <= min(bar.open, bar.close) and bar.high >= max(bar.open, bar.close)):
        v.flag("X", "高低价包不住开盘收盘")
        return False
    return True


def _true_range(bar, prev_close) -> Decimal:
    if prev_close is None:
        return bar.high - bar.low
    return max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close))


def _flat_no_trade(bar) -> bool:
    return int(bar.volume) == 0 and bar.open == bar.high == bar.low == bar.close


def inspect_intraday(bars: Sequence, *, in_session: Optional[Callable[[datetime], bool]] = None,
                     reference: Optional[dict] = None, ref_tol: Decimal = Decimal("0.002"),
                     atr_n: int = 14, atr_mult: Decimal = Decimal("6"),
                     history: Sequence = ()) -> list[Verdict]:
    """检查一串小时线（按 ts 升序），每根返回一个 Verdict。

    in_session(bar_end) -> 这根 K 线所在的小时是否在交易时段内；None 时不查日历。
    reference: {ts: 备用源收盘价}，有则逐根核对，差距超过 ref_tol 记 B。
    history: 已入库、早于本批的 K 线（按 ts 升序），只用来算 ATR 和跳变基准。
    跳变：收盘相对上一根收盘的变动超过 atr_mult 倍 ATR（前 atr_n 根）记 Q；
    下一根仍站在跳变方向一半以上为确认（A），否则为尖刺（X）。最新一根跳变时保持 Q。
    """
    out: list[Verdict] = []
    last_ts = history[-1].ts if history else None
    good: list = list(history)              # 通过检查的序列，用于 ATR 和上一根收盘
    for b in bars:
        v = Verdict(b.ts)
        out.append(v)
        if last_ts is not None and b.ts <= last_ts:
            v.flag("X", "时间重复或乱序")
            continue
        last_ts = b.ts
        if not _basic(b, v):
            continue
        if in_session is not None and not in_session(b.ts):
            v.flag("B", "交易时段外")
        if _flat_no_trade(b):
            v.flag("B", "无成交（停牌或无报价）")
        if reference is not None:
            ref = reference.get(b.ts)
            if ref is None:
                v.flag("B", "备用源缺这根")
            elif _finite_positive(ref) and abs(b.close / Decimal(str(ref)) - 1) > ref_tol:
                v.flag("B", "主备两源收盘价不一致")
        prior = good
        if len(prior) > atr_n:
            window = prior[-(atr_n + 1):]
            trs = [_true_range(window[i], window[i - 1].close) for i in range(1, len(window))]
            atr = sum(trs) / len(trs)
            move = b.close - prior[-1].close
            if atr > 0 and abs(move) > atr_mult * atr:
                v.flag("Q", "价格跳变待确认")
        good.append(b)
    _confirm_jumps(bars, out, history)
    return out


def _confirm_jumps(bars: Sequence, verdicts: list[Verdict], history: Sequence) -> None:
    """用下一根 K 线确认 Q：站住一半以上升 A（保留原因说明），回到原位降 X。"""
    seq = [(b, v) for b, v in zip(bars, verdicts) if v.grade != "X"]
    for i, (b, v) in enumerate(seq):
        if "价格跳变待确认" not in v.reasons or v.grade != "Q":
            continue
        prev = seq[i - 1][0] if i > 0 else (history[-1] if history else None)
        if prev is None or i + 1 >= len(seq):
            continue                          # 最新一根：等下一轮
        nxt = seq[i + 1][0]
        jump = b.close - prev.close
        held = nxt.close - prev.close
        v.reasons.remove("价格跳变待确认")
        if jump != 0 and held * jump > 0 and abs(held) >= abs(jump) / 2:
            v.reasons.append("跳变已由下一根确认")
            v.grade = worst(["A"] + [_reason_grade(r) for r in v.reasons])
        else:
            v.flag("X", "尖刺：下一根回到原位")


_REASON_GRADE = {
    "无成交（停牌或无报价）": "B", "备用源缺这根": "B", "交易时段外": "B", "主备两源收盘价不一致": "B",
    "跳变已由下一根确认": "A", "价格跳变待确认": "Q",
}


def _reason_grade(reason: str) -> str:
    return _REASON_GRADE.get(reason, "X")


# ---- 日线（股票） -------------------------------------------------------------------------------

def inspect_daily(bars: Sequence, *, is_trading_day: Optional[Callable[[date], bool]] = None,
                  limits: Optional[Callable[[Decimal], Optional[tuple]]] = None,
                  estimated: bool = False, history: Sequence = ()) -> list[Verdict]:
    """检查一串日线（按 day 升序）。

    is_trading_day(day)：休市日出现的 K 线记 X。
    limits(prev_close) -> (跌停价, 涨停价) 或 None：收盘越过涨跌停价记 X（除权日由调用方排除）；
    收在涨停或跌停且一字板（四价相同）记原因“涨停封板”/“跌停封板”，等级不变，回测据此不成交。
    estimated：来自降级源，整批记 B。
    """
    out: list[Verdict] = []
    seen: set = set()
    prev = history[-1] if history else None
    for b in bars:
        v = Verdict(b.day)
        out.append(v)
        if b.day in seen or (prev is not None and b.day <= prev.day):
            v.flag("X", "日期重复或乱序")
            continue
        seen.add(b.day)
        if not _basic(b, v):
            continue
        if is_trading_day is not None and not is_trading_day(b.day):
            v.flag("X", "休市日出现 K 线")
            continue
        if estimated:
            v.flag("B", "来自降级源")
        if _flat_no_trade(b):
            v.flag("B", "无成交（停牌）")
        if prev is not None and limits is not None:
            band = limits(prev.close)
            if band is not None:
                lo, hi = band
                tick_slack = Decimal("0.011")    # 允许分位舍入
                if b.close > hi + tick_slack or b.close < lo - tick_slack:
                    v.flag("X", "收盘越过涨跌停价")
                elif b.open == b.high == b.low == b.close and int(b.volume) > 0:
                    if b.close >= hi:
                        v.reasons.append("涨停封板")
                    elif b.close <= lo:
                        v.reasons.append("跌停封板")
        if v.grade != "X":
            prev = b                          # 坏数据不当下一根的涨跌停基准
    return out
