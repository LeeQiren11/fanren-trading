"""Major-event risk levels (研究中心 · 全球宏观与地缘研判组, V2 supplement, jay 2026-12-13).

The outlook group rates events by region and theme from 1 to 5. Two levels act on trading, and
both only tighten:
- level 4: shown to the CIO in the morning meeting, who may halve the affected markets' budget;
- level 5 (a major event confirmed by at least two independent, verified sources): the PROGRAM
  pauses new entries in the affected products until the next HQ morning meeting, and halves the
  existing paper positions in those products once per event: reduce only, never reverse, never add.
  A level-5 claim with fewer than two independent verified sources is recorded as level 4.
The same event raised again (same key) extends the pause but never cuts a second time.
Nothing here is published: the levels are internal, like the outlook brief.
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from ..store import Store
from . import roster

CN = ZoneInfo("Asia/Shanghai")
SCHEMA = """
CREATE TABLE IF NOT EXISTS risk_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, created TEXT NOT NULL, level INTEGER NOT NULL,
  theme TEXT NOT NULL, targets TEXT NOT NULL, sources TEXT NOT NULL, seat TEXT NOT NULL, summary TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS risk_event_cuts (
  key TEXT NOT NULL, market TEXT NOT NULL, mode TEXT NOT NULL, tag TEXT NOT NULL, symbol TEXT NOT NULL,
  qty_before INTEGER NOT NULL, qty_cut INTEGER NOT NULL, created TEXT NOT NULL,
  PRIMARY KEY(key, market, mode, tag, symbol)
);
"""


def ensure(store: Store) -> None:
    store.db.executescript(SCHEMA)


def _host(url: str) -> str:
    h = (urlparse(str(url)).hostname or "").lower()
    parts = h.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def independent_sources(sources: list) -> int:
    """Verified sources from different publishers and different sites."""
    pubs, hosts = set(), set()
    for s in sources if isinstance(sources, list) else []:
        if not isinstance(s, dict) or s.get("verified") is not True:
            continue
        pub, host = str(s.get("publisher") or "").strip().lower(), _host(s.get("url") or "")
        if not pub or not host or pub in pubs or host in hosts:
            continue
        pubs.add(pub)
        hosts.add(host)
    return len(pubs)


def next_meeting(now: datetime) -> datetime:
    """The next HQ morning meeting (07:00 Beijing) after now."""
    from ..research import sources
    at = time.fromisoformat((sources.load_config().get("schedule") or {}).get("team_at", "07:00"))
    local = now.astimezone(CN)
    nxt = datetime.combine(local.date(), at, tzinfo=CN)
    if nxt <= local:
        nxt += timedelta(days=1)
    return nxt.astimezone(timezone.utc)


def raise_event(store: Store, level: int, theme: str, targets: list[str], sources: list, summary: str,
                seat: str = "macro", now: Optional[datetime] = None, key: Optional[str] = None) -> dict:
    """Record a rated event. targets are "market:product" of trading desks. Returns the stored level."""
    ensure(store)
    if type(level) is not int or not 1 <= level <= 5:
        raise ValueError("风险等级必须是 1 到 5 的整数")
    now = now or datetime.now(timezone.utc)
    owned = {p for d in roster.load()["desks"] for p in d.get("products", [])}
    tgt = sorted({t for t in targets if t in owned})
    if level >= 4 and not tgt:
        raise ValueError("等级 4、5 必须写明受影响的品种")
    note = ""
    if level == 5 and independent_sources(sources) < 2:
        level, note = 4, "等级 5 需要两个独立来源证实，来源不够，按等级 4 记"
    key = (key or theme).strip()[:120]
    expires = next_meeting(now).isoformat(timespec="seconds")
    store.db.execute("INSERT INTO risk_events(key,created,level,theme,targets,sources,seat,summary,note,expires) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (key, now.isoformat(timespec="seconds"), level, theme[:120], json.dumps(tgt),
                      json.dumps(sources, ensure_ascii=False)[:2000], seat, summary[:600], note, expires))
    return {"level": level, "key": key, "targets": tgt, "expires": expires, "note": note}


def active(store: Store, now: datetime, min_level: int = 1) -> list[dict]:
    if not store.db.execute("SELECT count(*) FROM sqlite_master WHERE name='risk_events'").fetchone()[0]:
        return []
    rows = store.db.execute("SELECT key, level, theme, targets, summary, expires, created FROM risk_events "
                            "WHERE expires>? AND created<=? AND level>=? ORDER BY id",
                            (now.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"), min_level)).fetchall()
    return [dict(key=k, level=lv, theme=t, targets=json.loads(tg), summary=s, expires=e, created=c)
            for k, lv, t, tg, s, e, c in rows]


def blocks(store: Store, market: str, product: str, now: datetime) -> Optional[str]:
    """Level 5 on this product: no new entry until the next HQ meeting."""
    for e in active(store, now, 5):
        if f"{market}:{product}" in e["targets"]:
            return f"重大事件（风险等级 5）暂停新开仓：{e['theme']}"
    return None


def cuts_due(store: Store, market: str, now: datetime) -> list[dict]:
    """Active level-5 events on this market's products (deduplicated by key)."""
    seen, out = set(), []
    for e in active(store, now, 5):
        if e["key"] in seen:
            continue
        prods = [t.split(":", 1)[1] for t in e["targets"] if t.split(":", 1)[0] == market]
        if prods:
            seen.add(e["key"])
            out.append(dict(key=e["key"], theme=e["theme"], products=prods))
    return out


