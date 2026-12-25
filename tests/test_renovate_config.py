"""
Script: tests/test_renovate_config.py
What: Runs `renovate.json`'s own regexes against the tracked tree and joins every pin it claims to track to the file that actually holds the pin.
Doing: Compiles each custom manager's `managerFilePatterns` and `matchStrings`, requires exactly one match in the files they select, and cross-checks the captured values against the duplicate copies of the same pin elsewhere in the repository.
Why: Renovate reads this file; nothing in this repository did. A regex that stops matching is not an error to Renovate -- the dependency silently drops off the dashboard while the pin sits in the tree looking tracked.
Goal: Make a renamed key, a reindented value, a moved file, a deleted manager or a second uncoordinated copy of a pin fail here instead of quietly freezing an update.

`renovate.json` is configuration for a third-party service, so its failure mode
is not an exception anywhere: it is silence. Every one of the custom
managers below is a hand-written regex aimed at a hand-written literal in
another file. If `ci/defaults.json` gains two spaces of indentation, or
`DEFAULT_BREW_IMAGE` is renamed, or the Chunkah default moves out of the action
input block, the regex matches nothing, Renovate finds no dependency, and the
pin stops being offered for update. The tree still contains the pin. The
dashboard just stops mentioning it, and nobody notices until the pinned digest
is a year old.

So the checks here never restate what the pins are. They execute the config:

  * Each `managerFilePatterns` entry is compiled and resolved against
    `git ls-files`. A pattern that selects no tracked file is a dead manager.
  * Each `matchStrings` regex is run over every file its manager selects and
    must match exactly once. "Exactly" is the load-bearing part in both
    directions: zero means the regex stopped matching, and two means the file
    grew a second copy that Renovate would rewrite together with the first.
  * The captured `currentValue`/`currentDigest` are then joined to the other
    places the same literal is written by hand. The devcontainer digest is in
    two files; Renovate's built-in `github-actions` manager updates the
    workflow copy and the custom manager here updates ci/defaults.json, and
    nothing verified that those two mechanisms agree on one digest until now.

Renovate's regexes are JavaScript-flavoured, so named groups are spelled
`(?<name>...)` rather than Python's `(?P<name>...)`. `js_regex` rewrites just
that spelling and nothing else -- the point is to run the operator's regex, not
a paraphrase of it, so anything beyond the named-group syntax is left alone and
compiles as written or fails the test.

No PyYAML, for the reason tests/test_docs_consistency.py gives: the CI job
installs pytest, pytest-cov and ruff and nothing else, so an optional import
would skip silently the day that changed. Nothing here needs a YAML parser --
the joins are over literal image refs and version pins, which are exactly the
text these files are grepped for.

One deliberate asymmetry: the pinned `ruff` requirement appears in four tracked
files, but the custom manager covers only the three that state what CI installs
today (both workflows and CONTRIBUTING.md). `.claude/memory/corrections.md` is
a dated record of a correction, not a live claim, so it is held to the file-set
check only and not updated by Renovate. The file set itself is asserted so a
fifth copy has to be classified rather than silently joining the stale ones.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
import unittest
from pathlib import Path
from typing import ClassVar

from tests.test_labeler_config import AUTHORITY_LABELS, AUTHORITY_PREFIXES

REPO_ROOT = Path(__file__).resolve().parent.parent
RENOVATE_JSON = REPO_ROOT / "renovate.json"
DEFAULTS_JSON = REPO_ROOT / "ci" / "defaults.json"
RECHUNK_ACTION = REPO_ROOT / ".github" / "actions" / "rechunk-native-image" / "action.yml"
ARCHITECTURE_DOC = REPO_ROOT / "docs" / "architecture-overview.md"

# Files that write `ruff==<version>` by hand. The first three say what CI
# installs today and must agree; the fourth quotes the pin inside a dated
# correction entry, so it is checked for presence only.
RUFF_PIN_FILES = {
    ".github/workflows/test.yml",
    ".github/workflows/nightly-compliance.yml",
    "CONTRIBUTING.md",
    ".claude/memory/corrections.md",
}
RUFF_LIVE_PIN_FILES = RUFF_PIN_FILES - {".claude/memory/corrections.md"}

# Files that write the privileged build container's digest by hand. Renovate's
# built-in github-actions manager owns the workflow copy; the custom manager in
# renovate.json owns the ci/defaults.json copy.
DEVCONTAINER_DIGEST_FILES = {
    ".github/workflows/build.yml",
    "ci/defaults.json",
}

# Every custom manager, keyed by the dependency it declares, mapped to the
# tracked files its managerFilePatterns must select. Set equality against this
# table is what makes deleting a manager fail: a manager that is simply gone
# breaks no regex and matches no file, so nothing else here would notice.
EXPECTED_MANAGERS = {
    "quay.io/coreos/chunkah": {
        ".github/actions/rechunk-native-image/action.yml",
        "docs/architecture-overview.md",
    },
    "openzfs/zfs": {"ci/defaults.json"},
    "ghcr.io/ublue-os/devcontainer": {"ci/defaults.json"},
    "ghcr.io/ublue-os/brew": {"ci/defaults.json"},
    "ruff": RUFF_LIVE_PIN_FILES,
    "sigstore/cosign": {
        ".github/actions/install-signing-tools/action.yml",
        "docs/architecture-overview.md",
    },
    "bootc-dev/bcvk": {".github/workflows/boot-test.yml"},
    "casey/just": {".github/actions/prepare-main-akmods/action.yml"},
    "cosmic-ray": {".github/workflows/test.yml", "CONTRIBUTING.md"},
}


def js_regex(pattern: str) -> re.Pattern[str]:
    """Compile a Renovate (JavaScript) regex under Python's `re`.

    Only the named-group spelling differs for the patterns this repository
    uses: JavaScript writes `(?<name>...)`, Python writes `(?P<name>...)`.
    Lookbehind (`(?<=`, `(?<!`) shares the prefix and must not be rewritten.
    """
    return re.compile(re.sub(r"\(\?<(?![=!])", "(?P<", pattern))


def file_pattern(pattern: str) -> re.Pattern[str]:
    """Compile one `managerFilePatterns` entry.

    Renovate accepts either a glob or a `/regex/` string here. Every entry in
    this repository uses the regex form, and that is asserted rather than
    guessed: a glob silently reaching a different set of files is precisely the
    drift these tests exist to catch.
    """
    if not (pattern.startswith("/") and pattern.endswith("/") and len(pattern) > 2):
        raise AssertionError(f"managerFilePatterns entry is not in /regex/ form: {pattern!r}")
    return js_regex(pattern[1:-1])


def tracked_files() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    files = result.stdout.split("\n")
    return [name for name in files if name]


def read(name: str) -> str:
    return (REPO_ROOT / name).read_text(encoding="utf-8")


def load_config() -> dict:
    return json.loads(RENOVATE_JSON.read_text(encoding="utf-8"))


def managers_by_dep(config: dict) -> dict[str, dict]:
    managers = config["customManagers"]
    by_dep: dict[str, dict] = {}
    for manager in managers:
        dep = manager["depNameTemplate"]
        if dep in by_dep:
            raise AssertionError(f"two custom managers declare depNameTemplate {dep!r}")
        by_dep[dep] = manager
    return by_dep


def selected_files(manager: dict, tracked: list[str]) -> set[str]:
    patterns = [file_pattern(entry) for entry in manager["managerFilePatterns"]]
    return {name for name in tracked if any(pattern.search(name) for pattern in patterns)}


def captures(manager: dict, name: str) -> list[dict[str, str | None]]:
    """Every match of every matchString of `manager` in tracked file `name`."""
    found: list[dict[str, str | None]] = []
    text = read(name)
    for match_string in manager["matchStrings"]:
        found.extend(match.groupdict() for match in js_regex(match_string).finditer(text))
    return found


def sole_capture(manager: dict, name: str) -> dict[str, str | None]:
    found = captures(manager, name)
    if len(found) != 1:
        raise AssertionError(
            f"{manager['depNameTemplate']}: expected exactly one match in {name}, got {len(found)}"
        )
    return found[0]


# The two dependencies Renovate produces for the build container digest, as
# packageRules see them. The workflow copy comes from the built-in
# github-actions manager, which reads a job's `container: image:` as a docker
# dependency of depType "container"; a digest-only reference has no tag, so it
# has no currentValue. The ci/defaults.json copy comes from the custom regex
# manager, which has no depType and takes its currentValue from
# currentValueTemplate. A digest bump is updateType "digest" for both.
DEVCONTAINER_DEPENDENCIES = (
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/build.yml",
        "packageName": "ghcr.io/ublue-os/devcontainer",
        "depName": "ghcr.io/ublue-os/devcontainer",
        "datasource": "docker",
        "depType": "container",
        "currentValue": None,
        "updateType": "digest",
    },
    {
        "manager": "custom.regex",
        "fileName": "ci/defaults.json",
        "packageName": "ghcr.io/ublue-os/devcontainer",
        "depName": "ghcr.io/ublue-os/devcontainer",
        "datasource": "docker",
        "depType": None,
        "currentValue": "latest",
        "updateType": "digest",
    },
)

# The one group every minor, patch and digest update goes into, so there is one
# Renovate PR a week, which merges itself once CI is green. The dependencies below are the shapes
# Renovate offered in the week of 2026-10-26, as packageRules see them, plus
# the updates the group must leave alone. The devcontainer copies above belong
# to the group too.
WEEKLY_GROUP = "weekly dependency updates"

WEEKLY_DEPENDENCIES = (
    {
        "manager": "custom.regex",
        "fileName": "ci/defaults.json",
        "packageName": "ghcr.io/ublue-os/brew",
        "depName": "ghcr.io/ublue-os/brew",
        "datasource": "docker",
        "depType": None,
        "currentValue": "latest",
        "updateType": "digest",
    },
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/ai-fix.yml",
        "packageName": "anthropics/claude-code-action",
        "depName": "anthropics/claude-code-action",
        "datasource": "github-tags",
        "depType": "action",
        "currentValue": "v1.0.253",
        "updateType": "patch",
    },
    {
        "manager": "custom.regex",
        "fileName": ".github/workflows/test.yml",
        "packageName": "ruff",
        "depName": "ruff",
        "datasource": "pypi",
        "depType": None,
        "currentValue": "0.16.4",
        "updateType": "minor",
    },
    {
        "manager": "custom.regex",
        "fileName": "CONTRIBUTING.md",
        "packageName": "ruff",
        "depName": "ruff",
        "datasource": "pypi",
        "depType": None,
        "currentValue": "0.16.4",
        "updateType": "minor",
    },
)

# A cosign minor or major bump waits for the owner and a patch bump goes to the hive (owner
# decision, 2026-11-30). Renovate automerges a group only when every update in it may automerge,
# so cosign gets its own PR instead of holding back the week's group.
COSIGN_DEPENDENCIES = (
    {
        "manager": "custom.regex",
        "fileName": ".github/actions/install-signing-tools/action.yml",
        "packageName": "sigstore/cosign",
        "depName": "sigstore/cosign",
        "datasource": "github-releases",
        "depType": None,
        "currentValue": "v3.1.3",
        "updateType": "patch",
    },
    {
        "manager": "custom.regex",
        "fileName": "docs/architecture-overview.md",
        "packageName": "sigstore/cosign",
        "depName": "sigstore/cosign",
        "datasource": "github-releases",
        "depType": None,
        "currentValue": "v3.1.3",
        "updateType": "patch",
    },
)

UNGROUPED_DEPENDENCIES = (
    *COSIGN_DEPENDENCIES,
    {
        "manager": "custom.regex",
        "fileName": "ci/defaults.json",
        "packageName": "openzfs/zfs",
        "depName": "openzfs/zfs",
        "datasource": "github-releases",
        "depType": None,
        "currentValue": "2.4",
        "updateType": "minor",
    },
    {
        "manager": "custom.regex",
        "fileName": ".github/actions/rechunk-native-image/action.yml",
        "packageName": "quay.io/coreos/chunkah",
        "depName": "quay.io/coreos/chunkah",
        "datasource": "docker",
        "depType": None,
        "currentValue": "v0.7.0",
        "updateType": "patch",
    },
    {
        "manager": "github-actions",
        "fileName": ".github/workflows/ai-fix.yml",
        "packageName": "anthropics/claude-code-action",
        "depName": "anthropics/claude-code-action",
        "datasource": "github-tags",
        "depType": "action",
        "currentValue": "v1.0.253",
        "updateType": "major",
    },
)

# packageRules match keys this file knows how to evaluate, mapped to the
# dependency field each one reads.
RULE_MATCH_FIELDS = {
    "matchPackageNames": "packageName",
    "matchDepNames": "depName",
    "matchManagers": "manager",
    "matchFileNames": "fileName",
    "matchDatasources": "datasource",
    "matchDepTypes": "depType",
    "matchUpdateTypes": "updateType",
    "matchCurrentValue": "currentValue",
}


def pattern_matches(pattern: str, value: str | None) -> bool:
    """One Renovate match pattern: `/regex/`, a glob, or an exact string."""
    if value is None:
        return False
    if len(pattern) > 2 and pattern.startswith("/") and pattern.endswith("/"):
        return js_regex(pattern[1:-1]).search(value) is not None
    return fnmatch.fnmatchcase(value, pattern)


def patterns_match(patterns: list[str] | str, value: str | None) -> bool:
    """A list of patterns: any positive one matches and no `!` one does."""
    if isinstance(patterns, str):
        patterns = [patterns]
    positive = [pattern for pattern in patterns if not pattern.startswith("!")]
    negative = [pattern[1:] for pattern in patterns if pattern.startswith("!")]
    if positive and not any(pattern_matches(pattern, value) for pattern in positive):
        return False
    return not any(pattern_matches(pattern, value) for pattern in negative)


def resolve_package_rules(rules: list[dict], dependency: dict) -> dict:
    """Apply every rule whose match keys all match, in order; later values win."""
    settings: dict = {}
    for rule in rules:
        keys = [key for key in rule if key.startswith(("match", "exclude"))]
        unknown = sorted(set(keys) - set(RULE_MATCH_FIELDS))
        if unknown:
            raise AssertionError(f"packageRule uses unmodelled match keys {unknown}: {rule}")
        if all(patterns_match(rule[key], dependency[RULE_MATCH_FIELDS[key]]) for key in keys):
            settings.update({key: value for key, value in rule.items() if key not in keys})
    return settings


class CustomManagerTests(unittest.TestCase):
    """The regex managers must select real files and match them exactly once."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.managers = managers_by_dep(cls.config)

    def test_the_set_of_tracked_dependencies_is_the_expected_one(self) -> None:
        """A deleted manager breaks nothing and matches nothing, so name them all here."""
        self.assertEqual(set(self.managers), set(EXPECTED_MANAGERS))

    def test_every_manager_selects_the_tracked_files_it_is_aimed_at(self) -> None:
        """A pattern that resolves to no tracked file is a manager that does nothing."""
        for dep, expected in EXPECTED_MANAGERS.items():
            with self.subTest(dep=dep):
                self.assertEqual(selected_files(self.managers[dep], self.tracked), expected)

    def test_every_manager_declares_a_regex_type_and_a_datasource(self) -> None:
        for dep, manager in self.managers.items():
            with self.subTest(dep=dep):
                self.assertEqual(manager["customType"], "regex")
                self.assertTrue(manager["datasourceTemplate"])
                self.assertTrue(manager["description"].strip())

    def test_every_matchstring_matches_its_file_exactly_once(self) -> None:
        """Zero matches means the pin went untracked; two means one bump would rewrite both."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                with self.subTest(dep=dep, file=name):
                    self.assertEqual(len(captures(self.managers[dep], name)), 1)

    def test_every_manager_captures_a_version_or_a_digest(self) -> None:
        """Renovate has nothing to compare against if neither group is captured."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                with self.subTest(dep=dep, file=name):
                    groups = sole_capture(self.managers[dep], name)
                    self.assertTrue(
                        groups.get("currentValue") or groups.get("currentDigest"),
                        f"{dep} in {name} captured neither currentValue nor currentDigest",
                    )

    def test_a_digest_only_manager_names_the_tag_whose_digest_it_follows(self) -> None:
        """Renovate needs currentValueTemplate when the ref carries no version to read."""
        for dep, expected in EXPECTED_MANAGERS.items():
            for name in expected:
                groups = sole_capture(self.managers[dep], name)
                if groups.get("currentValue"):
                    continue
                with self.subTest(dep=dep, file=name):
                    self.assertTrue(
                        self.managers[dep].get("currentValueTemplate"),
                        f"{dep} captures only a digest but names no currentValueTemplate",
                    )


