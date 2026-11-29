"""
Script: tests/test_process_guard_probe.py
What: Four checks that the process guard from tests/process_guard.py is active in whatever process runs them.
Doing: Reads, when this module is imported, whether the guard was already installed; then asserts the guard is installed, that its stubs head PATH, and that a real container tool is refused before it runs. The two checks that start a process fail before the start when the guard is absent, and run with a harmless argument in an empty temporary directory.
Why: How the suite is started decides which file installs the guard (conftest.py under pytest, tests/_guard/__init__.py under `unittest discover`), and a runner that skipped its file would leave every other test unguarded with nothing failing.
Goal: Give tests/test_process_guard.py something to run under `python3 -I -m unittest discover` and see pass, so "the guard is active under the no-install runner" is a result and not a claim. It runs under pytest too, where it is the same four checks.

It imports nothing from `tests`, because under `-I` that package is not importable.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

# Read now, at import, not inside a test: what matters is that the guard was there before the
# first test module was imported, and a test that ran later could not tell.
GUARD_AT_IMPORT = sys.modules.get("tests.process_guard")


class ProbeTests(unittest.TestCase):
    def require_guard(self) -> str:
        """Fail before a process starts unless the guard was installed before this module loaded.

        Under `python3 -m unittest tests.test_process_guard_probe`, or pytest with conftest.py
        skipped, nothing installs the guard, and `podman` on the inherited PATH is the real one.
        Each check that starts a process calls this first, and then works in an empty directory
        so that a tool which did start finds no Containerfile to act on.
        """
        if GUARD_AT_IMPORT is None or not GUARD_AT_IMPORT.is_installed():
            self.fail("tests.process_guard was not installed first; refusing to start a process")
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        return empty.name

    def test_the_guard_was_installed_before_this_module_was_imported(self) -> None:
        self.assertIsNotNone(GUARD_AT_IMPORT, "tests.process_guard was not loaded first")
        self.assertTrue(GUARD_AT_IMPORT.is_installed())

    def test_the_guard_stubs_head_the_path(self) -> None:
        self.require_guard()
        stubs = GUARD_AT_IMPORT.process_stub_dir()
        self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], stubs)
        self.assertTrue(os.path.isfile(os.path.join(stubs, "buildah")))

    def test_a_container_tool_with_no_stub_on_its_path_is_refused(self) -> None:
        empty = self.require_guard()
        nowhere = {"PATH": os.path.join(tempfile.gettempdir(), "no-such-directory")}
        with self.assertRaises(GUARD_AT_IMPORT.ProcessRefused):
            subprocess.run(["buildah", "--version"], env=nowhere, cwd=empty, check=False)

    def test_a_container_tool_found_by_name_runs_its_refusing_stub(self) -> None:
        empty = self.require_guard()
        result = subprocess.run(
            ["podman", "--version"],
            cwd=empty,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, GUARD_AT_IMPORT.UNEXPECTED_EXIT)
        self.assertEqual(result.stderr, "unexpected podman\n")


if __name__ == "__main__":
    unittest.main()
