"""Item 01 (2026-12-22): branch runs of non-trading workflows get no production database
unless allow_production_db is ticked, and never the LINE token (repo-level secrets stay;
BOSS chose no GitHub production environment). This is a guard against mistakes, not a
security boundary: anyone who can push a workflow can edit these lines."""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted([*(ROOT / '.github' / 'workflows').glob('*.yml'), *(ROOT / '.github' / 'workflows').glob('*.yaml')])
TRADING = {'spark-live.yml', 'spark-intraday.yml', 'spark-probe.yml', 'trade-wake.yml', 'ledger-check.yml',
           'ranking-wake.yml'}
MAIN = "github.ref == 'refs/heads/main'"
DB_LINE = re.compile(r'(?m)^( +)DATABASE_URL: (.*secrets\.DATABASE_URL.*)$')


def test_line_token_only_on_main():
    for path in WORKFLOWS:
        for value in re.findall(r'LINE_CHANNEL_ACCESS_TOKEN: (.*)', path.read_text(encoding='utf-8')):
            assert value == f"${{{{ {MAIN} && secrets.LINE_CHANNEL_ACCESS_TOKEN || '' }}}}", path.name


def test_production_database_only_on_main_or_when_asked():
    seen = 0
    for path in WORKFLOWS:
        text = path.read_text(encoding='utf-8')
        for indent, value in DB_LINE.findall(text):
            seen += 1
            if path.name in TRADING:
                assert value == f"${{{{ {MAIN} && secrets.DATABASE_URL || '' }}}}", path.name
            else:
                assert value == (f"${{{{ ({MAIN} || inputs.allow_production_db == true) "
                                 "&& secrets.DATABASE_URL || '' }}"), path.name
            # Right below it, so app.db refuses to fall back to SQLite when the secret is withheld.
            assert f"{indent}DATABASE_URL: {value}\n{indent}PRODUCTION_DB_REQUIRED: 'true'" in text, path.name
            allow = f"{indent}PRODUCTION_DB_REQUIRED: 'true'\n{indent}ALLOW_PRODUCTION_DB: "
            assert (allow in text) == (path.name not in TRADING), path.name   # Exact-ref check in app.config.
        assert 'secrets.DATABASE_URL' not in DB_LINE.sub('', text), path.name   # No other way in.
        has_input = 'allow_production_db:' in text
        assert has_input == (path.name not in TRADING and bool(DB_LINE.search(text))
                             and 'workflow_dispatch:' in text), path.name
        if has_input:
            block = text.split('allow_production_db:', 1)[1].split('\n      ', 4)
            assert 'default: false' in '\n'.join(block[:4]), path.name
    assert seen >= 20


def test_withheld_database_fails_instead_of_using_sqlite():
    env = {'PATH': '', 'PRODUCTION_DB_REQUIRED': 'true', 'DATABASE_URL': 'sqlite:///:memory:'}
    run = subprocess.run([sys.executable, '-c', 'import app.db'], cwd=ROOT, env=env, capture_output=True, text=True)
    assert run.returncode != 0 and 'production database not provided to this run' in run.stderr
    env['PRODUCTION_DB_REQUIRED'] = ''
    assert subprocess.run([sys.executable, '-c', 'import app.db'], cwd=ROOT, env=env).returncode == 0


def test_config_drops_secrets_unless_the_ref_is_exactly_main():
    """GitHub expression compares ignore case: a branch named Main passes the workflow check."""
    from app.config import main_only_secrets
    base = {'GITHUB_ACTIONS': 'true', 'PRODUCTION_DB_REQUIRED': 'true',
            'DATABASE_URL': 'postgresql://x', 'LINE_CHANNEL_ACCESS_TOKEN': 't'}
    main = {**base, 'GITHUB_REF': 'refs/heads/main'}
    main_only_secrets(main)
    assert main['DATABASE_URL'] and main['LINE_CHANNEL_ACCESS_TOKEN']
    upper = {**base, 'GITHUB_REF': 'refs/heads/Main'}
    main_only_secrets(upper)
    assert 'DATABASE_URL' not in upper and 'LINE_CHANNEL_ACCESS_TOKEN' not in upper
    asked = {**base, 'GITHUB_REF': 'refs/heads/topic', 'ALLOW_PRODUCTION_DB': 'true'}
    main_only_secrets(asked)
    assert asked['DATABASE_URL'] and 'LINE_CHANNEL_ACCESS_TOKEN' not in asked
    menu = {'GITHUB_ACTIONS': 'true', 'MAIN_ONLY_SECRETS': 'true', 'GITHUB_REF': 'refs/heads/MAIN',
            'LINE_CHANNEL_ACCESS_TOKEN': 't'}
    main_only_secrets(menu)
    assert 'LINE_CHANNEL_ACCESS_TOKEN' not in menu
    unguarded = {'GITHUB_ACTIONS': 'true', 'GITHUB_REF': 'refs/pull/1/merge', 'DATABASE_URL': 'postgresql://ci'}
    main_only_secrets(unguarded)   # The test workflow's own local Postgres is left alone.
    assert unguarded['DATABASE_URL']
    assert "MAIN_ONLY_SECRETS: 'true'" in (ROOT / '.github/workflows/line-menu.yml').read_text(encoding='utf-8')


def test_direct_database_url_readers_apply_the_exact_ref_check():
    """Code that reads DATABASE_URL itself (not through app.config) must drop it off main too."""
    readers = set()
    for folder in ('app', 'jobs', 'scripts'):
        for path in (ROOT / folder).rglob('*.py'):
            text = path.read_text(encoding='utf-8')
            if re.search(r"(getenv|environ\.get)\(\s*['\"]DATABASE_URL|environ\[\s*['\"]DATABASE_URL['\"]\s*\](?!\s*=)", text) and path.name != 'config.py':
                assert 'main_only_secrets()' in text, path
                readers.add(path.name)
    assert readers == {'diagnose_tw_cooldowns.py'}


def test_branch_run_with_allow_production_db_gets_a_read_only_session():
    from app.db import postgres_connect_args
    base = {'GITHUB_ACTIONS': 'true', 'ALLOW_PRODUCTION_DB': 'true'}
    assert postgres_connect_args({**base, 'GITHUB_REF': 'refs/heads/claude/x'})['options'] == \
        '-c default_transaction_read_only=on'
    assert postgres_connect_args({**base, 'GITHUB_REF': 'refs/heads/Main'})['options'].endswith('read_only=on')
    assert 'options' not in postgres_connect_args({**base, 'GITHUB_REF': 'refs/heads/main'})
    assert 'options' not in postgres_connect_args({'GITHUB_ACTIONS': 'true', 'GITHUB_REF': 'refs/heads/main'})
    assert 'options' not in postgres_connect_args({})  # Render and local runs.
