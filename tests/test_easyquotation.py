"""easyquotation-protocol fallback quotes. Fixtures are recorded responses; tests never hit the network."""
from __future__ import annotations

from datetime import date
from pathlib import Path

from fanren.data import easyquotation as eq
from fanren.data.http import SourceError
from fanren.selection import feeds, pit
from fanren.store import Store

from test_selection_feeds import Clock, FakeAK, S, cn_tables, hk_tables

FIX = Path(__file__).resolve().parent / "fixtures" / "easyquotation"
DAY = date(2026, 12, 31)


def _body(name: str) -> bytes:
    return (FIX / name).read_bytes()


class FixtureClient:
    def __init__(self, mapping: dict[str, bytes], fail: Exception | None = None):
        self.mapping = mapping
        self.fail = fail
        self.calls: list[str] = []

    def get(self, url, params=None, headers=None):
        self.calls.append(url)
        if self.fail:
            raise self.fail
        for key, body in self.mapping.items():
            if key in url:
                return body
        raise SourceError(f"no fixture for {url}")


def test_tencent_maps_units_and_keeps_star_volume_in_shares():
    quotes = {q.symbol: q for q in eq.parse_tencent(_body("tencent_cn.gbk"))}
    mao = quotes["600519"]
    assert mao.close == 1568.0 and mao.prev == 1568.0
    assert mao.volume == 2_882_500          # 28825 lots * 100
    assert mao.amount == 4_513_419_388
    assert mao.mcap == 19601.28 * 100_000_000
    star = quotes["688981"]
    assert star.volume == 30_734_124        # STAR already shares; must not * 100
    assert star.day == DAY and not star.suspended
    chi = quotes["300750"]
    assert chi.volume == 42_873_200


def test_sina_volume_is_shares_and_amount_is_yuan():
    quotes = {q.symbol: q for q in eq.parse_sina(_body("sina_cn.gbk"))}
    assert quotes["600519"].volume == 2_882_499
    assert quotes["600519"].amount == 4_513_419_388.0
    assert quotes["000001"].volume == 140_657_732
    assert quotes["688981"].volume == 30_734_124
    assert quotes["000001"].name == "平安银行"


def test_hk_codes_are_five_digits_and_volume_is_shares():
    quotes = {q.symbol: q for q in eq.parse_hk(_body("tencent_hk.utf8"))}
    assert set(quotes) == {"00700", "00001", "09988"}
    tencent = quotes["00700"]
    assert tencent.close == 350.6 and tencent.prev == 352.8
    assert tencent.volume == 11_393_768
    assert tencent.amount == 3_980_608_732.420
    assert tencent.mcap == 31871.4968 * 100_000_000
    assert eq.hk_code("700") == "00700" and eq.hk_code("00700.HK") == "00700"


def test_suspended_and_zero_volume_are_not_given_a_made_up_volume():
    halt = {q.symbol: q for q in eq.parse_tencent(_body("tencent_halt.gbk"))}
    assert halt["600070"].suspended and halt["600070"].volume == 0
    assert halt["000638"].volume == 0
    sina = {q.symbol: q for q in eq.parse_sina(_body("sina_halt.gbk"))}
    assert sina["600070"].suspended and sina["600070"].volume == 0
    snaps, star_st, _st, stop, tidy = feeds.snaps_from_quotes(list(halt.values()))
    assert snaps == [] and "600070" in stop and "600070" in star_st
    assert "000004" in tidy
    empty = eq.parse_sina(_body("sina_empty.gbk"))
    assert empty == []


def test_cn_quotes_prefers_tencent_and_falls_back_to_sina_on_tencent_failure():
    client = FixtureClient({"qt.gtimg.cn": _body("tencent_cn.gbk"), "hq.sinajs.cn": _body("sina_cn.gbk")})
    quotes, src, errors = eq.cn_quotes(["600519", "000001", "688981"], client)
    assert src == "tencent" and not errors
    assert {q.symbol for q in quotes} >= {"600519", "000001", "688981"}
    assert all("qt.gtimg.cn" in u for u in client.calls)

    failing = FixtureClient({"hq.sinajs.cn": _body("sina_cn.gbk")}, fail=None)

    class Flip(FixtureClient):
        def get(self, url, params=None, headers=None):
            self.calls.append(url)
            if "qt.gtimg.cn" in url:
                raise SourceError("tencent timeout")
            return _body("sina_cn.gbk")

    quotes, src, errors = eq.cn_quotes(["600519"], Flip({}))
    assert src == "sina" and quotes[0].symbol == "600519"
    assert any("tencent timeout" in e for e in errors)


def test_network_failure_and_rate_limit_are_errors_not_empty_success():
    client = FixtureClient({}, fail=SourceError("hq.sinajs.cn: failed after 4 attempts: timed out"))
    quotes, src, errors = eq.cn_quotes(["600519"], client, prefer="sina")
    assert quotes == [] and src == "" and errors
    hk, hk_err = eq.hk_quotes(["00700"], client)
    assert hk == [] and hk_err


def test_stale_quote_date_is_rejected():
    quotes = eq.parse_tencent(_body("tencent_cn.gbk"))
    same, stale = eq.quotes_for_day(quotes, date(2026, 12, 30))
    assert same == [] and stale


