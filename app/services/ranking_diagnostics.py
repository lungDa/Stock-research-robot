"""Allowlisted ranking diagnostics shared by the worker and read-only status route."""

import logging
from datetime import datetime, timezone

from app.db import claim

RANKING_FAILURE_REASONS = frozenset({
    'line_quota_insufficient', 'line_quota_unavailable', 'line_quota_no_target_limit',
    'line_quota_invalid_response', 'line_quota_token_missing', 'line_push_failed',
    'line_push_transport_uncertain', 'line_push_rate_or_quota_limited',
    'line_push_auth_rejected', 'line_push_conflict_unconfirmed',
    'line_push_server_uncertain', 'line_push_request_rejected',
    'outbox_expired', 'send_window_expired', 'worker_busy', 'target_quotes_missing',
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

RANKING_ACCEPTANCE_PREFIX = "jobs:scheduled_report_acceptance:"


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
