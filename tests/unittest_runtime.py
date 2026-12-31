"""Apply the test interpreter requirement when unittest runs without pytest.

Code version: v1.0.0-codex.0
"""

import sys
import unittest


__all__ = ["unittest"]

if sys.version_info[:2] != (3, 14):
    raise RuntimeError("The agenticContext test suite requires Python 3.14.")
