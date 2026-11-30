"""
Script: tests/process_guard.py
What: A runtime backstop for the whole test process: no test can start a real container, signing or network tool, or a shell the launcher did not start.
Doing: Installs an audit hook that looks at every process the test process is about to start (`subprocess.Popen`, `os.system`, `os.exec*`, `os.posix_spawn*`, `pty.spawn`), works out which program would really run, and raises before anything executes. It also puts a directory of refusing stubs for every guarded tool first on the test process's own PATH. Importing this module installs both.
Why: The static scan in tests/test_bash_launcher.py cannot be made complete: every review finds another spelling (a renamed import, a plain string as argv, `executable=`, `timeout bash`). It also cannot see `ci_tools` code that a test forgot to mock, which would run a real `buildah`, `podman` or `skopeo` with the host PATH. A hook sees the process that is about to start, whatever the test code looks like.
Goal: Make "a test started a real tool" fail at the moment it would happen, under every way the suite is run, instead of depending on each test's author or reviewer to spot it.

Where it is installed, because the hook has to be in place before any test module is imported:

  * pytest, which is how CI runs the suite (and how tests/run_tests.py runs it): tests/conftest.py.
  * `python3 -m unittest discover -s tests`, with or without `-I`: tests/_guard/__init__.py.
    `unittest discover` imports packages in sorted order and `_guard` sorts before every other
    entry, so it is the first thing imported. Neither file imports this one by package name,
    because `tests` is not importable under `-I`; each loads it by path under the one name
    `tests.process_guard`, so every importer shares one hook and one set of state.
  * Any other route, such as `python3 -m unittest tests.test_x`: importing this module installs
    it, and tests/bash_launcher.py imports it, so a test module that imports the launcher or this
    module has the hook before its first test runs. tests/run_tests.py refuses its pytest-less
    fallback over a subdirectory of tests/, because `unittest discover -s tests/e2e` imports no
    tests/_guard. A test module that imports neither helper and is run on its own by module name
    is not covered; the tests that start a process check `is_installed()` first and fail.

What the hook refuses, for each process about to start. The program is `executable=` when
given, else `argv[0]`. A bare name is looked up on the PATH the child will get (its `env=`, else
this process's), a path is resolved through symlinks, and the wrappers in WRAPPERS (`env`,
`timeout`, `nice`, `stdbuf`, `nohup`, `setsid`, `ionice`) are looked through to the program they
start (`sudo` is a guarded tool, so only a stub of it is ever allowed, and the stub is the program):

  * A program whose name, or whose resolved file's name, is in GUARDED_TOOLS, unless the file it
    resolves to is inside a stub directory. A stub directory is one the launcher made for a
    sandbox that is still open, or the process-wide one this module makes. A tool that cannot be
    found is refused too: "not installed here" is not a reason to let a test call it.
  * A shell (`bash`, `sh`, `dash`, `zsh`, `ksh`), and a file whose first line is a shebang that
    names one, which is how a repository script starts a shell with no `bash` in the argv. The
    one exception is the call tests/bash_launcher.py makes, which marks itself with
    `launcher_call` for exactly the bash it found.
  * A script in this repository that is started through its shebang, whatever interpreter it
    names (`REPO_ROOT`). A test starts the interpreter itself, or runs the script through the
    launcher.
  * A program in UNFOLLOWED (`xargs`, `flock`, `chrt`, `taskset`, `unshare`, `script`,
    `systemd-run`, `busybox`, `run0`, `pkexec`, `doas`, `su`, `host-spawn`, `flatpak-spawn`,
    `distrobox-host-exec`, `chroot`, `nsenter`, `runuser`, `setpriv`, `distrobox`,
    `distrobox-enter`, `toolbox`), whatever it is given. Each starts another program as another user, on
    the host outside the toolbox, in a systemd unit, from a command string or its own applets, or
    from words this hook does not read, so the hook cannot tell what would run.
  * `shell=True` and `os.system`, which start `/bin/sh`. `subprocess.getoutput` and
    `getstatusoutput` are `shell=True`.
  * `sys.executable` (python3 is guarded, and a real one could run `ci_tools/sign_image.py`) unless
    the PATH the child gets resolves every other guarded tool to a stub.
  * `sys.executable -c CODE` unless CODE begins with CHILD_PROLOGUE, which installs this hook in
    the child before CODE runs. `python_c` builds that argv. Without it, CODE could start
    `/usr/bin/podman` by absolute path and nothing would see it.

How each way of starting a process reaches the hook. `subprocess`, `os.system`, `os.exec*` and
`os.posix_spawn*` raise their audit event in this process, before anything starts, so the
refusal is a ProcessRefused here. `pty.spawn` raises its own `pty.spawn` event before it forks,
and is refused here too. On Linux `os.spawn*` raises no event of its own: it forks, and the child
raises `os.exec`, so the refusal happens in the child, which exits 127, and the caller sees an
exit status of 127 rather than an exception. Nothing ran in either case.

Shared design with zfs-aurora-complex, where it keeps the same guard as `tests/subprocess_guard.py`
(#670). Both repositories take the stricter choice on each point where they differed:

  * The refusal is a BaseException, and a guard that cannot decide refuses, so the audit hook
    never raises an ordinary Exception that code under test could swallow.
  * A guarded tool that resolves to nothing is refused, and a stub directory is judged by the
    real path of the file, never by the name it was found under.
  * Only tests/bash_launcher.py may name the launcher's mark, and the mark allows one bash.
  * UNFOLLOWED is the same list in both: every program that starts another in a way the hook
    does not read.
  * A chain of wrappers deeper than MAX_WRAPPER_DEPTH (8), or a wrapper option the hook cannot
    read, is refused.
  * A repository script started through its shebang is refused, whatever interpreter it names.
  * The hook is installed from conftest.py, from tests/_guard/__init__.py and on import of the
    guard module or the launcher.

Where this copy is still stricter, and zfs-aurora-complex should take the same choice: it looks
through `python3 -c` children by their prologue (`python_c`), and it refuses `pty.spawn`.
Where zfs-aurora-complex is still stricter, and this copy should take the same choice: a guarded
tool found in the process-wide stub directory is refused there, where here its refusing stub
runs and exits 97; and `tests/e2e/__init__.py` installs the guard there too.

What it does not do, so no one reads it as more: a child Python started with a script or `-m`
has no hook of its own, so it is covered only by the PATH it gets (a guarded tool it starts by
name is a stub, one it starts by absolute path is not seen). The hook also cannot see a program a
repository script starts later, and it cannot see an in-process library call. None of the guarded
tools runs in-process, so the last does not matter here.

The error is a BaseException, not an Exception, on purpose. Code under test that wraps a
process start in `except Exception` (and the repository's own tools do) would otherwise turn the
refusal into an ordinary "the command failed" and let the test carry on.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import sys
import tempfile
import threading
import unittest
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

# Every container, signing, registry, network or privileged tool a step could call. Each one
# gets a stub in every sandbox: the test's own, or one that fails loudly. `python3` is on the
# list because a real one could run `ci_tools/sign_image.py`, which runs `cosign sign`; a test
# that runs the repository's own Python names it as a utility, and one that stubs it passes the
# stub. zfs-aurora-complex guards the same twelve tools.
GUARDED_TOOLS = (
    "buildah",
    "podman",
    "skopeo",
    "cosign",
    "docker",
    "oras",
    "gh",
    "sudo",
    "rpm-ostree",
    "bootc",
    "curl",
    "python3",
)

UNEXPECTED_EXIT = 97

# Matched on the base name of a path, so `/usr/local/bin/bash` and `/usr/bin/dash` count. A
# frozenset: a tuple of these would itself be an argv that starts with a shell, and the scan in
# tests/test_bash_launcher.py reads this file too.
SHELLS = frozenset({"bash", "sh", "dash", "zsh", "ksh"})

# Programs that start another program from their arguments, and that the hook looks through.
# `sudo` is not here: it is guarded, so a real one is refused outright and a stub of it is the
# program. zfs-aurora-complex looks through `setsid` and `ionice` too.
WRAPPERS = frozenset({"env", "timeout", "nice", "stdbuf", "nohup", "setsid", "ionice"})

# Programs that start another program in a way the hook does not follow, refused whatever they
# are given. `xargs` adds words it reads from stdin, `flock`, `script`, `su` and `busybox` take a
# command string or an applet, `chrt`, `taskset` and `unshare` take positional values and many
# options, `systemd-run` starts the program in a unit outside this process, `run0`, `pkexec`,
# `doas` and `su` start it as another user, and `host-spawn`, `flatpak-spawn` and
# `distrobox-host-exec` start it on the host, outside the toolbox, with the host's PATH, where no
# stub is. `chroot`, `nsenter`, `runuser`, `setpriv`, `distrobox`, `distrobox-enter` and `toolbox`
# do the same from another root, namespace, user or container. No test needs any of them, so
# refusing is cheaper than reading each one's options. zfs-aurora-complex refuses the same list.
UNFOLLOWED = frozenset(
    {
        "chroot",
        "distrobox",
        "distrobox-enter",
        "nsenter",
        "runuser",
        "setpriv",
        "toolbox",
        "xargs",
        "flock",
        "chrt",
        "taskset",
        "unshare",
        "script",
        "systemd-run",
        "busybox",
        "run0",
        "pkexec",
        "doas",
        "su",
        "host-spawn",
        "flatpak-spawn",
        "distrobox-host-exec",
    }
)

# The audit events that start a process. `subprocess.getoutput` and `os.popen` end in one of
# these. `pty.spawn` raises its own event before it forks. `os.spawn*` raises none on Linux; its
# forked child raises `os.exec`.
EVENTS = frozenset(
    {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "pty.spawn"}
)

# What `os.system` and `shell=True` run.
DEFAULT_INTERPRETER = "/bin/sh"

# How many wrappers deep the hook follows `env timeout nice ...` before it gives up and refuses.
MAX_WRAPPER_DEPTH = 8

# Per wrapper: the options that take a value and the options that do not. An option not listed
# here cannot be read, so the hook refuses rather than guess which word is the program.
_OPTIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "env": (
        frozenset({"-u", "--unset", "-C", "--chdir"}),
        frozenset({"-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}),
    ),
    "timeout": (
        frozenset({"-s", "--signal", "-k", "--kill-after"}),
        frozenset({"--foreground", "--preserve-status", "-v", "--verbose"}),
    ),
    "nice": (frozenset({"-n", "--adjustment"}), frozenset()),
    "stdbuf": (
        frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
        frozenset(),
    ),
    "nohup": (frozenset(), frozenset()),
    "setsid": (frozenset(), frozenset({"-c", "--ctty", "-f", "--fork", "-w", "--wait"})),
    "ionice": (
        frozenset(
            {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}
        ),
        frozenset({"-t", "--ignore"}),
    ),
}

# What a child Python started with `-c` runs before its own code: it loads this file by path
# under the one name `tests.process_guard`, which installs the hook in the child. The hook
# refuses `sys.executable -c CODE` unless CODE begins with exactly this.
_THIS_FILE = str(Path(__file__).resolve())
REPO_ROOT = str(Path(__file__).resolve().parent.parent)
CHILD_PROLOGUE = (
    "import importlib.util as _guard_util, sys as _guard_sys\n"
    "_guard_spec = _guard_util.spec_from_file_location(\n"
    f"    'tests.process_guard', {_THIS_FILE!r}\n"
    ")\n"
    "_guard_module = _guard_util.module_from_spec(_guard_spec)\n"
    "_guard_sys.modules['tests.process_guard'] = _guard_module\n"
    "_guard_spec.loader.exec_module(_guard_module)\n"
    "del _guard_util, _guard_sys, _guard_spec, _guard_module\n"
)


class ProcessRefused(BaseException):
    """A test, or code a test ran, tried to start a process this suite must not start."""


class _Unreadable(Exception):
    """A wrapper was given an option the hook cannot read."""


_lock = threading.Lock()
_stub_dirs: set[str] = set()
_launcher = threading.local()
_installed = False
_process_stub_dir: str | None = None


def unexpected_stub(tool: str) -> str:
    """The stub for a tool the step under test is not expected to call."""

    return f"#!/bin/sh\nprintf 'unexpected %s\\n' '{tool}' >&2\nexit {UNEXPECTED_EXIT}\n"


def python_c(code: str, *options: str) -> list[str]:
    """The argv that runs `code` in a child of this Python with the hook installed there first."""

    return [sys.executable, *options, "-c", CHILD_PROLOGUE + code]


def write_refusing_stubs(directory: str | os.PathLike[str]) -> None:
    """Put an executable stub for every guarded tool in `directory`."""

    for tool in GUARDED_TOOLS:
        path = Path(directory) / tool
        path.write_text(unexpected_stub(tool), encoding="utf-8")
        path.chmod(0o755)


# -- stub directories ------------------------------------------------------


def register_stub_dir(directory: str | os.PathLike[str]) -> None:
    """Treat a program inside `directory` as a stub the test wrote, so it may run."""

    with _lock:
        _stub_dirs.add(os.path.realpath(directory))


def unregister_stub_dir(directory: str | os.PathLike[str]) -> None:
    with _lock:
        _stub_dirs.discard(os.path.realpath(directory))


def stub_dirs() -> frozenset[str]:
    with _lock:
        return frozenset(_stub_dirs)


def _in_stub_dir(real_path: str) -> bool:
    return os.path.dirname(real_path) in stub_dirs()


def process_stub_dir() -> str | None:
    """The directory of refusing stubs first on this process's PATH, once installed."""

    return _process_stub_dir


