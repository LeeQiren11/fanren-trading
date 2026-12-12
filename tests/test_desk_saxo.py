"""Desk-side Saxo SIM panel: sanitised payloads, graceful degradation and read-only routes."""
from __future__ import annotations

import gzip
import json
import threading
import urllib.error
import urllib.request
from decimal import Decimal

import pytest

from fanren.desk import saxo_feed
from fanren.desk.demo import demo_store
from fanren.desk.server import serve
from fanren.trading import saxo


def account_row(currency='EUR'):
    return {'AccountId': '40358491', 'AccountKey': 'SECRET-ACCOUNT-KEY', 'ClientKey': 'SECRET-CLIENT-KEY',
            'Currency': currency, 'IsTrialAccount': True, 'AccountType': 'Trial'}


def balance_row(total=1_000_000.0, cash=1_000_000.0, reliability='Ok', currency='EUR',
                open_positions=1, orders=0):
    return {'Currency': currency, 'TotalValue': total, 'CashBalance': cash,
            'MarginAvailableForTrading': cash, 'CalculationReliability': reliability,
            'OpenPositionsCount': open_positions, 'OrdersCount': orders}


def position_row(amount=2.0, asset='ContractFutures'):
    return {'NetPositionId': {'AccountKey': 'SECRET-ACCOUNT-KEY'},
            'NetPositionBase': {'Uic': 6666, 'AssetType': asset, 'Amount': amount,
                                'OpenPrice': 2650.5, 'AccountKey': 'SECRET-ACCOUNT-KEY'},
            'NetPositionView': {'CurrentPrice': 2661.0},
            'DisplayAndFormat': {'Symbol': 'MGCG7', 'Currency': 'USD'}}


def order_row(status='Working'):
    return {'OrderId': '77', 'Status': status,
            'OrderBase': {'BuySell': 'Buy', 'AssetType': 'ContractFutures', 'Quantity': 3.0,
                          'FilledQuantity': 1.0, 'AccountKey': 'SECRET-ACCOUNT-KEY'},
            'DisplayAndFormat': {'Symbol': 'MGCG7'}}


def fixture_board():
    return saxo_feed.board([account_row()], [balance_row()], [position_row()], [order_row()])


def test_board_is_sanitised_and_keeps_currency_totals_apart():
    payload = saxo_feed.board([account_row(), account_row('USD')],
                              [balance_row(), balance_row(20.5, 5.0, 'ApproximatedPrice', 'USD',
                                                          open_positions=0, orders=0)],
                              [position_row()], [order_row()])
    text = json.dumps(payload, ensure_ascii=False)
    assert 'SECRET' not in text and 'AccountKey' not in text and 'ClientKey' not in text
    assert payload['totals'] == {'EUR': '1000000.0', 'USD': '20.5'}
    assert payload['cash'] == {'EUR': '1000000.0', 'USD': '5.0'}
    assert payload['reliability'] == {'trusted': 1, 'conditional': 0, 'impaired': 1}
    assert payload['positions'][0]['symbol'] == 'MGCG7'
    assert payload['positions'][0]['amount'] == '2.0'
    assert payload['orders'][0]['filled'] == '1.0'
    assert payload['checks']['positions_agree'] is True
    assert payload['checks']['orders_agree'] is False
    assert payload['readonly'] is True and payload['mode'] == 'SIM'


def test_board_rejects_broken_records_instead_of_defaulting_to_zero():
    with pytest.raises(saxo.SaxoError):
        saxo_feed.board([account_row()], [{'Currency': 'EUR', 'TotalValue': 'lots'}], [], [])


def test_missing_credentials_degrade_without_raising(tmp_path):
    body = saxo_feed.SaxoBoard(root=tmp_path).snapshot()
    assert body['available'] is False and body['reason']
    assert body['readonly'] is True


def test_broker_error_and_cache(monkeypatch):
    calls = []

    def reader():
        calls.append(1)
        raise saxo.SaxoError('GET HTTP 503')

    board = saxo_feed.SaxoBoard(reader=reader, ttl=0.2)
    first = board.snapshot()
    assert first['available'] is False and first['reason'] == 'GET HTTP 503'
    board.snapshot()
    assert len(calls) == 1  # within TTL the failure is reused, no retry storm
    board.ttl = 0.0
    board.snapshot()
    assert len(calls) == 2