class PinJoinTests(unittest.TestCase):
    """What each manager captures, joined to the other hand-written copies of it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.managers = managers_by_dep(cls.config)
        cls.defaults = json.loads(DEFAULTS_JSON.read_text(encoding="utf-8"))

    def test_the_devcontainer_digest_is_one_digest_in_all_three_files(self) -> None:
        """Two different mechanisms update these copies; nothing checked they agree."""
        found: dict[str, set[str]] = {}
        for name in self.tracked:
            digests = set(
                re.findall(
                    r"ghcr\.io/ublue-os/devcontainer@(sha256:[0-9a-f]{64})",
                    read(name),
                )
            )
            if digests:
                found[name] = digests
        self.assertEqual(set(found), DEVCONTAINER_DIGEST_FILES)
        self.assertEqual(
            {digest for digests in found.values() for digest in digests},
            {self.defaults["DEFAULT_BUILD_CONTAINER_IMAGE"].split("@", 1)[1]},
        )

    def test_the_devcontainer_manager_captures_the_digest_defaults_json_holds(self) -> None:
        groups = sole_capture(self.managers["ghcr.io/ublue-os/devcontainer"], "ci/defaults.json")
        self.assertEqual(
            groups["currentDigest"],
            self.defaults["DEFAULT_BUILD_CONTAINER_IMAGE"].split("@", 1)[1],
        )

    def test_the_brew_manager_captures_the_digest_defaults_json_holds(self) -> None:
        groups = sole_capture(self.managers["ghcr.io/ublue-os/brew"], "ci/defaults.json")
        self.assertEqual(
            groups["currentDigest"],
            self.defaults["DEFAULT_BREW_IMAGE"].split("@", 1)[1],
        )

    def test_both_payload_pins_are_digest_pinned_not_tag_pinned(self) -> None:
        """The managers capture a digest, which is only meaningful if the ref has one."""
        for key in ("DEFAULT_BUILD_CONTAINER_IMAGE", "DEFAULT_BREW_IMAGE"):
            with self.subTest(key=key):
                self.assertRegex(self.defaults[key], r"@sha256:[0-9a-f]{64}$")

    def test_the_chunkah_manager_captures_the_action_input_default(self) -> None:
        groups = sole_capture(
            self.managers["quay.io/coreos/chunkah"],
            RECHUNK_ACTION.relative_to(REPO_ROOT).as_posix(),
        )
        default = re.search(
            r"default:\s*(quay\.io/coreos/chunkah:\S+)",
            RECHUNK_ACTION.read_text(encoding="utf-8"),
        )
        self.assertIsNotNone(default, "the rechunk action declares no chunkah default")
        self.assertEqual(
            default.group(1),
            f"quay.io/coreos/chunkah:{groups['currentValue']}@{groups['currentDigest']}",
        )

    def test_the_zfs_manager_captures_the_configured_minor_line(self) -> None:
        groups = sole_capture(self.managers["openzfs/zfs"], "ci/defaults.json")
        self.assertEqual(groups["currentValue"], self.defaults["DEFAULT_ZFS_MINOR_VERSION"])

    def test_the_zfs_extract_template_reads_the_tags_this_repo_parses(self) -> None:
        """Two hand-written regexes over one upstream naming scheme, run against it.

        `ci_tools/zfs_release.py` decides which upstream tags are releases;
        `extractVersionTemplate` decides which part of a tag Renovate compares.
        A template narrowed to three components would extract nothing from the
        real tags and the minor line would stop being offered.
        """
        from ci_tools.zfs_release import RELEASE_TAG_RE

        template = js_regex(self.managers["openzfs/zfs"]["extractVersionTemplate"])
        minor = self.defaults["DEFAULT_ZFS_MINOR_VERSION"]
        for patch in ("0", "3", "11"):
            tag = f"zfs-{minor}.{patch}"
            with self.subTest(tag=tag):
                self.assertIsNotNone(RELEASE_TAG_RE.match(tag))
                extracted = template.search(tag)
                self.assertIsNotNone(extracted, f"extractVersionTemplate misses {tag}")
                self.assertEqual(extracted.group("version"), minor)

    def test_every_ruff_pin_in_the_tree_is_a_known_copy(self) -> None:
        """A new copy has to be classified, not silently left to go stale."""
        found = {
            name
            for name in self.tracked
            if re.search(r"ruff==\d+\.\d+\.\d+", read(name))
        }
        self.assertEqual(found, RUFF_PIN_FILES)

    def test_the_live_ruff_pins_all_name_one_version(self) -> None:
        """Renovate updates these copies together, and they must name one version."""
        versions = {
            name: set(re.findall(r"ruff==(\d+\.\d+\.\d+)", read(name)))
            for name in sorted(RUFF_LIVE_PIN_FILES)
        }
        self.assertEqual(len({v for values in versions.values() for v in values}), 1, versions)

    def test_the_ruff_manager_captures_the_version_test_yml_installs(self) -> None:
        groups = sole_capture(self.managers["ruff"], ".github/workflows/test.yml")
        installed = set(re.findall(r"ruff==(\d+\.\d+\.\d+)", read(".github/workflows/test.yml")))
        self.assertEqual({groups["currentValue"]}, installed)

    def test_every_cosmic_ray_copy_names_one_version(self) -> None:
        """Renovate updates these copies together, and they must name one version."""
        versions = {
            name: sole_capture(self.managers["cosmic-ray"], name)["currentValue"]
            for name in sorted(EXPECTED_MANAGERS["cosmic-ray"])
        }
        self.assertEqual(len(set(versions.values())), 1, versions)


# A release asset URL: owner/repo, then the tag (absent for `latest/download`). Both parts
# accept `${VAR}`, so a URL built from variables is found and then has to be accounted for.
RELEASE_DOWNLOAD_RE = re.compile(
    r"""github\.com/([^\s"']+?)/releases/(?:latest/download|download/([^/\s"']+))/"""
)
WORKFLOW_OR_ACTION_RE = re.compile(
    r"^\.github/(?:workflows/[^/]+|actions/.+/action)\.ya?ml$"
)


def release_downloads(text: str) -> list[tuple[str, str]]:
    """(owner/repo, tag) for every release download outside a comment line."""
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    found = [(match[1], match[2] or "latest") for match in RELEASE_DOWNLOAD_RE.finditer(code)]
    found.extend(("gh release download", "") for _ in re.finditer(r"\bgh release download\b", code))
    return found


def written_as(text: str, written: str, value: str) -> bool:
    """`written` is `value` itself, or a `${VAR}` that the file sets to `value`."""
    if written == value:
        return True
    variable = re.fullmatch(r"\$\{(\w+)\}", written)
    return bool(variable) and f'{variable[1]}: "{value}"' in text


def unread_downloads(files: dict[str, str], managers: dict[str, dict]) -> list[str]:
    """Release downloads whose version and checksum no manager reads."""
    problems: list[str] = []
    for name, text in files.items():
        downloads = release_downloads(text)
        repos = [repo for repo, _ in downloads]
        for repo, tag in downloads:
            problem = f"{name}: {repo} {tag}".rstrip()
            manager = managers.get(repo)
            if manager is None or repos.count(repo) != 1:
                problems.append(problem)
                continue
            if not any(file_pattern(p).search(name) for p in manager["managerFilePatterns"]):
                problems.append(problem)
                continue
            found = [
                match.groupdict()
                for match_string in manager["matchStrings"]
                for match in js_regex(match_string).finditer(text)
            ]
            if len(found) != 1:
                problems.append(problem)
                continue
            version = found[0].get("currentValue")
            digest = found[0].get("currentDigest")
            checked = re.findall(r'echo "([0-9a-f]{64}|\$\{\w+\})  ', text)
            if not (
                version
                and digest
                and written_as(text, tag, version)
                and any(written_as(text, value, digest) for value in checked)
            ):
                problems.append(problem)
    return problems


class ReleaseDownloadTests(unittest.TestCase):
    """A downloaded release that no manager reads never gets offered an update."""

    DIGEST = "a" * 64
    OTHER = "b" * 64
    MANAGERS: ClassVar[dict[str, dict]] = {
        "owner/tool": {
            "managerFilePatterns": ["/^\\.github/workflows/x\\.yml$/"],
            "matchStrings": [
                'V: "(?<currentValue>[0-9.]+)"\\s+S: "(?<currentDigest>[0-9a-f]{64})"'
            ],
        }
    }
    URL = "curl https://github.com/owner/tool/releases/download/${V}/tool.tar.gz\n"
    PINS = f'V: "1.0.0"\nS: "{DIGEST}"\n'
    CHECK = 'echo "${S}  tool.tar.gz" | sha256sum -c -\n'

    def problems(self, text: str, name: str = ".github/workflows/x.yml") -> list[str]:
        return unread_downloads({name: text}, self.MANAGERS)

    def test_every_release_download_in_the_tree_is_read_by_a_manager(self) -> None:
        files = {name: read(name) for name in tracked_files() if WORKFLOW_OR_ACTION_RE.match(name)}
        self.assertEqual(
            {repo for text in files.values() for repo, _ in release_downloads(text)},
            {"bootc-dev/bcvk", "casey/just"},
        )
        self.assertEqual(unread_downloads(files, managers_by_dep(load_config())), [])

    def test_a_download_whose_version_and_checksum_are_read_passes(self) -> None:
        self.assertEqual(self.problems(self.PINS + self.URL + self.CHECK), [])

    def test_a_download_no_manager_reads_is_reported(self) -> None:
        good = self.PINS + self.URL + self.CHECK
        cases = {
            "no manager for the repository": good.replace("owner/tool", "owner/other"),
            "version not the captured one": good.replace("${V}", "2.0.0"),
            "latest": good.replace("download/${V}", "latest/download"),
            "no checksum check": self.PINS + self.URL,
            "another checksum checked": good.replace("${S}  ", self.OTHER + "  "),
            "pins not matched": good.replace('S: "', 'T: "'),
            "second download": good + self.URL,
            "gh": "gh release download v1.0.0 --repo owner/tool\n",
        }
        for label, text in cases.items():
            with self.subTest(label):
                self.assertNotEqual(self.problems(text), [])

    def test_a_file_the_manager_does_not_select_is_reported(self) -> None:
        text = self.PINS + self.URL + self.CHECK
        self.assertNotEqual(self.problems(text, ".github/workflows/y.yml"), [])


class PackageRuleTests(unittest.TestCase):
    """The rules that decide what may merge itself, and what is deliberately untracked."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.rules = cls.config["packageRules"]
        cls.managers = managers_by_dep(cls.config)

    def test_automerge_is_on_only_for_non_major_updates_in_one_rule(self) -> None:
        """AGENTS.md section 10 pre-approves patch, minor, digest and pin updates; majors stay manual."""
        self.assertNotIn("automerge", self.config)
        on = [rule for rule in self.rules if rule.get("automerge") is True]
        self.assertEqual(len(on), 1, on)
        self.assertEqual(
            set(on[0]["matchUpdateTypes"]), {"minor", "patch", "digest", "pin", "pinDigest"}
        )
        # No narrowing key: every dependency's non-major update is covered, and later rules
        # are what turn it back off.
        self.assertEqual(set(on[0]), {"description", "automerge", "matchUpdateTypes"})
        self.assertIs(self.rules[0], on[0], "a later rule must be able to turn automerge back off")

    def test_renovate_merges_through_its_own_pr_merge_not_githubs_auto_merge(self) -> None:
        """GitHub's native auto-merge would have waited for code owner review (required until
        2026-11-23) and ignored the bypass."""
        self.assertIs(self.config["platformAutomerge"], False)
        self.assertEqual(self.config["automergeType"], "pr")
        for rule in self.rules:
            with self.subTest(rule=rule["description"][:60]):
                self.assertNotIn("platformAutomerge", rule)
                self.assertNotIn("automergeType", rule)

    def test_a_major_update_never_automerges(self) -> None:
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES, *UNGROUPED_DEPENDENCIES):
            major = {**dependency, "updateType": "major"}
            with self.subTest(dependency=dependency["packageName"]):
                self.assertIsNot(resolve_package_rules(self.rules, major).get("automerge"), True)

    def test_openzfs_and_cosign_updates_never_automerge(self) -> None:
        """Renovate never merges these itself. A cosign patch is merged by the hive instead."""
        openzfs = [dep for dep in UNGROUPED_DEPENDENCIES if dep["packageName"] == "openzfs/zfs"]
        self.assertEqual(len(openzfs), 1)
        for dependency in openzfs:
            for update_type in ("minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)
        for dependency in COSIGN_DEPENDENCIES:
            for update_type in ("major", "minor", "patch"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)

    def test_every_rule_that_turns_automerge_off_also_sets_the_hold_label(self) -> None:
        """`automerge: false` only stops Renovate. The hive's merge path for trusted bots does
        not read Renovate's rules, so the `hold` label is what keeps it from merging the PR."""
        off = [rule for rule in self.rules if rule.get("automerge") is False]
        self.assertEqual(
            len(off), 4, "the OpenZFS, cosmic-ray and two cosign rules are the only ones expected"
        )
        for rule in off:
            with self.subTest(rule=rule["description"][:60]):
                self.assertNotIn("addLabels", rule)
                if rule.get("labels") == ["hive-review"]:
                    # The cosign patch and cosmic-ray rules: Renovate stays out, the hive merges.
                    self.assertIn(
                        rule.get("matchPackageNames"), (["sigstore/cosign"], ["cosmic-ray"])
                    )
                    self.assertEqual(rule.get("labels"), ["hive-review"])
                    self.assertIn("automerge stays false", rule["description"])
                else:
                    self.assertEqual(rule.get("labels"), ["hold"])
                    self.assertIn("`hold`", rule["description"])
                    self.assertIn("automerge: false", rule["description"])

    def test_openzfs_and_cosign_updates_carry_hold_and_never_hive_review(self) -> None:
        """OpenZFS and a cosign minor or major wait for the owner; a cosign patch goes to the hive."""
        openzfs = [dep for dep in UNGROUPED_DEPENDENCIES if dep["packageName"] == "openzfs/zfs"]
        self.assertEqual(len(openzfs), 1)
        for dependency in openzfs:
            for update_type in ("major", "minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(dependency=dependency["packageName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("labels"), ["hold"])
                    self.assertNotIn("addLabels", settings)
        for dependency in COSIGN_DEPENDENCIES:
            for update_type in ("major", "minor"):
                with self.subTest(dependency=dependency["fileName"], update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("labels"), ["hold"])
                    self.assertNotIn("addLabels", settings)
            with self.subTest(dependency=dependency["fileName"], update_type="patch"):
                settings = resolve_package_rules(self.rules, {**dependency, "updateType": "patch"})
                self.assertEqual(settings.get("labels"), ["hive-review"])
                self.assertIs(settings.get("automerge"), False)
                self.assertNotIn("addLabels", settings)

    def test_routine_updates_carry_hive_review(self) -> None:
        """The hive merges a green PR with this opt-in label right away."""
        routine = (
            *WEEKLY_DEPENDENCIES,
            *DEVCONTAINER_DEPENDENCIES,
            *(dep for dep in UNGROUPED_DEPENDENCIES if dep["packageName"] == "quay.io/coreos/chunkah"),
        )
        for dependency in routine:
            for update_type in ("minor", "patch", "digest", "pin", "pinDigest"):
                with self.subTest(
                    dependency=f"{dependency['packageName']} in {dependency['fileName']}",
                    update_type=update_type,
                ):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertEqual(settings.get("labels"), ["hive-review"])

    def test_a_major_update_gets_no_label(self) -> None:
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES, *UNGROUPED_DEPENDENCIES):
            if dependency["packageName"] in {"openzfs/zfs", "sigstore/cosign"}:
                continue
            major = {**dependency, "updateType": "major"}
            with self.subTest(dependency=dependency["packageName"]):
                settings = resolve_package_rules(self.rules, major)
                self.assertNotIn("labels", settings)
                self.assertNotIn("addLabels", settings)

    def test_the_hive_review_rule_sits_before_the_hold_rules(self) -> None:
        """Renovate applies matching rules in order and `labels` replaces, so a hold rule
        listed first would lose its label to this one."""
        hive_review = [
            rule
            for rule in self.rules
            if rule.get("labels") == ["hive-review"] and "matchPackageNames" not in rule
        ]
        self.assertEqual(len(hive_review), 1)
        self.assertEqual(
            set(hive_review[0]), {"description", "labels", "matchUpdateTypes"}
        )
        self.assertEqual(
            set(hive_review[0]["matchUpdateTypes"]),
            {"minor", "patch", "digest", "pin", "pinDigest"},
        )
        position = self.rules.index(hive_review[0])
        for rule in self.rules:
            if rule.get("labels") == ["hold"]:
                self.assertLess(position, self.rules.index(rule))
        self.assertEqual(
            sorted(label for rule in self.rules for label in rule.get("labels", [])),
            ["hive-review", "hive-review", "hive-review", "hold", "hold"],
        )

    def test_the_cosign_patch_rule_sits_after_the_hive_review_rule_and_leaves_the_group_out(self) -> None:
        """Owner decision, 2026-11-30: a cosign patch goes to the hive; minor and major wait."""
        patch_rules = [
            rule for rule in self.rules if rule.get("matchUpdateTypes") == ["patch"]
        ]
        self.assertEqual(len(patch_rules), 1)
        rule = patch_rules[0]
        self.assertEqual(rule["matchPackageNames"], ["sigstore/cosign"])
        self.assertIs(rule["automerge"], False)
        self.assertEqual(rule["labels"], ["hive-review"])
        routine = next(r for r in self.rules if r.get("matchUpdateTypes") and "labels" in r)
        self.assertLess(self.rules.index(routine), self.rules.index(rule))
        for dependency in COSIGN_DEPENDENCIES:
            with self.subTest(dependency=dependency["fileName"]):
                settings = resolve_package_rules(self.rules, {**dependency, "updateType": "patch"})
                self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)
                self.assertNotIn("hold", settings.get("labels", []))

    def test_a_cosmic_ray_update_goes_to_the_hive_in_its_own_pr(self) -> None:
        """CI on the update's own PR does not run the new release, so Renovate must not merge it."""
        for name in sorted(EXPECTED_MANAGERS["cosmic-ray"]):
            dependency = {
                "manager": "custom.regex",
                "fileName": name,
                "packageName": "cosmic-ray",
                "depName": "cosmic-ray",
                "datasource": "pypi",
                "depType": None,
                "currentValue": "8.7.0",
            }
            for update_type in ("minor", "patch"):
                with self.subTest(file=name, update_type=update_type):
                    settings = resolve_package_rules(
                        self.rules, {**dependency, "updateType": update_type}
                    )
                    self.assertIs(settings.get("automerge"), False)
                    self.assertEqual(settings.get("labels"), ["hive-review"])
                    self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)

    def test_github_actions_releases_wait_three_days(self) -> None:
        """Non-major action updates merge without the owner; the wait is the window to catch a bad release."""
        ages = [rule for rule in self.rules if "minimumReleaseAge" in rule]
        self.assertEqual(len(ages), 2)
        self.assertEqual(ages[0].get("matchManagers"), ["github-actions"])
        self.assertEqual(ages[0]["minimumReleaseAge"], "3 days")
        self.assertNotIn("minimumReleaseAge", self.config)

    def test_downloaded_build_tool_releases_wait_three_days(self) -> None:
        """just runs in the privileged akmods build and its checksum comes from the same release."""
        managers = managers_by_dep(self.config)
        for name in ("casey/just", "bootc-dev/bcvk"):
            with self.subTest(name=name):
                dependency = {
                    "manager": "custom.regex",
                    "fileName": next(iter(EXPECTED_MANAGERS[name])),
                    "packageName": name,
                    "depName": name,
                    "datasource": managers[name]["datasourceTemplate"],
                    "depType": None,
                    "currentValue": "1.0.0",
                    "updateType": "patch",
                }
                settings = resolve_package_rules(self.rules, dependency)
                self.assertEqual(settings.get("minimumReleaseAge"), "3 days")

    def test_no_other_identity_can_ride_renovates_bypass(self) -> None:
        """A commit listed here would merge under Renovate's bypass without owner review."""
        self.assertNotIn("gitIgnoredAuthors", self.config)

    def test_every_rule_says_why_it_exists(self) -> None:
        for index, rule in enumerate(self.rules):
            with self.subTest(index=index):
                self.assertTrue(rule.get("description", "").strip())

    def test_pin_and_pindigest_updates_automerge(self) -> None:
        matching = [
            rule
            for rule in self.rules
            if "automerge" in rule
            and {"pin", "pinDigest"} <= set(rule.get("matchUpdateTypes", []))
        ]
        self.assertEqual(len(matching), 1, "no single rule covers both pin and pinDigest")
        self.assertIs(matching[0]["automerge"], True)

    def test_every_matchpackagenames_rule_names_a_dependency_a_manager_actually_produces(self) -> None:
        """`matchPackageNames` is matched exactly; a near-miss name silences the rule."""
        matching = [
            rule
            for rule in self.rules
            if "matchPackageNames" in rule and rule.get("groupName") != WEEKLY_GROUP
        ]
        expected = {"openzfs/zfs", "sigstore/cosign", "cosmic-ray", "ghcr.io/ublue-os/devcontainer"}
        seen = {tuple(rule["matchPackageNames"]) for rule in matching}
        self.assertEqual(seen, {(name,) for name in expected})
        for rule in matching:
            names = rule["matchPackageNames"]
            self.assertEqual(len(names), 1)
            with self.subTest(rule=rule["description"][:60]):
                self.assertIn(names[0], self.managers)
                if names[0] == "ghcr.io/ublue-os/devcontainer":
                    # A digest update; it automerges with the rest of the weekly group.
                    self.assertNotIn("automerge", rule)
                else:
                    self.assertIs(rule["automerge"], False)

    def test_both_copies_of_the_devcontainer_digest_move_in_one_pr(self) -> None:
        """Two managers update the two copies; only a shared group puts them in one PR.

        Each copy alone fails test_the_devcontainer_digest_is_one_digest_in_all_three_files,
        so two PRs for one bump could never merge.
        """
        matching = [
            rule
            for rule in self.rules
            if rule.get("matchPackageNames") == ["ghcr.io/ublue-os/devcontainer"]
        ]
        self.assertEqual(len(matching), 1)
        self.assertTrue(matching[0].get("groupName", "").strip())
        self.assertNotIn("matchManagers", matching[0])
        self.assertNotIn("matchFileNames", matching[0])

    def test_every_rule_leaves_both_devcontainer_copies_in_one_live_group(self) -> None:
        """Resolve every packageRule against both copies, the way Renovate would.

        Naming the group on one rule is not enough. A narrowing key on that rule
        (`matchDepTypes`, `matchUpdateTypes`, `matchCurrentValue`) makes it apply
        to only one copy, and a later rule can still regroup or disable one copy,
        since Renovate applies matching rules in order and the last value wins.
        Either way one bump becomes two PRs again, and neither can merge.
        """
        for copy in DEVCONTAINER_DEPENDENCIES:
            with self.subTest(copy=copy["fileName"]):
                self.assertIn(copy["packageName"], self.managers)
        resolved = [resolve_package_rules(self.rules, copy) for copy in DEVCONTAINER_DEPENDENCIES]
        for copy, settings in zip(DEVCONTAINER_DEPENDENCIES, resolved, strict=True):
            with self.subTest(copy=copy["fileName"]):
                self.assertIsNot(settings.get("enabled"), False, "this copy is never updated")
                self.assertTrue((settings.get("groupName") or "").strip(), "no group")
        self.assertEqual(resolved[0].get("groupName"), resolved[1].get("groupName"))
        # A shared group is not enough: a setting only one copy gets, such as a release-age
        # wait, holds that copy back while the other moves, and the group's PR splits the pin.
        for settings in resolved:
            settings.pop("description", None)
        self.assertEqual(resolved[0], resolved[1])

    def test_the_weekly_group_gathers_every_minor_patch_and_digest_update(self) -> None:
        """One Renovate PR a week, instead of one per dependency, and it merges itself.

        Renovate automerges a group only when every update in it may automerge, so one update
        in the group with automerge off would hold the whole week's PR for the owner.
        """
        for dependency in (*WEEKLY_DEPENDENCIES, *DEVCONTAINER_DEPENDENCIES):
            with self.subTest(dependency=f"{dependency['packageName']} in {dependency['fileName']}"):
                settings = resolve_package_rules(self.rules, dependency)
                self.assertEqual(settings.get("groupName"), WEEKLY_GROUP)
                self.assertIsNot(settings.get("enabled"), False)
                self.assertIs(settings.get("automerge"), True)

    def test_the_weekly_group_leaves_out_the_updates_that_stay_on_their_own(self) -> None:
        """An OpenZFS line is a decision, Chunkah needs no owner, and a major stays apart."""
        for dependency in UNGROUPED_DEPENDENCIES:
            with self.subTest(dependency=f"{dependency['packageName']} {dependency['updateType']}"):
                settings = resolve_package_rules(self.rules, dependency)
                self.assertNotEqual(settings.get("groupName"), WEEKLY_GROUP)

    def test_the_weekly_group_leaves_out_only_dependencies_a_manager_produces(self) -> None:
        """A near-miss name after `!` would quietly pull that dependency into the group."""
        matching = [rule for rule in self.rules if rule.get("groupName") == WEEKLY_GROUP]
        self.assertEqual(len(matching), 1)
        names = matching[0]["matchPackageNames"]
        self.assertTrue(all(name.startswith("!") for name in names), names)
        self.assertEqual(
            {name[1:] for name in names},
            {"openzfs/zfs", "quay.io/coreos/chunkah", "sigstore/cosign", "cosmic-ray"},
        )
        for name in names:
            with self.subTest(name=name):
                self.assertIn(name[1:], self.managers)

    def test_the_rule_resolver_refuses_a_match_key_it_does_not_model(self) -> None:
        """A rule keyed on something new must be modelled, not read as matching."""
        rule = {"matchJsonata": ["true"], "groupName": "x"}
        with self.assertRaises(AssertionError):
            resolve_package_rules([rule], DEVCONTAINER_DEPENDENCIES[0])

    def test_a_docker_match_with_no_digest_is_exempt_from_digest_pinning(self) -> None:
        """config:best-practices digest-pins every docker dependency.

        A match that captures no digest (a version named in prose, say) has nothing
        a pin could write, so Renovate queues a pinDigest update that can never
        apply. Every such file needs a `pinDigests: false` rule, and a rule that
        exempts anything else would silently stop pinning a real image reference.
        """
        tracked = tracked_files()
        digestless: set[str] = set()
        for manager in self.managers.values():
            if manager["datasourceTemplate"] != "docker":
                continue
            for name in selected_files(manager, tracked):
                if any(not found.get("currentDigest") for found in captures(manager, name)):
                    digestless.add(name)
        exemptions = [rule for rule in self.rules if rule.get("pinDigests") is False]
        exempt = {name for rule in exemptions for name in rule.get("matchFileNames", [])}
        self.assertEqual(digestless, exempt)
        for rule in exemptions:
            with self.subTest(rule=rule["description"][:60]):
                self.assertEqual(set(rule), {"description", "matchFileNames", "pinDigests"})

    def test_the_dockerfile_manager_is_disabled_outright(self) -> None:
        """`enabled` must be present and false -- an absent key is not a disabled manager."""
        matching = [rule for rule in self.rules if rule.get("matchManagers") == ["dockerfile"]]
        self.assertEqual(len(matching), 1)
        self.assertIn("enabled", matching[0])
        self.assertIs(matching[0]["enabled"], False)

    def test_the_disabled_dockerfile_rule_describes_a_containerfile_that_exists(self) -> None:
        """The rule's reason is that this repo's own resolver supplies these ARGs."""
        containerfile = read("Containerfile")
        args = set(re.findall(r"^ARG\s+([A-Z_]+)=", containerfile, re.MULTILINE))
        self.assertLessEqual({"BASE_IMAGE", "BREW_IMAGE"}, args)
        resolver = read("ci_tools/resolve_build_inputs.py")
        for key in ("DEFAULT_BASE_IMAGE", "DEFAULT_BREW_IMAGE"):
            with self.subTest(key=key):
                self.assertIn(key, resolver)


