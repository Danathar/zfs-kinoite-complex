"""
Script: tests/test_architecture_overview_doc.py
What: Holds docs/architecture-overview.md to the machine it describes.
Doing: Extracts the document's tables, numbered step lists and inline literals, then joins each one to the workflow, action, helper or defaults file it restates -- executing the real scheduled-build gate for every row of its reason table.
Why: This document is where a reader learns why the pipeline is shaped this way, so a stale claim here is read as authoritative; two were already stale when this file was written.
Goal: Make a change to the build machine that contradicts the overview fail in CI rather than in review, or not at all.

The document is 644 lines of prose about code that lives elsewhere. Every
number, tag shape, label name, reason code and step list in it is a hand copy,
and the two tests that read the file before this one covered three claims
between them: tests/test_renovate_config.py's `DocumentationJoinTests` (the
named Chunkah version, the dependencies it says Renovate owns, the pin it says
must stay unannotated) and tests/test_docs_consistency.py (link and anchor
resolution over every tracked markdown file, never content). Those three stay
where they are; this file does not restate them.

Two claims were false when this was written, both fixed in the same change:

  * "It does four important things:" headed a five-item list. `test_the_
    containerfile_list_count_word_matches_its_length` is the general form of
    that defect, so the next stale count fails here instead of misleading a
    reader.
  * The buildah section named `oci: false`, an input of
    `redhat-actions/buildah-build`. This repository calls buildah directly
    with `--format docker`, so nothing in the tree carried the name the doc
    told a reader to look for.

Standard library only, and no PyYAML, for the reason
tests/test_docs_consistency.py gives: the CI job installs pytest, pytest-cov
and ruff, so a third-party parser would depend on the runner image and skip
silently the day that changed. The workflow and action assertions are
therefore text assertions over the YAML, which is what the other workflow
tests in this tree do.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import re
import unittest
from datetime import date
from unittest.mock import patch

from ci_tools.check_stable_signal import (
    BASE_IMAGE_LABEL,
    BASE_VERSION_LABEL,
    KERNEL_HELD_FROM_LABEL,
    STABLE_SIGNAL_DIGEST_LABEL,
    STABLE_SIGNAL_IMAGE_LABEL,
    ZFS_VERSION_LABEL,
    _bypass_decision,
    evaluate_stable_signal_gate,
)
from ci_tools.common import CiToolError
from ci_tools.held_base_copy import GATE_COPY_MISSING_REASON
from ci_tools.pin_akmods_cache import akmods_cache_image_tag, pin_akmods_cache_image
from ci_tools.promote_stable import main as promote_main
from ci_tools.tagging_context import build_candidate_tag
from tests.test_docs_consistency import REPO_ROOT

DOC_PATH = REPO_ROOT / "docs" / "architecture-overview.md"
GATE_SOURCE = REPO_ROOT / "ci_tools" / "check_stable_signal.py"
DEFAULTS_PATH = REPO_ROOT / "ci" / "defaults.json"


def read(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def doc() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def defaults() -> dict:
    return json.loads(DEFAULTS_PATH.read_text(encoding="utf-8"))


def numbered_list_after(needle: str) -> list[str]:
    """
    Return the numbered list items that follow `needle` in the document.

    The document writes its step lists as `1. text`, one per line, wrapped at
    the column limit with continuation lines indented. Collection stops at the
    first line that is neither a new item nor a continuation of one, so the
    paragraph after a list is never swallowed into it.
    """

    text = doc()
    start = text.index(needle) + len(needle)
    items: list[str] = []
    for line in text[start:].splitlines():
        if not line.strip():
            if items:
                # A blank line inside a list ends it: the document separates
                # consecutive lists by one blank line and nothing else.
                break
            continue
        opener = re.match(r"^(\d+)\. (.*)$", line)
        if opener:
            self_number = int(opener.group(1))
            if self_number != len(items) + 1:
                raise AssertionError(f"list after {needle!r} is misnumbered at {line!r}")
            items.append(opener.group(2))
            continue
        if items and line.startswith(("   ", "\t")):
            items[-1] += " " + line.strip()
            continue
        break
    if not items:
        raise AssertionError(f"no numbered list follows {needle!r}")
    return items


def gate_table() -> list[tuple[str, str]]:
    """
    Return the (reason, builds) cells of the scheduled-build gate's table.

    `builds` is the raw cell text, not a boolean: the test that reads it is the
    one that decides what `yes` and `no` mean, so a third value in that column
    fails there instead of being coerced into one of the two.
    """

    rows: list[tuple[str, str]] = []
    in_table = False
    for line in doc().splitlines():
        if line.startswith("| Reason "):
            in_table = True
            continue
        if not in_table:
            continue
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if set("".join(cells)) <= {"-", ":"}:
            continue
        rows.append((cells[0].strip("`"), cells[-1]))
    return rows


SIGNAL_IMAGE = "quay.io/fedora-ostree-desktops/kinoite:44"
SIGNAL_REF = f"docker://{SIGNAL_IMAGE}"
LATEST_REF = "docker://ghcr.io/danathar/zfs-kinoite-complex:latest"
CURRENT_ZFS = "2.4.3"
CURRENT_DIGEST = "sha256:current"


def _latest_inspect(
    *,
    signal_image: str = SIGNAL_IMAGE,
    signal_digest: str = CURRENT_DIGEST,
    zfs_version: str = CURRENT_ZFS,
    labels: dict | None = None,
) -> dict:
    if labels is None:
        labels = {
            STABLE_SIGNAL_IMAGE_LABEL: signal_image,
            STABLE_SIGNAL_DIGEST_LABEL: signal_digest,
        }
        if zfs_version:
            labels[ZFS_VERSION_LABEL] = zfs_version
    return {"Digest": "sha256:repo-latest", "Labels": labels}


# The day the held-base scenario is evaluated on; its base is a week older.
GATE_TODAY = date(2026, 11, 18)
HELD_BASE_VERSION = "44.20261110.0"
HELD_BASE_DIGEST = "sha256:" + "2" * 64
HELD_BASE_COPY_REF = f"docker://ghcr.io/danathar/zfs-kinoite-complex-held-base@{HELD_BASE_DIGEST}"


def _held_latest_inspect() -> dict:
    """A promoted image held on an older base, whose signal digest has since moved."""
    held = _latest_inspect(signal_digest="sha256:older")
    held["Labels"] |= {
        KERNEL_HELD_FROM_LABEL: "7.3.4-200.fc44.x86_64",
        BASE_VERSION_LABEL: HELD_BASE_VERSION,
        BASE_IMAGE_LABEL: f"quay.io/fedora-ostree-desktops/kinoite@{HELD_BASE_DIGEST}",
    }
    return held


def _held_past_window_latest_inspect() -> dict:
    """A held `:latest` whose base left the window while upstream did not move at all."""
    held = _held_latest_inspect()
    held["Labels"][STABLE_SIGNAL_DIGEST_LABEL] = CURRENT_DIGEST
    held["Labels"][BASE_VERSION_LABEL] = "44.20260801.0"
    return held


# The commit the gate runs on. By default `:latest` was built from it, so the
# unshipped-commit check falls through and every other scenario sees today's gate.
GATE_HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
GATE_REPOSITORY = "Danathar/zfs-kinoite-complex"


def run_gate(
    latest,
    *,
    signal_digest: str = CURRENT_DIGEST,
    signal_kernel: str = "",
    today: date = GATE_TODAY,
    copy: str = "readable",
    shipped_commit: str = GATE_HEAD_SHA[:7],
    comparison: dict | Exception | None = None,
):
    """
    Run the real gate against one fake registry.

    `latest` is the inspect payload for this repo's own `:latest`, or an
    exception to raise for it. The upstream signal image always answers with
    `signal_digest`, so a scenario only has to say what is different about the
    promoted image it is compared against. `copy` is this repository's copy of
    the held base, which the job's token reads: "readable",
    "missing" (the registry's "manifest unknown"), "denied" (a refusal even
    with the token, as GHCR may answer a package that was never created) or
    "other-error" (a registry failure that is neither). A read without the
    token fails the test: every read of the copy uses the token. `shipped_commit` is what the
    audit-tag walk finds for `:latest` ("" for none), and `comparison` is the
    GitHub compare API's answer (an exception to raise for it); with the
    default `shipped_commit` the gate never calls the API, and a call with no
    `comparison` fails the test.
    """

    def compare(*, repository: str, base: str, head: str) -> dict:
        if comparison is None:
            raise AssertionError(f"unexpected compare call for {base}...{head}")
        if (repository, head) != (GATE_REPOSITORY, GATE_HEAD_SHA):
            raise AssertionError(f"compare call for {repository} at {head}")
        if isinstance(comparison, Exception):
            raise comparison
        return comparison

    def inspect(image_ref: str, *, creds: str | None = None) -> dict:
        if image_ref == SIGNAL_REF:
            labels = {"ostree.linux": signal_kernel} if signal_kernel else {}
            return {"Digest": signal_digest, "Labels": labels}
        if image_ref == LATEST_REF:
            if isinstance(latest, Exception):
                raise latest
            return latest
        if image_ref == HELD_BASE_COPY_REF:
            if creds is None:
                raise AssertionError("the copy was read without the job's token")
            if copy == "missing":
                raise CiToolError("manifest unknown")
            if copy == "denied":
                raise CiToolError("denied: permission_denied")
            if copy == "other-error":
                raise CiToolError("toomanyrequests: rate limited")
            return {"Digest": HELD_BASE_DIGEST}
        raise AssertionError(f"unexpected inspect of {image_ref}")

    with (
        patch("ci_tools.check_stable_signal.skopeo_inspect_json", side_effect=inspect),
        patch("ci_tools.common.skopeo_inspect_json", side_effect=inspect),
        # The real OpenZFS selection, over one release on the configured line whose META
        # stops at 7.2, the limit the held skip below is given too.
        patch(
            "ci_tools.zfs_release.fetch_openzfs_releases",
            return_value=[{"tag_name": f"zfs-{CURRENT_ZFS}"}],
        ),
        patch(
            "ci_tools.zfs_release.fetch_openzfs_meta",
            return_value="Linux-Maximum: 7.2\nLinux-Minimum: 4.18\n",
        ),
        patch("ci_tools.check_stable_signal.resolve_linux_maximum", return_value="7.2"),
        patch("ci_tools.check_stable_signal.find_shipped_commit", return_value=shipped_commit),
        patch("ci_tools.check_stable_signal.fetch_commit_comparison", side_effect=compare),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        return evaluate_stable_signal_gate(
            image_org="danathar",
            image_name="zfs-kinoite-complex",
            stable_signal_image=SIGNAL_IMAGE,
            zfs_minor_version="2.4",
            creds="actor:token",
            repository=GATE_REPOSITORY,
            head_sha=GATE_HEAD_SHA,
            today=today,
        )


# One scenario per documented reason. The gate itself decides which reason each
# one produces; nothing here asserts a reason string, so a scenario cannot
# quietly agree with the document while the gate does something else.
GATE_SCENARIOS = {
    "stable-signal-unchanged": lambda: run_gate(_latest_inspect()),
    "stable-signal-advanced": lambda: run_gate(_latest_inspect(signal_digest="sha256:older")),
    "zfs-version-advanced": lambda: run_gate(_latest_inspect(zfs_version="2.4.2")),
    "stable-signal-image-changed": lambda: run_gate(
        _latest_inspect(signal_image="quay.io/fedora-ostree-desktops/kinoite:43")
    ),
    "current-latest-missing": lambda: run_gate(CiToolError("manifest unknown")),
    "current-latest-missing-stable-signal-labels": lambda: run_gate(_latest_inspect(labels={})),
    "current-latest-missing-zfs-version-label": lambda: run_gate(_latest_inspect(zfs_version="")),
    "not-schedule-event": lambda: _bypass_decision_offline(),
    "kernel-held-past-hold-window": lambda: run_gate(_held_past_window_latest_inspect()),
    "kernel-held-copy-missing": lambda: run_gate(
        _held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64", copy="missing"
    ),
    "kernel-held-upstream-kernel-still-unsupported": lambda: run_gate(
        _held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64"
    ),
    "unshipped-commits": lambda: run_gate(
        _latest_inspect(),
        shipped_commit="fedcba9",
        comparison={"status": "ahead", "files": [{"filename": "Containerfile"}]},
    ),
    "unshipped-commits-source-unknown": lambda: run_gate(_latest_inspect(), shipped_commit=""),
    "unshipped-commits-compare-failed": lambda: run_gate(
        _latest_inspect(),
        shipped_commit="fedcba9",
        comparison=CiToolError("HTTP Error 404: Not Found"),
    ),
    "unshipped-commits-history-diverged": lambda: run_gate(
        _latest_inspect(),
        shipped_commit="fedcba9",
        comparison={"status": "diverged", "files": []},
    ),
    "unshipped-commits-file-list-truncated": lambda: run_gate(
        _latest_inspect(),
        shipped_commit="fedcba9",
        comparison={
            "status": "ahead",
            "files": [{"filename": f"docs/page-{n}.md"} for n in range(300)],
        },
    ),
}


def _bypass_decision_offline():
    """The push/manual path, with its best-effort digest lookup failing."""

    with patch(
        "ci_tools.check_stable_signal.skopeo_inspect_json_optional",
        side_effect=CiToolError("manifest unknown"),
    ):
        return _bypass_decision(SIGNAL_IMAGE)


class ScheduledBuildGateTableTests(unittest.TestCase):
    """Section "0. Scheduled-Build Gate" tabulates ci_tools/check_stable_signal.py."""

    def test_the_table_scan_finds_every_row(self) -> None:
        # Guard the guard: every assertion below iterates these rows, and an
        # empty list passes a for-loop silently.
        rows = gate_table()
        self.assertEqual(len(rows), 16, rows)
        self.assertEqual(len({reason for reason, _ in rows}), len(rows))

    def test_the_documented_reasons_are_exactly_the_gate_source_reasons(self) -> None:
        documented = {reason for reason, _ in gate_table()}
        source = GATE_SOURCE.read_text("utf-8")
        # The unshipped-commit reasons are returned by `unshipped_commits_reason`
        # and passed on as `reason=unshipped_reason`, so they are read from its returns.
        implemented = set(re.findall(r'reason="([a-z0-9-]+)"', source)) | set(
            re.findall(r'return "(unshipped-commits[a-z0-9-]*)"', source)
        )
        # The held-copy reason is a constant shared with `ci_tools/held_base_copy.py`.
        if "reason=GATE_COPY_MISSING_REASON" in source:
            implemented.add(GATE_COPY_MISSING_REASON)
        self.assertEqual(documented, implemented)

    def test_every_documented_reason_has_a_scenario(self) -> None:
        self.assertEqual({reason for reason, _ in gate_table()}, set(GATE_SCENARIOS))

    def test_the_gate_produces_each_documented_reason_and_outcome(self) -> None:
        for reason, builds in gate_table():
            with self.subTest(reason=reason):
                self.assertIn(builds, {"yes", "no"}, "Builds? column is yes/no")
                decision = GATE_SCENARIOS[reason]()
                self.assertEqual(decision.reason, reason)
                self.assertEqual(decision.should_build, builds == "yes")

    def test_only_the_two_documented_reasons_skip_the_build(self) -> None:
        # A scheduled run skips when nothing moved, or when `:latest` is held
        # and a rebuild would resolve the same held base again. A third `no`
        # row would be a different gate.
        skipping = [reason for reason, builds in gate_table() if builds == "no"]
        self.assertEqual(
            skipping, ["stable-signal-unchanged", "kernel-held-upstream-kernel-still-unsupported"]
        )

    def test_the_documented_audit_tag_deadline_is_the_constant(self) -> None:
        from ci_tools.check_stable_signal import AUDIT_TAG_WALK_DEADLINE_SECONDS

        seconds = AUDIT_TAG_WALK_DEADLINE_SECONDS
        self.assertEqual(seconds, int(seconds), "the table states whole seconds")
        self.assertIn(f"passed its {int(seconds)}-second deadline", doc())

    def test_a_held_latest_builds_once_the_upstream_kernel_is_supported(self) -> None:
        decision = run_gate(_held_latest_inspect(), signal_kernel="7.2.20-200.fc44.x86_64")
        self.assertEqual(decision.reason, "stable-signal-advanced")
        self.assertTrue(decision.should_build)

    def test_a_held_latest_builds_when_the_upstream_kernel_label_is_missing(self) -> None:
        # No `ostree.linux` label cannot show that the upstream kernel is still too new,
        # so the moved signal builds instead of the gate trying to parse an empty kernel.
        decision = run_gate(_held_latest_inspect())
        self.assertEqual(decision.reason, "stable-signal-advanced")
        self.assertTrue(decision.should_build)

    def test_a_held_latest_builds_once_its_base_is_past_the_hold_window(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][BASE_VERSION_LABEL] = "44.20260801.0"
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(decision.reason, "kernel-held-past-hold-window")
        self.assertTrue(decision.should_build)

    def test_a_held_latest_inside_the_window_with_no_upstream_change_skips(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][STABLE_SIGNAL_DIGEST_LABEL] = CURRENT_DIGEST
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(decision.reason, "stable-signal-unchanged")
        self.assertFalse(decision.should_build)

    def test_the_hold_window_is_judged_on_the_day_the_gate_is_given(self) -> None:
        # The base is a week old on the day passed in and years old by the real
        # clock, so a gate that read the clock instead would build.
        held = _held_latest_inspect()
        held["Labels"][STABLE_SIGNAL_DIGEST_LABEL] = CURRENT_DIGEST
        held["Labels"][BASE_VERSION_LABEL] = "44.20200101.0"
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64", today=date(2020, 1, 8))
        self.assertEqual(decision.reason, "stable-signal-unchanged")
        self.assertFalse(decision.should_build)

    def test_a_held_latest_builds_when_its_base_version_cannot_be_read(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][BASE_VERSION_LABEL] = "44"
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(decision.reason, "kernel-held-past-hold-window")
        self.assertTrue(decision.should_build)

    def test_a_held_latest_with_a_readable_copy_skips_as_before(self) -> None:
        decision = run_gate(_held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(decision.reason, "kernel-held-upstream-kernel-still-unsupported")
        self.assertFalse(decision.should_build)

    def test_an_unshipped_change_builds_even_while_held(self) -> None:
        # The check comes after both held build reasons and before the held skip,
        # so a merged change whose push build was cancelled ships on the held base.
        decision = run_gate(
            _held_latest_inspect(),
            signal_kernel="7.3.5-200.fc44.x86_64",
            shipped_commit="fedcba9",
            comparison={"status": "ahead", "files": [{"filename": "build_files/x.sh"}]},
        )
        self.assertEqual(decision.reason, "unshipped-commits")
        self.assertTrue(decision.should_build)

    def test_the_held_build_reasons_come_before_the_unshipped_check(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][BASE_VERSION_LABEL] = "44.20260801.0"
        for latest, copy, reason in (
            (held, "readable", "kernel-held-past-hold-window"),
            (_held_latest_inspect(), "missing", "kernel-held-copy-missing"),
        ):
            with self.subTest(reason=reason):
                decision = run_gate(
                    latest, signal_kernel="7.3.5-200.fc44.x86_64", copy=copy, shipped_commit=""
                )
                self.assertEqual(decision.reason, reason)

    def test_a_held_latest_with_only_ignored_changes_still_skips(self) -> None:
        decision = run_gate(
            _held_latest_inspect(),
            signal_kernel="7.3.5-200.fc44.x86_64",
            shipped_commit="fedcba9",
            comparison={"status": "ahead", "files": [{"filename": "docs/notes.md"}]},
        )
        self.assertEqual(decision.reason, "kernel-held-upstream-kernel-still-unsupported")
        self.assertFalse(decision.should_build)

    def test_a_copy_that_is_missing_or_denied_builds_and_never_raises(self) -> None:
        # GHCR may answer even an authenticated read of a package that was never created with
        # `denied`, so "missing" and "denied" are one answer: the copy is not confirmed readable.
        for copy in ("missing", "denied"):
            with self.subTest(copy=copy):
                decision = run_gate(
                    _held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64", copy=copy
                )
                self.assertEqual(decision.reason, "kernel-held-copy-missing")
                self.assertTrue(decision.should_build)

    def test_a_registry_failure_that_is_neither_still_raises(self) -> None:
        # "Could not tell" is never read as "missing": a rate limit must not start a rebuild.
        with self.assertRaises(CiToolError):
            run_gate(
                _held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64", copy="other-error"
            )

    def test_after_a_successful_copy_the_next_scheduled_run_skips(self) -> None:
        # One fake registry for both sides: the main build's copy step, then the nightly gate.
        # Before the copy the gate builds; once the copy step has succeeded it skips instead of
        # rebuilding every night.
        from ci_tools.held_base_copy import copy_held_base

        registry = {"copy": False}

        def optional(ref: str, *, creds: str | None = None):
            self.assertIsNotNone(creds, "the copy was read without the job's token")
            if ref.endswith(f":{HELD_BASE_VERSION}"):
                return {"Digest": HELD_BASE_DIGEST} if registry["copy"] else None
            self.assertEqual(ref, HELD_BASE_COPY_REF)
            return {"Digest": HELD_BASE_DIGEST} if registry["copy"] else None

        def land_copy(*_args, **_kwargs) -> None:
            registry["copy"] = True

        def gate():
            # The real `held_base_copy_exists` on both sides; only the registry is faked.
            with patch(
                "ci_tools.held_base_copy.skopeo_inspect_json_optional", side_effect=optional
            ):
                return run_gate(_held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64")

        self.assertEqual(gate().reason, "kernel-held-copy-missing")
        with (
            patch(
                "ci_tools.held_base_copy.skopeo_inspect_json",
                return_value={"Labels": {BASE_VERSION_LABEL: HELD_BASE_VERSION}},
            ),
            patch("ci_tools.held_base_copy.skopeo_inspect_json_optional", side_effect=optional),
            patch("ci_tools.held_base_copy.skopeo_copy", side_effect=land_copy),
            patch("ci_tools.held_base_copy.skopeo_inspect_digest", return_value=HELD_BASE_DIGEST),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            copy_held_base(
                base_image_name="quay.io/fedora-ostree-desktops/kinoite",
                base_image_digest=HELD_BASE_DIGEST,
                image_org="danathar",
                creds="actor:token",
            )
        decision = gate()
        self.assertEqual(decision.reason, "kernel-held-upstream-kernel-still-unsupported")
        self.assertFalse(decision.should_build)

    def test_the_gate_reads_the_copy_with_its_own_token(self) -> None:
        with patch(
            "ci_tools.check_stable_signal.held_base_copy_exists", return_value=True
        ) as exists:
            run_gate(_held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64")
        exists.assert_called_once_with(HELD_BASE_COPY_REF, creds="actor:token")

    def test_a_held_latest_with_no_copy_builds_even_when_nothing_moved(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][STABLE_SIGNAL_DIGEST_LABEL] = CURRENT_DIGEST
        decision = run_gate(held, copy="missing")
        self.assertEqual(decision.reason, "kernel-held-copy-missing")
        self.assertTrue(decision.should_build)

    def test_a_missing_copy_decision_names_the_copy_it_checked(self) -> None:
        # The main build compares this with the copy it keeps, so a copy of another base never
        # reads as the gate's disagreement. No other reason carries a ref.
        decision = run_gate(
            _held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64", copy="missing"
        )
        self.assertEqual(decision.reason, "kernel-held-copy-missing")
        self.assertEqual(decision.held_copy_ref, HELD_BASE_COPY_REF)
        readable = run_gate(_held_latest_inspect(), signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(readable.held_copy_ref, "")

    def test_a_held_latest_without_a_pinned_base_label_counts_as_no_copy(self) -> None:
        held = _held_latest_inspect()
        del held["Labels"][BASE_IMAGE_LABEL]
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64")
        self.assertEqual(decision.reason, "kernel-held-copy-missing")
        self.assertTrue(decision.should_build)

    def test_a_zfs_patch_move_still_builds_first_while_held(self) -> None:
        held = _held_latest_inspect()
        held["Labels"][ZFS_VERSION_LABEL] = "2.4.2"
        decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64", copy="missing")
        self.assertEqual(decision.reason, "zfs-version-advanced")
        self.assertTrue(decision.should_build)

    def test_the_gate_window_is_the_resolution_hold_limit(self) -> None:
        from ci_tools import check_stable_signal, resolve_build_inputs

        self.assertIs(
            check_stable_signal.KERNEL_HOLD_MAX_DAYS, resolve_build_inputs.KERNEL_HOLD_MAX_DAYS
        )
        # 2026-08-20 is exactly 90 days before GATE_TODAY, 2026-08-19 one more.
        for version, reason in (
            ("44.20260820.0", "kernel-held-upstream-kernel-still-unsupported"),
            ("44.20260819.0", "kernel-held-past-hold-window"),
        ):
            held = _held_latest_inspect()
            held["Labels"][BASE_VERSION_LABEL] = version
            with self.subTest(version=version):
                decision = run_gate(held, signal_kernel="7.3.5-200.fc44.x86_64")
                self.assertEqual(decision.reason, reason)

    def test_a_held_latest_builds_when_the_upstream_kernel_is_unknown(self) -> None:
        decision = run_gate(_held_latest_inspect())
        self.assertEqual(decision.reason, "stable-signal-advanced")
        self.assertTrue(decision.should_build)

    def test_the_gate_fails_closed_on_unknown_state(self) -> None:
        """The section says "we couldn't tell" must never read as "nothing changed"."""
        self.assertIn('"we couldn\'t tell" must never be silently treated as', doc())
        # An upstream signal-image failure always raises, missing or not.
        for message in ("manifest unknown", "unauthorized: authentication required"):
            with self.subTest(signal_error=message), self.assertRaises(CiToolError):
                run_gate_with_signal_error(CiToolError(message))
        # The repo's own `:latest` raises for everything except a real absence.
        with self.assertRaises(CiToolError):
            run_gate(CiToolError("unauthorized: authentication required"))
        self.assertEqual(run_gate(CiToolError("manifest unknown")).should_build, True)

    def test_a_failed_zfs_release_lookup_raises_instead_of_skipping(self) -> None:
        """The same paragraph extends fail-closed to the OpenZFS releases API."""
        self.assertIn("same applies to the OpenZFS releases API call", doc())

        def inspect(image_ref: str, *, creds: str | None = None) -> dict:
            return {"Digest": CURRENT_DIGEST, "Labels": {}}

        with (
            patch("ci_tools.check_stable_signal.skopeo_inspect_json", side_effect=inspect),
            patch("ci_tools.common.skopeo_inspect_json", side_effect=inspect),
            patch(
                "ci_tools.zfs_release.fetch_openzfs_releases",
                side_effect=CiToolError("releases API unreachable"),
            ),
            self.assertRaises(CiToolError),
        ):
            evaluate_stable_signal_gate(
                image_org="danathar",
                image_name="zfs-kinoite-complex",
                stable_signal_image=SIGNAL_IMAGE,
                zfs_minor_version="2.4",
                creds="actor:token",
                repository=GATE_REPOSITORY,
                head_sha=GATE_HEAD_SHA,
            )


def run_gate_with_signal_error(error: Exception):
    """Fail the upstream signal-image inspect, which the doc says always raises."""

    def inspect(image_ref: str, *, creds: str | None = None) -> dict:
        if image_ref == SIGNAL_REF:
            raise error
        raise AssertionError(f"the gate reached {image_ref} after the signal image failed")

    with (
        patch("ci_tools.check_stable_signal.skopeo_inspect_json", side_effect=inspect),
        patch("ci_tools.common.skopeo_inspect_json", side_effect=inspect),
        patch(
            "ci_tools.zfs_release.fetch_openzfs_releases",
            return_value=[{"tag_name": f"zfs-{CURRENT_ZFS}"}],
        ),
    ):
        return evaluate_stable_signal_gate(
            image_org="danathar",
            image_name="zfs-kinoite-complex",
            stable_signal_image=SIGNAL_IMAGE,
            zfs_minor_version="2.4",
            creds="actor:token",
            repository=GATE_REPOSITORY,
            head_sha=GATE_HEAD_SHA,
        )


class ProvenanceLabelTests(unittest.TestCase):
    """The four labels the section names have to be the four the build writes."""

    DOCUMENTED = (
        ("org.zfs-kinoite-complex.stable-signal-image", STABLE_SIGNAL_IMAGE_LABEL),
        ("org.zfs-kinoite-complex.stable-signal-digest", STABLE_SIGNAL_DIGEST_LABEL),
        ("org.zfs-kinoite-complex.zfs-version", ZFS_VERSION_LABEL),
        ("org.zfs-kinoite-complex.kernel-held-from", KERNEL_HELD_FROM_LABEL),
    )

    def test_the_document_names_all_four(self) -> None:
        text = doc()
        self.assertIn("every\nbuild writes four OCI labels onto the candidate", text)
        for name, _ in self.DOCUMENTED:
            with self.subTest(label=name):
                self.assertIn(f"- `{name}`:", text)

    def test_each_documented_label_is_the_constant_the_gate_reads(self) -> None:
        for name, constant in self.DOCUMENTED:
            with self.subTest(label=name):
                self.assertEqual(name, constant)

    def test_each_documented_label_is_written_onto_the_candidate(self) -> None:
        action = read(".github/actions/build-native-image/action.yml")
        for name, _ in self.DOCUMENTED:
            with self.subTest(label=name):
                self.assertRegex(action, rf'--label "{re.escape(name)}=\$\{{\w+\}}"')

    def test_the_zfs_version_label_is_not_sourced_from_the_gate(self) -> None:
        """The doc says the label comes from the akmods job's own resolution."""
        self.assertIn("It comes from the real\n`build-zfs-akmods` job's own resolution", doc())
        # The gate's decision carries a zfs_version, and the build does not read
        # it: nothing in build.yml passes the preflight output into the label.
        workflow = read(".github/workflows/build.yml")
        self.assertNotRegex(
            workflow,
            r"zfs_version:\s*\$\{\{\s*needs\.preflight\.outputs\.zfs_version",
        )
        self.assertRegex(workflow, r"zfs_version:\s*\$\{\{\s*needs\.build-zfs-akmods\.outputs\.")


