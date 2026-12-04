"""Allowlisted ranking diagnostics shared by the worker and read-only status route."""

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
