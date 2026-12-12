"""Saxo SIM-only OAuth/PKCE and read-only account discovery.

No trading endpoints are implemented. Credentials are read from a local file
under data/ (git-ignored); tokens are stored there with 0600 permissions.
Official docs:
- https://www.developer.saxo/openapi/learn/oauth-authorization-code-grant-pkce
- https://gateway.saxobank.com/sim/openapi/port/v1/accounts/me
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import http.server
import json
import os
import secrets
import socket
import ssl
import struct
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

SIM_AUTHORIZE = 'https://sim.logonvalidation.net/authorize'
SIM_TOKEN = 'https://sim.logonvalidation.net/token'
SIM_GATEWAY = 'https://gateway.saxobank.com/sim/openapi'
ACCOUNTS_PATH = '/port/v1/accounts/me'
UNRESERVED = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~')


class SaxoError(RuntimeError):
    """Reason-safe error: HTTP status or exception type only, never tokens or headers."""


MAX_RESPONSE = 1_048_576


def proxy_setting(env: dict | None = None) -> tuple[str, int] | None:
    raw = (env if env is not None else os.environ).get('FANREN_SAXO_PROXY', '')
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme != 'socks5h' or not parsed.hostname or parsed.port is None:
        raise SaxoError('invalid SOCKS5 proxy; expected socks5h://host:port')
    if parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise SaxoError('proxy credentials and paths are not supported')
    return parsed.hostname, parsed.port


@dataclass(frozen=True)
class AppConfig:
    app_key: str
    callback_path: str = '/saxo/callback'
    authorize_url: str = SIM_AUTHORIZE
    token_url: str = SIM_TOKEN
    gateway_base: str = SIM_GATEWAY
    gateway_ip: str | None = None

    @classmethod
    def load(cls, path: Path) -> 'AppConfig':
        raw = json.loads(path.read_text(encoding='utf-8'))
        if raw.get('mode') != 'SIM' or raw.get('allow_trading') is not False:
            raise SaxoError('only SIM with trading disabled is supported')
        key = raw.get('app_key')
        if not isinstance(key, str) or not key:
            raise SaxoError('missing app key')
        return cls(key, raw.get('callback_path', '/saxo/callback'), raw.get('authorize_url', SIM_AUTHORIZE),
                   raw.get('token_url', SIM_TOKEN), raw.get('gateway_base', SIM_GATEWAY),
                   raw.get('gateway_ip_override'))


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def new_verifier() -> str:
    return b64url(secrets.token_bytes(32))


def challenge(verifier: str) -> str:
    if not 43 <= len(verifier) <= 128 or any(c not in UNRESERVED for c in verifier):
        raise SaxoError('invalid PKCE verifier')
    return b64url(hashlib.sha256(verifier.encode('ascii')).digest())


def authorize_url(cfg: AppConfig, redirect_uri: str, state: str, verifier: str) -> str:
    query = urllib.parse.urlencode({
        'response_type': 'code', 'client_id': cfg.app_key, 'state': state,
        'redirect_uri': redirect_uri, 'code_challenge': challenge(verifier),
        'code_challenge_method': 'S256'})
    return cfg.authorize_url + '?' + query


def _recv_exact(sock, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        part = sock.recv(size - len(chunks))
        if not part:
            raise SaxoError('SOCKS5 ConnectionError')
        chunks.extend(part)
    return bytes(chunks)


def _socks5_socket(proxy: tuple[str, int], host: str, port: int, timeout: int = 20):
    """Open a SOCKS5 stream to host:port; the proxy performs DNS resolution."""
    sock = socket.create_connection(proxy, timeout=timeout)
    try:
        sock.sendall(b'\x05\x01\x00')
        if _recv_exact(sock, 2) != b'\x05\x00':
            raise SaxoError('SOCKS5 negotiation rejected')
        domain = host.encode('idna')
        if not 1 <= len(domain) <= 255:
            raise SaxoError('invalid proxy destination')
        sock.sendall(b'\x05\x01\x00\x03' + bytes([len(domain)]) + domain + struct.pack('!H', port))
        reply = _recv_exact(sock, 4)
        if reply[0] != 5 or reply[1] != 0:
            raise SaxoError(f'SOCKS5 HTTP {reply[1]}')
        kind = reply[3]
        if kind == 1:
            _recv_exact(sock, 4)
        elif kind == 3:
            _recv_exact(sock, _recv_exact(sock, 1)[0])
        elif kind == 4:
            _recv_exact(sock, 16)
        else:
            raise SaxoError('SOCKS5 invalid address type')
        _recv_exact(sock, 2)
        return sock
    except (OSError, ValueError):
        sock.close()
        raise SaxoError('SOCKS5 ConnectionError') from None
    except Exception:
        sock.close()
        raise


def _request(url: str, method: str, headers: dict, body: bytes | None = None,
             opener=None, env: dict | None = None, timeout: int = 20) -> bytes:
    """HTTPS GET/POST via explicit opener, SOCKS5 proxy, or direct network.

    Certificate verification and SNI remain active in every path. Only safe
    status/exception text is returned in SaxoError.
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != 'https' or not parsed.hostname:
        raise SaxoError('HTTPS endpoint required')
    path = parsed.path or '/'
    if parsed.query:
        path += '?' + parsed.query
    proxy = proxy_setting(env)
    if opener is not None:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            raise SaxoError(f'{method} HTTP {exc.code}') from None
        except (OSError, ValueError) as exc:
            raise SaxoError(f'{method} {type(exc).__name__}') from None
    elif proxy:
        sock = _socks5_socket(proxy, parsed.hostname, parsed.port or 443, timeout)
        with sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=parsed.hostname) as tls:
                lines = [f'{method} {path} HTTP/1.1', f'Host: {parsed.hostname}',
                         'Accept: application/json', 'Connection: close']
                lines += [f'{k}: {v}' for k, v in headers.items()]
                if body is not None:
                    lines.append(f'Content-Length: {len(body)}')
                tls.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode() + (body or b''))
                response = http.client.HTTPResponse(tls, method=method)
                try:
                    response.begin()
                    status = response.status
                    raw = response.read(MAX_RESPONSE + 1) if status < 400 else b''
                except (OSError, http.client.HTTPException) as exc:
                    raise SaxoError(f'{method} {type(exc).__name__}') from None
    else:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.build_opener().open(req, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            raise SaxoError(f'{method} HTTP {exc.code}') from None
        except (OSError, ValueError) as exc:
            raise SaxoError(f'{method} {type(exc).__name__}') from None
    if status >= 400:
        raise SaxoError(f'{method} HTTP {status}')
    if len(raw) > MAX_RESPONSE:
        raise SaxoError('response too large')
    return raw


def _post(url: str, fields: dict, opener=None, env: dict | None = None) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    raw = _request(url, 'POST', {'Content-Type': 'application/x-www-form-urlencoded'},
                   body=data, opener=opener, env=env)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise SaxoError('invalid token response') from None
    if not isinstance(payload, dict) or not isinstance(payload.get('access_token'), str):
        raise SaxoError('missing access token')
    if payload.get('token_type') != 'Bearer' or type(payload.get('expires_in')) is not int:
        raise SaxoError('invalid token response')
    payload['_expires_at'] = (datetime.now(timezone.utc) + timedelta(seconds=payload['expires_in'])).isoformat()
    return payload


def exchange_code(cfg: AppConfig, code: str, verifier: str, redirect_uri: str,
                  opener=None, env: dict | None = None) -> dict:
    return _post(cfg.token_url, {'grant_type': 'authorization_code', 'client_id': cfg.app_key,
                                 'code': code, 'redirect_uri': redirect_uri,
                                 'code_verifier': verifier}, opener, env)


def refresh(cfg: AppConfig, refresh_token: str, verifier: str,
            opener=None, env: dict | None = None) -> dict:
    return _post(cfg.token_url, {'grant_type': 'refresh_token', 'client_id': cfg.app_key,
                                 'refresh_token': refresh_token, 'code_verifier': verifier}, opener, env)


def save_token(path: Path, token: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(token, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_token(path: Path) -> dict:
    token = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(token.get('access_token'), str):
        raise SaxoError('invalid stored token')
    return token


def _fixed_ip_get(url: str, ip: str, headers: dict, context=None, timeout: int = 20, connect=None, ssl_context=None):
    """Compatibility path retained for an explicit operator-configured fixed IP."""
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname != 'gateway.saxobank.com':
        raise SaxoError('fixed-IP override is limited to the SIM gateway')
    ctx = ssl_context or ssl.create_default_context()
    with (connect or socket.create_connection)((ip, 443), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=parsed.hostname) as tls:
            lines = [f'GET {parsed.path or "/"} HTTP/1.1', f'Host: {parsed.hostname}',
                     'Accept: application/json', 'Connection: close']
            lines += [f'{k}: {v}' for k, v in headers.items()]
            tls.sendall(('\r\n'.join(lines) + '\r\n\r\n').encode())
            chunks = []
            while data := tls.recv(65536):
                chunks.append(data)
    response = b''.join(chunks)
    head, sep, body = response.partition(b'\r\n\r\n')
    if not sep or not head.startswith(b'HTTP/'):
        raise SaxoError('invalid gateway response')
    status = int(head.split(b' ', 2)[1])
    if status != 200:
        raise SaxoError(f'gateway returned HTTP {status}')
    return body


def accounts(cfg: AppConfig, token: dict, opener=None, env: dict | None = None) -> list:
    headers = {'Authorization': 'Bearer ' + token['access_token']}
    url = cfg.gateway_base + ACCOUNTS_PATH
    try:
        if opener is not None:
            raw = _request(url, 'GET', headers, opener=opener, env=env)
        elif proxy_setting(env):
            raw = _request(url, 'GET', headers, env=env)
        elif cfg.gateway_ip:
            raw = _fixed_ip_get(url, cfg.gateway_ip, headers)
        else:
            raw = _request(url, 'GET', headers)
    except SaxoError:
        raise
    except (OSError, ValueError) as exc:
        raise SaxoError(f'gateway {type(exc).__name__}') from None
    if len(raw) > 1_048_576:
        raise SaxoError('account response too large')
    try:
        payload = json.loads(raw)
    except ValueError:
        raise SaxoError('invalid account response') from None
    if isinstance(payload, dict):
        data = payload.get('data', payload.get('Data', []))
    else:
        data = payload
    if not isinstance(data, list):
        raise SaxoError('unexpected account response')
    return data


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        state = self.server.expect_state
        if parsed.path != self.server.callback_path:
            self.send_error(404)
            return
        query = urllib.parse.parse_qs(parsed.query)
        if query.get('state') != [state] or not query.get('code') or len(query['code'][0]) > 512:
            body = b'invalid callback'
            self.send_response(400)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.server.auth_code = query['code'][0]
        body = b'Authorization received. You may close this window.'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        threading.Thread(target=self.server.shutdown, daemon=True).start()


def authorize(cfg: AppConfig, path: Path, port: int, redirect_host: str = 'localhost') -> None:
    if port <= 0 or port > 65535:
        raise SaxoError('invalid callback port')
    verifier, state = new_verifier(), secrets.token_urlsafe(24)
    redirect_uri = f'http://{redirect_host}:{port}{cfg.callback_path}'
    url = authorize_url(cfg, redirect_uri, state, verifier)
    pending = path.with_suffix('.pending.json')
    save_token(pending, {'verifier': verifier, 'state': state, 'redirect_uri': redirect_uri})
    server = http.server.ThreadingHTTPServer(('127.0.0.1', port), _Handler)
    server.expect_state = state
    server.callback_path = cfg.callback_path
    server.auth_code = None
    print('Open this URL in your browser and complete Saxo SIM login:\n' + url, flush=True)
    server.serve_forever()
    server.server_close()
    if not server.auth_code:
        raise SaxoError('no authorization code')
    token = exchange_code(cfg, server.auth_code, verifier, redirect_uri,
                          opener=urllib.request.build_opener())
    save_token(path, token)
    pending.unlink(missing_ok=True)
    print('SIM authorization completed. Token stored locally; value not shown.', flush=True)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='action', required=True)
    a = sub.add_parser('authorize')
    a.add_argument('--config', default='data/saxo-sim.json')
    a.add_argument('--token', default='data/saxo-sim-token.json')
    a.add_argument('--port', type=int, default=8765)
    q = sub.add_parser('accounts')
    q.add_argument('--config', default='data/saxo-sim.json')
    q.add_argument('--token', default='data/saxo-sim-token.json')
    args = ap.parse_args()
    root = Path(__file__).resolve().parents[2]
    cfg = AppConfig.load(root / args.config)
    token_path = root / args.token
    if args.action == 'authorize':
        authorize(cfg, token_path, args.port)
    else:
        rows = accounts(cfg, load_token(token_path))
        # Do not print keys or client numbers; only the shape needed for wiring.
        print(f'account records: {len(rows)}; fields: {sorted(rows[0]) if rows else []}')


if __name__ == '__main__':
    try:
        main()
    except SaxoError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
