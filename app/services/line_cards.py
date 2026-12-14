"""LINE Flex cards for proactive pushes: one bubble per item, data only.

Builders never send anything. Every message object is checked against
conservative LINE limits before it is stored in an outbox; callers fall back
to their plain text, inside the same single push, when a builder returns None.
"""
import json
import math
import re
from urllib.parse import urlencode, urlsplit

from app.day_trader.ranking import empty_reason

# Conservative limits. LINE's current reference allows 12 bubbles per
# carousel, 30 KB per bubble, 50 KB per carousel and 1,500 characters of
# altText; older material lists 10 / 10 KB / 50 KB / 400.
MAX_BUBBLES = 10
MAX_BUBBLE_BYTES = 10_000
MAX_MESSAGE_BYTES = 25_000
MAX_ALT_TEXT = 400
MAX_OBJECTS = 5  # message objects in one push; LINE bills the request once per recipient
MAX_TEXT = 4900
MAX_URI = 1000

GRADE_COLORS = {'強力買': '#C62828', '買': '#E65100', '觀望': '#546E7A', '資料不足': '#9E9E9E'}
MUTED = '#888888'
WARN = '#B71C1C'


class CardError(ValueError):
    """A card could not be built inside the limits; use the text fallback."""


_HOST = re.compile(r'^(?=.{1,253}$)([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$')
_URI_SAFE = re.compile(r"^[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+$")


def https_origin(url):
    """Scheme, host and path of a plain https URL, or None if anything looks off."""
    try:
        if (not isinstance(url, str) or not _URI_SAFE.fullmatch(url)
                or re.search(r'%(?![0-9A-Fa-f]{2})', url)):
            return None
        parsed = urlsplit(url)
        if not _HOST.match(parsed.hostname or ''):
            return None
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 443):
            return None
        return 'https://' + parsed.hostname + (parsed.path.rstrip('/') if parsed.path not in ('', '/') else '')
    except (ValueError, TypeError):
        return None


def symbol_url(app_url, symbol):
    origin = https_origin(app_url)
    if not origin or not symbol:
        return None
    url = origin + ('?' if '?' not in origin else '&') + urlencode({'symbol': symbol})
    return url if len(url) <= MAX_URI else None


def _utf16_len(text):
    return len(text.encode('utf-16-le')) // 2


text_units = _utf16_len


def clip_text(text, limit=MAX_TEXT):
    """Multi-line text cut to `limit` UTF-16 units, keeping line breaks."""
    text = str(text or '')
    if _utf16_len(text) <= limit:
        return text
    out, used = [], 0
    for ch in text:
        size = _utf16_len(ch)
        if used + size > limit:
            break
        out.append(ch)
        used += size
    return ''.join(out)


def clip(value, limit=60):
    """One line of text, at most `limit` UTF-16 units (LINE counts UTF-16)."""
    text = '' if value is None else str(value)
    text = ' '.join(text.replace('\r', '\n').split('\n'))
    text = ' '.join(text.split(' ')).strip()
    if _utf16_len(text) <= limit:
        return text
    out = []
    used = 0
    for ch in text:
        size = _utf16_len(ch)
        if used + size > limit - 1:
            break
        out.append(ch)
        used += size
    return ''.join(out) + '…'


def size(obj):
    """Bytes of the JSON body as requests sends it (ASCII escapes, no NaN)."""
    try:
        return len(json.dumps(obj, allow_nan=False).encode('utf-8'))
    except (TypeError, ValueError) as exc:
        raise CardError('not JSON serialisable') from exc


def _text(text, limit=60, **style):
    value = clip(text, limit)
    return {'type': 'text', 'text': value or '—', 'wrap': True, **style}


