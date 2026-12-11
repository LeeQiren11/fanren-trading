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
