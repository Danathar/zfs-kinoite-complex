"""
Script: tests/test_action_build_native_image.py
What: Executes the two shell steps of .github/actions/build-native-image/action.yml -- the
akmods-cache announcement and the `buildah build` invocation that produces every image this
repository ships.
Doing: Extracts each step's `run:` body and `env:` block with PyYAML, resolves the block's
`${{ inputs.* }}` expressions the way GitHub resolves them (refusing any expression this
harness does not model), and runs the body under bash against a `buildah` stub that records
its argv one argument per line.
Why: This action is the single place where the base image, the akmods cache, the Homebrew
payload, the in-image signing policy and the seven provenance labels are turned into build
flags, and no tier executes it. tests/test_workflow_build_container.py text-matches workflow
YAML, tests/e2e/ dispatches `ci_tools.cli` commands rather than workflow steps, and
tests/check_coverage.py excludes composite actions from its manifest by design. A build that
lost `--tls-verify=true`, dropped `--format docker` without anyone deciding to,
built a different Containerfile, or silently stopped labelling the akmods cache digest it
consumed would ship a wrong or unprovenanced image with every existing test green.
Goal: Make a changed build contract fail here rather than on a booted machine, where the
symptom is an image that will not upgrade or whose provenance labels cannot be trusted.

The steps' text is executed rather than copied. A renamed or deleted step, or an input this
harness does not supply, fails loudly instead of leaving this file asserting nothing.

Nothing here builds a container. Every step runs through tests/bash_launcher.py, whose PATH is
a stub directory plus a few plain utilities and nothing else, so no real container tool is on
it. `buildah` has its own stub; `podman`, `skopeo`, `cosign` and the rest print
`unexpected <tool>` and fail, and the stub records which tool ran, so a build that quietly
moved to another tool fails here rather than pulling from ghcr.io.

PyYAML is not a pytest dependency; CI installs it by name (see .github/workflows/test.yml).
The import is guarded so the suite still runs under `python3 -m unittest discover -s tests`
with nothing installed, matching tests/test_action_publish_native_image.py.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.bash_launcher import BASE_UTILITIES, BashSandbox

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

from ci_tools.resolve_build_inputs import HELD_BASE_PACKAGE

REPO_ROOT = Path(__file__).resolve().parent.parent
ACTION_PATH = REPO_ROOT / ".github" / "actions" / "build-native-image" / "action.yml"

ANNOUNCE_STEP = "Show pinned akmods cache input"
BUILD_STEP = "Build image with buildah"

# The shell is started by tests/bash_launcher.py, which gives it a PATH of stubs plus the plain
# utilities in BASE_UTILITIES and proves every container tool resolves to a stub before the
# step runs. Only buildah is expected to be called; the others fail with `unexpected <tool>`.
CONTAINER_TOOLS = ("buildah", "podman", "skopeo", "cosign")

# One realistic set of `with:` values, matching what .github/workflows/build.yml passes: the
# base, akmods and brew refs arrive already digest-pinned by the preceding jobs.
IMAGE_NAME = "zfs-kinoite-complex"
IMAGE_TAG = "candidate-34266369977"
BASE_IMAGE = "ghcr.io/ublue-os/kinoite-main@sha256:" + "1" * 64
AKMODS_IMAGE = "ghcr.io/danathar/akmods-zfs@sha256:" + "2" * 64
BREW_IMAGE = "ghcr.io/homebrew/brew@sha256:" + "3" * 64
STABLE_SIGNAL_IMAGE = "ghcr.io/ublue-os/kinoite-main:stable"
STABLE_SIGNAL_DIGEST = "sha256:" + "4" * 64
AKMODS_UPSTREAM_REF = "5" * 40
ZFS_VERSION = "2.3.4"
KERNEL_HELD_FROM = "7.3.4-200.fc44.x86_64"
IMAGE_REPO = f"ghcr.io/danathar/{IMAGE_NAME}"
SIGNING_KEY_FILENAME = f"{IMAGE_NAME}.pub"

FULL_INPUTS = {
    "image_name": IMAGE_NAME,
    "image_tag": IMAGE_TAG,
    "base_image": BASE_IMAGE,
    "akmods_image": AKMODS_IMAGE,
    "brew_image": BREW_IMAGE,
    "akmods_upstream_ref": AKMODS_UPSTREAM_REF,
    "stable_signal_image": STABLE_SIGNAL_IMAGE,
    "stable_signal_digest": STABLE_SIGNAL_DIGEST,
    "zfs_version": ZFS_VERSION,
    "kernel_held_from": KERNEL_HELD_FROM,
    "image_repo": IMAGE_REPO,
    "signing_key_filename": SIGNING_KEY_FILENAME,
    # Not passed by a caller whose base is an upstream image; empty is the action's default.
    "registry_username": "",
    "registry_password": "",
}

# Records argv one argument per line so an empty-valued flag is visible as an empty element
# rather than vanishing into a joined string, then exits with $STUB_EXIT so a build failure
# can be modelled. The name it was called by goes to a log of its own, so the argv log keeps
# only the arguments and a swap to another tool is still visible.
STUB = r"""#!/bin/sh
printf '%s\n' "${0##*/}" >> "${STUB_TOOLS}"
previous=""
for arg in "$@"; do
  printf '%s\n' "${arg}" >> "${STUB_ARGV}"
  if [ "${previous}" = "--authfile" ]; then
    # The step deletes its auth file when it exits, so keep what buildah would have read.
    cp "${arg}" "${STUB_ARGV}.auth"
    stat -c '%a' "${arg}" > "${STUB_ARGV}.mode"
  fi
  previous="${arg}"
