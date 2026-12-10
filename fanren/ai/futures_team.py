"""AI review of paper-account proposals on the futures desk (handbook: team configuration).

The rules decide WHAT to trade; the investment manager AI only decides whether to let a proposal
through and at full or half size. It cannot add trades, move stops, or size up. One call per
proposal, with the researcher's case and the opposing case (反方意见) written in the same answer:
- missing or empty bear case, or no invalidation (反证条件) -> half size;
- every approval opens a row in the thesis ledger (fanren/ai/thesis.py), which only records;
- AI not configured -> rules only, full size, noted;
- AI configured but the call fails or the budget is used up -> rules only at half size, noted.
Every answer is kept in the decision log, so the veto value can be measured later (被否决的后来怎样).
"""
from __future__ import annotations

from typing import Callable

from ..rules import indicators as ind
from ..store import Store
from . import thesis as ledger
from .client import AIClient, AIError

SYSTEM = """你是凡人修仙交易系统期货团队的投资经理。规则系统已经根据通过检验的招式提出一笔模拟盘交易。
你只能做两件事：放行或否决；放行时可选全仓(1)或半仓(0.5)。你不能改止损、不能加仓、不能提出新交易。
先替研究员写看多/看空的理由，再写最有力的反方意见，再写"反证条件"：出现什么价格或事件就说明这笔判断错了
（尽量给一个具体价格 invalid_price，做多时应在止损之上、做空时在止损之下，没有就填 null），以及多少小时内应该见效。
然后决定。只回答一个 JSON 对象：
{"approve": true/false, "size": 1 或 0.5, "thesis": "一两句理由", "bear_case": "一两句反方意见",
 "invalidation": "一句反证条件", "invalid_price": 数字或 null, "horizon_h": 小时数, "confidence": 0到1}"""

FAMILY = {"trend": "趋势研究员", "range": "区间研究员", "rotation": "轮动研究员"}


def _context(store: Store, market: str, series: str, period: str) -> str:
    bars = store.load_ibars(market, series, period, limit=120)
    if len(bars) < 30:
        return "行情不足"
    c = [b.close for b in bars]
    h, l = [b.high for b in bars], [b.low for b in bars]
    a = ind.atr(h, l, c, 14)[-1]
    r = ind.rsi(c, 14)[-1]
    ax = ind.adx(h, l, c, 14)[-1]
    chg = float(c[-1] / c[-21] - 1) if len(c) > 21 else 0.0
    closes = ", ".join(str(x) for x in c[-12:])
    return (f"最近 12 根收盘：{closes}；20 根涨跌 {chg:+.2%}；ATR14 {a:.3f}；RSI14 {r:.1f}；ADX14 {ax:.1f}"
            if None not in (a, r, ax) else f"最近 12 根收盘：{closes}")


def make_reviewer(store: Store, market: str, client: AIClient | None = None,
                  family_of: Callable[[str], str] | None = None, policy="optional"):
    if policy not in ("rules", "optional", "required"):
        raise ValueError("未知投资经理复核模式")
    client = client or AIClient(store)

    def review(p: dict) -> tuple[bool, str, float]:
        if policy == "rules":
            return True, "已选择规则模式", 1.0
        if not client.configured:
            if policy == "required":
                return False, "必需的投资经理未配置", 0.0
            return True, "AI 未配置，按规则放行", 1.0
        setup, period = p["setup"].split("@")
        product = "".join(ch for ch in p["symbol"] if ch.isalpha())
        fam = family_of(setup) if family_of else "trend"
        recent = store.db.execute("SELECT setup, symbol, action, reason FROM decisions WHERE market=? "
                                  "ORDER BY id DESC LIMIT 6", (market,)).fetchall()
        user = (f"市场：{market}；团队：{p['team']}；研究员：{FAMILY.get(fam, fam)}；招式：{p['setup']}\n"
                f"合约：{p['symbol']}；方向：{'做多' if p['side'] == 1 else '做空'}；信号收盘价：{p['close']}；止损：{p['stop']}\n"
                f"行情（{period}）：{_context(store, market, product + '.c', period)}\n"
                f"最近决策：{'；'.join(f'{a} {b} {c} {d}' for a, b, c, d in recent) or '无'}")
        try:
            ans = client.chat_json(SYSTEM, user, market, "pm")
        except AIError as e:
            if policy == "required":
                return False, f"必需的投资经理无有效回执（{e}）", 0.0
            return True, f"AI 不可用（{e}），按规则半仓", 0.5
        if type(ans.get("approve")) is not bool:
            return False, "AI 决定格式无效，暂停本提案", 0.0
        approve = ans["approve"]
        if approve and (type(ans.get("size")) not in (int, float) or ans["size"] not in (0.5, 1)):
            return False, "AI 仓位比例越界，暂停本提案", 0.0
        size = 0.5 if str(ans.get("size")) in ("0.5", ".5") else 1.0
        bear = str(ans.get("bear_case") or "").strip()
        inval = str(ans.get("invalidation") or "").strip()
        if not bear or not inval:
            size = 0.5
        claim = str(ans.get("thesis", "")).strip()
        note = (f"论点：{claim[:120]}｜反方：{bear[:120] or '未写，减半'}｜反证：{inval[:80] or '未写，减半'}"
                f"｜信心 {ans.get('confidence', '?')}")
        if approve:
            try:
                horizon = float(ans.get("horizon_h") or (48 if period == "1h" else 168))
            except (TypeError, ValueError):
                horizon = 48.0
            ledger.open_thesis(store, market, p["symbol"], int(p["side"]), p["setup"], claim, bear, inval,
                               ans.get("invalid_price"), min(horizon, 24 * 30))
        return approve, note, size
    return review
