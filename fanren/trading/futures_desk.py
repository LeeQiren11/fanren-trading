"""Futures desk: one cycle per hour for each futures market (国内期货, COMEX), self-matched paper trading.

The cycle, after every hourly bar close (all prices from closed bars only, so it equals the backtest):
1. fetch hourly bars: the continuous series each setup reads (``au.c``) and the contract that is
   traded (``au2702``; COMEX trades the continuous micro contracts ``MGC``/``SIL``); build 4-hour bars;
2. fill pending orders on the first new bar of the traded contract: open = limit at signal close
   +/- 2%, size = 0.3% of equity at risk to the stop, rounded down (0 contracts = skipped);
   close = at the open;
3. stops / takes on every new hourly bar for every open position;
4. contract rolls (China): when the main contract moved, close the old contract and reopen the same
   side in the new main with the same relative stop; COMEX: flat before the active-month switch;
5. signals of every setup on 1-hour and 4-hour bars: a setup whose latest gate run is "formal" and
   that has been watched in shadow for 7 days trades the paper account (after the risk desk and the
   AI review); every other setup trades only its own shadow account, so its live record builds up.

One product has one owner in the paper account: the first team in holds it until it exits.
Every decision (filled, skipped, rejected, and why) goes to the decision log the desk shows.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import tomllib
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Optional

from ..core.ledger import Account, LedgerError
from ..core.matcher import Bar, Fill, Order, Reject, match_bar
from ..core.risk import DayState, RiskLimits, check_breakers, check_order
from ..data import futures as F
from ..data import station
from ..data.comex_router import Router
from ..data.roll import RollState, must_leave, next_main
from ..markets import load_market
from ..markets.base import Fees, Instrument, d, round_price
from ..ai import thesis as ledger
from ..research.book import Book
from ..rules.setups_futures import SETUPS
from ..store import Store

PAPER = Path(__file__).resolve().parents[2] / "config" / "paper.toml"
CHASE = Decimal("0.02")
PERIODS = ("1h", "4h")
DESK_TAG = "desk"
# The 4h research gate needs 400 bars. Copper and IF fold about three hourly bars into
# each 4h bar, so rebuilding from only the latest 800 hours stays under that gate even
# after older hours have been stored. 2400 hours covers the gate with partial sessions.
HOURS_FOR_4H = 2400


def load_paper(path: Path = PAPER) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


class StaleFeed(F.SourceError):
    """A feed responded without a current closed bar."""


@dataclass
class Feed:
    """Where bars come from. The real feed calls Sina/Yahoo; tests pass fakes."""
    signal_1h: Callable[[str], list]            # product -> hourly bars of the continuous series
    contract_1h: Callable[[str], list]          # traded symbol -> hourly bars
    open_interest: Callable[[str, date], dict] = lambda product, day: {}
    # Live COMEX uses explicit delivery months. Isolated simulation feeds may supply their own symbols.
    delivery_months: dict[str, str] | None = None
    router: Router | None = None


def real_feed(market_id: str, cfg: dict) -> Feed:
    client = F.PoliteClient()
    codes = cfg[market_id]["products"]
    if market_id == "futures_cn":
        plugin = load_market(market_id)

        def sig(product):
            return F.with_trading_day(F.cn_bars(codes[product] + "0", "60m", client), plugin.is_trading_day)

        def con(symbol):
            return F.with_trading_day(F.cn_bars(symbol.upper(), "60m", client), plugin.is_trading_day)

        return Feed(sig, con, lambda product, day: F.open_interest(codes[product], day, client))

    client.retries = 0  # switch providers on rate limiting instead of retrying Yahoo

    def ysig(product):
        return F.comex_bars(codes[product], "60m", client)

    def ycon(symbol):
        ticker = F.comex_contract_ticker(symbol, codes)
        return F.comex_bars(ticker, "60m", client)

    months = cfg[market_id].get("delivery_months", {})
    for product, symbol in months.items():
        if product not in codes or product_of(symbol) != product:
            raise ValueError(f"invalid COMEX delivery month for {product}")
        F.comex_contract_ticker(symbol, codes)
    return Feed(ysig, ycon, delivery_months=months,
                router=Router(lambda ticker, now: F.comex_bars(ticker, "60m", client),
                              lambda ticker, now: F.comex_hourly_sina(ticker, client, now)))


def product_of(symbol: str) -> str:
    return re.match(r"[A-Za-z]+", symbol).group(0)


@dataclass
class CycleReport:
    lines: list[str] = field(default_factory=list)

    def add(self, s: str) -> None:
        self.lines.append(s)

    def __str__(self) -> str:
        return "；".join(self.lines[:30]) or "无事发生"


class FuturesDesk:
    def __init__(self, store: Store, market_id: str, feed: Feed, cfg: Optional[dict] = None,
                 limits: Optional[RiskLimits] = None,
                 reviewer: Optional[Callable[[dict], tuple]] = None, plugin=None,
                 paper_allowed: bool = True, require_portfolio: bool = False):
        self.store, self.mid, self.feed = store, market_id, feed
        self.cfg = cfg or load_paper()
        self.plugin = plugin or load_market(market_id)
        self.require_portfolio = require_portfolio
        self.paper_allowed = paper_allowed     # False when today's preflight failed: watch only
        self.products = list(self.cfg[market_id]["products"])
        self.capital = d(self.cfg["capital"][market_id])
        fut = self.cfg["futures"]
        self.risk_per_trade = d(fut["risk_per_trade"])
        self.shadow_days = int(fut["shadow_days"])
        self.max_pending = int(fut["max_pending_bars"])
        self.quality_window = int(fut.get("quality_window", 20))
        self.jump_atr_mult = Decimal(str(fut.get("jump_atr_mult", "6")))
        self.risk_error = None
        try:
            self.limits = limits or RiskLimits.load()
        except (OSError, ValueError, ArithmeticError, TypeError, KeyError) as exc:
            self.limits = None
            self.risk_error = f"风控配置不可用：{type(exc).__name__}"
        Book(store)                    # makes sure the trials table exists
        # until the AI team is connected every paper proposal passes with this note
        self.reviewer = reviewer or (lambda proposal: (True, "AI 复核未接入，按规则放行", 1.0))

    # ---- symbols and accounts ---------------------------------------------------------------
    def inst(self, symbol: str) -> Instrument:
        return self.plugin.instrument(symbol, product_of(symbol))

    def series(self, product: str) -> str:
        return f"{product}.c"

    def traded(self, product: str) -> Optional[str]:
        if self.mid != "futures_cn":
            return product if self.feed.delivery_months is None else self.feed.delivery_months.get(product)
        st = self.store.get(f"roll:{self.mid}:{product}")
        return f"{product}{st['main']}" if st and st.get("main") else None

    def account(self, mode: str, tag: str) -> Account:
        acct = Account(self.plugin, self.capital)
        for _ts, sym, side, qty, px, fees, _tag in self.store.load_fills(self.mid, mode, tag):
            acct.apply(Fill(self.inst(sym), side, qty, Decimal(px), Fees(commission=Decimal(fees))))
        return acct

    def paper_book(self, account: str, broker_currency: str, fx=None) -> dict:
        """Explicit paper-book figures for a broker cross-check.

        A missing mark or an unpersisted order list stays missing. It is not reported as zero,
        and a missing mark is not replaced with the average fill price.
        """
        acct = self.account("paper", DESK_TAG)
        positions, prices, missing_price = [], {}, False
        for sym, pos in sorted(acct.positions.items()):
            if not pos.qty:
                continue
            last = self._bars(sym, "1h", 1)
            if not last:
                missing_price = True
                break
            prices[sym] = last[-1].close
            positions.append({"symbol": sym, "qty": pos.qty})
        row = self.store.db.execute("SELECT v FROM kv WHERE k=?", (f"pending:{self.mid}",)).fetchone()
        open_orders = None
        if row is not None:
            try:
                pending = json.loads(row[0])
            except (TypeError, json.JSONDecodeError):
                pending = None
            if isinstance(pending, list):
                open_orders = 0
                for order in pending:
                    if not isinstance(order, dict) or not isinstance(order.get("mode"), str) or not order["mode"]:
                        open_orders = None
                        break
                    if order["mode"] == "paper":
                        open_orders += 1
        return {
            "account": account, "market": self.mid, "currency": self.plugin.currency,
            "broker_currency": broker_currency, "cash": acct.cash,
            "equity": None if missing_price else acct.equity(prices),
            "positions": None if missing_price else positions,
            "open_orders": open_orders, "fx": fx,
        }

    def _meta_key(self, mode: str, tag: str, symbol: str) -> str:
        return f"pos:{self.mid}:{mode}:{tag}:{symbol}"

    def metas(self) -> list[tuple[str, dict]]:
        rows = self.store.db.execute("SELECT k, v FROM kv WHERE k LIKE ?", (f"pos:{self.mid}:%",)).fetchall()
        import json
        return [(k, json.loads(v)) for k, v in rows]

    def _bars(self, symbol: str, period: str = "1h", n: int = 600) -> list:
        return self.store.load_ibars(self.mid, symbol, period, limit=n)

    def _log(self, ts, team, setup, symbol, side, action, mode, reason, rep: CycleReport):
        self.store.log_decision(ts, self.mid, team, setup, symbol, side, action, mode, reason)
        rep.add(f"{setup} {symbol} {'多' if side == 1 else '空'} {action}" + (f"（{reason}）" if reason else ""))

    def _archive_r(self, meta: dict, closed_at: datetime) -> None:
        """Keep the opening stop distance after the position meta is deleted.

        R is the price result only: (exit − entry) × side ÷ |entry − stop|. Fees are not in it.
        The exit is the volume-weighted price of the closing fills for this position. Older
        closes have no record, because the stop used to be discarded with the position.
        """
        try:
            entry, stop = d(meta["entry"]), d(meta["stop"])
            opened = meta["opened"]
            side = int(meta["side"])
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return
        distance = abs(entry - stop)
        if distance <= 0 or side not in (1, -1) or not opened:
            return
        close_side = "sell" if side == 1 else "buy"
        rows = self.store.db.execute(
            "SELECT qty, price FROM fills WHERE market=? AND mode=? AND tag=? AND symbol=? AND side=? AND ts>=?",
            (self.mid, meta.get("mode"), meta.get("tag") or "", meta.get("symbol"), close_side, opened)).fetchall()
        qty = sum(q for q, _px in rows)
        if qty <= 0:
            return
        exit_px = sum(d(px) * q for q, px in rows) / qty
        key = self._r_key(meta)
        prev = self.store.get(key) or {}
        if prev.get("exit"):
            return
        if prev.get("entry") and prev.get("stop"):
            entry, stop = d(prev["entry"]), d(prev["stop"])
        self.store.put(key, {
            "market": self.mid, "symbol": meta.get("symbol"), "setup": meta.get("setup") or prev.get("setup"),
            "mode": meta.get("mode"), "tag": meta.get("tag"), "side": side,
            "entry": str(entry), "stop": str(stop), "exit": str(exit_px),
            "opened": opened, "closed": closed_at.isoformat(),
        })

    def _r_key(self, meta: dict) -> str:
        return f"r_trade:{self.mid}:{meta.get('mode')}:{meta.get('tag')}:{meta.get('symbol')}:{meta.get('opened')}"

    def _remember_stop(self, meta: dict) -> None:
        """Store the opening stop as soon as the entry fills. Closing the position used to delete it."""
        if not meta.get("opened") or self.store.get(self._r_key(meta)) is not None:
            return
        try:
            entry, stop = d(meta["entry"]), d(meta["stop"])
            side = int(meta["side"])
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return
        if abs(entry - stop) <= 0 or side not in (1, -1):
            return
        self.store.put(self._r_key(meta), {
            "market": self.mid, "symbol": meta.get("symbol"), "setup": meta.get("setup"),
            "mode": meta.get("mode"), "tag": meta.get("tag"), "side": side,
            "entry": str(entry), "stop": str(stop), "exit": None,
            "opened": meta["opened"], "closed": None,
        })

    # ---- 1. data ------------------------------------------------------------------------------
    @staticmethod
    def _stale(last_bar_end: datetime, now: datetime, plugin, inst=None) -> bool:
        """A feed is stale when its newest closed hourly bar is older than the last bar the market
        should have produced by now, judged on the trading calendar (weekends, holidays, breaks)."""
        expected = plugin.expected_bar_end(now, inst)
        if expected is None:
            return False
        return last_bar_end < expected

    def _hourly(self, symbol, now, *, signal=False):
        if self.feed.router is None:
            fetch = self.feed.signal_1h if signal else self.feed.contract_1h
            return [b for b in fetch(symbol) if b.ts <= now], "feed"
        codes = self.cfg[self.mid]["products"]
        ticker = codes[symbol] if signal else F.comex_contract_ticker(symbol, codes)
        expected = self.plugin.expected_bar_end(now, None if signal else self.inst(symbol))
        series = self.series(symbol) if signal else symbol
        previous = self.store.load_ibars(self.mid, series, "1h", limit=1)
        last = previous[-1].ts if previous else None
        if last is not None and expected is not None and last > expected:
            raise F.SourceError("stored hour ahead of COMEX calendar")
        return self.feed.router.read(ticker, now, expected, last)

    def _clean(self, symbol: str, bars: list, source: str, now: datetime, rep: CycleReport,
               period: str = "1h"):
        """所有行情先过清洗站再入库：坏数据进隔离区，改写留记录，每根打质量标记。

        COMEX 路由开启时不覆盖已经入库的小时线（来源标记保持第一次写入的那个），
        新的小时线仍然要先清洗。国内期货没有路由，沿用清洗站原来的改写规则。
        """
        inst = self.inst(symbol)
        res = station.ingest_intraday(
            self.store, self.mid, symbol, period, bars, source,
            in_session=lambda ts: self.plugin.bar_in_session(ts, inst),
            atr_mult=self.jump_atr_mult, now=now, preserve=self.feed.router is not None)
        if res.summary():
            rep.add(f"{symbol} 清洗：{res.summary()}")
        return res

    def refresh(self, now: datetime, rep: CycleReport) -> None:
        for p in self.products:
            bars, source = self._hourly(p, now, signal=True)
            if not bars or self._stale(bars[-1].ts, now, self.plugin, self.inst(p)):
                raise StaleFeed(f"{p}: missing or stale closed signal bar")
            sym = self.series(p)
            bars = [F.IBar(sym, b.ts, b.open, b.high, b.low, b.close, b.volume, b.oi, b.trading_day) for b in bars]
            self._clean(sym, bars, source, now, rep)
            if source == "sina" and bars and all(b.volume == 0 for b in bars):
                rep.add(f"{sym} 新浪小时线成交量为 0，行情已保存；模拟成交仍会被拒绝")
            hourly = self._bars(sym, "1h", HOURS_FOR_4H)
            four = F.closed_only(F.cn_4h(hourly) if self.mid == "futures_cn" else F.comex_4h(hourly), now)
            self.store.upsert_ibars(self.mid, four, "4h", "built")
            station.grade_aggregates(self.store, self.mid, sym, four, now=now)
            if self.mid == "futures_cn" and self.traded(p) is None:
                self.update_roll(p, now.astimezone(self.plugin.tz).date(), rep)
        wanted = {self.traded(p) for p in self.products} | {m["symbol"] for _, m in self.metas()}
        wanted.update(o["symbol"] for o in self.store.get(f"pending:{self.mid}", [])
                      if o["kind"] == "close")
        for sym in sorted(s for s in wanted if s):
            bars, source = self._hourly(sym, now)
            if not bars or self._stale(bars[-1].ts, now, self.plugin, self.inst(sym)):
                raise StaleFeed(f"{sym}: missing or stale closed contract bar")
            bars = [F.IBar(sym, b.ts, b.open, b.high, b.low, b.close, b.volume, b.oi, b.trading_day) for b in bars]
            self._clean(sym, bars, source, now, rep)

    def quality_blocker(self, series: str, period: str, end: datetime, symbol: str) -> Optional[str]:
        """开仓前查数据质量：信号窗口和成交合约的最新 K 线都必须达到可开仓标准，否则不开仓（平仓不受影响）。

        开市后，更早且仅因交易时段外被标成 B 的 K 线不阻断；最新信号根或最新合约根若本身是时段外 B，仍然阻断。
        无成交、未清洗、跳变待确认等仍然阻断。
        """
        grade, why = station.window_grade(self.store, self.mid, series, period, end, self.quality_window)
        if grade != "A":
            return f"信号数据 {grade} 级：{why}"
        grade, why = station.window_grade(self.store, self.mid, symbol, "1h", end, 1)
        if grade != "A":
            return f"合约数据 {grade} 级：{why}"
        return None

    def update_roll(self, product: str, today: date, rep: CycleReport) -> None:
        key = f"roll:{self.mid}:{product}"
        old = self.store.get(key) or {}
        state = RollState(old.get("main"), old.get("challenger"), old.get("streak", 0))
        oi = self.feed.open_interest(product, today)
        new = next_main(state, oi, today)
        self.store.put(key, {"main": new.main, "challenger": new.challenger, "streak": new.streak,
                             "oi": oi, "day": today.isoformat()})
        if new.main != state.main:
            rep.add(f"{product} 主力合约 {state.main or '无'} → {new.main}")

    # ---- 2. pending orders --------------------------------------------------------------------
    def _client_id(self, order: dict) -> str:
        # One action per strategy, account, instrument and signal cut; never use wall clock or queue index.
        identity = [self.mid, *(order[k] for k in ('mode', 'tag', 'setup', 'symbol', 'kind', 'side')),
                    datetime.fromisoformat(order['after']).astimezone(timezone.utc).isoformat()]
        if order.get('event'):                    # a level-5 event cut: one action per event
            identity.append(order['event'])
        return hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()

    def _queue(self, order: dict, now: datetime | None = None) -> None:
        client_id = self._client_id(order)
        with (nullcontext() if self.store.db.in_transaction else self.store.tx()):
            key = f'intent:{self.mid}:{client_id}'
            if self.store.get(key) is not None:
                return
            pend = self.store.get(f'pending:{self.mid}', [])
            if order["mode"] == "paper" and order["kind"] == "open":
                blocked = self.event_blocker(order["symbol"], now or datetime.fromisoformat(order["after"]))
                if blocked:
                    self.store.log_decision(datetime.fromisoformat(order["after"]), self.mid, order["team"],
                                            order["setup"], order["symbol"], order["side"], "风控拒绝", "paper", blocked)
                    self.store.put(key, dict(client_id=client_id, rejected=blocked, decision_id=order.get("decision_id")))
                    return
            if self.require_portfolio and order["mode"] == "paper" and order["kind"] == "open":
                from ..core.reservations import reserve
                reason = self.entry_blocker(now or datetime.fromisoformat(order["after"])) or reserve(self, order, pend)
                if reason:
                    self.store.log_decision(datetime.fromisoformat(order["after"]), self.mid, order["team"],
                                            order["setup"], order["symbol"], order["side"], "风控拒绝", "paper", reason)
                    self.store.put(key, dict(client_id=client_id, rejected=reason, decision_id=order.get("decision_id")))
                    return
            pend.append({**order, 'client_id': client_id})
            self.store.put(key, {'client_id': client_id, 'signal_cut': order['after'],
                                 'decision_id': order.get('decision_id')})
            self.store.put(f'pending:{self.mid}', pend)

    def protection_gaps(self) -> list[dict]:
        """Rebuild paper quantities from fills; never infer protection from a position."""
        net = {(tag, symbol): qty for tag, symbol, qty in self.store.db.execute(
            "SELECT tag,symbol,SUM(CASE side WHEN 'buy' THEN qty ELSE -qty END) "
            "FROM fills WHERE market=? AND mode='paper' GROUP BY tag,symbol", (self.mid,))}
        meta = {(m['tag'], m['symbol']): m for _, m in self.metas() if m['mode'] == 'paper'}
        gaps = []
        for tag, symbol in sorted(net.keys() | meta.keys()):
            qty = net.get((tag, symbol), 0)
            protection = meta.get((tag, symbol))
            covered = protection.get('protected_qty') if protection else None
            if not qty and not protection:
                continue
            if (not qty or not protection or type(covered) is not int or covered != abs(qty)
                    or protection.get('side') != (1 if qty > 0 else -1)):
                gaps.append(dict(tag=tag, symbol=symbol, net=qty, protected=covered))
        return gaps

    def entry_blocker(self, now):
        from ..core.portfolio import active_halt, assessment_blocker
        if self.risk_error:
            return self.risk_error
        pause = self.store.get("operator_pause:global") or self.store.get("operator_pause:" + self.mid)
        if pause:
            return f"人工暂停 {pause['actor']}: {pause['reason']}"
        halt = active_halt(self.store.db, self.mid)
        if halt:
            return f"持续熔断 {halt[0]}: {halt[1]}"
        if self.store.db.execute("SELECT 1 FROM kv WHERE k LIKE ? AND json_extract(v,'$.matched')=0 LIMIT 1",
                                 (f"day_statement:{self.mid}:paper:%",)).fetchone():
            return "日终成交流水与独立对账单不符"
        spec = (self.cfg.get("portfolio") or {}).get("broker_crosscheck") or {}
        links = spec.get("links") or {}
        required = any(isinstance(item, dict) and item.get("market") == self.mid for item in links.values())
        if required or self.store.get("broker_crosscheck:" + self.mid) is not None:
            from ..core.broker_crosscheck import open_blocker
            blocked = open_blocker(self.store, self.mid, now, required=required,
                                   max_age=self.cfg.get("futures", {}).get("valuation_max_age_seconds"))
            if blocked:
                return blocked
        if not self.paper_allowed:
            return "执行前预检未通过"
        if self.require_portfolio:
            return assessment_blocker(self.store, self.mid, now,
                                      self.cfg["futures"].get("valuation_max_age_seconds"))
        return None

    def fill_pending(self, rep: CycleReport, now=None) -> None:
        gaps = self.protection_gaps()
        self.store.put(f'protection_gaps:{self.mid}', gaps)
        pend = self.store.get(f"pending:{self.mid}", [])
        keep = []
        for o in pend:
            if (o['kind'] == 'open' and self.feed.delivery_months is not None
                    and o['symbol'] not in self.feed.delivery_months.values()):
                self._log(datetime.fromisoformat(o['after']), o['team'], o['setup'], o['symbol'],
                          o['side'], '作废', o['mode'], '缺少已选择的交割月份', rep)
                continue
            if o['kind'] == 'open' and self.risk_error:
                self._log(datetime.fromisoformat(o['after']), o['team'], o['setup'], o['symbol'],
                          o['side'], '风控拒绝', o['mode'], self.risk_error, rep)
                continue
            if o['kind'] == 'open' and o['mode'] == 'paper':
                at = now or datetime.now(timezone.utc)
                reason = self.entry_blocker(at) or self.event_blocker(o['symbol'], at)
                if self.require_portfolio and not reason and "reserve_price" not in o:
                    reason = "委托缺少额度预留"
                if reason or gaps:
                    reason = "成交净仓与保护记录不符" if gaps else reason
                    self._log(datetime.fromisoformat(o['after']), o['team'], o['setup'], o['symbol'],
                              o['side'], '风控拒绝', 'paper', reason, rep)
                    continue
            if self.feed.delivery_months is not None and o["symbol"] in self.products:
                keep.append(o)  # legacy continuous-symbol exit requires external reconciliation
                continue
            bars = self._bars(o["symbol"], "1h", 50)
            after = datetime.fromisoformat(o["after"])
            if old_symbol := o.get('roll_from'):
                old_position = self.account(o['mode'], o['tag']).position(self.inst(old_symbol))
                if old_position.qty:
                    keep.append(o)
                    continue
                last_exit = self.store.db.execute(
                    'SELECT ts FROM fills WHERE market=? AND mode=? AND tag=? AND symbol=? ORDER BY id DESC LIMIT 1',
                    (self.mid, o['mode'], o['tag'], old_symbol)).fetchone()
                if not last_exit:
                    self._log(after, o['team'], o['setup'], o['symbol'], o['side'], '作废',
                              o['mode'], '旧合约无平仓流水', rep)
                    continue
                # Queued fills are stamped at bar start. Never infer that the new leg
                # could execute in the same bar (a protective exit is already bar-end).
                cleared_at = datetime.fromisoformat(last_exit[0]) + timedelta(hours=1)
                after = max(after, cleared_at)
            new = [(i, b) for i, b in enumerate(bars) if b.ts > after]
            if not new:
                keep.append(o)
                continue
            tried = int(o.get('bars_tried', 0))
            cursor = datetime.fromisoformat(o.get('cursor', o['after']))
            done = False
            for i, b in new:
                if b.ts <= cursor or tried >= self.max_pending:
                    continue
                prev_close = bars[i - 1].close if i > 0 else b.open
                mb = Bar(b.open, b.high, b.low, b.close, prev_close, volume=b.volume)
                tried += 1
                o.update(cursor=b.ts.isoformat(), bars_tried=tried)
                done = self._execute(o, b, mb, rep)
                if done:
                    break
            if not done and tried < self.max_pending:
                keep.append(o)
            elif not done:
                self._log(b.ts, o["team"], o["setup"], o["symbol"], o["side"], "作废", o["mode"],
                          f"{self.max_pending} 根内未成交", rep)
        self.store.put(f"pending:{self.mid}", keep)

    def _volume_key(self, mode, tag, sym, ts):
        return f'bar_volume:{self.mid}:{mode}:{tag}:{sym}:{ts.isoformat()}'

    def _execute(self, o: dict, b, mb: Bar, rep: CycleReport) -> bool:
        mode, tag, sym = o["mode"], o["tag"], o["symbol"]
        volume_key = self._volume_key(mode, tag, sym, b.ts)
        used = self.store.get(volume_key, 0)
        available = max(0, mb.volume - used)
        inst = self.inst(sym)
        acct = self.account(mode, tag)
        pos = acct.position(inst)
        key = self._meta_key(mode, tag, sym)
        start = b.ts - timedelta(hours=1)
        if o["kind"] == "close":
            if pos.qty == 0:
                self.store.db.execute("DELETE FROM kv WHERE k=?", (key,))
                return True
            side = "sell" if pos.qty > 0 else "buy"
            if o.get("reduce_qty"):                 # level-5 event cut: reduce only, by a set number of lots
                return self._reduce(o, b, mb, rep, acct, inst, pos, side, available, used, volume_key, key, start)
            qty = min(abs(pos.qty), available)
            r = match_bar(self.plugin, Order(inst, side, qty, reduce_only=True), mb)
            if isinstance(r, Reject):
                return False
            acct.apply(r)
            self.store.record_fill(self.mid, r, mode, tag, ts=start, decision_id=o.get('decision_id'))
            self.store.put(volume_key, used + r.qty)
            remaining = abs(acct.position(inst).qty)
            if remaining:
                meta = self.store.get(key)
                if meta:
                    meta['protected_qty'] = remaining
                    self.store.put(key, meta)
                self._log(b.ts, o['team'], o['setup'], sym, o['side'], '部分平仓', mode,
                          f'成交 {r.qty}，待平 {remaining}', rep)
                return False
            self._archive_r(self.store.get(key) or {}, b.ts)
            self.store.db.execute("DELETE FROM kv WHERE k=?", (key,))
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "平仓", mode, o.get("why", ""), rep)
            return True
        # open
        already = int(o.get('filled_qty', 0))
        meta = self.store.get(key) or {}
        if (already and (pos.qty != already * o['side'] or meta.get('client_id') != o.get('client_id')
                         or meta.get('trigger_reason'))) or (not already and pos.qty != 0):
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "跳过", mode, "已有持仓", rep)
            return True
        ref = d(o["ref"])
        stop = d(o["stop"])
        limit = round_price(ref * (1 + CHASE * o["side"]), inst.tick)
        prices = {sym: b.open}
        for other in acct.positions:
            if other == sym:
                continue
            # Use only observations available at the execution cut.
            mark = self.store.db.execute(
                "SELECT ts,close FROM ibars WHERE market=? AND symbol=? AND period='1h' AND ts<=? "
                "ORDER BY ts DESC LIMIT 1", (self.mid, other, start.isoformat())).fetchone()
            if mark and start - datetime.fromisoformat(mark[0]) < timedelta(hours=1):
                prices[other] = d(mark[1])
            elif mode == "paper":
                self._log(b.ts, o["team"], o["setup"], sym, o["side"], "风控拒绝", mode,
                          f"{other} 缺少同切点估值", rep)
                return True
        eq = acct.equity(prices)
        per = abs(ref - stop) * inst.multiplier
        qty = int(eq * self.risk_per_trade * Decimal(str(o.get("size", 1.0))) / per) if per > 0 else 0
        target = o.setdefault('target_qty', qty)
        qty = target - already
        if qty < 1:
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "跳过", mode,
                      f"一手的止损亏损 {per:.0f} 超过权益的 {self.risk_per_trade:.1%}", rep)
            return True
        order = Order(inst, "buy" if o["side"] == 1 else "sell", qty, limit, tag=o["setup"])
        if mode == "paper":
            state = check_breakers(self.limits, self._day_state(), {self.mid: eq})
            dec = check_order(self.limits, state, acct, order, b.open, prices, stop=stop)
            if not dec.ok:
                self._log(b.ts, o["team"], o["setup"], sym, o["side"], "风控拒绝", mode, "；".join(dec.reasons), rep)
                return True
        r = match_bar(self.plugin, Order(inst, order.side, min(qty, available), limit, tag=o['setup']), mb)
        if isinstance(r, Reject):
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "未成交", mode, r.reason, rep)
            return False
        try:
            acct.apply(r)
        except LedgerError as e:
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "账本拒绝", mode, str(e), rep)
            return True
        self.store.record_fill(self.mid, r, mode, tag, ts=start, decision_id=o.get('decision_id'))
        self.store.put(volume_key, used + r.qty)
        o['filled_qty'] = already + r.qty
        opened_meta = {"decision_id": o.get('decision_id'), 'client_id': o.get('client_id'), "protected_qty": o['filled_qty'], "symbol": sym, "mode": mode, "tag": tag, "side": o["side"], "stop": str(stop),
                       "take": o.get("take"), "setup": o["setup"], "team": o["team"],
                       "opened": meta.get('opened', b.ts.isoformat()), "checked": meta.get('checked', o['after']),
                       "entry": str(acct.position(inst).avg_price)}
        self.store.put(key, opened_meta)
        self._remember_stop(opened_meta)
        self._log(b.ts, o["team"], o["setup"], sym, o["side"], f"开仓 {r.qty} 手 @ {r.price}", mode, o.get("why", ""), rep)
        return o['filled_qty'] == target

    def _reduce(self, o, b, mb, rep, acct, inst, pos, side, available, used, volume_key, key, start) -> bool:
        mode, tag, sym = o["mode"], o["tag"], o["symbol"]
        want = min(int(o["reduce_qty"]) - int(o.get("filled_qty", 0)), abs(pos.qty))
        if want < 1:
            return True
        qty = min(want, available)
        if qty < 1:
            return False
        r = match_bar(self.plugin, Order(inst, side, qty, reduce_only=True), mb)
        if isinstance(r, Reject):
            return False
        acct.apply(r)
        self.store.record_fill(self.mid, r, mode, tag, ts=start, decision_id=o.get('decision_id'))
        self.store.put(volume_key, used + r.qty)
        o['filled_qty'] = int(o.get('filled_qty', 0)) + r.qty
        remaining = abs(acct.position(inst).qty)
        if not remaining:
            self._archive_r(self.store.get(key) or {}, b.ts)
            self.store.db.execute("DELETE FROM kv WHERE k=?", (key,))
            self._log(b.ts, o["team"], o["setup"], sym, o["side"], "平仓", mode, o.get("why", ""), rep)
            return True
        meta = self.store.get(key)
        if meta:
            meta['protected_qty'] = remaining
            self.store.put(key, meta)
        done = o['filled_qty'] >= int(o["reduce_qty"])
        self._log(b.ts, o["team"], o["setup"], sym, o["side"], f"减仓 {r.qty} 手" if done else "部分减仓", mode,
                  f"{o.get('why', '')}，余 {remaining} 手", rep)
        return done

    # ---- level-5 events (research centre): program pauses entries and halves positions once ---------
    def event_blocker(self, symbol: str, now: datetime) -> Optional[str]:
        from ..ai import risk_events
        try:
            return risk_events.blocks(self.store, self.mid, product_of(symbol), now)
        except (OSError, ValueError, KeyError):
            return None

    def event_cuts(self, now: datetime, rep: CycleReport) -> None:
        """Halve the paper positions in products hit by an active level-5 event, once per event: keep at
        most half (rounded down), reduce only, never reverse. The stop and the rest of the position stay."""
        from ..ai import risk_events
        try:
            due = risk_events.cuts_due(self.store, self.mid, now)
        except (OSError, ValueError, KeyError):
            return
        if not due:                              # tables exist once an event was raised
            return
        for ev in due:
            for _key, m in self.metas():
                if m["mode"] != "paper" or product_of(m["symbol"]) not in ev["products"]:
                    continue
                if risk_events.cut_done(self.store, ev["key"], self.mid, m["mode"], m["tag"], m["symbol"]):
                    continue
                if self._pending_close(m):
                    continue
                qty = abs(self.account(m["mode"], m["tag"]).position(self.inst(m["symbol"])).qty)
                if not qty:
                    continue
                cut = qty - qty // 2
                last = self._bars(m["symbol"], "1h", 1)
                after = last[-1].ts if last else now
                self._queue({**self._close_order(m, after), "reduce_qty": cut, "event": ev["key"],
                             "why": f"重大事件减半：{ev['theme'][:60]}"})
                risk_events.record_cut(self.store, ev["key"], self.mid, m["mode"], m["tag"], m["symbol"], qty, cut, now)
                self._log(now, m["team"], m["setup"], m["symbol"], m["side"], "事件减仓", m["mode"],
                          f"风险等级 5：{ev['theme'][:80]}，{qty} 手减 {cut} 手", rep)
                rep.add(f"{m['symbol']} 重大事件减仓 {cut} 手")

    def _day_state(self) -> DayState:
        r = self.store.db.execute("SELECT equity FROM equity WHERE market=? ORDER BY day DESC LIMIT 1",
                                  (self.mid,)).fetchone()
        return DayState(start_equity={self.mid: Decimal(r[0]) if r else self.capital})

    # ---- 3. stops and takes -------------------------------------------------------------------
    def check_stops(self, rep: CycleReport) -> None:
        for key, m in self.metas():
            if self.feed.delivery_months is not None and m["symbol"] in self.products:
                continue
            bars = self._bars(m["symbol"], "1h", 100)
            checked = datetime.fromisoformat(m["checked"])
            inst = self.inst(m["symbol"])
            for i, b in enumerate(bars):
                if b.ts <= checked:
                    continue
                long_ = m["side"] == 1
                stop, take = d(m["stop"]), d(m["take"]) if m.get("take") else None
                hit_stop = b.low <= stop if long_ else b.high >= stop
                hit_take = take is not None and (b.high >= take if long_ else b.low <= take)
                triggered = m.get('trigger_reason')
                if not (triggered or hit_stop or hit_take):
                    m["checked"] = b.ts.isoformat()
                    continue
                acct = self.account(m["mode"], m["tag"])
                pos = acct.position(inst)
                if pos.qty == 0:
                    break
                side = "sell" if pos.qty > 0 else "buy"
                if triggered:
                    px, why = b.open, triggered
                elif hit_stop:
                    px, why = (min(b.open, stop) if long_ else max(b.open, stop)), "止损"
                else:
                    px, why = (max(b.open, take) if long_ else min(b.open, take)), "止盈"
                previous = bars[i - 1].close if i > 0 else b.open
                if not triggered:
                    m.update(trigger_reason=why, triggered_at=b.ts.isoformat())
                    self._log(b.ts, m['team'], m['setup'], m['symbol'], m['side'], why+'触发', m['mode'], '等待可成交行情', rep)
                quote = Bar(b.open, b.high, b.low, b.close, previous, volume=b.volume)
                executable = match_bar(self.plugin, Order(inst, side, abs(pos.qty), reduce_only=True), quote)
                volume_key = self._volume_key(m['mode'], m['tag'], m['symbol'], b.ts)
                used = self.store.get(volume_key, 0)
                if isinstance(executable, Reject) or b.volume - used < abs(pos.qty):
                    m['checked'] = b.ts.isoformat()
                    continue
                lim = self.plugin.price_limits(inst, previous)
                if lim:
                    px = min(max(px, lim[0]), lim[1])
                if not b.low <= px <= b.high:
                    m['checked'] = b.ts.isoformat()
                    continue
                fill = Fill(inst, side, abs(pos.qty), px, self.plugin.fees(inst, side, abs(pos.qty), px))
                acct.apply(fill)
                self.store.put(volume_key, used + fill.qty)
                self.store.record_fill(self.mid, fill, m["mode"], m["tag"], ts=b.ts, decision_id=m.get('decision_id'))
                self._archive_r(m, b.ts)
                self.store.db.execute("DELETE FROM kv WHERE k=?", (key,))
                if m["mode"] == "paper":
                    ledger.close(self.store, self.mid, product_of(m["symbol"]), f"{why} @ {px}", b.ts)
                self._log(b.ts, m["team"], m["setup"], m["symbol"], m["side"], why, m["mode"], f"@ {px}", rep)
                m = None
                break
            if m is not None:
                self.store.put(key, m)

    # ---- 4. rolls -----------------------------------------------------------------------------
    def comex_flat_window(self, day: date, product: str) -> bool:
        rc = self.cfg[self.mid].get("roll", {})
        months = rc.get(product)
        if not months:
            return False
        before, after = int(rc.get("flat_days_before", 3)), int(rc.get("resume_days_after", 2))
        for y in (day.year, day.year + 1):
            for m in months:
                first = date(y, m, 1)
                last_prev = first - timedelta(days=1)
                while not self.plugin.is_trading_day(last_prev):
                    last_prev -= timedelta(days=1)
                lo, hi = last_prev, last_prev
                for _ in range(before):
                    lo = self.plugin.prev_trading_day(lo)
                for _ in range(after):
                    hi += timedelta(days=1)
                    while not self.plugin.is_trading_day(hi):
                        hi += timedelta(days=1)
                if lo <= day <= hi:
                    return True
        return False

    def rolls(self, now: datetime, rep: CycleReport) -> None:
        today = now.astimezone(self.plugin.tz).date()
        for key, m in self.metas():
            p = product_of(m["symbol"])
            last = self._bars(m["symbol"], "1h", 1)
            if not last:
                continue
            ts = last[-1].ts
            if self.mid == "comex":
                if self.comex_flat_window(today, p) and not self._pending_close(m):
                    self._queue({**self._close_order(m, ts), "why": "活跃月份切换前平仓"})
                continue
            main = self.traded(p)
            yymm = m["symbol"][len(p):]
            if main and main != m["symbol"] and not self._pending_close(m):
                why = "临近交割月" if must_leave(yymm, today) else f"主力换到 {main}"
                self._queue({**self._close_order(m, ts), "why": why})
                new_last = self._bars(main, "1h", 1)
                if new_last:
                    ratio = d(m["stop"]) / d(m["entry"])
                    ref = new_last[-1].close
                    self._queue({"mode": m["mode"], "tag": m["tag"], "symbol": main, "kind": "open",
                                 "side": m["side"], "after": new_last[-1].ts.isoformat(), "ref": str(ref),
                                 "stop": str(round_price(ref * ratio, self.inst(main).tick)), "take": None,
                                 "setup": m["setup"], "team": m["team"], "why": f"换月自 {m['symbol']}",
                                 "roll_from": m['symbol'], "decision_id": m.get('decision_id')}, now)
                rep.add(f"{m['symbol']} 换月 → {main}")

    def _close_order(self, m: dict, after: datetime) -> dict:
        return {"decision_id": m.get('decision_id'), "mode": m["mode"], "tag": m["tag"], "symbol": m["symbol"], "kind": "close", "side": m["side"],
                "after": after.isoformat(), "setup": m["setup"], "team": m["team"]}

    def _pending_close(self, m: dict) -> bool:
        return any(o["kind"] == "close" and o["symbol"] == m["symbol"] and o["tag"] == m["tag"] and o["mode"] == m["mode"]
                   for o in self.store.get(f"pending:{self.mid}", []))

    # ---- 5. signals ---------------------------------------------------------------------------
    def signed(self, name: str, today: date) -> bool:
        trial = self.store.db.execute("SELECT id,tier,fingerprint FROM trials WHERE market=? AND name=? "
                                      "ORDER BY id DESC LIMIT 1", (self.mid, name)).fetchone()
        if not trial or trial[1] != "formal":
            return False
        count, = self.store.db.execute(
            "SELECT count(*) FROM shadow_sessions WHERE market=? AND trial=? AND fingerprint=? AND day<?",
            (self.mid, trial[0], trial[2], today.isoformat())).fetchone()
        return count >= self.shadow_days

    def observe_session(self, name, bar, now):
        if now - bar.ts >= timedelta(hours=1) or not self.plugin.is_open(bar.ts - timedelta(seconds=1)):
            return
        latest = self.store.db.execute("SELECT id,fingerprint,tier,ts FROM trials WHERE market=? AND name=? "
                                       "ORDER BY id DESC LIMIT 1", (self.mid, name)).fetchone()
        if not latest or latest[2] != "formal" or datetime.fromisoformat(latest[3]) > bar.ts:
            return
        local = bar.ts.astimezone(self.plugin.tz)
        day = bar.trading_day or local.date()
        if self.mid == "comex" and local.hour >= 18:
            day += timedelta(days=1)
        self.store.db.execute("INSERT OR IGNORE INTO shadow_sessions VALUES(?,?,?,?,?)",
                              (self.mid, latest[0], latest[1], day.isoformat(), bar.ts.isoformat()))

    def signals(self, now: datetime, rep: CycleReport) -> None:
        today = now.astimezone(self.plugin.tz).date()
        pend = self.store.get(f"pending:{self.mid}", [])
        metas = dict(self.metas())
        for period in PERIODS:
            team = f"{period.upper()} 团队"
            for name, (fn, family, periods) in SETUPS.items():
                if period not in periods:
                    continue
                full = f"{name}@{period}"
                paper = self.signed(full, today)
                for p in self.products:
                    bars = self._bars(self.series(p), period, 600)
                    if len(bars) < 30:
                        continue
                    mark = f"sig:{self.mid}:{full}:{p}"
                    last_ts = bars[-1].ts.isoformat()
                    if self.store.get(mark) == last_ts:
                        continue
                    sig = fn(bars)
                    if (not paper and len(bars) > sig.warmup and bars[-1].volume > 0
                            and self.traded(p) and self._bars(self.traded(p), "1h", 1)):
                        self.observe_session(full, bars[-1], now)
                    i = len(bars) - 1
                    if i < sig.warmup or (not sig.exits[i] and sig.entries[i] is None):
                        self.store.put(mark, last_ts)
                        continue
                    sym = self.traded(p)
                    if sym is None:
                        continue
                    tag = DESK_TAG if paper else full
                    mode = "paper" if paper else "shadow"
                    held = [(k, m) for k, m in metas.items()
                            if m["mode"] == mode and m["tag"] == tag and product_of(m["symbol"]) == p]
                    if sig.exits[i]:
                        for _k, m in held:
                            if m["setup"] == full and not self._pending_close(m):
                                self._queue({**self._close_order(m, bars[i].ts), "why": "招式出场信号"})
                                self._log(bars[i].ts, team, full, m["symbol"], m["side"], "出场信号", mode, "", rep)
                    e = sig.entries[i]
                    if e is None:
                        continue
                    if held or any(o["symbol"] == sym and o["tag"] == tag and o["mode"] == mode for o in pend):
                        continue
                    if self.mid == "comex" and self.comex_flat_window(today, p):
                        self._log(bars[i].ts, team, full, sym, e.side, "跳过", mode, "换月窗口不开新仓", rep)
                        continue
                    if self.risk_error:
                        self._log(bars[i].ts, team, full, sym, e.side, "风控拒绝", mode, self.risk_error, rep)
                        continue
                    if dq := self.quality_blocker(self.series(p), period, bars[i].ts, sym):
                        self._log(bars[i].ts, team, full, sym, e.side, "跳过", mode, dq, rep)
                        self.store.put(mark, last_ts)
                        continue
                    if paper and (blocker := self.entry_blocker(now)):
                        self._log(bars[i].ts, team, full, sym, e.side, "跳过", mode, blocker, rep)
                        continue
                    if paper:
                        owner = [m for m in metas.values() if m["mode"] == "paper" and product_of(m["symbol"]) == p]
                        if owner:
                            self._log(bars[i].ts, team, full, sym, e.side, "跳过", mode,
                                      f"该品种已归 {owner[0]['team']}", rep)
                            continue
                        ok, note, *rest = self.reviewer({"market": self.mid, "setup": full, "team": team, "symbol": sym,
                                                  "side": e.side, "close": str(bars[i].close), "stop": str(e.stop)})
                        size = float(rest[0]) if rest else 1.0
                        if not ok:
                            self._log(bars[i].ts, team, full, sym, e.side, "AI 否决", mode, note, rep)
                            continue
                    else:
                        note, size = "影子观察", 1.0
                    con = [b for b in self._bars(sym, "1h", 50) if b.ts <= bars[i].ts]
                    ref = con[-1].close if con else bars[i].close
                    ratio = e.stop / bars[i].close
                    order = {"mode": mode, "tag": tag, "symbol": sym, "kind": "open", "side": e.side,
                             "after": bars[i].ts.isoformat(), "ref": str(ref),
                             "stop": str(round_price(ref * ratio, self.inst(sym).tick)),
                             "take": None if e.take is None else str(round_price(ref * e.take / bars[i].close, self.inst(sym).tick)),
                             "setup": full, "team": team, "why": note, "size": size}
                    with self.store.tx():
                        if self.store.get(mark) == last_ts:
                            continue
                        order['decision_id'] = self.store.log_decision(bars[i].ts, self.mid, team, full, sym,
                                                                        e.side, '进场信号', mode, note)
                        from ..ai import roster
                        if roster.settings().get("legacy_council", False):   # V2 folded the council into the desk meeting
                            from ..ai.council import enqueue
                            evidence = dict(market=self.mid, setup=full, signal=last_ts, symbol=sym, side=e.side,
                                            close=str(bars[i].close), stop=order["stop"], mode=mode,
                                            team=team, strategy_version=hashlib.sha256(Path(fn.__code__.co_filename).read_bytes()).hexdigest(),
                                            pending=len(pend), protections=len(metas))
                            enqueue(self.store, order["decision_id"], evidence, bars[i].ts, bars[i].ts + timedelta(hours=1))
                        self._queue(order, now)
                        self.store.put(mark, last_ts)
                    pend.append(order)
                    rep.add(f'{full} {sym} 进场信号（{note}）')

    # ---- 6. equity ----------------------------------------------------------------------------
    def mark(self) -> Decimal:
        acct = self.account("paper", DESK_TAG)
        prices = {}
        for p in acct.positions.values():
            last = self._bars(p.inst.symbol, "1h", 1)
            if last:
                prices[p.inst.symbol] = last[-1].close
        eq = acct.equity(prices)
        self._thesis_marks(acct)
        self.store.put(f"equity_now:{self.mid}", {"equity": str(eq), "margin": str(acct.margin_used(prices)),
                                                  "positions": {s: p.qty for s, p in acct.positions.items()}})
        return eq

    def _thesis_marks(self, acct: Account) -> None:
        """Feed the thesis ledger: record invalidation-level touches, close theses whose trade is gone
        (never filled, rolled flat or closed outside check_stops). Recording only, no trading."""
        held = {product_of(s) for s, p in acct.positions.items() if p.qty != 0}
        pending = {product_of(o["symbol"]) for o in self.store.get(f"pending:{self.mid}", [])}
        last_ts, prices = None, {}
        for t in ledger.open_theses(self.store, self.mid):
            bars = self._bars(self.series(t["product"]), "1h", 1)
            if bars:
                prices[t["product"]], last_ts = bars[-1].close, max(last_ts or bars[-1].ts, bars[-1].ts)
        if last_ts is not None:
            ledger.mark(self.store, self.mid, prices, last_ts)
        now = last_ts or datetime.now(timezone.utc)
        for t in ledger.open_theses(self.store, self.mid):
            if t["product"] not in held and t["product"] not in pending and t["opened"] < (now - timedelta(hours=3)).isoformat():
                ledger.close(self.store, self.mid, t["product"], "未成交或已离场", now)

    def record_day(self, day: date) -> str:
        eq = self.mark()
        self.store.record_equity(self.mid, day, eq)
        return f"权益 {eq}"

    def cycle(self, now: Optional[datetime] = None) -> str:
        now = now or datetime.now(timezone.utc)
        rep = CycleReport()
        try:
            self.refresh(now, rep)
        except (F.SourceError, OSError, TimeoutError) as exc:
            # Do not let a failed signal feed suppress protection on a different,
            # still reachable contract feed. No opening or roll is allowed here.
            errors = [type(exc).__name__]
            symbols = {m['symbol'] for _, m in self.metas()}
            pending = self.store.get(f'pending:{self.mid}', [])
            symbols.update(o['symbol'] for o in pending if o['kind'] == 'close')
            for symbol in sorted(symbols):
                try:
                    bars, source = self._hourly(symbol, now)
                    bars = [F.IBar(symbol, b.ts, b.open, b.high, b.low, b.close,
                                   b.volume, b.oi, b.trading_day) for b in bars]
                    self._clean(symbol, bars, 'exit-recovery' if source == 'feed' else source, now, rep)
                except (F.SourceError, OSError, TimeoutError) as failure:
                    errors.append(f'{symbol}:{type(failure).__name__}')
            with self.store.tx():
                self.store.put(f'feed_health:{self.mid}', {'ok': False, 'at': now.isoformat(),
                                                          'errors': errors})
                self.store.put(f'pending:{self.mid}', [o for o in pending if o['kind'] == 'close'])
                self.fill_pending(rep, now)
                self.check_stops(rep)
            if isinstance(exc, StaleFeed):
                rep.add(str(exc))
                return str(rep)
            # Keep the runner status failed; recovery of exits is not feed recovery.
            raise
        self.store.put(f'feed_health:{self.mid}', {'ok': True, 'at': now.isoformat()})
        # Each phase commits its journal and its consumption cursor together.
        # Fetching market data stays outside these write transactions.
        with self.store.tx():
            self.fill_pending(rep, now)
        with self.store.tx():
            self.check_stops(rep)
        with self.store.tx():
            self.event_cuts(now, rep)
        with self.store.tx():
            self.rolls(now, rep)
        self.signals(now, rep)
        with self.store.tx():
            self.fill_pending(rep, now)
        self.mark()
        return str(rep)
