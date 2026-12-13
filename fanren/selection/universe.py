"""Layer 1, the hard filters (方案第 6 节): who may enter the selection pool on a given day.

Every removal carries its reason so the desk funnel can show "why this name is out". Everything is
read point-in-time from ``pit``: listing / delisting days, statuses with their spans, industries of
that day, prices up to that day. Names delisted since are included for past days (no survivorship
bias by construction).

Rules per market come from ``config/selection.toml``. Common to all markets: an active blocking status
(ST, suspended, delisting arrangement, late filing, qualified audit, regulator investigation, auditor
resigned) removes the name; so does a non-financial Altman score below the market's floor.
Data from research-only sources (akshare / yfinance / EDGAR) is used only when
``allow_research_data_for_paper`` is true (jay, 2026-12-13, simulated money only).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import fmean
from typing import Optional

from . import forensic, pit
from .config import research_only_providers

BLOCKING = frozenset({"st", "star_st", "suspended", "delisting", "late_filing", "audit_qualified",
                      "investigation", "auditor_resigned"})


@dataclass
class Pool:
    market: str
    day: date
    passed: list[str] = field(default_factory=list)
    removed: dict[str, str] = field(default_factory=dict)        # symbol -> reason (Chinese, shown on the desk)
    review: list[str] = field(default_factory=list)              # Beneish above the line -> forensic reviewer
    info: dict[str, dict] = field(default_factory=dict)          # symbol -> mcap, amount_20d, industry, z, m, lot

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.removed.values():
            key = r.split("：")[0]
            out[key] = out.get(key, 0) + 1
        return out


def _provider(source: str) -> str:
    return source.split(":", 1)[0].strip().lower()


def _sources(store, market: str, symbol: str, day: date) -> set[str]:
    pit.ensure(store)
    rows = store.db.execute("SELECT DISTINCT source FROM sel_prices WHERE market=? AND symbol=? AND day<=? AND day>?",
                            (market, symbol, day.isoformat(), (day - timedelta(days=60)).isoformat())).fetchall()
    rows += store.db.execute("SELECT source FROM sel_listing WHERE market=? AND symbol=?", (market, symbol)).fetchall()
    return {_provider(r[0]) for r in rows}


def hard_filters(store, cfg: dict, market: str, day: date, research_only: Optional[set[str]] = None) -> Pool:
    mc = cfg["markets"][market]
    allow_research = bool(cfg.get("allow_research_data_for_paper", False))
    research_only = research_only_providers() if research_only is None else research_only
    pool = Pool(market, day)
    cands: list[dict] = []
    for row in pit.listed_on(store, market, day):
        sym = row["symbol"]
        why = _first_reason(store, cfg, mc, market, row, day, allow_research, research_only, pool)
        if why:
            pool.removed[sym] = why
        else:
            cands.append(row)

    # size rules on what is left (share of the remaining list, not of the whole market)
    sized = sorted((r for r in cands if pool.info[r["symbol"]].get("mcap") is not None),
                   key=lambda r: pool.info[r["symbol"]]["mcap"])
    for r in cands:
        if pool.info[r["symbol"]].get("mcap") is None:
            pool.removed[r["symbol"]] = "缺市值：没有股本数据，无法比较大小"
    keep = sized
    if mc.get("drop_smallest_share"):
        cut = int(len(sized) * float(mc["drop_smallest_share"]))
        for r in sized[:cut]:
            pool.removed[r["symbol"]] = f"市值太小：在剩余名单里最小的 {float(mc['drop_smallest_share']):.0%}"
        keep = sized[cut:]
    if mc.get("top_by_mcap"):
        n = int(mc["top_by_mcap"])
        for r in keep[:-n] if len(keep) > n else []:
            pool.removed[r["symbol"]] = f"市值太小：不在市值前 {n} 名"
        keep = keep[-n:]

    # accounting last: it needs market cap and is the slowest
    for r in sorted(keep, key=lambda r: r["symbol"]):
        sym = r["symbol"]
        inf = pool.info[sym]
        chk = forensic.check(store, market, sym, day, mc.get("altman_kind", "em"), float(mc.get("altman_floor", 1.1)),
                             None if mc.get("beneish_review") is None else float(mc["beneish_review"]),
                             inf.get("industry"), inf.get("mcap"))
        inf.update(z=chk.z, m=chk.m, z_skipped=chk.skipped)
        if chk.distress:
            pool.removed[sym] = f"财务困境：Altman {'Z' if chk.z_kind == 'original' else 'Z′′'} {chk.z:.2f} 低于 {chk.z_floor}"
            continue
        if chk.review:
            pool.review.append(sym)
        pool.passed.append(sym)
    return pool


def _first_reason(store, cfg, mc, market, row, day, allow_research, research_only, pool) -> str:
    sym = row["symbol"]
    if row["kind"] not in mc.get("kinds", ["common"]):
        return f"品种不符：{row['kind']} 不在 {'/'.join(mc.get('kinds', ['common']))} 之内"
    if mc.get("boards") and row["board"] not in mc["boards"]:
        return f"板块不符：{row['board']}"
    if mc.get("universe_tag") and mc["universe_tag"] not in pit.tags_on(store, market, sym, day):
        return f"不在范围：不是{'港股通' if mc['universe_tag'] == 'connect' else mc['universe_tag']}标的"
    if not allow_research:
        bad = _sources(store, market, sym, day) & research_only
        if bad:
            return f"数据只限研究：{'/'.join(sorted(bad))} 的数据不能驱动选股"
    st = pit.status_on(store, market, sym, day) & BLOCKING
    if st:
        return f"状态排除：{'、'.join(sorted(st))}"
    listed = date.fromisoformat(row["listed"])
    if (day - listed).days < int(mc.get("min_listed_days", 0)) * 365 // 250:
        return f"上市太短：{(day - listed).days} 天"
    wait = int(mc.get("resume_wait_days", 0))
    if wait:
        back = pit.last_status_end(store, market, sym, "suspended", day + timedelta(days=1))
        if back and len(pit.days(store, market, back + timedelta(days=1), day)) < wait:
            return f"复牌不久：复牌后不足 {wait} 个交易日"
    bars = pit.prices(store, market, sym, day, 20)
    if not bars or bars[-1].day != day:
        return "当天无行情：停牌或数据缺失"
    if bars[-1].suspended:
        return "状态排除：suspended"
    if len(bars) < 20:
        return "行情太短：不足 20 个交易日"
    amt = fmean(b.amount for b in bars)
    pool.info[sym] = {"mcap": bars[-1].mcap, "amount_20d": amt, "close": bars[-1].close,
                      "industry": pit.industry_on(store, market, sym, day), "lot_size": row["lot_size"],
                      "currency": row["currency"], "board": row["board"], "group_id": row["group_id"]}
    if mc.get("min_price") and bars[-1].close < float(mc["min_price"]):
        return f"价格太低：收盘 {bars[-1].close:g} 低于 {mc['min_price']}"
    if mc.get("min_amount_20d") and amt < float(mc["min_amount_20d"]):
        return f"成交太少：20 日平均成交额 {amt / 1e6:.1f} 百万，低于 {float(mc['min_amount_20d']) / 1e6:.0f} 百万"
    return ""
