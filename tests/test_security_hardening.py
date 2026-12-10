"""Security review fixes (2026-12-10)."""
import logging
from fastapi.testclient import TestClient
from app.api.server import app
from app.db import get

LEGACY = {'Authorization': 'Bearer aaaaaaaaaaaaaaaaaaaaaaaa'}


def test_legacy_token_needs_explicit_opt_in(monkeypatch):
    with TestClient(app) as c:
        assert c.get('/watchlist', headers=LEGACY).status_code == 200
        monkeypatch.delenv('ALLOW_LEGACY_TOKEN_LOGIN')
        assert c.get('/watchlist', headers=LEGACY).status_code == 403


def test_logout_with_unknown_token_writes_nothing():
    from app.api.line_login import digest
    token = 'x' * 64
    with TestClient(app) as c:
        assert c.post('/auth/logout', headers={'Authorization': 'Bearer ' + token}).json() == {'ok': True}
    assert get('auth:session:' + digest(token)) is None


def test_oversized_webhook_is_refused_before_reading(monkeypatch):
    import app.api.server as server
    monkeypatch.setattr(server, 'WEBHOOK_MAX_BYTES', 10)
    with TestClient(app) as c:
        response = c.post('/line/webhook', content=b'x' * 11, headers={'x-line-signature': 'bad'})
    assert response.status_code == 413


def test_access_log_hides_auth_query_strings():
    from app.api.server import _RedactAuthQuery
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s - "%s %s HTTP/%s" %d',
                               ('1.2.3.4:0', 'GET', '/auth/line/callback?code=secret&state=s', '1.1', 303), None)
    _RedactAuthQuery().filter(record)
    assert 'secret' not in record.getMessage() and '/auth/line/callback?[redacted]' in record.getMessage()
    other = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s - "%s %s HTTP/%s" %d',
                              ('1.2.3.4:0', 'GET', '/public/quote/2330?x=1', '1.1', 200), None)
    _RedactAuthQuery().filter(other)
    assert '/public/quote/2330?x=1' in other.getMessage()


def test_webhook_without_length_is_capped_by_received_bytes(monkeypatch):
    import app.api.server as server
    monkeypatch.setattr(server, 'WEBHOOK_MAX_BYTES', 10)
    def chunks():
        yield b'x' * 6
        yield b'x' * 6
    with TestClient(app) as c:
        response = c.post('/line/webhook', content=chunks(), headers={'x-line-signature': 'bad'})
    assert response.status_code == 413
