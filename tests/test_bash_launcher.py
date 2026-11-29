"""
Script: tests/test_bash_launcher.py
What: Tests for tests/bash_launcher.py, the one place a unit test starts bash, and a scan that fails when any other test file starts a shell.
Doing: Runs the launcher against a home directory whose startup files put a decoy `buildah` first on PATH, against a stdin that is a socket, and against an environment with a variable the shell must not see, then reads every file under tests/ and fails on a call that starts a shell, or a program that may be one, without the launcher.
Why: A step body run through a plain `bash` inherits the developer's shell startup files, stdin and PATH, so a unit test could run a real `buildah build`, `cosign sign` or `gh` call with every assertion still green. The launcher closes that for every test only while its flags, its stdin setting and its PATH construction stay as they are, and while no test goes around it.
Goal: Make removing `--norc`, `--noprofile`, the /dev/null stdin, the stub-only PATH or the temporary working directory fail here, and make a new test that starts bash on its own fail here, however it spells the shell: a variable, an absolute path, `env`, a script run through its shebang, `os.exec*`, `pty.spawn`, or the launcher's private call.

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
import re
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
    MAY_BE_REAL,
    BashSandbox,
    run_bash,
)
from tests.process_guard import UNEXPECTED_EXIT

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

    def test_the_shell_starts_in_the_sandbox_home_unless_the_test_names_a_directory(self) -> None:
        with BashSandbox() as box:
            completed = mock.Mock(returncode=0, stdout="", stderr="")
            with (
                mock.patch.object(box, "assert_stubbed"),
                mock.patch.object(bash_launcher.subprocess, "run", return_value=completed) as run,
            ):
                box.run(["-c", "true"])
                self.assertEqual(run.call_args.kwargs["cwd"], str(box.home))
                box.run(["-c", "true"], cwd="/somewhere")
                self.assertEqual(run.call_args.kwargs["cwd"], "/somewhere")

    def test_nothing_but_the_documented_keywords_reaches_subprocess(self) -> None:
        # No `**kwargs`: a test cannot hand `subprocess` a `stdin`, a shell flag or an executable.
        self.assertEqual(
            sorted(self._launch_call().kwargs),
            ["capture_output", "check", "cwd", "env", "stdin", "text", "timeout"],
        )

    def test_the_call_that_starts_bash_is_private_to_the_sandbox(self) -> None:
        # A module-level function took any environment and skipped the stub check.
        self.assertFalse(hasattr(bash_launcher, "_launch"))
        self.assertTrue(hasattr(BashSandbox, "_exec_bash"))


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

    def test_the_shell_starts_in_the_sandbox_home_not_the_checkout(self) -> None:
        with BashSandbox() as box:
            result = box.run(["-c", "pwd -P"])
            self.assertEqual(result.stdout.strip(), os.path.realpath(box.home))
            self.assertNotEqual(result.stdout.strip(), os.path.realpath(os.getcwd()))

    def test_the_utility_directory_holds_only_the_named_symlinks(self) -> None:
        with BashSandbox(utilities=("cat", "mktemp")) as box:
            held = {path.name: path.is_symlink() for path in box.utility_dir.iterdir()}
            self.assertEqual(held, {"cat": True, "mktemp": True})

    def test_a_program_nobody_linked_in_is_not_found(self) -> None:
        # None of these is in /usr/bin by accident of this machine: they are the programs a
        # step could reach if /usr/bin or /bin were on PATH.
        with BashSandbox(utilities=("cat",)) as box:
            for name in ("ls", "git", "env", "sh", "bash", "ssh"):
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
            if tool in MAY_BE_REAL:
                continue
            with self.subTest(tool=tool):
                with self.assertRaises(AssertionError):
                    BashSandbox(utilities=(tool,)).__enter__()
                with self.assertRaises(AssertionError):
                    BashSandbox(optional_utilities=(tool,)).__enter__()

    def test_python3_is_the_one_guarded_tool_a_test_may_run_for_real(self) -> None:
        self.assertEqual(MAY_BE_REAL, {"python3"})
        with BashSandbox(utilities=("python3",)) as box:
            self.assertEqual(
                box.run(["-c", "command -v python3"]).stdout.strip(), f"{box.utility_dir}/python3"
            )
            self.assertNotIn("python3", box.stubbed_tools)
            self.assertFalse((box.stub_dir / "python3").exists())
            # Everything else is still stubbed, and the shell still starts.
            self.assertEqual(box.assert_stubbed(box.env()).keys(), set(box.stubbed_tools))

    def test_a_stub_for_python3_wins_over_naming_it_as_a_utility(self) -> None:
        with BashSandbox(stubs={"python3": REAL_STUB}, utilities=("python3",)) as box:
            self.assertEqual(box.run(["-c", "python3"]).stdout, "stub buildah")
            self.assertIn("python3", box.stubbed_tools)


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

    def test_curl_and_python3_are_guarded_as_they_are_in_the_sister_repository(self) -> None:
        # zfs-aurora-complex guards both: curl reaches the network, and a real python3 can run
        # ci_tools/sign_image.py, which runs `cosign sign`.
        self.assertIn("curl", GUARDED_TOOLS)
        self.assertIn("python3", GUARDED_TOOLS)
        with BashSandbox() as box:
            for tool in ("curl", "python3"):
                with self.subTest(tool=tool):
                    result = box.run(["-c", tool])
                    self.assertEqual(result.returncode, UNEXPECTED_EXIT)
                    self.assertEqual(result.stderr, f"unexpected {tool}\n")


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


# Names that start a shell, matched on the base name of a path, so `/usr/local/bin/bash` and
# `/usr/bin/dash` are as much a shell as `bash`. A frozenset: a tuple of these would itself be
# an argv that starts with a shell, and the scan reads this file too.
SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh"})

# `subprocess` entry points that start a program. The two `get*output` ones hand a string to a
# shell and are listed with `os.system`.
SUBPROCESS_STARTERS = frozenset({"run", "Popen", "call", "check_call", "check_output"})

# The name of the one call that starts bash, a private method of the launcher's sandbox.
PRIVATE_LAUNCH = "_exec_bash"

# The two calls in tests/process_guard.py that tell its hook to let something through: a stub
# directory (`register_stub_dir("/usr/bin")` would let every real tool there run) and the
# launcher's mark (`launcher_call(BASH)` would let `bash -c "/usr/bin/buildah ..."` run). Only
# tests/bash_launcher.py may use either.
GUARD_SWITCHES = frozenset({"register_stub_dir", "launcher_call"})


def _is_shell_path(value: object) -> bool:
    return isinstance(value, str) and os.path.basename(value) in SHELLS


def _identifier(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _is_shell_variable(node: ast.AST) -> bool:
    """A name or attribute called after a shell: `BASH`, `bash_path`, `self.shell`, `sh`."""

    name = _identifier(node).lower()
    return "bash" in name or "shell" in name or bool(SHELLS & set(re.split(r"[^a-z0-9]+", name)))


def _which_of(node: ast.AST) -> str | None:
    """The constant a `which(...)` call looks up, or None when `node` is no such call."""

    if isinstance(node, ast.Call) and _identifier(node.func) == "which" and node.args:
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _looks_up_a_program(node: ast.AST) -> bool:
    """A `which("node")`: a program found on PATH, as opposed to a shell or a repository file."""

    looked_up = _which_of(node)
    return looked_up is not None and not _is_shell_path(looked_up)


def _is_sys_executable(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == "executable" and _identifier(node.value) == "sys"


def _reads_host_environment(node: ast.AST) -> bool:
    return any(
        (isinstance(part, ast.Attribute) and part.attr == "environ" and _identifier(part.value) == "os")
        or (isinstance(part, ast.Name) and part.id == "environ")
        for part in ast.walk(node)
    )


def _starter_findings(
    call: ast.Call, assigned: dict[str, list[ast.expr]], programs: frozenset[str]
) -> list[str]:
    """
    What is wrong with one `subprocess` call that starts a program.

    A program named by a plain word is looked up on PATH, which the sandbox owns. Anything else
    in the first place of the argv (a path, `str(SCRIPT)`, a variable) may be a repository
    script, and a script that opens with `#!/usr/bin/env bash` or `#!/bin/sh` starts a shell
    through its shebang with no launcher in the way. `sys.executable` and a name bound from
    `which("<program>")` are the two programs the tree starts this way. The repository's own
    Python must not get the host environment either.
    """

    def resolve(node: ast.expr | None) -> list[ast.expr]:
        if node is None:
            return []
        if isinstance(node, ast.Name) and node.id in assigned:
            return assigned[node.id]
        return [node]

    argv = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "args"), None)
    env = next((k.value for k in call.keywords if k.arg == "env"), None)
    found: list[str] = []
    for candidate in resolve(argv):
        if not isinstance(candidate, (ast.List, ast.Tuple)) or not candidate.elts:
            continue
        first = candidate.elts[0]
        if isinstance(first, ast.Starred) or _is_shell_variable(first):
            continue
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if _is_shell_path(first.value):
                continue
            if "/" in first.value or first.value.endswith(".sh"):
                found.append(f"line {call.lineno}: runs the file {first.value!r}, which may open with a shell shebang")
            continue
        if _is_sys_executable(first):
            if any(_reads_host_environment(item) for item in resolve(env)):
                found.append(f"line {call.lineno}: runs repository Python with the host environment")
        elif not (isinstance(first, ast.Name) and first.id in programs):
            found.append(
                f"line {call.lineno}: starts {ast.unparse(first)}, which may be a script that "
                "opens with a shell shebang"
            )
    return found


def _shell_launches(source: str) -> list[str]:
    """
    What in `source` starts a shell, or something that becomes one, without the launcher.

    The shapes: an argv list or tuple that begins with a shell's name, a path to a shell by its
    base name, a variable named after a shell, or `env` followed by a shell; a lookup of a shell's
    name on PATH; `shell=True`; the `os` and `subprocess` helpers that hand a string to a shell;
    the other ways to start a process (`os.exec*`, `os.spawn*`, `os.posix_spawn*`, `pty.spawn`,
    `asyncio.create_subprocess_*`); and a `subprocess` call whose program may be a repository
    script run through its shebang, or is the repository's Python with the host environment.
    A shell's name inside a markdown fence label or an assertion is none of these.
    """

    tree = ast.parse(source)
    assigned: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
            assigned.setdefault(node.target.id, []).append(node.value)
    programs = frozenset(
        name
        for name, values in assigned.items()
        if any(_looks_up_a_program(value) for value in values)
    )
    string_runners = {
        "os": frozenset({"system", "popen"}),
        "subprocess": frozenset({"getoutput", "getstatusoutput"}),
    }
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and _is_shell_path(first.value):
                found.append(f"line {node.lineno}: an argv that starts with {first.value!r}")
            elif _is_shell_variable(first):
                found.append(f"line {node.lineno}: an argv that starts with {ast.unparse(first)}")
            elif isinstance(first, ast.Constant) and isinstance(first.value, str) and (
                os.path.basename(first.value) == "env"
            ):
                for later in node.elts[1:]:
                    if isinstance(later, ast.Constant) and _is_shell_path(later.value):
                        found.append(f"line {node.lineno}: env starts {later.value!r}")
        if isinstance(node, ast.Call):
            name = _identifier(node.func)
            owner = _identifier(node.func.value) if isinstance(node.func, ast.Attribute) else ""
            lookup = _which_of(node)
            if lookup is not None and _is_shell_path(lookup):
                found.append(f"line {node.lineno}: a lookup of {lookup!r}")
            if name in string_runners.get(owner, ()):
                found.append(f"line {node.lineno}: {owner}.{name}() hands a string to a shell")
            if (
                (owner == "os" and name.startswith(("exec", "spawn", "posix_spawn")))
                or (owner == "pty" and name == "spawn")
                or (owner == "asyncio" and name.startswith("create_subprocess"))
            ):
                found.append(f"line {node.lineno}: {owner}.{name}() starts a process outside the launcher")
            if owner == "subprocess" and name in SUBPROCESS_STARTERS:
                found.extend(_starter_findings(node, assigned, programs))
            for keyword in node.keywords:
                if keyword.arg == "shell" and not (
                    isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                ):
                    found.append(f"line {node.lineno}: shell={ast.unparse(keyword.value)}")
    return found


def _private_launch_uses(source: str) -> list[str]:
    """Each reference to the launcher's private call, which takes any environment."""

    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        named = node.name if isinstance(node, ast.alias) else _identifier(node)
        if named == PRIVATE_LAUNCH:
            found.append(f"line {getattr(node, 'lineno', 0)}: reaches the launcher's private {PRIVATE_LAUNCH}")
    return found


