"""Forward validation adapter: the data branch must give the evaluator exactly what the pinned
archive path gives it, and anything that does not match its manifests must block."""
import hashlib
import json
from datetime import datetime, timedelta

import pytest

from app.services.freshness import TAIPEI
from scripts import check_intraday_slippage, collect_forward_bars as fb
from scripts import forward_evidence_inputs as fi
from scripts import prepare_twse_replay_inputs as prepare
from scripts import report_cross_symbol_evidence as gate
from scripts import report_forward_evidence as runner

SYMBOLS = ['2002', '2303', '2330']
MONTHS = ['2024-04']
WINDOW = {'train_sessions': 1, 'test_sessions': 1, 'min_train_trades': 1,
          'min_test_folds': 3, 'min_test_trades': 3}


def bars_for(day):
    """One complete session; days 2 and 4 carry Yahoo's optional 13:25 bar."""
    start = datetime(2024, 4, day, 9, 0, tzinfo=TAIPEI)
    rows = []
    for i in range(54 if day % 2 == 0 else 53):
        o, h, l, c, v = (100, 103, 99, 102, 200) if i == 20 + day else (100, 101, 99, 100, 100 + i)
        rows.append({'Datetime': start + timedelta(minutes=5 * i), 'Open': float(o), 'High': float(h),
                     'Low': float(l), 'Close': float(c), 'Volume': v})
    return rows


def april_report(code):
    return json.dumps({'stat': 'OK', 'title': f'113年04月 {code} 測試', 'date': '20240401',
                       'fields': ['日期', '開盤價', '最高價', '最低價'],
                       'data': [[f'113/04/{d:02d}', '100', '103', '99'] for d in range(1, 5)]},
                      ensure_ascii=False).encode()


def twse(code, month):
    if month != '202404':
        return b'not yet'
    return april_report(code)


@pytest.fixture
def hashes():
    saved = dict(prepare.ARCHIVE_SHA256)
    yield prepare.ARCHIVE_SHA256
    prepare.ARCHIVE_SHA256.clear()
    prepare.ARCHIVE_SHA256.update(saved)


@pytest.fixture
def branch(tmp_path):
    root = tmp_path / 'branch'
    rows = [r for d in range(1, 5) for r in bars_for(d)]
    fb.collect(root, datetime(2024, 5, 2, 15, 30, tzinfo=TAIPEI), bars=lambda code: (b'raw', rows),
               twse=twse, pause=lambda s: None)
    return root


def direct_bundle(tmp_path, hashes):
    """The same sessions through the historical path: pinned-style archive + imported report."""
    root = tmp_path / 'direct'
    root.mkdir()
    for code in SYMBOLS:
        lines = ['Datetime,Open,High,Low,Close,Volume']
        for d in range(1, 5):
            lines += [f"{r['Datetime'].isoformat()},{r['Open']},{r['High']},{r['Low']},{r['Close']},{r['Volume']}"
                      for r in bars_for(d)]
        archive = root / f'{code}.csv'
        archive.write_text('\n'.join(lines) + '\n')
        hashes[code] = hashlib.sha256(archive.read_bytes()).hexdigest()
        src = tmp_path / f'src-{code}.json'
        src.write_bytes(april_report(code))
        prepare.import_reference(src, root, symbol=code, period='2024-04', kind='json',
                                 source=f'https://www.twse.com.tw/exchangeReport/STOCK_DAY?date=20240401&stockNo={code}')
    return root


