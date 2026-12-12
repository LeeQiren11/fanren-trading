"""Read-only Saxo SIM instrument discovery and capability grouping."""
import json
import urllib.parse

import pytest
from fanren.trading import saxo


def cfg():
    return saxo.AppConfig('app-key')


TOKEN = {'access_token': 'local'}


class Opener:
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def open(self, req, timeout):
        self.calls.append((req.get_method(), req.full_url, dict(req.header_items())))
        raw = json.dumps(self.payload).encode()

        class R:
            status = 200

            def read(self, n=-1):
                return raw

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        return R()


def test_search_query_is_built_from_named_fields():
    o = Opener({'Data': [{'AssetType': 'ContractFutures', 'Symbol': 'GCG7', 'ExchangeId': 'COMEX',
                          'Description': 'Gold - Feb 2027'}]})
    rows = saxo.instrument_search(cfg(), TOKEN, 'gold', ['ContractFutures'], 'COMEX', 5, o)
    assert len(rows) == 1
    method, url, _ = o.calls[0]
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert method == 'GET' and url.startswith(saxo.SIM_GATEWAY + '/ref/v1/instruments?')
    assert query == {'$top': ['5'], 'Keywords': ['gold'], 'AssetTypes': ['ContractFutures'],
                     'ExchangeId': ['COMEX']}


@pytest.mark.parametrize('kwargs', [
    {}, {'keywords': ''}, {'keywords': 'x' * 65}, {'keywords': 'gold&$top=1000'},
    {'asset_types': ['NotAType']}, {'asset_types': ['Stock'] * 9},
    {'exchange': '../etc'}, {'exchange': 'COMEX;drop'}, {'keywords': 'gold', 'top': 0},
    {'keywords': 'gold', 'top': 101}, {'keywords': 'gold', 'top': True}])
def test_search_refuses_unbounded_or_unknown_criteria(kwargs):
    with pytest.raises(saxo.SaxoError):
        saxo.instrument_search(cfg(), TOKEN, opener=Opener({'Data': []}), **kwargs)


@pytest.mark.parametrize('path,ok', [
    ('/ref/v1/instruments', True),
    ('/ref/v1/instruments/details/12345/ContractFutures', True),
    ('/ref/v1/instruments/details/12345/NotAType', False),
    ('/ref/v1/instruments/details/abc/Stock', False),
    ('/ref/v1/instruments/details/1/Stock/extra', False),
    ('/ref/v1/instruments/details/1/Stock?x=1', False),
    ('/ref/v1/instruments/../port/v1/positions/me', False)])
def test_reference_paths_are_whitelisted(path, ok):
    assert saxo._ref_path_ok(path) is ok


def test_details_requires_positive_uic_and_known_type():
    o = Opener({'Uic': 12345, 'AssetType': 'ContractFutures', 'CurrencyCode': 'USD'})
    got = saxo.instrument_details(cfg(), TOKEN, 12345, 'ContractFutures', o)
    assert got['Uic'] == 12345
    assert o.calls[0][1].endswith('/ref/v1/instruments/details/12345/ContractFutures')
    for uic, asset in ((True, 'Stock'), (0, 'Stock'), (-1, 'Stock'), ('12345', 'Stock'),
                       (12345, 'NotAType'), (10 ** 13, 'Stock')):
        with pytest.raises(saxo.SaxoError):
            saxo.instrument_details(cfg(), TOKEN, uic, asset, Opener({'Uic': 1}))


def test_details_rejects_response_without_uic():
    with pytest.raises(saxo.SaxoError, match='unexpected instrument response'):
        saxo.instrument_details(cfg(), TOKEN, 1, 'Stock', Opener({'Symbol': 'X'}))


def test_paging_link_accepts_reference_search():
    url = saxo._paging_url(cfg(), '/sim/openapi/ref/v1/instruments?$skip=100')
    assert url == 'https://gateway.saxobank.com/sim/openapi/ref/v1/instruments?$skip=100'


def test_coverage_groups_by_exchange_and_flags_unknown_exchange():
    rows = [
        {'AssetType': 'ContractFutures', 'Symbol': 'GCG7', 'ExchangeId': 'COMEX'},
        {'AssetType': 'ContractFutures', 'Symbol': 'SIH7', 'ExchangeId': 'COMEX'},
        {'AssetType': 'ContractFutures', 'Symbol': 'HSIZ6', 'ExchangeId': 'HKEX'},
        {'AssetType': 'FxSpot', 'Symbol': 'XAUUSD', 'ExchangeId': ''}]
    cov = saxo.coverage(rows)
    assert cov['count'] == 4
    assert cov['exchanges']['COMEX'] == {'ContractFutures': 2}
    assert cov['exchanges']['HKEX'] == {'ContractFutures': 1}
    assert cov['exchanges']['unknown'] == {'FxSpot': 1}
    assert cov['symbols'] == ['GCG7', 'SIH7', 'HSIZ6', 'XAUUSD']


@pytest.mark.parametrize('bad', [
    [{'AssetType': 'NotAType', 'Symbol': 'X', 'ExchangeId': 'COMEX'}],
    [{'AssetType': 'Stock', 'ExchangeId': 'COMEX'}],
    [{'AssetType': 'Stock', 'Symbol': 'X', 'ExchangeId': 5}],
    ['not-a-dict']])
def test_coverage_refuses_invalid_rows(bad):
    with pytest.raises(saxo.SaxoError):
        saxo.coverage(bad)
