"""research_bars 成交量统一成"股"（AKShare A 股的"手"入库时 ×100，旧数据一次性迁移、可回退），
以及同花顺涨停强度在开盘前查上一个交易日（2026-12-26）。没有网络。"""
from datetime import date, timedelta
from types import SimpleNamespace

from fanren.research import migrate_volume, sources, ths_finance
from fanren.store import Store

from tests.test_external_ports import Opener, bars_env

MON = date(2026, 12, 28)                     # 同花顺第一次真正拉数的那个周一
FRI = date(2026, 12, 25)


def client(*answers):
    return ths_finance.Client(api_key="k", opener=Opener(*answers), sleep=lambda s: None, min_interval=0)


def stats_env(day):
    return {"code": 0, "request_id": "s", "data": {"trade_date": day.isoformat(), "seal_rate": 0.6,
                                                    "limit_up_stock_count": 50, "page_boards": [], "exact_boards": []}}


CAL = {"code": 0, "request_id": "c", "data": {"item": [{"date": "20261225"}]}}


def vols(st, market="cn_a", symbol="600519"):
    return {d: (v, s) for d, v, s in st.db.execute(
        "SELECT day, volume, source FROM research_bars WHERE market=? AND symbol=? ORDER BY day", (market, symbol))}


class DF:
    def __init__(self, recs):
        self.recs = recs

    def to_dict(self, orient):
        return self.recs


def ak_rows(days, lots=1000, close=10.0, amount_unit=100):
    """东方财富日线：成交量是手；成交额（元）= 手 × 100 × 均价。amount_unit=1 模拟接口已改成股。"""
    return [{"日期": d.isoformat(), "开盘": close, "最高": close, "最低": close, "收盘": close, "成交量": lots,
             "成交额": lots * amount_unit * close} for d in days]


def fake_ak(recs):
    return SimpleNamespace(stock_zh_a_hist=lambda **kw: DF(recs), stock_hk_hist=lambda **kw: DF(recs))


# ------------------------------------------------------------------------------------------ limit-up day
def test_monday_morning_asks_for_friday():
    st = Store(":memory:")
    assert ths_finance.last_session(st, MON) == FRI
    assert ths_finance.last_session(st, date(2026, 12, 11)) == date(2026, 12, 10)


def test_last_session_uses_the_system_calendar_and_crosses_years():
    st = Store(":memory:")
    st.put("holidays:cn_a:2026", ["2026-12-24", "2026-12-25"])     # stored official calendar is honoured
    assert ths_finance.last_session(st, MON) == date(2026, 12, 23)
    st.put("holidays:cn_a:2027", ["2027-01-01"])
    st.put("holidays:cn_a:2026", ["2026-12-31"])
    assert ths_finance.last_session(st, date(2027, 1, 4)) == date(2026, 12, 30)


def test_run_market_stores_previous_session():
    st = Store(":memory:")
    c = client(stats_env(FRI), CAL)
    out = ths_finance.run_market(st, {"enabled": True, "licence": "t"}, MON, c)
    assert out == ["ths_finance limit_up: ok", "ths_finance calendar: ok"]
    assert "date=2026-12-25" in c.opener.requests[0].full_url
    assert sources.kv_get(st, "ths:limit_up:2026-12-25")["limit_up"] == 50
    assert sources.kv_get(st, f"ths:limit_up:{MON}") is None


def test_broken_calendar_skips_limit_up_instead_of_asking_for_today():
    class Bad:
        def prev_trading_day(self, d):
            raise RuntimeError("no calendar")
    st = Store(":memory:")
    c = client(CAL)
    out = ths_finance.run_market(st, {"enabled": True}, MON, c, calendar=Bad())
    assert out == ["ths_finance limit_up: 交易日历不可用 RuntimeError，跳过", "ths_finance calendar: ok"]
    assert len(c.opener.requests) == 1 and "trading-days" in c.opener.requests[0].full_url


# ------------------------------------------------------------------------------------------ volume units
def test_akshare_cn_volume_saved_in_shares():
    st = Store(":memory:")
    days = [FRI - timedelta(days=1), FRI]
    assert sources.akshare_daily(st, "cn_a", "600519", {"licence": "MIT"}, MON, ak=fake_ak(ak_rows(days))) == 2
    assert {v for v, _ in vols(st).values()} == {100_000}
    src = st.db.execute("SELECT detail FROM research_sources WHERE provider='akshare'").fetchone()[0]
    assert src == "成交量 ×100 换算成股"


def test_akshare_cn_volume_already_in_shares_is_not_multiplied():
    st = Store(":memory:")
    sources.akshare_daily(st, "cn_a", "600519", {"licence": "MIT"}, MON, ak=fake_ak(ak_rows([FRI], amount_unit=1)))
    assert vols(st)[FRI.isoformat()][0] == 1000


def test_akshare_cn_volume_without_amount_defaults_to_lots():
    assert sources.ak_cn_volume_unit([{"成交量": 10, "收盘": 5}]) == 100


def test_akshare_hk_volume_untouched():
    st = Store(":memory:")
    sources.akshare_daily(st, "hk", "00700", {"licence": "MIT"}, MON, ak=fake_ak(ak_rows([FRI])))
    assert vols(st, "hk", "00700")[FRI.isoformat()][0] == 1000


