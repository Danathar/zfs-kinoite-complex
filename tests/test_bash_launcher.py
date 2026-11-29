"""
Script: tests/test_bash_launcher.py
What: Tests for tests/bash_launcher.py, the one place a unit test starts bash, and a scan that fails when any other test file starts a shell.
Doing: Runs the launcher against a home directory whose startup files put a decoy `buildah` first on PATH, against a stdin that is a socket, and against an environment with a variable the shell must not see, then reads every file under tests/ and fails on a call that starts a shell without the launcher.
Why: A step body run through a plain `bash` inherits the developer's shell startup files, stdin and PATH, so a unit test could run a real `buildah build`, `cosign sign` or `gh` call with every assertion still green. The launcher closes that for every test only while its flags, its stdin setting and its PATH construction stay as they are, and while no test goes around it.
Goal: Make removing `--norc`, `--noprofile`, the /dev/null stdin or the stub-only PATH fail here, and make a new test that starts bash on its own fail here.

A check of `$-` would prove nothing about the startup files, because it reads the same
whether or not they ran. These tests plant the thing a startup file could do -- put a fake
`buildah` ahead of the stub -- and assert the fake never ran.

Three of the pins cannot depend on how one machine's bash behaves:

  * `--norc` and `--noprofile` are asserted on the argv the launcher builds, and also by
    running an interactive shell and a login shell, which are the two kinds that read a
    startup file when the flags are missing.
  * stdin is asserted by making the test process's own stdin a socket that holds data and
    checking the shell reads none of it. Some bash builds also read ~/.bashrc when stdin is a
    socket, and the decoy test runs with that stdin too.
  * the PATH is asserted exactly, and by asking the shell to find programs nobody linked in.
"""

from __future__ import annotations

import ast
import os
import socket
import stat
import unittest
from pathlib import Path
from unittest import mock

from tests import bash_launcher
from tests.bash_launcher import (
    BASE_UTILITIES,
    BASH,
    GUARDED_TOOLS,
    LAUNCH_FLAGS,
    UNEXPECTED_EXIT,
    BashSandbox,
    run_bash,
)

TESTS_DIR = Path(__file__).resolve().parent

# The stub the decoy must lose to.
REAL_STUB = "#!/bin/sh\nprintf 'stub buildah'\n"

# Startup files bash reads for an interactive shell, a login shell and a shell that thinks it is
# on a network connection. Each prepends the decoy directory to PATH.
STARTUP_FILES = (".bashrc", ".bash_profile", ".bash_login", ".profile")


def _plant_decoy(box: BashSandbox) -> Path:
    """
    A `buildah` that records it ran, and startup files that put it first on PATH.

    Returns the marker file the decoy creates.
    """

    decoy_dir = box.root / "decoy"
    decoy_dir.mkdir()
    marker = box.root / "decoy-ran"
    decoy = decoy_dir / "buildah"
    decoy.write_text(f"#!/bin/sh\nprintf ran > '{marker}'\nprintf 'decoy buildah'\n", encoding="utf-8")
    decoy.chmod(decoy.stat().st_mode | stat.S_IXUSR)
    for name in STARTUP_FILES:
        (box.home / name).write_text(f'PATH="{decoy_dir}:${{PATH}}"\n', encoding="utf-8")
    return marker


@unittest.skipIf(BASH is None, "bash is not installed")
class LaunchFlagTests(unittest.TestCase):
    """What the launcher passes to the shell, read off the call it makes."""

    def _launch_call(self) -> mock.Mock:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            completed = mock.Mock(returncode=0, stdout="", stderr="")
            # The resolution check has its own tests below; here the one call is the step's.
            with (
                mock.patch.object(box, "assert_stubbed"),
                mock.patch.object(bash_launcher.subprocess, "run", return_value=completed) as run,
            ):
                box.run(["-c", "true"])
        run.assert_called_once()
        return run.call_args

    def test_the_flags_that_keep_startup_files_out_are_the_first_arguments(self) -> None:
        self.assertEqual(LAUNCH_FLAGS, ("--norc", "--noprofile"))
        call = self._launch_call()
        self.assertEqual(call.args[0][1:3], ["--norc", "--noprofile"])

    def test_bash_is_started_by_absolute_path(self) -> None:
        self.assertTrue(os.path.isabs(BASH))
        self.assertEqual(self._launch_call().args[0][0], BASH)

    def test_stdin_is_dev_null_unless_the_test_supplies_input(self) -> None:
        self.assertEqual(self._launch_call().kwargs["stdin"], bash_launcher.subprocess.DEVNULL)

    def test_the_environment_is_built_from_nothing(self) -> None:
        env = self._launch_call().kwargs["env"]
        self.assertEqual(sorted(env), ["HOME", "PATH", "TMPDIR"])


