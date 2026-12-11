"""
Script: tests/test_security_ai_doc.py
What: Joins the "Secret inventory" table in docs/SECURITY-AI.md to the secrets the workflows
actually read.
Doing: Reads the first and second column of every row of that table, collects every
`secrets.NAME` a workflow references outside a comment, and checks the two lists against each
other: every secret a workflow reads has a row, every stored secret a row names is read by a
workflow the row's "Used by" cell names, and every `REGISTRY_TOKEN` is `${{ github.token }}`,
as the `GITHUB_TOKEN` row says.
Why: The table ends "Nothing else in CI is secret." and it is where a reader decides how bad a
leak would be. No test read it, so swapping a workflow's `github.token` for a new stored
secret passed the whole suite while the page went on saying the token is not a stored
credential.
Goal: A secret added to, renamed in or dropped from a workflow fails here until the inventory
says the same.

The "Signing keys and secrets" section is joined to build.yml the same way: the jobs it names
are the jobs the `production-signing` environment gates, and the key it says "exists only in
the signing steps" of those jobs is read as a value nowhere else (not in a job-level `env:`,
a `container` block or anything else outside the steps, not in another step, not in a `with:`
input), whatever the letter case of the name, and only by a step whose script names neither the
secret nor `COSIGN_PRIVATE_KEY` and whose last line runs the isolated signer (not a comment, an
`echo` or a continued line that only mentions it). This is not a reading of the shell: a script that reaches
the value without naming it (`env >> "$GITHUB_ENV"`) still passes.
tests/test_workflow_build_container.py holds sign-candidate-image's step env exactly;
nothing held sign-akmods-cache's, so moving the key up to that job's `env:`, where the
third-party login action and every other step would see it, passed the suite.

A hard rule sits beside the join, and it does not depend on the inventory row: `SIGNING_SECRET` is
read only by `build.yml` jobs that declare the `production-signing` environment, that environment
is named in `build.yml` and nowhere else, and any secret other than `SIGNING_SECRET`,
`GITHUB_TOKEN` and the ones the inventory names fails. A new workflow reading the signing key
used to pass because the key already has an inventory row; `SigningSecretBoundaryTests` fails it,
and its negative cases prove the check fires.

Naming the key or the environment in plain text is not the only way to reach them, so outside
`build.yml` the rule also refuses the spellings that do not contain either word. Three are refused
outright, anywhere in the file, on any line that is not comment-only, without reading YAML
structure (so indentation, quoting, flow mappings and trailing comments change nothing): an
`environment` key (GitHub evaluates expressions there, and a literal name could be
`production-signing`), the word `inherit` (`secrets: inherit`), and a reusable workflow from
another repository (`owner/repo/.github/workflows/`, where a local `./.github/workflows/x.yml`
does not match). A trailing comment is not stripped, so `foo  # environment: x` is refused too:
reword the comment. A workflow other than `build.yml` that needs an environment, `inherit` or a
remote reusable workflow means the owner changes this test. The words `production-signing`,
`cosign_private_key` and `signing_secret` are refused in any case. Any use of the `secrets` context
other than `secrets.NAME` (`secrets['SIGNING_SECRET']`, `toJSON(secrets)`) is refused in every
file, `build.yml` and the composite actions included, so the inventory above cannot be bypassed
by a spelling it does not read.

YAML can spell a key or a value so that no line of text holds the word it decodes to: a
double-quoted escape (`"\\x65nvironment"`), an explicit `? environment` key, an alias used as a
key, or a double-quoted line continuation. So each file is also loaded with PyYAML's BaseLoader,
which resolves those and keeps every scalar a string, and the decoded tree is held to the same
rules: outside `build.yml` no `environment` key, no `inherit` value, no remote reusable workflow
and none of `production-signing`, `cosign_private_key` and `signing_secret` in any case, and in
every file, `build.yml` included, no `secrets` other than `secrets.NAME`. The text checks stay;
this one is added on top. It fails rather than skips without PyYAML, which test.yml installs.

The `production-signing` environment check reads build.yml the same way. Its jobs are the ones
PyYAML decodes, not a split of the text on job headers, so a header spelled `"leak":`, `leak :` or
`leak: &a` is still its own job. Every whole job that reads `secrets.SIGNING_SECRET` anywhere inside
it (a step, a job-level `env`, `container.credentials`) must declare `environment:
production-signing`, and no top-level key other than `jobs` (a workflow-level `env`, `run-name`) may
read the key at all.
"""

from __future__ import annotations

import re
import unittest
from collections.abc import Callable
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - CI installs PyYAML; see test.yml
    yaml = None

from tests.test_docs_consistency import workflow_paths

REPO_ROOT = Path(__file__).resolve().parent.parent
SECURITY_AI = REPO_ROOT / "docs" / "SECURITY-AI.md"

# `${{ secrets.NAME }}` and any expression that reads one, e.g. `secrets.NAME != ''`.
SECRET_REF_RE = re.compile(r"\bsecrets\.([A-Za-z_][A-Za-z0-9_]*)")
CODE_SPAN_RE = re.compile(r"`([^`]+)`")
REGISTRY_TOKEN_RE = re.compile(r"^\s*REGISTRY_TOKEN:\s*(.+?)\s*$")
# Always present, minted per job; its row describes scope, not a stored credential.
MINTED = {"GITHUB_TOKEN"}

BUILD = REPO_ROOT / ".github" / "workflows" / "build.yml"
SIGNING_ENV = "production-signing"
SIGNER = "python3 -I ci_tools/sign_image.py"
# The signing script's last line: the signer, after nothing but `NAME="${NAME}"` assignments.
SIGNER_LINE_RE = re.compile(r'(?:[A-Z_]+="\$\{[A-Z_]+\}" )*' + re.escape(SIGNER))
# GitHub reads a secret's name in any letter case.
KEY_READ_RE = re.compile(r"secrets\.SIGNING_SECRET", re.IGNORECASE)
KEY_VALUE = "${{ secrets.SIGNING_SECRET }}"
# A job may test that the secret is set; that yields a boolean, not the key.
PRESENCE_CHECK = "${{ secrets.SIGNING_SECRET != '' }}"


def inventory(text: str) -> dict[str, str]:
    """Each secret name the table's first column spells in backticks -> that row's "Used by" cell."""

    section = text.split("### Secret inventory", 1)[1]
    section = re.split(r"^#{2,3} ", section, maxsplit=1, flags=re.MULTILINE)[0]
    rows: dict[str, str] = {}
    for line in section.splitlines():
        if not line.startswith("|") or line.startswith(("| ---", "| Secret ")):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        for name in CODE_SPAN_RE.findall(cells[0]):
            rows[name] = cells[1]
    return rows


