import json
from unittest.mock import Mock

import pytest

from scripts import check_render_health as health


class Response:
    def __init__(self, body=b'{"status":"ok"}', status=200):
        self.body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def read(self, limit):
        return self.body[:limit]


def test_empty_variable_uses_existing_backend():
    assert health.checked_url('  ') == health.DEFAULT_URL


@pytest.mark.parametrize('url', [
    'http://example.onrender.com/health',
    'https://example.com/health',
    'https://example.onrender.com.evil.test/health',
    'https://user:password@example.onrender.com/health',
    'https://example.onrender.com:8443/health',
    'https://example.onrender.com/ready',
    'https://example.onrender.com/health?token=secret',
    'https://example.onrender.com/health#fragment',
])
def test_rejects_urls_that_are_not_public_health_endpoints(url):
    with pytest.raises(ValueError):
        health.checked_url(url)


def test_health_checks_once_and_reports_elapsed_time(monkeypatch, capsys):
    request = Mock(return_value=Response())
    monkeypatch.setattr(health, 'urlopen', request)
    ticks = iter([10.0, 10.0, 10.0, 12.5])
    monkeypatch.setattr(health.time, 'monotonic', lambda: next(ticks))
    health.check(health.checked_url(''))
    assert request.call_count == 1
    assert request.call_args.args[0].full_url == health.DEFAULT_URL
    assert request.call_args.kwargs == {'timeout': 65}
    output = capsys.readouterr().out
    assert 'HTTP 200 and status=ok' in output
    assert '2.50s' in output and 'LINE delivery is not verified' in output


@pytest.mark.parametrize('response', [
    Response(b'<html>Waking up</html>'),
    Response(b'{"status":"starting"}'),
    Response(b'[]'),
    Response(status=503),
    Response(b'x' * (health.MAX_BYTES + 1)),
])
def test_loading_or_invalid_response_never_reports_success(monkeypatch, capsys, response):
    monkeypatch.setattr(health, 'urlopen', Mock(return_value=response))
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        health.check(health.DEFAULT_URL)
    assert 'Confirmed' not in capsys.readouterr().out


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def http_error(code, retry_after=None):
    from email.message import Message
    from urllib.error import HTTPError
    headers = Message()
    if retry_after is not None:
        headers['Retry-After'] = retry_after
    return HTTPError(health.DEFAULT_URL, code, 'remote reason', headers, None)


def test_timeout_retries_within_the_budget_then_fails_with_fixed_text(monkeypatch):
    clock = Clock()

    def slow(request, timeout):
        clock.t += timeout
        raise TimeoutError('remote detail')
    request = Mock(side_effect=slow)
    monkeypatch.setattr(health, 'urlopen', request)
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    with pytest.raises(health.HealthCheckFailed) as caught:
        health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert request.call_count == 2 and clock.t <= health.BUDGET_SECONDS
    assert 'remote detail' not in str(caught.value)


def test_slow_body_counts_toward_the_budget(monkeypatch):
    clock = Clock()

    class Slow(Response):
        def read(self, limit):
            clock.t += 200
            return super().read(limit)
    monkeypatch.setattr(health, 'urlopen', Mock(return_value=Slow()))
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    with pytest.raises(health.HealthCheckFailed):
        health.check(health.DEFAULT_URL, sleep=clock.sleep)


def test_waking_429_is_retried_and_reports_attempts(monkeypatch, capsys):
    clock = Clock()
    request = Mock(side_effect=[http_error(429, '3'), http_error(503), Response()])
    monkeypatch.setattr(health, 'urlopen', request)
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert request.call_count == 3 and clock.t == 3 + 10
    out = capsys.readouterr().out
    assert 'HTTP 429' in out and 'after 3 attempts' in out and 'Confirmed' in out


@pytest.mark.parametrize('code', [400, 401, 403, 404, 500])
def test_other_http_errors_fail_at_once(monkeypatch, code):
    request = Mock(side_effect=http_error(code))
    monkeypatch.setattr(health, 'urlopen', request)
    with pytest.raises(health.HealthCheckFailed):
        health.check(health.DEFAULT_URL, sleep=lambda s: pytest.fail('no retry'))
    assert request.call_count == 1


def test_retry_after_is_bounded_and_attempts_are_capped(monkeypatch):
    clock = Clock()
    request = Mock(side_effect=[http_error(429, '3600'), Response()])
    monkeypatch.setattr(health, 'urlopen', request)
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert clock.t == health.MAX_WAIT
    clock.t = 0
    request = Mock(side_effect=http_error(429, '0'))
    monkeypatch.setattr(health, 'urlopen', request)
    with pytest.raises(health.HealthCheckFailed):
        health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert request.call_count == health.MAX_ATTEMPTS and clock.t == health.MIN_WAIT * (health.MAX_ATTEMPTS - 1)


def test_readiness_retries_only_an_edge_429(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    request = Mock(side_effect=http_error(503))  # The app answered: maybe the database is down.
    monkeypatch.setattr(health, 'urlopen', request)
    with pytest.raises(health.HealthCheckFailed):
        health.check(health.DEFAULT_URL, readiness=True, sleep=lambda s: pytest.fail('no retry'))
    assert request.call_count == 1
    request = Mock(side_effect=[http_error(429), Response(b'{"status":"ok","database":"ok"}')])
    monkeypatch.setattr(health, 'urlopen', request)
    health.check(health.DEFAULT_URL, readiness=True, sleep=clock.sleep)
    assert request.call_count == 2


def test_readiness_requires_database_ok(monkeypatch):
    request = Mock(side_effect=[Response(b'{"status":"ok","database":"ok"}'), Response()])
    monkeypatch.setattr(health, 'urlopen', request)
    health.check(health.DEFAULT_URL, readiness=True)
    assert request.call_args.args[0].full_url.endswith('/ready')
    with pytest.raises(RuntimeError, match='database=ok'):
        health.check(health.DEFAULT_URL, readiness=True)


def test_instant_429s_keep_retrying_through_a_90_second_cold_start(monkeypatch):
    """2026-12-22: edge 429s answered at once; the server came up after 90 s."""
    clock = Clock()

    def answer(request, timeout):
        if clock.t < 90:
            raise http_error(429)
        return Response()
    monkeypatch.setattr(health, 'urlopen', answer)
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert 90 <= clock.t <= health.BUDGET_SECONDS


def test_endless_429s_stop_inside_the_budget(monkeypatch):
    clock = Clock()
    request = Mock(side_effect=http_error(429))
    monkeypatch.setattr(health, 'urlopen', request)
    monkeypatch.setattr(health.time, 'monotonic', clock.monotonic)
    with pytest.raises(health.HealthCheckFailed):
        health.check(health.DEFAULT_URL, sleep=clock.sleep)
    assert clock.t <= health.BUDGET_SECONDS and request.call_count <= health.MAX_ATTEMPTS