@unittest.skipIf(BASH is None, "bash is not installed")
class LauncherBehaviourTests(unittest.TestCase):
    """The shell it starts, run for real against planted startup files."""

    def _stdin_becomes_a_socket(self, data: bytes) -> None:
        """Make this process's own stdin a socket that already holds `data`."""

        writer, reader = socket.socketpair()
        self.addCleanup(writer.close)
        self.addCleanup(reader.close)
        writer.sendall(data)
        writer.shutdown(socket.SHUT_WR)
        try:
            saved = os.dup(0)
        except OSError:  # stdin was closed; put it back closed
            saved = None
        os.dup2(reader.fileno(), 0)
        if saved is None:
            self.addCleanup(os.close, 0)
        else:
            self.addCleanup(os.close, saved)
            self.addCleanup(os.dup2, saved, 0)

    def test_an_interactive_shell_does_not_read_bashrc(self) -> None:
        # Without --norc, `bash -i` sources ~/.bashrc, which here puts the decoy first.
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            marker = _plant_decoy(box)
            result = box.run(["-i", "-c", "buildah"])
            self.assertFalse(marker.exists(), "a startup file ran and put the decoy first")
        self.assertEqual(result.stdout, "stub buildah")

    def test_a_login_shell_does_not_read_a_profile(self) -> None:
        # Without --noprofile, `bash -l` sources ~/.bash_profile.
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            marker = _plant_decoy(box)
            result = box.run(["-l", "-c", "buildah"])
            self.assertFalse(marker.exists(), "a profile ran and put the decoy first")
        self.assertEqual(result.stdout, "stub buildah")

    def test_a_socket_on_stdin_does_not_make_the_shell_read_bashrc(self) -> None:
        # Some bash builds source ~/.bashrc when stdin is a socket, as sshd leaves it.
        self._stdin_becomes_a_socket(b"leaked\n")
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            marker = _plant_decoy(box)
            result = box.run(["-c", "buildah"])
            self.assertFalse(marker.exists(), "the decoy ran with a socket on stdin")
        self.assertEqual(result.stdout, "stub buildah")

    def test_the_shell_never_reads_the_stdin_of_the_test_process(self) -> None:
        self._stdin_becomes_a_socket(b"leaked\n")
        result = run_bash(["-c", "cat"], utilities=("cat",))
        self.assertEqual(result.stdout, "", "the shell read the test process's stdin")

    def test_input_the_test_supplies_is_what_the_shell_reads(self) -> None:
        result = run_bash(["-c", "cat"], utilities=("cat",), input="given\n")
        self.assertEqual(result.stdout, "given\n")

    def test_nothing_from_the_test_process_environment_reaches_the_shell(self) -> None:
        with mock.patch.dict(os.environ, {"LAUNCHER_LEAK": "leaked"}):
            result = run_bash(["-c", 'printf "%s" "${LAUNCHER_LEAK-unset}"'])
        self.assertEqual(result.stdout, "unset")

    def test_home_and_tmpdir_are_the_sandbox_directories(self) -> None:
        with BashSandbox() as box:
            result = box.run(["-c", 'printf "%s\\n%s" "${HOME}" "${TMPDIR}"'])
            self.assertEqual(result.stdout, f"{box.home}\n{box.tmpdir}")

    def test_a_test_may_replace_home_but_not_path(self) -> None:
        with BashSandbox() as box:
            result = box.run(["-c", 'printf "%s" "${HOME}"'], env={"HOME": "/somewhere"})
            self.assertEqual(result.stdout, "/somewhere")
            with self.assertRaises(AssertionError):
                box.run(["-c", "true"], env={"PATH": "/usr/bin"})


