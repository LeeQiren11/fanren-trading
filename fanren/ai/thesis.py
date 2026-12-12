"""Thesis ledger (论点账本): keep every AI-approved trade's reasoning honest after the fact.

Idea source: the thesis-tracker research skill in ginlix-ai/LangAlpha (Apache-2.0); this is our own
standard-library code, much smaller. What we kept:
- every approved paper trade carries a claim, the strongest opposing case, and a falsifiable
  invalidation (a condition, and where possible a price) written BEFORE the trade;
- an append-only evidence ledger: rows are only ever added, never edited, so drift stays visible;
- named drift checks instead of a made-up conviction score.
What we left out: agents writing and running code, sell-side report templates, numeric conviction.

The ledger only RECORDS. It never moves a stop or closes a trade: exits stay with the rules. Its
job is measurement: did the AI's invalidation come before the stop (it saw the risk) or not, and
does the AI keep approving trades whose earlier theses broke.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

from ..store import Store

SIGNALS = ("confirming", "neutral", "weakening", "invalidating")
SIGNAL_ZH = {"confirming": "印证", "neutral": "中性", "weakening": "削弱", "invalidating": "证伪"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS theses(
  id INTEGER PRIMARY KEY, market TEXT, product TEXT, symbol TEXT, side INTEGER, setup TEXT,
  opened TEXT, claim TEXT, bear_case TEXT, invalidation TEXT, invalid_price TEXT, proof_by TEXT,
  status TEXT DEFAULT 'open', closed TEXT, outcome TEXT);
CREATE TABLE IF NOT EXISTS thesis_rows(
  id INTEGER PRIMARY KEY, thesis_id INTEGER, ts TEXT, signal TEXT, fact TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS theses_open ON theses(market, status);
"""


def _ensure(store: Store) -> None:
    store.db.executescript(SCHEMA)


def _iso(ts: datetime) -> str:
    return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _dec(x) -> Optional[Decimal]:
    try:
        v = Decimal(str(x).strip())
        return v if v.is_finite() and v > 0 else None
    except (InvalidOperation, ValueError):
        return None


def product_of(symbol: str) -> str:
    return "".join(ch for ch in symbol if ch.isalpha())


def open_thesis(store: Store, market: str, symbol: str, side: int, setup: str, claim: str,
                bear_case: str, invalidation: str, invalid_price=None, horizon_h: float = 48,
                ts: Optional[datetime] = None) -> int:
    _ensure(store)
    ts = ts or datetime.now(timezone.utc)
    px = _dec(invalid_price) if invalid_price not in (None, "") else None
    cur = store.db.execute(
        "INSERT INTO theses(market,product,symbol,side,setup,opened,claim,bear_case,invalidation,invalid_price,proof_by)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (market, product_of(symbol), symbol, int(side), setup, _iso(ts), claim[:300], bear_case[:300],
         invalidation[:300], None if px is None else str(px), _iso(ts + timedelta(hours=max(1.0, float(horizon_h))))))
    return int(cur.lastrowid)


def add_row(store: Store, thesis_id: int, signal: str, fact: str, source: str = "system",
            ts: Optional[datetime] = None) -> None:
    """Append one evidence row. There is deliberately no function to edit or delete a row."""
    if signal not in SIGNALS:
        raise ValueError(f"unknown signal {signal}")
    _ensure(store)
    store.db.execute("INSERT INTO thesis_rows(thesis_id,ts,signal,fact,source) VALUES(?,?,?,?,?)",
                     (thesis_id, _iso(ts or datetime.now(timezone.utc)), signal, fact[:300], source))


def rows(store: Store, thesis_id: int) -> list[tuple]:
    _ensure(store)
    return store.db.execute("SELECT ts, signal, fact, source FROM thesis_rows WHERE thesis_id=? ORDER BY id",
                            (thesis_id,)).fetchall()


def open_theses(store: Store, market: str) -> list[dict]:
    _ensure(store)
    cur = store.db.execute("SELECT * FROM theses WHERE market=? AND status='open' ORDER BY id", (market,))
    names = [c[0] for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def mark(store: Store, market: str, prices: dict[str, Decimal], ts: datetime) -> int:
    """Record (once) when a price reaches a thesis's invalidation level. Returns rows added."""
    n = 0
    for t in open_theses(store, market):
        px, lvl = prices.get(t["product"]), _dec(t["invalid_price"])
        if px is None or lvl is None:
            continue
        hit = px <= lvl if t["side"] == 1 else px >= lvl
        if hit and not any(r[1] == "invalidating" and r[3] == "price" for r in rows(store, t["id"])):
            add_row(store, t["id"], "invalidating", f"价格 {px} 到了反证位 {lvl}", "price", ts)
            n += 1
    return n


def close(store: Store, market: str, product: str, outcome: str, ts: datetime) -> int:
    """Close the open theses of a product when its trade ends; the outcome is kept for scoring."""
    _ensure(store)
    cur = store.db.execute("UPDATE theses SET status='closed', closed=?, outcome=? WHERE market=? AND product=?"
                           " AND status='open'", (_iso(ts), outcome[:120], market, product))
    return cur.rowcount


def drift(store: Store, t: dict, now: datetime) -> list[str]:
    """Named drift checks (LangAlpha's list, reduced to the ones a program can see)."""
    flags = []
    rs = rows(store, t["id"])
    if not (t["invalidation"] or "").strip():
        flags.append("没写反证条件：错了也不知道")
    if now.astimezone(timezone.utc).isoformat() > t["proof_by"] and not any(r[1] == "confirming" for r in rs):
        flags.append("到期未验证：说好的时间内没有任何印证")
    bad = [r for r in rs if r[1] in ("weakening", "invalidating")]
    if any(r[1] == "invalidating" for r in rs):
        flags.append("已被证伪但仍持有（出场归规则，这里只记一笔）")
    elif len(bad) >= 3:
        flags.append(f"反证被搁置：已有 {len(bad)} 条削弱证据")
    return flags


def scorecard(store: Store, market: str, limit: int = 200) -> dict:
    """How useful the AI's invalidation calls were on closed trades.
    saw_it = invalidation level was reached and the trade then lost (the AI named the real risk);
    false_alarm = level reached but the trade still made money; missed = lost without the level
    ever being reached (or no level given)."""
    _ensure(store)
    out = {"closed": 0, "with_level": 0, "saw_it": 0, "false_alarm": 0, "missed": 0}
    for tid, outcome, lvl in store.db.execute(
            "SELECT id, outcome, invalid_price FROM theses WHERE market=? AND status='closed' ORDER BY id DESC LIMIT ?",
            (market, limit)).fetchall():
        out["closed"] += 1
        out["with_level"] += lvl is not None
        lost = (outcome or "").startswith("止损")
        hit = any(r[1] == "invalidating" for r in rows(store, tid))
        if hit and lost:
            out["saw_it"] += 1
        elif hit:
            out["false_alarm"] += 1
        elif lost:
            out["missed"] += 1
    return out


def board(store: Store, market: str, now: Optional[datetime] = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    return [{"product": t["product"], "symbol": t["symbol"], "side": t["side"], "setup": t["setup"],
             "claim": t["claim"], "invalidation": t["invalidation"], "invalid_price": t["invalid_price"],
             "proof_by": t["proof_by"], "rows": [{"ts": r[0], "signal": SIGNAL_ZH[r[1]], "fact": r[2]}
                                                 for r in rows(store, t["id"])][-5:],
             "drift": drift(store, t, now)} for t in open_theses(store, market)]
