"""Daily equity shadow accounts. Each registered instrument has an isolated ledger.

Daily raw bars are evaluated after close. Only the prior close can queue an
entry for today's open. Missing data or incomplete reference data is observation only.
"""
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

from ..core.ledger import Account
from ..core.matcher import Bar, Fill, Order, match_bar
from ..core.risk import DayState, RiskLimits, check_order
from ..markets.base import Fees, Instrument
from ..rules.setups import trend_ma


def _account(store, plugin, inst, tag, capital, day):
    account = Account(plugin, capital)
    prior = None
    unsettled = Decimal(0)
    actions = iter(_actions(store, plugin, inst, day))
    action = next(actions, None)
    def apply_actions(through):
        nonlocal action
        while action and action["day"] <= through.isoformat():
            pos = account.position(inst)
            if action["kind"] == "cash":
                account.cash += pos.qty * action["value"]
            else:
                shares = pos.qty * action["value"]
                locked = pos.locked * action["value"]
                if shares != int(shares) or locked != int(locked):
                    raise ValueError("须先核实零碎股或现金补偿")
                pos.qty, pos.locked = int(shares), int(locked)
                pos.avg_price /= action["value"]
            action = next(actions, None)
    for text, symbol, side, qty, px, fees, _ in store.load_fills(plugin.market_id, "shadow", tag):
        traded = datetime.fromisoformat(text).astimezone(plugin.tz).date()
        if symbol != inst.symbol or traded > day:
            raise ValueError("影子账本与标的或交易日不符")
        if prior and prior < traded:
            account.end_of_day(prior, {})
        apply_actions(traded)
        if side == "sell" and plugin.settlement_day(traded) > day:
            unsettled += qty * Decimal(px) - Decimal(fees)
        account.apply(Fill(inst, side, qty, Decimal(px), Fees(commission=Decimal(fees))))
        prior = traded
    if prior and prior < day:
        account.end_of_day(prior, {})
    apply_actions(day)
    return account, unsettled


def _actions(store, plugin, inst, day):
    actions = []
    seen = set()
    for row in store.get(f"actions:{plugin.market_id}:{inst.symbol}", []):
        if date.fromisoformat(row["day"]) > day:
            continue
        if not row.get("source") or row["id"] in seen or row["kind"] not in ("split", "cash"):
            raise ValueError("缺失或重复的公司行动")
        value = Decimal(row["value"])
        if not value.is_finite() or value <= 0:
            raise ValueError("无效公司行动金额或比例")
        seen.add(row["id"])
        actions.append(dict(row, value=value))
    return sorted(actions, key=lambda a: (a["day"], a["id"]))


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
        sessions = plugin.sessions_on(day, inst)
        opened = datetime.combine(day, sessions[0].start, plugin.tz).astimezone(timezone.utc)
        closed = datetime.combine(day, sessions[-1].end, plugin.tz).astimezone(timezone.utc)
        market_bar = Bar(current.open, current.high, current.low, current.close, prev.close, current.volume)
        with store.tx():
            state = store.get(key, {})
            if state.get("day", "") >= day.isoformat():
                continue
            acct, unsettled = _account(store, plugin, inst, tag, capital, day)
            pending = state.pop("order", None)
            actions = _actions(store, plugin, inst, day)
            for action in actions:
                if action["kind"] == "split" and action["day"] == day.isoformat():
                    if state.get("stop"):
                        state["stop"] = str(Decimal(state["stop"]) / action["value"])
                    if pending and pending["side"] == "buy":
                        pending = None  # prior-price opening intent requires a new signal
            if pending:
                buy = pending["side"] == "buy"
                qty = pending["qty"] if buy else acct.sellable(inst)
                order = Order(inst, pending["side"], qty, limit=Decimal(pending["limit"]) if buy else None,
                              reduce_only=not buy)
                allow = check_order(RiskLimits.load(), DayState(), acct, order, current.open, {})
                if allow.ok and qty <= current.volume and (not buy or pending["day"] == prev.day.isoformat()):
                    fill = match_bar(plugin, order, market_bar, acct.sellable(inst))
                    if isinstance(fill, Fill) and (not buy or fill.qty * fill.price + fill.fees.total <= acct.cash - unsettled):
                        acct.apply(fill)
                        store.record_fill(mid, fill, "shadow", tag, opened, pending["decision"])
                        if not buy and plugin.settlement_day(day) > day:
                            unsettled += fill.qty * fill.price - fill.fees.total
                        state["decision"] = pending["decision"]
                        state["stop"] = pending.get("stop")
                if not buy and acct.position(inst).qty:
                    state["order"] = pending
            signal_bars = bars
            for action in actions:
                if action["kind"] == "split":
                    ratio = action["value"]
                    signal_bars = [replace(b, open=b.open/ratio, close=b.close/ratio, high=b.high/ratio,
                                           low=b.low/ratio) if b.day.isoformat() < action["day"] else b
                                   for b in signal_bars]
            signals = trend_ma(signal_bars)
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
                         cash=str(acct.cash), unsettled=str(unsettled), available=str(acct.cash-unsettled),
                         equity=str(acct.equity({symbol: current.close})))
            store.put(key, state)
    return "完成股票影子账户日终处理"
