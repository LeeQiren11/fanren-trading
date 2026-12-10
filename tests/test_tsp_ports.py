from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from fanren.research import cn_phase as P
from fanren.research.backtest import Entry, Signals
from fanren.research.gates import g1_prefix
from fanren.research.stats import bh_qvalues, two_sided_p
from fanren.rules import cn_abnormal as A


def row(h, fb, g2, pr, sr=0.7):
    return {"max_consecutive": h, "first_board": fb, "ge2_count": g2, "promo_rate": pr, "seal_rate": sr}


def test_ladder_row_promo_needs_pool_of_ten():
    prev = {f"s{i}": 1 for i in range(12)} | {"x": 3}
    today = {f"s{i}": (2 if i < 4 else 0) for i in range(12)} | {"x": 4, "new": 1}
    r = P.ladder_row(today, prev, 0.8)
    assert r["max_consecutive"] == 4 and r["first_board"] == 1 and r["ge2_count"] == 5
    assert r["promo_pool"] == 13 and r["promo_rate"] == round(5 / 13, 4)
    assert r["ladder_completeness"] == round(2 / 3, 4)          # rungs 2 and 4 of 2..4
    small = P.ladder_row({"a": 2}, {"a": 1}, None)
    assert small["promo_rate"] is None


def test_phase_needs_two_days_to_switch_and_weak_veto():
    calm = [row(5, 40, 9, 0.18)] * 6
    hot = [row(9, 80, 22, 0.30)] * 8
    labels = P.classify(calm + hot)
    assert labels[0] == "repair"
    first_rally = labels.index("rally")
    assert first_rally >= 7                         # EMA + 2-day confirmation delay the switch
    assert labels[-1] == "rally"
    vetoed = P.classify(calm + hot, ["range"] * 6 + ["weak"] * 8)
    assert "rally" not in vetoed


def test_ice_before_ebb_and_climax():
    dead = [row(3, 15, 3, 0.10, 0.5)] * 6
    assert P.classify(dead)[-1] == "ice"
    mania = [row(12, 250, 60, 0.4)] * 5
    assert P.classify(mania)[-1] == "climax"


def test_mainline_ranks_complete_ladders_first():
    g = {"AI": [("a", 4, 9e8), ("b", 3, 5e8), ("c", 2, 1e8), ("d", 1, 1e8)],
         "银行": [("e", 1, 1e8), ("f", 1, 2e8), ("g", 1, 1e8)],
         "太少": [("h", 5, 1e9), ("i", 1, 1e8)]}
    out = P.mainline_scores(g)
    assert [r["concept"] for r in out] == ["AI", "银行"] and out[0]["leader"] == "a"


def test_abnormal_volatility_edges():
    bench = [100.0] * 31
    up15 = [100.0] * 27 + [100, 105, 110, 115]
    assert A.veto(up15, bench, "main")[0]              # +15% vs 20% = 75% -> edge
    assert not A.veto(up15, bench, "chinext")[0]       # 15/30 = 50%
    down = [100.0] * 20 + [100 - 3.7 * i for i in range(1, 12)]   # 10 days about -37% (74% of -50%)
    v, why = A.veto(down, bench, "star")
    assert v and "10日" in why
    assert A.closeness([1.0] * 5, [1.0] * 5, "main") == (0.0, "")


def test_bh_qvalues():
    q = bh_qvalues([0.01, 0.04, 0.03, 0.5])
    assert q[3] == 0.5
    assert abs(q[0] - 0.04) < 1e-12 and abs(q[2] - 0.04 * 4 / 3) < 1e-12 and abs(q[1] - 0.04 * 4 / 3) < 1e-12
    assert abs(two_sided_p(1.96) - 0.05) < 1e-3


def test_g1_catches_future_peeking_by_perturbation():
    from fanren.data.futures import IBar
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [IBar("X", t0 + timedelta(hours=i), D(100 + i % 7), D(101 + i % 7), D(99 + i % 7), D(100 + i % 5), 1)
            for i in range(400)]

    def cheat(bs):
        # looks at the LAST close of the whole series: invisible to prefix cuts only if the
        # prefix happens to end the same way, always visible to the perturbation check
        last = float(bs[-1].close)
        n = len(bs)
        ent = [Entry(D("1")) if float(bs[i].close) < last and i % 50 == 0 else None for i in range(n)]
        return Signals(ent, [False] * n, 10)

    ok, info = g1_prefix(cheat, bars, {})
    assert not ok
