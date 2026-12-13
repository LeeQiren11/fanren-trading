"""Morning meeting (早会), learning material, morning mail and the X draft.

Every A-share trading day after the research desk has run (config/research.toml [schedule]):
1. the meeting record: the AI research team reports FIRST, then each market's state (latest equity,
   today's jobs) and the practice book. Saved in ``meetings``;
2. learning material: the research report alone (no account numbers) as ``<data>/learning/<day>.md``
   plus an index, for anyone to read and learn from;
3. the morning mail (subject 凡人修仙早报): the meeting record, research first. Sent by SMTP only when
   the settings page has the mail_* fields; otherwise it waits in the ``outbox`` as ``held``;
4. the X post: the team's short Chinese / English summary becomes one post of the daily thread. The X
   account is not decided yet, so nothing is posted from here: the draft waits in the outbox with
   status ``needs_account`` until [outputs].x_account is set, then ``ready`` for whichever poster is
   chosen (``python -m fanren.research.morning x-ready`` prints it; ``x-mark`` records the post id).
"""
from __future__ import annotations

import argparse
import json
import smtplib
import ssl
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

from ..store import Store
from . import desk, sources

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
  day TEXT NOT NULL, kind TEXT NOT NULL, created TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(day, kind)
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, channel TEXT NOT NULL, account TEXT NOT NULL DEFAULT '',
  subject TEXT NOT NULL DEFAULT '', body TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL,
  sent TEXT, ref TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '', UNIQUE(day, channel)
);
"""
MAIL_FIELDS = ("mail_host", "mail_port", "mail_user", "mail_pass", "mail_from", "mail_to")


def ensure(store: Store) -> None:
    store.db.executescript(SCHEMA)
    desk.ensure(store)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def markets_section(store: Store, day: date) -> list[str]:
    out = ["## 二、各市场情况", ""]
    for m, zh in desk.MARKET_ZH.items():
        eq = store.db.execute("SELECT day, equity FROM equity WHERE market=? ORDER BY day DESC LIMIT 1", (m,)).fetchone()
        jobs = store.db.execute("SELECT job, status FROM job_runs WHERE job LIKE ? AND run_day>=? ORDER BY job",
                                (m + ".%", (day.fromordinal(day.toordinal() - 1)).isoformat())).fetchall()
        line = f"- **{zh}**：" + (f"权益 {eq[1]}（{eq[0]}）" if eq else "暂无权益记录")
        if jobs:
            line += "；任务 " + "，".join(f"{j.split('.', 1)[1]} {s}" for j, s in jobs)
        out.append(line)
    n = store.db.execute("SELECT count(*) FROM sqlite_master WHERE name='trials'").fetchone()[0]
    if n:
        rows = store.db.execute("SELECT market, tier, count(*) FROM trials GROUP BY market, tier ORDER BY market").fetchall()
        if rows:
            out += ["", "## 三、练习簿（八道关卡）", ""] + [f"- {desk.MARKET_ZH.get(m, m)} {t}：{k} 个" for m, t, k in rows]
    return out


def compose(store: Store, day: date) -> tuple[str, Optional[dict]]:
    rep = desk.latest(store, day, 1)
    head = [f"# 凡人修仙早会 {day}", "", "## 一、AI 投研团队汇报（第一个发言）", ""]
    if rep:
        body = rep["body"].split("\n", 1)[1].lstrip() if rep["body"].startswith("# ") else rep["body"]
        head += [body.replace("\n## ", "\n### "), ""]
    else:
        run = sources.kv_get(store, f"run:{day.isoformat()}") or {}
        head += [f"今天没有研究报告（{run.get('detail') or run.get('status') or '研究任务未运行'}）。", ""]
    from ..ai.meetings import section as team_section
    from ..ai.risk_events import section as events_section
    from ..ai.rules_lab import section as rules_section
    return "\n".join(head + events_section(store, day) + team_section(store, day) + rules_section(store, day)
                     + markets_section(store, day) + ["", "_模拟盘，只做研究和模拟，不构成投资建议。_"]), rep


def write_learning(data_dir: Path, folder: str, day: date, rep: dict) -> Path:
    root = data_dir / folder
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{day.isoformat()}.md"
    path.write_text(rep["body"] + "\n", encoding="utf-8")
    lines = ["# 凡人修仙 AI 投研团队 · 学习资料", "", "每天一份研究报告：每条结论都带证据编号，文末列出数据来源、许可证和取数时间。",
             "报告 7 天后按各市场锚定标的打分，战绩写在每份报告里。只做研究，不构成投资建议。", ""]
    for p in sorted(root.glob("????-??-??.md"), reverse=True)[:365]:
        first = next((l for l in p.read_text(encoding="utf-8").splitlines() if l.startswith("**总结论：**")), "")
        lines.append(f"- [{p.stem}]({p.name}) {first.removeprefix('**总结论：**').strip()}")
    (root / "index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _queue(store: Store, day: date, channel: str, body: str, status: str, subject: str = "", account: str = "") -> None:
    store.db.execute("INSERT INTO outbox(day,channel,account,subject,body,status,created) VALUES(?,?,?,?,?,?,?) "
                     "ON CONFLICT(day,channel) DO UPDATE SET account=excluded.account, subject=excluded.subject, "
                     "body=excluded.body, status=excluded.status WHERE outbox.sent IS NULL",
                     (day.isoformat(), channel, account, subject, body, status, _now()))


def send_mail(store: Store, day: date, settings: dict, smtp_factory=None) -> str:
    row = store.db.execute("SELECT id, subject, body, status FROM outbox WHERE day=? AND channel='email'",
                           (day.isoformat(),)).fetchone()
    if not row or row[3] == "sent":
        return "无需发送"
    oid, subject, body, _ = row
    if not all(settings.get(k) for k in MAIL_FIELDS):
        store.db.execute("UPDATE outbox SET status='held', detail='设置页未填发信信息' WHERE id=?", (oid,))
        return "发信未配置，早报留在发件箱"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, settings["mail_from"], settings["mail_to"]
    msg.set_content(body)
    try:
        port = int(settings["mail_port"])
        if smtp_factory:
            srv = smtp_factory(settings["mail_host"], port)
        elif port == 465:
            srv = smtplib.SMTP_SSL(settings["mail_host"], port, context=ssl.create_default_context(), timeout=30)
        else:
            srv = smtplib.SMTP(settings["mail_host"], port, timeout=30)
            srv.starttls(context=ssl.create_default_context())
        with srv:
            srv.login(settings["mail_user"], settings["mail_pass"])
            srv.send_message(msg)
    except (OSError, smtplib.SMTPException, ValueError) as e:
        store.db.execute("UPDATE outbox SET status='failed', detail=? WHERE id=?", (type(e).__name__, oid))
        return f"发信失败 {type(e).__name__}"
    store.db.execute("UPDATE outbox SET status='sent', sent=? WHERE id=?", (_now(), oid))
    return "早报已发出"


def meeting(store: Store, data_dir: Path, cfg: dict, day: date, settings: Optional[dict] = None, smtp_factory=None) -> str:
    ensure(store)
    body, rep = compose(store, day)
    store.db.execute("INSERT OR REPLACE INTO meetings VALUES(?,?,?,?)", (day.isoformat(), "morning", _now(), body))
    out = ["早会已记录"]
    outs = cfg.get("outputs") or {}
    if rep:
        write_learning(data_dir, outs.get("learning_dir", "learning"), day, rep)
        out.append("学习资料已更新")
        if rep["x_zh"] or rep["x_en"]:
            account = str(outs.get("x_account") or "")
            post = json.dumps({"zh": rep["x_zh"], "en": rep["x_en"], "position": "after_morning_brief"}, ensure_ascii=False)
            _queue(store, day, "x", post, "ready" if account else "needs_account", account=account)
            out.append("X 草稿" + ("待发" if account else "已生成（X 账号未定，不发）"))
    if outs.get("email", True):
        _queue(store, day, "email", body, "pending", subject=f"凡人修仙早报 {day}（投研团队报告在最前）")
        if settings is None:
            from ..ai.client import load_settings
            settings = load_settings()
        out.append(send_mail(store, day, settings, smtp_factory))
    return "；".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("x-ready", "x-mark", "show"))
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    ap.add_argument("--id", type=int)
    ap.add_argument("--post-id", default="")
    ap.add_argument("--day")
    a = ap.parse_args()
    store = Store(a.db)
    ensure(store)
    if a.cmd == "x-ready":
        rows = store.db.execute("SELECT id, day, account, body FROM outbox WHERE channel='x' AND status='ready' "
                                "ORDER BY day").fetchall()
        print(json.dumps([{"id": i, "day": d, "account": acc, **json.loads(b)} for i, d, acc, b in rows], ensure_ascii=False))
    elif a.cmd == "x-mark":
        n = store.db.execute("UPDATE outbox SET status='sent', sent=?, ref=? WHERE id=? AND channel='x' AND status='ready'",
                             (_now(), a.post_id[:64], a.id)).rowcount
        print("已记录" if n else "没有这条待发草稿")
    else:
        day = a.day or store.db.execute("SELECT max(day) FROM meetings").fetchone()[0]
        r = store.db.execute("SELECT body FROM meetings WHERE day=? AND kind='morning'", (day,)).fetchone()
        print(r[0] if r else "没有早会记录")


if __name__ == "__main__":
    main()