def test_akshare_matches_ths_after_fix():
    """同一天同一只票：AKShare（手）换算后和同花顺（股）一致。"""
    st = Store(":memory:")
    sources.akshare_daily(st, "cn_a", "600519", {"licence": "MIT"}, MON, ak=fake_ak(ak_rows([FRI], lots=1234)))
    a = vols(st)[FRI.isoformat()][0]
    env = bars_env(1)
    env["data"]["item"][0].update(date_ms=ths_finance._ms(FRI), volume=123400.0)
    ths_finance.ths_cn_daily(st, "cn_a", "600519", {}, MON, client(env))
    assert vols(st)[FRI.isoformat()] == (a, "ths_finance")


def seed_old(st):
    """旧代码留下的库：A 股 AKShare 是手，同花顺已经是股，港股 AKShare 是股。"""
    sources.ensure(st)
    for sym, day, vol, src, mkt in [("600519", "2026-07-01", 500, "akshare", "cn_a"),
                                    ("600519", "2026-12-23", 700, "akshare", "cn_a"),
                                    ("600519", "2026-12-24", 70000, "ths_finance", "cn_a"),
                                    ("510300", "2026-07-01", 9000, "akshare", "cn_a"),
                                    ("00700", "2026-07-01", 12345, "akshare", "hk")]:
        st.db.execute("INSERT INTO research_bars VALUES(?,?,?,?,?,?,?,?,?)", (mkt, sym, day, "1", "1", "1", "1", vol, src))


def test_migration_converts_only_old_akshare_a_share_rows_once():
    st = Store(":memory:")
    seed_old(st)
    assert sources.migrate_volume_to_shares(st)["rows"] == 3
    assert vols(st)["2026-07-01"] == (50_000, "akshare")
    assert vols(st)["2026-12-24"] == (70000, "ths_finance")
    assert vols(st, "cn_a", "510300")["2026-07-01"][0] == 900_000
    assert vols(st, "hk", "00700")["2026-07-01"][0] == 12345
    assert sources.migrate_volume_to_shares(st)["status"] == "already"          # repeatable
    assert vols(st)["2026-07-01"][0] == 50_000


def test_fetch_on_old_db_migrates_first_and_never_doubles():
    st = Store(":memory:")
    seed_old(st)
    ak = fake_ak(ak_rows([FRI]))
    sources.akshare_daily(st, "cn_a", "600519", {"licence": "MIT"}, MON, ak=ak)
    sources.akshare_daily(st, "cn_a", "600519", {"licence": "MIT"}, MON, ak=ak)
    v = vols(st)
    assert v["2026-07-01"][0] == 50_000 and v["2026-12-23"][0] == 70_000 and v[FRI.isoformat()][0] == 100_000


def test_refresh_reports_migration_once():
    st = Store(":memory:")
    seed_old(st)
    cfg = {"markets": {}, "sources": {}}
    assert sources.refresh(st, cfg, MON) == ["research_bars: A 股 AKShare 旧成交量 3 行由手换算成股"]
    assert sources.refresh(st, cfg, MON) == []


def test_revert_restores_only_untouched_rows():
    st = Store(":memory:")
    seed_old(st)
    sources.migrate_volume_to_shares(st)
    st.db.execute("UPDATE research_bars SET volume=71000, source='ths_finance' WHERE day='2026-12-23'")  # overwritten later
    out = sources.revert_volume_migration(st)
    assert out == {"status": "reverted", "rows": 2, "kept": 1}
    assert vols(st)["2026-07-01"][0] == 500 and vols(st)["2026-12-23"] == (71000, "ths_finance")
    assert sources.kv_get(st, sources.VOLUME_MIGRATION) is None
    assert sources.revert_volume_migration(st)["status"] == "not_applied"


def test_cli(tmp_path, capsys):
    db = tmp_path / "f.db"
    seed_old(Store(db))
    migrate_volume.main(["--db", str(db)])
    assert '"applied": false' in capsys.readouterr().out
    migrate_volume.main(["--db", str(db), "--apply"])
    assert '"rows": 3' in capsys.readouterr().out
    migrate_volume.main(["--db", str(db), "--check"])
    out = capsys.readouterr().out
    assert '"applied": true' in out and '"migrated_rows": 3' in out


# ------------------------------------------------------------------------------------------ ETF isolation
def test_one_symbol_failing_does_not_stop_the_others():
    """510300 是 ETF，同花顺 A 股接口可能不给；失败只记一行，600519 照常入库。"""
    st = Store(":memory:")
    bad = {"code": 1001, "message": "invalid thscode", "request_id": "x"}
    c = client(bad, bars_env(), stats_env(FRI), CAL)
    cfg = {"markets": {"cn_a": {"watch": ["510300", "600519"]}},
           "sources": {"ths_finance": {"enabled": True, "research_only": True, "licence": "t"}}}
    lines = sources.refresh(st, cfg, MON, libs={"ths_finance": c})
    assert lines[0] == "ths_finance cn_a 510300 ths_cn_daily: 失败 ThsError"
    assert lines[1] == "ths_finance cn_a 600519 ths_cn_daily: 3"
    assert lines[2:] == ["ths_finance limit_up: ok", "ths_finance calendar: ok"]