def host_path() -> str:
    """This process's PATH without the guard's own stub directory, for finding real utilities."""

    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join(entry for entry in entries if entry != _process_stub_dir)


# -- the launcher's mark ---------------------------------------------------


@contextlib.contextmanager
def launcher_call(shell_path: str | os.PathLike[str]) -> Iterator[None]:
    """
    Mark the calling thread as inside tests/bash_launcher.py's one call that starts bash.

    Only the file `shell_path` resolves to may start as a shell while the mark is set; any
    other shell, or a script with a shell shebang, is still refused.
    """

    previous = getattr(_launcher, "shell", None)
    _launcher.shell = os.path.realpath(shell_path)
    try:
        yield
    finally:
        _launcher.shell = previous


# -- naming the test -------------------------------------------------------


def current_test() -> str:
    """The id of the test that is running, for the refusal message."""

    from_pytest = os.environ.get("PYTEST_CURRENT_TEST")
    if from_pytest:
        return from_pytest.rsplit(" ", 1)[0]
    frame = sys._getframe(1)
    while frame is not None:
        candidate = frame.f_locals.get("self")
        if isinstance(candidate, unittest.TestCase):
            return candidate.id()
        frame = frame.f_back
    return "(no test is running)"


# -- deciding --------------------------------------------------------------


