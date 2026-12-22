import sys
from types import SimpleNamespace

import pytest

from jobs import github_dispatch, trade_wake, watch_disclosures

ENV = {'GITHUB_TOKEN': ' t0ken ', 'GITHUB_REPOSITORY': 'owner/repo'}


@pytest.fixture
def fake_requests(monkeypatch):
    calls, answer = [], {'status': 204}

    def post(url, **kwargs):
        calls.append((url, kwargs))
        if isinstance(answer['status'], Exception):
            raise answer['status']
        return SimpleNamespace(status_code=answer['status'])
    monkeypatch.setitem(sys.modules, 'requests', SimpleNamespace(post=post))
    return calls, answer


def test_post_sends_one_main_dispatch(fake_requests):
    calls, _ = fake_requests
    assert github_dispatch.post('trade-wake.yml', ENV) == 204
    url, kwargs = calls[0]
    assert url == 'https://api.github.com/repos/owner/repo/actions/workflows/trade-wake.yml/dispatches'
    assert kwargs['json'] == {'ref': 'main'} and kwargs['timeout'] == (5, 15)
    assert kwargs['headers'] == {'Authorization': 'Bearer t0ken', 'Accept': 'application/vnd.github+json',
                                 'X-GitHub-Api-Version': '2022-11-28'}


@pytest.mark.parametrize('env', [{}, {'GITHUB_TOKEN': 'x'}, {'GITHUB_REPOSITORY': 'o/r'}])
def test_missing_settings_send_nothing(fake_requests, env):
    calls, _ = fake_requests
    with pytest.raises(RuntimeError, match='not_configured'):
        github_dispatch.post('x.yml', env)
    assert calls == []


@pytest.mark.parametrize('status', [403, 422, 500])
def test_callers_keep_their_own_error_types(fake_requests, status):
    _, answer = fake_requests
    answer['status'] = status
    with pytest.raises(RuntimeError) as wake:
        trade_wake.dispatch('spark-live.yml', ENV)
    assert type(wake.value) is RuntimeError and str(wake.value) == f'http_{status}'
    with pytest.raises(watch_disclosures.DispatchError) as relay:
        watch_disclosures.dispatch('disclosures.yml', ENV)
    assert relay.value.status == status and str(relay.value) == f'http_{status}'


def test_success_returns_quietly_and_timeouts_pass_through(fake_requests):
    calls, answer = fake_requests
    assert trade_wake.dispatch('spark-live.yml', ENV) is None
    assert watch_disclosures.dispatch('disclosures.yml', ENV) is None
    answer['status'] = TimeoutError('slow')
    with pytest.raises(TimeoutError):
        trade_wake.dispatch('spark-live.yml', ENV)
    assert len(calls) == 3   # No retries here.
