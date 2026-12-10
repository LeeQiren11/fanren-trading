"""Exchange "abnormal volatility" proximity for A-shares (异常波动 / 严重异常波动).

Rule table ported from tick-stock-panel (MIT, see NOTICE): backend/app/services/abnormal_moves.py,
which follows the SSE trading rules (2026 revision, effective 2026-07-06):
- main board: 3-day cumulative deviation from the index +/-20%; ChiNext/STAR +/-30%; Beijing +/-40%;
- severe: 10-day +100% / -50%, 30-day +200% / -70% (all boards; the down side triggers earlier);
- ST stocks on the main board follow the ordinary rules since 2026-07-06.
Deviation = the stock's N-day cumulative return minus its benchmark index's over the same days.

Use here: an event veto. A stock at >= 0.7 of a threshold (edge) is not bought: disclosure,
exchange inquiry or a suspension for review can follow, and the gap is not in the backtest.
"""
from __future__ import annotations

from typing import Sequence

MAIN = {3: (0.20, 0.20), 10: (1.00, 0.50), 30: (2.00, 0.70)}
GEM_STAR = {3: (0.30, 0.30), 10: (1.00, 0.50), 30: (2.00, 0.70)}
BSE = {3: (0.40, 0.40), 10: (1.00, 0.50), 30: (2.00, 0.70)}
EDGE = 0.7


def thresholds(board: str) -> dict[int, tuple[float, float]]:
    """board as in fanren.data.cn_symbols.board_of: main / chinext / star / bse."""
    return BSE if board == "bse" else GEM_STAR if board in ("chinext", "star") else MAIN


def deviation(closes: Sequence[float], bench: Sequence[float], n: int) -> float | None:
    """N-day cumulative return of the stock minus the benchmark's, from the last n+1 closes."""
    if len(closes) < n + 1 or len(bench) < n + 1:
        return None
    return (closes[-1] / closes[-1 - n] - 1) - (bench[-1] / bench[-1 - n] - 1)


def closeness(closes: Sequence[float], bench: Sequence[float], board: str) -> tuple[float, str]:
    """Highest |deviation| / threshold over the 3/10/30-day windows, and which window it is."""
    best, which = 0.0, ""
    for n, (up, down) in thresholds(board).items():
        dv = deviation(closes, bench, n)
        if dv is None:
            continue
        c = dv / up if dv >= 0 else -dv / down
        if c > best:
            best, which = c, f"{n}日{'+' if dv >= 0 else '-'}{abs(dv):.0%}"
    return best, which


def veto(closes: Sequence[float], bench: Sequence[float], board: str) -> tuple[bool, str]:
    c, which = closeness(closes, bench, board)
    if c >= 1:
        return True, f"已触发异常波动（{which}）"
    if c >= EDGE:
        return True, f"接近异常波动 {c:.0%}（{which}）"
    return False, ""