class StableSignalDefaultsTests(unittest.TestCase):
    """The section pins two ci/defaults.json values and requires them to agree."""

    def test_the_documented_default_signal_image_is_the_configured_one(self) -> None:
        stated = re.search(
            r"The upstream `STABLE_SIGNAL_IMAGE` \(`([^`]+)` by\ndefault", doc()
        )
        self.assertIsNotNone(stated, "the overview stopped naming a default signal image")
        self.assertEqual(stated.group(1), defaults()["STABLE_SIGNAL_IMAGE"])

    def test_the_signal_image_and_the_base_image_still_point_at_one_stream(self) -> None:
        """The doc makes this an instruction, so a split between them is a defect."""
        self.assertIn("Keep these two values pointed at the\nsame Fedora Kinoite major tag.", doc())
        configured = defaults()
        self.assertEqual(configured["STABLE_SIGNAL_IMAGE"], configured["DEFAULT_BASE_IMAGE"])

    def test_both_defaults_carry_the_documented_fedora_major_tag(self) -> None:
        stated = re.search(
            r"Both default to the explicit Fedora major tag `kinoite:(\d+)`", doc()
        )
        self.assertIsNotNone(stated, "the overview stopped naming the Fedora major tag")
        configured = defaults()
        for key in ("STABLE_SIGNAL_IMAGE", "DEFAULT_BASE_IMAGE"):
            with self.subTest(key=key):
                self.assertTrue(
                    configured[key].endswith(f"/kinoite:{stated.group(1)}"),
                    f"{key}={configured[key]} is not the documented major tag",
                )


