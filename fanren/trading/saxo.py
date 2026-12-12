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
import re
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
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

SIM_AUTHORIZE = 'https://sim.logonvalidation.net/authorize'
SIM_TOKEN = 'https://sim.logonvalidation.net/token'
SIM_GATEWAY = 'https://gateway.saxobank.com/sim/openapi'
ACCOUNTS_PATH = '/port/v1/accounts/me'
BALANCES_PATH = '/port/v1/balances/me'
POSITIONS_PATH = '/port/v1/positions/me'
ORDERS_PATH = '/port/v1/orders/me'
INSTRUMENTS_PATH = '/ref/v1/instruments'
INSTRUMENT_DETAILS_PREFIX = '/ref/v1/instruments/details/'
READ_PATHS = (ACCOUNTS_PATH, BALANCES_PATH, POSITIONS_PATH, ORDERS_PATH)
MAX_PAGES = 20
PAGE_SIZE = 100
# Documented Saxo asset types; anything else is refused rather than guessed.
ASSET_TYPES = frozenset({
    'Stock', 'Etf', 'Etc', 'Etn', 'Bond', 'MutualFund', 'Right', 'Warrant',
    'ContractFutures', 'FuturesOption', 'StockIndexOption', 'StockOption',
    'CfdOnStock', 'CfdOnEtf', 'CfdOnEtc', 'CfdOnEtn', 'CfdOnIndex', 'CfdOnFutures',
    'CfdOnFund', 'FxSpot', 'FxForwards', 'FxVanillaOption', 'FxKnockOut', 'IpoStock'})
_DETAILS_RE = re.compile(r'^/ref/v1/instruments/details/\d{1,12}/[A-Za-z]{2,32}$')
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


def refresh(cfg: AppConfig, refresh_token: str, verifier: str | None = None,
            opener=None, env: dict | None = None) -> dict:
    fields = {'grant_type': 'refresh_token', 'client_id': cfg.app_key,
              'refresh_token': refresh_token}
    if verifier:
        fields['code_verifier'] = verifier
    return _post(cfg.token_url, fields, opener, env)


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


def _expired(token: dict, skew: int = 60) -> bool:
    raw = token.get('_expires_at')
    if not isinstance(raw, str):
        return True
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return True
    if expires.tzinfo is None:
        return True
    return expires - datetime.now(timezone.utc) <= timedelta(seconds=skew)


def ensure_token(cfg: AppConfig, path: Path, opener=None, env: dict | None = None,
                 force: bool = False) -> dict:
    """Return a usable token, refreshing and re-persisting it when expired."""
    token = load_token(path)
    if not force and not _expired(token):
        return token
    refresh_token = token.get('refresh_token')
    if not isinstance(refresh_token, str) or not refresh_token:
        raise SaxoError('token expired and no refresh token')
    fresh = refresh(cfg, refresh_token, opener=opener, env=env)
    if not isinstance(fresh.get('refresh_token'), str):
        fresh['refresh_token'] = refresh_token
    save_token(path, fresh)
    return fresh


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


def _ref_path_ok(path: str) -> bool:
    if path == INSTRUMENTS_PATH:
        return True
    if _DETAILS_RE.match(path):
        return path.rsplit('/', 1)[1] in ASSET_TYPES
    return False


def _get_raw(cfg: AppConfig, token: dict, path: str, query: str = '',
             opener=None, env: dict | None = None) -> bytes:
    """GET a whitelisted read-only gateway path; no order or write endpoint exists here."""
    if path not in READ_PATHS and not _ref_path_ok(path):
        raise SaxoError('read endpoint not allowed')
    headers = {'Authorization': 'Bearer ' + token['access_token']}
    url = cfg.gateway_base + path + query
    try:
        if opener is not None:
            return _request(url, 'GET', headers, opener=opener, env=env)
        if proxy_setting(env):
            return _request(url, 'GET', headers, env=env)
        if cfg.gateway_ip:
            return _fixed_ip_get(url, cfg.gateway_ip, headers)
        return _request(url, 'GET', headers)
    except SaxoError:
        raise
    except (OSError, ValueError) as exc:
        raise SaxoError(f'gateway {type(exc).__name__}') from None


