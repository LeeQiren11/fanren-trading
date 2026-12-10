"""Daily equity shadow accounts. Each registered instrument has an isolated ledger.

Daily raw bars are evaluated after close. Only the prior close can queue an
entry for today's open. Missing data or incomplete reference data is observation only.
"""
from datetime import datetime, timezone
from decimal import Decimal

from ..core.ledger import Account
from ..core.matcher import Bar, Fill, Order, match_bar
from ..core.risk import DayState, RiskLimits, check_order
from ..markets.base import Fees, Instrument
from ..rules.setups import trend_ma


def _account(store, plugin, inst, tag, capital, day):
    account = Account(plugin, capital)
    prior = None
    for text, symbol, side, qty, px, fees, _ in store.load_fills(plugin.market_id, "shadow", tag):
        traded = datetime.fromisoformat(text).astimezone(plugin.tz).date()
        if symbol != inst.symbol or traded > day:
            raise ValueError("影子账本与标的或交易日不符")
        if prior and prior < traded:
            account.end_of_day(prior, {})
        account.apply(Fill(inst, side, qty, Decimal(px), Fees(commission=Decimal(fees))))
        prior = traded
    if prior and prior < day:
        account.end_of_day(prior, {})
    return account


def run_day(store, plugin, day):
    mid = plugin.market_id
    universe = store.get(f"equity_universe:{mid}", [])
    if not universe or day.year not in plugin.holiday_years():
        return "仅观察：缺标的资料或交易日历"
    for spec in universe:
        symbol = spec["symbol"]
        capital = Decimal(spec["capital"])
        if (not spec.get("source") or not spec.get("sector") or spec.get("currency") != plugin.currency
                or type(spec.get("lot_size")) is not int or spec["lot_size"] < 1 or capital <= 0):
            raise ValueError("标的、币种或账户资料不完整")
        inst = Instrument(symbol, mid, board=spec["board"], lot_size=spec["lot_size"],
                          currency=plugin.currency, sector=spec["sector"])
        tag = "trend_ma:" + symbol
        key = f"equity_shadow:{mid}:{symbol}"
        bars = store.load_bars(mid, symbol, end=day)
        if len(bars) < 2 or bars[-1].day != day or any(b.estimated for b in bars):
            continue
        current, prev = bars[-1], bars[-2]
        if prev.day != plugin.prev_trading_day(day):
            continue
        sessions = plugin.sessions_for(inst)
        opened = datetime.combine(day, sessions[0].start, plugin.tz).astimezone(timezone.utc)
        closed = datetime.combine(day, sessions[-1].end, plugin.tz).astimezone(timezone.utc)
        market_bar = Bar(current.open, current.high, current.low, current.close, prev.close, current.volume)
        with store.tx():
            state = store.get(key, {})
            if state.get("day", "") >= day.isoformat():
                continue
            acct = _account(store, plugin, inst, tag, capital, day)
            pending = state.pop("order", None)
            if pending:
                buy = pending["side"] == "buy"
                qty = pending["qty"] if buy else acct.sellable(inst)
                order = Order(inst, pending["side"], qty, limit=Decimal(pending["limit"]) if buy else None,
                              reduce_only=not buy)
                allow = check_order(RiskLimits.load(), DayState(), acct, order, current.open, {})
                if allow.ok and qty <= current.volume and (not buy or pending["day"] == prev.day.isoformat()):
                    fill = match_bar(plugin, order, market_bar, acct.sellable(inst))
                    if isinstance(fill, Fill):
                        acct.apply(fill)
                        store.record_fill(mid, fill, "shadow", tag, opened, pending["decision"])
                        state["decision"] = pending["decision"]
                        state["stop"] = pending.get("stop")
                if not buy and acct.position(inst).qty:
                    state["order"] = pending
            signals = trend_ma(bars)
            pos = acct.position(inst)
            if pos.qty:
                triggered = state.get("stop") and current.low <= Decimal(state["stop"])
                if triggered or signals.exits[-1]:
                    state["order"] = dict(side="sell", decision=state["decision"], day=day.isoformat())
            elif signals.entries[-1] and current.volume > 0:
                qty = plugin.round_qty(inst, int(capital * Decimal("0.05") / current.close), "buy")
                if qty:
                    decision = store.log_decision(closed, mid, "股票研究", "trend_ma", symbol, 1,
                                                  "进场信号", "shadow", "日线收盘上穿均线")
                    state["order"] = dict(side="buy", qty=qty, limit=str(current.close), decision=decision,
                                          stop=str(signals.entries[-1].stop), day=day.isoformat())
            state.update(day=day.isoformat(), net=pos.qty, protected_qty=pos.qty if state.get("stop") else 0,
                         cash=str(acct.cash), equity=str(acct.equity({symbol: current.close})))
            store.put(key, state)
    return "完成股票影子账户日终处理"