class PublishedTagShapeTests(unittest.TestCase):
    """The "Outputs" section lists every tag this repo publishes."""

    def documented_tags(self) -> dict[str, str]:
        tags = {}
        for line in doc().splitlines():
            match = re.match(r"- (.+ tag): `([^`]+)`$", line)
            if match:
                tags[match.group(1)] = match.group(2)
        return tags

    def test_the_documented_tag_list_is_the_one_this_test_checks(self) -> None:
        self.assertEqual(
            set(self.documented_tags()),
            {"candidate tag", "stable tag", "stable audit tag"},
        )

    def test_the_candidate_tag_shape_is_the_one_the_helper_builds(self) -> None:
        stated = self.documented_tags()["candidate tag"]
        self.assertEqual(
            stated,
            "ghcr.io/danathar/zfs-kinoite-complex:"
            + build_candidate_tag(github_sha="<sha>", fedora_version="<fedora>"),
        )

    def test_promotion_moves_exactly_the_two_documented_stable_tags(self) -> None:
        """Run the real promotion and compare the tags it writes to the doc."""
        copied: list[str] = []

        def fake_copy(source, destination, **kwargs) -> None:
            copied.append(destination)

        def fake_digest(ref: str, **kwargs) -> str:
            return "sha256:candidate"

        env = {
            "IMAGE_NAME": "zfs-kinoite-complex",
            "GITHUB_REPOSITORY_OWNER": "Danathar",
            "GITHUB_SHA": "deadbeefcafe",
            "GITHUB_RUN_NUMBER": "<run>",
            "REGISTRY_ACTOR": "actor",
            "REGISTRY_TOKEN": "token",
            "FEDORA_VERSION": "<fedora>",
            "CANDIDATE_DIGEST": "sha256:candidate",
        }
        with (
            patch.dict("os.environ", env, clear=False),
            patch("ci_tools.promote_stable.skopeo_copy", side_effect=fake_copy),
            patch("ci_tools.promote_stable.skopeo_inspect_digest", side_effect=fake_digest),
            patch("ci_tools.promote_stable.verify_candidate_signature"),
            patch("ci_tools.promote_stable.list_repository_tags", return_value=[]),
            # An unheld candidate, and no `latest` yet.
            patch(
                "ci_tools.promote_stable.skopeo_inspect_json",
                return_value={"Labels": {ZFS_VERSION_LABEL: CURRENT_ZFS}},
            ),
            patch("ci_tools.promote_stable.skopeo_inspect_json_optional", return_value=None),
            # `<run>` is the doc's placeholder, not a number the guard can compare.
            patch("ci_tools.promote_stable.refuse_older_than_published"),
        ):
            promote_main()

        prefix = "docker://ghcr.io/danathar/zfs-kinoite-complex:"
        stated = self.documented_tags()
        audit = stated["stable audit tag"].replace("<sha>", "deadbee")
        self.assertEqual(
            copied,
            [
                prefix + audit.split(":", 2)[-1],
                prefix + stated["stable tag"].split(":", 2)[-1],
            ],
            "promotion writes the audit tag first, then latest",
        )

    def test_the_akmods_cache_repository_is_the_configured_one(self) -> None:
        text = doc()
        configured = defaults()
        repository = f"ghcr.io/danathar/{configured['AKMODS_REPO']}"
        self.assertIn(f"- `{repository}:main-<fedora>`\n", text)
        self.assertIn(f"- `{repository}:main-<fedora>-x86_64`\n", text)
        self.assertIn(f"- `{repository}@sha256:<digest>`\n", text)
        # The readable tag the workflow jobs check or publish, from the helper
        # that builds it rather than from a second copy of the format string.
        self.assertEqual(
            akmods_cache_image_tag(
                image_org="danathar",
                source_repo=configured["AKMODS_REPO"],
                fedora_version="<fedora>",
            ),
            f"{repository}:main-<fedora>",
        )
        # And the digest-pinned ref the final image build actually consumes.
        built_image_id = "a" * 64
        with (
            patch(
                "ci_tools.pin_akmods_cache.skopeo_inspect_digest",
                return_value="sha256:<digest>",
            ),
            patch(
                "ci_tools.pin_akmods_cache.pushed_config_hex",
                return_value=built_image_id,
            ),
        ):
            pinned, digest = pin_akmods_cache_image(
                f"{repository}:main-<fedora>", built_image_id
            )
        self.assertEqual(pinned, f"{repository}@sha256:<digest>")
        self.assertEqual(digest, "sha256:<digest>")

    def test_the_documented_image_repository_is_the_one_the_build_signs_for(self) -> None:
        self.assertIn("ghcr.io/danathar/zfs-kinoite-complex", doc())
        self.assertIn(
            'ARG IMAGE_REPO="ghcr.io/danathar/zfs-kinoite-complex"',
            read("Containerfile"),
        )


