from jobs import finmind_quota as fq


def run(fetch, store=None, used=lambda day: 7):
    store = {} if store is None else store
    return fq.run({'FINMIND_TOKEN': 'tok'}, fetch=fetch, read=lambda k, d=None: store.get(k, d),
                  write=store.__setitem__, used=used, clock=lambda: 1.0), store


def test_sample_is_stored_and_printed_without_the_token():
    result, store = run(lambda: (200, {'user_count': 12, 'api_request_limit': 600}))
    assert result == {'state': 'ok', 'stored': True, 'limit': 600, 'used': 12, 'own_used': 7, 'own_cap': fq.OWN_CAP}
    assert store[fq.KEY]['samples'][0]['limit'] == 600 and 'tok' not in str(result)


def test_errors_are_codes_and_history_is_bounded():
    result, _ = run(lambda: (402, {'msg': 'limit'}))
    assert result['state'] == 'failed' and result['error'] == 'http_402'
    def boom():
        raise ConnectionError('https://x?token=tok')
    result, _ = run(boom)
    assert result['error'] == 'ConnectionError' and 'tok' not in str(result)
    result, _ = run(lambda: (200, {'user_count': '1'}))
    assert result['error'] == 'unexpected_fields'
    store = {fq.KEY: {'samples': [{'at': i} for i in range(fq.KEEP)]}}
    run(lambda: (200, {'user_count': 1, 'api_request_limit': 2}), store)
    assert len(store[fq.KEY]['samples']) == fq.KEEP and store[fq.KEY]['samples'][-1]['limit'] == 2


def test_no_token_and_unreadable_counter():
    assert fq.run({}) == {'state': 'skipped', 'error': 'no_token'}
    def bad(day):
        raise RuntimeError('db')
    result, _ = run(lambda: (200, {'user_count': 1, 'api_request_limit': 2}), used=bad)
    assert result['own_used'] is None and result['state'] == 'ok'


def test_own_counter_reads_the_shared_budget():
    from app.db import init_db, reserve_budget
    init_db()
    from app.services.freshness import local_now
    day = str(local_now().date())
    before = fq.own_used(day)
    reserve_budget('finmind:' + day, 100)
    assert fq.own_used(day) == before + 1


def test_main_prints_numbers_only_and_sends_the_token_as_a_header(monkeypatch, capsys):
    import requests
    seen = {}

    class Reply:
        status_code = 200

        def json(self):
            return {'user_count': 3, 'api_request_limit': 600, 'email': 'someone@example.test'}

    def get(url, headers=None, timeout=None, allow_redirects=True):
        seen.update(url=url, headers=headers, redirects=allow_redirects)
        return Reply()
    monkeypatch.setattr(requests, 'get', get)
    monkeypatch.setenv('FINMIND_TOKEN', 'secret-token')
    fq.main()
    out = capsys.readouterr().out
    assert out.startswith('FINMIND_QUOTA ') and '"limit": 600' in out
    assert 'secret-token' not in out and 'example.test' not in out
    assert seen['headers'] == {'Authorization': 'Bearer secret-token'} and seen['redirects'] is False
    def boom(*a, **k):
        raise requests.ConnectionError('Bearer secret-token')
    monkeypatch.setattr(requests, 'get', boom)
    fq.main()
    out = capsys.readouterr().out
    assert 'secret-token' not in out and 'ConnectionError' in out
