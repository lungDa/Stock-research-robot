"""30-day stability record from GitHub's own data (priority list item 10). Read only.

For every workflow on main over the last DAYS days (Taipei):
- runs and conclusions (success rate over completed runs; cancelled and skipped listed apart)
- scheduled runs against the cron in the workflow file: expected, started (coverage) and the
  delay from the cron minute to the run's creation (p50/p95/max minutes)
- from logs, the lines jobs already print: DB_LATENCY (defensive-history: Actions -> Neon)
  and RENDER_HEALTH_RESULT (render-health: ok, elapsed, database_ms, rss_mb), sampled

Prints one ``STABILITY`` JSON line (workflow names, counts, minutes, milliseconds and MB only)
and, in Actions, a Markdown table in the step summary. Writes nothing anywhere else.

Usage: GITHUB_TOKEN=... GITHUB_REPOSITORY=owner/repo python scripts/stability_report.py [--days 30]
"""
import argparse
import json
import os
import re
import statistics
from datetime import datetime, timedelta, timezone

TAIPEI = timezone(timedelta(hours=8))
DAYS = 30
DB_LOG_RUNS = 120      # defensive-history runs whose logs are read for DB_LATENCY
HEALTH_LOG_RUNS = 150  # render-health runs whose logs are read for RENDER_HEALTH_RESULT
DB_LINE = re.compile(r'^(\S+) DB_LATENCY (\{.*\})', re.M)
HEALTH_LINE = re.compile(r'^(\S+) RENDER_HEALTH_RESULT (\{.*\})', re.M)
CRON_LINE = re.compile(r"""^\s*-\s*cron:\s*['"]([^'"]+)['"]""", re.M)


def _field(text, low, high):
    """Values of one cron field; supports *, lists, ranges and steps (GitHub's subset in use)."""
    values = set()
    for part in text.split(','):
        step = 1
        if '/' in part:
            part, step = part.split('/')
            step = int(step)
        if part == '*':
            start, end = low, high
        elif '-' in part:
            start, end = (int(x) for x in part.split('-'))
        else:
            start = end = int(part)
        values.update(range(start, end + 1, step))
    return values


def cron_times(expression, start, end):
    """UTC datetimes in [start, end) matching a 5-field cron (month must be *; a day of
    month and a weekday together mean "either" in cron and are not supported)."""
    minute, hour, dom, month, dow = expression.split()
    if month != '*' or (dom != '*' and dow != '*'):
        raise ValueError('unsupported cron: ' + expression)
    minutes, hours = sorted(_field(minute, 0, 59)), _field(hour, 0, 23)
    days = {d % 7 for d in _field(dow, 0, 7)}   # 0 and 7 are Sunday
    month_days = _field(dom, 1, 31)
    out = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day < end:
        if (day.isoweekday() % 7) in days and day.day in month_days:
            for h in sorted(hours):
                for m in minutes:
                    t = day.replace(hour=h, minute=m)
                    if start <= t < end:
                        out.append(t)
        day += timedelta(days=1)
    return out


def _quantiles(values):
    if not values:
        return None
    values = sorted(values)
    pick = lambda q: values[min(len(values) - 1, int(q * len(values)))]
    return {'p50': round(pick(0.5), 1), 'p95': round(pick(0.95), 1), 'max': round(values[-1], 1)}


def schedule_delays(created, expected):
    """Match each scheduled run to the latest cron time at or before it; a second run for the
    same time is not matched (no backtracking to older times). Returns (offsets in minutes,
    matched count). With a frequent cron the offset cannot exceed the interval, so it is an
    estimate of lateness ("cron_offset"), not the lateness itself; see the gaps as well."""
    import bisect
    expected = sorted(expected)
    used, offsets = set(), []
    for when in sorted(created):
        i = bisect.bisect_right(expected, when) - 1
        if i < 0 or expected[i] in used:
            continue
        used.add(expected[i])
        offsets.append((when - expected[i]).total_seconds() / 60)
    return offsets, len(used)


def gaps(created):
    created = sorted(created)
    return [(b - a).total_seconds() / 60 for a, b in zip(created, created[1:])]


def expected_times(periods, start, end):
    """periods: [(effective_from, [cron, ...])] oldest first; each holds until the next."""
    out = set()
    for i, (since, crons) in enumerate(periods):
        until = periods[i + 1][0] if i + 1 < len(periods) else end
        lo, hi = max(start, since), min(end, until)
        if lo < hi:
            for cron in crons:
                out.update(cron_times(cron, lo, hi))
    return sorted(out)


