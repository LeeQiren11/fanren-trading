"""Futu documented REST paper-account discovery; no trading writes.

Source: https://open.futunn.com/zh-cn/api/sim-trade/account-list
Transport injection permits offline verification without credentials.
"""
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

HOST = 'https://webapi.futunn.com'
ACCOUNTS = '/api/v1.0/sim-trade/accounts'


class FutuError(RuntimeError):
    pass


@dataclass(frozen=True)
class PaperAccount:
    account_id: str
    market_id: int
    account_type: int


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a bearer credential to a redirected destination.
        return None


class PaperReader:
    def __init__(self, token: Callable[[], str], scopes: frozenset[str], opener=None):
        self._token = token
        self.scopes = scopes
        self._opener = opener or urllib.request.build_opener(NoRedirect())

    def accounts(self) -> tuple[PaperAccount, ...]:
        if 'trade:read' not in self.scopes:
            raise FutuError('trade:read authorization required')
        token = self._token()
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise FutuError('invalid credential')
        request = urllib.request.Request(HOST + ACCOUNTS, method='GET',
                                         headers={'Authorization': 'Bearer '+token})
        try:
            with self._opener.open(request, timeout=15) as response:
                raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise FutuError('response exceeds limit')
            payload = json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Do not expose response bodies, headers or tokens; no automatic retry.
            raise FutuError(f'HTTP {exc.code}; authorization or retry requires review') from None
        except (OSError, ValueError):
            raise FutuError('transport or response decoding failed') from None
        if not isinstance(payload, dict) or type(payload.get('ret_code')) is not int:
            raise FutuError('invalid response envelope')
        if payload['ret_code'] != 0:
            raise FutuError(f'business error {payload["ret_code"]}')
        data = payload.get('data')
        if not isinstance(data, dict) or not isinstance(data.get('accounts'), list):
            raise FutuError('missing accounts')
        result, seen = [], set()
        for row in data['accounts']:
            if not isinstance(row, dict):
                raise FutuError('invalid account record')
            ident, market, kind = row.get('account_id'), row.get('market_id'), row.get('account_type')
            if (not isinstance(ident,str) or not ident.isascii() or not ident.isdigit()
                    or len(ident)>20 or not 0 < int(ident) < 2**64
                    or type(market) is not int or market<=0 or type(kind) is not int or kind not in (1,2)
                    or type(row.get('broker_id')) is not int or row['broker_id'] != 0 or ident in seen):
                raise FutuError('invalid or duplicate paper account')
            seen.add(ident)
            result.append(PaperAccount(ident,market,kind))
        return tuple(result)