def test_rebuilt_inputs_give_the_same_evaluation_as_the_historical_path(tmp_path, branch, hashes):
    expected = gate.report(direct_bundle(tmp_path, hashes), SYMBOLS, MONTHS, peer_rule='pooled', **WINDOW)
    work = tmp_path / 'work'
    record = fi.build(branch, work, '2024-04', '2024-04', SYMBOLS)
    assert {c: v['sessions'] for c, v in record['archives'].items()} == dict.fromkeys(SYMBOLS, 4)
    assert record['missing_reports'] == []
    assert (work / '2330.csv').read_bytes() == (tmp_path / 'direct' / '2330.csv').read_bytes()
    prepare.import_batch(work / 'originals' / 'batch.json', work)
    with check_intraday_slippage.forward_archive_hashes(
            {c: v['sha256'] for c, v in record['archives'].items()}):
        got = gate.report(work, SYMBOLS, MONTHS, peer_rule='pooled',
                          raw_manifest=work / 'originals' / 'batch.json', **WINDOW)
    assert got['status'] == expected['status'] == 'descriptive_report_ready'
    assert got['test_coverage_by_symbol'] == expected['test_coverage_by_symbol']
    assert got['out_of_sample'] == expected['out_of_sample']


def test_a_changed_session_file_blocks(tmp_path, branch):
    path = branch / 'bars' / '2330' / '2024-04-02.csv'
    path.write_bytes(path.read_bytes().replace(b'102.0', b'103.0'))
    with pytest.raises(fi.ForwardDataError):
        fi.build(branch, tmp_path / 'work', '2024-04', '2024-04', SYMBOLS)


def test_a_session_file_without_a_manifest_entry_blocks(tmp_path, branch):
    extra = branch / 'bars' / '2330' / '2024-04-05.csv'
    extra.write_bytes((branch / 'bars' / '2330' / '2024-04-02.csv').read_bytes())
    with pytest.raises(fi.ForwardDataError):
        fi.build(branch, tmp_path / 'work', '2024-04', '2024-04', SYMBOLS)


def test_a_later_differing_download_never_replaces_the_first_copy(tmp_path, branch):
    first = (branch / 'bars' / '2002' / '2024-04-01.csv').read_bytes()
    changed = [{**r, 'Close': 99.0} for r in bars_for(1)]
    counts = fb.collect(branch, datetime(2024, 5, 3, 15, 30, tzinfo=TAIPEI), bars=lambda code: (b'raw2', changed),
                        twse=twse, pause=lambda s: None)
    assert counts['conflict'] == 3
    fi.build(branch, tmp_path / 'work', '2024-04', '2024-04', SYMBOLS)
    archive = (tmp_path / 'work' / '2002.csv').read_bytes()
    assert first.split(b'\n', 1)[1] in archive


def test_only_cohort_months_and_only_reports_fetched_after_the_month_ended(tmp_path):
    root = tmp_path / 'branch'
    rows = [r for d in range(1, 5) for r in bars_for(d)]
    # Retrieved on 04-29: April still running, so that report cannot govern April.
    fb.collect(root, datetime(2024, 4, 29, 15, 30, tzinfo=TAIPEI), bars=lambda code: (b'raw', rows),
               twse=lambda c, m: april_report(c), pause=lambda s: None)
    record = fi.build(root, tmp_path / 'work', '2024-04', '2024-04', SYMBOLS)
    assert record['missing_reports'] == [f'{c}-2024-04' for c in SYMBOLS]
    later = fi.build(root, tmp_path / 'work2', '2024-05', '2024-05', SYMBOLS)
    assert all(v['sessions'] == 0 for v in later['archives'].values())   # April never leaks in.


def test_months_between_crosses_years():
    assert fi.months_between('2027-11', '2028-02') == ['2027-11', '2027-12', '2028-01', '2028-02']
    assert len(fi.months_between(runner.FIRST_MONTH, runner.LAST_MONTH)) == 18


def test_runner_refuses_interim_looks(tmp_path, capsys):
    # June reports are still collected until 07-10, so 07-10 23:59 Taipei is still too early.
    assert runner.run(tmp_path, datetime(2028, 7, 10, 23, 59, tzinfo=TAIPEI)) == runner.REFUSED
    assert runner.run(tmp_path, datetime(2027, 3, 1, tzinfo=TAIPEI), ['2027-01']) == runner.REFUSED
    assert 'refused' in capsys.readouterr().out


