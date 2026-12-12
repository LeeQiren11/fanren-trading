from datetime import timedelta

import pytest

from fanren.data import futures
from fanren.store import Store
from fanren.trading.futures_desk import FuturesDesk, load_paper, real_feed
from test_v15_restart import NOW, desk, seed


def test_continuous_data_is_observation_only(monkeypatch):
    cfg = load_paper()
    feed = real_feed("comex", cfg)
    runner = FuturesDesk(Store(), "comex", feed, cfg)
    assert runner.traded("MGC") is None
    with pytest.raises(futures.SourceError):
        feed.contract_1h("MGC")

    cfg["comex"]["delivery_months"]["MGC"] = "MGC2702"
    calls = []
    monkeypatch.setattr(futures, "comex_bars", lambda ticker, *args: calls.append(ticker) or [])
    feed = real_feed("comex", cfg)
    assert FuturesDesk(Store(), "comex", feed, cfg).traded("MGC") == "MGC2702"
    feed.signal_1h("MGC")
    feed.contract_1h("MGC2702")
    assert calls == ["GC=F", "MGCG27.CMX"]
    with pytest.raises(futures.SourceError, match="identity"):
        futures.parse_yahoo({"chart":{"result":[{"meta":{"symbol":"GC=F"}}]}},
                            "MGCG27.CMX", timedelta(hours=1))


def test_stale_quotes_block_queued_entry(tmp_path):
    store = Store(tmp_path / "stale.db")
    seed(store)
    assert "stale" in desk(store).cycle(NOW + timedelta(hours=2))
    assert not store.load_fills("futures_cn", "shadow")
    assert not store.get("pending:futures_cn")
    assert store.get("feed_health:futures_cn")["ok"] is False
