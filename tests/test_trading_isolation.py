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
    'app/api/trade.py',                # signs confirmed cards into the ledger
    'app/channels/commands.py',        # LINE 查單 / 取消
    'app/db.py',                       # registers the ledger tables
    'jobs/spark_live.py',              # runs the executor
    'jobs/trade_wake.py',              # reads the ledger to decide when to wake
    'jobs/ledger_check.py',            # daily keyed ledger check (read only)
    'app/trading/live_performance.py', # read-only performance report (one verified snapshot)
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


def test_order_secrets_stay_in_main_only_workflows_with_the_spark_environment():
    """Item 01 without a GitHub production environment (BOSS kept repo-level secrets, 2026-12-22):
    any workflow that reads an order secret must run only on main and inside YUANTA_SPARK."""
    import re
    order_secrets = re.compile(r'secrets\.(TRADE_SIGNING_KEY|YUANTA_SPARK_\w+)')
    holders = []
    for path in sorted((ROOT / '.github' / 'workflows').glob('*.yml')):
        text = path.read_text(encoding='utf-8')
        if not order_secrets.search(text):
            continue
        holders.append(path.name)
        assert 'environment: YUANTA_SPARK' in text, path.name
        assert "github.ref == 'refs/heads/main'" in text, path.name
        assert 'pull_request' not in text and '\n  push:' not in text, path.name
    assert {'spark-live.yml', 'ledger-check.yml'} <= set(holders)