@unittest.skipIf(BASH is None, "bash is not installed")
class PathConstructionTests(unittest.TestCase):
    """PATH is the stub directory and the named utilities, and nothing else."""

    def test_path_is_exactly_the_stub_directory_then_the_utility_directory(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}, utilities=BASE_UTILITIES) as box:
            result = box.run(["-c", 'printf "%s" "${PATH}"'])
            self.assertEqual(result.stdout, f"{box.stub_dir}:{box.utility_dir}")

    def test_the_utility_directory_holds_only_the_named_symlinks(self) -> None:
        with BashSandbox(utilities=("cat", "mktemp")) as box:
            held = {path.name: path.is_symlink() for path in box.utility_dir.iterdir()}
            self.assertEqual(held, {"cat": True, "mktemp": True})

    def test_a_program_nobody_linked_in_is_not_found(self) -> None:
        # None of these is in /usr/bin by accident of this machine: they are the programs a
        # step could reach if /usr/bin or /bin were on PATH.
        with BashSandbox(utilities=("cat",)) as box:
            for name in ("ls", "python3", "git", "curl", "env", "sh", "bash", "ssh"):
                with self.subTest(program=name):
                    result = box.run(["-c", 'command -v "$1"', "find", name])
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertEqual(result.stdout, "")

    def test_a_named_utility_is_found(self) -> None:
        with BashSandbox(utilities=("cat",)) as box:
            result = box.run(["-c", "command -v cat"])
            self.assertEqual(result.stdout.strip(), f"{box.utility_dir}/cat")

    def test_a_utility_that_is_not_installed_fails_the_test(self) -> None:
        with self.assertRaises(AssertionError):
            BashSandbox(utilities=("no-such-program-anywhere",)).__enter__()

    def test_a_container_or_network_tool_cannot_be_linked_in_as_a_utility(self) -> None:
        for tool in GUARDED_TOOLS:
            with self.subTest(tool=tool):
                with self.assertRaises(AssertionError):
                    BashSandbox(utilities=(tool,)).__enter__()
                with self.assertRaises(AssertionError):
                    BashSandbox(optional_utilities=(tool,)).__enter__()


