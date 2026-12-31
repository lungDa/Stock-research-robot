"""Run existing bounded backfill steps repeatedly inside one triggered job.

GitHub drops most high-frequency scheduled runs (observed: 16 of 336 expected
half-hourly runs in a week), so one trigger must do more than one batch.
Each batch is the same isolated subprocess as before: it acquires and releases
its own DB lease, commits its own checkpoint and stays below the 180 s lease.

A step is retired for the rest of this job as soon as it reports busy, idle,
cooldown, quota exhaustion, a failure, or a batch that made no requests.
Background runs lower the shared daily source caps (BACKGROUND_SOURCE_CAPS) so
the Daily scan and user queries keep a reserve.

Usage: python -m jobs.backfill_loop --seconds 600 tw_financials cash_dividends annual
"""
import argparse
import json
import os
import subprocess
import sys
import time

# Per-batch hard ceilings, all below the 160-180 s DB leases the steps take.
STEP_TIMEOUT = {'tw_financials': 75, 'cash_dividends': 95, 'annual': 60, 'v264': 120}
COMMANDS = {
    'tw_financials': [sys.executable, '-m', 'jobs.refresh_step', 'tw_financials'],
    'cash_dividends': [sys.executable, '-m', 'jobs.refresh_step', 'cash_dividends'],
    'annual': [sys.executable, '-m', 'jobs.refresh_step', 'annual'],
    'v264': [sys.executable, '-m', 'jobs.v264_market_dividend_backfill'],
}
STEP_ENV = {
    'tw_financials': {'MOPS_MARKET_BATCH': '1'},
    'annual': {'ANNUAL_UNIVERSE_BATCH': '1', 'ANNUAL_REQUIRE_VERIFIED_MARKET': '1'},
}
# Keep 12 of 48 MOPS and 60 of 300 FinMind requests per Taipei day for the
# Daily scan and on-demand queries (app.services.finmind_budget).
from app.services.finmind_budget import BACKGROUND as _FINMIND_BACKGROUND  # noqa: E402
DEFAULT_BACKGROUND_CAPS = f'mopsfin=36,finmind={_FINMIND_BACKGROUND}'
STOP_STATES = {'busy', 'idle', 'cooldown', 'failed', 'timeout', 'blocked_unverified_universe'}
STOP_REASONS = {'source_quota', 'source_cooldown', 'feed_cooldown', 'worker_busy',
                'no_symbols', 'catalog_failure', 'lease_lost'}
# Leave room for the last batch to finish before the job's own timeout.
MIN_REMAINING = 20


def requests_made(step, result):
    keys = {'tw_financials': 'official_requests', 'cash_dividends': 'cash_requests',
            'annual': 'annual_requests', 'v264': 'requests'}
    value = result.get(keys[step], 0)
    return value if type(value) is int else 0


def keep_going(step, result):
    """Return (continue, reason). Unknown or empty output never loops."""
    if not isinstance(result, dict):
        return False, 'no_result'
    state = result.get('state')
    if state in STOP_STATES:
        return False, 'state:' + str(state)
    if result.get('stop_reason') in STOP_REASONS:
        return False, 'reason:' + str(result.get('stop_reason'))
    if requests_made(step, result) <= 0:
        return False, 'no_requests'
    if step == 'v264' and result.get('advanced') is not True:
        return False, 'cursor_not_advanced'
    if step == 'cash_dividends' and result.get('failed_feeds', 0) and not result.get('updated_fields', 0):
        return False, 'failed_without_progress'
    return True, 'progress'


def last_json(text):
    for line in reversed((text or '').strip().splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                return json.loads(line)
            except ValueError:
                # Some steps print Python dict reprs; do not eval them.
                return None
    return None


def run_step(step, timeout, runner=subprocess.run):
    env = {**os.environ, **STEP_ENV.get(step, {})}
    env.setdefault('BACKGROUND_SOURCE_CAPS', DEFAULT_BACKGROUND_CAPS)
    try:
        done = runner(COMMANDS[step], env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        tail = exc.stderr or ''
        if isinstance(tail, bytes):
            tail = tail.decode('utf-8', 'replace')
        if tail:
            print(f'[{step}] timed out; stderr tail:\n' + tail[-1500:], file=sys.stderr, flush=True)
        return {'state': 'timeout'}
    if done.stderr:
        # Diagnostics go to the job log only; steps never log credentials.
        print(f'[{step}] stderr tail:\n' + done.stderr[-1500:], file=sys.stderr, flush=True)
    result = last_json(done.stdout)
    if result is None:
        return {'state': 'failed', 'returncode': done.returncode}
    if done.returncode and isinstance(result, dict):
        result = {**result, 'returncode': done.returncode}
    return result


def loop(steps, seconds, runner=subprocess.run, clock=time.monotonic):
    deadline = clock() + seconds
    active = list(dict.fromkeys(s for s in steps if s in COMMANDS))
    summary = {step: {'batches': 0, 'requests': 0, 'stopped': None} for step in active}
    while active:
        for step in list(active):
            remaining = deadline - clock()
            if remaining < MIN_REMAINING:
                for name in active:
                    summary[name]['stopped'] = summary[name]['stopped'] or 'deadline'
                return summary
            result = run_step(step, min(STEP_TIMEOUT[step], remaining - 5), runner)
            row = summary[step]
            row['batches'] += 1
            row['requests'] += requests_made(step, result)
            row['last_state'] = result.get('state') if isinstance(result, dict) else None
            if isinstance(result, dict) and result.get('returncode'):
                row['last_returncode'] = result['returncode']
            ok, reason = keep_going(step, result)
            if not ok:
                row['stopped'] = reason
                active.remove(step)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--seconds', type=int, default=600)
    parser.add_argument('steps', nargs='+', choices=sorted(COMMANDS))
    args = parser.parse_args(argv)
    summary = loop(args.steps, max(30, min(args.seconds, 1200)))
    print(json.dumps(summary, ensure_ascii=False))
    # Background backfill is best effort: a provider timeout must not page anyone.
    # Only report failure when every step broke on its very first batch.
    if any(r.get('last_state') == 'blocked_unverified_universe' for r in summary.values()):
        return 2  # The official ordinary-stock universe failed verification: a real fault.
    broken = summary and all(r['batches'] == 1 and r.get('last_state') in ('failed', 'timeout')
                             for r in summary.values())
    return 1 if broken else 0


if __name__ == '__main__':
    raise SystemExit(main())
