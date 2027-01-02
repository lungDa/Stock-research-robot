"""Render keeps the clock, GitHub Actions does the work (stability: scheduled runs).

GitHub started 2-25 % of the scheduled runs of most workflows in December 2026 (render-health
72 of 3,033, defensive-history 61 of 252; scripts/stability_report.py). The paid Render
instance does not sleep, so one daemon thread here dispatches a short allowlist of workflows
at fixed Taipei times. The existing GitHub cron stays as a backup.

- Off unless RENDER_WORKFLOW_SCHEDULER=1, a GitHub token and PostgreSQL are configured.
- While waiting it only reads the clock: no database, no network.
- A slot is claimed once, first write wins (app.db.claim on ``scheduler:v1:<workflow>:<UTC
  minute>``), before the POST, so two instances during a deploy or a restart send at most one
  dispatch per slot. A crash between the claim and the POST loses that slot (the backup cron
  and the workflows' own recovery remain).
- After a restart only the latest missed slot of each workflow within its grace is sent.
- Each process tries a slot once; failures are counted, never retried beyond two short
  retries of a clearly unaccepted request. Logs carry workflow names, states and counts only.
"""
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo('Asia/Taipei')
LOG = logging.getLogger('uvicorn.error')  # Render shows only uvicorn's logger (as spark_live).
PREFIX = 'scheduler:v1:'
TICK = 20
# (workflow file, Taipei (hour, minute) times, weekdays (Mon=0) or None for every day,
#  grace minutes, inputs). Phase 1 (Codex plan, reviews/2026-12-31-render-scheduler-pre.log):
# ranking-wake already orchestrates the 11:30/19:30 pushes, 13:50 intraday, 18:20 Daily,
# 19:00 digest and 20:10 ledger check; data-refresh moves 18:11 to 16:41, away from Daily.
SCHEDULE = (
    ('ranking-wake.yml', ((9, 41), (13, 11), (17, 11)), (0, 1, 2, 3, 4), 45, {}),
    ('data-refresh.yml', ((6, 11), (12, 11), (16, 41), (23, 11)), None, 90, {}),
    ('etf-dividends.yml', ((5, 35),), None, 120, {}),   # FinMind shadow, before the day's other users.
)


def slots(now, schedule=SCHEDULE):
    """The latest slot of each workflow that is due and still within its grace: [(workflow,
    slot UTC datetime, inputs)]."""
    now = now.astimezone(TAIPEI)
    out = []
    for workflow, times, weekdays, grace, inputs in schedule:
        best = None
        for back in (0, 1):
            day = (now - timedelta(days=back)).date()
            if weekdays is not None and day.weekday() not in weekdays:
                continue
            for hour, minute in times:
                at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=TAIPEI)
                if at <= now < at + timedelta(minutes=grace) and (best is None or at > best):
                    best = at
        if best is not None:
            out.append((workflow, best.astimezone(timezone.utc), inputs))
    return out


def slot_key(workflow, slot):
    return f'{PREFIX}{workflow}:{slot:%Y-%m-%dT%H:%MZ}'


def post(workflow, inputs, token, repo, requests_post=None):
    """One workflow_dispatch; returns 'accepted', 'rejected_<status>' or 'error_<type>'."""
    if requests_post is None:
        import requests
        requests_post = requests.post
    try:
        reply = requests_post(f'https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches',
                              json={'ref': 'main', **({'inputs': inputs} if inputs else {})}, timeout=(5, 15),
                              headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                                       'X-GitHub-Api-Version': '2022-11-28'})
    except Exception as exc:   # Never the token or the reply body.
        return 'error_' + type(exc).__name__
    return 'accepted' if reply.status_code == 204 else f'rejected_{reply.status_code}'


class Scheduler:
    def __init__(self, token, repo, *, claim=None, send=None, clock=None, sleep=None, schedule=SCHEDULE, stop=None):
        from app import db
        self.token, self.repo, self.schedule = token, repo, schedule
        self.claim = claim or db.claim
        self.send = send or post
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.stop = stop or threading.Event()
        self.sleep = sleep or self.stop.wait   # Interrupted by shutdown.
        self.tried = set()
        self.counts = {}

    def _count(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1

    def tick(self):
        """One look at the clock; touches the database only for a slot not yet tried here."""
        for workflow, slot, inputs in slots(self.clock(), self.schedule):
            key = slot_key(workflow, slot)
            if self.stop.is_set():
                return   # Shutting down: leave unclaimed slots to the next instance.
            if key in self.tried:
                continue
            self.tried.add(key)
            try:
                mine = self.claim(key, {'at': time.time(), 'slot': slot.isoformat(), 'workflow': workflow})
            except Exception as exc:
                self._count('claim_error')
                LOG.info('workflow_scheduler claim_error workflow=%s error=%s', workflow, type(exc).__name__)
                continue   # Fail closed: no claim, no dispatch.
            if not mine:
                self._count('duplicate')
                continue
            result = 'error_unknown'
            for attempt in range(3):
                if self.stop.is_set():
                    result = 'stopped'
                    break
                result = self.send(workflow, inputs, self.token, self.repo)
                # Retry only what GitHub clearly did not take: a 5xx or 429 answer.
                if attempt == 2 or not (result.startswith('rejected_5') or result == 'rejected_429'):
                    break
                self.sleep(5 * 4 ** attempt)   # 5 s, then 20 s
            self._count(result)
            LOG.info('workflow_scheduler dispatch workflow=%s result=%s', workflow, result)
        if len(self.tried) > 500:   # Keep memory bounded: the newest slots by time, not by name.
            self.tried = set(sorted(self.tried, key=lambda k: k.rsplit(':', 2)[-2:])[-200:])

    def run(self, stop):
        LOG.info('workflow_scheduler started workflows=%d', len(self.schedule))
        beats = 0
        while not stop.wait(TICK):
            try:
                self.tick()
            except Exception as exc:   # The loop must outlive any surprise.
                self._count('tick_error')
                LOG.info('workflow_scheduler tick_error error=%s', type(exc).__name__)
            beats += 1
            if beats % 180 == 0:   # About once an hour, from memory only.
                LOG.info('workflow_scheduler counts %s', dict(sorted(self.counts.items())))


def start(env, stop):
    """Start the daemon thread when switched on and configured; returns it or None."""
    from app.db import engine
    if env.get('RENDER_WORKFLOW_SCHEDULER', '0') != '1':
        return None
    token = (env.get('GITHUB_DISPATCH_TOKEN') or '').strip()
    if not token or engine.dialect.name != 'postgresql':
        LOG.info('workflow_scheduler not started: not configured')
        return None
    scheduler = Scheduler(token, env.get('GITHUB_DISPATCH_REPO') or 'lungDa/Stock-research-robot', stop=stop)
    thread = threading.Thread(target=scheduler.run, args=(stop,), name='workflow-scheduler', daemon=True)
    thread.start()
    return thread
