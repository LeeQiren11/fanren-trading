import io
import json
import os
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from fanren.trading import saxo


class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): self.close()


class Opener:
    def __init__(self, payload, status=200): self.payload, self.status, self.calls = payload, status, []
    def open(self, req, timeout):
        self.calls.append((req.full_url, req.data, dict(req.header_items())))
        if isinstance(self.payload, Exception): raise self.payload
        return Resp(json.dumps(self.payload).encode())


def cfg():
    return saxo.AppConfig('app-key', gateway_ip=None)


def test_rfc7636_vector():
    assert saxo.challenge('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk') == 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM'

def test_authorize_url_is_sim_only_and_has_no_secret():
    url = saxo.authorize_url(cfg(), 'http://localhost:8765/saxo/callback', 'state-1', saxo.new_verifier())
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert url.startswith('https://sim.logonvalidation.net/authorize?')
    assert q['client_id'] == ['app-key'] and q['code_challenge_method'] == ['S256']
    assert q['state'] == ['state-1'] and 'client_secret' not in q

@pytest.mark.parametrize('verifier',['too-short','x'*129,'a'*43+' '])
def test_bad_verifier_rejected(verifier):
    with pytest.raises(saxo.SaxoError): saxo.challenge(verifier)

TOKEN = dict(access_token='local-only-not-a-real-token', token_type='Bearer', expires_in=1200,
             refresh_token='refresh')

def test_token_exchange_keeps_secret_out_of_errors():
    o = Opener(TOKEN)
    got = saxo.exchange_code(cfg(), 'code', saxo.new_verifier(), 'http://localhost:8765/saxo/callback', o)
    assert got['access_token'] == TOKEN['access_token']
    form = urllib.parse.parse_qs(o.calls[0][1].decode())
    assert form['grant_type'] == ['authorization_code']
    bad = Opener(urllib.error.HTTPError('u', 401, 'Bearer secret-token-value leaked', {}, None))
    with pytest.raises(saxo.SaxoError) as exc:
        saxo.exchange_code(cfg(), 'code', saxo.new_verifier(), 'u', bad)
    assert 'secret' not in str(exc.value)

def test_token_file_private(tmp_path):
    p = tmp_path / 'nested' / 'token.json'
    saxo.save_token(p, TOKEN)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert saxo.load_token(p)['access_token'] == TOKEN['access_token']

def test_accounts_validate_shape():
    assert saxo.accounts(cfg(), TOKEN, Opener({'data':[{'accountid':'x'}]})) == [{'accountid':'x'}]
    with pytest.raises(saxo.SaxoError):
        saxo.accounts(cfg(), TOKEN, Opener({'data': 'not-a-list'}))
    with pytest.raises(saxo.SaxoError):
        saxo.accounts(cfg(), TOKEN, Opener(OSError()))

def test_refresh_uses_code_verifier():
    o = Opener(TOKEN)
    saxo.refresh(cfg(), 'refresh-1', 'verifier-1', o)
    form = urllib.parse.parse_qs(o.calls[0][1].decode())
    assert form['grant_type'] == ['refresh_token'] and form['code_verifier'] == ['verifier-1']

def test_callback_state_mismatch_does_not_set_code():
    server = object.__new__(http_server_stub := type('S', (), {}))
    server.expect_state, server.callback_path, server.auth_code = 'good', '/saxo/callback', None
    h = object.__new__(saxo._Handler)
    h.server = server
    h.path = '/saxo/callback?code=x&state=bad'
    h.send_response = lambda code: None
    h.send_header = lambda *a: None
    h.end_headers = lambda: None
    h.wfile = io.BytesIO()
    h.do_GET()
    assert server.auth_code is None

def test_live_config_refused(tmp_path):
    p = tmp_path / 'c.json'
    p.write_text(json.dumps({'app_key':'k','mode':'LIVE','allow_trading':True}))
    with pytest.raises(saxo.SaxoError): saxo.AppConfig.load(p)
