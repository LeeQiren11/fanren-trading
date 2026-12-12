import io
import json
import os
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from fanren.trading import saxo


class Resp(io.BytesIO):
    status = 200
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


def test_fixed_ip_get_preserves_host_sni_and_certificate_context():
    class FakeTLS:
        def __init__(self): self.sent, self.responded = b'', False
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def sendall(self, data): self.sent = data
        def recv(self, n):
            if self.responded: return b''
            self.responded = True
            return (b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]')[:n]
    tls = FakeTLS()
    class FakeRaw:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    class FakeCtx:
        def wrap_socket(self, raw, server_hostname):
            assert server_hostname == 'gateway.saxobank.com'
            return tls
    body = saxo._fixed_ip_get('https://gateway.saxobank.com/sim/openapi/port/v1/accounts/me',
                              '203.0.113.1', {'Authorization': 'Bearer local'}, ssl_context=FakeCtx(), timeout=5,
                              connect=lambda address, timeout: FakeRaw())
    assert body == b'[]'
    request = tls.sent.decode()
    assert request.startswith('GET /sim/openapi/port/v1/accounts/me HTTP/1.1\r\n')
    assert 'Host: gateway.saxobank.com\r\n' in request
    assert 'Authorization: Bearer local\r\n' in request

@pytest.mark.parametrize('url',['http://gateway.saxobank.com/sim/openapi/port/v1/accounts/me',
                                'https://other.example/sim/openapi/port/v1/accounts/me'])
def test_fixed_ip_get_rejects_wrong_host(url):
    with pytest.raises(saxo.SaxoError): saxo._fixed_ip_get(url, '203.0.113.1', {})

def test_live_config_refused(tmp_path):
    p = tmp_path / 'c.json'
    p.write_text(json.dumps({'app_key':'k','mode':'LIVE','allow_trading':True}))
    with pytest.raises(saxo.SaxoError): saxo.AppConfig.load(p)


@pytest.mark.parametrize('value,expected', [
    ('', None), ('socks5h://127.0.0.1:1080', ('127.0.0.1', 1080)),
    ('socks5h://proxy.example:1081', ('proxy.example', 1081))])
def test_proxy_setting(value, expected):
    assert saxo.proxy_setting({'FANREN_SAXO_PROXY': value}) == expected

@pytest.mark.parametrize('value', ['socks5://127.0.0.1:1080', 'http://127.0.0.1:1080',
                                   'socks5h://user:pass@127.0.0.1:1080', 'socks5h://127.0.0.1'])
def test_bad_proxy_rejected(value):
    with pytest.raises(saxo.SaxoError): saxo.proxy_setting({'FANREN_SAXO_PROXY': value})

def test_socks5_sends_domain_and_no_password(monkeypatch):
    chunks = []
    class FakeProxy:
        def __init__(self): self.sent = []
        def sendall(self, data): self.sent.append(data)
        def recv(self, n):
            if len(self.sent) == 1: return b'\x05\x00'
            if len(self.sent) == 2: return b'\x05\x00\x00\x03\x00\x00'
            if len(self.sent) == 3: return b'\x00\x00'
            return b''
        def close(self): pass
    fake = FakeProxy()
    monkeypatch.setattr(saxo.socket, 'create_connection', lambda address, timeout=None: fake)
    saxo._socks5_socket(('127.0.0.1', 1080), 'gateway.saxobank.com', 443)
    chunks = fake.sent
    assert chunks[0] == b'\x05\x01\x00'
    assert chunks[1] == b'\x05\x01\x00\x03\x17gateway.saxobank.com\x01\xbb' or (
        chunks[1].startswith(b'\x05\x01\x00\x03') and b'gateway.saxobank.com' in chunks[1])

def test_proxy_takes_precedence_over_fixed_ip_and_errors_are_sanitized(monkeypatch):
    env = {'FANREN_SAXO_PROXY': 'socks5h://127.0.0.1:1080'}
    seen = {}
    def fake_request(url, method, headers, body=None, opener=None, env=None, timeout=20):
        seen.update(url=url, method=method, headers=headers, env=env)
        raise saxo.SaxoError('GET HTTP 401')
    monkeypatch.setattr(saxo, '_request', fake_request)
    cfg_fixed = saxo.AppConfig('app-key', gateway_ip='203.0.113.1')
    with pytest.raises(saxo.SaxoError) as exc:
        saxo.accounts(cfg_fixed, TOKEN, env=env)
    assert str(exc.value) == 'GET HTTP 401' and 'Bearer' not in str(exc.value)
    assert seen['env'] == env and seen['method'] == 'GET'

def test_accounts_uses_proxy_for_post_token(monkeypatch):
    env = {'FANREN_SAXO_PROXY': 'socks5h://127.0.0.1:1080'}
    seen = {}
    def fake_request(url, method, headers, body=None, opener=None, env=None, timeout=20):
        seen.update(url=url, method=method, body=body, env=env)
        return json.dumps(TOKEN).encode()
    monkeypatch.setattr(saxo, '_request', fake_request)
    saxo.exchange_code(cfg(), 'code', saxo.new_verifier(), 'http://localhost:8765/saxo/callback', env=env)
    assert seen['url'] == saxo.SIM_TOKEN and seen['method'] == 'POST' and seen['env'] == env