class ContainerfileSectionTests(unittest.TestCase):
    """Section "3. Native Final Image Build" enumerates the Containerfile."""

    def test_the_containerfile_list_count_word_matches_its_length(self) -> None:
        # The defect this file was opened for: the opener said four and the
        # list had five items, all five of them real Containerfile steps.
        opener = re.search(r"It does (\w+) important things:", doc())
        self.assertIsNotNone(opener, "the Containerfile section stopped opening its list")
        words = {"three": 3, "four": 4, "five": 5, "six": 6}
        self.assertIn(opener.group(1), words, "unhandled count word")
        self.assertEqual(
            words[opener.group(1)],
            len(numbered_list_after(opener.group(0))),
        )

    def test_each_documented_containerfile_step_names_something_in_it(self) -> None:
        containerfile = read("Containerfile")
        needles = {
            1: 'ARG BASE_IMAGE="quay.io/fedora-ostree-desktops/kinoite',
            2: "FROM ${BREW_IMAGE} AS brew",
            3: "/ctx/check-brew-payload-inventory.sh",
            4: "/ctx/build-image.sh",
            5: "RUN bootc container lint",
        }
        items = numbered_list_after(re.search(r"It does \w+ important things:", doc()).group(0))
        self.assertEqual(len(items), len(needles))
        for number, needle in needles.items():
            with self.subTest(step=number):
                self.assertIn(needle, containerfile)

    def test_the_inventory_check_runs_above_the_payload_copy(self) -> None:
        """The doc calls this ordering load-bearing, twice, at length."""
        containerfile = read("Containerfile")
        inventory = containerfile.index("/ctx/check-brew-payload-inventory.sh")
        copy_in = containerfile.index("COPY --from=brew /system_files /")
        build = containerfile.index("/ctx/build-image.sh")
        lint = containerfile.index("RUN bootc container lint")
        self.assertLess(inventory, copy_in)
        self.assertLess(copy_in, build)
        self.assertLess(build, lint)
        self.assertIn("that ordering is load-bearing", doc())

    def test_the_payload_is_bind_mounted_rather_than_copied_twice(self) -> None:
        self.assertIn("The payload is bind-mounted from the `brew` stage", doc())
        self.assertIn(
            "--mount=type=bind,from=brew,source=/system_files,target=/brew-payload",
            read("Containerfile"),
        )

    def test_the_documented_manifest_format_flag_is_the_one_buildah_gets(self) -> None:
        """
        The doc used to name `oci: false`, an input of
        `redhat-actions/buildah-build`. This repository calls buildah itself,
        so that name appeared nowhere in the tree a reader would grep.
        """
        stated = re.search(
            r"uses Docker v2s2 manifest format \(`([^`]+)`\)", doc()
        )
        self.assertIsNotNone(stated, "the overview stopped naming a manifest-format flag")
        action = read(".github/actions/build-native-image/action.yml")
        self.assertIn(stated.group(1), action)
        self.assertIn("--format docker \\", action)

    def test_the_documented_published_format_follows_from_the_build_order(self) -> None:
        """
        `--format docker` used to be described as what booted machines receive.
        The overview's correction holds only while the rechunk step runs after
        the build and the push does not pick a format of its own.
        """
        self.assertIn("so every published image has an OCI manifest", doc())
        workflow = read(".github/workflows/build.yml")
        steps = [
            workflow.index(f"uses: ./.github/actions/{name}\n")
            for name in ("build-native-image", "rechunk-native-image", "publish-native-image")
        ]
        self.assertEqual(steps, sorted(steps), "the build, rechunk and push order changed")
        self.assertIn(
            'podman load -i "${archive}"',
            read(".github/actions/rechunk-native-image/action.yml"),
        )
        self.assertNotIn("--format", read(".github/actions/publish-native-image/action.yml"))

    def test_the_documented_inventory_comparison_is_paths_not_hashes(self) -> None:
        self.assertIn("It\ncompares paths and not hashes on purpose", doc())
        script = read("build_files/check-brew-payload-inventory.sh")
        self.assertIn("brew-payload.manifest", script)
        self.assertNotIn("sha256sum", script)

    def test_the_signing_policy_step_is_the_documented_python_helper(self) -> None:
        self.assertIn("files/scripts/configure_signing_policy.py", doc())
        self.assertIn(
            "python3 /ctx/files/scripts/configure_signing_policy.py",
            read("build_files/build-image.sh"),
        )