def _text(value: object) -> str:
    return os.fsdecode(value)  # type: ignore[arg-type]


def _words(argv: object) -> list[str]:
    if isinstance(argv, (str, bytes, os.PathLike)):
        return [_text(argv)]
    return [_text(word) for word in argv]  # type: ignore[attr-defined]


def _environment(env: object) -> dict[str, str]:
    """The environment the child gets: what `env=` names, else this process's own."""

    source = os.environ if env is None else env
    return {_text(name): _text(value) for name, value in source.items()}  # type: ignore[attr-defined]


def _unpack(event: str, args: Sequence[object]) -> tuple[str, list[str], str | None, object]:
    """`(program, argv, cwd, env)` for an audit event, whatever shape it arrives in."""

    if event == "subprocess.Popen" and len(args) == 4:
        program, argv, cwd, env = args
    elif event == "os.system" and len(args) == 1:
        return DEFAULT_INTERPRETER, [], None, None
    elif event in ("os.exec", "os.posix_spawn") and len(args) == 3:
        program, argv, env = args
        cwd = None
    elif event == "pty.spawn" and len(args) == 1:
        argv = _words(args[0])
        return (argv[0] if argv else ""), argv, None, None
    else:
        raise ProcessRefused(
            f"the audit event {event} reached the process guard with {len(args)} arguments, a "
            "shape it does not know; refusing rather than guessing what would start"
        )
    words = _words(argv)
    return _text(program), words, None if cwd is None else _text(cwd), env