def workflow_secrets() -> dict[str, set[str]]:
    """Each secret name a workflow reads -> the workflow files that read it. Comment lines are skipped."""

    found: dict[str, set[str]] = {}
    for path in workflow_paths():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            for name in SECRET_REF_RE.findall(line):
                found.setdefault(name, set()).add(path.name)
    return found


class InventoryReaderTests(unittest.TestCase):
    def test_reads_every_name_in_the_first_column_and_stops_at_the_next_heading(self) -> None:
        text = (
            "### Secret inventory\n\n| Secret | Used by | If it leaks |\n| --- | --- | --- |\n"
            "| `A` | `a.yml` | x |\n| Pair (`B` / `C`) | `b.yml` | y |\n\nNothing else.\n\n"
            "## Next\n\n| `D` | d | z |\n"
        )
        self.assertEqual(inventory(text), {"A": "`a.yml`", "B": "`b.yml`", "C": "`b.yml`"})


class SecretInventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = SECURITY_AI.read_text(encoding="utf-8")
        cls.rows = inventory(cls.text)
        cls.used = workflow_secrets()

    def test_the_page_still_says_nothing_else_is_secret(self) -> None:
        self.assertTrue(
            "Nothing else in CI is secret." in self.text,
            "the sentence this file backs is gone from docs/SECURITY-AI.md; update or drop these tests",
        )

    def test_every_secret_a_workflow_reads_has_a_row(self) -> None:
        missing = {name: sorted(files) for name, files in self.used.items() if name not in self.rows}
        self.assertEqual(
            missing,
            {},
            "workflows read secrets docs/SECURITY-AI.md's Secret inventory does not list; "
            "add a row saying what a leak of each would allow",
        )

    def test_every_stored_secret_row_is_read_by_the_workflows_it_names(self) -> None:
        for name, used_by in self.rows.items():
            if name in MINTED:
                continue
            with self.subTest(secret=name):
                files = self.used.get(name, set())
                self.assertTrue(files, f"{name} has a row but no workflow reads secrets.{name}")
                for file in sorted(files):
                    self.assertIn(file, used_by, f"{file} reads secrets.{name}; the row's Used by cell does not name it")

    def test_the_registry_token_is_the_job_token(self) -> None:
        self.assertTrue(
            "`REGISTRY_TOKEN` is `${{ github.token }}`" in self.text,
            "the GITHUB_TOKEN row no longer says what REGISTRY_TOKEN is; update this test with it",
        )
        values = {}
        for path in workflow_paths():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                match = REGISTRY_TOKEN_RE.match(line)
                if match:
                    values[f"{path.name}:{number}"] = match.group(1)
        self.assertTrue(values, "no workflow sets REGISTRY_TOKEN; the GITHUB_TOKEN row describes one that does")
        self.assertEqual({where: v for where, v in values.items() if v != "${{ github.token }}"}, {})



def signing_section(text: str) -> str:
    """The "Signing keys and secrets" prose, up to its "Secret inventory" subsection."""

    return text.split("## Signing keys and secrets\n", 1)[1].split("### Secret inventory", 1)[0]


def without_allowed_env(node: dict, name: str, value: str) -> dict:
    """The job or step without `env.<name>`, if that entry is exactly `value`."""

    env = node.get("env")
    if not isinstance(env, dict) or env.get(name) != value:
        return node
    return {**node, "env": {key: other for key, other in env.items() if key != name}}


def signing_key_placement_violations(build_text: str) -> list[str]:
    """Where build.yml holds the signing key other than in the one signing step of a signing job.

    A signing job is one that declares the production-signing environment. Outside `steps` it may
    read the secret only as the presence check: a job-level `env` or a `container` block reaches
    every step, the third-party actions included. Exactly one step reads it, a plain script, as
    `env.COSIGN_PRIVATE_KEY` and nowhere else in that step. Its script names neither the secret nor
    `COSIGN_PRIVATE_KEY`, and its last line runs the isolated signer.
    """

    found = []
    for name, job in build_tree(build_text)["jobs"].items():
        readers = [step for step in job.get("steps") or [] if reads_signing_key(step)]
        if job.get("environment") != SIGNING_ENV:
            if readers:
                found.append(f"{name}: a step reads the key without the {SIGNING_ENV} environment")
            continue
        outside = without_allowed_env(job, "HAS_SIGNING_SECRET", PRESENCE_CHECK)
        if reads_signing_key({key: value for key, value in outside.items() if key != "steps"}):
            found.append(f"{name}: reads the key outside its steps")
        if len(readers) != 1:
            found.append(f"{name}: {len(readers)} steps read the key, not one")
            continue
        step = readers[0]
        if "uses" in step or "with" in step:
            found.append(f"{name}: the step holding the key is not a plain script")
        if reads_signing_key(without_allowed_env(step, "COSIGN_PRIVATE_KEY", KEY_VALUE)):
            found.append(f"{name}: the signing step reads the key other than as env.COSIGN_PRIVATE_KEY")
        run = step.get("run", "")
        # In any case: `${{ env.cosign_private_key }}` is the same value to GitHub.
        for word in ("SIGNING_SECRET", "COSIGN_PRIVATE_KEY"):
            if word in run.upper():
                found.append(f"{name}: the signing script names {word}")
        lines = [line.strip() for line in run.rstrip().split("\n")]
        continued = len(lines) > 1 and lines[-2].endswith("\\")
        if continued or not SIGNER_LINE_RE.fullmatch(lines[-1]):
            found.append(f"{name}: the step holding the key does not end in the isolated signer")
    return found


