"""Allowlisted ranking diagnostics shared by the worker and read-only status route."""

import logging
from datetime import datetime, timezone

from app.db import claim, put

RANKING_FAILURE_REASONS = frozenset({
    'line_quota_insufficient', 'line_quota_unavailable', 'line_quota_no_target_limit',
    'line_quota_invalid_response', 'line_quota_token_missing', 'line_push_failed',
    'line_push_transport_uncertain', 'line_push_rate_or_quota_limited',
    'line_push_auth_rejected', 'line_push_conflict_unconfirmed',
    'line_push_server_uncertain', 'line_push_request_rejected',
    'outbox_expired', 'send_window_expired', 'worker_busy', 'target_quotes_missing',
    'worker_lease_lost', 'outbox_claim_unresolved',
})
RANKING_STATUSES = frozenset({
    'outside_send_window', 'closed', 'no_subscribers', 'already_sent', 'preview', 'sent', 'partial',
})
RANKING_COUNT_FIELDS = ('top10_messages_accepted', 'four_rank_messages_accepted', 'four_build_failed')
RANKING_RECORDED_OUTCOMES = RANKING_STATUSES | frozenset({
    'unknown', 'failed', 'expired_before_start', 'top10_api_accepted', 'no_top10_message_accepted',
})
RANKING_RECORDED_REASONS = RANKING_FAILURE_REASONS | frozenset({
    'unexpected_failure', 'time_budget_exceeded', 'scheduler_preflight_failed',
})

# ranking-wake starts the slot's run this many minutes early; the run builds Top 10, then
# waits for 11:30 / 19:30 before the first LINE push. Must stay below
# recommend.WORKER_TTL / 60 (the lease is renewed once before the wait, not during it).
EARLY_LEAD_MINUTES = 12
RANKING_ACCEPTANCE_PREFIX = "jobs:scheduled_report_acceptance:"
GITHUB_RANKING_LATEST_PREFIX = "jobs:github_ranking_latest:"
GITHUB_RANKING_COMPLETED_PREFIX = "jobs:github_ranking_completed:"
# Outcomes after which nothing is left to send for a slot (see jobs/recommend.py).
SLOT_FINISHED_OUTCOMES = frozenset({'already_sent', 'closed', 'no_subscribers'})
SLOT_SENT_OUTCOMES = frozenset({'top10_api_accepted', 'no_top10_message_accepted'})


RANKING_SOURCES = ('http_scheduler', 'github')
RANKING_SLOTS = ('morning', 'evening')
log = logging.getLogger(__name__)


def acceptance_key(slot, day):
    return f'{RANKING_ACCEPTANCE_PREFIX}{day}:{slot}'


def retain_top10_acceptance(audit, *, source, slot, day, recorded_at=None):
    """Keep the first positive evidence, including an attempt that later failed."""
    count = audit.get('top10_messages_accepted')
    if (source not in RANKING_SOURCES or slot not in RANKING_SLOTS
            or audit.get('source') != source or audit.get('slot') != slot
            or audit.get('date') != day or audit.get('mode') != 'send'
            or audit.get('outcome') not in ('top10_api_accepted', 'failed')
            or type(count) is not int or count <= 0):
        return
    ts = recorded_at or datetime.now(timezone.utc)
    try:
        claim(acceptance_key(slot, day), {
            'source': source, 'date': day, 'slot': slot,
            'recorded_at': ts.isoformat(), 'at': ts.timestamp(),
            'messages_in_attempt': count,
        })
    except Exception:
        # Observability storage must not reclassify a LINE result or start a resend.
        log.warning('Top 10 acceptance record unavailable source=%s slot=%s', source, slot)


def github_latest_key(slot, day):
    return f'{GITHUB_RANKING_LATEST_PREFIX}{day}:{slot}'


def github_completed_key(slot, day):
    return f'{GITHUB_RANKING_COMPLETED_PREFIX}{day}:{slot}'


def slot_complete(details):
    """True when one attempt's details show nothing is left to send for the slot."""
    if not isinstance(details, dict):
        return False
    outcome = details.get('outcome')
    if outcome in SLOT_FINISHED_OUTCOMES:
        return True
    return outcome in SLOT_SENT_OUTCOMES and not details.get('four_build_failed')


def retain_github_completed(audit, *, slot, started):
    """Keep a first-write-wins completion record: a later failed run cannot hide it."""
    day = started.date().isoformat()
    details = safe_attempt_details(audit, source='github', slot=slot, day=day)
    if slot not in RANKING_SLOTS or not slot_complete(details):
        return
    try:
        claim(github_completed_key(slot, day), {'at': datetime.now(timezone.utc).timestamp(), **details})
    except Exception:
        log.warning('GitHub ranking completion record unavailable slot=%s', slot)


def safe_attempt_details(audit, *, source, slot, day):
    """Project only recognized outcomes, reason codes and integer counters."""
    if (not isinstance(audit, dict) or audit.get('source') != source or audit.get('slot') != slot
            or audit.get('date') != day or audit.get('mode') != 'send'):
        return {}
    outcome = audit.get('outcome')
    if not isinstance(outcome, str) or outcome not in RANKING_RECORDED_OUTCOMES:
        return {}
    details = {'outcome': outcome}
    reason = audit.get('reason')
    if isinstance(reason, str) and reason in RANKING_RECORDED_REASONS:
        details['reason'] = reason
    for name in RANKING_COUNT_FIELDS:
        number = audit.get(name)
        if type(number) is int and number >= 0:
            details[name] = number
    return details


def retain_github_latest(audit, *, slot, started):
    day = started.date().isoformat()
    details = safe_attempt_details(audit, source='github', slot=slot, day=day)
    if not details or slot not in RANKING_SLOTS:
        return
    finished = datetime.now(timezone.utc)
    try:
        put(github_latest_key(slot, day), {
            'at': finished.timestamp(), 'started_at': started.isoformat(), 'finished_at': finished.isoformat(),
            'diagnostic': {'source': 'github', 'mode': 'send', 'slot': slot, 'date': day, **details},
        })
    except Exception:
        log.warning('Latest GitHub ranking record unavailable slot=%s', slot)