def test_settings_default_keeps_easyquotation_off():
    s = feeds.settings()
    assert s["easyquotation"] is False


def _seed_cn(store):
    for code, name, board, exch in (
            ("600519", "贵州茅台", "main", "sse"),
            ("000001", "平安银行", "main", "szse"),
            ("688981", "中芯国际", "star", "sse"),
            ("300750", "宁德时代", "chinext", "szse"),
            ("600070", "*ST富润", "main", "sse")):
        pit.add_listing(store, "cn_a", code, date(2001, 1, 1), "CNY", "t", name=name,
                        exchange=exch, board=board, kind="common", lot_size=100)


def test_cn_feed_uses_easyquotation_only_after_primary_snapshots_fail():
    s = Store()
    _seed_cn(s)
    client = FixtureClient({"qt.gtimg.cn": _body("tencent_cn.gbk") + b"\n" + _body("tencent_halt.gbk")})
    ak = FakeAK(
        stock_zh_a_spot_em=RuntimeError("RemoteDisconnected: push2 rate limited"),
        stock_zh_a_spot_tx=RuntimeError("tencent akshare timeout"),
        index_zh_daily_sina=[{"date": DAY.isoformat(), "close": 3990.0}],
        stock_info_sh_name_code=[],
        stock_info_sz_name_code=[],
        stock_info_bj_name_code=[],
        stock_info_sh_delist=[],
        stock_info_sz_delist=[],
        stock_sector_spot=[],
        stock_financial_report_sina=[],
    )
    out = feeds.daily(s, "cn_a", DAY, ak=ak, s=S(easyquotation=True, statements_per_day=0),
                      sleep=lambda x: None, clock=Clock(), eq_client=client)
    p = pit.price_on(s, "cn_a", "600519", DAY)
    assert p is not None and p.close == 1568.0 and p.volume == 2_882_500
    star = pit.price_on(s, "cn_a", "688981", DAY)
    assert star is not None and star.volume == 30_734_124
    assert pit.price_on(s, "cn_a", "600070", DAY) is None
    assert pit.status_on(s, "cn_a", "600070", DAY) == {"star_st", "suspended"}
    assert any("easyquotation" in ln for ln in out["lines"])
    src = s.db.execute("SELECT source FROM sel_prices WHERE market='cn_a' AND symbol='600519'").fetchone()[0]
    assert src.startswith("easyquotation:")
    assert client.calls


def test_cn_feed_does_not_call_easyquotation_when_disabled_or_primary_works():
    client = FixtureClient({"qt.gtimg.cn": _body("tencent_cn.gbk")})
    s = Store()
    out = feeds.daily(s, "cn_a", date(2026, 6, 1), ak=FakeAK(**cn_tables()), s=S(easyquotation=True),
                      sleep=lambda x: None, clock=Clock(), eq_client=client)
    assert out["ok"] and client.calls == []
    s2 = Store()
    out = feeds.daily(s2, "cn_a", DAY, ak=FakeAK(stock_zh_a_spot_em=[]), s=S(easyquotation=False),
                      sleep=lambda x: None, clock=Clock(), eq_client=client)
    assert "快照取不到" in out["lines"][0] and client.calls == []


def test_hk_feed_falls_back_to_tencent_hkquote():
    s = Store()
    for code, name in (("00700", "腾讯控股"), ("00001", "长和"), ("09988", "阿里巴巴-W")):
        pit.add_listing(s, "hk", code, date(2004, 6, 16), "HKD", "t", name=name,
                        exchange="hkex", board="main", kind="common", lot_size=100)
    client = FixtureClient({"sqt.gtimg.cn": _body("tencent_hk.utf8")})
    t = hk_tables()
    t["stock_hk_spot_em"] = RuntimeError("push2 rate limited")
    out = feeds.daily(s, "hk", DAY, ak=FakeAK(**t), s=S(easyquotation=True),
                      sleep=lambda x: None, clock=Clock(), eq_client=client)
    p = pit.price_on(s, "hk", "00700", DAY)
    assert p is not None and p.close == 350.6 and p.volume == 11_393_768
    assert any("easyquotation" in ln for ln in out["lines"])
    assert client.calls and all("r_hk00700" in u or "r_hk00001" in u for u in client.calls)


def test_us_feed_does_not_use_easyquotation():
    client = FixtureClient({"qt.gtimg.cn": _body("tencent_cn.gbk")})
    out = feeds.daily(Store(), "us", DAY, ak=FakeAK(stock_us_spot_em=RuntimeError("push2")),
                      s=S(easyquotation=True), sleep=lambda x: None, clock=Clock(), eq_client=client)
    assert "快照取不到" in "".join(out["lines"]) and client.calls == []


def test_matcher_still_rejects_zero_volume():
    from decimal import Decimal
    from fanren.core.matcher import Bar as MatchBar, Order, Reject, match_bar
    from fanren.markets import load_market
    from fanren.markets.base import Instrument
    plugin = load_market("cn_a")
    inst = Instrument("600519", "cn_a")
    bar = MatchBar(Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), Decimal("10"), volume=0)
    got = match_bar(plugin, Order(inst, "buy", 100), bar)
    assert isinstance(got, Reject) and got.reason == "suspended"
