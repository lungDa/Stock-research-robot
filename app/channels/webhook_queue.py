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
import logging
import time

from app.db import claim, documents_with_prefix, get, put
from app.channels import webhook

log = logging.getLogger(__name__)
PREFIX = 'line:queue:'
# Reply tokens are documented as valid for one minute; keep a safety margin.
REPLY_WINDOW = 50
RETRY_DELAYS = (1, 2, 4, 8)


def enqueue(events, now=None):
    """Store supported events; return their ids. Raises if storage fails."""
    now = time.time() if now is None else now
    ids = []
    for event in events if isinstance(events, list) else []:
        if not webhook.supported(event):
            continue
        event_id = event['webhookEventId']
        entry = {'event': event, 'received_at': now, 'attempts': 0}
        if not claim(PREFIX + event_id, entry):
            # A redelivery carries a fresh reply token; keep it so the stored
            # response can still be sent. deliver() prevents repeated commands.
            put(PREFIX + event_id, entry)
        ids.append(event_id)
    return ids


def _maintenance():
    try:
        return bool(get('system:maintenance', {}).get('enabled', False))
    except Exception:
        return None


def _discard(event_id):
    from app.db import Session, Document
    from sqlalchemy import delete
    with Session.begin() as session:
        session.execute(delete(Document).where(Document.key == PREFIX + event_id))


def process_one(event_id, now=None):
    """Try one stored event. Return 'done', 'retry' or 'expired'."""
    now = time.time() if now is None else now
    entry = get(PREFIX + event_id)
    if not isinstance(entry, dict) or not isinstance(entry.get('event'), dict):
        return 'done'
    if now - entry.get('received_at', 0) > REPLY_WINDOW:
        # The token can no longer be used. Drop the stored message text.
        log.warning('LINE delivery stage=queue category=expired')
        _discard(event_id)
        return 'expired'
    event = entry['event']
    maintenance = _maintenance()
    if maintenance is None:
        return 'retry'
    if maintenance:
        webhook.notify_unavailable([event], webhook.MAINTENANCE)
        _discard(event_id)
        return 'done'
    notified = []
    if webhook.deliver([event], notified) or notified:
        # Either replied, or already told the user it failed: the token is used.
        _discard(event_id)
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
            _discard(event_id)  # do not keep message text after giving up
        except Exception as exc:
            webhook.report('queue_cleanup', exc)


def pending_ids(limit=50):
    """Ids a stopped instance stored but had not answered; read at startup."""
    try:
        return [key[len(PREFIX):] for key in documents_with_prefix(PREFIX, limit)]
    except Exception as exc:
        webhook.report('queue_drain', exc)
        return []