@unittest.skipIf(yaml is None, "PyYAML not installed")
class SigningKeySectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = SECURITY_AI.read_text(encoding="utf-8")
        cls.section = signing_section(cls.text)
        cls.jobs = yaml.safe_load(BUILD.read_text(encoding="utf-8"))["jobs"]
        cls.gated = {name for name, job in cls.jobs.items() if job.get("environment") == SIGNING_ENV}

    def test_the_section_names_exactly_the_jobs_the_signing_environment_gates(self) -> None:
        self.assertTrue(self.gated, f"no build.yml job uses the {SIGNING_ENV} environment")
        named = {name for name in self.jobs if f"`{name}`" in self.section}
        self.assertEqual(named, self.gated)
        self.assertIn("`SIGNING_SECRET` environment secret", self.section)
        self.assertIn(f"`{SIGNER}`", self.section)

    def test_the_inventory_row_names_the_same_jobs(self) -> None:
        used_by = inventory(self.text)["SIGNING_SECRET"]
        self.assertEqual({name for name in self.jobs if f"`{name}`" in used_by}, self.gated)

    def test_no_job_level_env_holds_the_key(self) -> None:
        for name, job in self.jobs.items():
            with self.subTest(job=name):
                env = {key: value for key, value in (job.get("env") or {}).items() if reads_signing_key(value)}
                if name in self.gated:
                    self.assertEqual(env, {"HAS_SIGNING_SECRET": PRESENCE_CHECK})
                else:
                    self.assertEqual(env, {})

    def test_the_key_reaches_one_step_per_signing_job_and_that_step_runs_the_signer(self) -> None:
        self.assertEqual(signing_key_placement_violations(BUILD.read_text(encoding="utf-8")), [])


class SigningKeyPlacementNegativeTests(unittest.TestCase):
    """The placement check fails on each way a job can hand the key to more than its signer."""

    PRESENCE = "      HAS_SIGNING_SECRET: ${{ secrets.SIGNING_SECRET != '' }}\n"
    LOGIN = "          password: ${{ github.token }}\n"
    KEY = "          COSIGN_PRIVATE_KEY: ${{ secrets.SIGNING_SECRET }}\n"
    SIGN = "          python3 -I ci_tools/sign_image.py\n"
    BUILD = (
        "jobs:\n  sign:\n    environment: production-signing\n    env:\n"
        + PRESENCE
        + "    steps:\n      - uses: docker/login-action@abc\n        with:\n"
        + LOGIN
        + "      - env:\n"
        + KEY
        + "        run: |\n"
        + SIGN
    )
    OUTSIDE = "sign: reads the key outside its steps"
    NOT_PLAIN = "sign: the step holding the key is not a plain script"
    NOT_AS_ENV = "sign: the signing step reads the key other than as env.COSIGN_PRIVATE_KEY"
    NOT_SIGNER = "sign: the step holding the key does not end in the isolated signer"

    def changed(self, old: str, new: str) -> list[str]:
        self.assertEqual(self.BUILD.count(old), 1, old)
        return signing_key_placement_violations(self.BUILD.replace(old, new))

    def test_the_synthetic_signing_job_passes(self) -> None:
        self.assertEqual(signing_key_placement_violations(self.BUILD), [])
        assigned = '          IMAGE_REPO="${IMAGE_REPO}" python3 -I ci_tools/sign_image.py\n'
        self.assertEqual(self.changed(self.SIGN, "          set -euo pipefail\n" + assigned), [])

    def test_a_job_without_the_environment_may_not_read_the_key_in_a_step(self) -> None:
        self.assertEqual(
            self.changed("    environment: production-signing\n", ""),
            ["sign: a step reads the key without the production-signing environment"],
        )
        other = "  other:\n    steps:\n      - run: echo hi\n  empty:\n    uses: ./x.yml\n"
        self.assertEqual(signing_key_placement_violations(self.BUILD + other), [])

    def test_the_key_in_the_job_level_env_is_refused(self) -> None:
        for line in (
            "      K: ${{ secrets.SIGNING_SECRET }}\n",
            "      K: ${{ secrets.signing_secret }}\n",
            '      K: "${{ secrets.SIGNING\\x5fSECRET }}"\n',
        ):
            with self.subTest(line=line):
                self.assertEqual(self.changed(self.PRESENCE, self.PRESENCE + line), [self.OUTSIDE])
        value = "      HAS_SIGNING_SECRET: ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(self.changed(self.PRESENCE, value), [self.OUTSIDE])

    def test_the_key_in_a_job_container_is_refused(self) -> None:
        block = "    container:\n      image: x\n      env:\n        K: ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(self.changed("    steps:\n", block + "    steps:\n"), [self.OUTSIDE])

    def test_a_second_step_reading_the_key_is_refused_in_any_letter_case(self) -> None:
        for name in ("SIGNING_SECRET", "signing_secret"):
            with self.subTest(name=name):
                leak = "          password: ${{ secrets." + name + " }}\n"
                self.assertEqual(self.changed(self.LOGIN, leak), ["sign: 2 steps read the key, not one"])

    def test_a_signing_job_with_no_step_reading_the_key_is_refused(self) -> None:
        self.assertEqual(self.changed(self.KEY, "          X: y\n"), ["sign: 0 steps read the key, not one"])

    def test_a_key_step_that_takes_uses_or_with_is_refused(self) -> None:
        for line in ("        uses: a/b@c\n", "        with:\n          x: y\n"):
            with self.subTest(line=line):
                self.assertEqual(self.changed("        run: |\n", line + "        run: |\n"), [self.NOT_PLAIN])

    def test_the_signing_step_reading_the_key_anywhere_else_is_refused(self) -> None:
        self.assertEqual(self.changed(self.KEY, self.KEY.replace("COSIGN_PRIVATE_KEY:", "OTHER:")), [self.NOT_AS_ENV])
        second = "          OTHER: ${{ secrets.signing_secret }}\n"
        self.assertEqual(self.changed(self.KEY, self.KEY + second), [self.NOT_AS_ENV])

    def test_a_signing_script_that_names_the_key_is_refused(self) -> None:
        for line, word in (
            ('echo "K=${COSIGN_PRIVATE_KEY}" >> "${GITHUB_ENV}"', "COSIGN_PRIVATE_KEY"),
            ('echo "K=${{ env.cosign_private_key }}" >> "${GITHUB_ENV}"', "COSIGN_PRIVATE_KEY"),
            ("echo SIGNING_SECRET", "SIGNING_SECRET"),
        ):
            with self.subTest(line=line):
                self.assertEqual(
                    self.changed(self.SIGN, f"          {line}\n" + self.SIGN),
                    [f"sign: the signing script names {word}"],
                )

    def test_a_last_line_that_does_not_run_the_signer_is_refused(self) -> None:
        for script in (
            self.SIGN + "          echo done\n",
            "          true  # python3 -I ci_tools/sign_image.py\n",
            "          # python3 -I ci_tools/sign_image.py\n",
            "          echo python3 -I ci_tools/sign_image.py\n",
            "          echo \\\n" + self.SIGN,
        ):
            with self.subTest(script=script):
                self.assertEqual(self.changed(self.SIGN, script), [self.NOT_SIGNER])

    def test_another_letter_case_is_a_read_for_the_job_and_top_level_checks(self) -> None:
        read = "${{ secrets.signing_secret }}"
        build = f"env:\n  K: {read}\njobs:\n  leak:\n    env:\n      K: {read}\n"
        self.assertEqual(jobs_reading_key_without_environment(build), ["leak"])
        self.assertEqual(build_keys_reading_key_outside_jobs(build), ["env"])


