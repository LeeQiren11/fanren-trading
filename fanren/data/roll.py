"""Which contract to trade (China futures): the main contract by open interest, moving only
forward, and never held into the delivery month.

Rules (pure functions, the caller stores the result):
- the main contract is the one with the largest open interest among contracts that are not
  nearer than the current main (no rolling back to an expiring month);
- a switch needs the new contract to lead for ``confirm_days`` consecutive daily checks, so one
  noisy day does not churn positions;
- individuals cannot hold China futures into the delivery month: from ``roll_day`` of the month
  before delivery, the held contract must be rolled even if it still has the most open interest.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Optional


def months_until(yymm: str, today: date) -> int:
    y, m = 2000 + int(yymm[:2]), int(yymm[2:])
    return (y - today.year) * 12 + (m - today.month)


@dataclass(frozen=True)
class RollState:
    main: Optional[str] = None       # YYMM
    challenger: Optional[str] = None
    streak: int = 0


def must_leave(yymm: str, today: date, roll_day: int = 15) -> bool:
    """True when the contract is too close to delivery to hold (individual-account rule)."""
    left = months_until(yymm, today)
    return left <= 0 or (left == 1 and today.day >= roll_day)


def next_main(state: RollState, oi: dict[str, int], today: date, confirm_days: int = 2,
              roll_day: int = 15) -> RollState:
    """Update the main contract with today's open interest by contract ({'2702': 210345, ...})."""
    eligible = {k: v for k, v in oi.items() if not must_leave(k, today, roll_day)}
    if state.main:
        eligible = {k: v for k, v in eligible.items() if k >= state.main}
    if not eligible:
        raise ValueError(f"no eligible contract in {sorted(oi)} on {today}")
    best = max(eligible, key=lambda k: (eligible[k], -int(k)))
    if state.main is None or state.main not in eligible:
        return RollState(best)                       # first run, or forced roll near delivery
    if best == state.main:
        return RollState(state.main)
    streak = state.streak + 1 if state.challenger == best else 1
    if streak >= confirm_days:
        return RollState(best)
    return RollState(state.main, best, streak)