def test_unexpected_reader_exception_is_reported_by_type_only():
    def reader():
        raise RuntimeError('token=SECRET-TOKEN leaked')

    body = saxo_feed.SaxoBoard(reader=reader).snapshot()
    assert body['available'] is False and body['reason'] == 'RuntimeError'
    assert 'SECRET' not in json.dumps(body)


def test_search_and_details_fail_soft_without_credentials(tmp_path):
    assert saxo_feed.search(tmp_path, 'data/x.json', 'data/y.json', 'gold')['available'] is False
    assert saxo_feed.details(tmp_path, 'data/x.json', 'data/y.json', 1, 'Stock')['available'] is False


def test_search_and_details_project_only_whitelisted_fields(tmp_path, monkeypatch):
    (tmp_path / 'c.json').write_text('{}', encoding='utf-8')
    (tmp_path / 't.json').write_text('{}', encoding='utf-8')
    monkeypatch.setattr(saxo.AppConfig, 'load',
                        classmethod(lambda cls, path: saxo.AppConfig('app-key')))
    monkeypatch.setattr(saxo, 'ensure_token', lambda cfg, path: {'access_token': 'local'})
    monkeypatch.setattr(saxo, 'instrument_search', lambda *a, **k: [
        {'Uic': 6666, 'AssetType': 'ContractFutures', 'Symbol': 'MGCG7',
         'Description': 'Micro Gold', 'ExchangeId': 'COMEX', 'CurrencyCode': 'USD',
         'AccountKey': 'SECRET'}])
    monkeypatch.setattr(saxo, 'instrument_details', lambda *a, **k: {
        'Uic': 6666, 'AssetType': 'ContractFutures', 'Symbol': 'MGCG7', 'ContractSize': 10.0,
        'TickSize': 0.1, 'IsTradable': True, 'AccountKey': 'SECRET', 'Internal': {'x': 1}})

    found = saxo_feed.search(tmp_path, 'c.json', 't.json', 'gold')
    assert found['instruments'] == [{'uic': 6666, 'asset': 'ContractFutures', 'symbol': 'MGCG7',
                                     'description': 'Micro Gold', 'exchange': 'COMEX',
                                     'currency': 'USD'}]
    spec = saxo_feed.details(tmp_path, 'c.json', 't.json', 6666, 'ContractFutures')
    assert spec['details']['ContractSize'] == 10.0 and spec['details']['IsTradable'] is True
    assert 'AccountKey' not in spec['details'] and 'Internal' not in spec['details']
    assert 'SECRET' not in json.dumps([found, spec])


def _serve(board):
    srv = serve(demo_store(), port=0, board=board)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, json.loads(r.read())


def test_routes_expose_sim_board_and_validate_query():
    srv, base = _serve(saxo_feed.SaxoBoard(reader=fixture_board))
    try:
        status, body = _get(base + '/api/saxo')
        assert status == 200 and body['available'] is True and body['accounts'] == 1
        assert 'SECRET' not in json.dumps(body)
        page = urllib.request.urlopen(base + '/', timeout=10).read().decode()
        assert 'Saxo 模拟' in page and '/api/saxo' in page
        for bad in ('/api/saxo/instruments?uic=1',
                    '/api/saxo/instruments?keywords=gold&top=999',
                    '/api/saxo/instrument?uic=abc&asset=Stock'):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + bad, timeout=10)
            assert err.value.code == 400
    finally:
        srv.shutdown()


def test_unavailable_board_still_serves_the_desk():
    srv, base = _serve(saxo_feed.SaxoBoard(reader=lambda: saxo_feed.unavailable('未配置 Saxo SIM 凭据')))
    try:
        status, body = _get(base + '/api/saxo')
        assert status == 200 and body['available'] is False
        assert body['reason'] == '未配置 Saxo SIM 凭据'
        with urllib.request.urlopen(base + '/api/snapshot', timeout=10) as r:
            snap = json.loads(gzip.decompress(r.read()))
        assert snap['desks']
    finally:
        srv.shutdown()