ACTIONS_DIR = REPO_ROOT / ".github" / "actions"
BUILD_KEY = "workflows/build.yml"
SIGNING_SECRET_NAME = "SIGNING_SECRET"
ENVIRONMENT_KEY_RE = re.compile(r"""["']?\benvironment\b["']?\s*:""")
INHERIT_RE = re.compile(r"\binherit\b")
REMOTE_WORKFLOW_RE = re.compile(r"[\w.-]+/[\w.-]+/\.github/workflows/")
# A leading dot or word character makes it a property of something else (`needs.a.outputs.secrets`).
SECRETS_WORD_RE = re.compile(r"(?<![.\w])secrets\b", re.IGNORECASE)
SECRETS_NAME_RE = re.compile(r"\.[A-Za-z_]")
SIGNING_WORDS = (SIGNING_ENV, "cosign_private_key", "signing_secret")


def uncommented(text: str) -> str:
    """The text without its comment-only lines."""

    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def ci_files() -> dict[str, str]:
    """Every workflow and composite action, keyed by its path under .github, as written."""

    texts = {f"workflows/{path.name}": path.read_text(encoding="utf-8") for path in workflow_paths()}
    for pattern in ("*/action.yml", "*/action.yaml"):
        for path in sorted(ACTIONS_DIR.glob(pattern)):
            texts[f"actions/{path.parent.name}/{path.name}"] = path.read_text(encoding="utf-8")
    return texts


def ci_texts() -> dict[str, str]:
    """Every workflow and composite action, keyed by its path under .github, comment lines removed."""

    return {key: uncommented(text) for key, text in ci_files().items()}


def signing_secret_readers(texts: dict[str, str]) -> set[str]:
    """The files that reference `secrets.SIGNING_SECRET`."""

    return {key for key, text in texts.items() if f"secrets.{SIGNING_SECRET_NAME}" in text}


def signing_environment_users(texts: dict[str, str]) -> set[str]:
    """The files that name the `production-signing` environment outside a comment."""

    return {key for key, text in texts.items() if SIGNING_ENV in text}


def decoded_scalars(root: object) -> list[str]:
    """Each mapping key and scalar of a tree PyYAML's BaseLoader decoded, so an escape cannot hide a word.

    A container an alias reaches twice is walked once.
    """

    found: list[str] = []
    pending = [root]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            found.append(node)
        elif id(node) not in seen:
            seen.add(id(node))
            if isinstance(node, dict):
                pending.extend(node.keys())
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
    return found


def reads_signing_key(node: object) -> bool:
    """Whether a decoded workflow value names `secrets.SIGNING_SECRET`, in any case, anywhere inside it, keys included."""

    return any(KEY_READ_RE.search(scalar) for scalar in decoded_scalars(node))


def build_tree(build_text: str) -> dict[str, object]:
    """build.yml as PyYAML's BaseLoader decodes it; fails rather than skips without PyYAML."""

    if yaml is None:
        raise AssertionError("PyYAML is not installed, so build.yml cannot be checked")
    tree = yaml.load(build_text, Loader=yaml.BaseLoader)
    assert isinstance(tree, dict) and isinstance(tree.get("jobs"), dict), "build.yml has no jobs mapping"
    return tree


def jobs_reading_key(build_text: str) -> list[str]:
    """The build.yml jobs, whole, as YAML parses them, that read the signing secret anywhere inside.

    The jobs are the ones YAML parses, not a split of the text: a header spelled `"leak":`, `leak :`
    or `leak: &a` would be missed by a split, and its job would pass as part of the one above. A
    read in `container.credentials` or a job-level `env` counts the same as one in a step.
    """

    return [name for name, job in build_tree(build_text)["jobs"].items() if reads_signing_key(job)]


def jobs_reading_key_without_environment(build_text: str) -> list[str]:
    """The build.yml jobs that read the signing secret without declaring `environment: production-signing`."""

    jobs = build_tree(build_text)["jobs"]
    return [
        name
        for name in jobs_reading_key(build_text)
        if not isinstance(jobs[name], dict) or jobs[name].get("environment") != SIGNING_ENV
    ]


def build_keys_reading_key_outside_jobs(build_text: str) -> list[str]:
    """The build.yml top-level keys other than `jobs` under which the signing secret is read.

    A workflow-level `env` reaches every step of every job, with no job naming the secret.
    """

    return [key for key, value in build_tree(build_text).items() if key != "jobs" and reads_signing_key({key: value})]


def secrets_beyond(texts: dict[str, str], allowed: set[str]) -> dict[str, list[str]]:
    """Each secret name a file references that `allowed` does not contain -> the files that do."""

    found: dict[str, list[str]] = {}
    for key, text in sorted(texts.items()):
        for name in sorted(set(SECRET_REF_RE.findall(text)) - allowed):
            found.setdefault(name, []).append(key)
    return found


def matching_lines(text: str, pattern: re.Pattern[str]) -> list[str]:
    """Each line that is not comment-only and matches `pattern`, stripped. No YAML structure is read."""

    return [
        line.strip()
        for line in text.splitlines()
        if not line.lstrip().startswith("#") and pattern.search(line)
    ]


def environment_keys(text: str) -> list[str]:
    """Each line holding an `environment` key, at any indent, quoted or not, or inside a flow mapping.

    Outside build.yml nothing may name an environment: GitHub evaluates expressions in the value, and
    a literal could be `production-signing`.
    """

    return matching_lines(text, ENVIRONMENT_KEY_RE)


def inherit_lines(text: str) -> list[str]:
    """Each line holding the word `inherit` (`secrets: inherit`), which hands every secret to a callee."""

    return matching_lines(text, INHERIT_RE)


def remote_workflow_lines(text: str) -> list[str]:
    """Each line naming a reusable workflow of another repository, `owner/repo/.github/workflows/...`.

    A local `./.github/workflows/x.yml` does not match: only `.` stands before `/.github`.
    """

    return matching_lines(text, REMOTE_WORKFLOW_RE)


