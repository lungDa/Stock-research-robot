"""Price alerts evaluated inside the SPARK watcher (quality item 31)."""
from datetime import datetime, timedelta

from app.services.freshness import TAIPEI
from app.services.price_alert_watch import AlertWatch, GAP_MAX

OWNER = 'U' + '0' * 32
RULE = {'upper': '101', 'lower': '95', 'updated_at': '2026-12-15T00:00:00+00:00'}


def snap(price, at, name='台積電'):
    return {'last': price, 'quote_time': at.isoformat(), 'name': name}


def watch(rules=None, eligible=True, send=None, store=None, fail_write=False):
    sent, store = [], store if store is not None else {}
    clock = {'t': 0.0}

    def write(docs):
        if fail_write:
            raise RuntimeError('db')
        store.update(docs)
    w = AlertWatch(OWNER, rules=lambda owner: dict(rules if rules is not None else {'2330.TW': RULE}),
                   eligible=lambda owner: eligible, send=send or (lambda *a: sent.append(a)),
                   read=lambda k, d=None: store.get(k, d), write=write, monotonic=lambda: clock['t'])
    return w, sent, store, clock


def step(w, snaps, now):
    w.observe(snaps, now)
    return w.flush()


def t(h, m, s=0):
    return datetime(2026, 12, 15, h, m, s, tzinfo=TAIPEI)


def test_crossing_sends_once_per_day_and_baseline_is_silent():
    w, sent, store, _ = watch()
    assert w.symbols(t(10, 0)) == ['2330.TW']
    assert step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 2)) == 0       # baseline
    assert step(w, {'2330.TW': snap(101.5, t(10, 0, 10))}, t(10, 0, 12)) == 1
    owner, text, event = sent[0]
    assert owner == OWNER and '101.5' in text and '上限 101' in text and event == 'alert:2026-12-15:2330.TW:upper:101'
    assert step(w, {'2330.TW': snap(100.0, t(10, 0, 20))}, t(10, 0, 22)) == 0
    assert step(w, {'2330.TW': snap(102.0, t(10, 0, 30))}, t(10, 0, 32)) == 0      # already sent today
    assert w.counts['alerts_sent'] == 1 and store['price_alerts:sent:' + OWNER + ':2026-12-15']