class BuildImageStepOrderTests(unittest.TestCase):
    """The nine-step list for build_files/build-image.sh, in the script's order."""

    # One anchor per documented step, in the documented order. The anchors are
    # what the step acts on, not its wording: the doc is allowed to rephrase a
    # step, but not to reorder one, because the section immediately below the
    # list argues from that order ("steps 2, 3 and 4 act on that payload").
    # Anchors are the lines that run, never a mention in a comment: every one
    # of these names also appears in this script's prose, and an anchor that
    # matched the explanation instead of the step would report an order the
    # script does not have.
    ANCHORS = (
        ("installs the committed `cosign.pub`", 'install -m 0644 /ctx/cosign.pub "/etc/pki'),
        ("enables brew setup/update services", "\n/usr/bin/systemctl preset brew-setup.service"),
        ("removes the brew payload's own login-shell fragments", "\ncheck_brew_login_fragments\n"),
        (
            "installs a `PrivateTmp=yes` drop-in",
            "\n  /usr/lib/systemd/system/brew-setup.service.d/10-private-tmp.conf\n",
        ),
        ("keeps Distrobox", "\n# Distrobox is already included by Fedora Kinoite"),
        (
            "runs the ZFS install helper",
            "\npython3 /ctx/containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py\n",
        ),
        (
            "writes repository-specific signing policy",
            "\npython3 /ctx/files/scripts/configure_signing_policy.py\n",
        ),
        (
            "installs the local `tmpfiles.d` declaration",
            "\n  /usr/lib/tmpfiles.d/zfs-kinoite-complex.conf\n",
        ),
        ("removes build-only runtime/container state", "\nrm -rf /var/lib/containers\n"),
    )

    def setUp(self) -> None:
        self.items = numbered_list_after("`build-image.sh` then:\n")
        self.script = read("build_files/build-image.sh")

    def test_the_documented_list_is_the_length_this_test_covers(self) -> None:
        self.assertEqual(len(self.items), len(self.ANCHORS))

    def test_every_documented_step_says_what_this_test_thinks_it_says(self) -> None:
        for item, (phrase, _) in zip(self.items, self.ANCHORS):
            with self.subTest(step=phrase):
                self.assertIn(phrase, item)

    def test_the_script_performs_the_documented_steps_in_the_documented_order(self) -> None:
        positions = []
        for phrase, anchor in self.ANCHORS:
            with self.subTest(step=phrase):
                self.assertIn(anchor, self.script)
                positions.append(self.script.index(anchor))
        self.assertEqual(positions, sorted(positions), "build-image.sh reordered its steps")

    def test_the_two_documented_payload_checks_run_after_the_copy(self) -> None:
        """
        Steps 3 and 4 "read the image root rather than the bind mount, which is
        also why they stay on this side of the copy" -- so both are functions of
        this script, not of the pre-copy inventory.
        """
        for function in ("check_brew_login_fragments", "check_brew_setup_staging"):
            with self.subTest(function=function):
                self.assertIn(f"{function}() {{", self.script)
                self.assertIn(f"\n{function}\n", self.script)
        self.assertNotIn(
            "check_brew_login_fragments",
            read("build_files/check-brew-payload-inventory.sh"),
        )