def bubble(title, subtitle=None, rows=(), *, badge=None, badge_color=None, notes=(), url=None,
           url_label='詳細分析', paragraphs=()):
    """One kilo bubble. rows are (label, value) pairs; empty values are skipped."""
    if not clip(title):
        raise CardError('empty title')
    header = [_text(title, 40, weight='bold', size='md')]
    if subtitle:
        header.append(_text(subtitle, 40, size='xs', color=MUTED))
    body = []
    if badge:
        body.append(_text(badge, 40, weight='bold', size='lg',
                          color=badge_color or GRADE_COLORS.get(str(badge).split('（')[0], '#333333')))
    for label, value in rows:
        if value is None or value == '':
            continue
        if isinstance(value, float) and not math.isfinite(value):
            continue
        body.append({'type': 'box', 'layout': 'baseline', 'spacing': 'sm', 'contents': [
            _text(label, 12, size='sm', color=MUTED, flex=2),
            _text(value, 60, size='sm', flex=5)]})
    for paragraph in paragraphs:
        if paragraph:
            body.append(_text(paragraph, 300, size='sm'))
    for note in notes:
        if note:
            body.append(_text(note, 80, size='xs', color=WARN))
    result = {'type': 'bubble', 'size': 'kilo',
              'header': {'type': 'box', 'layout': 'vertical', 'spacing': 'xs', 'contents': header},
              'body': {'type': 'box', 'layout': 'vertical', 'spacing': 'sm',
                       'contents': body or [_text('—', size='sm', color=MUTED)]}}
    if url and https_origin(url) and len(url) <= MAX_URI:
        result['footer'] = {'type': 'box', 'layout': 'vertical', 'contents': [
            {'type': 'button', 'style': 'primary', 'height': 'sm',
             'action': {'type': 'uri', 'label': clip(url_label, 20), 'uri': url}}]}
    if size(result) > MAX_BUBBLE_BYTES:
        raise CardError('bubble too large')
    return result


def alt_text(text):
    return clip(text or '股海燈塔', MAX_ALT_TEXT)


def flex(bubbles, alt):
    """Flex messages holding the bubbles, at most MAX_BUBBLES / MAX_MESSAGE_BYTES each."""
    bubbles = [b for b in bubbles if b]
    if not bubbles:
        raise CardError('no bubbles')
    messages, page = [], []

    def message(items):
        contents = items[0] if len(items) == 1 else {'type': 'carousel', 'contents': list(items)}
        return {'type': 'flex', 'altText': alt_text(alt), 'contents': contents}

    for item in bubbles:
        if page and (len(page) >= MAX_BUBBLES or size(message(page + [item])) > MAX_MESSAGE_BYTES):
            messages.append(message(page))
            page = []
        page.append(item)
    messages.append(message(page))
    for m in messages:
        check(m)
    return messages


def text_message(text):
    text = str(text or '').strip()
    if not text:
        raise CardError('empty text')
    return {'type': 'text', 'text': clip_text(text)}


def check(message):
    """Raise CardError unless the message object is inside the enforced limits."""
    if not isinstance(message, dict):
        raise CardError('not an object')
    if message.get('type') == 'text':
        text = message.get('text')
        if not isinstance(text, str) or not text.strip() or _utf16_len(text) > 5000:
            raise CardError('bad text')
        return
    if message.get('type') != 'flex':
        raise CardError('bad type')
    alt = message.get('altText')
    if not isinstance(alt, str) or not alt.strip() or _utf16_len(alt) > MAX_ALT_TEXT:
        raise CardError('bad altText')
    contents = message.get('contents') or {}
    if contents.get('type') == 'bubble':
        items = [contents]
    elif contents.get('type') == 'carousel':
        items = contents.get('contents') or []
    else:
        raise CardError('bad contents')
    if not 0 < len(items) <= MAX_BUBBLES or not all(isinstance(b, dict) and b.get('type') == 'bubble'
                                                    for b in items):
        raise CardError('bad carousel')
    if any(size(b) > MAX_BUBBLE_BYTES for b in items) or size(message) > MAX_MESSAGE_BYTES:
        raise CardError('too large')


def one_push(messages):
    """A list of 1..MAX_OBJECTS checked message objects for exactly one push request."""
    messages = [m for m in messages if m]
    if not messages or len(messages) > MAX_OBJECTS:
        raise CardError('object count')
    for m in messages:
        check(m)
    return messages


def single_push(build, fallback_text, source):
    """Return one push payload: a list of objects with cards, else the same data as one text string.

    `build` returns a list of message objects. The fallback is decided here,
    before anything is stored or sent, so a send failure never turns into a
    second, different message.
    """
    try:
        return one_push(build())
    except (CardError, KeyError, TypeError, ValueError, AttributeError) as exc:
        print({'event': 'line_card_fallback', 'source': source, 'reason': type(exc).__name__}, flush=True)
        # A plain string is the pre-card outbox format and is sent as one text.
        text = str(fallback_text or '').strip()
        if not text:
            raise CardError('empty fallback') from exc
        return clip_text(text)


# --- data → cards -------------------------------------------------------

def grade_color(grade):
    return GRADE_COLORS.get(str(grade or '').split('（')[0], '#333333')


