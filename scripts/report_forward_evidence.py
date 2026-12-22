"""Run the registered v2 forward validation once (docs/DAY_TRADER_INTEGRATION.md).

Builds the inputs from the data branch (scripts/forward_evidence_inputs.py), imports the
governing TWSE reports with the existing importer, then calls the unchanged evidence report with
the registered v2 settings. Nothing here may be changed after 2027-01-01.

The cohort cannot be evaluated before its cutoff, 2028-07-11 00:00 Taipei (no interim looks; the
June reports are still being collected until then). Only manifest entries from collection runs
that started before the cutoff count, and the data checkout must already hold a run that started
at least one day after the cutoff (so every counted run has been pushed); any run after that gives
the same result. Keep the collection workflow running until then. --pipeline-check MONTH... tests the
pipeline on collected months BEFORE the cohort only.
Exit codes are those of scripts/report_cross_symbol_evidence.py, plus 5 = refused.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

FIRST_MONTH, LAST_MONTH = '2027-01', '2028-06'
SYMBOLS = ['2002', '2303', '2330']
REFUSED = 5


def data_commit(data_dir):
    """The data branch commit evaluated, when the directory is its checkout."""
    try:
        return subprocess.run(['git', '-C', str(data_dir), 'rev-parse', 'HEAD'], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def run(data_dir, now, pipeline_months=None, out=None):
    from scripts import check_intraday_slippage, forward_evidence_inputs as inputs
    from scripts import prepare_twse_replay_inputs as prepare
    from scripts import report_cross_symbol_evidence as gate
    out = out or sys.stdout
    if pipeline_months:
        if any(m >= FIRST_MONTH for m in pipeline_months):
            print(json.dumps({'status': 'refused', 'reason': 'pipeline_check_inside_cohort'}), file=out)
            return REFUSED
        first, last = min(pipeline_months), max(pipeline_months)
    else:
        if now < inputs.cutoff_for(LAST_MONTH):
            print(json.dumps({'status': 'refused', 'reason': 'before_registered_cutoff'}), file=out)
            return REFUSED
        first, last = FIRST_MONTH, LAST_MONTH
    months = inputs.months_between(first, last)
    with TemporaryDirectory(prefix='forward-evidence-') as work:
        work = Path(work) / 'inputs'
        record = inputs.build(data_dir, work, first, last, SYMBOLS)
        if not pipeline_months and not inputs.snapshot_final(record):
            print(json.dumps({'status': 'refused', 'reason': 'data_snapshot_not_final',
                              'latest_retrieval': record['latest_retrieval']}), file=out)
            return REFUSED
        batch = work / 'originals' / 'batch.json'
        if batch.exists():
            prepare.import_batch(batch, work)
        args = [str(work), '--symbols', *SYMBOLS, '--months', *months, '--peer-rule', 'pooled']
        if batch.exists():
            args += ['--raw-manifest', str(batch)]
        print(json.dumps({'stage': 'forward_inputs', 'pipeline_check': bool(pipeline_months),
                          'data_commit': data_commit(data_dir), 'cutoff': record['cutoff'],
                          'latest_retrieval': record['latest_retrieval'],
                          'sessions': {c: v['sessions'] for c, v in record['archives'].items()},
                          'missing_reports': record['missing_reports']}, sort_keys=True), file=out)
        out.flush()
        with check_intraday_slippage.forward_archive_hashes(
                {code: v['sha256'] for code, v in record['archives'].items()}):
            return gate.main(args)


def main(argv=None):  # pragma: no cover - entry point
    from app.services.freshness import local_now
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data_dir')
    parser.add_argument('--pipeline-check', nargs='+', metavar='YYYY-MM')
    args = parser.parse_args(argv)
    return run(args.data_dir, local_now(), args.pipeline_check)


if __name__ == '__main__':  # pragma: no cover
    raise SystemExit(main())
