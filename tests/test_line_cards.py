"""LINE pushes as Flex cards: one card per item, one push per report, stable retries."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.channels import line
from app.services import line_cards as lc
from app.services.line_cards import visible_text

BANNED = ('規則：', '非報酬預測', '非未來報酬', '研究用', '詳細條件', 'Streamlit', '可說「',
          '此提醒', '可直接說', '不湊名額', '已套用', '快取收盤價為準', '非即時')


def clean(payload):
    return not any(word in visible_text(payload) for word in BANNED)


def bubbles(payload):
    out = []
    for m in payload:
        if m['type'] == 'flex':
            c = m['contents']
            out.extend(c['contents'] if c['type'] == 'carousel' else [c])
    return out


def stock(i, **extra):
    return {'symbol': f'{2300 + i}.TW', 'name': f'公司{i}', 'date': '2026-12-11', 'price': 100.0 + i,
            'currency': 'TWD', 'relaxation_round': i % 2,
            'rating': {'grade': '買', 'score': 80 - i, 'coverage': 90,
                       'checks': [{'label': 'ROE', 'passed': None if i == 0 else True}]}, **extra}


def ranking_report(n):
    return {'items': [stock(i) for i in range(n)], 'round': 1, 'slot_label': '19:30', 'target_date': '2026-12-11',
            'eligible': 1500, 'matched': 36, 'universe_partial': False, 'missing_markets': ['TWO']}


# --- channel -------------------------------------------------------------

def test_push_messages_sends_one_request_and_validates(monkeypatch):
    sent = []
    monkeypatch.setattr(line, 'send', lambda endpoint, payload, key: sent.append((endpoint, payload, key)))
    msgs = [{'type': 'text', 'text': 'a'}, {'type': 'flex', 'altText': 'b', 'contents': {}}]
    line.push_messages('U', msgs, 'k1')
    assert sent == [('push', {'to': 'U', 'messages': msgs}, 'k1')]
    for bad in ([], [{'type': 'text', 'text': 'x'}] * 6, [{'type': 'image'}], 'text'):
        with pytest.raises(ValueError):
            line.push_messages('U', bad, 'k')
    line.push_payload('U', 'plain', 'k2')
    line.push_payload('U', {'type': 'flex', 'altText': 'x', 'contents': {}}, 'k3')
    line.push_payload('U', msgs, 'k4')
    assert [s[1]['messages'][0]['type'] for s in sent[1:]] == ['text', 'flex', 'text']
    with pytest.raises(ValueError):
        line.push_payload('U', 3, 'k5')


# --- builders and limits ------------------------------------------------

def test_carousels_split_at_ten_and_stay_under_limits():
    cards = [lc.bubble(f'公司{i}', f'{i}.TW', [('價格', 'TWD 100.00')]) for i in range(30)]
    msgs = lc.flex(cards, 'x' * 2000)
    assert [len(m['contents']['contents']) for m in msgs] == [10, 10, 10]
    for m in msgs:
        lc.check(m)
        assert len(m['altText']) <= lc.MAX_ALT_TEXT
        assert lc.size(m) <= lc.MAX_MESSAGE_BYTES
    single = lc.flex(cards[:1], 'one')
    assert single[0]['contents']['type'] == 'bubble'


def test_text_is_clipped_in_utf16_units_and_bad_values_rejected():
    assert lc.clip('😀' * 50, 10).endswith('…') and len('😀' * 4) * 2 <= 10
    assert lc._utf16_len(lc.clip('😀' * 50, 10)) <= 10
    with pytest.raises(lc.CardError):
        lc.bubble('')
    with pytest.raises(lc.CardError):
        lc.size({'x': float('nan')})
    card = lc.bubble('t', rows=[('a', float('inf')), ('b', None), ('c', 'ok')])
    assert visible_text(card).split('\n') == ['t', 'c', 'ok']
    with pytest.raises(lc.CardError):
        lc.one_push([{'type': 'text', 'text': 'x'}] * 6)


def test_button_only_for_safe_https_url():
    assert 'footer' not in lc.bubble('t', url='http://example.com')
    assert 'footer' not in lc.bubble('t', url='https://u:p@example.com')
    url = lc.symbol_url('https://example.com/app/', '2330.TW&x=1')
    card = lc.bubble('t', url=url)
    assert card['footer']['contents'][0]['action']['uri'] == 'https://example.com/app?symbol=2330.TW%26x%3D1'
    assert lc.symbol_url('https://example.com', '') is None


def test_single_push_falls_back_to_the_same_data_as_text(capsys):
    def boom():
        raise lc.CardError('too big')
    assert lc.single_push(boom, '原文資料', 'unit') == '原文資料'
    assert json.loads(capsys.readouterr().out.strip().replace("'", '"'))['source'] == 'unit'
    assert lc.single_push(lambda: [lc.text_message('a')] * 6, 'fallback', 'unit') == 'fallback'


# --- each push ----------------------------------------------------------

def test_top10_is_one_push_with_summary_and_one_card_per_stock():
    from jobs.recommend import ranking_payload
    payload = ranking_payload(ranking_report(10), 'https://example.com')
    assert [m['type'] for m in payload] == ['text', 'flex']
    assert '可評估 1500 檔｜符合 36 檔｜列出 10 檔' in payload[0]['text'] and '未涵蓋市場：上櫃' in payload[0]['text']
    cards = bubbles(payload)
    assert len(cards) == 10 and all('footer' in c for c in cards)
    first = visible_text(cards[0])
    assert '第1名｜公司0' in first and '部分加分資料缺漏' in first and 'TWD 100.00' in first
    assert '第 1 輪' in visible_text(cards[1]) and '放寬' not in first
    assert clean(payload)
    no_url = ranking_payload(ranking_report(10), 'http://bad')
    assert len(bubbles(no_url)) == 10 and not any('footer' in c for c in bubbles(no_url))
    assert ranking_payload(ranking_report(0), '') .startswith('股海燈塔｜個人排名 19:30')


def test_signal_change_is_one_card():
    from jobs import notify
    d = stock(0)
    payload = notify.payload(d, '觀望')
    assert len(payload) == 1 and payload[0]['contents']['type'] == 'bubble'
    text = visible_text(payload)
    assert '觀望 → 買' in text and '缺資料：ROE' in text and '2300／上市' in text and clean(payload)


def test_four_modes_one_card_per_mode_and_gap_marked():
    from jobs.recommend import four_payload
    from app.day_trader.reporting import summary
    report = {'as_of': '2026-12-11', 'scope': 'personal_watchlist',
              'rankings': {'combined': [{'symbol': '2330.TW', 'name': '台積電'}], 'long_term': [], 'swing': [],
                           'intraday': []}}
    payload = four_payload(report, summary)
    cards = bubbles(payload)
    assert [visible_text(c).split('\n')[0] for c in cards] == ['綜合', '長期', '波段', '當沖']
    assert '2330.TW 台積電' in visible_text(cards[0]) and '資料不足' in visible_text(cards[1])
    assert '僅個人追蹤清單，非全市場。' in payload[0]['text']
    assert four_payload({'as_of': None}, summary) is None


def test_watch_digest_thirty_symbols_is_one_push(monkeypatch):
    from jobs import watch_digest
    rows = {}
    symbols = []
    for i in range(30):
        s = stock(i)
        s['history'] = [{'date': '2026-12-10', 'close': 99.0}, {'date': '2026-12-11', 'close': s['price']}]
        rows[s['symbol']] = s
        symbols.append(s['symbol'])
    symbols.append('6488.TWO')
    payload = watch_digest.payload('U', datetime(2026, 12, 11).date(), symbols, rows)
    assert len(payload) == 5 and payload[0]['text'] == '股海燈塔｜每日追蹤報告 2026-12-11'
    cards = bubbles(payload)
    assert len(cards) == 31 and '行情不足' in visible_text(cards[-1])
    assert '+1.01%' in visible_text(cards[0])
    assert '公司' not in payload[1]['altText']  # no holdings in the lock-screen preview
    assert clean(payload)
    stale = watch_digest.payload('U', datetime(2026, 12, 12).date(), symbols[:1], rows)
    assert '舊行情／待更新' in visible_text(stale)


def test_defensive_status_card_then_one_card_per_symbol():
    from app.services.defensive_notifications import payload
    items = [{'symbol': f'{2300 + i}.TW', 'score': 0.5 + i / 100} for i in range(10)]
    msgs = payload('first', 3, '2026-12-11T19:00:00+08:00', items)
    cards = bubbles(msgs)
    assert len(msgs) == 2 and len(cards) == 11
    assert '風險 Level 3' in visible_text(cards[0]) and '50.0%' in visible_text(cards[1])
    low = payload('resolved', 1, 's', items)
    assert len(bubbles(low)) == 1
    empty = payload('first', 3, 's', [])
    assert '目前沒有可用的當期篩選排名' in visible_text(empty)


# --- outbox ---------------------------------------------------------------

def test_list_entry_is_one_push_with_stable_key_and_legacy_entries_unchanged(monkeypatch):
    from uuid import uuid4
    from app.db import get
    from jobs import recommend
    calls = []

    def multi(user, payload, key):
        calls.append(('multi', payload, key))
        if len(calls) == 1:
            raise TimeoutError('uncertain')
    monkeypatch.setattr(recommend, 'push_messages', multi)
    monkeypatch.setattr(recommend, 'push_message', lambda *a: calls.append(('one',) + a[1:]))
    monkeypatch.setattr(recommend, 'push', lambda *a: calls.append(('text',) + a[1:]))
    key = 'cards:' + str(uuid4())
    payload = recommend.ranking_payload(ranking_report(3), 'https://example.com')
    with pytest.raises(TimeoutError):
        recommend.deliver('U', key, [payload], False, 100)
    assert recommend.deliver('U', key, [['changed']], False, 100) == 99
    assert calls[0] == calls[1] and get(key)['messages'][0]['sent']
    legacy = 'legacy:' + str(uuid4())
    recommend.deliver('U', legacy, ['summary', {'type': 'flex', 'altText': 'a', 'contents': {}}], False, 100)
    assert [c[0] for c in calls[2:]] == ['text', 'one']


# --- disclosures ----------------------------------------------------------

@pytest.fixture
def notices():
    from app.services import disclosures as d
    from tests.test_disclosures import MATERIAL_TW
    who = {'Ualice': {'3443.TW'}}

    def make(n, start=0):
        events = [d.parse_material({**MATERIAL_TW, '主旨 ': f'公告{i}'}, 'TW') for i in range(start, start + n)]
        d.ingest(events, who)
        return events
    return d, make


def test_disclosures_become_cards_fifty_per_push(notices):
    d, make = notices
    make(60)
    pages = []
    r = d.send_pending(lambda u, p, k: pages.append((p, k)), 100)
    assert r['sent'] == 2 and [len(bubbles(p)) for p, _ in pages] == [50, 10]
    assert all(len(p) <= 5 for p, _ in pages)
    assert '公告0' in visible_text(pages[0][0]) and '公告59' in visible_text(pages[1][0])


def test_disclosure_retry_reuses_snapshot_even_after_a_correction(notices):
    d, make = notices
    events = make(1)
    seen = []

    def fail(user, payload, key):
        seen.append((payload, key))
        raise RuntimeError('lost')
    assert d.send_pending(fail, 100)['failed'] == 1
    # A correction after the first attempt must not change the attempted batch.
    d.ingest([{**events[0], 'revision': 'r2', 'subject': '更正後'}], {'Ualice': {'3443.TW'}})
    d.send_pending(lambda u, p, k: seen.append((p, k)), 100)
    assert seen[0] == seen[1]
    assert '更正後' not in visible_text(seen[1][0])


def test_attempted_batch_expires_23_hours_after_first_attempt(notices):
    d, make = notices
    make(1)
    keys = []

    def fail(user, payload, key):
        keys.append(key)
        raise RuntimeError('lost')
    d.send_pending(fail, 100)
    later = datetime.now(timezone.utc) + timedelta(hours=23, minutes=5)
    r = d.send_pending(lambda *a: keys.append('again'), 100, now=later)
    assert r['expired'] == 1 and keys[-1] != 'again'


def test_legacy_batch_without_snapshot_resends_the_same_text(notices):
    from sqlalchemy import select
    from app.db import Session
    d, make = notices
    make(2)
    with Session.begin() as s:
        for row in s.scalars(select(d.DisclosureDelivery).where(d.DisclosureDelivery.status == 'pending')).all():
            row.batch = 'legacy-batch'
    sent = []
    d.send_pending(lambda u, p, k: sent.append((p, k)), 100)
    assert len(sent) == 1 and isinstance(sent[0][0], str) and sent[0][1] == 'legacy-batch'
    assert '公告0' in sent[0][0] and '公告1' in sent[0][0]


def test_card_failure_falls_back_to_complete_text_pages(notices, monkeypatch):
    d, make = notices
    make(3)
    monkeypatch.setattr(d, '_cards_payload', lambda items: (_ for _ in ()).throw(lc.CardError('x')))
    sent = []
    assert d.send_pending(lambda u, p, k: sent.append(p), 100)['sent'] == 1
    assert isinstance(sent[0], str) and all(f'公告{i}' in sent[0] for i in range(3))


# --- review round 1 regressions --------------------------------------------

def test_unsubscribing_one_symbol_stops_the_whole_attempted_batch(notices):
    from tests.test_disclosures import MATERIAL_TWO
    d, make = notices
    make(1)
    d.ingest([d.parse_material(MATERIAL_TWO, 'TWO')], {'Ualice': {'3443.TW', '6488.TWO'}})
    first = []

    def fail(user, payload, key):
        first.append(payload)
        raise RuntimeError('lost')
    d.send_pending(fail, 100)
    assert len(bubbles(first[0])) == 2
    again = []
    r = d.send_pending(lambda *a: again.append(a), 100, allowed=lambda u, sym: sym == '3443.TW')
    assert again == [] and r['dropped'] == 2


def test_text_fallback_respects_utf16_limit(monkeypatch):
    text = '😀' * 3000
    out = lc.single_push(lambda: [], text, 'unit')
    assert lc.text_units(out) <= lc.MAX_TEXT
    sent = []
    monkeypatch.setattr(line, 'send', lambda e, payload, k: sent.append(payload))
    line.push('U', text, 'k')
    assert lc.text_units(sent[0]['messages'][0]['text']) <= 4900
    assert lc.clip_text('a\nb', 10) == 'a\nb'


def test_malformed_https_url_gets_no_button():
    for bad in ('https://bad host/app', 'https://exa mple.com', 'https://example.com/\x07', 'https://-x.com',
                'https://example.com/<a>', 'https://example.com/\n', 'https://example.com/%',
                'https://example.com/%ZZ', 'https://example.com/%2'):
        assert lc.symbol_url(bad, '2330.TW') is None, bad
        assert 'footer' not in lc.bubble('t', url=bad)
    assert lc.symbol_url('https://stock-research-robot.onrender.com', '2330.TW').endswith('?symbol=2330.TW')
    assert lc.https_origin('https://example.com/a%20b') == 'https://example.com/a%20b'


def test_legacy_batch_text_is_byte_identical(notices):
    from sqlalchemy import select
    from app.db import Session
    d, make = notices
    make(2)
    with Session.begin() as s:
        rows = s.scalars(select(d.DisclosureDelivery).where(d.DisclosureDelivery.status == 'pending')
                         .order_by(d.DisclosureDelivery.id)).all()
        for row in rows:
            row.batch = 'legacy-exact'
        expected = '\n\n'.join(r.text for r in rows)
    sent = []
    d.send_pending(lambda u, p, k: sent.append(p), 100)
    assert sent == [expected]


def test_text_fallback_pages_split_without_losing_notices(notices, monkeypatch):
    d, make = notices
    events = make(12)
    monkeypatch.setattr(d, '_cards_payload', lambda items: (_ for _ in ()).throw(lc.CardError('x')))
    from sqlalchemy import select
    from app.db import Session
    with Session.begin() as s:
        for row in s.scalars(select(d.DisclosureDelivery)).all():
            row.text = row.text + '\n' + '長' * 900
    sent = []
    r = d.send_pending(lambda u, p, k: sent.append(p), 100)
    assert r['sent'] == len(sent) > 1
    joined = '\n'.join(sent)
    assert all(f'公告{i}' in joined for i in range(12))
    assert all(lc.text_units(p) <= 4900 for p in sent)


def test_mixed_legacy_outbox_resends_only_the_unsent_entry(monkeypatch):
    from uuid import uuid4
    from app.db import put
    from jobs import recommend
    key = 'mixed:' + str(uuid4())
    flex = {'type': 'flex', 'altText': 'a', 'contents': {}}
    put(key, {'created_at': __import__('time').time(), 'messages': [
        {'text': 'summary', 'retry_key': 'k1', 'sent': True},
        {'text': flex, 'retry_key': 'k2', 'sent': False}]})
    calls = []
    monkeypatch.setattr(recommend, 'push', lambda *a: calls.append(('text',) + a))
    monkeypatch.setattr(recommend, 'push_message', lambda *a: calls.append(('one',) + a))
    monkeypatch.setattr(recommend, 'push_messages', lambda *a: calls.append(('multi',) + a))
    recommend.deliver('U', key, [['new payload']], False, 100)
    assert calls == [('one', 'U', flex, 'k2')]
