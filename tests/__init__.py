"""Auto-refine test suite.

Importing this package puts `core/scripts` on `sys.path`, so every test module can
import `_autorefine` directly. Run the suite with:

    python3 -m unittest discover -s tests -t .
"""

from __future__ import annotations

import os
import sys

_SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
