import io
import json
import urllib.error
import pytest
from fanren.trading.futu import PaperReader, FutuError, HOST, ACCOUNTS, NoRedirect

ROW = dict(account_id='18446744073709551615', market_id=100,account_type=1,broker_id=0)

class Transport:
    def __init__(self,payload): self.payload,self.calls=payload,[]
    def open(self,req,timeout):
        self.calls.append((req,timeout))
        if isinstance(self.payload,Exception): raise self.payload
        return io.BytesIO(json.dumps(self.payload).encode())


def test_documented_paper_account_schema():
    transport=Transport(dict(ret_code=0,data=dict(accounts=[ROW])))
    accounts=PaperReader(lambda:'offline-fixture',frozenset({'trade:read'}),transport).accounts()
    assert accounts[0].account_id==ROW['account_id']
    req,timeout=transport.calls[0]
    assert req.full_url==HOST+ACCOUNTS and req.get_method()=='GET' and timeout==15
    assert accounts[0].market_id==100

@pytest.mark.parametrize('payload', [dict(ret_code=0),dict(ret_code=False,data=dict(accounts=[])),
    dict(ret_code=0,data=dict(accounts=[ROW,ROW])),
    dict(ret_code=0,data=dict(accounts=[{**ROW,'account_id':18446744073709551615}])),
    dict(ret_code=0,data=dict(accounts=[{**ROW,'broker_id':1}])),
    dict(ret_code=-9,ret_msg='sensitive server text')])
def test_fail_closed_without_leaking_response(payload):
    transport=Transport(payload)
    with pytest.raises(FutuError) as exc:
        PaperReader(lambda:'offline-fixture',frozenset({'trade:read'}),transport).accounts()
    assert 'sensitive' not in str(exc.value)
    assert len(transport.calls)==1

def test_read_scope_required_before_network():
    transport=Transport({})
    with pytest.raises(FutuError): PaperReader(lambda:'offline-fixture',frozenset(),transport).accounts()
    assert not transport.calls

@pytest.mark.parametrize('status',[301,401,429,503])
def test_no_silent_retry(status):
    transport=Transport(urllib.error.HTTPError(HOST,status,'secret',{},None))
    with pytest.raises(FutuError,match=f'HTTP {status}'):
        PaperReader(lambda:'offline-fixture',frozenset({'trade:read'}),transport).accounts()
    assert len(transport.calls)==1

def test_redirect_refused():
    assert NoRedirect().redirect_request(None,None,302,'',{},'https://example.org') is None


CASH = dict(balance='1000.01', hold='2.00', max_power_long='2000', total_asset='999',
            mv='-1.01', long_mv='10', short_mv='-11.01', unrealized_profit=None, realized_profit=None)

class CashTransport(Transport):
    def open(self, req, timeout):
        self.calls.append((req, timeout))
        data = dict(accounts=[ROW]) if req.full_url.endswith('/accounts') else self.payload
        return io.BytesIO(json.dumps(dict(ret_code=0, data=data)).encode())

def test_cash_preserves_precision_and_null():
    from decimal import Decimal
    from fanren.trading.futu import PaperAccount
    t = CashTransport(CASH)
    data = PaperReader(lambda:'fixture', frozenset({'trade:read'}), t).cash(PaperAccount(ROW['account_id'],100,1))
    assert data['balance'] == Decimal('1000.01')
    assert data['currency'] == 'USD' and data['realized_profit'] is None
    assert len(t.calls) == 2 and t.calls[1][0].full_url.endswith('/'+ROW['account_id']+'/cash-info')

@pytest.mark.parametrize('bad', [[], {}, {**CASH,'balance':0}, {**CASH,'hold':'-1'},
                                {**CASH,'balance':'NaN'}, {**CASH,'balance':None}])
def test_missing_or_invalid_cash_is_not_zero(bad):
    from fanren.trading.futu import PaperAccount
    with pytest.raises(FutuError):
        PaperReader(lambda:'fixture',frozenset({'trade:read'}),CashTransport(bad)).cash(PaperAccount(ROW['account_id'],100,1))

def test_unlisted_account_never_requested():
    from fanren.trading.futu import PaperAccount
    t = CashTransport(CASH)
    with pytest.raises(FutuError):
        PaperReader(lambda:'fixture',frozenset({'trade:read'}),t).cash(PaperAccount('123',100,1))
    assert len(t.calls)==1

def test_real_endpoint_never_requested():
    t = Transport({})
    with pytest.raises(FutuError):
        PaperReader(lambda:'fixture',frozenset({'trade:read'}),t)._get('/api/v1.0/trade/accounts')
    assert not t.calls