def _payload(raw: bytes):
    if len(raw) > MAX_RESPONSE:
        raise SaxoError('response too large')
    try:
        payload = json.loads(raw, parse_float=Decimal)
    except ValueError:
        raise SaxoError('invalid gateway response') from None
    if not isinstance(payload, (dict, list)):
        raise SaxoError('unexpected gateway response')
    return payload


def _envelope(payload) -> tuple[list, str | None]:
    """Unwrap a Saxo list response; refuse shapes that would look silently empty."""
    if isinstance(payload, list):
        return payload, None
    for key in ('data', 'Data'):
        if key in payload:
            data = payload[key]
            if not isinstance(data, list):
                raise SaxoError('unexpected gateway response')
            link = payload.get('__next')
            if link is not None and not isinstance(link, str):
                raise SaxoError('invalid paging link')
            return data, link
    raise SaxoError('unexpected gateway response')


def _paging_url(cfg: AppConfig, link: str) -> str:
    base = urllib.parse.urlparse(cfg.gateway_base)
    if not link or len(link) > 2048:
        raise SaxoError('invalid paging link')
    if link.startswith('/'):
        link = f'{base.scheme}://{base.netloc}{link}'
    target = urllib.parse.urlparse(link)
    if target.scheme != 'https' or target.hostname != base.hostname:
        raise SaxoError('invalid paging link')
    if target.port not in (None, 443) or target.username or target.password:
        raise SaxoError('invalid paging link')
    prefix = base.path.rstrip('/')
    tail = target.path[len(prefix):] if target.path.startswith(prefix + '/') else ''
    if tail not in READ_PATHS and not _ref_path_ok(tail):
        raise SaxoError('invalid paging link')
    return link


def _paged(cfg: AppConfig, token: dict, path: str, query: str = '',
           opener=None, env: dict | None = None) -> list:
    rows, link = [], None
    for page in range(MAX_PAGES):
        if page == 0:
            raw = _get_raw(cfg, token, path, query, opener, env)
        else:
            link = _paging_url(cfg, link)
            raw = _request(link, 'GET', {'Authorization': 'Bearer ' + token['access_token']},
                           opener=opener, env=env)
        page_rows, link = _envelope(_payload(raw))
        rows.extend(page_rows)
        if not link:
            return rows
    raise SaxoError('too many result pages')


def _listed(cfg: AppConfig, token: dict, path: str, opener=None, env: dict | None = None) -> list:
    return _paged(cfg, token, path, f'?$top={PAGE_SIZE}', opener, env)


def accounts(cfg: AppConfig, token: dict, opener=None, env: dict | None = None) -> list:
    raw = _get_raw(cfg, token, ACCOUNTS_PATH, opener=opener, env=env)
    data, link = _envelope(_payload(raw))
    if link:
        raise SaxoError('unexpected paged account response')
    return data


def balances(cfg: AppConfig, token: dict, opener=None, env: dict | None = None) -> list:
    """balances/me returns a single balance object, not a Data list."""
    raw = _get_raw(cfg, token, BALANCES_PATH, opener=opener, env=env)
    payload = _payload(raw)
    if isinstance(payload, dict) and ('data' in payload or 'Data' in payload):
        rows, link = _envelope(payload)
        if link:
            raise SaxoError('unexpected paged balance response')
        return rows
    if not isinstance(payload, dict) or 'Currency' not in payload:
        raise SaxoError('unexpected balance response')
    return [payload]


def positions(cfg: AppConfig, token: dict, opener=None, env: dict | None = None) -> list:
    return _listed(cfg, token, POSITIONS_PATH, opener, env)


