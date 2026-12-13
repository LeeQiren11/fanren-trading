"""Desk web server (standard library). Binds 127.0.0.1 only; reach it through the SSH tunnel.

    python3 -m fanren.desk.server --db /opt/fanren/data/fanren.db --port 8090
    python3 -m fanren.desk.server --demo          # fills an in-memory store with demo data
"""
from __future__ import annotations

import argparse
import gzip
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..store import Store
from . import queries, saxo_feed, snapshot

PAGE = (Path(__file__).parent / "page.html").read_bytes()


class _Cache:
    def __init__(self, store: Store, ttl: float = 4.0, demo: bool = False):
        self.store, self.ttl, self.at, self.body, self.demo = store, ttl, 0.0, b"", demo
        self.lock = threading.Lock()

    def get(self) -> bytes:
        with self.lock:
            if time.monotonic() - self.at > self.ttl:
                snap = snapshot.build(self.store)
                snap["demo"] = self.demo
                self.body = gzip.compress(snapshot.to_json(snap))
                self.at = time.monotonic()
            return self.body


def make_handler(cache: _Cache, board: saxo_feed.SaxoBoard | None = None):
    sim = board or saxo_feed.SaxoBoard()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, body: bytes, ctype: str, gz: bool = False):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if gz:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, payload: dict, status: int = 200):
            body = snapshot.to_json(payload)
            if status != 200:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self._send(body, "application/json; charset=utf-8")

        def _query(self) -> dict[str, list[str]]:
            raw = self.path.split("?", 1)[1] if "?" in self.path else ""
            return urllib.parse.parse_qs(raw, max_num_fields=8, keep_blank_values=True)

        def _saxo_search(self):
            q = self._query()
            words = (q.get("keywords") or [""])[0].strip()
            asset = (q.get("asset") or [""])[0].strip()
            try:
                top = int((q.get("top") or ["12"])[0])
            except ValueError:
                self._json({"available": False, "reason": "invalid page size"}, 400)
                return
            if not 1 <= top <= 50 or len(words) > 64 or len(asset) > 32:
                self._json({"available": False, "reason": "invalid search request"}, 400)
                return
            if not words and not asset:
                self._json({"available": False, "reason": "search needs keywords or asset type"}, 400)
                return
            result = saxo_feed.search(sim.root, sim.config, sim.token, words or None,
                                      [asset] if asset else None, top)
            self._json(result)

        def _saxo_details(self):
            q = self._query()
            raw, asset = (q.get("uic") or [""])[0], (q.get("asset") or [""])[0]
            if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
                self._json({"available": False, "reason": "invalid uic"}, 400)
                return
            self._json(saxo_feed.details(sim.root, sim.config, sim.token, int(raw), asset))

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html", "/biz", "/neon"):
                self._send(PAGE, "text/html; charset=utf-8")
            elif path == "/api/snapshot":
                self._send(cache.get(), "application/json; charset=utf-8", gz=True)
            elif path == "/api/saxo":
                self._json(sim.snapshot())
            elif path == "/api/saxo/instruments":
                self._saxo_search()
            elif path == "/api/saxo/instrument":
                self._saxo_details()
            elif path == "/api/health/markets":
                self._send(snapshot.to_json(queries.market_health(cache.store)), "application/json; charset=utf-8")
            elif path == "/api/team":
                self._send(snapshot.to_json(queries.team_roster()), "application/json; charset=utf-8")
            elif path == "/api/reconciliation":
                self._send(snapshot.to_json(queries.reconciliations(cache.store)), "application/json; charset=utf-8")
            elif path.startswith("/api/decisions/"):
                raw = path.removeprefix("/api/decisions/")
                result = None
                if raw.isascii() and raw.isdigit() and len(raw) <= 19 and int(raw) < 2**63:
                    result = queries.decision(cache.store, int(raw))
                if result is None:
                    self.send_error(404)
                else:
                    self._send(snapshot.to_json(result), "application/json; charset=utf-8")
            elif path == "/api/selection/funnel":
                from ..selection import funnel
                self._send(snapshot.to_json(funnel.funnel(cache.store)), "application/json; charset=utf-8")
            elif path == "/healthz":
                self._send(b"ok", "text/plain")
            else:
                self.send_error(404)
    return H


def serve(store: Store, host: str = "127.0.0.1", port: int = 8090, demo: bool = False,
          board: saxo_feed.SaxoBoard | None = None) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("the desk only listens on localhost; use the SSH tunnel")
    if demo and board is None:
        board = saxo_feed.SaxoBoard(reader=lambda: saxo_feed.unavailable("演示模式不连接券商"))
    return ThreadingHTTPServer((host, port), make_handler(_Cache(store, demo=demo), board))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--demo", action="store_true")
    a = ap.parse_args()
    if a.demo:
        from .demo import demo_store
        store = demo_store()
    else:
        store = Store(a.db)
    srv = serve(store, port=a.port, demo=a.demo)
    print(f"desk on http://127.0.0.1:{a.port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
