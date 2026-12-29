"""One opted-in watchlist report per trading day, with durable retry keys."""
import math
from app.db import get, init_db, leased
from app.channels.line import quota
from app.services import assistant
from app.services.accounts import can_use_personal
from app.services.freshness import local_now
from app.services.market_recommendations import is_session, target_day
from app.services.watchlist import subscribed, watches
from jobs.recommend import deliver
from app.services.grade_text import grade_text
from app.services import line_cards


# Held until today's Taiwan closes are in; after this it goes out as it is, old dates labelled
# (ranking-wake starts a watch-only run just after it, so the report never misses the evening).
# Was 19:10: TWSE's openapi ran past 19:40 on 2026-12-23/24, so 19:10 meant yesterday's prices.
WAIT_UNTIL = (20, 0)


def with_dated_closes(rows, symbols, day, read=get, previous=None, snapshots=None):
    """Today's official close for a tracked Taiwan symbol whose quote is older, from the dated
    report the evening ranking build stores (recommendations:prices:{market}:{day}). Only price
    and date change. The change is measured only against the previous session's close (a quote
    two sessions old shows no change); the rating stays the quote's and is labelled with its
    date (rating_date). ``snapshots`` may be shared across subscribers of one run."""
    from app.services.market_coverage import date_rows
    out = dict(rows)
    snapshots = {} if snapshots is None else snapshots
    def previous_session():
        nonlocal previous
        if previous is None:
            try:
                previous = str(target_day(day, 'morning'))
            except Exception:
                previous = ''   # Calendar unreadable: show no change rather than a guessed one.
        return previous
    for symbol in symbols:
        if not symbol.endswith(('.TW', '.TWO')):
            continue
        row = rows.get(symbol)
        if not row or row.get('price') is None or row.get('date') == str(day):
            continue
        code, market = symbol.rsplit('.', 1)
        if market not in snapshots:
            snapshots[market] = date_rows(read(f'recommendations:prices:{market}:{day}', {}) or {}, day)
        close = (snapshots[market].get(code) or {}).get('close')
        if not isinstance(close, (int, float)) or not math.isfinite(close) or close <= 0 or \
                str(row.get('date', '')) > str(day):
            continue
        # Baseline: the quote's own close, and only when it is the previous session's.
        history = [{'date': row['date'], 'close': row['price']}] if row.get('date') == previous_session() else []
        out[symbol] = {**row, 'price': close, 'date': str(day),
                       'history': history + [{'date': str(day), 'close': close}],
                       'rating_date': row.get('date'),
                       'data_status': None if row.get('data_status') == 'stale' else row.get('data_status')}
    return out


def waiting_reasons(rows, symbols, day, read=get, reports=None):
    """Why tracked Taiwan symbols still have no quote for ``day``: counts only, never codes
    (Actions logs are public). Keys: no_quote (no rated row at all; personal_ratings covers the
    first 30 tracked symbols), no_price, future_quote_date, and per market not_in_dated_report /
    dated_report_missing (no usable row for the day). ``reports`` is with_dated_closes' cache."""
    from app.services.market_coverage import date_rows
    out = {}
    reports = {} if reports is None else reports
    for symbol in symbols:
        if not symbol.endswith(('.TW', '.TWO')):
            continue
        row = rows.get(symbol)
        if row and row.get('date') == str(day):
            continue
        if not row:
            reason = 'no_quote'
        elif row.get('price') is None:
            reason = 'no_price'
        elif str(row.get('date', '')) > str(day):
            reason = 'future_quote_date'
        else:
            code, market = symbol.rsplit('.', 1)
            if market not in reports:
                reports[market] = date_rows(read(f'recommendations:prices:{market}:{day}', {}) or {}, day)
            if not reports[market]:
                reason = 'dated_report_missing_' + market
            elif code not in reports[market]:
                reason = 'not_in_dated_report_' + market
            else:
                reason = 'dated_close_unusable_' + market   # Present but rejected (e.g. bad close).
        out[reason] = out.get(reason, 0) + 1
    return out


def stale_taiwan(rows, symbols, day):
    """True when a tracked Taiwan symbol has no quote for ``day`` yet."""
    return any(symbol.endswith(('.TW', '.TWO')) and (rows.get(symbol) or {}).get('date') != str(day)
               for symbol in symbols)


def facts(user, day, symbols, rows=None):
    """Per-symbol data shared by the text report and the cards."""
    if rows is None:
        rows = {row['symbol']: row for row in assistant.personal_ratings(user)}
    result = []
    for symbol in symbols:
        row = rows.get(symbol)
        if not row or row.get('price') is None:
            result.append({'symbol': symbol, 'missing': True})
            continue
        price, date = row['price'], row.get('date', '')
        history = {h['date']: h.get('close') for h in row.get('history', [])
                   if h.get('date') and h['date'] <= date}
        previous = [d for d in history if d < date]
        change = '漲跌幅無資料'
        if history.get(date) == price and previous:
            close = history[max(previous)]
            if isinstance(close, (int, float)) and math.isfinite(close) and close > 0:
                change = f'{(price / close - 1) * 100:+.2f}%'
        age_note = '（舊行情／待更新）' if symbol.endswith(('.TW','.TWO')) and (date != str(day) or row.get('data_status') == 'stale') else ''
        rated = row.get('rating_date')
        rating_note = f'（評等依 {rated} 資料）' if rated and rated != date else ''
        result.append({'symbol': symbol, 'missing': False, 'name': row.get('name', symbol),
                       'currency': row.get('currency', ''), 'price': price, 'change': change,
                       'grade': ((row.get('rating') or {}).get('grade')),
                       'grade_text': grade_text(row) + rating_note, 'rating_note': rating_note,
                       'date': date, 'age_note': age_note})
    return result


