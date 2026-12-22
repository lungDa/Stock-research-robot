from datetime import date

from jobs import ledger_check as lc

KEY = {'TRADE_SIGNING_KEY': 'k' * 40, 'TRADE_OWNER_LINE_ID': 'U' + 'a' * 32}


def test_needs_key():
    assert lc.run({}, snapshot=lambda: ('', {}, [])) == {'state': 'failed', 'error': 'no_key'}


def test_clean_ledger_sends_nothing():
    sent = []
    assert lc.run(KEY, snapshot=lambda: ('', {}, []), send=lambda *a: sent.append(a)) == {'state': 'ok'}
    assert sent == []


def test_problem_alerts_owner_once_a_day():
    sent = []
    result = lc.run(KEY, snapshot=lambda: ('row_changed', {}, []), send=lambda *a: sent.append(a),
                    today=date(2026, 12, 22))
    assert result == {'state': 'problem', 'problem': 'row_changed', 'alerted': True}
    assert sent == [(KEY['TRADE_OWNER_LINE_ID'], lc.ALERT, 'ledger_check:2026-12-22')]


def test_field_edit_with_old_mac_is_caught(monkeypatch):
    """The case trade-wake cannot see: a holding intent set to done, MAC kept."""
    from app.db import Session
    from app.trading import live_ledger as ledger
    monkeypatch.setenv('TRADE_SIGNING_KEY', KEY['TRADE_SIGNING_KEY'])
    assert ledger.create_intent(KEY['TRADE_SIGNING_KEY'], 'z' * 20, KEY['TRADE_OWNER_LINE_ID'],
                                {'session': '2026-12-21', 'symbol': '2330'}, now=1_765_000_000)
    assert ledger.move_intent(ledger.get_intent('z' * 20), state='holding', reason='test')
    assert lc.run(KEY)['state'] == 'ok'
    with Session.begin() as s:
        s.get(ledger.LiveIntent, 'z' * 20).state = 'done'
    assert ledger.unkeyed_problem() == ''          # Invisible without the key...
    assert lc.run(KEY)['problem'] == 'row_changed'  # ...caught with it.
