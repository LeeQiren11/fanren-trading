"""Paper futures entry reservations. Call within the desk's writer transaction."""
from datetime import datetime, timedelta
from decimal import Decimal

from .matcher import Order
from .risk import DayState, check_order
from ..markets.base import round_price


def reserve(desk, order, pending):
    cfg = desk.cfg["futures"]
    settings = [cfg.get(key) for key in ("max_leverage", "orders_per_hour", "orders_per_day")]
    if not all(settings) or desk.limits.max_drawdown is None:
        return "杠杆、回撤或频率额度未配置"
    max_leverage, hourly, daily = settings
    store, market, tag = desk.store, desk.mid, order["tag"]
    cut = datetime.fromisoformat(order["after"])
    inst = desk.inst(order["symbol"])
    account = desk.account("paper", tag)
    marks = {}
    for symbol in account.positions:
        row = store.db.execute("SELECT ts,close FROM ibars WHERE market=? AND symbol=? AND period='1h' "
                               "AND ts<=? ORDER BY ts DESC LIMIT 1", (market, symbol, cut.isoformat())).fetchone()
        if not row or cut - datetime.fromisoformat(row[0]) >= timedelta(hours=1):
            return "持仓缺当时估值"
        marks[symbol] = Decimal(row[1])
    equity = account.equity(marks)
    ref, stop = Decimal(order["ref"]), Decimal(order["stop"])
    side = order["side"]
    worst = round_price(ref * (1 + Decimal("0.02") * side), inst.tick)
    distance = (ref-stop)*side
    if equity <= 0 or distance <= 0:
        return "净值或止损方向不合法"
    qty = int(equity * desk.risk_per_trade * Decimal(str(order.get("size", 1))) / (distance*inst.multiplier))
    worst_loss_per_lot = abs(worst-stop) * inst.multiplier
    qty = min(qty, int(equity * desk.limits.trade_risk / worst_loss_per_lot))
    check = check_order(desk.limits, DayState(), account, Order(inst, "buy" if side==1 else "sell", qty),
                        worst, marks, stop)
    if not check.ok:
        return "；".join(check.reasons)
    gross = sum(abs(p.qty)*marks[s]*p.inst.multiplier for s,p in account.positions.items())
    margin = account.margin_used(marks)
    reserve_notional = abs(worst*qty*inst.multiplier)
    name_margin = Decimal(0)
    for other in pending:
        if (other["kind"], other["mode"], other["tag"]) != ("open", "paper", tag):
            continue
        if "reserve_price" not in other:
            return "旧开仓挂单缺少额度预留"
        item = desk.inst(other["symbol"])
        value = Decimal(other["reserve_price"])*(other["target_qty"]-other.get("filled_qty",0))*item.multiplier
        held = value * desk.plugin.margin_rate(item)
        gross += value
        margin += held
        if item.board == inst.board:
            name_margin += held
    rate = desk.plugin.margin_rate(inst)
    for sym, pos in account.positions.items():
        if pos.inst.board == inst.board:
            name_margin += abs(pos.qty)*marks[sym]*pos.inst.multiplier*rate
    if ((gross+reserve_notional)/equity > Decimal(str(max_leverage)) or
            (margin+reserve_notional*rate)/equity > desk.limits.margin_used or
            (name_margin+reserve_notional*rate)/equity > desk.limits.futures_name_margin):
        return "含在途委托的杠杆或保证金额度不足"
    day = cut.astimezone(desk.plugin.tz).date().isoformat()
    counts = store.db.execute("SELECT sum(at>?),sum(day=?) FROM risk_admissions WHERE market=? AND tag=?",
                              ((cut-timedelta(hours=1)).isoformat(), day, market, tag)).fetchone()
    if (counts[0] or 0) >= hourly or (counts[1] or 0) >= daily:
        return "委托频率超过额度"
    order.update(target_qty=qty, reserve_price=str(worst))
    store.db.execute("INSERT INTO risk_admissions VALUES(?,?,?,?,?)",
                     (desk._client_id(order), market, tag, day, cut.isoformat()))
    return None
