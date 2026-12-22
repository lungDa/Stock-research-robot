"""Names the executor and its mixins share, with no imports of order code (no cycles).

Halt moved here from live_executor.py unchanged; live_executor re-exports it, so
``live_executor.Halt is live_common.Halt`` and every ``except Halt`` keeps catching it.
"""


class Halt(Exception):
    """This executor must stop sending (lease lost)."""