def _resolve(program: str, cwd: str | None, env: Mapping[str, str]) -> str | None:
    """The file `program` would run, through symlinks, or None when nothing is there to run."""

    if os.sep in program:
        path = program if os.path.isabs(program) else os.path.join(cwd or os.getcwd(), program)
        return os.path.realpath(path)
    found = shutil.which(program, path=os.pathsep.join(os.get_exec_path(dict(env))))
    return os.path.realpath(found) if found else None


def _shebang_interpreter(path: str) -> str | None:
    """The interpreter a script's first line names, or None for a binary or a file with no shebang."""

    if not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as handle:
            first = handle.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    words = os.fsdecode(first[2:]).split()
    if not words:
        return None
    interpreter = os.path.basename(words[0])
    if interpreter == "env":
        named = [word for word in words[1:] if not word.startswith("-") and "=" not in word]
        interpreter = os.path.basename(named[0]) if named else ""
    return interpreter


def _is_this_python(resolved: str) -> bool:
    return bool(sys.executable) and resolved == os.path.realpath(sys.executable)


def _python_code(argv: Sequence[str]) -> str | None:
    """The code `python ... -c CODE` runs, or None when it runs a script, a module or nothing."""

    index = 1
    while index < len(argv):
        word = argv[index]
        if word == "--" or word == "-" or not word.startswith("-"):
            return None
        if word.startswith("--"):
            index += 2 if word == "--check-hash-based-pycs" else 1
            continue
        letters = word[1:]
        for position, letter in enumerate(letters):
            if letter not in "cmWX":
                continue
            attached = letters[position + 1 :]
            if letter == "c":
                if attached:
                    return attached
                return argv[index + 1] if index + 1 < len(argv) else ""
            if letter == "m":
                return None
            if not attached:
                index += 1
            break
        index += 1
    return None


