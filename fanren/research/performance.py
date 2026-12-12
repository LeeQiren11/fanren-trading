"""Reproduce an out-of-sample cost report from frozen, locally stored raw bars."""
import argparse
import hashlib
import json
from dataclasses import replace
from decimal import Decimal

from ..markets import load_market
from ..markets.base import Instrument
from ..rules.setups import trend_ma
from ..store import Store
from .backtest import Costs, run_backtest


def report(market, instrument, bars, first_oos, strategy=trend_ma, costs=Costs()):
    if not 0 < first_oos < len(bars):
        raise ValueError("需要预先指定有效的样本外切点")
    digest = hashlib.sha256()
    for b in bars:
        digest.update(json.dumps([str(x) for x in (b.day,b.open,b.high,b.low,b.close,b.volume)],
                                 separators=(",", ":")).encode()+b"\n")
    sig = strategy(bars)
    if first_oos < sig.warmup:
        raise ValueError("样本外切点早于预热结束")
    results = []
    for multiple in (1, 2, 3):
        result = run_backtest(market, instrument, bars, sig, first_oos, len(bars),
                              replace(costs, mult=Decimal(multiple)))
        peak = costs.capital
        peak_day = bars[first_oos].day
        drawdown, worst = Decimal(0), None
        for day, equity in result.equity:
            if equity >= peak:
                peak, peak_day = equity, day
            drop = (peak-equity)/peak
            if drop > drawdown:
                drawdown, worst = drop, (str(peak_day),str(day))
        results.append(dict(cost_multiplier=multiple, closed_trades=result.closed_trades,
                            net_return=str(result.equity[-1][1] / costs.capital - 1),
                            fees=str(sum(t.fees for t in result.trades)), max_drawdown=str(drawdown),
                            drawdown_interval=worst))
    return dict(mode="research", market=market.market_id, currency=market.currency, symbol=instrument.symbol,
                strategy=strategy.__name__, data_sha256=digest.hexdigest(), oos_start=str(bars[first_oos].day),
                observations=len(bars)-first_oos, results=results)


def main():
    parser = argparse.ArgumentParser()
    for name in ("db","market","symbol","first-oos"):
        parser.add_argument("--"+name, required=True)
    args = parser.parse_args()
    market = load_market(args.market)
    if args.market not in ("us","cn_a","hk"):
        parser.error("此日线报告适用于股票市场")
    store = Store(args.db)
    rows = store.load_bars(args.market, args.symbol)
    index = next((i for i,b in enumerate(rows) if b.day.isoformat() == args.first_oos), -1)
    specs = store.get("equity_universe:"+args.market, [])
    spec = next((s for s in specs if s["symbol"] == args.symbol), None)
    if not spec:
        parser.error("缺少标的资料")
    inst = Instrument(args.symbol, args.market, lot_size=spec["lot_size"], board=spec["board"], currency=market.currency)
    print(json.dumps(report(market, inst, rows, index), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
