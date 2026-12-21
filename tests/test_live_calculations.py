"""The executor's pure helpers moved to live_calculations unchanged (split step 1)."""
import ast
from pathlib import Path

from app.trading import live_calculations as lc, live_executor as lx, live_performance as lp

MOVED = ('_dec', '_int', '_yuanta_date', '_trade_day', 'MARKETS', 'basket_matches', 'basket_shape', 'market_ok',
         'money', 'position', 'NOT_SENT_CODES', 'reached_broker', 'position_problem', 'buy_stop', 'buy_rule',
         'buy_left')


def test_old_import_paths_are_the_same_objects():
    for name in MOVED:
        assert getattr(lx, name) is getattr(lc, name), name
    assert lp._dec is lc._dec  # One number parser for the ledger readers.


def test_helpers_module_does_no_io():
    tree = ast.parse(Path(lc.__file__).read_text(encoding='utf-8'))
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= {'__future__', 'datetime', 'decimal', 'app.trading.order_intents', 'app.services.freshness'}