@unittest.skipIf(BASH is None, "bash is not installed")
class StubTests(unittest.TestCase):
    """Every guarded tool has a stub, and one nobody wrote fails loudly."""

    def test_a_tool_with_no_stub_of_its_own_prints_unexpected_and_fails(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            for tool in GUARDED_TOOLS:
                if tool == "buildah":
                    continue
                with self.subTest(tool=tool):
                    result = box.run(["-c", tool])
                    self.assertEqual(result.returncode, UNEXPECTED_EXIT)
                    self.assertEqual(result.stderr, f"unexpected {tool}\n")

    def test_the_test_s_own_stub_replaces_the_unexpected_one(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            self.assertEqual(box.run(["-c", "buildah"]).stdout, "stub buildah")

    def test_every_guarded_tool_resolves_inside_the_stub_directory(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB, "extra": REAL_STUB}) as box:
            found = box.assert_stubbed(box.env())
            self.assertEqual(
                found,
                {tool: f"{box.stub_dir}/{tool}" for tool in (*GUARDED_TOOLS, "extra")},
            )

    def test_the_guarded_tools_include_every_tool_the_issue_names(self) -> None:
        for tool in ("buildah", "podman", "skopeo", "cosign", "docker", "oras", "gh"):
            with self.subTest(tool=tool):
                self.assertIn(tool, GUARDED_TOOLS)


@unittest.skipIf(BASH is None, "bash is not installed")
class RefusalTests(unittest.TestCase):
    """A tool that resolves outside the stub directory stops the step before it starts."""

    def test_a_decoy_ahead_of_the_stub_is_refused(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            marker = _plant_decoy(box)
            env = box.env()
            env["PATH"] = f"{box.root / 'decoy'}:{env['PATH']}"
            with self.assertRaises(AssertionError):
                box.assert_stubbed(env)
            self.assertFalse(marker.exists())

    def test_a_missing_stub_stops_the_step_before_it_runs(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            ran = box.root / "step-ran"
            (box.stub_dir / "cosign").unlink()
            with self.assertRaises(AssertionError):
                box.run(["-c", f"printf ran > '{ran}'"])
            self.assertFalse(ran.exists(), "the step ran although a guarded tool had no stub")

    def test_a_stub_that_resolves_inside_the_stub_directory_runs_the_step(self) -> None:
        with BashSandbox(stubs={"buildah": REAL_STUB}) as box:
            ran = box.root / "step-ran"
            box.run(["-c", f"printf ran > '{ran}'"])
            self.assertTrue(ran.exists())


def _shell_launches(source: str) -> list[str]:
    """
    What in `source` starts a shell without the launcher.

    The shapes: an argv list or tuple that begins with a shell's name, a lookup of a shell's name
    on PATH, `shell=True`, and the `os` and `subprocess` helpers that hand a string to a shell.
    A shell's name inside a markdown fence label or an assertion is none of these.
    """

    shells = frozenset(
        {"bash", "sh", "dash", "zsh", "ksh", "/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/bin/sh"}
    )
    string_runners = frozenset(
        {"system", "popen", "getoutput", "getstatusoutput", "execv", "execve", "execvp", "execl", "execlp"}
    )
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and first.value in shells:
                found.append(f"line {node.lineno}: an argv that starts with {first.value!r}")
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name == "which" and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and first.value in shells:
                    found.append(f"line {node.lineno}: a lookup of {first.value!r}")
            owner = node.func.value.id if isinstance(node.func, ast.Attribute) and isinstance(
                node.func.value, ast.Name
            ) else ""
            if name in string_runners and owner in {"os", "subprocess"}:
                found.append(f"line {node.lineno}: {owner}.{name}() hands a string to a shell")
            for keyword in node.keywords:
                if keyword.arg == "shell" and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                ):
                    found.append(f"line {node.lineno}: shell={ast.unparse(keyword.value)}")
    return found


class NoOtherShellLauncherTests(unittest.TestCase):
    """Every test that starts bash does it through tests/bash_launcher.py."""

    def test_no_test_file_starts_a_shell_except_through_the_launcher(self) -> None:
        offenders = []
        files = sorted(TESTS_DIR.rglob("*.py"))
        for path in files:
            if path.name == "bash_launcher.py":
                continue
            for finding in _shell_launches(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(TESTS_DIR.parent)} {finding}")
        self.assertGreater(len(files), 40, "the scan found implausibly few test files")
        self.assertEqual(
            offenders,
            [],
            "these start a shell on their own; use tests/bash_launcher.py (BashSandbox or "
            "run_bash) so no real container or network tool is on PATH",
        )

    def test_the_scan_sees_each_way_of_starting_a_shell(self) -> None:
        for source in (
            'subprocess.run(["bash", "-c", "x"])',
            'subprocess.run(("sh", "-c", "x"))',
            'subprocess.run(["/bin/bash", "x"])',
            'cmd = ["bash", "--norc", "-c", body]',
            'BASH = shutil.which("bash")',
            'subprocess.run("x", shell=True)',
            'subprocess.run(command, shell=flag)',
            'os.system("x")',
            'os.popen("x")',
            'subprocess.getoutput("x")',
        ):
            with self.subTest(source=source):
                self.assertTrue(_shell_launches(source), "a shell launch went unseen")

    def test_the_scan_leaves_alone_what_is_not_a_launch(self) -> None:
        for source in (
            'subprocess.run(["git", "status"])',
            'subprocess.run(["jq", "-r", program])',
            'blocks = fenced_blocks(doc(), "bash")',
            'self.assertEqual(step.get("shell"), "bash")',
            'subprocess.run(["git", "log"], shell=False)',
            'run_bash(["-c", body])',
        ):
            with self.subTest(source=source):
                self.assertEqual(_shell_launches(source), [])

    def test_the_launcher_is_the_only_file_that_looks_up_bash(self) -> None:
        # The scan skips bash_launcher.py by name, so what it holds is pinned here: it finds bash
        # and runs it, and nothing else in it starts a shell.
        source = (TESTS_DIR / "bash_launcher.py").read_text(encoding="utf-8")
        self.assertEqual(
            [finding.split(": ", 1)[1] for finding in _shell_launches(source)],
            ["a lookup of 'bash'", "a lookup of 'bash'"],
        )


if __name__ == "__main__":
    unittest.main()
