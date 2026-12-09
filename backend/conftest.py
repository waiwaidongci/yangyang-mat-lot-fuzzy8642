"""Pytest configuration: make the ``src`` package importable when running
tests from the backend directory (``pytest`` or ``python -m pytest``)."""
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))
