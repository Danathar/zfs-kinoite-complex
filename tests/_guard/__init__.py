"""
Script: tests/_guard/__init__.py
What: Installs the process guard in tests/process_guard.py when `python3 -m unittest discover -s tests` runs the suite.
Doing: Loads tests/process_guard.py by path under the name `tests.process_guard` and calls its `install()`, the same install tests/conftest.py makes for pytest.
Why: unittest has no conftest. `unittest discover` imports the packages under its start directory in sorted order, and `_guard` sorts before every other entry (`__pycache__` has no `__init__.py` and is skipped), so this runs before the first test module is imported. It also works under `-I`, where `tests` is not importable by name.
Goal: Make the guard active under the no-install command CONTRIBUTING documents, not only under pytest.

tests/test_process_guard_probe.py runs `python3 -I -m unittest discover -s tests` against itself and fails if
this package was not imported before the probe module was.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

NAME = "tests.process_guard"
PATH = Path(__file__).resolve().parent.parent / "process_guard.py"


def _load():
    module = sys.modules.get(NAME)
    if module is None:
        spec = importlib.util.spec_from_file_location(NAME, PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[NAME] = module
        spec.loader.exec_module(module)
    return module


_load().install()