def test_pipeline_check_on_pre_cohort_months_runs_end_to_end(branch, hashes, capsys):
    code = runner.run(branch, datetime(2026, 12, 30, tzinfo=TAIPEI), ['2024-04'])
    stage, report = capsys.readouterr().out.split('\n', 1)
    assert json.loads(stage)['pipeline_check'] is True
    # Hashes, provenance and the raw TWSE references all pass; only the registered 20+5 window
    # is too long for 4 sample sessions.
    assert code == 2
    assert json.loads(report)['preflight']['blockers'] == [
        {'issue': 'insufficient_common_sessions', 'have': 4, 'need': 25}]


def test_forward_hashes_need_exactly_the_pinned_stocks_and_are_always_restored():
    pinned = dict(prepare.ARCHIVE_SHA256)
    with pytest.raises(ValueError):
        with check_intraday_slippage.forward_archive_hashes({'2330': 'a' * 64}):
            pass
    with pytest.raises(ValueError):
        with check_intraday_slippage.forward_archive_hashes(dict.fromkeys(SYMBOLS, 'z' * 64)):
            pass
    with pytest.raises(RuntimeError):
        with check_intraday_slippage.forward_archive_hashes(dict.fromkeys(SYMBOLS, 'a' * 64)):
            assert prepare.ARCHIVE_SHA256['2330'] == 'a' * 64
            raise RuntimeError
    assert prepare.ARCHIVE_SHA256 == pinned


def manifest_files(root):
    return sorted((root / 'manifests').glob('*.jsonl'))


def rewrite(path, change):
    entries = [json.loads(line) for line in path.read_text().splitlines()]
    path.write_text(''.join(json.dumps(e) + '\n' for e in change(entries)))


def test_two_bars_entries_for_one_session_block(tmp_path, branch):
    def dup(entries):
        bars = next(e for e in entries if e['kind'] == 'bars')
        return entries + [dict(bars)]
    rewrite(manifest_files(branch)[0], dup)
    with pytest.raises(fi.ForwardDataError, match='two bars entries'):
        fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)


def test_manifest_named_after_another_time_or_without_timezone_blocks(tmp_path, branch):
    path = manifest_files(branch)[0]
    path.rename(path.with_name('20240401T000000+0800.jsonl'))
    with pytest.raises(fi.ForwardDataError, match='named after'):
        fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)
    path.with_name('20240401T000000+0800.jsonl').rename(path)
    rewrite(path, lambda es: [{**e, 'retrieved_at': e['retrieved_at'][:19]} for e in es])
    with pytest.raises(fi.ForwardDataError, match='timezone'):
        fi.build(branch, tmp_path / 'w2', '2024-04', '2024-04', SYMBOLS)


def test_a_session_file_holding_another_days_bars_blocks_even_with_a_matching_hash(tmp_path, branch):
    path = branch / 'bars' / '2330' / '2024-04-01.csv'
    data = path.read_bytes().replace(b'2024-04-01T', b'2024-04-05T')
    path.write_bytes(data)
    rewrite(manifest_files(branch)[0], lambda es: [
        {**e, 'sha256': hashlib.sha256(data).hexdigest()}
        if e['kind'] == 'bars' and (e['symbol'], e['date']) == ('2330', '2024-04-01') else e for e in es])
    with pytest.raises(fi.ForwardDataError, match='another day'):
        fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)


def test_governing_report_is_the_last_one_after_month_end_and_ties_block(tmp_path, branch):
    revised = json.loads(april_report('2330'))
    revised['title'] += ' revised'
    revised = json.dumps(revised, ensure_ascii=False).encode()
    fb.collect(branch, datetime(2024, 5, 9, 15, 30, tzinfo=TAIPEI), bars=lambda code: (b'x', []),
               twse=lambda c, m: revised if (c, m) == ('2330', '202404') else twse(c, m), pause=lambda s: None)
    record = fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)
    assert record['reports']['2330-2024-04'] == hashlib.sha256(revised).hexdigest()
    assert record['reports']['2002-2024-04'] == hashlib.sha256(april_report('2002')).hexdigest()

    def twice(entries):
        report = next(e for e in entries if e['kind'] == 'twse_report' and e['symbol'] == '2330'
                      and e['month'] == '202404')
        return entries + [{**report, 'sha256': hashlib.sha256(april_report('2330')).hexdigest(),
                           'path': f"originals/twse/2330/202404-{hashlib.sha256(april_report('2330')).hexdigest()[:12]}.json"}]
    rewrite(manifest_files(branch)[-1], twice)
    with pytest.raises(fi.ForwardDataError, match='same time'):
        fi.build(branch, tmp_path / 'w2', '2024-04', '2024-04', SYMBOLS)


