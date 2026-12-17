"""Pytest setup for the WZ research tests: import paths and strict mode.

The research tools are scripts, not a package: ``tools/`` and ``harness/`` go
on ``sys.path`` the way they do when a script runs, and the repository root
for the app modules they use (``shared``, ``eval``).
"""

import sys
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB.parents[1]))
sys.path.insert(0, str(LAB / "harness"))
sys.path.insert(0, str(LAB / "tools"))

# The app suite's hooks: with LCP_TEST_STRICT=1 (CI) every skip fails.
# Importing them here registers them for this folder too.
from test.conftest import (  # noqa: E402, F401 - re-exported so pytest registers the hooks here
    pytest_make_collect_report,
    pytest_runtest_makereport,
)
