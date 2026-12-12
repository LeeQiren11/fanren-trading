"""Settings page (127.0.0.1:8091, through the SSH tunnel only): the operator types the AI relay
address, model name and key here. The key is write-only: the page shows only whether it is set and
its last 4 characters. Nothing here is ever sent to the chat or stored in the database.

    python3 -m fanren.desk.settings --port 8091
"""
from __future__ import annotations

import argparse
import html
import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..ai import client as ai
from ..store import Store

PAGE = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>凡人修仙交易系统 · 设置</title>
<style>body{{background:#05070d;color:#d8e2ff;font:15px/1.6 "PingFang SC","Microsoft YaHei",system-ui;max-width:640px;margin:40px auto;padding:0 20px}}
h1{{color:#38e1ff;font-size:22px}} label{{display:block;margin:14px 0 4px;color:#7d8bb0}}
input{{width:100%;box-sizing:border-box;padding:9px 11px;background:#0b1020;border:1px solid #1b2440;color:#d8e2ff;border-radius:8px;font:inherit}}
button{{margin-top:18px;margin-right:8px;padding:9px 18px;border-radius:8px;border:1px solid #38e1ff;background:none;color:#38e1ff;font:inherit;cursor:pointer}}
.msg{{margin-top:16px;padding:10px 12px;border-radius:8px;background:#0b1020;border:1px solid #1b2440}} .sub{{color:#7d8bb0;font-size:13px}}</style></head>
<body><h1>凡人修仙交易系统 · 设置</h1><p class="sub">只能在本机（SSH 隧道）打开。密钥只写不读：留空表示保持原值。</p>
<form method="post" action="/save">
<label>AI 接口地址（中转站的 base URL，https:// 开头）</label><input name="ai_base_url" value="{ai_base_url}" placeholder="https://example.com/v1">
<label>模型名</label><input name="ai_model" value="{ai_model}" placeholder="例如 deepseek-chat">
<label>密钥（当前：{ai_key}）</label><input name="ai_key" type="password" autocomplete="off" placeholder="留空=不改">
<label>每天最多调用次数</label><input name="ai_daily_calls" value="{ai_daily_calls}">
<h2 style="color:#38e1ff;font-size:17px;margin-top:28px">早报邮件（投研团队报告在最前）</h2>
<label>SMTP 服务器</label><input name="mail_host" value="{mail_host}" placeholder="例如 smtp.qq.com">
<label>端口（465 = SSL，587 = STARTTLS）</label><input name="mail_port" value="{mail_port}" placeholder="465">
<label>发信账号</label><input name="mail_user" value="{mail_user}">
<label>发信授权码（当前：{mail_pass}）</label><input name="mail_pass" type="password" autocomplete="off" placeholder="留空=不改">
<label>发件人</label><input name="mail_from" value="{mail_from}">
<label>收件人（多个用逗号隔开）</label><input name="mail_to" value="{mail_to}">
<button type="submit">保存</button></form>
<form method="post" action="/test"><button type="submit">测试连接（用 1 次调用）</button></form>
{msg}</body></html>"""


def render(msg: str = "") -> bytes:
    v = {k: html.escape(str(x)) for k, x in ai.public_view(ai.load_settings()).items()}
    box = f'<div class="msg">{html.escape(msg)}</div>' if msg else ""
    return PAGE.format(msg=box, **v).encode()


def make_handler(store: Store):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
            host = urllib.parse.urlsplit(origin).hostname
            return host in ("localhost", "127.0.0.1", None) and (not origin or host is not None)

        def do_GET(self):
            if self.path.split("?")[0] == "/":
                self._send(render())
            else:
                self._send(b"not found", 404)

        def do_POST(self):
            if not self._same_origin():
                return self._send(b"forbidden", 403)
            n = min(int(self.headers.get("Content-Length") or 0), 10_000)
            form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
            if self.path == "/save":
                try:
                    ai.save_settings(form)
                    msg = "已保存。交易服务下一次检查时生效。"
                except ValueError as e:
                    msg = f"没保存：{e}"
            elif self.path == "/test":
                try:
                    out = ai.AIClient(store).chat_json("只回答 JSON。", '回答 {"ok": true}', "settings", "test")
                    msg = "连接正常：" + json.dumps(out, ensure_ascii=False)[:100]
                except ai.AIError as e:
                    msg = f"连接失败：{e}"
            else:
                return self._send(b"not found", 404)
            self._send(render(msg))
    return H


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    ap.add_argument("--port", type=int, default=8091)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(Store(a.db)))
    print(f"settings on http://127.0.0.1:{a.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