def open_orders(cfg: AppConfig, token: dict, opener=None, env: dict | None = None) -> list:
    return _listed(cfg, token, ORDERS_PATH, opener, env)


def instrument_search(cfg: AppConfig, token: dict, keywords: str | None = None,
                      asset_types=None, exchange: str | None = None, top: int = PAGE_SIZE,
                      opener=None, env: dict | None = None) -> list:
    """Read-only instrument discovery; never implies the account may trade the result."""
    if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= PAGE_SIZE:
        raise SaxoError('invalid page size')
    params = {'$top': str(top)}
    if keywords is not None:
        if not isinstance(keywords, str) or not keywords.strip() or len(keywords) > 64:
            raise SaxoError('invalid keywords')
        if any(c in keywords for c in '&?#='):
            raise SaxoError('invalid keywords')
        params['Keywords'] = keywords.strip()
    if asset_types:
        types = [asset_types] if isinstance(asset_types, str) else list(asset_types)
        if not 1 <= len(types) <= 8 or any(t not in ASSET_TYPES for t in types):
            raise SaxoError('invalid asset types')
        params['AssetTypes'] = ','.join(types)
    if exchange is not None:
        if not isinstance(exchange, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,16}', exchange):
            raise SaxoError('invalid exchange')
        params['ExchangeId'] = exchange
    if len(params) == 1:
        raise SaxoError('search needs keywords, asset types or exchange')
    return _paged(cfg, token, INSTRUMENTS_PATH, '?' + urllib.parse.urlencode(params), opener, env)


def instrument_details(cfg: AppConfig, token: dict, uic: int, asset_type: str,
                       opener=None, env: dict | None = None) -> dict:
    if isinstance(uic, bool) or not isinstance(uic, int) or not 1 <= uic <= 10 ** 12:
        raise SaxoError('invalid uic')
    if asset_type not in ASSET_TYPES:
        raise SaxoError('invalid asset type')
    raw = _get_raw(cfg, token, f'{INSTRUMENT_DETAILS_PREFIX}{uic}/{asset_type}', opener=opener, env=env)
    payload = _payload(raw)
    if not isinstance(payload, dict) or not isinstance(payload.get('Uic'), int):
        raise SaxoError('unexpected instrument response')
    return payload


def coverage(rows: list) -> dict:
    """Group discovered instruments by exchange and asset type for capability planning."""
    groups: dict[str, dict[str, int]] = {}
    symbols: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            raise SaxoError('invalid instrument record')
        asset = _text(row, 'AssetType', 'instrument')
        if asset not in ASSET_TYPES:
            raise SaxoError('unknown asset type')
        exchange = row.get('ExchangeId') or 'unknown'
        if not isinstance(exchange, str):
            raise SaxoError('invalid exchange in instrument')
        symbol = _text(row, 'Symbol', 'instrument')
        groups.setdefault(exchange, {})
        groups[exchange][asset] = groups[exchange].get(asset, 0) + 1
        symbols.append(symbol)
    return {'exchanges': groups, 'symbols': symbols, 'count': len(rows)}


