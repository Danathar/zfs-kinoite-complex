"""
Script: tests/conftest.py
What: Installs the process guard in tests/process_guard.py before pytest imports any test module.
Doing: Loads tests/process_guard.py by path under the name `tests.process_guard` and calls its `install()`, which puts refusing stubs for every container and network tool first on PATH and adds an audit hook that refuses any process start the launcher did not make.
Why: pytest is how CI runs the suite, and how tests/run_tests.py runs it. A conftest.py is imported before the test modules it sits beside, so the hook is in place when the first one is.
Goal: Make "no test can start a real container, signing or network tool" true of the whole pytest process, whatever a test looks like.

It loads the module by path, not by `from tests import process_guard`, so that this file, tests/_guard/__init__.py
(the same install for `python3 -m unittest discover -s tests`) and tests/bash_launcher.py all share one module
object, one hook and one set of stub directories.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

NAME = "tests.process_guard"
PATH = Path(__file__).resolve().parent / "process_guard.py"


def _load():
    module = sys.modules.get(NAME)
    if module is None:
        spec = importlib.util.spec_from_file_location(NAME, PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[NAME] = module
        spec.loader.exec_module(module)
    return module


_load().install()
