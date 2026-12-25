"""
Script: tests/test_workflow_build_container.py
What: Guards how the privileged akmods build container is selected and that no image is
published without a signing key.
Doing: Reads the workflow files as text and asserts no run-time override exists and that
every hardcoded container literal matches the checked-in default.
Why: That container runs --privileged, as root, with `/` bind-mounted and a package-write
token, so whoever chooses it controls what the akmods cache contains -- and the final image
installs whatever RPMs that cache provides.
Goal: Make a re-introduced override, or a digest that silently drifts from ci/defaults.json,
fail here rather than in production.

Matches the workflow files as text rather than parsing them: most of these assertions do
not need a real YAML parse, and a substring check is the stronger statement when the
claim is "this string appears nowhere in the file".

Several of them are the exception, and none of those parses either. `packages: write` is
named in the header comment
that explains why it is *not* granted, and `allowed_bots` is discussed a few lines above
where it is set -- in each case the string a substring check would find is prose about the
setting rather than the setting, which is exactly the false green this file exists to
prevent. Those match against the source with whole-line comments stripped, through
`_without_comments` below.

No parser, and so no third-party import and no skip path: everything here comes from the
standard library, and every assertion runs under `python3 -m unittest discover -s tests`
with nothing installed. docs/reflections/2026-09-04-a-guard-that-guarded-nothing.md
records why that matters here -- the first version of the `packages:` assertion read the
header comment and concluded the permission was present, and the version after that parsed,
which made a security guard depend on a dependency nothing declares.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_bash_launcher():
    # Loaded by path, not `from tests.bash_launcher import ...`: this module must run under
    # `python3 -I -m unittest discover -s tests` with nothing installed, where `tests` is not
    # an importable package (docs/reflections/2026-09-04-a-guard-that-guarded-nothing.md).
    # The launcher itself imports only the standard library; tests/test_reflections_docs.py
    # holds it to that, so loading it here adds no dependency.
    spec = importlib.util.spec_from_file_location(
        "bash_launcher", Path(__file__).resolve().parent / "bash_launcher.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_bash_launcher = _load_bash_launcher()
BASE_UTILITIES = _bash_launcher.BASE_UTILITIES
BashSandbox = _bash_launcher.BashSandbox
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"

# The workflow whose jobs run the privileged akmods build container.
PRIVILEGED_CONTAINER_WORKFLOWS = ("build.yml",)

# Captures the rest of the line, not just non-whitespace: a GitHub expression
# like `${{ inputs.x || 'y' }}` contains spaces, and a pattern anchored on \S+
# would simply fail to match it -- silently passing the very case this is meant
# to catch.
CONTAINER_IMAGE_RE = re.compile(r"^\s*image:\s*(?P<image>.+?)\s*$", re.MULTILINE)


def _without_comments(text: str) -> str:
    """
    Return `text` with full-line comments removed.

    Only whole-line comments. A trailing comment after real YAML is left alone,
    because stripping one correctly means knowing whether the `#` is inside a
    quoted scalar -- which is parsing, and parsing is what this avoids.
    """

    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )


def _default_build_container() -> str:
    defaults = json.loads((REPO_ROOT / "ci" / "defaults.json").read_text(encoding="utf-8"))
    return defaults["DEFAULT_BUILD_CONTAINER_IMAGE"]


class BuildContainerSelectionTests(unittest.TestCase):
    def test_no_workflow_accepts_a_build_container_override(self) -> None:
        # A free-text workflow_dispatch input naming this image let anyone who
        # could dispatch the workflow run arbitrary code --privileged with `/`
        # mounted, then publish a cache that later trusted jobs sign, build
        # from, and promote. It cannot be validated inside the job either:
        # `container:` starts before any step runs, so a guard would execute
        # inside the container it was meant to gate. The only safe form is no
        # override at all.
        for name in sorted(p.name for p in [*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")]):
            text = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            self.assertNotIn(
                "build_container_image:",
                text,
                f"{name} declares a build-container override input; "
                "the build container must only be changeable by editing "
                "ci/defaults.json and the workflow literals in a reviewed PR.",
            )

    def test_privileged_container_image_is_never_expression_driven(self) -> None:
        for name in PRIVILEGED_CONTAINER_WORKFLOWS:
            text = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            for match in CONTAINER_IMAGE_RE.finditer(text):
                image = match.group("image")
                self.assertNotIn(
                    "${{",
                    image,
                    f"{name} selects a container image from an expression ({image}); "
                    "the privileged akmods container must be a fixed literal.",
                )

    def test_container_literals_match_the_checked_in_default(self) -> None:
        # A job's `container:` block cannot read step outputs, so it cannot read
        # ci/defaults.json and the literal is kept in sync by hand. Nothing
        # enforced that until this test: a drifted literal would mean the job
        # runs one image while the build-inputs manifest records another.
        expected = _default_build_container()
        self.assertIn("@sha256:", expected, "the default build container must be digest-pinned")

        for name in PRIVILEGED_CONTAINER_WORKFLOWS:
            text = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            devcontainer_images = [
                match.group("image")
                for match in CONTAINER_IMAGE_RE.finditer(text)
                if "devcontainer" in match.group("image")
            ]
            self.assertTrue(
                devcontainer_images,
                f"{name} no longer names the akmods build container; update this test "
                "if that job legitimately moved or was removed.",
            )
            for image in devcontainer_images:
                self.assertEqual(
                    image.strip("'\""),
                    expected,
                    f"{name} runs {image}, but ci/defaults.json says {expected}. "
                    "These must stay identical.",
                )


class PullRequestWorkflowTests(unittest.TestCase):
    def test_input_resolution_authenticates_github_api_requests(self) -> None:
        workflow = (WORKFLOW_DIR / "build-pr.yml").read_text(encoding="utf-8")
        step = workflow.split(
            "- name: Resolve inputs and verify shared akmods cache", 1
        )[1].split("        run: |", 1)[0]

        self.assertIn(
            "GITHUB_TOKEN: ${{ github.token }}",
            step,
            "PR input resolution fetches OpenZFS releases and must authenticate its "
            "api.github.com requests to avoid the shared-runner unauthenticated rate limit.",
        )


class PackageWriteRefTests(unittest.TestCase):
    """
    A job holding `packages: write` runs only on `main`.

    Any workflow with `workflow_dispatch` can be started against another ref, and then it
    runs that ref's code. A package-write token there can overwrite or delete registry
    tags. Each such job must either guard on `github.ref` itself, use the
    `production-signing` environment (restricted to `main` in repository settings), or
    need a job that guards on `github.ref`.
    """

    MAIN_GUARD = "github.ref == 'refs/heads/main'"

    @staticmethod
    def _jobs(text: str) -> dict[str, str]:
        # Jobs are the two-space-indented keys under the top-level `jobs:` key; each
        # body runs to the next one. Comments are stripped first so a commented-out
        # line cannot count as a guard.
        body = _without_comments(text).split("\njobs:\n", 1)[1]
        parts = re.split(r"^  ([A-Za-z0-9_-]+):[ \t]*$", body, flags=re.MULTILINE)
        return dict(zip(parts[1::2], parts[2::2]))

    @staticmethod
    def _needs(job: str) -> list[str]:
        inline = re.search(r"^    needs:[ \t]*(\S.*)$", job, re.MULTILINE)
        if inline:
            return [name.strip() for name in inline.group(1).strip("[]").split(",")]
        block = re.search(r"^    needs:[ \t]*\n((?:      - .*\n)+)", job, re.MULTILINE)
        return re.findall(r"^      - (\S+)", block.group(1), re.MULTILINE) if block else []

    def test_every_package_writer_is_bound_to_main(self) -> None:
        checked = 0
        paths = sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")])
        for path in paths:
            text = path.read_text(encoding="utf-8")
            if "\njobs:\n" not in text:
                continue
            jobs = self._jobs(text)
            guarded = {
                name
                for name, job in jobs.items()
                if re.search(rf"^    if:[ \t]*{re.escape(self.MAIN_GUARD)}", job, re.MULTILINE)
            }
            for name, job in jobs.items():
                if not re.search(r"^      packages:[ \t]*write[ \t]*$", job, re.MULTILINE):
                    continue
                checked += 1
                with self.subTest(workflow=path.name, job=name):
                    self.assertTrue(
                        name in guarded
                        or re.search(r"^    environment:[ \t]*production-signing[ \t]*$", job, re.MULTILINE)
                        or any(need in guarded for need in self._needs(job)),
                        f"{path.name}:{name} holds packages: write but nothing binds it to main",
                    )
        # build.yml has five package-write jobs and prune-registry.yml one.
        self.assertEqual(checked, 6, "the scan found a different number of package-write jobs")


class SigningIsolationTests(unittest.TestCase):
    """
    Only code-owned code runs where the signing key is (#454).

    The key reaches a job only through the `production-signing` environment. In such
    a job the only local action allowed is the code-owned install-signing-tools, and
    the only Python allowed is `python3 -I ci_tools/sign_image.py`, which imports
    nothing outside the standard library (tests/test_sign_image.py). `python3 -m
    ci_tools.cli` would load every module the CLI imports into the key's process,
    and any other local action is code the owner does not have to approve.
    """

    SIGNING_JOBS = frozenset({"sign-akmods-cache", "sign-candidate-image"})
    ALLOWED_LOCAL_ACTION = "./.github/actions/install-signing-tools"

    def setUp(self) -> None:
        self.jobs = PackageWriteRefTests._jobs((WORKFLOW_DIR / "build.yml").read_text(encoding="utf-8"))

    def test_exactly_the_two_signing_jobs_use_the_environment(self) -> None:
        declared = {
            name
            for name, job in self.jobs.items()
            if re.search(r"^    environment:[ \t]*production-signing[ \t]*$", job, re.MULTILINE)
        }
        self.assertEqual(declared, self.SIGNING_JOBS)

    def test_signing_jobs_run_no_other_local_action(self) -> None:
        for name in self.SIGNING_JOBS:
            local = set(re.findall(r"uses:[ \t]*(\./\S+)", self.jobs[name]))
            with self.subTest(job=name):
                self.assertEqual(local, {self.ALLOWED_LOCAL_ACTION})

    def test_signing_jobs_run_python_only_as_the_isolated_signer(self) -> None:
        for name in self.SIGNING_JOBS:
            python_lines = [
                line.strip() for line in self.jobs[name].splitlines() if re.search(r"\bpython", line)
            ]
            with self.subTest(job=name):
                self.assertTrue(python_lines, "the signing job no longer calls the signer")
                for line in python_lines:
                    self.assertTrue(
                        line.endswith("python3 -I ci_tools/sign_image.py"),
                        f"{name} runs Python other than the isolated signer: {line}",
                    )

    def test_the_key_is_referenced_only_in_the_signing_jobs(self) -> None:
        for path in sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")]):
            text = path.read_text(encoding="utf-8")
            if "\njobs:\n" not in text:
                continue
            for name, job in PackageWriteRefTests._jobs(text).items():
                if path.name == "build.yml" and name in self.SIGNING_JOBS:
                    continue
                with self.subTest(workflow=path.name, job=name):
                    self.assertNotIn("SIGNING_SECRET", job)

    def test_the_allowed_local_action_calls_no_repository_code(self) -> None:
        action = (REPO_ROOT / ".github" / "actions" / "install-signing-tools" / "action.yml").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("uses: ./", action)
        self.assertNotIn("python", action)


class SigningTargetTests(unittest.TestCase):
    """
    The signing jobs decide where to sign and which tag to move from code-owned inputs.

    build-zfs-akmods and build-candidate-image run code nobody has to approve. If the
    signing jobs took a repository or a tag from their outputs, a forged output could
    sign another package or point `latest` at an image with `promote_to_stable=false`.
    These run the steps' own shell, from the repository root, with forged inputs.
    """

    SHA = "0123456789abcdef0123456789abcdef01234567"

    @staticmethod
    def _step_script(name: str) -> str:
        text = (WORKFLOW_DIR / "build.yml").read_text(encoding="utf-8")
        step = text.split(f"name: {name}\n", 1)[1]
        body = step.split("        run: |\n", 1)[1]
        lines = []
        for line in body.splitlines():
            if line and not line.startswith("          "):
                break
            lines.append(line)
        return textwrap.dedent("\n".join(lines))

    def _run(self, name: str, env: dict[str, str]) -> tuple[subprocess.CompletedProcess[str], Path]:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        temp = Path(holder.name)
        # python3 is a stub here: the signing step must reach `sign_image.py` only through it,
        # so a real interpreter would run a real `cosign sign`. jq is the one real program the
        # steps read ci/defaults.json with.
        python_stub = '#!/bin/bash\nprintf "%s" "${IMAGE_REPO}" > "${STUB_SEEN}"\n'
        output = temp / "github_output"
        full_env = {
            "GITHUB_REPOSITORY_OWNER": "Danathar",
            "GITHUB_SHA": self.SHA,
            "GITHUB_RUN_ID": "42",
            "GITHUB_OUTPUT": str(output),
            "STUB_SEEN": str(temp / "seen"),
            **env,
        }
        with BashSandbox(stubs={"python3": python_stub}, utilities=("jq",)) as box:
            result = box.run(["-c", self._step_script(name)], cwd=REPO_ROOT, env=full_env)
        return result, temp

    def test_the_candidate_target_comes_from_owned_inputs(self) -> None:
        # The shape ci_tools/tagging_context.py's build_candidate_tag gives; this file
        # imports nothing from the repository, so tests/test_tagging_context.py holds
        # the step to that function.
        expected_tag = f"candidate-{self.SHA[:7]}-44"
        result, temp = self._run(
            "Work out what to sign", {"FEDORA_VERSION": "44", "REPORTED_CANDIDATE_TAG": expected_tag}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (temp / "github_output").read_text(encoding="utf-8").splitlines(),
            [
                "image_repo=ghcr.io/danathar/zfs-kinoite-complex",
                f"candidate_tag={expected_tag}",
                f"transient_tag={expected_tag}-unsigned-42",
            ],
        )

    def test_a_forged_candidate_tag_or_fedora_version_is_refused(self) -> None:
        good_tag = f"candidate-{self.SHA[:7]}-44"
        injected = "\nimage_repo=ghcr.io/someone/zfs-kinoite-complex"
        for fedora, reported in (
            ("44", "latest"),
            ("44", "stable-1-abc"),
            ("44;latest", good_tag),
            ("", good_tag),
            # Both outputs come from jobs nobody has to approve, so a forger can
            # make the reported tag agree with a bad Fedora version. The number
            # check alone must refuse these, including a second GITHUB_OUTPUT line.
            ("44;latest", f"{good_tag};latest"),
            (f"44{injected}", f"{good_tag}{injected}"),
        ):
            with self.subTest(fedora=fedora, reported=reported):
                result, temp = self._run(
                    "Work out what to sign", {"FEDORA_VERSION": fedora, "REPORTED_CANDIDATE_TAG": reported}
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn("Refusing to sign", result.stderr)
                self.assertFalse((temp / "github_output").exists())

    def test_the_akmods_repository_comes_from_defaults_not_the_build_job(self) -> None:
        signed = {"IMAGE_DIGEST": "sha256:" + "0" * 64, "COSIGN_PRIVATE_KEY": "k"}
        result, temp = self._run(
            "Sign shared akmods cache image",
            {"AKMODS_IMAGE": "ghcr.io/danathar/zfs-kinoite-complex-akmods:main-44", **signed},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((temp / "seen").read_text(encoding="utf-8"), "ghcr.io/danathar/zfs-kinoite-complex-akmods")

        for forged in ("ghcr.io/danathar/zfs-kinoite-complex:main-44", "ghcr.io/someone/zfs-kinoite-complex-akmods:main-44"):
            with self.subTest(forged=forged):
                result, temp = self._run("Sign shared akmods cache image", {"AKMODS_IMAGE": forged, **signed})
                self.assertEqual(result.returncode, 1)
                self.assertIn("Refusing to sign", result.stderr)
                self.assertFalse((temp / "seen").exists(), "the signer ran on a forged repository")


class SigningJobWiringTests(unittest.TestCase):
    """
    Every step of sign-candidate-image uses the target the job worked out itself.

    SigningTargetTests runs "Work out what to sign" in isolation, and
    tests/test_action_publish_native_image.py runs the confirm and promote steps with
    their env supplied by hand. Neither is worth anything if a later step reads the
    repository or the tag from build-candidate-image instead of from `steps.target`,
    so these pin each step's inputs and the outputs the job takes from other jobs at all.
    """

    def setUp(self) -> None:
        self.jobs = PackageWriteRefTests._jobs((WORKFLOW_DIR / "build.yml").read_text(encoding="utf-8"))
        self.job = self.jobs["sign-candidate-image"]

    def _step_env(self, name: str) -> dict[str, str]:
        step = self.job.split(f"name: {name}\n", 1)[1]
        block = re.search(r"^        env:\n((?:          \S.*\n)+)", step, re.MULTILINE)
        self.assertIsNotNone(block, f"{name} has no env block")
        assert block is not None
        pairs = (line.strip().split(": ", 1) for line in block.group(1).splitlines())
        return {key: value for key, value in pairs}

    def test_only_the_digest_fedora_version_and_reported_tag_come_from_other_jobs(self) -> None:
        refs = re.findall(r"needs\.([\w-]+)\.outputs\.([\w-]+)", self.job)
        self.assertEqual(
            set(refs),
            {
                ("build-zfs-akmods", "fedora_version"),
                ("build-candidate-image", "candidate_tag"),
                ("build-candidate-image", "digest"),
            },
        )
        # The reported tag is only ever cross-checked, never used.
        self.assertEqual(refs.count(("build-candidate-image", "candidate_tag")), 1)
        self.assertEqual(
            self._step_env("Work out what to sign")["REPORTED_CANDIDATE_TAG"],
            "${{ needs.build-candidate-image.outputs.candidate_tag }}",
        )

    def test_each_step_after_the_target_uses_the_target(self) -> None:
        repo = "${{ steps.target.outputs.image_repo }}"
        digest = "${{ needs.build-candidate-image.outputs.digest }}"
        expected = {
            "Confirm the pushed digest": {
                "IMAGE_REPO": repo,
                "TRANSIENT_TAG": "${{ steps.target.outputs.transient_tag }}",
                "IMAGE_DIGEST": digest,
            },
            "Sign candidate image": {
                "IMAGE_REPO": repo,
                "IMAGE_DIGEST": digest,
                "COSIGN_PRIVATE_KEY": "${{ secrets.SIGNING_SECRET }}",
            },
            "Point the candidate tag at the signed digest": {
                "IMAGE_REPO": repo,
                "CANDIDATE_TAG": "${{ steps.target.outputs.candidate_tag }}",
                "IMAGE_DIGEST": digest,
            },
        }
        for name, env in expected.items():
            with self.subTest(step=name):
                self.assertEqual(self._step_env(name), env)

    def test_the_digest_is_confirmed_before_it_is_signed_and_signed_before_the_tag_moves(self) -> None:
        order = [
            self.job.index(f"name: {name}\n")
            for name in (
                "Work out what to sign",
                "Confirm the pushed digest",
                "Sign candidate image",
                "Point the candidate tag at the signed digest",
            )
        ]
        self.assertEqual(order, sorted(order))

    def test_promotion_is_given_the_digest_this_run_signed(self) -> None:
        # promote_stable.py refuses when the candidate tag no longer resolves to
        # this digest; without it a re-run of an older run's promotion would
        # publish whatever image another run of the same commit tagged.
        step = self.jobs["promote-stable"].split(
            "name: Promote candidate image to latest and audit tags\n", 1
        )[1]
        self.assertIn("CANDIDATE_DIGEST: ${{ needs.build-candidate-image.outputs.digest }}\n", step)


class StableSignalLabelWiringTests(unittest.TestCase):
    """
    The stable-signal digest an image records is the digest of the base it was built from.

    The scheduled gate skips when that label equals the live upstream digest. A lock-file replay
    builds from an older base, so recording the live digest there would tell the gate that
    `latest` is up to date when it is not.
    """

    # The two shapes this input may take: one value, or a value for a replay and one otherwise.
    EXPRESSION = re.compile(r"(?:(\S+) == 'true' && (\S+) \|\| )?(\S+)")

    def _recorded_digest(self, values: dict[str, str]) -> str:
        """Work out the `stable_signal_digest` that build-candidate-image passes on."""
        jobs = PackageWriteRefTests._jobs((WORKFLOW_DIR / "build.yml").read_text(encoding="utf-8"))
        lines = re.findall(
            r"^          stable_signal_digest: \$\{\{ (.+) \}\}$",
            jobs["build-candidate-image"],
            re.MULTILINE,
        )
        self.assertEqual(len(lines), 1, lines)
        match = self.EXPRESSION.fullmatch(lines[0])
        self.assertIsNotNone(match, f"unexpected expression: {lines[0]}")
        assert match is not None
        condition, when_true, otherwise = match.groups()
        if condition is not None and values[condition] == "true" and values[when_true]:
            return values[when_true]
        return values[otherwise]

    def _values(self, *, use_input_lock: str, base: str) -> dict[str, str]:
        return {
            "needs.preflight.outputs.stable_signal_digest": "sha256:live",
            "needs.build-zfs-akmods.outputs.use_input_lock": use_input_lock,
            "needs.build-zfs-akmods.outputs.base_image_digest": base,
        }

    def test_a_replay_records_the_base_it_was_built_from(self) -> None:
        values = self._values(use_input_lock="true", base="sha256:older")
        self.assertEqual(self._recorded_digest(values), "sha256:older")

    def test_an_ordinary_build_records_the_live_signal(self) -> None:
        values = self._values(use_input_lock="false", base="sha256:live")
        self.assertEqual(self._recorded_digest(values), "sha256:live")


class ProductionSigningTests(unittest.TestCase):
    """
    The production path signs everything it publishes.

    The production signing key is scoped to a main-only environment. Everything
    here pins the consequences: the signing jobs declare that environment, the
    publish action only pushes, and the shared akmods cache cannot be rebuilt by
    a caller that denies it.
    """

    def test_main_signing_jobs_declare_the_environment(self) -> None:
        # Creating the environment in repository settings gates nothing on its
        # own; the jobs must declare it. (This exact settings-only mistake was
        # caught in review of the runtime-validation proposal.)
        text = (WORKFLOW_DIR / "build.yml").read_text(encoding="utf-8")
        for job in ("sign-candidate-image:", "sign-akmods-cache:"):
            block = text.split(f"\n  {job}\n", 1)[1]
            block = re.split(r"\n  [a-z][a-z0-9-]*:\n", block)[0]
            self.assertIn(
                "environment: production-signing",
                block.split("\n    steps:")[0],
                f"{job.rstrip(':')} must declare the production-signing environment; "
                "without it the secret stays reachable from any ref once the "
                "repository-level copy is removed, or signing silently breaks.",
            )

    def test_publish_action_holds_no_key(self) -> None:
        # The action that runs in the unsigned build job must not accept a key at
        # all; signing happens only in the isolated signing job.
        action = (
            REPO_ROOT / ".github" / "actions" / "publish-native-image" / "action.yml"
        ).read_text(encoding="utf-8")
        self.assertNotIn("cosign_private_key", action)
        self.assertNotIn("sign_image", action)

    def test_publish_action_pushes_without_the_token_in_argv(self) -> None:
        # Gotcha 6 in docs/signing-and-bootc.md: `/proc/<pid>/cmdline` is mode
        # 0444, so `podman push --creds USER:TOKEN` shows the token to every uid
        # on the runner while the push runs. Runs the step's own shell with a
        # stub podman and checks what podman was actually handed: no token in
        # argv, and an `--authfile` that is 0600 and really carries the
        # credential, so a step that silently stopped authenticating fails too.
        action = (
            REPO_ROOT / ".github" / "actions" / "publish-native-image" / "action.yml"
        ).read_text(encoding="utf-8")
        step = action.split("name: Push transient tag with podman", 1)[1]
        body = step.split("      run: |\n", 1)[1].split("\n\n", 1)[0]
        script = textwrap.dedent(body)
        token = "ghs_not-a-real-token"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            seen = root / "seen"
            stub = (
                "#!/bin/bash\n"
                'printf "%s\\n" "$@" > "${STUB_SEEN}.argv"\n'
                'prev=""\n'
                'for arg in "$@"; do\n'
                '  if [ "${prev}" = "--authfile" ]; then\n'
                '    stat -c "%a" "${arg}" > "${STUB_SEEN}.mode"\n'
                '    cat "${arg}" > "${STUB_SEEN}.auth"\n'
                "  fi\n"
                '  if [ "${prev}" = "--digestfile" ]; then\n'
                '    printf "sha256:%064d" 0 > "${arg}"\n'
                "  fi\n"
                "  prev=${arg}\n"
                "done\n"
            )
            env = {
                "HOME": str(root),
                "TMPDIR": str(root),
                "STUB_SEEN": str(seen),
                "IMAGE_REGISTRY": "ghcr.io/example",
                "IMAGE_NAME": "image",
                "TRANSIENT_IMAGE_TAG": "latest-unsigned-1",
                "REGISTRY_USER": "actor",
                "REGISTRY_PASSWORD": token,
                "GITHUB_OUTPUT": str(root / "github_output"),
            }
            with BashSandbox(stubs={"podman": stub}, utilities=BASE_UTILITIES) as box:
                completed = box.run(["-c", script], env=env)
            self.assertEqual(completed.returncode, 0, completed.stderr)

            argv = Path(f"{seen}.argv").read_text(encoding="utf-8")
            self.assertNotIn(token, argv)
            self.assertNotIn("--creds", argv)
            self.assertIn("--authfile", argv)
            self.assertEqual(Path(f"{seen}.mode").read_text(encoding="utf-8").strip(), "600")
            auths = json.loads(Path(f"{seen}.auth").read_text(encoding="utf-8"))["auths"]
            self.assertEqual(
                auths,
                {"ghcr.io": {"auth": base64.b64encode(f"actor:{token}".encode()).decode()}},
            )
            # The temporary directory holding the credential is gone afterwards.
            self.assertEqual([path for path in root.iterdir() if path.name.startswith("tmp")], [])
            self.assertNotIn(token, completed.stdout + completed.stderr)
            # The digest podman reported is what the signing job will sign.
            self.assertEqual(
                (root / "github_output").read_text(encoding="utf-8").splitlines(),
                ["transient_tag=latest-unsigned-1", "digest=sha256:" + "0" * 64],
            )

    def test_prepare_action_supports_denying_cache_rebuild(self) -> None:
        action = (
            REPO_ROOT / ".github" / "actions" / "prepare-main-akmods" / "action.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("allow_cache_rebuild:", action)
        # The guard must fail the run rather than silently skipping the rebuild,
        # which would leave the caller believing a usable cache exists.
        self.assertIn("Refuse to refresh the shared akmods cache", action)


class AgentWorkflowIsolationTests(unittest.TestCase):
    """
    What .github/workflows/ai-fix.yml is allowed to reach.

    That workflow hands write access to an agent started from a label or a
    comment. docs/SECURITY-AI.md sets out what it may and may not do; these
    assertions are the mechanical half, so a later edit that quietly widens it
    fails here rather than in a registry.
    """

    def _agent_workflow(self) -> str:
        return (WORKFLOW_DIR / "ai-fix.yml").read_text(encoding="utf-8")

    def test_agent_workflow_never_references_the_signing_secret(self) -> None:
        # `secrets.SIGNING_SECRET`, not the bare name: the workflow's own header
        # explains why it has no access to the key, so the bare string appears
        # in a comment and always will.
        self.assertNotIn("secrets.SIGNING_SECRET", self._agent_workflow())

    def test_agent_workflow_cannot_push_an_image(self) -> None:
        """
        `packages: write` is what a GHCR push needs.

        Its absence is why `contents: write` here is a bounded grant rather than
        an open one. Checked against the comment-stripped source: the workflow
        header explains why the permission is excluded, so the literal string is
        in the file and always will be. A substring check over the raw text
        passes on that comment while the job quietly holds the permission --
        the first draft of this assertion failed on a clean tree for exactly
        that reason.
        """
        self.assertNotIn("packages:", _without_comments(self._agent_workflow()))

    def test_agent_workflow_refuses_bot_senders(self) -> None:
        # danathar-atomic-hive[bot] applies `ai-fix-requested` to every ACMM
        # issue it opens. Without this, an external system starts agents here on
        # its own schedule. See docs/SECURITY-AI.md, "Inputs to treat as
        # untrusted".
        self.assertIn("allowed_bots: ''", _without_comments(self._agent_workflow()))

    def test_agent_workflow_is_not_triggered_from_a_head_ref(self) -> None:
        # `issues` and `issue_comment` run the default branch's copy of the
        # workflow. The pull_request_review family runs the *head's* copy, so a
        # job holding `contents: write` would be reachable by adding a trigger
        # on a branch -- a real escalation, not a theoretical one.
        text = _without_comments(self._agent_workflow())
        for trigger in ("pull_request_review:", "pull_request_review_comment:", "pull_request:"):
            with self.subTest(trigger=trigger):
                self.assertNotIn(trigger, text)


if __name__ == "__main__":
    unittest.main()