def _guard_switch_uses(source: str) -> list[str]:
    """Each reference to a call that tells the process guard to let something through."""

    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        named = node.name if isinstance(node, ast.alias) else _identifier(node)
        if named in GUARD_SWITCHES:
            found.append(
                f"line {getattr(node, 'lineno', 0)}: uses the process guard's {named}, which only "
                "tests/bash_launcher.py may call"
            )
    return found


def _launches_outside_the_launcher(source: str) -> list[str]:
    return _shell_launches(source) + _private_launch_uses(source) + _guard_switch_uses(source)


def _is_the_launcher(path: Path) -> bool:
    """The one file the scan skips, by its exact path, so a file of the same name elsewhere is read."""

    return path == TESTS_DIR / "bash_launcher.py"


class NoOtherShellLauncherTests(unittest.TestCase):
    """Every test that starts bash does it through tests/bash_launcher.py."""

    def test_no_test_file_starts_a_shell_except_through_the_launcher(self) -> None:
        offenders = []
        files = sorted(TESTS_DIR.rglob("*.py"))
        for path in files:
            if _is_the_launcher(path):
                continue
            for finding in _launches_outside_the_launcher(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.relative_to(TESTS_DIR.parent)} {finding}")
        self.assertGreater(len(files), 40, "the scan found implausibly few test files")
        self.assertEqual(
            offenders,
            [],
            "these start a shell, or a program that may become one, on their own; use "
            "tests/bash_launcher.py (BashSandbox or run_bash) so no real container or network "
            "tool is on PATH",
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
            # A variable named after a shell, whatever it holds (#642).
            'subprocess.run([BASH, "-c", cmd], env=os.environ)',
            'subprocess.run([bash_path, "-c", cmd])',
            'subprocess.run([self.shell, "-c", cmd])',
            'subprocess.run([bash_launcher.BASH, "-c", cmd])',
            'subprocess.run([sh, cmd])',
            # A script started through its shebang: `#!/usr/bin/env bash` or `#!/bin/sh`.
            'subprocess.run([str(SCRIPT)], env=os.environ)',
            'subprocess.run([SCRIPT, "arg"])',
            'subprocess.run([Path("ci") / "run.sh"])',
            'subprocess.run(["./gate.sh", "arg"])',
            'subprocess.Popen(["/repo/scripts/step"])',
            'argv = [str(SCRIPT), "x"]\nsubprocess.check_output(argv)',
            'subprocess.run(args=[SCRIPT])',
            # A shell behind `env`.
            'subprocess.run(["env", "bash", "-c", "x"])',
            'subprocess.run(["/usr/bin/env", "bash"])',
            'subprocess.run(["env", "-i", "sh", "-c", "x"])',
            # A shell by absolute path, matched by base name.
            'subprocess.run(["/usr/local/bin/bash", "-c", "x"])',
            'subprocess.run(["/usr/bin/dash", "x"])',
            'subprocess.run(["/opt/zsh/bin/zsh", "x"])',
            'BASH = shutil.which("/usr/bin/dash")',
            # The other ways to start a process.
            'os.execv("/bin/true", ["true"])',
            'os.execvp("true", ["true"])',
            'os.execl("/bin/true", "true")',
            'os.spawnl(os.P_WAIT, "/bin/true", "true")',
            'os.spawnvp(os.P_WAIT, "true", ["true"])',
            'os.posix_spawn("/bin/true", ["true"], {})',
            'os.posix_spawnp("true", ["true"], {})',
            'pty.spawn(["true"])',
            "asyncio.create_subprocess_exec('true')",
            "asyncio.create_subprocess_shell('true')",
            # The repository's Python with the host environment.
            'subprocess.run([sys.executable, "-I", str(SCRIPT)], env=os.environ)',
            'env = {"PATH": os.environ.get("PATH", "")}\nsubprocess.run([sys.executable, "x.py"], env=env)',
            'env = dict(os.environ)\nsubprocess.run([sys.executable, "-m", "m"], env=env)',
            'subprocess.run([sys.executable, "-m", "m"], env={**os.environ, "A": "b"})',
            # The call that starts bash with any environment, outside the launcher.
            'box._exec_bash(["-c", "x"], env=dict(os.environ))',
            'bash_launcher.BashSandbox()._exec_bash(["-c", "x"], env={})',
            'from tests.bash_launcher import _exec_bash',
            'run = _exec_bash',
            # A test telling the process guard to trust a real directory or a real shell.
            'process_guard.register_stub_dir("/usr/bin")',
            'register_stub_dir(directory)',
            'from tests.process_guard import register_stub_dir',
            'from tests.process_guard import launcher_call as mark',
            'with process_guard.launcher_call(path):\n    subprocess.run(argv)',
            'trust = process_guard.register_stub_dir',
        ):
            with self.subTest(source=source):
                self.assertTrue(_launches_outside_the_launcher(source), "a shell launch went unseen")

    def test_the_scan_names_what_it_found(self) -> None:
        # Each finding says which way it was seen, so a failure points at the cause.
        cases = {
            'subprocess.run([BASH, "-c", cmd])': "an argv that starts with BASH",
            'subprocess.run([str(SCRIPT)])': "which may be a script that opens with a shell shebang",
            'subprocess.run(["./gate.sh"])': "runs the file './gate.sh'",
            'subprocess.run(["env", "bash"])': "env starts 'bash'",
            'subprocess.run(["/usr/bin/dash"])': "an argv that starts with '/usr/bin/dash'",
            'os.execv("/bin/true", [])': "os.execv() starts a process outside the launcher",
            'pty.spawn(["true"])': "pty.spawn() starts a process outside the launcher",
            'subprocess.run([sys.executable, "x"], env=os.environ)': "with the host environment",
            'box._exec_bash([])': "reaches the launcher's private _exec_bash",
            'register_stub_dir("/usr/bin")': "uses the process guard's register_stub_dir",
            'with launcher_call(path):\n    pass': "uses the process guard's launcher_call",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                findings = _launches_outside_the_launcher(source)
                self.assertTrue(any(expected in finding for finding in findings), findings)

    def test_the_scan_leaves_alone_what_is_not_a_launch(self) -> None:
        for source in (
            'subprocess.run(["git", "status"])',
            'subprocess.run(["jq", "-r", program])',
            'blocks = fenced_blocks(doc(), "bash")',
            'self.assertEqual(step.get("shell"), "bash")',
            'subprocess.run(["git", "log"], shell=False)',
            'run_bash(["-c", body])',
            # Programs looked up by name, not scripts started by path.
            'subprocess.run([sys.executable, "-m", "ci_tools.cli", command], env=clean)',
            'subprocess.Popen([sys.executable, "-c", child])',
            'NODE = shutil.which("node")\nsubprocess.run([NODE, "-e", HARNESS], env=env)',
            'subprocess.run([*git, "commit", "-m", message])',
            'subprocess.run(command_for(tests), check=True)',
            # Host environment given to something that is not the repository's Python.
            'subprocess.run(["git", "status"], env=dict(os.environ))',
            'with BashSandbox() as box:\n    subprocess.run([sys.executable, "x"], env=box.env())',
            # The launcher through its public face, and names that only resemble a shell.
            'with BashSandbox() as box:\n    box.run(["-c", body], env={"A": "b"})',
            'argv = [hash_tool, "x"]',
            'argv = [shape, "x"]',
            'subprocess.run(["git", "-C", str(repo), "show", "sh"])',
            'subprocess.run(["env", "git", "status"])',
            'a = {"exec": 1}\nb = executable_path',
            'self.assertEqual(os.path.basename(name), "bash")',
        ):
            with self.subTest(source=source):
                self.assertEqual(_launches_outside_the_launcher(source), [])

    def test_only_the_launcher_itself_is_skipped_by_the_scan(self) -> None:
        # Exempt by exact path: a `bash_launcher.py` in a subdirectory, or a copy beside the
        # real one under another directory, is scanned like any other file.
        self.assertTrue(_is_the_launcher(TESTS_DIR / "bash_launcher.py"))
        for path in (
            TESTS_DIR / "e2e" / "bash_launcher.py",
            TESTS_DIR.parent / "bash_launcher.py",
            TESTS_DIR / "bash_launcher.py.bak",
            TESTS_DIR / "process_guard.py",
        ):
            with self.subTest(path=str(path)):
                self.assertFalse(_is_the_launcher(path))

    def test_the_process_guard_is_scanned_and_starts_nothing_on_its_own(self) -> None:
        # The hook's own file is not exempt: it reads and refuses process starts, and starts none.
        for name in ("process_guard.py", "conftest.py", "_guard/__init__.py"):
            with self.subTest(file=name):
                source = (TESTS_DIR / name).read_text(encoding="utf-8")
                self.assertEqual(_launches_outside_the_launcher(source), [])

    def test_the_launcher_is_the_only_file_that_looks_up_bash(self) -> None:
        # The scan skips bash_launcher.py by name, so what it holds is pinned here: it finds bash
        # and runs it, and nothing else in it starts a shell. The call that runs it is the
        # private method the scan flags in every other file.
        source = (TESTS_DIR / "bash_launcher.py").read_text(encoding="utf-8")
        self.assertCountEqual(
            [finding.split(": ", 1)[1] for finding in _shell_launches(source)],
            [
                "a lookup of 'bash'",
                "a lookup of 'bash'",
                "an argv that starts with BASH",
            ],
        )
        # Its two callers inside the sandbox: `tool_paths` and `run`.
        self.assertEqual(len(_private_launch_uses(source)), 2)
        # The one file that may tell the process guard to let something through: each name is
        # imported once and called once.
        self.assertEqual(len(_guard_switch_uses(source)), 4)


if __name__ == "__main__":
    unittest.main()
