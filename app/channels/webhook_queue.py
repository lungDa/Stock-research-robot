"""Acknowledge LINE webhooks quickly; process stored events right after.

LINE counts a webhook as failed when no HTTP response arrives within 2 seconds,
while a reply token stays usable for about one minute. Running the command
before answering (DB lease, command, reply, completion write) took 0.9-1.9 s
on a warm Render instance, so the handler now only stores each event and
returns 200; replies are sent from a background thread.

Durability: an event is acknowledged only after it is committed. The request
that stored it processes it immediately; a restarted instance reads the queue
once at startup and answers whatever is still inside the reply window. There is no continuous polling,
so an idle service does not keep the database awake.

Idempotency is unchanged: app.channels.webhook.deliver keeps its per-event
lease and its stored response, so a redelivered event never repeats a
watchlist or notification change.
"""
import json
import logging
import time

from app.db import documents_with_prefix, get, put_many
from app.channels import webhook

log = logging.getLogger(__name__)
PREFIX = 'line:queue:'
# Reply tokens are documented as valid for one minute; keep a safety margin.
REPLY_WINDOW = 50
ORIGINAL_EVENT_LIMIT = 20 * 60 - 30
# Spread retries across the reply window (about 45 s in total).
RETRY_DELAYS = (1, 2, 4, 8, 15, 15)


def enqueue(events, now=None):
    """Store supported events in one transaction; return their ids.

    Raises if storage fails, so nothing is acknowledged half-stored. A
    redelivered event overwrites its entry and restarts the reply window;
    deliver() still prevents a repeated command.
    """
    now = time.time() if now is None else now
    entries = {}
    for event in events if isinstance(events, list) else []:
        if webhook.supported(event):
            entries[PREFIX + event['webhookEventId']] = {'event': event, 'received_at': now}
    put_many(entries)
    return [key[len(PREFIX):] for key in entries]


def _maintenance():
    try:
        return bool(get('system:maintenance', {}).get('enabled', False))
    except Exception:
        return None


def _discard(event_id, received_at=None):
    """Delete a queue entry; with received_at, only that exact delivery.

    A slower worker must not delete a redelivery stored after it started.
    """
    from app.db import Session, Document
    from sqlalchemy import delete
    with Session.begin() as session:
        if received_at is not None:
            row = session.get(Document, PREFIX + event_id)
            if row is None or json.loads(row.payload).get('received_at') != received_at:
                return
        session.execute(delete(Document).where(Document.key == PREFIX + event_id))


def _expired(entry, now):
    if now - entry.get('received_at', 0) > REPLY_WINDOW:
        return True
    # LINE rejects a redelivered token 20 minutes after the original event.
    stamp = entry['event'].get('timestamp')
    return type(stamp) in (int, float) and now - stamp / 1000 > ORIGINAL_EVENT_LIMIT


def process_one(event_id, now=None):
    """Try one stored event. Return 'done', 'retry' or 'expired'."""
    now = time.time() if now is None else now
    entry = get(PREFIX + event_id)
    if not isinstance(entry, dict) or not isinstance(entry.get('event'), dict):
        return 'done'
    received = entry.get('received_at')
    if _expired(entry, now):
        # The token can no longer be used. Drop the stored message text.
        log.warning('LINE delivery stage=queue category=expired')
        _discard(event_id, received)
        return 'expired'
    event = entry['event']
    maintenance = _maintenance()
    if maintenance is None:
        return 'retry'
    if maintenance:
        if not webhook.notify_unavailable([event], webhook.MAINTENANCE):
            return 'retry'
        _discard(event_id, received)
        return 'done'
    notified = []
    if webhook.deliver([event], notified) or notified:
        # Either replied, or already told the user it failed: the token is used.
        _discard(event_id, received)
        return 'done'
    return 'retry'


def process(ids, sleep=time.sleep, clock=time.time):
    """Deliver the given events now, retrying briefly inside the reply window."""
    pending = list(dict.fromkeys(ids))
    for delay in (0,) + RETRY_DELAYS:
        if not pending:
            return
        if delay:
            sleep(delay)
        remaining = []
        for event_id in pending:
            try:
                if process_one(event_id, clock()) == 'retry':
                    remaining.append(event_id)
            except Exception as exc:
                webhook.report('queue_processing', exc)
                remaining.append(event_id)
        pending = remaining
    for event_id in pending:
        log.warning('LINE delivery stage=queue category=retries_exhausted')
        try:
            # Past the reply window by now: do not keep message text. A newer
            # redelivery of the same event is left for its own worker.
            entry = get(PREFIX + event_id)
            if isinstance(entry, dict) and _expired(entry, clock() + REPLY_WINDOW + 1):
                _discard(event_id, entry.get('received_at'))
        except Exception as exc:
            webhook.report('queue_cleanup', exc)


def pending_ids(limit=50):
    """Ids stored but not answered yet, e.g. by an instance that stopped."""
    try:
        return [key[len(PREFIX):] for key in documents_with_prefix(PREFIX, limit)]
    except Exception as exc:
        webhook.report('queue_drain', exc)
        return []


def watch_after_start(stop, seconds=60, interval=10):
    """Cover a deploy overlap: the old instance may stop mid-reply after the
    new one started. Re-read the queue for one minute, then stop polling so
    an idle service does not keep the database awake. stop: threading.Event."""
    for _ in range(max(1, seconds // interval)):
        if stop.wait(interval):
            return
        ids = pending_ids()
        if ids:
            process(ids, sleep=stop.wait)
