from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from fanren.core.portfolio import Mark, assess, freeze_open
from fanren.core.risk import RiskLimits
from fanren.store import Store

CUT = datetime(2026,12,10,0,tzinfo=timezone.utc)
DAY = CUT.date().isoformat()
ROWS = (Mark('a','futures_cn','CNY',D(500000),D(1),CUT,'fixture'),
        Mark('b','us','USD',D(100000),D(5),CUT,'fixture'))


def test_portfolio_persistent(tmp_path):
    path = tmp_path/'risk.sqlite'
    s = Store(path)
    freeze_open(s,DAY,CUT,ROWS)
    marks = (replace(ROWS[0],equity=D(488000)),replace(ROWS[1],equity=D(100200)))
    flags = assess(s,DAY,CUT,marks,RiskLimits())
    assert flags == ((DAY,'global','0.011'),(DAY,'market:futures_cn','0.024'))
    s.db.close()
    reopened = Store(path)
    assert assess(reopened,DAY,CUT,ROWS,RiskLimits()) == flags
    assert assess(reopened,DAY,CUT,marks,RiskLimits()) == flags
    from test_v15_restart import desk, seed, NOW
    seed(reopened)
    pending = reopened.get('pending:futures_cn')
    pending[0].update(mode='paper', tag='desk')
    reopened.put('pending:futures_cn', pending)
    desk(reopened).cycle(NOW)
    assert not reopened.load_fills('futures_cn','paper')
    assert reopened.get('pending:futures_cn') == []
    assert reopened.db.execute("SELECT reason FROM decisions WHERE action='风控拒绝'").fetchone()[0].startswith('持续熔断 global')


def test_missing_fx_and_single_market():
    s = Store()
    freeze_open(s,DAY,CUT,ROWS)
    with pytest.raises(ValueError):
        assess(s,DAY,CUT,[ROWS[0]],RiskLimits())
    with pytest.raises(ValueError):
        assess(s,DAY,CUT,[ROWS[0],replace(ROWS[1],rate=D(0))],RiskLimits())
    assert assess(s,DAY,CUT,[replace(ROWS[0],equity=D(495000)),ROWS[1]],RiskLimits()) == ((DAY,'market:futures_cn','0.01'),)


def test_required_valuation_expires_and_bad_update_invalidates_prior_allow():
    from datetime import timedelta
    from fanren.core.portfolio import assessment_blocker
    s = Store()
    assert assessment_blocker(s, "us", CUT, 60)
    freeze_open(s, DAY, CUT, ROWS)
    assess(s, DAY, CUT, ROWS, RiskLimits())
    assert assessment_blocker(s, "us", CUT, 60) is None
    assert assessment_blocker(s, "us", CUT + timedelta(seconds=61), 60)
    assert assessment_blocker(s, "hk", CUT, 60)
    assert assessment_blocker(s, "us", CUT, None)
    with pytest.raises(ValueError):
        assess(s, DAY, CUT, ROWS[:1], RiskLimits())
    assert assessment_blocker(s, "us", CUT, 60)


def test_high_water_ignores_external_inflow_and_latches_drawdown():
    from datetime import timedelta
    s = Store()
    freeze_open(s, DAY, CUT, ROWS)
    limits = replace(RiskLimits(), max_drawdown=D("0.03"))
    assess(s, DAY, CUT, [replace(ROWS[0], equity=D(550000)), ROWS[1]], limits)
    cut = CUT + timedelta(minutes=5)
    flags = assess(s, DAY, cut, [replace(ROWS[0], at=cut, equity=D(600000), external_cny=D(100000)),
                                 replace(ROWS[1], at=cut)], limits)
    assert len(flags) == 1 and flags[0][1] == "global" and "回撤" in flags[0][2]


def test_runner_reads_two_account_cut_and_never_auto_resumes(tmp_path):
    import json
    from datetime import timedelta
    from test_v15_scheduler_trace import runner
    store = Store(tmp_path/"valuation.sqlite")
    member = {"a":["futures_cn","CNY"], "b":["us","USD"]}
    def run(cut, loss=False):
        r = runner(store, tmp_path)
        r.cfg.update(portfolio={"accounts":member})
        r.cfg["futures"]["valuation_max_age_seconds"] = 3600
        opening = [dict(account=m.account,market=m.market,currency=m.currency,equity=str(m.equity),
                        rate=str(m.rate), source="fixed", at=CUT.isoformat()) for m in ROWS]
        current = [dict(row, at=cut.isoformat()) for row in opening]
        if loss:
            current[0]["equity"], current[1]["equity"] = "488000", "100200"
        (tmp_path/"portfolio-marks.json").write_text(json.dumps(dict(cut=cut.isoformat(),opening=opening,current=current)))
        r.hourly(cut)
    run(CUT+timedelta(minutes=3), True)
    store.db.close()
    store = Store(tmp_path/"valuation.sqlite")
    run(CUT+timedelta(hours=14,minutes=3))
    assert store.db.execute("SELECT reason FROM risk_halt WHERE scope='global'").fetchall() == [("0.011",)]
    balanced = [replace(ROWS[0],equity=D(490000),internal_cny=D(-10000)),
                replace(ROWS[1],equity=D(102000),internal_cny=D(10000))]
    fresh = Store()
    freeze_open(fresh,DAY,CUT,ROWS)
    assert not assess(fresh,DAY,CUT,balanced,RiskLimits())


def test_pending_orders_compete_for_shared_limits_and_rate(tmp_path):
    from datetime import timedelta
    from fanren.core.reservations import reserve
    from test_v15_restart import desk, NOW, SYMBOL
    s = Store(tmp_path/"limits.sqlite")
    d = desk(s)
    d.cfg["futures"].update(max_leverage="1.5", orders_per_hour=1, orders_per_day=3)
    d.limits = replace(d.limits, max_drawdown=D("0.1"), trade_risk=D("0.2"), futures_name_margin=D(1))
    order = dict(mode="paper", tag="desk", symbol=SYMBOL, kind="open", side=1, after=NOW.isoformat(),
                 team="t", setup="s", ref="600", stop="596", size=1)
    with s.tx():
        assert reserve(d, order, []) is None
        assert order["target_qty"] == 2
        second = dict(order, after=(NOW+timedelta(minutes=1)).isoformat())
        assert "频率" in reserve(d, second, [order])
        d.cfg["futures"]["orders_per_hour"] = 3
        d.cfg["futures"]["max_leverage"] = "0.75"
        assert "杠杆" in reserve(d, second, [order])
        assert reserve(d, second, []) is None