def test_thin_trading_gap_up_to_the_limit_still_alerts():
    w, sent, _, _ = watch()
    w.symbols(t(10, 0))
    step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    assert step(w, {'2330.TW': snap(94.0, t(10, 5))}, t(10, 5, 1)) == 1 and '下限 95' in sent[0][1]
    w2, sent2, _, _ = watch()
    w2.symbols(t(10, 0))
    step(w2, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    late = t(10, 0) + GAP_MAX + timedelta(seconds=1)
    assert step(w2, {'2330.TW': snap(94.0, late)}, late + timedelta(seconds=1)) == 0


def test_stale_quote_after_hours_ineligible_and_edited_rule_do_not_alert():
    w, sent, _, clock = watch()
    w.symbols(t(10, 0))
    step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    assert step(w, {'2330.TW': snap(102.0, t(10, 0, 5))}, t(10, 2)) == 0          # quote too old
    w, sent, _, _ = watch()
    w.symbols(t(13, 29))
    step(w, {'2330.TW': snap(100.0, t(13, 29, 50))}, t(13, 29, 51))
    assert step(w, {'2330.TW': snap(102.0, t(13, 30, 5))}, t(13, 30, 6)) == 0      # after 13:30
    assert watch(eligible=False)[0].symbols(t(10, 0)) == []
    rules = {'2330.TW': dict(RULE)}
    w, sent, _, clock = watch(rules=rules)
    w.symbols(t(10, 0))
    step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    rules['2330.TW'] = {**RULE, 'upper': '105', 'updated_at': '2026-12-15T02:00:30+00:00'}   # 10:00:30 Taipei
    clock['t'] = 61
    w.symbols(t(10, 1))
    assert step(w, {'2330.TW': snap(106.0, t(10, 1))}, t(10, 1, 1)) == 0           # new baseline
    assert step(w, {'2330.TW': snap(107.0, t(10, 1, 5))}, t(10, 1, 6)) == 0        # no crossing


def test_failures_never_raise():
    def boom(*a):
        raise RuntimeError('line down')
    w, _, _, _ = watch(send=boom)
    w.symbols(t(10, 0))
    step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    assert step(w, {'2330.TW': snap(102.0, t(10, 0, 5))}, t(10, 0, 6)) == 0
    assert w.counts['alert_send_failures'] == 1
    w, sent, _, _ = watch(fail_write=True)
    w.symbols(t(10, 0))
    step(w, {'2330.TW': snap(100.0, t(10, 0))}, t(10, 0, 1))
    assert step(w, {'2330.TW': snap(102.0, t(10, 0, 5))}, t(10, 0, 6)) == 1 and w.counts['alert_mark_failures'] == 1
    bad = AlertWatch(OWNER, rules=boom, eligible=lambda o: True, send=boom, read=boom, write=boom,
                     monotonic=lambda: 0.0)
    assert bad.symbols(t(10, 0)) == [] and bad.counts['alert_rule_errors'] == 1
    assert bad.observe({'2330.TW': {'last': 'x'}}, t(10, 0)) == 0


def test_sends_are_capped_per_poll_and_queue_the_rest():
    rules = {f'{1100 + i}.TW': RULE for i in range(5)}
    w, sent, _, _ = watch(rules=rules)
    w.symbols(t(10, 0))
    w.observe({s: snap(100.0, t(10, 0)) for s in rules}, t(10, 0, 1))
    assert w.observe({s: snap(102.0, t(10, 0, 5)) for s in rules}, t(10, 0, 6)) == 5
    assert w.flush() == 2 and w.flush() == 2 and w.flush() == 1 and len(sent) == 5


def test_pre_open_baseline_never_pairs_with_the_first_trade():
    w, sent, _, _ = watch()
    w.symbols(t(8, 59))
    w.observe({'2330.TW': snap(100.0, t(8, 59, 50))}, t(8, 59, 51))
    assert step(w, {'2330.TW': snap(102.0, t(9, 0, 5))}, t(9, 0, 6)) == 0


def test_poll_is_guarded_rate_limited_and_stops_after_repeated_failures():
    from app.services import price_alert_watch as paw
    w, sent, _, clock = watch()
    calls = []

    def fetch(symbols):
        calls.append(symbols)
        raise RuntimeError('spark')
    for i in range(paw.MAX_POLL_ERRORS):
        w.poll(fetch, lambda: t(10, 0))
        clock['t'] += paw.POLL_SECONDS
    assert w.stopped and w.counts['alert_poll_errors'] == paw.MAX_POLL_ERRORS
    w.poll(fetch, lambda: t(10, 0))
    assert len(calls) == paw.MAX_POLL_ERRORS
    w, sent, _, clock = watch()
    quotes = iter([{'2330.TW': snap(100.0, t(10, 0))}, {'2330.TW': snap(102.0, t(10, 0, 9))}])
    w.poll(lambda symbols: next(quotes), lambda: t(10, 0, 1))
    w.poll(lambda symbols: next(quotes), lambda: t(10, 0, 5))     # inside POLL_SECONDS: no query
    clock['t'] += paw.POLL_SECONDS
    w.poll(lambda symbols: next(quotes), lambda: t(10, 0, 10))
    assert len(sent) == 1


def test_send_attempts_are_capped_even_when_line_is_down():
    tried = []

    def down(*a):
        tried.append(a)
        raise RuntimeError('line down')
    rules = {f'{1100 + i}.TW': RULE for i in range(5)}
    w, _, _, _ = watch(rules=rules, send=down)
    w.symbols(t(10, 0))
    w.observe({s: snap(100.0, t(10, 0)) for s in rules}, t(10, 0, 1))
    w.observe({s: snap(102.0, t(10, 0, 5)) for s in rules}, t(10, 0, 6))
    assert w.flush() == 0 and len(tried) == 2
