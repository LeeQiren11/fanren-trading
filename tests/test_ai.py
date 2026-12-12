import json
import os
import threading
import urllib.request
from pathlib import Path

import pytest

from fanren.ai import client as ai
from fanren.ai.futures_team import make_reviewer
from fanren.store import Store


class FakeResp:
    def __init__(self, body): self.body = body
    def read(self): return self.body
    def __enter__(self): return self
    def __exit__(self, *a): pass


class FakeOpener:
    def __init__(self, answer): self.answer, self.reqs = answer, []
    def open(self, req, timeout=None):
        self.reqs.append(req)
        if isinstance(self.answer, Exception):
            raise self.answer
        return FakeResp(json.dumps({"choices": [{"message": {"content": self.answer}}],
                                    "usage": {"total_tokens": 42}}).encode())


SET = {"ai_base_url": "https://relay.example/v1", "ai_model": "m", "ai_key": "sk-secret-1234", "ai_daily_calls": "2"}
PROP = {"setup": "donchian@1h", "symbol": "au2702", "side": 1, "close": "612", "stop": "609", "team": "1H 团队"}


def test_settings_merge_keeps_key_and_is_private(tmp_path: Path):
    p = tmp_path / "s.json"
    ai.save_settings(SET, p)
    ai.save_settings({"ai_model": "m2", "ai_key": ""}, p)
    s = ai.load_settings(p)
    assert s["ai_key"] == "sk-secret-1234" and s["ai_model"] == "m2"
    assert oct(os.stat(p).st_mode)[-3:] == "600"
    assert "secret" not in json.dumps(ai.public_view(s)) and "1234" in ai.public_view(s)["ai_key"]
    with pytest.raises(ValueError):
        ai.save_settings({"ai_base_url": "http://plain"}, p)


def test_review_approve_with_bear_case_full_size():
    store = Store()
    op = FakeOpener('```json\n{"approve": true, "size": 1, "thesis": "突破", "bear_case": "美元走强", "invalidation": "跌回 610 下方", "invalid_price": 610, "horizon_h": 24, "confidence": 0.6}\n```')
    rv = make_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=op))
    ok, note, size = rv(PROP)
    assert ok and size == 1.0 and "美元走强" in note
    req = op.reqs[0]
    assert req.full_url == "https://relay.example/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer sk-secret-1234"
    row = store.db.execute("SELECT ok, tokens, detail FROM ai_calls").fetchone()
    assert row == (1, 42, "")


def test_review_missing_bear_case_halves_and_veto_respected():
    store = Store()
    rv = make_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=FakeOpener('{"approve": true, "size": 1}')))
    assert rv(PROP)[2] == 0.5
    rv = make_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=FakeOpener('{"approve": false, "bear_case": "x"}')))
    assert rv(PROP)[0] is False


def test_review_failure_and_budget_fall_back_to_half():
    store = Store()
    import urllib.error
    rv = make_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=FakeOpener(urllib.error.URLError("down"))))
    ok, note, size = rv(PROP)
    assert ok and size == 0.5 and "AI 不可用" in note
    rv(PROP)
    ok, note, size = rv(PROP)                  # 2 calls logged today = budget used up
    assert "上限" in note and size == 0.5


def test_review_unconfigured_rules_only():
    store = Store()
    ok, note, size = make_reviewer(store, "futures_cn", ai.AIClient(store, {}))(PROP)
    assert ok and size == 1.0 and "未配置" in note


def test_settings_page_save_and_origin(tmp_path: Path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from fanren.desk import settings
    path = tmp_path / "secrets.json"
    monkeypatch.setattr(ai, "SECRETS", path)
    monkeypatch.setattr(ai.load_settings, "__defaults__", (path,))
    monkeypatch.setattr(ai.save_settings, "__defaults__", (path,))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), settings.make_handler(Store()))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        data = "ai_base_url=https%3A%2F%2Fr.example%2Fv1&ai_model=m&ai_key=sk-abcdefgh9999&ai_daily_calls=50".encode()
        page = urllib.request.urlopen(urllib.request.Request(base + "/save", data=data,
                                      headers={"Origin": base})).read().decode()
        assert "已保存" in page and "9999" in page and "sk-abcdefgh" not in page
        assert ai.load_settings(path)["ai_key"] == "sk-abcdefgh9999"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(urllib.request.Request(base + "/save", data=data,
                                   headers={"Origin": "https://evil.example"}))
    finally:
        srv.shutdown()


@pytest.mark.parametrize("approve,size", [("false", 1), (True, 2), (True, True)])
def test_invalid_manager_response_cannot_authorize(approve, size):
    store = Store()
    answer = json.dumps(dict(approve=approve, size=size, bear_case="risk", invalidation="level"))
    review = make_reviewer(store, "futures_cn", ai.AIClient(store, dict(SET), opener=FakeOpener(answer)))
    assert review(PROP)[0] is False
    assert not store.db.execute("SELECT id FROM theses").fetchall()


def test_required_manager_missing_or_timed_out_denies():
    store = Store()
    absent = make_reviewer(store, "futures_cn", ai.AIClient(store, {}), policy="required")
    assert absent(PROP)[0] is False
    client = ai.AIClient(store, dict(SET), opener=FakeOpener(TimeoutError()))
    assert not make_reviewer(store, "futures_cn", client, policy="required")(PROP)[0]
    assert make_reviewer(store, "futures_cn", client, policy="rules")(PROP)[2] == 1
    assert client.calls_today() == 1