class PrimaryKernelZfsInstallTests(unittest.TestCase):
    """Section "4. Primary-Kernel ZFS Install Logic" enumerates the helper."""

    HELPER = "containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py"

    def test_the_documented_step_list_matches_the_helper(self) -> None:
        items = numbered_list_after("Instead, the helper does this:\n")
        self.assertEqual(len(items), 6)
        helper = read(self.HELPER)
        for needle in ("/lib/modules", "newest", "kmod-zfs", "dnf5", "depmod"):
            with self.subTest(needle=needle):
                self.assertIn(needle, helper)
        self.assertIn("newest detected kernel as the supported primary kernel", items[1])

    def test_the_documented_module_forms_are_the_accepted_ones(self) -> None:
        """The doc lists the three spellings Fedora has shipped."""
        stated = re.findall(r"`(zfs\.ko(?:\.\w+)?)`", doc())
        self.assertEqual(sorted(set(stated)), ["zfs.ko", "zfs.ko.xz", "zfs.ko.zst"])
        helper = read(self.HELPER)
        for form in set(stated):
            with self.subTest(form=form):
                self.assertIn(form, helper)
        # A glob is how the helper accepts all three; a literal list of two
        # would satisfy the loop above and still miss the third.
        self.assertIn('ZFS_KO_DISK_GLOB = "zfs.ko*"', helper)

    def test_the_build_fails_when_the_primary_kernel_has_no_module(self) -> None:
        self.assertIn("fail the build if that supported kernel does not end up with", doc())
        self.assertIn("No ZFS module for supported primary kernel", read(self.HELPER))


