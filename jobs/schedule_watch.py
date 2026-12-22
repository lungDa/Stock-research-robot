"""Item 15: did yesterday's scheduled work happen, on time and in full?

GitHub's cron runs hours late or not at all, and a workflow that ends green can still have
delivered nothing. Once a day (the first ranking-wake run of the morning) this checks the
previous session against fixed deadlines and keeps one small record:

  missing  no run at all by the deadline     late     first run started after the deadline
  failed   runs ended, none successfully      running  still going at the deadline (counted late)
  ok       started in time and succeeded      pending  deadline not reached yet (never stored)

For the two ranking pushes the business result decides, not the workflow colour: the slot's
completion marker (written when LINE accepted the Top 10) and when it was written.

Codes, minutes and counts only: the record and the log line hold no symbols, prices or text.
"""
from datetime import datetime, time, timedelta, timezone

from app.services.freshness import TAIPEI

# name -> (workflow file, window start, deadline, conclusions that do not count as a run)
WATCHED = {
    'intraday': ('spark-intraday.yml', time(13, 45), time(14, 30), ('cancelled', 'skipped')),
    'daily': ('daily.yml', time(18, 0), time(19, 5), ('cancelled',)),
    'ledger': ('ledger-check.yml', time(20, 0), time(20, 40), ('cancelled',)),
}
SLOT_DEADLINES = {'morning': time(11, 40), 'evening': time(19, 40)}
LABELS = {'morning': '11:30 推播', 'evening': '19:30 推播', 'intraday': '分鐘行情',
          'daily': 'Daily 掃描', 'ledger': '帳本檢查'}
STATE_LABELS = {'missing': '沒跑', 'late': '晚了', 'failed': '失敗', 'running': '逾時未完成'}
KEY = 'schedule:watch:'
LATEST = 'schedule:watch:latest'


def _stamp(text):
    try:
        return datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _minutes(late_by):
    return max(1, int(late_by // 60))


def evaluate_workflow(day, runs, start, deadline, ignore, now):
    """Judged by the first SUCCESSFUL run: an on-time failure that only a later retry fixed is
    late, and failures with a retry still going are 'running', never ok."""
    begin = datetime.combine(day, start, TAIPEI).timestamp()
    due = datetime.combine(day, deadline, TAIPEI).timestamp()
    if now < due:
        return {'state': 'pending'}
    ours = sorted((r for r in runs if (_stamp(r.get('created_at')) or 0) >= begin
                   and r.get('conclusion') not in ignore), key=lambda r: _stamp(r.get('created_at')))
    if not ours:
        return {'state': 'missing'}
    good = [r for r in ours if r.get('status') == 'completed' and r.get('conclusion') == 'success']
    if not good:
        if any(r.get('status') != 'completed' for r in ours):
            return {'state': 'running'}
        return {'state': 'failed', 'runs': len(ours)}
    first = _stamp(good[0]['created_at'])
    if first > due:
        return {'state': 'late', 'minutes': _minutes(first - due)}
    return {'state': 'ok'}


def evaluate_slot(day, slot, marker, now):
    due = datetime.combine(day, SLOT_DEADLINES[slot], TAIPEI).timestamp()
    at = marker.get('at') if isinstance(marker, dict) else None
    if isinstance(at, (int, float)) and at <= due:
        return {'state': 'ok'}
    if now < due:
        return {'state': 'pending'}
    if isinstance(at, (int, float)):
        return {'state': 'late', 'minutes': _minutes(at - due)}
    return {'state': 'missing'}


def evaluate(day, runs_by_workflow, markers, now):
    """runs_by_workflow: workflow file -> runs (None = GitHub unreadable); markers: slot -> marker."""
    items = {}
    for slot in SLOT_DEADLINES:
        items[slot] = evaluate_slot(day, slot, markers.get(slot), now)
    for name, (workflow, start, deadline, ignore) in WATCHED.items():
        runs = runs_by_workflow.get(workflow)
        items[name] = ({'state': 'unknown'} if runs is None
                       else evaluate_workflow(day, runs, start, deadline, ignore, now))
    problems = sorted(n for n, v in items.items() if v['state'] in STATE_LABELS)
    return {'day': day.isoformat(), 'items': items, 'problems': problems}


def summary_line(record):
    """One short line for LINE「資料狀態」, or '' when nothing went wrong."""
    if not isinstance(record, dict) or not record.get('problems'):
        return ''
    parts = []
    for name in record['problems']:
        item = record['items'].get(name, {})
        text = LABELS.get(name, name) + STATE_LABELS.get(item.get('state'), '')
        if item.get('minutes'):
            text += f" {item['minutes']} 分"
        parts.append(text)
    return f"\n{record.get('day')} 排程異常：" + '、'.join(parts)


def previous_session(today, session, limit=10):
    """The last session before today; None when the calendar cannot say (never guess)."""
    day = today
    for _ in range(limit):
        day -= timedelta(days=1)
        known = session(day)
        if known is True:
            return day
        if known is None:
            return None
    return None


def github_runs(workflow, day, env):  # pragma: no cover - calls GitHub
    """Runs of one workflow created on ``day`` (Taipei), or None when GitHub cannot be read."""
    import requests
    from jobs.ranking_wake import _github
    try:
        repo, headers = _github(env)
        lo = datetime.combine(day, time(0), TAIPEI).astimezone(timezone.utc)
        hi = lo + timedelta(days=1)
        span = f"{lo:%Y-%m-%dT%H:%M:%SZ}..{hi:%Y-%m-%dT%H:%M:%SZ}"
        out = []
        for page in range(1, 5):   # workflow_run wake-ups can add dozens of runs a day.
            reply = requests.get(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/runs',
                                 params={'created': span, 'per_page': 100, 'page': page},
                                 timeout=(5, 15), headers=headers)
            if reply.status_code != 200:
                return None
            runs = reply.json().get('workflow_runs') or []
            out += [{k: r.get(k) for k in ('created_at', 'status', 'conclusion')} for r in runs]
            if len(runs) < 100:
                return out
        return None   # 400 or more runs: cannot be sure the first one is in view.
    except Exception:
        return None


def check_previous(today, now, *, session, read, claim, write, env, runs=github_runs):
    """Evaluate the previous session once (first write wins). Returns the problems list,
    'already' when another run did it, or None when there is no previous session."""
    day = previous_session(today, session)
    if day is None:
        return None
    key = KEY + day.isoformat()
    if read(key, None) is not None:
        return 'already'
    from app.services.ranking_diagnostics import github_completed_key
    markers = {slot: read(github_completed_key(slot, day.isoformat()), None) for slot in SLOT_DEADLINES}
    workflows = {wf: runs(wf, day, env) for wf, *_ in WATCHED.values()}
    if any(value is None for value in workflows.values()):
        return 'unknown'   # GitHub unreadable: store nothing, so a later wake tries again.
    record = evaluate(day, workflows, markers, now)
    write(LATEST, record)   # Before the claim: a failed write here is simply retried next wake.
    claim(key, record)
    return record['problems']
