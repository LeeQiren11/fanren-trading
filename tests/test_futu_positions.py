from decimal import Decimal
import pytest
from fanren.trading.futu import PaperReader, PaperAccount, FutuError
from test_futu_reader import ROW, CashTransport

P = dict(pstn_id='position-1',pstn_type=0,market=100,symbol='AAPL',qty='10',qty_avbl='4',cost_price='220',cur_price='225',mv='2250')

def read(rows):
    t=CashTransport(dict(positions=rows))
    out=PaperReader(lambda:'fixture',frozenset({'trade:read'}),t).positions(PaperAccount(ROW['account_id'],100,1))
    assert t.calls[-1][0].full_url.endswith('/positions?market=100')
    return out

def test_available_quantity_is_not_total():
    p,=read([P])
    assert p['qty']==Decimal(10) and p['qty_avbl']==Decimal(4)

def test_short_quantity_preserved():
    p,=read([{**P,'pstn_type':1,'qty':'-50','qty_avbl':'-30','mv':'-4250'}])
    assert p['qty']==Decimal(-50) and p['qty_avbl']==Decimal(-30)

def test_explicit_empty_is_flat():
    assert read([])==()

@pytest.mark.parametrize('change',[{'market':1},{'qty_avbl':'11'},{'qty':'-10'}, {'qty_avbl':None}, {'cur_price':'NaN'},{'pstn_type':True}])
def test_bad_position_rejected(change):
    with pytest.raises(FutuError): read([{**P,**change}])

def test_duplicates_not_double_counted():
    with pytest.raises(FutuError): read([P,P])
