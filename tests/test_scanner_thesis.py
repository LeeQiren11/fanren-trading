from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fanren.ai import thesis as T
from fanren.research import cn_news_risk as N
from fanren.research import fundamentals as F
from fanren.store import Store

T0 = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)


def test_thesis_ledger_append_only_and_invalidation_mark():
    s = Store()
    tid = T.open_thesis(s, "futures_cn", "au2702", 1, "donchian@1h", "突破", "美元走强", "跌回 610", "610", 24, T0)
    assert T.mark(s, "futures_cn", {"au": Decimal("615")}, T0) == 0
    assert T.mark(s, "futures_cn", {"au": Decimal("609")}, T0 + timedelta(hours=1)) == 1
    assert T.mark(s, "futures_cn", {"au": Decimal("605")}, T0 + timedelta(hours=2)) == 0   # recorded once
    t = T.open_theses(s, "futures_cn")[0]
    assert "已被证伪" in " ".join(T.drift(s, t, T0 + timedelta(hours=2)))
    assert any("到期未验证" in x for x in T.drift(s, t, T0 + timedelta(hours=30)))
    assert not hasattr(T, "edit_row") and not hasattr(T, "delete_row")
    T.close(s, "futures_cn", "au", "止损 @ 600", T0 + timedelta(hours=3))
    assert T.scorecard(s, "futures_cn")["saw_it"] == 1 and not T.open_theses(s, "futures_cn")


def test_thesis_drift_without_invalidation_and_shelved_evidence():
    s = Store()
    tid = T.open_thesis(s, "comex", "MGCG7", -1, "vegas@4h", "破位", "x", "", None, 48, T0)
    for _ in range(3):
        T.add_row(s, tid, "weakening", "反弹", ts=T0)
    flags = T.drift(s, T.open_theses(s, "comex")[0], T0)
    assert any("没写反证" in f for f in flags) and any("反证被搁置" in f for f in flags)


def test_news_risk_tiers_negation_and_source_weight():
    assert N.assess([{"title": "关于收到中国证监会立案告知书的公告", "source": "announcement"}]).level == "veto"
    assert N.assess([{"title": "公司不存在立案调查情况的澄清公告", "source": "announcement"}]).level == "clear"
    assert N.assess([{"title": "传闻某公司财务造假", "source": "news"}]).level == "half"     # rumour cannot veto
    assert N.assess([{"title": "控股股东减持计划预披露", "source": "announcement"}]).size == 0.5
    assert N.assess([{"title": "股价上涨 利好不断", "source": "news"}]).level == "clear"     # no buy signals
    assert N.assess([], name="*ST 某某").level == "veto"


def test_fundamentals_missing_is_none_and_flags_only_restrict():
    f = F.features({"资产负债率": "88.2", "营收同比增长率": "0", "净利润": 10, "营业收入": 100,
                    "经营现金流量净额": -5, "应收账款增长率": "45", "利息保障倍数": "--"})
    assert f["营收同比增长率"] == 0.0 and f["利息保障倍数"] is None and f["净利润率"] == 10.0
    size, why = F.verdict(f, "电子")
    assert size == 0.0 and any("资产负债率" in w for w in why) and any("现金流" in w for w in why)
    bank = F.features({k: "1" for k in F.FIELDS} | {"资产负债率": "92"})
    assert F.verdict(bank, "银行") == (1.0, [])