done
exit "${STUB_EXIT:-0}"
"""

INPUT_EXPRESSION = re.compile(r"^\$\{\{\s*inputs\.([A-Za-z0-9_]+)\s*\}\}$")


def _action() -> dict:
    return yaml.safe_load(ACTION_PATH.read_text(encoding="utf-8"))


def _step(name: str) -> dict:
    """
    Return the composite step called `name`.

    Located by name rather than by position: a step inserted above it must not silently move
    these tests onto different shell.
    """

    for step in _action()["runs"]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(
        f"build-native-image/action.yml has no step named {name!r}; this test executes that "
        "step's shell and cannot find it"
    )


def _step_body(name: str) -> str:
    body = _step(name).get("run")
    if not body:
        raise AssertionError(
            f"build-native-image/action.yml step {name!r} no longer has a `run:` body"
        )
    return body


def _step_env(name: str, inputs: dict[str, str]) -> dict[str, str]:
    """
    Resolve the step's own `env:` block against `inputs`.

    The environment the shell sees is built from the action's text, not from a copy of it, so
    a renamed environment variable or a newly wired input reaches the shell here exactly as it
    would on a runner. Any expression other than a bare `${{ inputs.NAME }}` is rejected: this
    harness cannot honestly claim to resolve `github.*`, `env.*` or a composed expression, and
    silently passing one through as a literal would make the test assert the wrong thing.
    """

    resolved: dict[str, str] = {}
    for key, raw in (_step(name).get("env") or {}).items():
        value = str(raw)
        match = INPUT_EXPRESSION.match(value.strip())
        if not match:
            raise AssertionError(
                f"build-native-image/action.yml step {name!r} sets {key}={value!r}; this test "
                "only resolves bare ${{ inputs.NAME }} expressions and must be taught the new "
                "one before it can keep executing this step"
            )
        input_name = match.group(1)
        if input_name not in inputs:
            raise AssertionError(
                f"build-native-image/action.yml step {name!r} reads inputs.{input_name}, which "
                "this test does not supply"
            )
        resolved[key] = inputs[input_name]
    return resolved


class Result:
    """What a step leaves behind: its exit status, its output, buildah's exact argv, and which tools ran."""

    def __init__(
        self,
        completed: subprocess.CompletedProcess,
        argv: list[str],
        auth: str | None = None,
        auth_mode: str | None = None,
        tool_paths: dict[str, str] | None = None,
        stub_dir: str = "",
        tools: list[str] | None = None,
    ):
        self.tool_paths = tool_paths or {}
        self.stub_dir = stub_dir
        self.tools = tools or []
        self.auth = auth
        self.auth_mode = auth_mode
        self.returncode = completed.returncode
        self.stdout = completed.stdout
        self.stderr = completed.stderr
        self.argv = argv

    def value_after(self, flag: str) -> list[str]:
        """Every value passed immediately after `flag`, in order."""

        return [self.argv[index + 1] for index, arg in enumerate(self.argv[:-1]) if arg == flag]


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class BuildActionStepTests(unittest.TestCase):
    """
    The image build, run as shell.

    Every case executes the action's own text with its `env:` block resolved the way GitHub
    resolves it.
    """

    def _run(
        self,
        step_name: str,
        *,
        inputs: dict[str, str] | None = None,
        stub_exit: int = 0,
    ) -> Result:
        supplied = dict(FULL_INPUTS)
        supplied.update(inputs or {})

        with tempfile.TemporaryDirectory() as tmp, BashSandbox(
            stubs={"buildah": STUB}, utilities=BASE_UTILITIES
        ) as box:
            root = Path(tmp)

            argv_log = root / "argv"
            argv_log.touch()
            tools_log = root / "tools"
            tools_log.touch()
            # The build runs in the repository checkout root on a runner, where ./Containerfile
            # exists; the stub never reads it, but the step's `-f ./Containerfile .` should be
            # exercised from a directory shaped like the real one.
            (root / "Containerfile").write_text("FROM scratch\n", encoding="utf-8")

            env = {
                "STUB_ARGV": str(argv_log),
                "STUB_TOOLS": str(tools_log),
                "STUB_EXIT": str(stub_exit),
            }
            env.update(_step_env(step_name, supplied))

            # The launcher proves every container tool resolves to a stub before the step runs.
            completed = box.run(["-c", _step_body(step_name)], env=env, cwd=tmp)
            tool_paths = box.tool_paths(box.env(env), CONTAINER_TOOLS)
            recorded = argv_log.read_text(encoding="utf-8").split("\n")
            # A trailing newline from the last recorded argument, not an empty argument.
            if recorded and recorded[-1] == "":
                recorded.pop()
            auth_file = Path(f"{argv_log}.auth")
            mode_file = Path(f"{argv_log}.mode")
            return Result(
                completed,
                recorded,
                auth_file.read_text(encoding="utf-8") if auth_file.exists() else None,
                mode_file.read_text(encoding="utf-8").strip() if mode_file.exists() else None,
                tool_paths,
                str(box.stub_dir),
                tools_log.read_text(encoding="utf-8").split(),
            )

    # -- the harness itself ------------------------------------------------

    def test_every_container_tool_resolves_to_its_stub(self) -> None:
        """
        A unit test must never reach a real container tool.

        The launcher's PATH holds only the stub directory and a few plain utilities, so a tool
        nobody stubbed is not found rather than found in /usr/bin. This pins that buildah,
        podman, skopeo and cosign each resolve to the stub of that name for the build step.
        """

        result = self._run(BUILD_STEP)

        self.assertEqual(
            result.tool_paths,
            {tool: f"{result.stub_dir}/{tool}" for tool in CONTAINER_TOOLS},
        )

    def test_the_build_runs_buildah_and_no_other_tool(self) -> None:
        """
        The tool that builds the image is part of the contract.

        The argv log records arguments only, so a build that moved from `buildah build` to
        `podman build` would keep every argument assertion below green. The stub logs the name
        it was called by, and podman, skopeo and cosign are stubs that fail when called.
        """

        result = self._run(BUILD_STEP)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.tools, ["buildah"])
        self.assertEqual(result.argv[0], "build")

    def test_a_build_that_moved_to_another_tool_fails(self) -> None:
        """
        The tools nobody is meant to call refuse to run, naming themselves.

        Run against a step body edited to call podman, so this proves the harness catches the
        swap the argv assertions cannot see.
        """

        with BashSandbox(stubs={"buildah": STUB}, utilities=BASE_UTILITIES) as box:
            body = _step_body(BUILD_STEP).replace("buildah build", "podman build")
            self.assertIn("podman build", body)
            completed = box.run(["-c", body], env=_step_env(BUILD_STEP, FULL_INPUTS))

        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("unexpected podman", completed.stderr)

    # -- the build contract ------------------------------------------------

    def test_buildah_receives_the_whole_documented_build_contract(self) -> None:
        """
        The full argv, pinned as one list.

        Each element is load-bearing and none is checked anywhere else in the suite:
        `--tls-verify=true` is what stops the digest-pinned base and akmods refs from being
        fetched over an unverified connection; `--format docker` is the Docker v2s2 manifest
        of the local image, which the rechunk step replaces before anything is published;
        `-f ./Containerfile` with a `.` context is what makes the build use this repository's
        recipe and tree. Asserting the list rather than a handful of substrings means a flag
        that is dropped, reordered onto the wrong value, or quietly added shows up here.
        """

        result = self._run(BUILD_STEP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.argv,
            [
                "build",
                "--tls-verify=true",
                "--format",
                "docker",
                "-f",
                "./Containerfile",
                "--build-arg",
                f"BASE_IMAGE={BASE_IMAGE}",
                "--build-arg",
                f"AKMODS_IMAGE={AKMODS_IMAGE}",
                "--build-arg",
                f"BREW_IMAGE={BREW_IMAGE}",
                "--build-arg",
                f"IMAGE_REPO={IMAGE_REPO}",
                "--build-arg",
                f"SIGNING_KEY_FILENAME={SIGNING_KEY_FILENAME}",
                "--label",
                f"org.zfs-kinoite-complex.akmods-ref={AKMODS_UPSTREAM_REF}",
                "--label",
                f"org.zfs-kinoite-complex.akmods-image={AKMODS_IMAGE}",
                "--label",
                f"org.zfs-kinoite-complex.base-image={BASE_IMAGE}",
                "--label",
                f"org.zfs-kinoite-complex.brew-image={BREW_IMAGE}",
                "--label",
                f"org.zfs-kinoite-complex.stable-signal-image={STABLE_SIGNAL_IMAGE}",
                "--label",
                f"org.zfs-kinoite-complex.stable-signal-digest={STABLE_SIGNAL_DIGEST}",
                "--label",
                f"org.zfs-kinoite-complex.zfs-version={ZFS_VERSION}",
                "--label",
                f"org.zfs-kinoite-complex.kernel-held-from={KERNEL_HELD_FROM}",
                "-t",
                f"{IMAGE_NAME}:{IMAGE_TAG}",
                ".",
            ],
        )

    def test_the_akmods_label_names_the_cache_the_build_actually_consumed(self) -> None:
        """
        `akmods-image` label and `AKMODS_IMAGE` build argument must be the same reference.

        The action's own comment designates this label the reliable provenance record --
        `akmods-ref` may name a commit that never touched the shipped modules on a cache-reuse
        build -- but it is only reliable while it reports the digest this build consumed. Two
        independent occurrences of the same shell variable can drift apart in a single edit,
        and nothing else in the suite compares them.
        """

        result = self._run(BUILD_STEP)
        consumed = [
            value.split("=", 1)[1]
            for value in result.value_after("--build-arg")
            if value.startswith("AKMODS_IMAGE=")
        ]
        labelled = [
            value.split("=", 1)[1]
            for value in result.value_after("--label")
            if value.startswith("org.zfs-kinoite-complex.akmods-image=")
        ]
        self.assertEqual(consumed, [AKMODS_IMAGE])
        self.assertEqual(labelled, consumed)

    def test_unset_provenance_inputs_still_emit_their_labels(self) -> None:
        """
        A caller that omits the optional inputs must still produce the same label set.

        .github/workflows/build-pr.yml passes neither `stable_signal_image` nor
        `stable_signal_digest`, so the action's `default: ""` is a real path, not a
        contrived one. Every label must still be emitted, with an empty value, so that the
        label set an image carries does not depend on which workflow built it: a consumer
        reading provenance off a pull request build should find the key and see it is empty, not have
        to distinguish "unset" from "this build never labelled it". Dropping a label whose
        value is often empty is the cheap-looking edit this guards, and the positional `-t` and
        context arguments are re-checked here because a label that vanishes takes the argument
        positions after it with it.
        """

        result = self._run(
            BUILD_STEP,
            inputs={
                "akmods_upstream_ref": "",
                "stable_signal_image": "",
                "stable_signal_digest": "",
                "zfs_version": "",
                "kernel_held_from": "",
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.value_after("--label"),
            [
                "org.zfs-kinoite-complex.akmods-ref=",
                f"org.zfs-kinoite-complex.akmods-image={AKMODS_IMAGE}",
                f"org.zfs-kinoite-complex.base-image={BASE_IMAGE}",
                f"org.zfs-kinoite-complex.brew-image={BREW_IMAGE}",
                "org.zfs-kinoite-complex.stable-signal-image=",
                "org.zfs-kinoite-complex.stable-signal-digest=",
                "org.zfs-kinoite-complex.zfs-version=",
                "org.zfs-kinoite-complex.kernel-held-from=",
            ],
        )
        # The positional arguments buildah reads by position, still where they belong.
        self.assertEqual(result.value_after("-t"), [f"{IMAGE_NAME}:{IMAGE_TAG}"])
        self.assertEqual(result.argv[-1], ".")

    def test_a_failed_build_fails_the_step(self) -> None:
        """
        `set -euo pipefail` in front of the only command in the body.

        buildah exiting non-zero has to stop the job here; a workflow that carried on would
        push, sign and promote whatever image happened to be in local storage from an earlier
        step or an earlier build of the same tag.
        """

        result = self._run(BUILD_STEP, stub_exit=1)
        self.assertNotEqual(result.returncode, 0)

    # -- input handling ----------------------------------------------------

    def test_no_step_interpolates_an_expression_into_its_shell(self) -> None:
        """
        Every `${{ }}` in this action stays in an `env:` block, never in a `run:` body.

        `image_tag` arrives as a workflow input, so it is text this action does not control. Expanded by the runner into the
        script text it would be shell source; read from the environment it is data. This is the
        static half of the guarantee, checked for every step so a step added later cannot
        reintroduce the pattern.
        """

        for step in _action()["runs"]["steps"]:
            body = step.get("run")
            if not body:
                continue
            self.assertNotIn(
                "${{",
                body,
                f"step {step.get('name')!r} interpolates a workflow expression directly into "
                "its shell; pass the value through the step's env: block instead",
            )

    def test_a_shell_metacharacter_in_a_tag_stays_one_literal_argument(self) -> None:
        """
        The dynamic half: a hostile-looking tag reaches buildah unexecuted and unsplit.

        Git allows `;`, `$` and `(` in a branch name, so a tag built from one can carry them.
        The value must arrive as a single argv element with its characters intact.
        """

        hostile = "branch;$(touch pwned)-tag"
        result = self._run(BUILD_STEP, inputs={"image_tag": hostile})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.value_after("-t"), [f"{IMAGE_NAME}:{hostile}"])
        # The command substitution reached buildah as text. Had the shell run it, the tag
        # would have been split at the `;` into a truncated `-t` value and a second command.
        self.assertNotIn("pwned", result.stdout + result.stderr)

    # -- the held-base copy ----------------------------------------

    HELD_BASE = f"ghcr.io/danathar/{HELD_BASE_PACKAGE}@sha256:" + "6" * 64

    def test_a_base_that_is_the_held_base_copy_is_read_with_an_auth_file(self) -> None:
        """
        The copy package is read with the token, so buildah's `FROM` gets it as a file.

        The file is for the copy's repository only, readable by its owner alone, and the token never
        appears in buildah's argv. The step removes the file when it exits.
        """

        result = self._run(
            BUILD_STEP,
            inputs={
                "base_image": self.HELD_BASE,
                "registry_username": "actor",
                "registry_password": "secret-token",
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.argv[:2], ["build", "--tls-verify=true"])
        self.assertEqual(result.argv[2], "--authfile")
        self.assertNotIn("secret-token", "\n".join(result.argv))
        auths = json.loads(result.auth)["auths"]
        # Keyed to the copy's repository, never to all of ghcr.io: buildah offers an auth entry to
        # every stage, and `FROM ghcr.io/ublue-os/brew@...` is another owner's image.
        held_repository = f"ghcr.io/danathar/{HELD_BASE_PACKAGE}"
        self.assertEqual(list(auths), [held_repository])
        self.assertEqual(
            base64.b64decode(auths[held_repository]["auth"]).decode(), "actor:secret-token"
        )
        self.assertEqual(result.auth_mode, "600")
        self.assertFalse(Path(result.argv[3]).exists(), "the auth file must not outlive the step")
        # The base reaches the Containerfile unchanged.
        self.assertIn(f"BASE_IMAGE={self.HELD_BASE}", result.argv)

    def test_an_upstream_base_is_pulled_anonymously_even_when_a_token_is_passed(self) -> None:
        for base in (BASE_IMAGE, "quay.io/fedora-ostree-desktops/kinoite@sha256:" + "6" * 64):
            with self.subTest(base=base):
                result = self._run(
                    BUILD_STEP,
                    inputs={
                        "base_image": base,
                        "registry_username": "actor",
                        "registry_password": "secret-token",
                    },
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("--authfile", result.argv)
                self.assertIsNone(result.auth)

    def test_the_held_base_copy_without_a_credential_fails_instead_of_going_anonymous(self) -> None:
        result = self._run(BUILD_STEP, inputs={"base_image": self.HELD_BASE})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.argv, [], "buildah must not run without the credential")
        self.assertIn("held-base copy", result.stderr)

    def test_the_copy_package_name_in_the_action_is_the_one_resolution_uses(self) -> None:
        self.assertIn(f'/{HELD_BASE_PACKAGE}"', _step_body(BUILD_STEP))

    def test_the_credential_is_encoded_before_the_file_is_written(self) -> None:
        # Inlined in printf's arguments, a failed encode would write an empty credential and
        # push on; in a variable first, `set -e` stops the step. The same form as
        # publish-native-image's.
        body = _step_body(BUILD_STEP)
        self.assertIn('encoded_credential="$(printf', body)
        self.assertNotIn('"$(printf \'%s:%s\'', body)

    # -- the announcement step ---------------------------------------------

    def test_the_announcement_names_the_pinned_cache_image(self) -> None:
        """
        The log line a maintainer reads to confirm which cache a build consumed.

        It is the only place the consumed akmods reference appears in the job log before the
        build starts, and it is what a bad-modules investigation greps for; an announcement
        that printed a different input, or an empty one, would send that investigation to the
        wrong cache.
        """

        result = self._run(ANNOUNCE_STEP)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(AKMODS_IMAGE, result.stdout)


if __name__ == "__main__":
    unittest.main()
