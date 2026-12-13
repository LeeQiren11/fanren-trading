import json
import threading
import urllib.request
from datetime import date

from fanren.ai.client import AIClient
from fanren.desk.server import serve
from fanren.selection import funnel, jobs, team
from fanren.store import Store
from tests.test_selection_portfolio import seed, us_plugin
from tests.test_selection_team import SET, Opener, cfg

D = date(2026, 6, 30)


def test_empty_store_gives_three_empty_markets_without_writing():
    s = Store()
    out = funnel.funnel(s)
    assert [m["market"] for m in out["markets"]] == ["cn_a", "hk", "us"]
    us = out["markets"][2]
    assert us["pool"]["passed"] is None and us["scores"]["count"] == 0 and us["ai"]["names"] == {}
    assert us["shadow"] is True and us["list_key"] == "selection:shadow_universe:us"
    assert us["book"]["nav"] == 150000 and out["ai_budget"]["today"] == 0
    assert len(out["seats"]["ai"]) == 16
    assert s.db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'sel_%'").fetchall() == []


def test_funnel_follows_a_name_from_pool_to_book():
    s = Store()
    seed(s)
    s.put("selection:gates:us", {"ep": {"all_passed": True, "decay": None, "tier": "观察",
                                         "gates": [{"code": "G1", "name": "样本", "passed": True}], "baselines": {}}})
    jobs.run_day(s, us_plugin(), "us", D, research_only=set())
    team.review_market(s, AIClient(s, dict(SET), Opener()), cfg(), "us", D)
    us = funnel.market(s, "us")
    assert us["pool"]["passed"] == 12 and us["scores"]["proven"] is True and len(us["scores"]["top"]) == 12
    assert us["gates"][0]["factor"] == "ep" and us["gates"][0]["failed"] == []
    assert us["ai"]["counts"]["veto"] == 2 and us["ai"]["names"]["S03"]["seat"] == "财务排雷员·us"
    assert len(us["portfolio"]["weights"]) == 12 and us["book"]["holdings"] == 12
    out = funnel.funnel(s)
    assert out["ai_budget"]["today"] == 49 and out["ai_budget"]["per_day"] == 400


def test_desk_route_serves_the_funnel():
    srv = serve(Store(), port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/selection/funnel") as r:
            body = json.load(r)
        assert [m["market"] for m in body["markets"]] == ["cn_a", "hk", "us"]
    finally:
        srv.shutdown()