class PresetTests(unittest.TestCase):
    """The inherited presets, and the property in the tree that proves one is applied."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()

    def test_the_inherited_presets_are_the_expected_ones(self) -> None:
        self.assertEqual(
            self.config["extends"],
            ["config:best-practices", "schedule:weekly"],
        )

    def test_rebasing_is_left_to_the_maintainer(self) -> None:
        self.assertEqual(self.config["rebaseWhen"], "never")

    def test_every_third_party_action_is_pinned_to_a_full_commit(self) -> None:
        """`config:best-practices` pins action digests; this is that rule's visible effect.

        Local (`./`) actions have no upstream to pin. Everything else must carry
        a 40-character commit SHA -- a moved tag is the one way an unreviewed
        change reaches a job that builds and signs an image.
        """
        unpinned: list[str] = []
        for name in self.tracked:
            if not name.startswith((".github/workflows/", ".github/actions/")):
                continue
            for number, line in enumerate(read(name).splitlines(), start=1):
                match = re.search(r"^\s*(?:-\s*)?uses:\s*(\S+)", line)
                if not match:
                    continue
                ref = match.group(1)
                if ref.startswith("./"):
                    continue
                if not re.search(r"@[0-9a-f]{40}$", ref):
                    unpinned.append(f"{name}:{number}: {ref}")
        self.assertEqual(unpinned, [])


class DocumentationJoinTests(unittest.TestCase):
    """docs/architecture-overview.md restates these pins in prose; hold it to them."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.managers = managers_by_dep(cls.config)
        cls.doc = ARCHITECTURE_DOC.read_text(encoding="utf-8")

    def test_the_documented_chunkah_version_is_the_pinned_one(self) -> None:
        """The doc names the version inline, so a bump has to reach it too."""
        stated = re.search(r"Chunkah container image \(currently `(v[^`]+)`\)", self.doc)
        self.assertIsNotNone(stated, "the architecture overview stopped naming a Chunkah version")
        groups = sole_capture(
            self.managers["quay.io/coreos/chunkah"],
            ".github/actions/rechunk-native-image/action.yml",
        )
        self.assertEqual(stated.group(1), groups["currentValue"])

    def test_the_dependencies_the_doc_claims_are_tracked_have_managers(self) -> None:
        """The doc tells a reader ruff and the OpenZFS line are Renovate's job."""
        self.assertIn("`ruff` version pinned for CI", self.doc)
        self.assertIn("OpenZFS minor release line", self.doc)
        for dep in ("ruff", "openzfs/zfs"):
            with self.subTest(dep=dep):
                self.assertIn(dep, self.managers)

    def test_the_documented_untracked_pin_is_still_untracked(self) -> None:
        """The doc forbids annotating this pin with a version Renovate would chase."""
        action = read(".github/actions/prepare-rechunk-host/action.yml")
        uses = [
            line
            for line in action.splitlines()
            if "ublue-os/remove-unwanted-software" in line and "uses:" in line
        ]
        self.assertEqual(len(uses), 1)
        self.assertRegex(uses[0].strip(), r"^uses: ublue-os/remove-unwanted-software@[0-9a-f]{40}$")
        self.assertIn("remove-unwanted-software", self.doc)


