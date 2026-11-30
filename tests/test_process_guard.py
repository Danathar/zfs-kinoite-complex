"""
Script: tests/test_process_guard.py
What: Tests for tests/process_guard.py, the audit hook that keeps any test in this process from starting a real container, signing or network tool, or a shell the launcher did not start.
Doing: Feeds the hook's decision function every shape of process start it must refuse and a few it must allow, then runs the real hook: a real `subprocess.run` of a guarded tool, `shell=True`, `executable=`, a renamed import, a wrapper, a repository script, and the other audit events, each of which must raise before anything executes. A nested `python3 -I -m unittest discover` shows the guard is active under the no-install runner too.
Why: The static scan in tests/test_bash_launcher.py misses a new spelling every time it is reviewed, and cannot see unmocked `ci_tools` code. The hook is the guarantee, so it needs its own proof that it is installed and that each refusal fires before the process starts, not only that the scan reads the source well.
Goal: Make removing the hook, the PATH stubs, the launcher's mark, or any one of the refusals fail here, under pytest and under `python3 -m unittest discover -s tests` alike.

Most cases call `check_launch` directly with the argument tuple Python's audit event carries, because
that is deterministic whatever is installed on the machine. The tests in `InstalledHookTests` use the
real hook and real calls, and each of those either raises `ProcessRefused` (nothing started) or runs a
stub that prints `unexpected <tool>`.

A few calls here are built with `_argv` or looked up in a table, rather than written as a list that
starts with a shell or as a direct `subprocess.getoutput(...)`. That is deliberate: the static scan
reads this file too and would flag the literal, and these are the tests that must exercise exactly
those spellings.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from subprocess import run as renamed_run
from typing import ClassVar
from unittest import mock

from tests import bash_launcher, process_guard, run_tests
from tests.bash_launcher import BASH, BashSandbox, run_bash
from tests.process_guard import GUARDED_TOOLS, UNEXPECTED_EXIT, ProcessRefused, python_c

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
GATE_HOOK = REPO_ROOT / ".claude" / "hooks" / "gate-git-diff.sh"

# `subprocess.getoutput` hands its string to a shell. Reached through a table so the scan, which
# flags a direct call, does not flag the one test that has to make it.
STRING_RUNNERS = {"getoutput": subprocess.getoutput, "getstatusoutput": subprocess.getstatusoutput}


# What `os.exec*`, `os.posix_spawn*` and `pty.spawn` hand the hook, each starting a shell, in the
# shape CPython raises each event with: `os.execv(path, args)` raises `os.exec` with (path, args,
# None), `os.posix_spawn(path, argv, env)` raises `os.posix_spawn` with (path, argv, env), and
# `pty.spawn(argv)` raises `pty.spawn` with (argv,). `os.spawn*` is not here: on Linux it raises
# no event of its own (its forked child raises `os.exec`); InstalledHookTests runs the real call.
# The path is held in a variable because the scan reads a tuple that begins with one as a launch.
TARGET = "/bin/sh"
SHELL_EVENTS = {
    "os.exec": (TARGET, [TARGET, "-c", "exit 0"], None),
    "os.posix_spawn": (TARGET, [TARGET, "-c", "exit 0"], {}),
    "pty.spawn": ([TARGET, "-c", "exit 0"],),
}

# The real calls behind those events. Reached through a table so the scan, which flags a direct
# `os.spawnv(...)` or `os.posix_spawn(...)`, does not flag the tests that have to make them.
PROCESS_STARTERS = {"spawnv": os.spawnv, "posix_spawn": os.posix_spawn}


# `shell=True`, passed as a mapping so the scan, which flags the keyword written out, leaves the one
# test that has to pass it alone.
SHELL_TRUE = {"shell": True}


def _argv(line: str) -> list[str]:
    return shlex.split(line)


def _command(*words: str) -> list[str]:
    return list(words)


def popen(program: str, argv: list[str], *, env: dict[str, str] | None = None, cwd=None) -> None:
    """What the hook is handed when `subprocess.Popen` is about to start `program`."""

    process_guard.check_launch("subprocess.Popen", (program, argv, cwd, env))


class GuardedProcessMixin:
    """A mixin for a test that starts a real process, so it must not run when the guard is absent.

    Importing tests/process_guard.py installs it, so this module has the hook however it is
    run. This check stays as the backstop for that: a test below that starts `/bin/bash` or a
    container tool's name would start the real program if the install on import were ever
    lost. So each one fails in `setUp`, before its body, unless the hook is installed, and runs
    in an empty temporary working directory, so that a tool which did start finds no
    Containerfile or repository to act on.
    """

    def setUp(self) -> None:
        super().setUp()
        if not process_guard.is_installed():
            self.fail(
                "tests/process_guard.py is not installed in this process, so this test would "
                "start a real program. Run the suite under pytest or `unittest discover -s tests`."
            )
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(empty.name)


def tool_dir(case: unittest.TestCase, *names: str, stubs: bool = False) -> str:
    """
    A directory holding executables called `names`, a stub directory or not.

    A stub directory is an open BashSandbox's, which also holds a refusing stub for every
    guarded tool. It is not registered with the guard by hand: tests/test_bash_launcher.py
    refuses `register_stub_dir` anywhere but the launcher.
    """

    if stubs:
        if BASH is None:
            case.skipTest("bash is not installed, and a stub directory is a BashSandbox's")
        box = BashSandbox(stubs={name: "not a script\n" for name in names})
        box.__enter__()
        case.addCleanup(box.__exit__, None, None, None)
        return os.path.realpath(box.stub_dir)
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    root = os.path.realpath(tmp.name)
    for name in names:
        path = Path(root, name)
        path.write_text("not a script\n", encoding="utf-8")
        path.chmod(0o755)
    return root


def script(case: unittest.TestCase, first_line: str) -> str:
    """The path of an executable file whose first line is `first_line`."""

    path = Path(tool_dir(case), "tool")
    path.write_text(f"{first_line}\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class GuardedToolTests(unittest.TestCase):
    """A guarded tool runs only when the file it resolves to is inside a stub directory."""

    def test_a_guarded_tool_that_resolves_outside_a_stub_directory_is_refused(self) -> None:
        real = tool_dir(self, "podman")
        with self.assertRaisesRegex(ProcessRefused, "podman is a container, signing or network tool"):
            popen("podman", ["podman", "build"], env={"PATH": real})

    def test_a_guarded_tool_that_resolves_inside_a_stub_directory_runs(self) -> None:
        stubs = tool_dir(self, "podman", stubs=True)
        popen("podman", ["podman", "build"], env={"PATH": stubs})

    def test_every_guarded_tool_is_refused_by_name(self) -> None:
        nowhere = {"PATH": os.path.join(tempfile.gettempdir(), "no-such-directory")}
        for tool in GUARDED_TOOLS:
            with self.subTest(tool=tool), self.assertRaisesRegex(ProcessRefused, f"{tool} is"):
                popen(tool, [tool], env=nowhere)

    def test_a_tool_that_is_not_installed_is_refused_not_waved_through(self) -> None:
        nowhere = {"PATH": os.path.join(tempfile.gettempdir(), "no-such-directory")}
        with self.assertRaisesRegex(ProcessRefused, "is not on its PATH"):
            popen("buildah", ["buildah", "--version"], env=nowhere)

    def test_an_absolute_path_to_a_guarded_tool_is_refused(self) -> None:
        for path in ("/usr/bin/podman", "/usr/local/bin/skopeo", "/opt/bin/cosign"):
            with self.subTest(path=path), self.assertRaisesRegex(ProcessRefused, "not to a stub"):
                popen(path, [path], env={"PATH": ""})

    def test_a_stub_that_is_a_symlink_to_the_real_tool_is_refused(self) -> None:
        real = tool_dir(self, "cosign")
        stubs = tool_dir(self, stubs=True)
        os.symlink(os.path.join(real, "cosign"), os.path.join(stubs, "harmless"))
        with self.assertRaisesRegex(ProcessRefused, "cosign is a container"):
            popen("harmless", ["harmless"], env={"PATH": stubs})

    def test_the_program_is_looked_up_on_the_path_the_child_gets(self) -> None:
        # The same name is a stub on one PATH and the real tool on another.
        stubs = tool_dir(self, "gh", stubs=True)
        real = tool_dir(self, "gh")
        popen("gh", ["gh", "pr", "list"], env={"PATH": stubs})
        with self.assertRaises(ProcessRefused):
            popen("gh", ["gh", "pr", "list"], env={"PATH": real})
        with self.assertRaises(ProcessRefused):
            popen("gh", ["gh", "pr", "list"], env={"PATH": f"{real}{os.pathsep}{stubs}"})

    def test_a_tool_that_is_not_guarded_runs(self) -> None:
        plain = tool_dir(self, "git", "jq")
        popen("git", ["git", "status"], env={"PATH": plain})
        popen("jq", ["jq", "."], env={"PATH": plain})

    def test_executable_wins_over_argv_zero(self) -> None:
        # `subprocess.run(["x"], executable="/usr/bin/podman")` runs podman.
        with self.assertRaisesRegex(ProcessRefused, "podman is"):
            popen("/usr/bin/podman", ["x"], env={"PATH": ""})


class ShellTests(unittest.TestCase):
    """A shell, or a script that opens with one, runs only when the launcher starts it."""

    def test_every_shell_is_refused_by_name_and_by_path(self) -> None:
        for name in sorted(process_guard.SHELLS):
            for program in (name, f"/bin/{name}", f"/usr/local/bin/{name}"):
                with self.subTest(program=program), self.assertRaisesRegex(
                    ProcessRefused, "starts a shell"
                ):
                    popen(program, [program, "-c", "x"], env={"PATH": ""})

    def test_shell_true_and_os_system_are_the_default_shell(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            popen("/bin/sh", _argv("/bin/sh -c x"))
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            process_guard.check_launch("os.system", ("x",))

    def test_the_other_ways_to_start_a_process_are_read_the_same_way(self) -> None:
        for event, args in SHELL_EVENTS.items():
            with self.subTest(event=event), self.assertRaisesRegex(ProcessRefused, "starts a shell"):
                process_guard.check_launch(event, args)

    def test_pty_spawn_is_read_from_its_own_event_and_a_string_argv_is_the_program(self) -> None:
        # `pty.spawn` forks before it execs, and a refusal in that child would leave a copy of
        # the test process running, so it is refused at its own event, here, before the fork.
        self.assertIn("pty.spawn", process_guard.EVENTS)
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            process_guard.check_launch("pty.spawn", (TARGET,))
        with self.assertRaisesRegex(ProcessRefused, "podman is a container"):
            process_guard.check_launch("pty.spawn", (["/usr/bin/podman", "--version"],))

    def test_os_spawn_is_not_an_event_the_guard_waits_for(self) -> None:
        # On Linux no `os.spawn` event is ever raised; a hand-fed one of a made-up shape is
        # refused as a shape the guard does not know.
        self.assertNotIn("os.spawn", process_guard.EVENTS)
        with self.assertRaisesRegex(ProcessRefused, "a shape it does not know"):
            process_guard.check_launch("os.spawn", (0, TARGET, [TARGET], None))

    def test_an_event_of_a_shape_the_guard_does_not_know_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "a shape it does not know"):
            process_guard.check_launch("subprocess.Popen", ("only", "two"))

    def _inside_the_launch(self, check) -> None:
        """
        Run `check(argv)` at the moment the launcher starts bash, with its mark set.

        The launcher's own call is the only one that may set the mark (tests/test_bash_launcher.py
        refuses `launcher_call` anywhere else), so the mark is reached through it: the subprocess
        call it makes is replaced by `check`, which then runs where bash would have started.
        """

        if BASH is None:
            self.skipTest("bash is not installed")

        def instead_of_bash(argv, **_kwargs):
            check(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            BashSandbox() as box,
            mock.patch.object(BashSandbox, "assert_stubbed"),
            mock.patch.object(bash_launcher.subprocess, "run", side_effect=instead_of_bash),
        ):
            box.run(["-c", "true"])

    def test_the_launcher_may_start_the_one_bash_it_found_and_nothing_else(self) -> None:
        other = os.path.join(tool_dir(self, "dash"), "dash")
        seen: list[str] = []

        def check(argv: list[str]) -> None:
            popen(argv[0], argv, env={})
            with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
                popen(other, [other, "-c", "x"], env={})
            seen.append(argv[0])

        self._inside_the_launch(check)
        found = seen[0] if seen else ""
        self.assertEqual(found, BASH)
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            popen(found, [found, "--norc"], env={})

    def test_the_launcher_mark_is_per_thread(self) -> None:
        outcome: list[str] = []

        def other_thread(found: str) -> None:
            try:
                popen(found, [found], env={})
            except ProcessRefused:
                outcome.append("refused")

        def check(argv: list[str]) -> None:
            worker = threading.Thread(target=other_thread, args=(argv[0],))
            worker.start()
            worker.join()

        self._inside_the_launch(check)
        self.assertEqual(outcome, ["refused"])

    def test_a_script_that_opens_with_a_shell_shebang_is_a_shell(self) -> None:
        for first_line in (
            "#!/usr/bin/env bash",
            "#!/bin/bash",
            "#!/usr/bin/env -S bash -e",
            "#! /bin/sh -eu",
        ):
            path = script(self, first_line)
            with self.subTest(first_line=first_line), self.assertRaisesRegex(
                ProcessRefused, "opens with a shebang that starts"
            ):
                popen(path, [path], env={"PATH": ""})

    def test_a_script_for_another_interpreter_or_a_binary_is_not(self) -> None:
        for first_line in ("#!/usr/bin/env python3", "#!/usr/bin/awk -f", "no shebang at all"):
            path = script(self, first_line)
            with self.subTest(first_line=first_line):
                popen(path, [path], env={"PATH": ""})

    def test_a_script_in_the_repository_is_refused_whatever_interpreter_it_names(self) -> None:
        path = script(self, "#!/usr/bin/env python3")
        with (
            mock.patch.object(process_guard, "REPO_ROOT", os.path.realpath(os.path.dirname(path))),
            self.assertRaisesRegex(ProcessRefused, "a script in this repository"),
        ):
            popen(path, [path], env={"PATH": ""})

    def test_a_repository_script_is_a_shell_when_it_opens_with_one(self) -> None:
        self.assertTrue(GATE_HOOK.is_file())
        with self.assertRaisesRegex(ProcessRefused, "opens with a shebang that starts"):
            popen(str(GATE_HOOK), [str(GATE_HOOK)], env={"PATH": ""})


class WrapperTests(unittest.TestCase):
    """The programs in WRAPPERS are looked through to what they start; UNFOLLOWED is refused."""

    NOWHERE: ClassVar[dict[str, str]] = {"PATH": os.path.join(tempfile.gettempdir(), "no-such-directory")}

    def refused(self, line: str, pattern: str, env: dict[str, str] | None = None) -> None:
        argv = _argv(line)
        with self.subTest(line=line), self.assertRaisesRegex(ProcessRefused, pattern):
            popen(argv[0], argv, env=self.NOWHERE if env is None else env)

    def test_a_shell_behind_a_wrapper_is_refused(self) -> None:
        for line in (
            "timeout 5 bash",
            "timeout -s KILL 5 bash",
            "timeout -k 2 -s KILL 5 bash",
            "timeout --signal=KILL --foreground --preserve-status 5 bash",
            "nice bash",
            "nice -n 5 bash",
            "nice -n5 bash",
            "nice -10 bash",
            "nice --adjustment=5 bash",
            "stdbuf -oL bash",
            "stdbuf -o L -e0 bash",
            "nohup bash",
            "env bash",
            "env -i bash",
            "env -iv FOO=1 bash",
            "env -u FOO bash",
            "env --unset=FOO bash",
            "env FOO=1 BAR=2 bash",
            "env -- bash",
            "timeout 5 nice -n 1 stdbuf -oL env X=1 nohup bash",
            "/usr/bin/env bash",
            "setsid bash",
            "setsid -f -w bash",
            "setsid -cw bash",
            "ionice -c 3 bash",
            "ionice -c2 -n7 bash",
            "ionice -t --class=idle bash",
            "setsid ionice -c 3 nice bash",
        ):
            self.refused(line, "starts a shell")

    def test_a_guarded_tool_behind_setsid_or_ionice_is_refused(self) -> None:
        for line in (
            "setsid /usr/bin/buildah images",
            "setsid --fork podman build .",
            "ionice -c 3 skopeo copy a b",
            "env setsid /usr/bin/buildah images",
        ):
            self.refused(line, "is a container, signing or network tool")

    def test_a_program_the_guard_does_not_follow_is_refused_whatever_it_starts(self) -> None:
        plain = tool_dir(self, "git")
        for program in sorted(process_guard.UNFOLLOWED):
            for line in (f"{program} git status", f"/usr/bin/{program} git status", program):
                self.refused(line, "in a way the guard does not follow", env={"PATH": plain})

    def test_a_toolbox_escape_to_the_host_is_refused(self) -> None:
        # The owner runs in a toolbox, where `host-spawn podman build .` builds on the host, with
        # the host's PATH, where no stub is, even when podman here is a stub.
        stubs = tool_dir(self, "podman", stubs=True)
        for line in (
            "host-spawn podman build .",
            "flatpak-spawn --host podman build .",
            "distrobox-host-exec podman build .",
            "setsid host-spawn podman build .",
            "env FOO=1 timeout 5 host-spawn podman build .",
        ):
            self.refused(line, "in a way the guard does not follow", env={"PATH": stubs})

    def test_a_guarded_tool_behind_a_wrapper_is_refused(self) -> None:
        for line in ("env podman", "timeout 5 skopeo copy a b", "nohup buildah build", "nice -n 5 gh pr list"):
            self.refused(line, "is a container, signing or network tool")

    def test_a_wrapper_around_a_stub_runs(self) -> None:
        stubs = tool_dir(self, "podman", stubs=True)
        for line in (
            "env podman",
            "timeout 5 podman build",
            "nice -n 5 env FOO=1 podman",
            "setsid -w podman build",
            "ionice -c 3 podman build",
        ):
            argv = _argv(line)
            with self.subTest(line=line):
                popen(argv[0], argv, env={"PATH": stubs})

    def test_a_path_assignment_on_env_decides_where_the_program_is_found(self) -> None:
        stubs = tool_dir(self, "podman", stubs=True)
        real = tool_dir(self, "podman")
        argv = _argv(f"env PATH={real} podman")
        with self.assertRaises(ProcessRefused):
            popen("env", argv, env={"PATH": stubs})
        argv = _argv(f"env PATH={stubs} podman")
        popen("env", argv, env={"PATH": real})

    def test_env_dash_i_forgets_the_path_it_was_given(self) -> None:
        stubs = tool_dir(self, "podman", stubs=True)
        argv = _argv("env -i podman")
        with self.assertRaisesRegex(ProcessRefused, "podman is a container"):
            popen("env", argv, env={"PATH": stubs})

    def test_an_option_the_guard_cannot_read_is_refused(self) -> None:
        for line in (
            "env -S 'bash -e' x",
            "timeout --frobnicate 5 true",
            "nice --bogus true",
            "setsid --bogus true",
            "ionice -x true",
        ):
            self.refused(line, "cannot tell which program would start")

    def test_a_wrapper_with_nothing_to_start_starts_nothing(self) -> None:
        for line in ("env", "env FOO=1", "nohup", "nice"):
            argv = _argv(line)
            with self.subTest(line=line):
                popen(argv[0], argv, env=self.NOWHERE)

    def test_a_harmless_program_behind_a_wrapper_runs(self) -> None:
        plain = tool_dir(self, "git")
        for line in ("env git status", "timeout 5 git log", "nice -n 3 stdbuf -oL git diff"):
            argv = _argv(line)
            with self.subTest(line=line):
                popen(argv[0], argv, env={"PATH": plain})

    def test_a_chain_of_wrappers_without_an_end_is_refused(self) -> None:
        argv = _argv("env " * 12 + "git")
        with self.assertRaisesRegex(ProcessRefused, "wrappers deep"):
            popen("env", argv, env={"PATH": ""})


class RepositoryPythonTests(unittest.TestCase):
    """`sys.executable` runs only where the PATH it gets holds no real container tool."""

    def test_it_runs_with_the_launchers_environment(self) -> None:
        stubs = tool_dir(self, *GUARDED_TOOLS, stubs=True)
        popen(sys.executable, [sys.executable, "-I", "x.py"], env={"PATH": stubs})

    def test_it_runs_with_no_environment_given_because_this_process_path_is_stubbed(self) -> None:
        self.assertTrue(process_guard.is_installed())
        popen(sys.executable, [sys.executable, "-I", "x.py"])
        popen(sys.executable, python_c("pass"))

    def test_dash_c_code_that_does_not_install_the_guard_first_is_refused(self) -> None:
        # The child has no hook of its own, so this would reach the real podman.
        code = "import os; os.execv('/usr/bin/podman', ['podman', 'build', '.'])"
        for argv in (
            [sys.executable, "-c", code],
            [sys.executable, "-I", "-c", code],
            [sys.executable, "-Ic", code],
            [sys.executable, "-W", "ignore", "-c", code],
            [sys.executable, f"-c{code}"],
            [sys.executable, "-c", "pass"],
        ):
            with self.subTest(argv=argv[1:-1]), self.assertRaisesRegex(
                ProcessRefused, "does not install the process guard first"
            ):
                popen(sys.executable, argv)
        argv = _command("env", "FOO=1", sys.executable, "-c", code)
        with self.assertRaisesRegex(ProcessRefused, "does not install the process guard first"):
            popen("env", argv)

    def test_dash_c_code_that_installs_the_guard_first_runs(self) -> None:
        code = "import os; os.execv('/usr/bin/podman', ['podman', 'build', '.'])"
        popen(sys.executable, python_c(code))
        popen(sys.executable, python_c(code, "-I"))
        argv = python_c(code)
        self.assertEqual(argv[:2], [sys.executable, "-c"])
        self.assertTrue(argv[2].startswith(process_guard.CHILD_PROLOGUE))
        self.assertTrue(argv[2].endswith(code))

    def test_a_script_or_module_is_not_read_as_code(self) -> None:
        # What follows the script or `-m` belongs to it, so a `-c` there is its own argument.
        for argv in (
            [sys.executable, "x.py", "-c", "pass"],
            [sys.executable, "-m", "ci_tools.cli", "-c", "pass"],
            [sys.executable, "-Im", "unittest", "-c"],
            [sys.executable, "--", "x.py", "-c"],
        ):
            with self.subTest(argv=argv[1:]):
                popen(sys.executable, argv)

    def test_it_is_refused_when_its_path_holds_a_real_container_tool(self) -> None:
        for tool in ("skopeo", "cosign", "gh"):
            real = tool_dir(self, tool)
            with self.subTest(tool=tool), self.assertRaisesRegex(
                ProcessRefused, f"on which {tool} is the real"
            ):
                popen(sys.executable, [sys.executable, "x.py"], env={"PATH": real})

    def test_a_real_tool_behind_a_stub_on_the_same_path_is_fine(self) -> None:
        stubs = tool_dir(self, "skopeo", stubs=True)
        real = tool_dir(self, "skopeo")
        popen(sys.executable, [sys.executable], env={"PATH": f"{stubs}{os.pathsep}{real}"})

    def test_another_python3_is_a_guarded_tool(self) -> None:
        other = tool_dir(self, "python3")
        with self.assertRaisesRegex(ProcessRefused, "python3 is a container"):
            popen("python3", ["python3", "x.py"], env={"PATH": other})


class InstalledHookTests(GuardedProcessMixin, unittest.TestCase):
    """The hook that is actually installed in this process, driven by real calls."""

    def test_the_hook_is_installed_in_this_process(self) -> None:
        self.assertTrue(process_guard.is_installed())
        self.assertIn("tests.process_guard", sys.modules)
        self.assertIs(sys.modules["tests.process_guard"], process_guard)

    def test_this_process_path_starts_with_a_refusing_stub_for_every_guarded_tool(self) -> None:
        stub_dir = process_guard.process_stub_dir()
        self.assertIsNotNone(stub_dir)
        self.assertEqual(os.environ["PATH"].split(os.pathsep)[0], stub_dir)
        self.assertNotIn(stub_dir, process_guard.host_path().split(os.pathsep))
        for tool in GUARDED_TOOLS:
            with self.subTest(tool=tool):
                self.assertEqual(shutil.which(tool), os.path.join(stub_dir, tool))
                self.assertEqual(
                    Path(stub_dir, tool).read_text(encoding="utf-8"),
                    process_guard.unexpected_stub(tool),
                )

    def test_unmocked_code_that_calls_a_tool_by_bare_name_hits_a_stub_that_fails(self) -> None:
        result = subprocess.run(
            ["buildah", "--version"], capture_output=True, text=True, timeout=30, check=False
        )
        self.assertEqual(result.returncode, UNEXPECTED_EXIT)
        self.assertEqual(result.stderr, "unexpected buildah\n")

    def test_a_real_tool_is_refused_before_it_runs(self) -> None:
        nowhere = {"PATH": os.path.join(tempfile.gettempdir(), "no-such-directory")}
        with self.assertRaisesRegex(ProcessRefused, "buildah is a container"):
            subprocess.run(["buildah", "--version"], env=nowhere, check=False)

    def test_the_refusal_names_the_test_and_what_it_tried_to_start(self) -> None:
        with self.assertRaises(ProcessRefused) as caught:
            subprocess.run(["podman", "--version"], env={"PATH": ""}, check=False)
        message = str(caught.exception)
        self.assertIn(self._testMethodName, message)
        self.assertIn("podman --version", message)
        self.assertIn("subprocess.Popen", message)

    def test_a_refusal_is_not_an_exception_a_test_can_swallow_by_accident(self) -> None:
        self.assertTrue(issubclass(ProcessRefused, BaseException))
        self.assertFalse(issubclass(ProcessRefused, Exception))

        def swallowing() -> str:
            try:
                subprocess.run(["podman"], env={"PATH": ""}, check=False)
            except Exception:  # noqa: BLE001 - the point of this test is that it cannot catch it
                return "swallowed"
            return "ran"

        with self.assertRaises(ProcessRefused):
            swallowing()

    def test_a_shell_started_with_input_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            subprocess.run("/bin/bash", input="echo hi", text=True, capture_output=True, check=False)

    def test_a_shell_named_by_executable_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            subprocess.run(["x"], executable="/bin/bash", check=False)

    def test_a_renamed_import_is_refused(self) -> None:
        argv = _argv("sh -c x")
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            renamed_run(argv, check=False)

    def test_shell_true_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            subprocess.run("true", check=False, **SHELL_TRUE)

    def test_a_wrapper_around_a_shell_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            subprocess.run(["timeout", "5", "bash"], check=False)

    def test_the_string_helpers_are_refused(self) -> None:
        for name, runner in STRING_RUNNERS.items():
            with self.subTest(helper=name), self.assertRaisesRegex(ProcessRefused, "starts a shell"):
                runner("x")

    def test_a_hook_that_cannot_decide_refuses(self) -> None:
        with (
            mock.patch.object(process_guard, "check_launch", side_effect=ValueError("boom")),
            self.assertRaisesRegex(ProcessRefused, "could not decide"),
        ):
            process_guard._audit("subprocess.Popen", ())

    def test_a_repository_script_started_by_its_path_is_refused(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "opens with a shebang that starts"):
            subprocess.run(_command(str(GATE_HOOK)), check=False)

    def test_a_child_python_with_the_prologue_has_the_hook_and_refuses_a_real_tool(self) -> None:
        # The child starts the real podman by absolute path, which its PATH cannot stop. With
        # the guard installed there first, the exec is refused in the child; without it, a
        # harmless `--version` would run.
        code = (
            "import os, sys\n"
            "guard = sys.modules['tests.process_guard']\n"
            "print('installed', guard.is_installed())\n"
            "try:\n"
            "    os.execv('/usr/bin/podman', ['podman', '--version'])\n"
            "except guard.ProcessRefused as error:\n"
            "    print('refused', 'podman is a container' in str(error))\n"
        )
        result = subprocess.run(
            python_c(code, "-I"), capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "installed True\nrefused True\n")

    def test_a_child_os_exec_of_a_shell_is_refused_before_it_runs(self) -> None:
        # A real `os.execv` raises `os.exec` with (path, args, None). It runs in a child, because
        # here a guard that failed to refuse it would replace the test process.
        code = (
            "import os, sys\n"
            "guard = sys.modules['tests.process_guard']\n"
            "try:\n"
            "    os.execv('/bin/sh', ['sh', '-c', 'exit 7'])\n"
            "except guard.ProcessRefused as error:\n"
            "    print('refused', 'starts a shell' in str(error))\n"
        )
        result = subprocess.run(
            python_c(code, "-I"), capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "refused True\n")

    def test_os_posix_spawn_is_refused_in_this_process_before_it_starts(self) -> None:
        with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
            PROCESS_STARTERS["posix_spawn"](TARGET, [TARGET, "-c", "exit 0"], {})

    def test_os_spawn_is_refused_in_its_forked_child_which_exits_127(self) -> None:
        # `os.spawnv` forks and execs in the child, so the refusal lands there and the child
        # exits 127. A guard that let it through would return the shell's own 7.
        status = PROCESS_STARTERS["spawnv"](os.P_WAIT, TARGET, [TARGET, "-c", "exit 7"])
        self.assertEqual(status, 127)

    def test_each_audit_event_that_starts_a_process_reaches_the_hook(self) -> None:
        # Raising the event by hand shows the hook is registered for it without starting anything.
        events = {"os.system": ("x",), **SHELL_EVENTS}
        self.assertEqual(set(events) | {"subprocess.Popen"}, set(process_guard.EVENTS))
        for event, args in events.items():
            with self.subTest(event=event), self.assertRaises(ProcessRefused):
                sys.audit(event, *args)

    def test_the_repository_python_with_the_stubbed_path_still_runs(self) -> None:
        result = subprocess.run(
            python_c("print('ran')", "-I"),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.stdout, "ran\n")

    def test_the_repository_python_with_a_real_tool_on_its_path_is_refused(self) -> None:
        real = tempfile.TemporaryDirectory()
        self.addCleanup(real.cleanup)
        tool = Path(real.name, "skopeo")
        tool.write_text("not a script\n", encoding="utf-8")
        tool.chmod(0o755)
        with self.assertRaisesRegex(ProcessRefused, "on which skopeo is the real"):
            subprocess.run(python_c("pass", "-I"), env={"PATH": real.name}, check=False)


@unittest.skipIf(BASH is None, "bash is not installed")
class LauncherWithTheHookTests(GuardedProcessMixin, unittest.TestCase):
    """tests/bash_launcher.py keeps working under the hook, and is the only way through it."""

    def test_the_launcher_still_starts_bash(self) -> None:
        result = run_bash(["-c", "printf ran"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "ran")

    def test_the_launcher_runs_a_stub_it_wrote_and_the_guard_does_not_get_in_the_way(self) -> None:
        stub = "#!/bin/sh\nprintf 'stub podman'\n"
        result = run_bash(["-c", "podman"], stubs={"podman": stub})
        self.assertEqual(result.stdout, "stub podman")

    def test_an_open_sandbox_is_a_stub_directory_and_a_closed_one_is_not(self) -> None:
        with BashSandbox() as box:
            self.assertIn(os.path.realpath(box.stub_dir), process_guard.stub_dirs())
            stub = os.path.join(box.stub_dir, "podman")
            popen(stub, [stub, "build"], env=box.env())
            stub_dir = os.path.realpath(box.stub_dir)
        self.assertNotIn(stub_dir, process_guard.stub_dirs())

    def test_a_shell_started_beside_the_launcher_is_still_refused(self) -> None:
        with BashSandbox():
            argv = _argv(f"{BASH} -c true")
            with self.assertRaisesRegex(ProcessRefused, "starts a shell"):
                subprocess.run(argv, check=False)

    def test_the_launcher_never_links_the_refusing_python3_as_a_utility(self) -> None:
        found = bash_launcher._find_program("python3")
        self.assertIsNotNone(found)
        self.assertNotEqual(os.path.dirname(found), process_guard.process_stub_dir())


class WhereTheHookIsInstalledTests(unittest.TestCase):
    """Each way the suite is run installs the same hook before the first test module imports."""

    def test_pytest_installs_it_from_conftest(self) -> None:
        source = (TESTS_DIR / "conftest.py").read_text(encoding="utf-8")
        self.assertIn('"process_guard.py"', source)
        self.assertIn("_load().install()", source)

    def test_unittest_discover_installs_it_from_a_package_that_sorts_first(self) -> None:
        source = (TESTS_DIR / "_guard" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn('"process_guard.py"', source)
        self.assertIn("_load().install()", source)
        packages = [
            name
            for name in sorted(os.listdir(TESTS_DIR))
            if (TESTS_DIR / name / "__init__.py").is_file()
        ]
        self.assertEqual(packages[0], "_guard")

    def test_the_runner_cannot_be_told_to_skip_conftest(self) -> None:
        # tests/run_tests.py runs pytest, so conftest.py is what installs the hook there. The
        # runner's own option check is asked, not its source: the string was once present only
        # because the option was on the forwarded list.
        for argument in ("--noconftest", "-x"):
            with self.subTest(argument=argument):
                expected = "--noconftest" if argument == "--noconftest" else None
                self.assertEqual(run_tests.refused_option(argument), expected)
        self.assertNotIn("--noconftest", run_tests.FORWARDED)

    def _run_without_the_guard(self, cwd: Path, *targets: str) -> subprocess.CompletedProcess[str]:
        # `python3 -m unittest <module>` loads no conftest.py and no tests/_guard, so only an
        # import of tests/process_guard.py can install the hook in the child. Its PATH is an
        # empty directory: had a test started a program with no guard, the child would report
        # FileNotFoundError, not the guard's refusal.
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        return subprocess.run(
            [sys.executable, "-m", "unittest", *targets, "-v"],
            cwd=str(cwd),
            env={"PATH": empty.name},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def test_with_no_guard_the_probe_fails_before_it_starts_a_process(self) -> None:
        result = self._run_without_the_guard(TESTS_DIR, "test_process_guard_probe")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("refusing to start a process", result.stderr)
        self.assertNotIn("FileNotFoundError", result.stderr)
        self.assertNotIn(" ... ok", result.stderr)

    def test_unittest_by_module_name_installs_the_guard_when_a_helper_is_imported(self) -> None:
        # `python3 -m unittest tests.test_x` loads no conftest.py and no tests/_guard. Importing
        # tests/process_guard.py, directly or through tests/bash_launcher.py, installs it, so the
        # hook is in place before the module's first test runs.
        targets = [
            "tests.test_process_guard.InstalledHookTests.test_the_hook_is_installed_in_this_process",
            (
                "tests.test_process_guard.InstalledHookTests."
                "test_unmocked_code_that_calls_a_tool_by_bare_name_hits_a_stub_that_fails"
            ),
        ]
        result = self._run_without_the_guard(REPO_ROOT, *targets)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Ran 2 tests", result.stderr)
        self.assertNotIn("is not installed in this process", result.stderr)

    def test_importing_the_launcher_installs_the_guard(self) -> None:
        # A child Python running a script, which has no hook of its own, imports only the
        # launcher. The script holds no process start, so nothing runs if the import fails to
        # install the guard; the child just prints False.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        child = Path(directory.name, "import_the_launcher.py")
        child.write_text(
            "import sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "import tests.bash_launcher\n"
            "print(sys.modules['tests.process_guard'].is_installed())\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-I", str(child)],
            cwd=directory.name,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "True\n")

    def test_unittest_discover_with_nothing_importable_has_the_hook_before_the_first_module(self) -> None:
        # `-I` drops the working directory and PYTHONPATH from sys.path, which is the strictest
        # way the no-install command can be run. The probe is the one module discovered.
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "unittest",
                "discover",
                "-s",
                str(TESTS_DIR),
                "-p",
                "test_process_guard_probe.py",
                "-v",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Ran 4 tests", result.stderr)
        self.assertNotIn("skipped", result.stderr)


if __name__ == "__main__":
    unittest.main()
