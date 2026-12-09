"""Practice book (练习簿): every strategy trial is recorded with its gate results, counts against
the trial budget, and the hold-out (G4) can be used only once per strategy fingerprint.

The book is the single place the desk, the AI researchers and the evolution loop read from:
failed trials (with the gates they failed) are fed back to the next proposal round.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timezone

from ..rules.contract import fingerprint
from ..store import Store
from .gates import Gate, gates_json, tier_for

SCHEMA = """
CREATE TABLE IF NOT EXISTS trials (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, period TEXT NOT NULL, market TEXT NOT NULL,
  name TEXT NOT NULL, fingerprint TEXT NOT NULL, params TEXT NOT NULL, author TEXT NOT NULL,
  gates TEXT NOT NULL, tier TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS holdout_used (
  fingerprint TEXT PRIMARY KEY, name TEXT NOT NULL, ts TEXT NOT NULL
);
"""


class BudgetExhausted(Exception):
    pass


class HoldoutAlreadyUsed(Exception):
    pass


def period_of(day: date) -> str:
    return f"{day.year}Q{(day.month - 1) // 3 + 1}"


@dataclass
class Book:
    store: Store
    budget: int = 40              # trials per market per quarter (same number as the crypto system)

    def __post_init__(self):
        self.store.db.executescript(SCHEMA)

    def used(self, market: str, day: date) -> int:
        r = self.store.db.execute("SELECT count(*) FROM trials WHERE market=? AND period=?",
                                  (market, period_of(day))).fetchone()
        return r[0]

    def budget_left(self, market: str, day: date) -> int:
        return self.budget - self.used(market, day)

    def check_budget(self, market: str, day: date) -> None:
        if self.budget_left(market, day) <= 0:
            raise BudgetExhausted(f"{market}: trial budget {self.budget} for {period_of(day)} used up")

    def claim_holdout(self, name: str, params: dict) -> None:
        fp = fingerprint({"__name__": name, **params})
        try:
            self.store.db.execute("INSERT INTO holdout_used VALUES(?,?,?)",
                                  (fp, name, datetime.now(timezone.utc).isoformat(timespec="seconds")))
        except Exception as e:
            raise HoldoutAlreadyUsed(f"{name}: hold-out already used for these parameters") from e

    def record(self, market: str, name: str, params: dict, gates: list[Gate], author: str, day: date) -> str:
        self.check_budget(market, day)
        tier = tier_for(gates)
        self.store.db.execute(
            "INSERT INTO trials(ts,period,market,name,fingerprint,params,author,gates,tier) VALUES(?,?,?,?,?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(timespec="seconds"), period_of(day), market, name,
             fingerprint({"__name__": name, **params}), json.dumps(params, ensure_ascii=False, default=str),
             author, json.dumps(gates_json(gates), ensure_ascii=False), tier))
        return tier

    def failures(self, market: str, limit: int = 8) -> list[dict]:
        """Recent rejected trials with the gates they failed: fed into the next AI proposal round."""
        rows = self.store.db.execute(
            "SELECT name, params, gates FROM trials WHERE market=? AND tier='rejected' ORDER BY id DESC LIMIT ?",
            (market, limit)).fetchall()
        out = []
        for name, params, gates in rows:
            failed = [f"{g['code']} {g['name']}: {g['value']}" for g in json.loads(gates) if g["passed"] is not True]
            out.append({"name": name, "params": json.loads(params), "failed": failed})
        return out

    def leaderboard(self, market: str) -> list[dict]:
        rank = {"formal": 0, "observation": 1, "rejected": 2}
        rows = self.store.db.execute(
            "SELECT name, tier, gates, ts FROM trials WHERE market=? ORDER BY id DESC", (market,)).fetchall()
        seen, out = set(), []
        for name, tier, gates, ts in rows:
            if name in seen:
                continue
            seen.add(name)
            passed = sum(1 for g in json.loads(gates) if g["passed"] is True)
            out.append({"name": name, "tier": tier, "gates_passed": passed, "ts": ts})
        return sorted(out, key=lambda x: (rank[x["tier"]], -x["gates_passed"]))
