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
