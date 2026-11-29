"""
Script: tests/bash_launcher.py
What: The one place a unit test starts bash, so no test can reach a real container, signing or network tool by accident.
Doing: Starts bash by absolute path with --norc --noprofile and stdin from /dev/null, in a fresh environment whose HOME and TMPDIR are temporary directories and whose PATH is a stub directory plus a directory of symlinks to a named handful of plain utilities, then refuses to run anything until every guarded tool resolves inside the stub directory.
Why: A test that runs a workflow step or a script through a plain `bash` inherits the developer's shell startup files, stdin and PATH. A `~/.bashrc` that puts /usr/bin first, or a tool with no stub that falls through to the real one, lets a unit test run a real `buildah build`, `cosign sign` or `gh` call, and nothing in the test says so.
Goal: Make "a test reached a real tool" impossible by construction rather than something each test file has to remember, and fail the test before the step runs if it ever would.

How a test uses it:

    with BashSandbox(stubs={"buildah": BUILDAH_STUB}, utilities=BASE_UTILITIES) as box:
        completed = box.run(["-c", step_body], env={"IMAGE_NAME": "x"}, cwd=tmp)

or, when the test has nothing to say about the sandbox afterwards, `run_bash(...)`.

What the sandbox guarantees, each pinned by tests/test_bash_launcher.py:

  * bash is started by absolute path, so PATH never decides which shell runs.
  * `--norc --noprofile` are always the first arguments, so a startup file in HOME is never
    read, whether the shell is interactive, a login shell or told it is on a network socket.
  * stdin is /dev/null unless the test supplies `input`, so a stdin that is a socket (which
    some bash builds treat as "a remote shell, read ~/.bashrc") is never inherited.
  * the environment is built from nothing: PATH, HOME and TMPDIR plus what the test passes.
    Nothing from os.environ reaches the step.
  * PATH is the stub directory and a directory of symlinks to the utilities the test names.
    There is no /usr/bin and no /bin on it, so a tool nobody stubbed is "command not found",
    never the real one.
  * every tool in GUARDED_TOOLS has a stub. One the test did not write prints
    `unexpected <tool>` and exits 97, so a step that starts calling a different tool fails.
  * before the step runs, every guarded or stubbed tool must resolve inside the stub
    directory. If one does not, the test fails and the step never starts.
  * the step starts in the sandbox's temporary HOME unless the test names a directory, never
    in the test process's own working directory, which is the repository checkout.
  * nothing but the arguments after the launch flags, the environment, the directory, the
    input and the timeout reaches `subprocess`, and the one call that starts bash is a private
    method of the sandbox, so a test cannot start bash with an environment of its own.
  * the sandbox's stub directory is registered with tests/process_guard.py while it is open, and
    the one call that starts bash is marked as the launcher's. That module's audit hook refuses
    every other shell, and every real guarded tool, anywhere in the test process.

A utility is a plain program the step body or a stub needs (`mktemp`, `base64`, `cat`). Naming
a real container or network tool as a utility is refused: those are stubbed. The one exception
is `python3`, which a test that runs the repository's own Python names as a utility; a test that
stubs `python3` leaves it out, or names it and passes the stub, and the stub wins.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Self

from tests.process_guard import (
    GUARDED_TOOLS,
    host_path,
    launcher_call,
    register_stub_dir,
    unexpected_stub,
    unregister_stub_dir,
)
# Re-exported: tests/test_bash_launcher.py reads the exit status from here.
from tests.process_guard import UNEXPECTED_EXIT as UNEXPECTED_EXIT

# Where plain utilities are looked for first, so a symlink points at the same program the
# runner's own /usr/bin would have supplied. The host PATH is the fallback for a program (a
# toolchain python3, say) that lives elsewhere.
LOOKUP_PATH = "/usr/bin:/bin"

# Absolute path of bash, or None when this machine has none. Tests that need it skip on None.
BASH: str | None = None
_found = shutil.which("bash", path=LOOKUP_PATH) or shutil.which("bash")
if _found:
    BASH = os.path.abspath(_found)

# The arguments every launch begins with. tests/test_bash_launcher.py fails if either goes.
LAUNCH_FLAGS = ("--norc", "--noprofile")

# GUARDED_TOOLS (every container, signing, registry, network or privileged tool a step could
# call), UNEXPECTED_EXIT and `unexpected_stub` live in tests/process_guard.py, which also holds the
# audit hook that refuses a real one anywhere in the test process. Each sandbox gives every
# guarded tool a stub: the test's own, or one that prints `unexpected <tool>` and fails.

# The only guarded tool a test may name as a utility and so run for real.
MAY_BE_REAL = frozenset({"python3"})

# What the step bodies and the stubs of the build and publish actions need and nothing more.
BASE_UTILITIES = ("mktemp", "rm", "base64", "cat", "cp", "stat", "basename", "tr")

# What .claude/hooks/gate-git-diff.sh runs besides bash builtins: it reads the tool call with
# `cat`, parses it with `jq`, resolves operands with `realpath`, asks `git` for the checkout's
# top level and bounds its own run with `timeout`. The tests that run that hook share this list
# so it cannot drift.
GATE_UTILITIES = ("cat", "git", "jq", "realpath", "timeout")


def _find_program(name: str) -> str | None:
    # The fallback is the host PATH minus the process guard's stub directory, which holds a
    # refusing `python3` that must never be what a utility symlink points at.
    found = shutil.which(name, path=LOOKUP_PATH) or shutil.which(name, path=host_path())
    return os.path.abspath(found) if found else None


class BashSandbox:
    """
    A stub directory, a utility directory and a HOME, made for one test and removed after it.

    Use it as a context manager. The directories live in a temporary directory of their own,
    not in the test's working directory, so a test that lists or counts what its working
    directory holds never sees the sandbox.
    """

    def __init__(
        self,
        *,
        stubs: Mapping[str, str] | None = None,
        utilities: Iterable[str] = (),
        optional_utilities: Iterable[str] = (),
    ):
        self._stubs = dict(stubs or {})
        self._utilities = tuple(dict.fromkeys(utilities))
        self._optional = tuple(dict.fromkeys(optional_utilities))
        self._real: frozenset[str] = frozenset()
        self._tmp: tempfile.TemporaryDirectory | None = None
        self.root = Path()
        self.stub_dir = Path()
        self.utility_dir = Path()
        self.home = Path()
        self.tmpdir = Path()

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> Self:
        if BASH is None:
            raise AssertionError("bash is not installed; this test cannot start a shell")
        named = set(self._utilities) | set(self._optional)
        refused = sorted(named & (set(GUARDED_TOOLS) - MAY_BE_REAL))
        if refused:
            raise AssertionError(
                f"{refused} are container or network tools; stub them instead of linking the real ones"
            )
        # A guarded tool the test links in for real, and did not also stub, has no stub of its own.
        self._real = frozenset(named & (MAY_BE_REAL - set(self._stubs)))
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.stub_dir = self.root / "stubs"
        self.utility_dir = self.root / "utilities"
        self.home = self.root / "home"
        self.tmpdir = self.root / "tmp"
        for directory in (self.stub_dir, self.utility_dir, self.home, self.tmpdir):
            directory.mkdir()

        scripts = {tool: unexpected_stub(tool) for tool in GUARDED_TOOLS if tool not in self._real}
        scripts.update(self._stubs)
        for tool, script in scripts.items():
            path = self.stub_dir / tool
            path.write_text(script, encoding="utf-8")
            path.chmod(0o755)

        missing = []
        for name in self._utilities:
            program = _find_program(name)
            if program is None:
                missing.append(name)
                continue
            (self.utility_dir / name).symlink_to(program)
        if missing:
            self._tmp.cleanup()
            raise AssertionError(f"utilities this test needs are not installed: {missing}")
        for name in self._optional:
            program = _find_program(name)
            if program is not None and not (self.utility_dir / name).exists():
                (self.utility_dir / name).symlink_to(program)
        # Tells the process guard that a program in this directory is a stub the test wrote.
        register_stub_dir(self.stub_dir)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._tmp is not None:
            unregister_stub_dir(self.stub_dir)
            self._tmp.cleanup()
            self._tmp = None

    # -- what the shell sees -----------------------------------------------

    @property
    def stubbed_tools(self) -> tuple[str, ...]:
        """Every tool that must resolve inside the stub directory before a step runs."""

        wanted = (*GUARDED_TOOLS, *self._stubs)
        return tuple(dict.fromkeys(tool for tool in wanted if tool not in self._real))

    def env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        """
        The whole environment of the shell: PATH, HOME and TMPDIR, then `extra`.

        `extra` may replace HOME or TMPDIR, but not PATH: a test that needs another program on
        the path names it as a utility.
        """

        extra = dict(extra or {})
        if "PATH" in extra:
            raise AssertionError("a test may not set PATH; name the programs it needs as utilities")
        env = {
            "PATH": f"{self.stub_dir}:{self.utility_dir}",
            "HOME": str(self.home),
            "TMPDIR": str(self.tmpdir),
        }
        env.update(extra)
        return env

    def tool_paths(self, env: Mapping[str, str], tools: Sequence[str] | None = None) -> dict[str, str]:
        """Where a shell started with `env` would find each tool (empty when it would not)."""

        names = tuple(tools) if tools is not None else self.stubbed_tools
        resolved = self._exec_bash(
            [
                "-c",
                'for tool in "$@"; do printf "%s=%s\\n" "${tool}" "$(command -v "${tool}")"; done',
                "resolve",
                *names,
            ],
            env=dict(env),
            cwd=self.home,
        )
        return dict(line.split("=", 1) for line in resolved.stdout.splitlines())

    def assert_stubbed(self, env: Mapping[str, str]) -> dict[str, str]:
        """Fail unless every guarded or stubbed tool resolves to its file in the stub directory."""

        expected = {tool: str(self.stub_dir / tool) for tool in self.stubbed_tools}
        found = self.tool_paths(env, self.stubbed_tools)
        if found != expected:
            raise AssertionError(
                "a container or network tool resolves outside the stub directory; refusing to "
                f"run the step. expected {expected}, found {found}"
            )
        return found

    def run(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        input: str | bytes | None = None,
        timeout: float = 60,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        """
        Run bash with `args` after the launch flags, once every guarded tool is proved stubbed.

        `args` is what follows `bash --norc --noprofile`: `["-c", body]`, `["-eo", "pipefail",
        script]` and so on.
        The shell starts in `cwd`, or in the sandbox's HOME when the test names none.
        """

        full_env = self.env(env)
        self.assert_stubbed(full_env)
        return self._exec_bash(args, env=full_env, cwd=cwd, input=input, timeout=timeout, text=text)

    def _exec_bash(
        self,
        args: Sequence[str],
        *,
        env: dict[str, str],
        cwd: str | os.PathLike[str] | None = None,
        input: str | bytes | None = None,
        timeout: float = 60,
        text: bool = True,
    ) -> subprocess.CompletedProcess:
        """
        The single subprocess call in the test suite that starts bash.

        It is private to the sandbox because it takes any `env`: `run` proves the guarded tools
        are stubbed under the environment it builds, and a call from outside would skip that.
        tests/test_bash_launcher.py fails on a reference to it from any other file. The step
        starts in the sandbox's HOME unless the caller names a directory.
        """

        if BASH is None:
            raise AssertionError("bash is not installed; this test cannot start a shell")
        kwargs: dict = {} if input is None else {"input": input}
        if input is None:
            kwargs["stdin"] = subprocess.DEVNULL
        # The process guard refuses every shell start in the test process except the one it is
        # told about here: this call, and only for the bash found above.
        with launcher_call(BASH):
            return subprocess.run(
                [BASH, *LAUNCH_FLAGS, *args],
                env=env,
                cwd=str(self.home if cwd is None else cwd),
                capture_output=True,
                text=text,
                timeout=timeout,
                check=False,
                **kwargs,
            )


def run_bash(
    args: Sequence[str],
    *,
    stubs: Mapping[str, str] | None = None,
    utilities: Iterable[str] = (),
    optional_utilities: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    input: str | bytes | None = None,
    timeout: float = 60,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """One launch in a sandbox the caller has no further use for."""

    with BashSandbox(stubs=stubs, utilities=utilities, optional_utilities=optional_utilities) as box:
        return box.run(args, env=env, cwd=cwd, input=input, timeout=timeout, text=text)