# Lines outside the cosign manager's captures that may name the pinned cosign
# version, keyed by file. Each one records the version a claim was checked
# against, not the version the repo pins today, so a Renovate bump correctly
# leaves it alone. A line that restates the live pin belongs in a matchString
# instead; anything else naming the version fails the scan below.
COSIGN_VERIFICATION_RECORDS = {
    ".claude/hooks/gate-git-diff.sh": ("# (observed with cosign v3.1.3).",),
    "ci_tools/common.py": (
        "v3.1.2, the `install-signing-tools` pin when this was checked",
        "both cosign v2.4.1 and v3.1.2 correctly verify",
        "skopeo 1.22.2, cosign v3.1.3 (one patch ahead of",
    ),
    "docs/architecture-overview.md": (
        "patch ahead of v3.1.2, the pin when this was checked",
        "verified directly with cosign v2.4.1 and v3.1.3 (one",
    ),
    "tests/test_common.py": ("and v3.1.2 verifies this",),
    "tests/test_git_diff_gate.py": ("# cosign v3.1.3). Unlike the ruff rows",),
}
COSIGN_ACTION = ".github/actions/install-signing-tools/action.yml"
SELF = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()


class CosignPinTests(unittest.TestCase):
    """The cosign-release pin, the doc sentence Renovate moves with it, and every other copy."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config()
        cls.tracked = tracked_files()
        cls.manager = managers_by_dep(cls.config)["sigstore/cosign"]
        cls.pinned = sole_capture(cls.manager, COSIGN_ACTION)["currentValue"]

    def captured_offsets(self, name: str) -> set[int]:
        text = read(name)
        return {
            match.start("currentValue")
            for match_string in self.manager["matchStrings"]
            for match in js_regex(match_string).finditer(text)
        }

    def test_the_action_and_the_doc_name_one_cosign_version(self) -> None:
        """Renovate rewrites both in one PR, so a hand edit to either one is drift."""
        stated = sole_capture(self.manager, "docs/architecture-overview.md")["currentValue"]
        self.assertEqual(stated, self.pinned)

    def test_the_captured_version_is_the_one_the_action_installs(self) -> None:
        installs = re.findall(r"^\s*cosign-release:\s*(\S+)\s*$", read(COSIGN_ACTION), re.MULTILINE)
        self.assertEqual(installs, [self.pinned])

    def test_every_other_copy_of_the_pinned_version_is_a_verification_record(self) -> None:
        """A copy no matchString captures keeps the old version after the next bump."""
        version = re.compile(r"(?<![\w.])" + re.escape(self.pinned) + r"(?!\d)")
        stray = []
        for name in self.tracked:
            if name == SELF:  # the ledger above quotes every record
                continue
            try:
                text = read(name)
            except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
                continue
            captured = self.captured_offsets(name)
            records = COSIGN_VERIFICATION_RECORDS.get(name, ())
            for match in version.finditer(text):
                if match.start() in captured:
                    continue
                start = text.rfind("\n", 0, match.start()) + 1
                end = text.find("\n", match.end())
                line = text[start : end if end != -1 else len(text)]
                if not any(record in line for record in records):
                    stray.append(f"{name}: {line.strip()}")
        self.assertEqual(stray, [], "restates the cosign pin outside renovate.json's reach")

    def test_every_verification_record_is_still_in_its_file(self) -> None:
        """A stale ledger entry would let a later copy on that line pass unexamined."""
        for name, records in COSIGN_VERIFICATION_RECORDS.items():
            text = read(name)
            for record in records:
                with self.subTest(file=name, record=record):
                    self.assertEqual(text.count(record), 1)

    def test_the_action_comment_says_renovate_owns_the_input(self) -> None:
        """The comment above the installer must not send a reader to bump it by hand."""
        lines = read(COSIGN_ACTION).splitlines()
        uses = [i for i, line in enumerate(lines) if "uses: sigstore/cosign-installer@" in line]
        self.assertEqual(len(uses), 1)
        comment = []
        for line in reversed(lines[: uses[0]]):
            if not line.strip().startswith("#"):
                break
            comment.append(line.strip().lstrip("#").strip())
        text = " ".join(reversed(comment))
        self.assertIn("renovate.json", text)
        self.assertIn("`cosign-release`", text)
        self.assertNotRegex(text.lower(), r"manual|by hand")


# Labels that let the hive merge a pull request.
HIVE_MERGE_LABELS = {"hive-review"}
SECURITY_DOC = REPO_ROOT / "docs" / "SECURITY-AI.md"
FENCED_BLOCK_RE = re.compile(r"^[ \t]*```(\w*)\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)


def applied_labels(node: object) -> set[str]:
    """Every label any `labels` or `addLabels` key in the config applies, at any depth."""
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            found |= set(value) if key in ("labels", "addLabels") else applied_labels(value)
    elif isinstance(node, list):
        for value in node:
            found |= applied_labels(value)
    return found


class SecurityPageLabelTests(unittest.TestCase):
    """docs/SECURITY-AI.md says automation must never apply a label that means approval.

    renovate.json applies a label that lets the hive merge, so the "Labels carry authority"
    section has to name it, and no other label renovate.json applies may be an approval label.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.applied = applied_labels(load_config())
        page = SECURITY_DOC.read_text(encoding="utf-8")
        section = page.split("\n## Labels carry authority", 1)[1].split("\n## ", 1)[0]
        cls.prose = FENCED_BLOCK_RE.sub("", section)
        cls.listed = {
            label
            for language, body in FENCED_BLOCK_RE.findall(section)
            if language == "text"
            for label in body.split()
        }

    def test_renovate_applies_the_label_that_lets_the_hive_merge(self) -> None:
        """Without this the two checks below could pass on an empty scan."""
        self.assertLessEqual(HIVE_MERGE_LABELS, self.applied)

    def test_the_label_section_names_every_applied_label_that_lets_the_hive_merge(self) -> None:
        unnamed = sorted(
            label for label in self.applied & HIVE_MERGE_LABELS if f"`{label}`" not in self.prose
        )
        self.assertEqual(unnamed, [], "docs/SECURITY-AI.md, 'Labels carry authority', omits these")

    def test_no_other_applied_label_is_an_approval_label(self) -> None:
        self.assertTrue(self.listed, "the page's fenced approval list was not read")
        approval = sorted(
            label
            for label in self.applied - HIVE_MERGE_LABELS
            if label in self.listed
            or label in AUTHORITY_LABELS
            or label.startswith(AUTHORITY_PREFIXES)
        )
        self.assertEqual(approval, [])


if __name__ == "__main__":
    unittest.main()