def cut_done(store: Store, key: str, market: str, mode: str, tag: str, symbol: str) -> bool:
    return store.db.execute("SELECT 1 FROM risk_event_cuts WHERE key=? AND market=? AND mode=? AND tag=? AND symbol=?",
                            (key, market, mode, tag, symbol)).fetchone() is not None


def record_cut(store: Store, key: str, market: str, mode: str, tag: str, symbol: str, before: int, cut: int,
               now: datetime) -> None:
    store.db.execute("INSERT OR IGNORE INTO risk_event_cuts VALUES(?,?,?,?,?,?,?,?)",
                     (key, market, mode, tag, symbol, before, cut, now.isoformat(timespec="seconds")))


def materials(store: Store, now: datetime) -> str:
    ev = active(store, now, 3)
    return "风险事件：" + ("；".join(f"等级 {e['level']} {e['theme']}（{'、'.join(e['targets']) or '未指定品种'}）："
                                   f"{e['summary'][:160]}" for e in ev) or "无")


def section(store: Store, day: date) -> list[str]:
    """Morning report: events still active at the time of the report and the cuts made since yesterday."""
    now = datetime.now(timezone.utc)
    ev = active(store, now, 4)
    if not store.db.execute("SELECT count(*) FROM sqlite_master WHERE name='risk_event_cuts'").fetchone()[0]:
        return []
    since = datetime.combine(day - timedelta(days=1), time(0), tzinfo=CN).astimezone(timezone.utc)
    cuts = store.db.execute("SELECT key, market, symbol, qty_before, qty_cut FROM risk_event_cuts WHERE created>=? "
                            "ORDER BY created", (since.isoformat(timespec="seconds"),)).fetchall()
    if not ev and not cuts:
        return []
    out = ["## 重大事件风险等级", ""]
    for e in ev:
        act = "受影响品种暂停新开仓，已有仓位减半一次" if e["level"] == 5 else "首席投资官可把受影响市场预算减半"
        out.append(f"- 等级 {e['level']}：{e['theme']}（{'、'.join(e['targets'])}）。{act}。{e['summary'][:160]}")
    for key, market, symbol, before, cut in cuts:
        out.append(f"- 已减仓：{market} {symbol} {before} 手减 {cut} 手（事件：{key}）")
    return out + [""]


def main() -> None:
    ap = argparse.ArgumentParser(description="查看当前生效的重大事件风险等级")
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    a = ap.parse_args()
    store = Store(a.db)
    ensure(store)
    print(json.dumps(active(store, datetime.now(timezone.utc)), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