class RechunkBandTests(unittest.TestCase):
    """The Chunkah subsection describes three actions and one skopeo flag."""

    def test_the_documented_host_preparation_is_what_the_action_installs(self) -> None:
        action = read(".github/actions/prepare-rechunk-host/action.yml")
        self.assertIn("unconditionally from Ubuntu's `resolute` apt suite", doc())
        for tool in ("crun", "buildah", "podman", "skopeo"):
            with self.subTest(tool=tool):
                self.assertIn(f"{tool}/resolute", action)

    def test_the_documented_podman_floor_is_asserted_by_the_action(self) -> None:
        stated = re.search(r"asserts podman `>= (\d+)` after installing", doc())
        self.assertIsNotNone(stated, "the overview stopped naming a podman floor")
        action = read(".github/actions/prepare-rechunk-host/action.yml")
        # The comparison the shell actually makes, not a mention of the floor:
        # the step's own comment says "podman < 5" two lines above it, so a
        # loose search here would pass while the test compared against 4.
        tests = re.findall(r"^\s*if \[ .+ -lt (\d+) \]; then$", action, re.MULTILINE)
        self.assertEqual(tests, [stated.group(1)], "the installed-podman floor moved")
        self.assertIn(
            f"Chunkah needs >= {stated.group(1)} or it loses OCI layer annotations.",
            action,
        )

    def test_the_documented_storage_relocation_is_in_the_action(self) -> None:
        self.assertIn("container storage relocated onto the runner's larger `/mnt` disk", doc())
        self.assertIn("/mnt", read(".github/actions/prepare-rechunk-host/action.yml"))

    def test_the_documented_rechunk_mechanism_is_the_one_the_action_uses(self) -> None:
        self.assertIn("`podman run --mount=type=image` against the Chunkah", doc())
        self.assertIn(
            "--mount=type=image",
            read(".github/actions/rechunk-native-image/action.yml"),
        )

    def test_both_documented_digest_preserving_copies_pass_the_flag(self) -> None:
        """
        The subsection's last point is that neither copy may re-encode the
        manifest, because that would move it off the digest the signature covers.
        """
        self.assertIn("`skopeo copy --preserve-digests`", doc())
        self.assertIn(
            "skopeo copy --multi-arch=all --preserve-digests",
            read(".github/workflows/build.yml").split("\n  sign-candidate-image:\n", 1)[1],
        )
        self.assertIn("preserve_digests=True", read("ci_tools/promote_stable.py"))


# Each bare call statement in promote_stable.main(), as (call, the phrase its
# list item must contain). The two copies are told apart by destination.
PROMOTION_STEP_PHRASES = [
    ("refuse_moved_candidate_tag", "not the digest `sign-candidate-image` signed in this run"),
    ("verify_candidate_signature", "re-verifies that digest's cosign signature"),
    ("refuse_older_than_published", "higher run number than this run's"),
    ("refuse_moved_audit_tag", "this run's own `stable-<run>-<sha>` tag"),
    ("refuse_held_base_older_than_latest", "older base than `latest`"),
    ("refuse_zfs_line_older_than_latest", "older OpenZFS line than `latest`"),
    ("_copy_and_verify_digest:audit_ref", "copies that digest to `stable-<run>-<sha>`"),
    ("_copy_and_verify_digest:stable_ref", "copies that digest to `latest`"),
    ("report_zfs_line_move", "newer OpenZFS line"),
]


def promotion_statement_calls() -> list[str]:
    """
    Return the bare call statements of `promote_stable.main()`, in order.

    `print` is left out: it reports, it does not act. A copy is named with
    the variable it copies to, so swapping the two copies is a change here.
    """
    tree = ast.parse(read("ci_tools/promote_stable.py"))
    main = next(
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    calls = []
    for statement in main.body:
        if not (isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)):
            continue
        call = statement.value
        name = call.func.id if isinstance(call.func, ast.Name) else ast.unparse(call.func)
        if name == "print":
            continue
        destination = next(
            (kw.value for kw in call.keywords if kw.arg == "destination_ref"), None
        )
        if isinstance(destination, ast.Name):
            name = f"{name}:{destination.id}"
        calls.append(name)
    return calls