def _python_code_refusal(argv: Sequence[str]) -> str | None:
    """Why a child Python's `-c` code may not run, or None when it has none or installs the hook."""

    code = _python_code(argv)
    if code is None or code.startswith(CHILD_PROLOGUE):
        return None
    return (
        "it runs the repository's Python with -c code that does not install the process guard "
        "first, so a program that code starts by absolute path would not be seen; build the argv "
        "with process_guard.python_c"
    )


def _python_refusal(env: Mapping[str, str]) -> str | None:
    """Why the repository's Python may not run with `env`, or None when it may."""

    search = os.pathsep.join(os.get_exec_path(dict(env)))
    for tool in GUARDED_TOOLS:
        if tool == "python3":
            continue
        found = shutil.which(tool, path=search)
        if found and not _in_stub_dir(os.path.realpath(found)):
            return (
                f"it runs the repository's Python with a PATH on which {tool} is the real "
                f"{found}, so code in the child could run it; give the child the launcher's "
                "environment (BashSandbox.env)"
            )
    return None


def _judge(
    program: str,
    argv: Sequence[str],
    resolved: str | None,
    env: Mapping[str, str],
    launcher_shell: str | None,
) -> str | None:
    """Why `program` may not start, or None when it may. One program, wrappers not looked through."""

    if resolved is not None and _in_stub_dir(resolved):
        return None
    if resolved is not None and _is_this_python(resolved):
        return _python_refusal(env) or _python_code_refusal(argv)
    names = {os.path.basename(program)}
    if resolved is not None:
        names.add(os.path.basename(resolved))
    guarded = sorted(names & set(GUARDED_TOOLS))
    if guarded:
        where = f"resolves to {resolved}" if resolved else "is not on its PATH"
        return (
            f"{guarded[0]} is a container, signing or network tool and {where}, not to a stub "
            "directory; stub it in a BashSandbox"
        )
    if names & SHELLS:
        if launcher_shell is not None and resolved == launcher_shell:
            return None
        return "it starts a shell, which only tests/bash_launcher.py may do"
    unfollowed = sorted(names & UNFOLLOWED)
    if unfollowed:
        return (
            f"{unfollowed[0]} starts another program in a way the guard does not follow (as "
            "another user, on the host, in a systemd unit, or from words it does not read), so it "
            "cannot tell what would run"
        )
    if resolved is not None:
        interpreter = _shebang_interpreter(resolved)
        if interpreter in SHELLS:
            return f"{resolved} opens with a shebang that starts {interpreter}"
        if interpreter is not None and resolved.startswith(REPO_ROOT + os.sep):
            return (
                f"{resolved} is a script in this repository, started through its shebang "
                f"({interpreter or 'env'}); start the interpreter yourself"
            )
    return None