def report(user, day, symbols, rows=None):
    lines = [f'股海燈塔｜每日追蹤報告 {day}']
    for f in facts(user, day, symbols, rows):
        if f['missing']:
            lines.append(f"{f['symbol']}｜行情不足")
            continue
        lines.append(f"{f['name']}（{f['symbol']}）｜{f['currency']} {f['price']:.2f}｜{f['change']}｜{f['grade_text']}｜{f['date']}{f['age_note']}")
    if not symbols:
        lines.append('目前沒有追蹤標的。')
    return '\n'.join(lines)


def card(f):
    if f['missing']:
        return line_cards.bubble(f['symbol'], badge='行情不足', badge_color=line_cards.GRADE_COLORS['資料不足'])
    return line_cards.bubble(f['name'], f['symbol'],
                             [('價格', f"{f['currency']} {f['price']:.2f}".strip()), ('漲跌', f['change']),
                              ('行情日', f['date'])],
                             badge=f['grade_text'], badge_color=line_cards.grade_color(f['grade']),
                             notes=[n for n in ('舊行情／待更新' if f['age_note'] else '',
                                                f['rating_note'].strip('（）')) if n])


def payload(user, day, symbols, rows=None):
    """One push: a title line, then one card per tracked symbol."""
    if rows is None:
        rows = {row['symbol']: row for row in assistant.personal_ratings(user)}
    text = report(user, day, symbols, rows)
    if not symbols:
        return text
    title = f'股海燈塔｜每日追蹤報告 {day}'
    return line_cards.single_push(
        lambda: [line_cards.text_message(title),
                 *line_cards.flex([card(f) for f in facts(user, day, symbols, rows)],
                                  f'{title}｜{len(symbols)} 檔')],
        text, 'watch_digest')


def run(now=None):
    now = now or local_now()
    day = now.date()
    if (now.hour, now.minute) < (18, 17):
        return {'status': 'outside_send_window'}
    init_db()
    if not is_session(day):
        return {'status': 'closed', 'date': str(day)}
    with leased('watch_digest:worker', 300) as owned:
        if not owned:
            return {'status': 'busy'}
        users = [u for u in subscribed() if can_use_personal(u)
                 and assistant.preferences(u)['daily_brief']]
        sent = skipped = failed = waiting = empty = 0
        remaining = None
        dated = {}   # Dated official closes, read once per run for all subscribers.
        reasons = {}  # Why reports wait (counts of symbols, no codes).
        for user in users:
            key = f'watch_digest:outbox:{day}:{user}'
            state = get(key) or {}
            if state.get('messages') and all(m.get('sent') for m in state['messages']):
                skipped += 1
                continue
            try:
                symbols = watches(user)
                if not symbols and not state:
                    empty += 1
                    continue
                rows = None
                if not state:
                    rows = with_dated_closes({row['symbol']: row for row in assistant.personal_ratings(user)},
                                             symbols, day, snapshots=dated)
                    # Send the scheduled report with actual dates and missing-data labels.
                    # Before WAIT_UNTIL, hold it for today's Taiwan quotes (Daily, started by
                    # ranking-wake at 18:20, may still be running: 2026-12-21 went out stale;
                    # TWSE's openapi past 19:40: 2026-12-23/24).
                    if (now.hour, now.minute) < WAIT_UNTIL and stale_taiwan(rows, symbols, day):
                        waiting += 1
                        try:   # Diagnostics only: never turn a wait into a failed report.
                            for reason, count in waiting_reasons(rows, symbols, day, reports=dated).items():
                                reasons[reason] = reasons.get(reason, 0) + count
                        except Exception:
                            reasons['unknown'] = reasons.get('unknown', 0) + 1
                        continue
                if remaining is None:
                    remaining = quota()
                before = remaining
                texts = [] if state else [payload(user, day, symbols, rows)]
                remaining = deliver(user, key, texts, False, remaining)
                sent += before - remaining
            except Exception:
                # Never include subscriber identifiers or credentials in logs.
                failed += 1
        result = {'status': 'partial' if failed else 'finished', 'date': str(day),
                  'subscribers': len(users), 'messages_sent': sent,
                  'already_sent': skipped, 'failed': failed, 'waiting_for_today': waiting, 'empty_watchlists': empty,
                  **({'waiting_reasons': reasons} if reasons else {})}
        print(result)
        if failed:
            raise RuntimeError('Some daily watch reports were not confirmed')
        return result


if __name__ == '__main__':
    print(run())