def odd_secrets_contexts(text: str) -> list[str]:
    """Each spelling of the `secrets` context other than `secrets.NAME`: `secrets[...]`, `toJSON(secrets)`, `Secrets.X`.

    A `secrets:` key (a `workflow_call` declaration or a job's `secrets: inherit`) is not a read;
    inherit_lines() refuses `secrets: inherit`.
    """

    bad: list[str] = []
    for match in SECRETS_WORD_RE.finditer(text):
        line_start = text.rfind("\n", 0, match.start()) + 1
        if text[match.end() : match.end() + 1] == ":" and not text[line_start : match.start()].strip():
            continue
        if match.group() != "secrets" or not SECRETS_NAME_RE.match(text, match.end()):
            bad.append(text[match.start() : match.end() + 12])
    return bad


def signing_words(text: str) -> list[str]:
    """Each of `production-signing`, `cosign_private_key` and `signing_secret` the text names, in any case."""

    lowered = text.lower()
    return [word for word in SIGNING_WORDS if word in lowered]


def decoded_yaml_findings(text: str, outside_build_yml: bool = True) -> list[str]:
    """What the text refuses once YAML has decoded it: escapes, explicit keys, aliases, continuations.

    Every mapping and list is walked. In every file, `build.yml` included, a key or scalar is refused
    when it uses `secrets` other than as `secrets.NAME`. Outside `build.yml` (the default) a key equal
    to `environment` is refused too, and so is every key and scalar that equals `inherit`, names a
    remote reusable workflow or contains `production-signing`, `cosign_private_key` or
    `signing_secret` in any case, as signing_words() does for the text. A `secrets:` key is a
    declaration, as in odd_secrets_contexts(), so a key is checked for that with its colon.
    """

    if yaml is None:
        raise AssertionError("PyYAML is not installed; this check fails rather than skips (test.yml installs it)")
    found: list[str] = []

    def check(value: str, secrets_text: str) -> None:
        if odd_secrets_contexts(secrets_text) or (
            outside_build_yml
            and (value == "inherit" or REMOTE_WORKFLOW_RE.search(value) or signing_words(value))
        ):
            found.append(value)

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if outside_build_yml and key == "environment":
                    found.append(key)
                else:
                    check(key, f"{key}:")
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            check(node, node)

    walk(yaml.load(text, Loader=yaml.BaseLoader))
    return found


def every_file(texts: dict[str, str], check: Callable[[str], list[str]]) -> dict[str, list[str]]:
    """Each file, build.yml included -> what `check` finds in it, for the files where it finds anything."""

    return {key: found for key, text in sorted(texts.items()) if (found := check(text))}


def outside_build(texts: dict[str, str], check: Callable[[str], list[str]]) -> dict[str, list[str]]:
    """Each file other than build.yml -> what `check` finds in it, for the files where it finds anything."""

    return {key: found for key, text in sorted(texts.items()) if key != BUILD_KEY and (found := check(text))}