class PublicationAndPromotionTests(unittest.TestCase):
    """Section "5. Promotion And Signing" lists both step sequences."""

    def test_the_publish_action_pushes_and_the_signing_job_signs(self) -> None:
        items = numbered_list_after("The publish action, in `build-candidate-image`, which holds no signing key:\n")
        self.assertEqual(len(items), 2)
        action = read(".github/actions/publish-native-image/action.yml")
        self.assertIn("-unsigned-${{ github.run_id }}", action)
        self.assertIn("unsigned-<run_id>", items[0])
        self.assertIn("--digestfile", action)
        self.assertNotIn("cosign sign", action)
        signing = numbered_list_after("`python3 -I ci_tools/sign_image.py`:\n")
        self.assertEqual(len(signing), 3)
        build = read(".github/workflows/build.yml")
        job = build.split("\n  sign-candidate-image:\n", 1)[1].split("\n  promote-stable:\n", 1)[0]
        for step in ("Confirm the pushed digest", "Sign candidate image", "Point the candidate tag at the signed digest"):
            with self.subTest(step=step):
                self.assertIn(f"- name: {step}\n", job)

    def test_the_promotion_list_names_every_step_main_takes_in_order(self) -> None:
        """
        Join the promotion list to the statements `promote_stable.main()` runs.

        Every step after the digest lookup is a bare call statement in
        `main()`: it returns nothing, and either raises or moves a tag. The
        list must give one item per such call, in the same order, so a guard
        added to `main()` cannot go unmentioned here. #361 added the refusal
        to move `latest` backwards while this test still pinned four items,
        which made the list impossible to correct.
        """
        items = numbered_list_after("It:\n")
        self.assertIn("resolves the candidate tag digest", items[0])
        self.assertIn("skopeo_inspect_digest(candidate_by_tag", read("ci_tools/promote_stable.py"))
        self.assertEqual(
            len(items[1:]),
            len(PROMOTION_STEP_PHRASES),
            "one list item per step after the digest lookup",
        )
        self.assertEqual(promotion_statement_calls(), [call for call, _ in PROMOTION_STEP_PHRASES])
        for item, (call, phrase) in zip(items[1:], PROMOTION_STEP_PHRASES):
            self.assertIn(phrase, item, f"the item for {call} should say {phrase!r}")

    def test_a_refused_promotion_is_documented_as_moving_no_tag(self) -> None:
        text = re.sub(r"\s+", " ", doc())
        self.assertIn("If this check refuses, neither tag moves.", text)
        self.assertIn("If verification fails, neither tag moves.", text)

    def test_promotion_re_verifies_the_signature_before_moving_a_tag(self) -> None:
        items = numbered_list_after("It:\n")
        self.assertIn("re-verifies that digest's cosign signature", items[2])
        source = read("ci_tools/promote_stable.py")
        verify = source.index("verify_candidate_signature(")
        self.assertLess(verify, source.index("_copy_and_verify_digest("))
        self.assertIn("cosign.pub", source + read("ci_tools/sign_image.py"))

    def test_the_documented_cancellation_reasoning_still_has_its_concurrency_block(self) -> None:
        self.assertIn("`build.yml` cancels an in-progress\npromotion", doc())
        workflow = read(".github/workflows/build.yml")
        self.assertIn("concurrency:", workflow)
        self.assertIn("cancel-in-progress: true", workflow)

    def test_latest_is_not_signed_a_second_time(self) -> None:
        self.assertIn("It does not sign `latest` again.", doc())
        self.assertNotIn("cosign sign", read("ci_tools/promote_stable.py"))


class OperationalModelTests(unittest.TestCase):
    """The operational list names workflows; the gate section names one job."""

    def documented_workflows(self) -> list[str]:
        return [
            match.group(1)
            for match in re.finditer(r"^\d+\. `([a-z-]+\.yml)`:", doc(), re.MULTILINE)
        ]

    def test_every_workflow_the_document_names_exists(self) -> None:
        named = self.documented_workflows()
        self.assertEqual(len(named), 4, named)
        for name in named:
            with self.subTest(workflow=name):
                self.assertTrue((REPO_ROOT / ".github" / "workflows" / name).is_file())

    def test_the_gate_lives_in_the_documented_job_and_only_gates_schedules(self) -> None:
        self.assertIn("the `preflight` job in `build.yml`", doc())
        self.assertIn(
            "Push and manual (`workflow_dispatch`)\nruns always build; only the daily "
            "`schedule` trigger is gated.",
            doc(),
        )
        workflow = read(".github/workflows/build.yml")
        self.assertIn("\n  preflight:\n", workflow)
        self.assertIn("python3 -m ci_tools.cli check-stable-signal", workflow)
        gated = re.findall(
            r"if: (?:github\.ref == 'refs/heads/main' && \()?"
            r"github\.event_name != 'schedule' \|\| needs\.preflight\.outputs\.should_build",
            workflow,
        )
        # Every job that consumes the gate bypasses it for non-schedule events.
        self.assertGreaterEqual(len(gated), 2)
        self.assertEqual(
            len(gated),
            workflow.count("needs.preflight.outputs.should_build"),
            "a job reads the gate output without the non-schedule bypass",
        )

    def test_pull_request_runs_never_rebuild_the_shared_cache(self) -> None:
        self.assertIn(
            "pull request runs use the read-only `prepare-validation-build`\nstep, which has no rebuild path",
            doc(),
        )
        pr = read(".github/workflows/build-pr.yml")
        self.assertIn("python3 -m ci_tools.cli prepare-validation-build", pr)
        self.assertNotIn("allow_cache_rebuild", pr)
        self.assertNotIn("prepare-main-akmods", pr)
        self.assertNotIn(
            'allow_cache_rebuild: "false"',
            read(".github/workflows/build.yml"),
        )

    def test_the_cache_signing_job_runs_in_the_documented_environment(self) -> None:
        self.assertIn(
            "a dedicated `sign-akmods-cache` job (in `build.yml`, running in the\n"
            "`production-signing` environment)",
            doc(),
        )
        workflow = read(".github/workflows/build.yml")
        self.assertIn("\n  sign-akmods-cache:\n", workflow)
        job = workflow[workflow.index("\n  sign-akmods-cache:\n") :]
        self.assertIn("environment: production-signing", job[: job.index("\n  build-candidate")])

    def test_the_triage_workflow_keys_on_the_documented_artifact_prefix(self) -> None:
        self.assertIn("checks for a `build-inputs-<run_id>` artifact", doc())
        self.assertIn(
            "startsWith('build-inputs-')",
            read(".github/workflows/akmods-failure-triage.yml"),
        )

    def test_the_documented_defaults_file_is_where_the_workflows_read_from(self) -> None:
        self.assertIn("keep workflow defaults in one checked-in file", doc())
        self.assertTrue(DEFAULTS_PATH.is_file())
        self.assertIn("load-ci-defaults", read(".github/workflows/build.yml"))

    def test_the_documented_container_image_exception_is_still_one_literal(self) -> None:
        """
        The overview's closing exception: `jobs.<job>.container.image` cannot
        read the defaults file, so the main akmods job carries one literal fallback.
        """
        self.assertIn("still carries one literal\n  fallback build-container ref", doc())
        configured = defaults()["DEFAULT_BUILD_CONTAINER_IMAGE"]
        base = configured.split("@")[0]
        workflow = read(".github/workflows/build.yml")
        literals = re.findall(rf"^\s+image: .*{re.escape(base)}.*$", workflow, re.MULTILINE)
        self.assertEqual(len(literals), 1, literals)


if __name__ == "__main__":
    unittest.main()
