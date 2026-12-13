"""AI endpoint client (OpenAI-compatible chat completions, e.g. the relay station the operator uses).

Settings live in a separate file only the service user can read (default /opt/fanren/data/secrets.json,
mode 600), written by the settings page; the key is never shown back, logged, or put in the database.
Every call is counted against a daily budget and logged (without the prompt) in ``ai_calls``.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from ..store import Store

SECRETS = Path(os.environ.get("FANREN_SECRETS", "/opt/fanren/data/secrets.json"))
FIELDS = ("ai_base_url", "ai_model", "ai_key", "ai_daily_calls",
          "mail_host", "mail_port", "mail_user", "mail_pass", "mail_from", "mail_to")


DEFAULT_DAILY_CALLS = 5000    # runaway guard only (normal day ~105 calls); hourly cap and trading reserve in config/team.toml [budget]


class AIError(RuntimeError):
    pass


def _cap_check(db, now: datetime, market: str, role: str, day_limit: int) -> None:
    """Runaway-safety caps per hour and per day. Part of each is kept for trading decisions, so a
    research loop gone wrong is stopped while desk meetings can still run; the total stops everything."""
    try:
        from .roster import caps, layer_of
        c = caps(day_limit)
        layer = layer_of(market, role)
    except (OSError, ValueError, KeyError):
        c, layer = dict(day=day_limit, hour=0, reserve_day=0, reserve_hour=0), "trading"
    hour_ago = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    used_h = db.execute("SELECT count(*) FROM ai_calls WHERE ts>?", (hour_ago,)).fetchone()[0]
    if c["hour"] and used_h >= c["hour"]:
        raise AIError(f"最近一小时 AI 调用已到安全上限 {c['hour']}")
    if layer == "research":
        used_d = db.execute("SELECT count(*) FROM ai_calls WHERE day=?", (now.date().isoformat(),)).fetchone()[0]
        if used_d >= c["day"] - c["reserve_day"] or (c["hour"] and used_h >= c["hour"] - c["reserve_hour"]):
            raise AIError("研究类 AI 调用已到上限（剩下的额度留给交易决策）")


LAYER_ZH = {"trading": "交易决策", "research": "研究与早会"}


def load_settings(path: Path = SECRETS) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_settings(new: dict, path: Path = SECRETS) -> dict:
    """Merge: an empty field keeps the old value (so the key never has to be shown to be kept)."""
    cur = load_settings(path)
    for k in FIELDS:
        v = str(new.get(k, "")).strip()
        if v:
            cur[k] = v
    if "ai_daily_calls" in cur and not str(cur["ai_daily_calls"]).isdigit():
        raise ValueError("每日调用上限必须是整数")
    if "mail_port" in cur and not str(cur["mail_port"]).isdigit():
        raise ValueError("发信端口必须是整数")
    if cur.get("ai_base_url") and not cur["ai_base_url"].startswith("https://"):
        raise ValueError("接口地址必须以 https:// 开头")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return cur


def public_view(s: dict) -> dict:
    key = s.get("ai_key", "")
    mail = {k: s.get(k, "") for k in ("mail_host", "mail_port", "mail_user", "mail_from", "mail_to")}
    mail["mail_pass"] = "已填" if s.get("mail_pass") else "未填"
    return {**mail, "ai_base_url": s.get("ai_base_url", ""), "ai_model": s.get("ai_model", ""),
            "ai_daily_calls": s.get("ai_daily_calls", str(DEFAULT_DAILY_CALLS)),
            "ai_key": ("已填（尾号 " + key[-4:] + "）") if len(key) >= 8 else ("已填" if key else "未填")}


SCHEMA = """CREATE TABLE IF NOT EXISTS ai_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, day TEXT NOT NULL, market TEXT NOT NULL,
  role TEXT NOT NULL, model TEXT NOT NULL, ok INTEGER NOT NULL, tokens INTEGER, detail TEXT NOT NULL DEFAULT ''
)"""


@dataclass
class AIClient:
    store: Store
    settings: Optional[dict] = None
    opener: object = None              # tests inject a fake with .open(request, timeout)
    timeout: float = 60.0

    def __post_init__(self):
        self.store.db.execute(SCHEMA)
        if self.settings is None:
            self.settings = load_settings()

    @property
    def configured(self) -> bool:
        s = self.settings or {}
        return bool(s.get("ai_base_url") and s.get("ai_model") and s.get("ai_key"))

    def calls_today(self) -> int:
        day = datetime.now(timezone.utc).date().isoformat()
        return self.store.db.execute("SELECT count(*) FROM ai_calls WHERE day=?", (day,)).fetchone()[0]

    def chat_json(self, system: str, user: str, market: str, role: str) -> dict:
        """One chat call that must answer a JSON object. Raises AIError on any failure."""
        if not self.configured:
            raise AIError("AI 未配置")
        limit = int(self.settings.get("ai_daily_calls", DEFAULT_DAILY_CALLS))
        url = self.settings["ai_base_url"].rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        body = json.dumps({"model": self.settings["ai_model"], "temperature": 0.2,
                           "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                              "Authorization": "Bearer " + self.settings["ai_key"]})
        now = datetime.now(timezone.utc)
        with self.store.tx() as db:
            if db.execute("SELECT count(*) FROM ai_calls WHERE day=?", (now.date().isoformat(),)).fetchone()[0] >= limit:
                raise AIError(f"今日 AI 调用已到上限 {limit}")
            _cap_check(db, now, market, role, limit)
            call_id = db.execute("INSERT INTO ai_calls(ts,day,market,role,model,ok,detail) VALUES(?,?,?,?,?,0,?)",
                                 (now.isoformat(timespec="seconds"), now.date().isoformat(), market, role,
                                  self.settings["ai_model"], "等待回执")).lastrowid
        ok, tokens, detail = False, None, ""
        try:
            opener = self.opener or urllib.request.build_opener()
            with opener.open(req, timeout=self.timeout) as r:
                payload = json.loads(r.read().decode("utf-8", "replace"))
            tokens = (payload.get("usage") or {}).get("total_tokens")
            text = payload["choices"][0]["message"]["content"]
            out = parse_json(text)
            ok = True
            return out
        except urllib.error.HTTPError as e:
            detail = f"HTTP {e.code}"
            raise AIError(detail) from e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            detail = f"网络 {type(e).__name__}"
            raise AIError(detail) from e
        except (KeyError, IndexError, TypeError, ValueError) as e:
            detail = f"回答格式不对 {type(e).__name__}"
            raise AIError(detail) from e
        finally:
            self.store.db.execute("UPDATE ai_calls SET ok=?,tokens=?,detail=? WHERE id=?",
                                  (int(ok), tokens, detail, call_id))


def parse_json(text: str) -> dict:
    """Take the first JSON object in the answer (models sometimes wrap it in ``` fences)."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object")
    out = json.loads(m.group(0))
    if not isinstance(out, dict):
        raise ValueError("not an object")
    return out
