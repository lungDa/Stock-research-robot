"""Day Trader forward validation collector: append-only, complete sessions only, no network."""
import json
import subprocess
from datetime import datetime, timedelta

import pytest

from app.services.freshness import TAIPEI
from scripts import collect_forward_bars as fb


def session(d, close=100.0, last=(13, 20), skip=()):
    start = datetime(2026, 12, d, 9, 0, tzinfo=TAIPEI)
    rows, t = [], start
    while (t.hour, t.minute) <= last:
        if (t.hour, t.minute) not in skip:
            rows.append({'Datetime': t, 'Open': close, 'High': close, 'Low': close, 'Close': close,
                         'Volume': 1000})
        t += timedelta(minutes=5)
    return rows


def fake_bars(rows):
    return lambda code: (b'raw-' + code.encode(), list(rows))


def run(root, now, rows, twse=b'{}'):
    return fb.collect(root, now, bars=fake_bars(rows), twse=lambda c, m: twse, pause=lambda s: None)


def manifests(root):
    return [json.loads(line) for path in sorted((root / 'manifests').glob('*.jsonl'))
            for line in path.read_text().splitlines()]


def test_only_completed_and_complete_sessions_are_stored(tmp_path):
    now = datetime(2026, 12, 23, 10, 0, tzinfo=TAIPEI)          # 12-23 still trading.
    counts = run(tmp_path, now, session(22) + session(23, last=(9, 55)))
    assert counts['stored'] == 3 and counts['errors'] == 0 and counts['downloads'] == 3
    assert (tmp_path / 'bars' / '2330' / '2026-12-22.csv').exists()
    assert not (tmp_path / 'bars' / '2330' / '2026-12-23.csv').exists()
    text = (tmp_path / 'bars' / '2330' / '2026-12-22.csv').read_text().splitlines()
    assert text[0] == 'Datetime,Open,High,Low,Close,Volume' and len(text) == 54
    assert text[1].startswith('2026-12-22T09:00:00+08:00')


@pytest.mark.parametrize('rows', [session(22, last=(13, 15)), session(22, skip={(10, 5)}),
                                  session(22) + session(22)[:1]])
def test_incomplete_session_is_not_stored_so_a_later_complete_copy_wins(tmp_path, rows):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    assert run(tmp_path, now, rows)['incomplete'] == 3
    assert not (tmp_path / 'bars' / '2002' / '2026-12-22.csv').exists()
    assert run(tmp_path, now + timedelta(hours=5), session(22))['stored'] == 3


def test_closing_bar_at_1325_is_allowed():
    assert fb.complete(session(22, last=(13, 25)))
    assert not fb.complete(session(22, last=(13, 30)))


def test_a_stored_session_is_never_rewritten_and_a_differing_copy_is_a_conflict(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    run(tmp_path, now, session(22))
    first = (tmp_path / 'bars' / '2002' / '2026-12-22.csv').read_bytes()
    counts = run(tmp_path, now + timedelta(hours=1), session(22, close=101.0))
    assert counts['conflict'] == 3 and counts['stored'] == 0
    assert (tmp_path / 'bars' / '2002' / '2026-12-22.csv').read_bytes() == first
    assert [m['kind'] for m in manifests(tmp_path)].count('conflict') == 3
    assert run(tmp_path, now + timedelta(hours=2), session(22))['same'] == 3


def test_originals_and_twse_reports_are_kept_with_hashes(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    run(tmp_path, now, session(22), twse=b'{"stat":"OK"}')
    lines = manifests(tmp_path)
    originals = [m for m in lines if m['kind'] == 'original']
    assert len(originals) == 3 and all((tmp_path / m['path']).read_bytes().startswith(b'raw-') for m in originals)
    assert [m['month'] for m in lines if m['kind'] == 'twse_report'] == ['202612'] * 3
    assert run(tmp_path, now + timedelta(hours=1), session(22), twse=b'{"stat":"OK"}')['twse_stored'] == 0


def test_early_in_a_month_last_months_report_is_fetched_too():
    assert fb.report_months(datetime(2027, 1, 4, 15, 30, tzinfo=TAIPEI)) == ['202701', '202612']
    assert fb.report_months(datetime(2027, 1, 11, 15, 30, tzinfo=TAIPEI)) == ['202701']


def test_a_failing_yahoo_download_still_fetches_twse_and_the_rest_continue(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    asked = []
    def bars(code):
        if code == '2303':
            raise TimeoutError()
        return b'raw', session(22)
    counts = fb.collect(tmp_path, now, bars=bars, twse=lambda c, m: asked.append(c) or b'{}',
                        pause=lambda s: None)
    assert counts['errors'] == 1 and counts['stored'] == 2 and counts['downloads'] == 2
    assert asked == list(fb.SYMBOLS)


def test_two_runs_in_git_only_ever_add_files(tmp_path):
    """Codex P0: the workflow refuses any change that is not an added file; a second run must
    pass that check (no file is ever appended to or rewritten)."""
    git = lambda *a: subprocess.run(['git', '-C', str(tmp_path), *a], check=True, capture_output=True,
                                    text=True).stdout
    git('init', '-q', '-b', 'data')
    git('config', 'user.email', 'x@example.invalid')
    git('config', 'user.name', 'x')
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    for step in range(3):
        rows = session(22, close=100.0 + step)       # Later copies differ: conflicts, no rewrite.
        run(tmp_path, now + timedelta(hours=step), rows, twse=b'{"n":%d}' % step)
        git('add', '-A')
        assert git('diff', '--cached', '--diff-filter=a', '--name-only') == ''
        git('commit', '-q', '-m', f'run {step}')


def test_workflow_only_adds_files_and_touches_no_secrets():
    text = open('.github/workflows/day-trader-forward.yml', encoding='utf-8').read()
    assert 'secrets.' not in text and 'DATABASE_URL' not in text
    assert '--diff-filter=a' in text and 'refs/heads/main' in text
    assert 'push --force' not in text and 'push -f' not in text
    assert 'x-access-token:${{' not in text            # Token never inside a remote URL.
