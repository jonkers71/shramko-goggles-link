"""The share-tile warning Dismiss in gui/ui/shell.html (gl-wp3-fix1, T5): a new warning must show after a Dismiss with
no empty state in between, and a failed Dismiss must leave the card.

The window's own render lines and its own Dismiss click handler are run under Node (tests/rx_tile_dismiss_test.js) with
a mock DOM and a mock `receive` API; the shell's JS is the thing under test, not a re-implementation. Skipped when Node
is not installed. No browser, no goggles, no network.
"""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / 'gui' / 'ui' / 'shell.html'
TEST = Path(__file__).resolve().parent / 'rx_tile_dismiss_test.js'

def _node():
    found = shutil.which('node')
    if found:
        return found
    pytest.skip('node is not available')


def test_a_new_warning_shows_after_dismiss_and_a_failed_dismiss_keeps_the_card():
    node = _node()
    r = subprocess.run([node, str(TEST), str(SHELL)], capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert r.returncode == 0, (r.stdout, r.stderr)
