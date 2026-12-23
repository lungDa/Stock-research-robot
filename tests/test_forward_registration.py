"""The Day Trader v2 forward validation froze its collector, adapter, runner and dependency
versions on 2026-12-23 (docs/DAY_TRADER_INTEGRATION.md). Changing any of them breaks the
registration, so this test fails until the change is recorded there under the stated rules."""
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_frozen_forward_validation_files_are_unchanged():
    doc = (ROOT / 'docs' / 'DAY_TRADER_INTEGRATION.md').read_text(encoding='utf-8')
    pinned = dict(re.findall(r'^\s*\| `([^`]+)` \| `([0-9a-f]{64})` \|$', doc, re.M))
    assert set(pinned) == {'scripts/collect_forward_bars.py', 'scripts/forward_evidence_inputs.py',
                           'scripts/report_forward_evidence.py', 'requirements-forward.txt'}
    for path, digest in pinned.items():
        assert hashlib.sha256((ROOT / path).read_bytes()).hexdigest() == digest, path
