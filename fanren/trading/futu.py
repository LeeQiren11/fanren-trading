"""Futu documented REST paper-account discovery; no trading writes.

Source: https://open.futunn.com/zh-cn/api/sim-trade/account-list
Transport injection permits offline verification without credentials.
"""
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re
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

    def _get(self, path):
        if 'trade:read' not in self.scopes:
            raise FutuError('trade:read authorization required')
        token = self._token()
        if not isinstance(token, str) or not token or any(c.isspace() for c in token):
            raise FutuError('invalid credential')
        if path != ACCOUNTS and not re.fullmatch(r'/api/v1\.0/sim-trade/[0-9]{1,20}/(?:cash-info|positions\?market=[0-9]+)', path):
            raise FutuError('endpoint not allowed')
        request = urllib.request.Request(HOST + path, method='GET',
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
        return payload.get('data')

    def cash(self, account: PaperAccount) -> dict:
        # Re-query authorization instead of trusting a caller-created account object.
        if account not in self.accounts():
            raise FutuError('paper account not available')
        data = self._get(f'/api/v1.0/sim-trade/{account.account_id}/cash-info')
        if not isinstance(data, dict) or not data:
            raise FutuError('cash data unavailable')
        result = {}
        for field in ('balance', 'hold', 'max_power_long', 'total_asset', 'mv',
                      'long_mv', 'short_mv', 'unrealized_profit', 'realized_profit'):
            if field not in data:
                raise FutuError('incomplete cash response')
            value = data[field]
            if value is None and field in ('unrealized_profit', 'realized_profit'):
                result[field] = None
                continue
            if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value):
                raise FutuError('invalid monetary field')
            try:
                result[field] = Decimal(value)
            except InvalidOperation:
                raise FutuError('invalid monetary field') from None
        if result['hold'] < 0:
            raise FutuError('negative frozen funds')
        # CNH is not CNY. Futures markets are intentionally not guessed.
        result['currency'] = {1:'HKD', 3:'CNH', 16:'JPY', 100:'USD', 102:'KRW'}.get(account.market_id)
        return result

    def positions(self, account: PaperAccount) -> tuple[dict, ...]:
        if account not in self.accounts():
            raise FutuError('paper account not available')
        data = self._get(f'/api/v1.0/sim-trade/{account.account_id}/positions?market={account.market_id}')
        if not isinstance(data, dict) or not isinstance(data.get('positions'), list):
            raise FutuError('positions unavailable')
        result, seen = [], set()
        for row in data['positions']:
            if not isinstance(row, dict):
                raise FutuError('invalid position')
            ident, side, market, symbol = (row.get(k) for k in ('pstn_id', 'pstn_type', 'market', 'symbol'))
            if (not isinstance(ident, str) or not ident or ident in seen or
                    type(side) is not int or side not in (0,1) or type(market) is not int or
                    market != account.market_id or not isinstance(symbol,str) or not symbol):
                raise FutuError('invalid position identity')
            normalized = dict(position_id=ident, symbol=symbol, market_id=market, side=side)
            for key in ('qty', 'qty_avbl', 'cost_price', 'cur_price', 'mv'):
                value = row.get(key)
                if not isinstance(value,str) or not re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value):
                    raise FutuError('invalid position number')
                normalized[key] = Decimal(value)
            qty, available = normalized['qty'], normalized['qty_avbl']
            if ((side == 0 and (qty < 0 or available < 0)) or
                    (side == 1 and (qty > 0 or available > 0)) or abs(available) > abs(qty)):
                raise FutuError('inconsistent position quantities')
            seen.add(ident)
            result.append(normalized)
        return tuple(result)

    def accounts(self) -> tuple[PaperAccount, ...]:
        data = self._get(ACCOUNTS)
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
