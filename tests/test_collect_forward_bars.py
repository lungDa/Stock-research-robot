"""Day Trader forward validation collector: append-only, completed sessions only, no network."""
import json
from datetime import datetime

from app.services.freshness import TAIPEI
from scripts import collect_forward_bars as fb


def bar(d, h, m, close=100.0):
    return {'Datetime': datetime(2026, 12, d, h, m, tzinfo=TAIPEI), 'Open': close, 'High': close,
            'Low': close, 'Close': close, 'Volume': 1000}


def fake_bars(rows):
    return lambda code: (b'raw-' + code.encode(), list(rows))


def manifest(root):
    return [json.loads(line) for line in (root / 'manifest.jsonl').read_text().splitlines()]


def test_only_completed_sessions_are_stored(tmp_path):
    rows = [bar(22, 9, 0), bar(22, 13, 25), bar(23, 9, 0)]
    now = datetime(2026, 12, 23, 10, 0, tzinfo=TAIPEI)          # 12-23 still trading.
    counts = fb.collect(tmp_path, now, bars=fake_bars(rows), twse=lambda c, n: b'{}', pause=lambda s: None)
    assert counts['stored'] == 3 and counts['errors'] == 0       # One session per symbol.
    assert (tmp_path / 'bars' / '2330' / '2026-12-22.csv').exists()
    assert not (tmp_path / 'bars' / '2330' / '2026-12-23.csv').exists()
    text = (tmp_path / 'bars' / '2330' / '2026-12-22.csv').read_text().splitlines()
    assert text[0] == 'Datetime,Open,High,Low,Close,Volume' and len(text) == 3
    assert text[1].startswith('2026-12-22T09:00:00+08:00')


def test_a_stored_session_is_never_rewritten_and_a_differing_copy_is_a_conflict(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    fb.collect(tmp_path, now, bars=fake_bars([bar(22, 9, 0)]), twse=lambda c, n: b'{}', pause=lambda s: None)
    first = (tmp_path / 'bars' / '2002' / '2026-12-22.csv').read_bytes()
    counts = fb.collect(tmp_path, now, bars=fake_bars([bar(22, 9, 0, close=101.0)]),
                        twse=lambda c, n: b'{}', pause=lambda s: None)
    assert counts['conflict'] == 3 and counts['stored'] == 0
    assert (tmp_path / 'bars' / '2002' / '2026-12-22.csv').read_bytes() == first
    kinds = [m['kind'] for m in manifest(tmp_path)]
    assert kinds.count('conflict') == 3
    again = fb.collect(tmp_path, now, bars=fake_bars([bar(22, 9, 0)]), twse=lambda c, n: b'{}',
                       pause=lambda s: None)
    assert again['same'] == 3


def test_originals_and_twse_reports_are_kept_with_hashes(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    fb.collect(tmp_path, now, bars=fake_bars([bar(22, 9, 0)]), twse=lambda c, n: b'{"stat":"OK"}',
               pause=lambda s: None)
    lines = manifest(tmp_path)
    originals = [m for m in lines if m['kind'] == 'original']
    assert len(originals) == 3 and all((tmp_path / m['path']).read_bytes().startswith(b'raw-') for m in originals)
    reports = [m for m in lines if m['kind'] == 'twse_report']
    assert len(reports) == 3 and all(m['month'] == '202612' for m in reports)
    counts = fb.collect(tmp_path, now, bars=fake_bars([bar(22, 9, 0)]), twse=lambda c, n: b'{"stat":"OK"}',
                        pause=lambda s: None)
    assert counts['twse_stored'] == 0                             # Same report: not stored twice.


def test_a_failing_source_is_counted_and_the_rest_continue(tmp_path):
    now = datetime(2026, 12, 23, 15, 30, tzinfo=TAIPEI)
    def bars(code):
        if code == '2303':
            raise TimeoutError()
        return b'raw', [bar(22, 9, 0)]
    counts = fb.collect(tmp_path, now, bars=bars, twse=lambda c, n: b'{}', pause=lambda s: None)
    assert counts['errors'] == 1 and counts['stored'] == 2


def test_workflow_never_rewrites_stored_files_and_touches_no_secrets():
    text = open('.github/workflows/day-trader-forward.yml', encoding='utf-8').read()
    assert 'secrets.' not in text and 'DATABASE_URL' not in text
    assert '--diff-filter=MD' in text and 'refs/heads/main' in text
    assert 'push --force' not in text and 'push -f' not in text