def workflow_summary(runs, periods, start, end):
    """periods: schedule history [(effective_from, [cron, ...])], or [] for no schedule."""
    conclusions = {}
    for run in runs:
        key = run.get('conclusion') or run.get('status') or 'unknown'
        conclusions[key] = conclusions.get(key, 0) + 1
    completed = sum(v for k, v in conclusions.items() if k in ('success', 'failure', 'timed_out', 'startup_failure'))
    out = {'runs': len(runs), 'conclusions': conclusions,
           'success_rate': round(conclusions.get('success', 0) / completed, 4) if completed else None,
           'failures': sum(conclusions.get(k, 0) for k in ('failure', 'timed_out', 'startup_failure'))}
    if any(crons for _, crons in periods):
        expected = expected_times(periods, start, end)
        scheduled = [datetime.fromisoformat(r['created_at'].replace('Z', '+00:00')) for r in runs
                     if r.get('event') == 'schedule']
        offsets, started = schedule_delays(scheduled, expected)
        out['schedule'] = {'expected': len(expected), 'started': started,
                           'coverage': round(started / len(expected), 4) if expected else None,
                           'cron_offset_min': _quantiles(offsets), 'gap_min': _quantiles(gaps(scheduled))}
    return out


def db_latency(samples):
    """samples: [(utc datetime, DB_LATENCY dict)] -> app_get_ms per Taipei day and overall."""
    ok = [(t, d) for t, d in samples if d.get('state') == 'ok' and isinstance(d.get('app_get_ms'), (int, float))]
    by_day = {}
    for t, d in ok:
        by_day.setdefault(str(t.astimezone(TAIPEI).date()), []).append(d['app_get_ms'])
    return {'samples': len(ok), 'failed': len(samples) - len(ok),
            'app_get_ms': _quantiles([d['app_get_ms'] for _, d in ok]),
            'round_trip_ms': _quantiles([d['round_trip_ms'] for _, d in ok if isinstance(d.get('round_trip_ms'), (int, float))]),
            'app_get_ms_by_day': {day: round(statistics.median(v), 1) for day, v in sorted(by_day.items())}}


def render_health(samples):
    rows = [d for _, d in samples if isinstance(d, dict) and isinstance(d.get('ok'), bool)]
    return {'samples': len(rows), 'ok_rate': round(sum(r['ok'] for r in rows) / len(rows), 4) if rows else None,
            'elapsed_ms': _quantiles([r['elapsed_ms'] for r in rows if isinstance(r.get('elapsed_ms'), int)]),
            'database_ms': _quantiles([r['database_ms'] for r in rows if isinstance(r.get('database_ms'), int)]),
            'rss_mb': _quantiles([r['rss_mb'] for r in rows if isinstance(r.get('rss_mb'), int)])}


def parse_lines(pattern, text):
    out = []
    for stamp, body in pattern.findall(text or ''):
        try:
            when = datetime.fromisoformat(stamp[:26].rstrip('Z') + '+00:00')
            out.append((when, json.loads(body)))
        except ValueError:
            continue
    return out


def markdown(report):
    lines = [f"### 30 天穩定紀錄（{report['from']} ~ {report['to']}，台北）", '',
             '| workflow | 執行 | 成功率 | 失敗 | 排程應跑 | 排程有跑 | 晚於排定 p50/p95（分，估計） |', '|---|---:|---:|---:|---:|---:|---|']
    for name, row in sorted(report['workflows'].items()):
        if not row['runs'] and not row.get('schedule'):
            continue   # Manual-only workflow that did not run.
        sched = row.get('schedule') or {}
        delay = sched.get('cron_offset_min') or {}
        rate = '' if row['success_rate'] is None else format(row['success_rate'], '.1%')
        delays = '{}/{}'.format(delay['p50'], delay['p95']) if delay else ''
        lines.append(f"| {name} | {row['runs']} | {rate} | {row['failures']} | "
                     f"{sched.get('expected', '')} | {sched.get('started', '')} | {delays} |")
    db, health = report['db_latency'], report['render_health']
    lines += ['', f"Actions→Neon 讀一次（app_get_ms）：{db['app_get_ms']}，樣本 {db['samples']}",
              f"Render 健康檢查：成功率 {health['ok_rate']}，database_ms {health['database_ms']}，記憶體 rss_mb {health['rss_mb']}，樣本 {health['samples']}"]
    return '\n'.join(lines) + '\n'