class SigningSecretBoundaryTests(unittest.TestCase):
    """The signing key and its environment stay inside build.yml, whatever the inventory says."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.texts = ci_texts()
        cls.rows = inventory(SECURITY_AI.read_text(encoding="utf-8"))

    def test_only_build_yml_reads_the_signing_secret(self) -> None:
        self.assertEqual(signing_secret_readers(self.texts), {BUILD_KEY})

    def test_every_build_job_that_reads_it_declares_the_production_signing_environment(self) -> None:
        build = ci_files()[BUILD_KEY]
        self.assertTrue(
            jobs_reading_key(build),
            "no build.yml job reads the signing secret any more; update or drop this test",
        )
        self.assertEqual(jobs_reading_key_without_environment(build), [])

    def test_build_yml_does_not_read_the_signing_secret_outside_its_jobs(self) -> None:
        self.assertEqual(build_keys_reading_key_outside_jobs(ci_files()[BUILD_KEY]), [])

    def test_the_production_signing_environment_appears_only_in_build_yml(self) -> None:
        self.assertEqual(signing_environment_users(self.texts), {BUILD_KEY})

    def test_no_secret_beyond_the_signing_key_the_token_and_the_inventory_is_referenced(self) -> None:
        allowed = {SIGNING_SECRET_NAME} | MINTED | set(self.rows)
        self.assertEqual(
            secrets_beyond(self.texts, allowed),
            {},
            "secrets referenced that docs/SECURITY-AI.md's Secret inventory does not name",
        )

    def test_no_environment_key_outside_build_yml(self) -> None:
        self.assertEqual(outside_build(self.texts, environment_keys), {})

    def test_no_secrets_context_in_any_file_is_spelled_other_than_secrets_dot_name(self) -> None:
        self.assertEqual(every_file(self.texts, odd_secrets_contexts), {})

    def test_no_inherit_outside_build_yml(self) -> None:
        self.assertEqual(outside_build(self.texts, inherit_lines), {})

    def test_no_remote_reusable_workflow_outside_build_yml(self) -> None:
        self.assertEqual(outside_build(self.texts, remote_workflow_lines), {})

    def test_no_signing_word_outside_build_yml(self) -> None:
        self.assertEqual(outside_build(self.texts, signing_words), {})

    def test_the_decoded_yaml_outside_build_yml_passes_the_same_rules(self) -> None:
        self.assertEqual(outside_build(ci_files(), decoded_yaml_findings), {})

    def test_the_decoded_yaml_of_build_yml_uses_the_secrets_context_only_as_secrets_dot_name(self) -> None:
        self.assertEqual(decoded_yaml_findings(ci_files()[BUILD_KEY], outside_build_yml=False), [])


class SigningSecretBoundaryNegativeTests(unittest.TestCase):
    """The checks above fail on the trees they exist to refuse."""

    BUILD = (
        "name: Build\non:\n  push:\n\njobs:\n  sign:\n    runs-on: x\n    environment: production-signing\n"
        "    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"
    )
    OTHER = "name: Other\non:\n  push:\n\njobs:\n  leak:\n    runs-on: x\n    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"

    def test_a_workflow_reading_the_signing_secret_outside_build_yml_is_caught(self) -> None:
        clean = {BUILD_KEY: self.BUILD}
        self.assertEqual(signing_secret_readers(clean), {BUILD_KEY})
        leaky = {BUILD_KEY: self.BUILD, "workflows/other.yml": self.OTHER}
        self.assertEqual(signing_secret_readers(leaky), {BUILD_KEY, "workflows/other.yml"})
        self.assertNotEqual(signing_secret_readers(leaky), {BUILD_KEY})

    def test_a_composite_action_reading_the_signing_secret_is_caught(self) -> None:
        texts = {BUILD_KEY: self.BUILD, "actions/x/action.yml": self.OTHER}
        self.assertEqual(signing_secret_readers(texts), {BUILD_KEY, "actions/x/action.yml"})

    def test_a_comment_mentioning_the_secret_is_not_a_read(self) -> None:
        self.assertEqual(signing_secret_readers({"workflows/c.yml": uncommented("# secrets.SIGNING_SECRET\non: push\n")}), set())

    def test_a_build_job_reading_the_key_without_the_environment_is_caught(self) -> None:
        self.assertEqual(jobs_reading_key_without_environment(self.BUILD), [])
        self.assertEqual(jobs_reading_key_without_environment(self.OTHER), ["leak"])

    def test_a_job_without_the_environment_is_caught_however_its_header_is_spelled(self) -> None:
        body = "\n    runs-on: x\n    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"
        for header in ("  leak:", "  leak:  # c", "  leak: ", '  "leak":', "  'leak':", "  leak :", "  leak: &a"):
            with self.subTest(header=header):
                self.assertEqual(jobs_reading_key_without_environment(self.BUILD + header + body), ["leak"])

    def test_a_whole_job_read_in_container_credentials_without_the_environment_is_caught(self) -> None:
        leak = (
            '  "leak":\n    runs-on: x\n    container:\n      image: x\n      credentials:\n'
            "        username: u\n        password: ${{ secrets.SIGNING_SECRET }}\n"
            "    steps:\n      - run: echo hi\n"
        )
        self.assertEqual(jobs_reading_key_without_environment(self.BUILD + leak), ["leak"])
        gated = leak.replace("    runs-on: x\n", "    runs-on: x\n    environment: production-signing\n")
        self.assertEqual(jobs_reading_key_without_environment(self.BUILD + gated), [])

    def test_a_read_spelled_with_an_escape_in_a_job_is_caught(self) -> None:
        leak = '  leak:\n    runs-on: x\n    env:\n      K: "${{ secrets.SIGNING\\x5fSECRET }}"\n'
        self.assertEqual(jobs_reading_key_without_environment(self.BUILD + leak), ["leak"])

    def test_the_key_read_outside_the_jobs_of_build_yml_is_caught(self) -> None:
        self.assertEqual(build_keys_reading_key_outside_jobs(self.BUILD), [])
        for key, block in (
            ("env", "env:\n  K: ${{ secrets.SIGNING_SECRET }}\n"),
            ("env", 'env: {K: "${{ secrets.SIGNING\\x5fSECRET }}"}\n'),
            ("run-name", "run-name: ${{ secrets.SIGNING_SECRET }}\n"),
        ):
            with self.subTest(block=block):
                self.assertEqual(build_keys_reading_key_outside_jobs(block + self.BUILD), [key])

    def test_the_environment_named_outside_build_yml_is_caught(self) -> None:
        texts = {BUILD_KEY: self.BUILD, "workflows/other.yml": "jobs:\n  j:\n    environment: production-signing\n"}
        self.assertEqual(signing_environment_users(texts), {BUILD_KEY, "workflows/other.yml"})

    def test_an_unlisted_secret_is_caught_and_a_listed_one_is_not(self) -> None:
        texts = {"workflows/a.yml": "x: ${{ secrets.NEW_KEY }} ${{ secrets.GITHUB_TOKEN }} ${{ secrets.LISTED }}"}
        self.assertEqual(secrets_beyond(texts, {SIGNING_SECRET_NAME, "GITHUB_TOKEN", "LISTED"}), {"NEW_KEY": ["workflows/a.yml"]})
        self.assertEqual(secrets_beyond(texts, {"NEW_KEY", "GITHUB_TOKEN", "LISTED"}), {})

    @staticmethod
    def job(body: str) -> str:
        return "name: Other\non:\n  push:\n\njobs:\n  j:\n" + body

    def test_an_environment_built_by_an_expression_is_caught(self) -> None:
        for value in (
            "${{ format('production-{0}', 'signing') }}",
            "production-${{ 'signing' }}",
            "${{ vars.X }}",
            "'${{ vars.X }}'",
            "{ name: ${{ vars.X }} }",
            "{ name: production-signing }",
        ):
            with self.subTest(value=value):
                self.assertNotEqual(environment_keys(self.job(f"    environment: {value}\n")), [])

    def test_an_environment_name_built_by_an_expression_under_name_is_caught(self) -> None:
        for value in ("${{ format('production-{0}', 'signing') }}", "production-${{ 'signing' }}", "${{ vars.X }}"):
            with self.subTest(value=value):
                text = self.job(f"    environment:\n      name: {value}\n      url: https://x\n    runs-on: x\n")
                self.assertEqual(environment_keys(text), ["environment:"])

    def test_an_environment_key_is_caught_in_every_spelling_even_a_plain_literal(self) -> None:
        cases = {
            "plain literal": "    environment: staging\n",
            "signing literal": "    environment: production-signing\n",
            "quoted literal with comment": "    environment: 'staging'  # why\n",
            "name form": "    environment:\n      name: staging\n    runs-on: x\n",
            "2-space indent": "  environment: staging\n",
            "4-space indent": "    environment: staging\n",
            "6-space indent": "      environment: staging\n",
            "8-space indent": "        environment: staging\n",
            "tab indent": "\tenvironment: staging\n",
            "double-quoted key": '    "environment": staging\n',
            "single-quoted key": "    'environment': staging\n",
            "flow mapping": "    {environment: staging}\n",
            "flow mapping job": "    { runs-on: x, environment: staging }\n",
            "trailing comment on the line": "    runs-on: x  # environment: x\n",
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                self.assertNotEqual(environment_keys(self.job(body)), [])
        for header in ("jobs:  # c", "jobs: "):
            with self.subTest(header=header):
                text = f"on:\n  push:\n{header}\n  j:  # c\n    environment: staging\n"
                self.assertEqual(environment_keys(text), ["environment: staging"])
        self.assertNotEqual(environment_keys("jobs: {j: {environment: staging, runs-on: x}}\n"), [])

    def test_a_comment_only_line_and_a_longer_word_are_not_an_environment_key(self) -> None:
        for text in ("# environment: staging\n", "    # environment: x\n", "    env: {X: 1}\n", "    environments: [a]\n", "    run: echo environment\n"):
            with self.subTest(text=text):
                self.assertEqual(environment_keys(self.job(text)), [])

    def test_a_secrets_context_other_than_secrets_dot_name_is_caught(self) -> None:
        for expression in (
            "secrets['SIGNING_SECRET']",
            "secrets[format('SIGNING_{0}', 'SECRET')]",
            "toJSON(secrets)",
            "secrets",
            "Secrets.SIGNING_SECRET",
        ):
            with self.subTest(expression=expression):
                text = self.job("    steps:\n      - run: echo ${{ " + expression + " }}\n")
                self.assertNotEqual(odd_secrets_contexts(text), [])

    def test_secrets_dot_name_and_a_secrets_key_are_not_flagged(self) -> None:
        text = "on:\n  workflow_call:\n    secrets:\n      X:\n"
        self.assertEqual(odd_secrets_contexts(text + "x: ${{ secrets.X != '' }}\nif: secrets.X\n"), [])

    def test_an_output_named_secrets_is_not_the_secrets_context(self) -> None:
        self.assertEqual(odd_secrets_contexts(self.job("    steps:\n      - run: echo ${{ needs.a.outputs.secrets }}\n")), [])
        self.assertNotEqual(odd_secrets_contexts(self.job("    steps:\n      - run: echo ${{ secrets }}\n")), [])

    def test_a_remote_reusable_workflow_is_caught_in_every_spelling(self) -> None:
        uses = "owner/repo/.github/workflows/x.yml@main"
        cases = {
            "plain": f"    uses: {uses}\n",
            "quoted value": "    uses: 'owner/repo/.github/workflows/x.yml@main'\n",
            "double-quoted key": f'    "uses": {uses}\n',
            "2-space indent": f"  uses: {uses}\n",
            "6-space indent": f"      uses: {uses}\n",
            "tab indent": f"\tuses: {uses}\n",
            "flow mapping job": f"  j: {{uses: {uses}}}\n",
            "trailing comment": f"    uses: {uses}  # reusable\n",
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                self.assertNotEqual(remote_workflow_lines(f"name: Other\njobs:\n{body}"), [])
        for header in ("jobs:", "jobs:  # reusable", "jobs: ", "jobs:\t"):
            for job_header in ("  j:", "  j:  # reusable", "  j: ", "    j:"):
                with self.subTest(header=header, job_header=job_header):
                    text = f"name: Other\n{header}\n{job_header}\n    uses: {uses}\n"
                    self.assertEqual(remote_workflow_lines(text), [f"uses: {uses}"])

    def test_a_local_reusable_workflow_and_a_step_action_are_not_remote_workflows(self) -> None:
        for body in (
            "    uses: ./.github/workflows/x.yml\n",
            "    runs-on: x\n    steps:\n      - uses: actions/checkout@v4\n",
            "    # uses: owner/repo/.github/workflows/x.yml@main\n",
        ):
            with self.subTest(body=body):
                self.assertEqual(remote_workflow_lines(self.job(body)), [])

    def test_inherit_is_caught_in_every_spelling(self) -> None:
        cases = {
            "plain": "    secrets: inherit\n",
            "2-space indent": "  secrets: inherit\n",
            "6-space indent": "      secrets: inherit\n",
            "tab indent": "\tsecrets: inherit\n",
            "quoted key": '    "secrets": inherit\n',
            "quoted value": "    secrets: 'inherit'\n",
            "flow mapping job": "  j: {uses: ./.github/workflows/x.yml, secrets: inherit}\n",
            "local callee": "    uses: ./.github/workflows/x.yml\n    secrets: inherit\n",
            "trailing comment": "    secrets: inherit  # all\n",
        }
        for label, body in cases.items():
            with self.subTest(label=label):
                self.assertNotEqual(inherit_lines(self.job(body)), [])
        for header in ("jobs:", "jobs:  # c", "jobs: "):
            with self.subTest(header=header):
                self.assertEqual(inherit_lines(f"{header}\n  j:  # c\n    secrets: inherit\n"), ["secrets: inherit"])
        self.assertEqual(inherit_lines(self.job("    # secrets: inherit\n    secrets:\n      X: 1\n")), [])

    def test_outside_build_yml_runs_each_check_on_every_file_but_build_yml(self) -> None:
        leaky = self.job("    environment: ${{ vars.X }}\n")
        texts = {BUILD_KEY: leaky, "workflows/o.yml": leaky}
        self.assertEqual(outside_build(texts, environment_keys), {"workflows/o.yml": ["environment: ${{ vars.X }}"]})

    def test_each_signing_word_is_caught_in_any_case_unless_the_line_is_comment_only(self) -> None:
        for word in ("production-signing", "PRODUCTION-SIGNING", "cosign_private_key", "COSIGN_PRIVATE_KEY", "signing_secret", "SIGNING_SECRET"):
            with self.subTest(word=word):
                self.assertEqual(signing_words(self.job(f"    steps:\n      - run: echo {word}\n")), [word.lower()])
                self.assertEqual(signing_words(self.job(f"    runs-on: x  # {word}\n")), [word.lower()])
                self.assertEqual(signing_words(uncommented(self.job(f"    # {word}\n    runs-on: x\n"))), [])
        self.assertEqual(signing_words(self.job("    runs-on: x\n    steps:\n      - run: echo signing\n")), [])


class DecodedYamlNegativeTests(unittest.TestCase):
    """Each YAML spelling that hides a refused word from the text checks is refused once decoded."""

    HEAD = "name: Other\non:\n  push:\n\njobs:\n  j:\n    runs-on: x\n"

    def test_a_clean_workflow_passes(self) -> None:
        text = (
            "name: Other\non:\n  workflow_call:\n    secrets:\n      X:\n        required: true\n\njobs:\n"
            "  a:\n    uses: ./.github/workflows/x.yml\n"
            "  b:\n    runs-on: x\n    steps:\n      - uses: actions/checkout@v4\n"
            "      - run: |\n          # production- and signing are fine apart\n"
            "          echo ${{ secrets.X != '' }} ${{ needs.a.outputs.secrets }} environment inherited\n"
        )
        self.assertEqual(decoded_yaml_findings(text), [])

    def test_an_escaped_environment_key_is_caught(self) -> None:
        text = self.HEAD + "    \"\\x65nvironment\": ${{ format('production-{0}','signing') }}\n"
        self.assertEqual(environment_keys(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["environment"])

    def test_an_explicit_environment_key_is_caught(self) -> None:
        text = self.HEAD + "    ? environment\n    : ${{ vars.X }}\n"
        self.assertEqual(environment_keys(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["environment"])

    def test_an_alias_used_as_the_environment_key_is_caught(self) -> None:
        text = "x: &k environment\n" + self.HEAD + "    *k : ${{ vars.X }}\n"
        self.assertEqual(environment_keys(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["environment"])

    def test_an_escaped_inherit_is_caught(self) -> None:
        text = "name: Other\non:\n  push:\n\njobs:\n  j:\n    uses: ./.github/workflows/x.yml\n    secrets: \"inh\\x65rit\"\n"
        self.assertEqual(inherit_lines(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["inherit"])

    def test_an_escaped_remote_reusable_workflow_is_caught(self) -> None:
        text = "name: Other\non:\n  push:\n\njobs:\n  j:\n    uses: \"owner/repo/\\x2egithub/workflows/x.yml@main\"\n"
        self.assertEqual(remote_workflow_lines(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["owner/repo/.github/workflows/x.yml@main"])

    def test_a_remote_reusable_workflow_split_by_a_line_continuation_is_caught(self) -> None:
        text = "name: Other\non:\n  push:\n\njobs:\n  j:\n    uses: \"owner/repo/.git\\\n      hub/workflows/x.yml@main\"\n"
        self.assertEqual(remote_workflow_lines(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["owner/repo/.github/workflows/x.yml@main"])

    def test_an_escaped_production_signing_is_caught(self) -> None:
        text = self.HEAD + "    steps:\n      - run: \"echo production\\x2dsigning\"\n"
        self.assertEqual(signing_environment_users({"workflows/o.yml": text}), set())
        self.assertEqual(signing_words(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["echo production-signing"])

    def test_an_escaped_signing_word_is_caught_in_any_case(self) -> None:
        for escaped, decoded, word in (
            ("production\\x2dsigning", "production-signing", "production-signing"),
            ("PRODUCTION\\x2dSIGNING", "PRODUCTION-SIGNING", "production-signing"),
            ("COSIGN\\x5fPRIVATE_KEY", "COSIGN_PRIVATE_KEY", "cosign_private_key"),
            ("cosign\\x5fprivate_key", "cosign_private_key", "cosign_private_key"),
            ("${{ secrets.SIGNING\\x5fSECRET }}", "${{ secrets.SIGNING_SECRET }}", "signing_secret"),
            ("${{ secrets.signing\\x5fsecret }}", "${{ secrets.signing_secret }}", "signing_secret"),
        ):
            with self.subTest(word=word, escaped=escaped):
                text = self.HEAD + f"    steps:\n      - run: \"echo {escaped}\"\n"
                self.assertEqual(signing_words(text), [])
                self.assertEqual(decoded_yaml_findings(text), [f"echo {decoded}"])
                self.assertEqual(signing_words(f"echo {decoded}"), [word])

    def test_an_escaped_signing_word_is_caught_in_a_key(self) -> None:
        text = self.HEAD + "    env:\n      \"COSIGN\\x5fPRIVATE_KEY\": x\n"
        self.assertEqual(signing_words(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["COSIGN_PRIVATE_KEY"])

    def test_the_signing_words_are_not_refused_in_build_yml_by_the_decoded_check(self) -> None:
        text = self.HEAD + "    environment: production-signing\n    steps:\n      - run: echo ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(decoded_yaml_findings(text, outside_build_yml=False), [])
        self.assertNotEqual(decoded_yaml_findings(text), [])

    def test_the_secrets_context_is_caught_in_build_yml_in_the_text_and_the_decoded_pass(self) -> None:
        clean = (
            "name: Build\non:\n  push:\n\njobs:\n  sign:\n    runs-on: x\n"
            "    environment: production-signing\n    steps:\n"
        )
        for expression in ("secrets['OTHER']", "toJSON(secrets)"):
            with self.subTest(expression=expression):
                text = clean + f"      - run: echo ${{{{ {expression} }}}}\n"
                self.assertNotEqual(odd_secrets_contexts(text), [])
                self.assertEqual(decoded_yaml_findings(text, outside_build_yml=False), [f"echo ${{{{ {expression} }}}}"])
        plain = clean + "      - if: ${{ secrets.SIGNING_SECRET != '' }}\n        run: echo ${{ secrets.SIGNING_SECRET }}\n"
        self.assertEqual(odd_secrets_contexts(plain), [])
        self.assertEqual(decoded_yaml_findings(plain, outside_build_yml=False), [])

    def test_an_escaped_secrets_context_is_caught_in_build_yml_and_a_composite_action_too(self) -> None:
        workflow = self.HEAD + "    steps:\n      - run: \"echo ${{ toJSON(s\\x65crets) }}\"\n"
        action = (
            "name: Action\nruns:\n  using: composite\n  steps:\n"
            "    - run: \"echo ${{ toJSON(s\\x65crets) }}\"\n      shell: bash\n"
        )
        for text in (workflow, action):
            with self.subTest(text=text):
                self.assertEqual(odd_secrets_contexts(text), [])
                self.assertEqual(decoded_yaml_findings(text, outside_build_yml=False), ["echo ${{ toJSON(secrets) }}"])

    def test_an_escaped_secrets_context_is_caught(self) -> None:
        text = self.HEAD + "    steps:\n      - run: \"echo ${{ toJSON(s\\x65crets) }}\"\n"
        self.assertEqual(odd_secrets_contexts(text), [])
        self.assertEqual(decoded_yaml_findings(text), ["echo ${{ toJSON(secrets) }}"])

    def test_a_refused_word_in_a_key_is_caught_but_a_secrets_key_is_not(self) -> None:
        self.assertEqual(decoded_yaml_findings(self.HEAD + "    \"toJSON(s\\x65crets)\": x\n"), ["toJSON(secrets)"])
        self.assertEqual(decoded_yaml_findings(self.HEAD + "    \"inh\\x65rit\": x\n"), ["inherit"])
        self.assertEqual(decoded_yaml_findings(self.HEAD + "    secrets:\n      X: y\n"), [])

    def test_without_pyyaml_the_check_fails_rather_than_skips(self) -> None:
        global yaml
        saved = yaml
        yaml = None
        try:
            with self.assertRaisesRegex(AssertionError, "PyYAML is not installed"):
                decoded_yaml_findings(self.HEAD)
        finally:
            yaml = saved


if __name__ == "__main__":
    unittest.main()