def _price(currency, price):
    if not isinstance(price, (int, float)) or isinstance(price, bool) or not math.isfinite(price):
        return None
    return f'{currency or ""} {price:.2f}'.strip()


def signal_card(d, previous, missing, display):
    """Single watched-symbol grade change."""
    r = d['rating']
    return bubble(f"{d.get('name') or d['symbol']}", display,
                  [('行情日', d.get('date')), ('價格', _price(d.get('currency'), d.get('price'))),
                   ('規則分數', r['score'] if r.get('score') is not None else '無'),
                   ('完整度', f"{r.get('coverage')}%")],
                  badge=f"{previous or '首次符合'} → {r['grade']}", badge_color=grade_color(r['grade']),
                  notes=['缺資料：' + '、'.join(missing[:3])] if missing else ())


def ranking_cards(report, app_url):
    """One card per ranked stock (Top 10)."""
    cards = []
    for i, d in enumerate(report['items'], 1):
        rating = d['rating']
        rows = [('分數', rating.get('score')), ('完整度', f"{rating.get('coverage')}%"),
                ('收盤日', d.get('date')), ('價格', _price('TWD', d.get('price')))]
        if d.get('relaxation_round'):
            rows.append(('放寬', f"第 {d['relaxation_round']} 輪"))
        notes = ['部分加分資料缺漏'] if any(c.get('passed') is None for c in rating.get('checks', [])) else ()
        cards.append(bubble(f"第{i}名｜{d.get('name') or d['symbol']}", d['symbol'], rows,
                            badge=rating.get('grade'), notes=notes, url=symbol_url(app_url, d['symbol'])))
    return cards


def four_mode_cards(report, labels):
    cards = []
    for mode, label in labels.items():
        rows = (report.get('rankings') or {}).get(mode) or []
        if rows:
            body = [(f'{i:02d}', f"{row['symbol']} {row.get('name') or ''}".strip())
                    for i, row in enumerate(rows[:10], 1)]
            cards.append(bubble(label, '行情日 ' + str(report['as_of']), body))
        else:
            cards.append(bubble(label, '行情日 ' + str(report['as_of']), badge=empty_reason(report, mode),
                                badge_color=GRADE_COLORS['資料不足']))
    return cards


def defensive_cards(title, level, stamp, items):
    cards = [bubble(title, '觀測時間 ' + str(stamp), badge=f'風險 Level {level}', badge_color=WARN,
                    notes=['目前沒有可用的當期篩選排名'] if level >= 3 and not items else ())]
    for index, item in enumerate(items, 1):
        cards.append(bubble(f"{index}. {item['symbol']}", '近 1 年五基準綜合榜',
                            [('綜合分數', f"{item['score']:.1%}")]))
    return cards


def _shares(n):
    if n is None:
        return None
    if n >= 1000 and n % 1000 == 0:
        return f"{n:,} 股（{n // 1000:,} 張）"
    return f"{n:,} 股"


def disclosure_card(e):
    """One official notice: material news or an insider transfer filing."""
    name = f"{e.get('name') or ''} {e['symbol']}".strip()
    revised = '（更正）' if e.get('revised') else ''
    if e['kind'] == 'material':
        return bubble(name, '重大訊息' + revised,
                      [('發布', e.get('published')), ('類別', '・'.join(e.get('tags') or []) or None)],
                      paragraphs=[e.get('subject')])
    return bubble(name, '內部人轉讓申報' + revised,
                  [('申報', e.get('published')),
                   ('申報人', f"{e.get('role') or '—'} {e.get('person') or ''}".strip()),
                   ('預定轉讓', _shares(e.get('planned_shares'))), ('方式', e.get('method')),
                   ('轉讓前', _shares(e.get('holding_shares'))), ('轉讓後', _shares(e.get('after_shares'))),
                   ('有效期間', e.get('period'))])


def text_card(text):
    """A stored plain-text item shown as a card: first line title, other lines body."""
    lines = [x for x in str(text or '').split('\n') if x.strip()]
    if not lines:
        raise CardError('empty text card')
    return bubble(lines[0], paragraphs=lines[1:6])


def visible_text(payload):
    """Every text a reader can see in a stored payload, newline-joined (tests, previews)."""
    if isinstance(payload, str):
        return payload
    out = []

    def walk(node):
        if isinstance(node, dict):
            if node.get('type') == 'text' and isinstance(node.get('text'), str):
                out.append(node['text'])
            if isinstance(node.get('altText'), str):
                out.append(node['altText'])
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
    walk(payload)
    return '\n'.join(out)