def schedule_history(path, start, run=None):
    """[(effective_from, crons)] from the file's git history (needs a full checkout); the
    current file alone when git history is not available (then marked by the caller)."""
    import subprocess
    run = run or (lambda *args: subprocess.run(args, capture_output=True, text=True, check=True).stdout)
    try:
        commits = [line.split('\t') for line in run('git', 'log', '--reverse', '--format=%H%x09%cI', '--', path).splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        return None
    periods = []
    for sha, when in commits:
        try:
            text = run('git', 'show', f'{sha}:{path}')
        except subprocess.CalledProcessError:
            text = ''   # Deleted in this commit.
        crons = CRON_LINE.findall(text)
        since = datetime.fromisoformat(when).astimezone(timezone.utc)
        if periods and periods[-1][1] == crons:
            continue
        periods.append((since, crons))
    # Only the period in force at start and later ones matter.
    keep = [p for p in periods if p[0] > start]
    before = [p for p in periods if p[0] <= start]
    return ([(start, before[-1][1])] if before else []) + keep


def main():  # pragma: no cover - calls GitHub
    import requests
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--days', type=int, default=DAYS)
    parser.add_argument('--out', help='also write the report JSON to this file (kept as an artifact)')
    args = parser.parse_args()
    repo = os.environ['GITHUB_REPOSITORY']
    headers = {'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'], 'Accept': 'application/vnd.github+json'}
    api = f'https://api.github.com/repos/{repo}'

    import time
    began = time.monotonic()
    quota = {'remaining': None}

    def get(url, **params):
        reply = requests.get(url, headers=headers, timeout=30, params=params or None)
        if reply.status_code != 200:
            raise SystemExit(f'GitHub API {reply.status_code}')
        left = reply.headers.get('x-ratelimit-remaining')
        quota['remaining'] = int(left) if left and left.isdigit() else quota['remaining']
        return reply.json()

    def sampling_allowed():
        # Logs are a sample: stop after 6 minutes or near the hourly API allowance.
        return time.monotonic() - began < 360 and (quota['remaining'] is None or quota['remaining'] > 250)

    def list_runs(workflow_id):
        def pages(created):
            out, page = [], 1
            while True:
                reply = get(f"{api}/actions/workflows/{workflow_id}/runs", branch='main', per_page=100, page=page, created=created)
                batch = reply.get('workflow_runs', [])
                out += batch
                if len(batch) < 100 or page >= 10:
                    return out, reply.get('total_count', len(out))
                page += 1
        runs, total = pages(f'>={start.date().isoformat()}')
        if total > len(runs):   # GitHub returns at most 1,000 per search: one search per day.
            runs = []
            day = start.date()
            while day <= end.date():
                runs += pages(day.isoformat())[0]
                day += timedelta(days=1)
        return [r for r in runs if datetime.fromisoformat(r['created_at'].replace('Z', '+00:00')) >= start]

    def log_text(run_id):
        text = ''
        for job in get(f'{api}/actions/runs/{run_id}/jobs').get('jobs', []):
            reply = requests.get(f"{api}/actions/jobs/{job['id']}/logs", headers=headers, timeout=30)
            if reply.status_code == 200:
                text += reply.text
        return text

    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(days=args.days)
    report = {'from': str(start.astimezone(TAIPEI).date()), 'to': str(end.astimezone(TAIPEI).date()),
              'workflows': {}}
    runs_by = {}
    for workflow in get(f'{api}/actions/workflows', per_page=100).get('workflows', []):
        path = workflow['path']
        name = path.rsplit('/', 1)[-1]
        if workflow.get('state') != 'active' or not name.endswith('.yml'):
            continue
        runs = list_runs(workflow['id'])
        periods = schedule_history(path, start)
        if periods is None:
            try:
                with open(path, encoding='utf-8') as handle:
                    periods = [(start, CRON_LINE.findall(handle.read()))]
            except OSError:
                periods = []
            report.setdefault('schedule_from_current_file', []).append(name)
        runs_by[name] = runs
        report['workflows'][name] = workflow_summary(runs, periods, start, end)
    db_samples, health_samples = [], []
    for run in [r for r in runs_by.get('defensive-history.yml', []) if r.get('conclusion')][:DB_LOG_RUNS]:
        if not sampling_allowed():
            report['sampling_stopped'] = True
            break
        db_samples += parse_lines(DB_LINE, log_text(run['id']))
    for run in [r for r in runs_by.get('render-health.yml', []) if r.get('conclusion')][:HEALTH_LOG_RUNS]:
        if not sampling_allowed():
            report['sampling_stopped'] = True
            break
        health_samples += parse_lines(HEALTH_LINE, log_text(run['id']))
    report['db_latency'] = db_latency(db_samples)
    report['render_health'] = render_health(health_samples)
    print('STABILITY ' + json.dumps(report, sort_keys=True, ensure_ascii=False), flush=True)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as handle:
            json.dump(report, handle, sort_keys=True, ensure_ascii=False, indent=1)
    summary = os.getenv('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as handle:
            handle.write(markdown(report))


if __name__ == '__main__':
    main()
