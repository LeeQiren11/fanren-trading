"""Read-only Saxo SIM behaviour: token refresh, paging guard, redacted summary."""
import json
import urllib.error
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fanren.trading import saxo


def make_cfg():
    return saxo.AppConfig('app-key')


def future_token(**over):
    token = dict(access_token='local', refresh_token='refresh-local', token_type='Bearer', expires_in=1200,
                 _expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    token.update(over)
    return token


class Resp:
    def __init__(self, payload, status=200):
        self.raw, self.status = json.dumps(payload).encode(), status

    def read(self, n=-1):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        pass


class Opener:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def open(self, req, timeout):
        self.calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        return Resp(self.payload)


# --- token lifecycle -------------------------------------------------------

def test_fresh_token_is_not_refreshed(tmp_path, monkeypatch):
    p = tmp_path / 't.json'
    saxo.save_token(p, future_token())
    monkeypatch.setattr(saxo, 'refresh', lambda *a, **k: pytest.fail('refresh must not run'))
    assert saxo.ensure_token(make_cfg(), p)['access_token'] == 'local'


def test_expired_token_refreshes_and_keeps_old_refresh_token(tmp_path, monkeypatch):
    p = tmp_path / 't.json'
    saxo.save_token(p, future_token(_expires_at=(datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()))
    seen = {}

    def fake_refresh(cfg, refresh_token, verifier=None, opener=None, env=None):
        seen['refresh_token'] = refresh_token
        return dict(access_token='new-local', token_type='Bearer', expires_in=1200,
                    _expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())

    monkeypatch.setattr(saxo, 'refresh', fake_refresh)
    got = saxo.ensure_token(make_cfg(), p)
    assert got['access_token'] == 'new-local' and seen['refresh_token'] == 'refresh-local'
    assert saxo.load_token(p)['access_token'] == 'new-local'
    assert saxo.load_token(p)['refresh_token'] == 'refresh-local'


def test_expired_without_refresh_token_refuses(tmp_path):
    p = tmp_path / 't.json'
    saxo.save_token(p, future_token(refresh_token=None,
                                    _expires_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()))
    with pytest.raises(saxo.SaxoError, match='no refresh token'):
        saxo.ensure_token(make_cfg(), p)


def test_missing_expiry_is_treated_as_expired(tmp_path, monkeypatch):
    p = tmp_path / 't.json'
    token = future_token()
    token.pop('_expires_at')
    saxo.save_token(p, token)
    called = {}
    monkeypatch.setattr(saxo, 'refresh', lambda *a, **k: called.setdefault(
        'token', dict(access_token='x', token_type='Bearer', expires_in=10,
                      _expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())))
    assert saxo.ensure_token(make_cfg(), p)['access_token'] == 'x' and called


def test_refresh_never_requires_pkce_verifier():
    fields = {}
    orig = saxo._post

    def fake_post(url, data, opener=None, env=None):
        fields.update(data)
        return dict(access_token='x', token_type='Bearer', expires_in=1,
                    _expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())

    saxo._post = fake_post
    try:
        saxo.refresh(make_cfg(), 'refresh-local')
    finally:
        saxo._post = orig
    assert fields['grant_type'] == 'refresh_token' and 'code_verifier' not in fields


# --- endpoint whitelist ----------------------------------------------------

@pytest.mark.parametrize('path', ['/trade/v1/orders', '/port/v1/orders', '/port/v1/positions',
                                  '/port/v1/accounts', '/port/v1/balances/me/../orders'])
def test_only_whitelisted_paths_are_requested(path):
    with pytest.raises(saxo.SaxoError, match='not allowed'):
        saxo._get_raw(make_cfg(), {'access_token': 'local'}, path, opener=Opener({}))


def test_read_uses_get_with_bearer_and_top():
    o = Opener({'data': []})
    assert saxo.positions(make_cfg(), {'access_token': 'local'}, o) == []
    method, url, headers = o.calls[0]
    assert method == 'GET' and url.endswith('/port/v1/positions/me?$top=100')
    assert headers.get('Authorization') == 'Bearer local'


def test_balances_me_single_object_is_one_record():
    o = Opener({'Currency': 'EUR', 'CashBalance': 10, 'TotalValue': 10,
                'CalculationReliability': 'Reliable'})
    rows = saxo.balances(make_cfg(), {'access_token': 'local'}, o)
    assert len(rows) == 1 and rows[0]['Currency'] == 'EUR'
    assert o.calls[0][1].endswith('/port/v1/balances/me')


def test_balance_and_position_shapes_fail_loudly():
    with pytest.raises(saxo.SaxoError, match='unexpected balance response'):
        saxo.balances(make_cfg(), {'access_token': 'local'}, Opener({'Status': 'Working'}))
    with pytest.raises(saxo.SaxoError, match='unexpected gateway response'):
        saxo.balances(make_cfg(), {'access_token': 'local'}, Opener({'Data': 'not-a-list'}))
    with pytest.raises(saxo.SaxoError, match='invalid paging link'):
        saxo.positions(make_cfg(), {'access_token': 'local'}, Opener({'Data': [], '__next': 5}))


# --- paging ----------------------------------------------------------------

@pytest.mark.parametrize('link', [
    'https://evil.example/sim/openapi/port/v1/positions/me?$skip=100',
    'http://gateway.saxobank.com/sim/openapi/port/v1/positions/me?$skip=100',
    'https://gateway.saxobank.com/sim/openapi/trade/v1/orders?$skip=100',
    'https://gateway.saxobank.com/other/openapi/port/v1/positions/me?$skip=100',
    ''])
def test_unsafe_paging_links_rejected(link):
    with pytest.raises(saxo.SaxoError):
        saxo._paging_url(make_cfg(), link)


def test_relative_paging_link_accepted():
    url = saxo._paging_url(make_cfg(), '/sim/openapi/port/v1/positions/me?$skip=100')
    assert url == 'https://gateway.saxobank.com/sim/openapi/port/v1/positions/me?$skip=100'


def test_paging_follows_next_and_stops(monkeypatch):
    pages = {
        'https://gateway.saxobank.com/sim/openapi/port/v1/positions/me?$top=100':
            {'data': [{'NetPositionBase': {'AssetType': 'Stock', 'Amount': 1}}],
             '__next': '/sim/openapi/port/v1/positions/me?$skip=100'},
        'https://gateway.saxobank.com/sim/openapi/port/v1/positions/me?$skip=100':
            {'data': [{'NetPositionBase': {'AssetType': 'Stock', 'Amount': -1}}]},
    }
    calls = []

    def fake_get(cfg, token, path, query='', opener=None, env=None):
        calls.append(path + query)
        return json.dumps(pages['https://gateway.saxobank.com/sim/openapi' + path + query]).encode()

    def fake_request(url, method, headers, body=None, opener=None, env=None, timeout=20):
        calls.append(url)
        return json.dumps(pages[url]).encode()

    monkeypatch.setattr(saxo, '_get_raw', fake_get)
    monkeypatch.setattr(saxo, '_request', fake_request)
    rows = saxo.positions(make_cfg(), {'access_token': 'local'})
    assert len(rows) == 2 and len(calls) == 2


def test_paging_limit_refuses_endless_next(monkeypatch):
    monkeypatch.setattr(saxo, '_get_raw', lambda *a, **k: json.dumps(
        {'data': [], '__next': '/sim/openapi/port/v1/positions/me?$skip=1'}).encode())
    monkeypatch.setattr(saxo, '_request', lambda *a, **k: json.dumps(
        {'data': [], '__next': '/sim/openapi/port/v1/positions/me?$skip=1'}).encode())
    with pytest.raises(saxo.SaxoError, match='too many result pages'):
        saxo.positions(make_cfg(), {'access_token': 'local'})


# --- summary ---------------------------------------------------------------

def acc_row(cur='EUR', trial=True):
    return {'Currency': cur, 'IsTrialAccount': trial}


def bal_row(cur, total, cash, state='Ok'):
    return {'Currency': cur, 'TotalValue': total, 'CashBalance': cash, 'CalculationReliability': state}


def pos_row(asset, amount):
    return {'NetPositionBase': {'AssetType': asset, 'Amount': amount}}


def test_summary_keeps_currencies_separate_and_counts_reliability():
    s = saxo.summarize([acc_row(), acc_row('USD', False)],
                       [bal_row('EUR', 1000, 250), bal_row('USD', 20.5, 5, 'PricePending')],
                       [pos_row('Stock', 10), pos_row('Stock', -3)], [{'Status': 'Working'}])
    assert s['currencies'] == ['EUR', 'USD'] and s['trial'] == 1
    assert s['total_value'] == {'EUR': Decimal('1000'), 'USD': Decimal('20.5')}
    assert s['cash'] == {'EUR': Decimal('250'), 'USD': Decimal('5')}
    assert s['reliability'] == {'trusted': 1, 'conditional': 0, 'impaired': 1}
    assert s['asset_types'] == {'Stock': 2} and s['statuses'] == {'Working': 1}

def test_summary_flags_position_and_order_count_mismatch():
    bal = bal_row('EUR', 1000, 1000) | {'OpenPositionsCount': 2, 'OrdersCount': 1}
    s = saxo.summarize([acc_row()], [bal], [pos_row('Stock', 5)], [])
    assert s['positions_agree'] is False and s['declared_positions'] == 2
    assert s['orders_agree'] is False and s['declared_orders'] == 1


def test_summary_marks_counts_as_unknown_without_balance():
    s = saxo.summarize([acc_row()], [], [], [])
    assert s['positions_agree'] is None and s['orders_agree'] is None


@pytest.mark.parametrize('bad', [-1, 1.5, True, '2', float('inf')])
def test_summary_rejects_invalid_declared_counts(bad):
    bal = bal_row('EUR', 1, 1) | {'OpenPositionsCount': bad}
    with pytest.raises(saxo.SaxoError):
        saxo.summarize([acc_row()], [bal], [], [])


def test_summary_decimal_precision_is_preserved():
    s = saxo.summarize([acc_row()], [bal_row('EUR', 0.1, 0.2), bal_row('EUR', 0.2, 0.1)], [], [])
    assert s['total_value']['EUR'] == Decimal('0.3') and s['cash']['EUR'] == Decimal('0.3')


@pytest.mark.parametrize('bad', [True, '100', None, float('nan')])
def test_summary_rejects_non_numeric_amounts(bad):
    with pytest.raises(saxo.SaxoError):
        saxo.summarize([acc_row()], [bal_row('EUR', bad, 0)], [], [])


def test_summary_does_not_treat_missing_counts_or_money_as_zero():
    bal = bal_row('EUR', 5, 5)
    s = saxo.summarize([acc_row()], [bal], [pos_row('Stock', 1)], [])
    assert s['positions_agree'] is None and s['declared_positions'] is None
    assert s['orders_agree'] is None and s['declared_orders'] is None
    partial = {'Currency': 'EUR', 'CashBalance': 1, 'CalculationReliability': 'Ok'}
    s = saxo.summarize([acc_row()], [partial], [], [])
    assert 'EUR' not in s['total_value'] and s['incomplete_total'] == ['EUR']
    assert s['cash']['EUR'] == Decimal('1')
    explicit = bal_row('EUR', 1, 1) | {'OpenPositionsCount': 0, 'OrdersCount': 0}
    s = saxo.summarize([acc_row()], [explicit], [], [])
    assert s['positions_agree'] is True and s['declared_positions'] == 0
    assert s['orders_agree'] is True and s['declared_orders'] == 0


def test_redacted_snapshot_drops_secrets_and_keeps_nulls(tmp_path):
    from datetime import datetime, timezone
    captured = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
    path = tmp_path / 'saxo-snapshot.json'
    saxo.write_redacted(path, [
        {'Currency': 'EUR', 'IsTrialAccount': True, 'AccountKey': 'SECRET-ACCOUNT', 'ClientKey': 'SECRET-CLIENT'}], [
        {'Currency': 'EUR', 'CashBalance': Decimal('1.50'), 'CalculationReliability': 'Ok'}], [
        {'NetPositionBase': {'AssetType': 'Stock', 'Amount': 2, 'AccountKey': 'SECRET-ACCOUNT'},
         'DisplayAndFormat': {'Symbol': 'ABC'}, 'Uic': 42}], [
        {'Status': 'Working', 'OrderId': 'SECRET-ORDER'}], captured)
    text = path.read_text()
    assert 'SECRET' not in text and oct(path.stat().st_mode & 0o777) == '0o600'
    view = json.loads(text)
    assert view['authority'] == 'none' and view['balances'][0]['total_value'] is None
    assert view['balances'][0]['open_positions_count'] is None
    assert view['positions'] == [{'symbol': 'ABC', 'uic': 42, 'asset_type': 'Stock', 'amount': '2'}]
    assert view['orders'] == [{'status': 'Working'}]
    with pytest.raises(saxo.SaxoError, match='trial'):
        saxo.redact_snapshot([{'Currency': 'EUR', 'IsTrialAccount': False}], [], [], [], captured)


def test_summary_rejects_unknown_reliability_and_missing_fields():
    with pytest.raises(saxo.SaxoError, match='reliability'):
        saxo.summarize([acc_row()], [bal_row('EUR', 1, 1, 'Probably')], [], [])
    with pytest.raises(saxo.SaxoError, match='AssetType'):
        saxo.summarize([acc_row()], [], [{'NetPositionBase': {'Amount': 1}}], [])
    with pytest.raises(saxo.SaxoError, match='Status'):
        saxo.summarize([acc_row()], [], [], [{'Amount': 1}])


# --- 401 handling ----------------------------------------------------------

def test_401_triggers_one_refresh_and_retry(tmp_path, monkeypatch):
    p = tmp_path / 't.json'
    saxo.save_token(p, future_token())
    attempts = []

    def fake_accounts(cfg, token, opener=None, env=None):
        attempts.append(token['access_token'])
        if token['access_token'] == 'local':
            raise saxo.SaxoError('GET HTTP 401')
        return [acc_row()]

    monkeypatch.setattr(saxo, 'accounts', fake_accounts)
    monkeypatch.setattr(saxo, 'refresh', lambda *a, **k: dict(
        access_token='rotated', token_type='Bearer', expires_in=1200,
        _expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()))
    rows = saxo._with_token_retry(make_cfg(), p, lambda t: saxo.accounts(make_cfg(), t))
    assert attempts == ['local', 'rotated'] and rows == [acc_row()]


@pytest.mark.parametrize('error', ['GET HTTP 403', 'GET HTTP 500', 'POST ConnectionError'])
def test_other_errors_are_not_retried(tmp_path, monkeypatch, error):
    p = tmp_path / 't.json'
    saxo.save_token(p, future_token())
    monkeypatch.setattr(saxo, 'refresh', lambda *a, **k: pytest.fail('must not refresh'))
    monkeypatch.setattr(saxo, 'accounts', lambda *a, **k: (_ for _ in ()).throw(saxo.SaxoError(error)))
    with pytest.raises(saxo.SaxoError, match=error):
        saxo._with_token_retry(make_cfg(), p, lambda t: saxo.accounts(make_cfg(), t))


def test_error_text_never_contains_token_or_headers(monkeypatch):
    def boom(*a, **k):
        raise urllib.error.HTTPError('u', 401, 'Bearer secret-token', {'Authorization': 'Bearer secret'}, None)
    monkeypatch.setattr(saxo.urllib.request, 'build_opener',
                        lambda *a, **k: type('O', (), {'open': staticmethod(boom)})())
    with pytest.raises(saxo.SaxoError) as exc:
        saxo._request('https://gateway.saxobank.com/sim/openapi/port/v1/accounts/me', 'GET', {})
    assert 'secret' not in str(exc.value) and str(exc.value) == 'GET HTTP 401'
