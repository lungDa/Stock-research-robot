"""Render cold-start success rate from past health-check runs (read only, GitHub API).

Reads the last N completed main runs of render-health.yml and streamlit-visit.yml and,
from each run's log, the RENDER_HEALTH_RESULT line that scripts/check_render_health.py
prints (older runs: its plain-text lines). A passing check may have hit an instance that
was already awake, so "first-try success" is the closest thing to a warm instance and
"recovered after retries" to a cold start that the retries covered.

Usage: GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/repo python scripts/render_health_stats.py [--runs 100]
Prints one JSON object. Never changes or re-runs anything.
"""
import argparse
import json
import os
import re
import statistics

WORKFLOWS = ('render-health.yml', 'streamlit-visit.yml')
RESULT = re.compile(r'RENDER_HEALTH_RESULT (\{.*\})')
LEGACY_OK = re.compile(r'Confirmed Render /(?:health|ready)')
LEGACY_ATTEMPTS = re.compile(r'after (\d+) attempt')
# GitHub shows ::error:: as ##[error] in downloaded logs; the oldest script died with a traceback.
LEGACY_FAIL = re.compile(r'(?:::error::|##\[error\])Render (?:health|readiness)|urllib\.error\.HTTPError: HTTP Error \d+|^\S* ?(?:TimeoutError|socket\.timeout|urllib\.error\.URLError|ConnectionResetError)\b', re.M)


def parse(log_text):
    """One record from one run's log: {'ok', 'attempts', 'elapsed_ms', 'reason', 'source'} or None."""
    found = RESULT.findall(log_text or '')
    if found:
        try:
            data = json.loads(found[-1])
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get('schema') == 1 and isinstance(data.get('ok'), bool):
            return {'ok': data['ok'], 'attempts': data.get('attempts'), 'elapsed_ms': data.get('elapsed_ms'),
                    'reason': data.get('reason'), 'source': 'json'}
    attempts = LEGACY_ATTEMPTS.findall(log_text or '')
    count = int(attempts[-1]) if attempts else None
    if LEGACY_FAIL.search(log_text or ''):   # A failed step fails the run even if another step passed.
        return {'ok': False, 'attempts': count, 'elapsed_ms': None, 'reason': 'legacy', 'source': 'legacy'}
    if LEGACY_OK.search(log_text or ''):
        return {'ok': True, 'attempts': count or 1, 'elapsed_ms': None, 'reason': 'ok', 'source': 'legacy'}
    return None


def summarize(records, runs_seen):
    known = [r for r in records if r is not None]
    ok = [r for r in known if r['ok']]
    first = [r for r in ok if r.get('attempts') == 1]
    retried = [r for r in known if (r.get('attempts') or 0) > 1]
    elapsed = sorted(r['elapsed_ms'] for r in known if isinstance(r.get('elapsed_ms'), int))

    def pct(part, whole):
        return round(len(part) / len(whole), 4) if whole else None

    def quantile(q):
        return elapsed[min(len(elapsed) - 1, int(q * len(elapsed)))] if elapsed else None
    return {'runs': runs_seen, 'with_result': len(known), 'unknown': runs_seen - len(known),
            'success_rate': pct(ok, known), 'first_try_success_rate': pct(first, known),
            'retried_runs': len(retried), 'recovered_after_retries': pct([r for r in retried if r['ok']], retried),
            'mean_extra_attempts': (round(statistics.mean((r['attempts'] or 1) - 1 for r in known if r.get('attempts')), 2)
                                    if any(r.get('attempts') for r in known) else None),
            'p50_ms': quantile(0.5), 'p95_ms': quantile(0.95),
            'failures_by_reason': {k: sum(1 for r in known if not r['ok'] and r['reason'] == k)
                                   for k in sorted({r['reason'] for r in known if not r['ok']})}}


def main():  # pragma: no cover - calls GitHub
    import requests
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs', type=int, default=100)
    args = parser.parse_args()
    repo = os.environ['GITHUB_REPOSITORY']
    headers = {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'}
    api = f'https://api.github.com/repos/{repo}'
    def get(url, **params):
        reply = requests.get(url, headers=headers, timeout=30, params=params or None)
        if reply.status_code != 200:   # Bad token, rate limit: no figures rather than misleading ones.
            raise SystemExit(f'GitHub API {reply.status_code} for {url}')
        return reply

    records, seen, missing_logs = [], 0, 0
    for workflow in WORKFLOWS:
        runs, page = [], 1
        while len(runs) < args.runs:
            batch = get(f'{api}/actions/workflows/{workflow}/runs', branch='main', status='completed',
                        per_page=100, page=page).json().get('workflow_runs', [])
            runs += batch
            if len(batch) < 100:
                break
            page += 1
        for run in runs[:args.runs]:
            if run.get('conclusion') in ('cancelled', 'skipped') or run.get('run_attempt', 1) != 1:
                continue   # Not a real check, or a manual re-run (would count one check twice).
            seen += 1
            text = ''
            for job in get(f"{api}/actions/runs/{run['id']}/jobs").json().get('jobs', []):
                reply = requests.get(f"{api}/actions/jobs/{job['id']}/logs", headers=headers, timeout=30)
                if reply.status_code == 200:
                    text += reply.text
                elif reply.status_code == 404 or reply.status_code == 410:
                    missing_logs += 1   # Logs expired: the run stays in the unknown bucket.
                else:
                    raise SystemExit(f'GitHub API {reply.status_code} for job logs')
            records.append(parse(text))
    summary = summarize(records, seen)
    summary['expired_logs'] = missing_logs
    print(json.dumps(summary, sort_keys=True))


if __name__ == '__main__':
    main()