def _skip_options(wrapper: str, tokens: Sequence[str]) -> tuple[int, list[tuple[str, str]]]:
    """Where a wrapper's own options end, and the (option, value) pairs it took."""

    valued, plain = _OPTIONS[wrapper]
    taken: list[tuple[str, str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1, taken
        if not token.startswith("-") or token == "-":
            return index, taken
        if wrapper == "nice" and token.lstrip("-").isdigit():
            index += 1
        elif token.startswith("--"):
            option, equals, value = token.partition("=")
            if option in valued:
                if not equals:
                    value = tokens[index + 1] if index + 1 < len(tokens) else ""
                    index += 1
                taken.append((option, value))
                index += 1
            elif option in plain and not equals:
                index += 1
            else:
                raise _Unreadable(token)
        elif token[:2] in valued:
            if len(token) > 2:
                taken.append((token[:2], token[2:]))
            else:
                taken.append((token, tokens[index + 1] if index + 1 < len(tokens) else ""))
                index += 1
            index += 1
        elif all(f"-{letter}" in plain for letter in token[1:]):
            index += 1
        else:
            raise _Unreadable(token)
    return index, taken


def _unwrap(
    wrapper: str, tokens: Sequence[str], env: Mapping[str, str]
) -> tuple[list[str], dict[str, str]] | None:
    """The command a wrapper starts, with the environment it gives it, or None when it starts none."""

    index, taken = _skip_options(wrapper, tokens)
    environment = dict(env)
    if wrapper == "env":
        for option, value in taken:
            if option in ("-u", "--unset"):
                environment.pop(value, None)
        if any(option in ("-i", "--ignore-environment") for option in _plain_flags(tokens[:index])):
            environment = {}
        while index < len(tokens) and "=" in tokens[index] and not tokens[index].startswith("-"):
            name, _, value = tokens[index].partition("=")
            environment[name] = value
            index += 1
    elif wrapper == "timeout":
        index += 1
    command = list(tokens[index:])
    return (command, environment) if command else None


def _plain_flags(tokens: Sequence[str]) -> list[str]:
    """The flags among `env`'s leading options, `-iv` read as `-i -v`."""

    flags: list[str] = []
    for token in tokens:
        if token.startswith("--"):
            flags.append(token)
        elif token.startswith("-") and token != "-":
            flags.extend(f"-{letter}" for letter in token[1:])
    return flags


def _refusal(
    program: str,
    argv: list[str],
    cwd: str | None,
    env: Mapping[str, str],
    launcher_shell: str | None,
) -> str | None:
    for _ in range(MAX_WRAPPER_DEPTH):
        resolved = _resolve(program, cwd, env)
        reason = _judge(program, argv, resolved, env, launcher_shell)
        if reason is not None:
            return reason
        if resolved is not None and _in_stub_dir(resolved):
            return None
        given = os.path.basename(program)
        wrapper = given if given in WRAPPERS else os.path.basename(resolved or "")
        if wrapper not in WRAPPERS:
            return None
        try:
            unwrapped = _unwrap(wrapper, argv[1:], env)
        except _Unreadable as error:
            return (
                f"{wrapper} was given {error}, an option the guard cannot read, so it cannot "
                "tell which program would start"
            )
        if unwrapped is None:
            return None
        argv, env = unwrapped
        program = argv[0]
    return f"{MAX_WRAPPER_DEPTH} wrappers deep and still no program; refusing"


def check_launch(event: str, args: Sequence[object]) -> None:
    """Raise ProcessRefused unless the process `event` is about to start may run."""

    program, argv, cwd, env = _unpack(event, args)
    environment = _environment(env)
    reason = _refusal(program, argv, cwd, environment, getattr(_launcher, "shell", None))
    if reason is None:
        return
    shown = " ".join([program, *argv[1:4]])
    raise ProcessRefused(
        f"test {current_test()} tried to start `{shown}` ({event}): {reason}. A test starts a "
        "shell only through tests/bash_launcher.py, and reaches a container, signing or network "
        "tool only as a stub it wrote; see the testing section of CONTRIBUTING.md."
    )


def _audit(event: str, args: tuple) -> None:
    if event not in EVENTS:
        return
    try:
        check_launch(event, args)
    # Fail closed: a guard that cannot decide must not wave the start through, and an ordinary
    # Exception from here could be swallowed by the code under test.
    except Exception as error:  # noqa: BLE001
        raise ProcessRefused(
            f"the process guard could not decide ({type(error).__name__}: {error}); refusing "
            f"to start {event}"
        ) from error


# -- installing ------------------------------------------------------------


def is_installed() -> bool:
    return _installed


def install() -> None:
    """
    Put the refusing stubs first on this process's PATH and add the audit hook. Idempotent.

    Called when this module is imported, and again (doing nothing) from tests/conftest.py and
    tests/_guard/__init__.py before any test module is imported. An audit hook cannot be
    removed, so there is no uninstall.
    """

    global _installed, _process_stub_dir
    with _lock:
        if _installed:
            return
        _installed = True
    directory = os.path.realpath(tempfile.mkdtemp(prefix="test-process-guard-"))
    write_refusing_stubs(directory)
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    _process_stub_dir = directory
    # Not through register_stub_dir: tests/test_bash_launcher.py refuses that name, and
    # launcher_call, anywhere but tests/bash_launcher.py, and it reads this file too.
    with _lock:
        _stub_dirs.add(directory)
    current = os.environ.get("PATH")
    os.environ["PATH"] = f"{directory}{os.pathsep}{current}" if current else directory
    sys.addaudithook(_audit)


# Installed on import, so a test module that imports this module or tests/bash_launcher.py has
# the hook however it is run, `python3 -m unittest tests.test_x` included.
install()