def _money(value, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise SaxoError(f'invalid {field}')
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise SaxoError(f'invalid {field}') from None
    if not amount.is_finite():
        raise SaxoError(f'invalid {field}')
    return amount


def _text(record: dict, field: str, where: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value:
        raise SaxoError(f'missing {field} in {where}')
    return value


RELIABILITY = frozenset({
    'ApproximatedPrice', 'CurrencyConversionFailed', 'FailedToCalculateCollateral',
    'NoMarketAccess', 'Ok', 'OkWithConditions', 'PricePending', 'SystemError', 'UnknownPrice'})
TRUSTED_RELIABILITY = frozenset({'Ok'})
CONDITIONAL_RELIABILITY = frozenset({'OkWithConditions'})


def _count(record: dict, field: str) -> int | None:
    value = record.get(field)
    if value is None:
        return None
    number = _money(value, field)
    if number != number.to_integral_value() or number < 0:
        raise SaxoError(f'invalid {field}')
    return int(number)


def summarize(account_rows: list, balance_rows: list, position_rows: list, order_rows: list) -> dict:
    """Aggregate read-only state without exposing account keys, tokens or logins."""
    currencies = set()
    trial = 0
    for row in account_rows:
        if not isinstance(row, dict):
            raise SaxoError('invalid account record')
        currencies.add(_text(row, 'Currency', 'account'))
        if row.get('IsTrialAccount') is True:
            trial += 1

    reliability = {'trusted': 0, 'conditional': 0, 'impaired': 0}
    totals: dict[str, Decimal] = {}
    cash: dict[str, Decimal] = {}
    incomplete_total: set[str] = set()
    incomplete_cash: set[str] = set()
    position_counts: list[int | None] = []
    order_counts: list[int | None] = []
    for row in balance_rows:
        if not isinstance(row, dict):
            raise SaxoError('invalid balance record')
        cur = _text(row, 'Currency', 'balance')
        state = row.get('CalculationReliability')
        if state not in RELIABILITY:
            raise SaxoError('unknown balance reliability')
        bucket = ('trusted' if state in TRUSTED_RELIABILITY else
                  'conditional' if state in CONDITIONAL_RELIABILITY else 'impaired')
        reliability[bucket] += 1
        for field, sink, incomplete in (('TotalValue', totals, incomplete_total),
                                        ('CashBalance', cash, incomplete_cash)):
            if field not in row:
                incomplete.add(cur)
            else:
                sink[cur] = sink.get(cur, Decimal(0)) + _money(row[field], field)
        position_counts.append(_count(row, 'OpenPositionsCount'))
        order_counts.append(_count(row, 'OrdersCount'))
    for cur in incomplete_total:
        totals.pop(cur, None)
    for cur in incomplete_cash:
        cash.pop(cur, None)

    def _declared(counts):
        # An omitted count is unknown. Explicit zeros still sum; they are not invented.
        if not balance_rows or any(count is None for count in counts):
            return None
        return sum(counts)

    declared_positions = _declared(position_counts)
    declared_orders = _declared(order_counts)

    asset_types: dict[str, int] = {}
    for row in position_rows:
        if not isinstance(row, dict):
            raise SaxoError('invalid position record')
        base = row.get('NetPositionBase')
        if not isinstance(base, dict):
            raise SaxoError('missing NetPositionBase in position')
        asset = _text(base, 'AssetType', 'position')
        _money(base.get('Amount'), 'Amount')
        asset_types[asset] = asset_types.get(asset, 0) + 1

    statuses: dict[str, int] = {}
    for row in order_rows:
        if not isinstance(row, dict):
            raise SaxoError('invalid order record')
        status = _text(row, 'Status', 'order')
        statuses[status] = statuses.get(status, 0) + 1

    return {'accounts': len(account_rows), 'trial': trial,
            'currencies': sorted(currencies), 'reliability': reliability,
            'total_value': totals, 'cash': cash,
            'positions': len(position_rows), 'asset_types': asset_types,
            'orders': len(order_rows), 'statuses': statuses,
            'declared_positions': declared_positions, 'declared_orders': declared_orders,
            'incomplete_total': sorted(incomplete_total), 'incomplete_cash': sorted(incomplete_cash),
            'positions_agree': None if declared_positions is None else declared_positions == len(position_rows),
            'orders_agree': None if declared_orders is None else declared_orders == len(order_rows)}


def _amount_text(value, field: str):
    if value is None:
        return None
    return format(_money(value, field), 'f')


def redact_snapshot(accounts: list, balances: list, positions: list, orders: list, captured_at: datetime) -> dict:
    """Secret-free SIM snapshot. Missing money and counts stay null, never zero.

    Account keys, client ids and tokens are not copied. A non-trial account is refused
    so a live-looking payload cannot be stored as a SIM observation.
    """
    from ..core.broker_crosscheck import NOTE, NOT_A, SOURCE
    if captured_at.utcoffset() != timedelta(0):
        raise SaxoError('snapshot time must be UTC')
    account_rows = []
    for row in accounts:
        if not isinstance(row, dict):
            raise SaxoError('invalid account record')
        if row.get('IsTrialAccount') is not True:
            raise SaxoError('only SIM trial snapshots')
        account_rows.append({'currency': _text(row, 'Currency', 'account'), 'trial': True})
    balance_rows = []
    for row in balances:
        if not isinstance(row, dict):
            raise SaxoError('invalid balance record')
        state = row.get('CalculationReliability')
        if state not in RELIABILITY:
            raise SaxoError('unknown balance reliability')
        balance_rows.append({
            'currency': _text(row, 'Currency', 'balance'),
            'total_value': None if 'TotalValue' not in row else _amount_text(row.get('TotalValue'), 'TotalValue'),
            'cash': None if 'CashBalance' not in row else _amount_text(row.get('CashBalance'), 'CashBalance'),
            'reliability': state,
            'open_positions_count': _count(row, 'OpenPositionsCount'),
            'orders_count': _count(row, 'OrdersCount'),
        })
    position_rows = []
    for row in positions:
        if not isinstance(row, dict):
            raise SaxoError('invalid position record')
        base = row.get('NetPositionBase')
        if not isinstance(base, dict):
            raise SaxoError('missing NetPositionBase in position')
        asset = _text(base, 'AssetType', 'position')
        if asset not in ASSET_TYPES:
            raise SaxoError('unknown asset type')
        amount = _money(base.get('Amount'), 'Amount')
        if amount == 0:
            raise SaxoError('zero position amount')
        symbol = base.get('Symbol')
        display = row.get('DisplayAndFormat')
        if symbol is None and isinstance(display, dict):
            symbol = display.get('Symbol')
        if symbol is not None and (not isinstance(symbol, str) or not symbol):
            raise SaxoError('invalid position symbol')
        uic = row.get('Uic', base.get('Uic'))
        if uic is not None and (isinstance(uic, bool) or not isinstance(uic, int)):
            raise SaxoError('invalid uic')
        position_rows.append({'symbol': symbol, 'uic': uic, 'asset_type': asset, 'amount': format(amount, 'f')})
    order_rows = []
    for row in orders:
        if not isinstance(row, dict):
            raise SaxoError('invalid order record')
        order_rows.append({'status': _text(row, 'Status', 'order')})
    if not account_rows:
        raise SaxoError('snapshot has no trial account')
    return {
        'source': SOURCE, 'authority': 'none', 'not_a': list(NOT_A), 'note': NOTE,
        'captured_at': captured_at.isoformat(), 'accounts': account_rows, 'balances': balance_rows,
        'positions': position_rows, 'orders': order_rows,
    }


def write_redacted(path: Path, accounts: list, balances: list, positions: list, orders: list,
                   captured_at: datetime) -> None:
    """Write a redacted snapshot with mode 0600. The file contains no credentials."""
    payload = json.dumps(redact_snapshot(accounts, balances, positions, orders, captured_at),
                         ensure_ascii=False, indent=2) + '\n'
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode())
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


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


def _with_token_retry(cfg: AppConfig, token_path: Path, call, env: dict | None = None):
    """Refresh once and retry only on 401; never loops and never hides other errors."""
    token = ensure_token(cfg, token_path, env=env)
    try:
        return call(token)
    except SaxoError as exc:
        if str(exc) != 'GET HTTP 401':
            raise
    token = ensure_token(cfg, token_path, env=env, force=True)
    return call(token)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='action', required=True)
    a = sub.add_parser('authorize')
    a.add_argument('--config', default='data/saxo-sim.json')
    a.add_argument('--token', default='data/saxo-sim-token.json')
    a.add_argument('--port', type=int, default=8765)
    for name in ('accounts', 'snapshot', 'search'):
        q = sub.add_parser(name)
        q.add_argument('--config', default='data/saxo-sim.json')
        q.add_argument('--token', default='data/saxo-sim-token.json')
        if name == 'search':
            q.add_argument('--keywords')
            q.add_argument('--asset-types')
            q.add_argument('--exchange')
            q.add_argument('--top', type=int, default=20)
        if name == 'snapshot':
            q.add_argument('--out', help='write a redacted SIM snapshot JSON (no account keys)')
    args = ap.parse_args()
    root = Path(__file__).resolve().parents[2]
    cfg = AppConfig.load(root / args.config)
    token_path = root / args.token
    if args.action == 'authorize':
        authorize(cfg, token_path, args.port)
    elif args.action == 'accounts':
        rows = _with_token_retry(cfg, token_path, lambda t: accounts(cfg, t))
        # Do not print keys or client numbers; only the shape needed for wiring.
        print(f'account records: {len(rows)}; fields: {sorted(rows[0]) if rows else []}')
    elif args.action == 'search':
        types = args.asset_types.split(',') if args.asset_types else None
        rows = _with_token_retry(cfg, token_path, lambda t: instrument_search(
            cfg, t, args.keywords, types, args.exchange, args.top))
        cov = coverage(rows)
        for exchange, group in sorted(cov['exchanges'].items()):
            print(f"{exchange}: " + ', '.join(f'{k} {v}' for k, v in sorted(group.items())))
        for row in rows:
            print(f"  {row['Symbol']} | {row['AssetType']} | {row.get('ExchangeId') or 'unknown'} | "
                  f"{(row.get('Description') or '')[:48]}")
    else:
        acc = _with_token_retry(cfg, token_path, lambda t: accounts(cfg, t))
        bal = _with_token_retry(cfg, token_path, lambda t: balances(cfg, t))
        pos = _with_token_retry(cfg, token_path, lambda t: positions(cfg, t))
        orders = _with_token_retry(cfg, token_path, lambda t: open_orders(cfg, t))
        s = summarize(acc, bal, pos, orders)
        money = lambda m: ', '.join(f'{c} {v:,.2f}' for c, v in sorted(m.items())) or 'none'
        rel = s['reliability']
        print(f"accounts: {s['accounts']}; trial: {s['trial']}; currencies: {', '.join(s['currencies']) or 'none'}")
        print(f"balances: {len(bal)}; trusted {rel['trusted']}, conditional {rel['conditional']}, "
              f"impaired {rel['impaired']}")
        print(f"total value: {money(s['total_value'])}; cash: {money(s['cash'])}")
        types = ', '.join(f'{k} x{v}' for k, v in sorted(s['asset_types'].items())) or 'none'
        print(f"positions: {s['positions']}; asset types: {types}")
        statuses = ', '.join(f'{k} {v}' for k, v in sorted(s['statuses'].items())) or 'none'
        print(f'open orders: {s["orders"]}; statuses: {statuses}')
        agree = 'n/a (no balance)'
        if s['positions_agree'] is not None:
            agree = ('positions agree' if s['positions_agree'] else
                     f"POSITION COUNT MISMATCH (balance reports {s['declared_positions']})")
        orders_agree = ('orders agree' if s['orders_agree'] else
                        f"ORDER COUNT MISMATCH (balance reports {s['declared_orders']})") \
            if s['orders_agree'] is not None else 'n/a'
        print(f'cross-check: {agree}; {orders_agree}')
        if args.out:
            dest = Path(args.out)
            if dest.is_absolute() or '..' in dest.parts:
                raise SaxoError('snapshot output must be a relative path')
            write_redacted(root / dest, acc, bal, pos, orders, datetime.now(timezone.utc))
            print('redacted snapshot written; account keys omitted')


if __name__ == '__main__':
    try:
        main()
    except SaxoError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
