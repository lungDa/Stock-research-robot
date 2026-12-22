"""Exact-main gate as the first step of every job that receives secrets.

GitHub's expression compare ignores case, so `github.ref == 'refs/heads/main'` also passes a
branch named Main, and job-level secrets reach checkout/pip before any Python guard. A failed
first step skips the rest, except steps whose own condition overrides success()."""
import pathlib
import re
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / '.github/workflows').glob('*.yml'))
TRADING = {'spark-live.yml', 'spark-intraday.yml', 'spark-probe.yml', 'trade-wake.yml', 'ledger-check.yml',
           'ranking-wake.yml'}


def secret_jobs():
    """Jobs with secrets, plus every job of a trading workflow (they also dispatch main runs)."""
    for path in WORKFLOWS:
        for name, job in yaml.safe_load(path.read_text(encoding='utf-8'))['jobs'].items():
            if (path.name in TRADING
                    or set(re.findall(r'secrets\.([A-Z_]+)', yaml.safe_dump(job))) - {'GITHUB_TOKEN'}):
                yield path.name, name, job


def gate_script(kind):
    for path, _, job in secret_jobs():
        if (path in TRADING) == (kind == 'strict'):
            return job['steps'][0]['run']


def test_every_secret_job_starts_with_the_gate():
    seen = 0
    for path, name, job in secret_jobs():
        seen += 1
        gate = job['steps'][0]
        assert gate.get('id') == 'ref_gate' and gate.get('shell') == 'bash', (path, name)
        assert 'if' not in gate and 'continue-on-error' not in gate and 'uses' not in gate, (path, name)
        assert gate['run'] == gate_script('strict' if path in TRADING else 'variant'), (path, name)
        for step in job['steps'][1:]:
            cond = str(step.get('if', ''))
            if re.search(r'always\(\)|failure\(\)|cancelled\(\)', cond):
                assert "steps.ref_gate.outcome == 'success'" in cond, (path, name, step.get('name'))
    assert seen >= 25


REFS = ['refs/heads/main', 'refs/heads/Main', 'refs/heads/MAIN', 'refs/heads/maiN', 'refs/heads/topic',
        'refs/tags/main', 'refs/heads/main2', '']


@pytest.mark.parametrize('ref', REFS)
def test_gate_scripts(ref):
    def passes(script):
        return subprocess.run(['bash', '-c', script], env={'GITHUB_REF': ref, 'PATH': '/usr/bin:/bin'},
                              capture_output=True).returncode == 0
    assert passes(gate_script('strict')) == (ref == 'refs/heads/main')
    variant = ref.lower() == 'refs/heads/main' and ref != 'refs/heads/main'
    assert passes(gate_script('variant')) == (not variant)