def run_at(root, when, *, sessions=(), reports=()):
    """Append one collection run started at `when`: extra April sessions and April reports."""
    manifest, meta = [], {'source': 'yfinance', 'interval': '5m', 'retrieved_at': when.isoformat(),
                          'collector': 'test'}
    for code, day in sessions:
        fb.store_session(root, code, datetime(2024, 4, day).date(), bars_for(day), meta, manifest)
    for code, raw in reports:
        fb.store_twse(root, code, '202404', raw, {'retrieved_at': when.isoformat()}, manifest)
    path = root / 'manifests' / f"{when.strftime('%Y%m%dT%H%M%S%z')}.jsonl"
    path.write_text(''.join(json.dumps(e, sort_keys=True) + '\n' for e in manifest))


def test_entries_from_runs_started_at_or_after_the_cutoff_never_count(tmp_path, branch):
    revised = april_report('2330').replace('測試'.encode(), b'late')
    cutoff = datetime(2024, 5, 11, tzinfo=TAIPEI)
    run_at(branch, cutoff - timedelta(seconds=1), sessions=[('2303', 5)],
           reports=[('2002', revised.replace(b'2330', b'2002'))])
    run_at(branch, cutoff, sessions=[('2330', 5)], reports=[('2330', revised)])
    record = fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)
    assert record['cutoff'] == cutoff.isoformat()
    assert record['reports']['2330-2024-04'] == hashlib.sha256(april_report('2330')).hexdigest()
    assert record['reports']['2002-2024-04'] == hashlib.sha256(revised.replace(b'2330', b'2002')).hexdigest()
    assert record['archives']['2330']['sessions'] == 4      # 04-05 was stored at the cutoff.
    assert record['archives']['2303']['sessions'] == 5      # ...and one second before it.
    assert not fi.snapshot_final(record)
    run_at(branch, cutoff + timedelta(days=1), reports=[('2002', april_report('2002'))])
    assert fi.snapshot_final(fi.build(branch, tmp_path / 'w2', '2024-04', '2024-04', SYMBOLS))


def test_a_damaged_file_after_the_cutoff_still_blocks(tmp_path, branch):
    run_at(branch, datetime(2024, 5, 20, tzinfo=TAIPEI), sessions=[('2330', 5)])
    path = branch / 'bars' / '2330' / '2024-04-05.csv'
    path.write_bytes(path.read_bytes() + b'x')
    with pytest.raises(fi.ForwardDataError, match='does not match'):
        fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)


def test_registered_run_refuses_a_snapshot_without_a_run_after_the_cutoff(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fi, 'build', lambda *a, **k: {
        'cutoff': '2028-07-11T00:00:00+08:00', 'latest_retrieval': '2028-07-11T20:30:00+08:00',
        'archives': {}, 'missing_reports': []})
    assert runner.run(tmp_path, datetime(2028, 8, 1, tzinfo=TAIPEI)) == runner.REFUSED
    assert 'data_snapshot_not_final' in capsys.readouterr().out


def test_output_directory_must_be_empty(tmp_path, branch):
    (tmp_path / 'w').mkdir()
    (tmp_path / 'w' / 'stale.json').write_text('{}')
    with pytest.raises(fi.ForwardDataError, match='empty'):
        fi.build(branch, tmp_path / 'w', '2024-04', '2024-04', SYMBOLS)
