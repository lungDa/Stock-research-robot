"""Live orders stay inside their own path: research, shadow agents, UI and test code can never send.

Checked on the source (AST), so a new import or call fails here before it can run anywhere."""
import ast
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
ORDER_MODULES = {'app.providers.yuanta_spark_orders', 'app.trading.live_executor', 'app.trading.live_ledger'}
# Exactly the modules that may import the order modules above, and why.
ORDER_IMPORTERS = {
    'app/providers/yuanta_spark.py',   # validates inside the provider
    'app/trading/live_executor.py',    # the executor
    'app/trading/live_reconciliation.py',  # the executor's report reconciliation (moved from it)
    'app/trading/live_settlement.py',  # the executor's end-of-day settlement (moved from it)
    'app/api/trade.py',                # signs confirmed cards into the ledger
    'app/channels/commands.py',        # LINE 查單 / 取消
    'app/trading/live_release.py',     # owner's 釋放: reads ledger rows, writes its own document, sends nothing
    'app/db.py',                       # registers the ledger tables
    'jobs/spark_live.py',              # runs the executor
    'jobs/trade_wake.py',              # reads the ledger to decide when to wake
    'jobs/ledger_check.py',            # daily keyed ledger check (read only)
    'app/trading/live_performance.py', # read-only performance report (one verified snapshot)
    'jobs/spark_intraday.py',          # reads live-order symbols (no key) to fetch their 1-minute bars
}


def sources():
    for folder in ('app', 'jobs', 'scripts'):
        for path in sorted((ROOT / folder).rglob('*.py')):
            yield path.relative_to(ROOT).as_posix(), ast.parse(path.read_text(encoding='utf-8'), str(path))


def imported(tree, here):
    names = set()
    package = here[:-3].replace('/', '.').rsplit('.', 1)[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ''
            if node.level:
                parts = package.split('.')
                base = '.'.join(parts[:len(parts) - node.level + 1] + ([base] if base else []))
            names.add(base)
            names.update(f'{base}.{alias.name}' for alias in node.names)
    return names


def calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield node


def name_of(func):
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, 'id', '')


def test_only_listed_modules_import_order_code():
    found = {path for path, tree in sources() if imported(tree, path) & ORDER_MODULES}
    assert found == ORDER_IMPORTERS


def test_only_the_executor_places_orders():
    found = {path for path, tree in sources() for call in calls(tree) if name_of(call.func) == 'place_stock_order'}
    assert found == {'app/trading/live_executor.py'}


def test_only_the_live_job_opens_a_session_that_may_send():
    found = set()
    for path, tree in sources():
        for call in calls(tree):
            for keyword in call.keywords:
                if keyword.arg == 'allow_orders' and not (
                        isinstance(keyword.value, ast.Constant) and keyword.value.value is False):
                    found.add(path)
            if any(k.arg is None for k in call.keywords) and name_of(call.func) in ('SparkSession', 'session_factory'):
                found.add(path)  # **kwargs could carry allow_orders: only allowed where listed.
    assert found <= {'jobs/spark_live.py'}


def test_only_the_provider_calls_the_sdk_order_method():
    assert sdk_order_users(sources()) == {'app/providers/yuanta_spark.py'}


SDK_ORDER_NAMES = {'SendStockOrder', 'SendStockOrderSync', 'ORDER_METHOD'}


def sdk_order_users(items):
    """Files that name the SDK's order call: attribute, name, import, or an exact string (getattr)."""
    found = set()
    for path, tree in items:
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and node.value.strip() in SDK_ORDER_NAMES) \
                    or (isinstance(node, ast.Attribute) and node.attr in SDK_ORDER_NAMES) \
                    or (isinstance(node, ast.Name) and node.id in SDK_ORDER_NAMES) \
                    or (isinstance(node, ast.alias) and node.name.rsplit('.', 1)[-1] in SDK_ORDER_NAMES):
                found.add(path)
    return found


@pytest.mark.parametrize('code', ['trader.SendStockOrderSync(a, b, c)', 'getattr(trader, "SendStockOrderSync")(a)',
                                  'trader.SendStockOrder(a)', 'from app.providers.yuanta_spark import ORDER_METHOD'])
def test_the_sdk_order_check_catches_every_spelling(code):
    assert sdk_order_users([('app/agents/rogue.py', ast.parse(code))]) == {'app/agents/rogue.py'}


def test_the_import_check_catches_aliases_and_relative_imports():
    for code, here in (('import app.trading.live_ledger as l', 'app/agents/x.py'),
                       ('from app.trading import live_executor', 'app/ui/x.py'),
                       ('from ..trading import live_ledger', 'app/agents/x.py'),
                       ('from app.providers.yuanta_spark_orders import validate', 'app/day_trader/x.py')):
        assert imported(ast.parse(code), here) & ORDER_MODULES, code


def test_real_order_paths_never_use_default_limits():
    found = {path for path, tree in sources() for call in calls(tree)
             if isinstance(call.func, ast.Attribute) and call.func.attr == 'from_env'
             and isinstance(call.func.value, (ast.Name, ast.Attribute)) and name_of(call.func.value) == 'OrderLimits'}
    assert found == set()


def _jobs(text):
    """{job name: its text} from a workflow file (jobs are the 2-space keys under ``jobs:``)."""
    import re
    if '\njobs:\n' not in text:
        return {}
    body = text.split('\njobs:\n', 1)[1]
    parts = re.split(r'(?m)^  ([A-Za-z0-9_-]+):\s*$', body)
    return {parts[i]: parts[i + 1] for i in range(1, len(parts) - 1, 2)}


def _main_only(job):
    """True when the job's own ``if:`` (with any deeper-indented continuation lines) requires main."""
    import re
    found = re.search(r'(?m)^    if:.*(?:\n      .*)*', job)
    return bool(found) and "github.ref == 'refs/heads/main'" in found.group(0)


def test_order_secrets_stay_in_main_only_workflows_with_the_spark_environment():
    """Item 01 without a GitHub production environment (BOSS kept repo-level secrets, 2026-12-22):
    every job that reads an order secret must run only on main and inside YUANTA_SPARK, and the
    workflow must not start from a push or pull request."""
    import re
    order_secrets = re.compile(r'secrets\.(TRADE_SIGNING_KEY|YUANTA_SPARK_\w+)')
    holders = []
    folder = ROOT / '.github' / 'workflows'
    for path in sorted([*folder.glob('*.yml'), *folder.glob('*.yaml')]):
        text = path.read_text(encoding='utf-8')
        if not order_secrets.search(text):
            continue
        head = text.split('\njobs:\n', 1)[0]
        assert not re.search(r'(?m)^  (push|pull_request|pull_request_target):', head), path.name
        jobs = _jobs(text)
        assert order_secrets.search(''.join(jobs.values())), path.name   # Secrets only inside jobs.
        for name, job in jobs.items():
            if not order_secrets.search(job):
                continue
            holders.append(f'{path.name}:{name}')
            assert re.search(r'(?m)^    environment: YUANTA_SPARK\s*$', job), (path.name, name)
            needs = re.search(r'(?m)^    needs: ([A-Za-z0-9_-]+)\s*$', job)
            # A job that needs a main-only job never starts on another branch either.
            assert _main_only(job) or (needs and _main_only(jobs.get(needs.group(1), ''))), (path.name, name)
    assert {'spark-live.yml:watch', 'ledger-check.yml:check'} <= set(holders)
