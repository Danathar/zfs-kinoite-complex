"""
Script: ci_tools/check_stable_signal.py
What: Decides whether the scheduled production workflow should build.
Doing: Compares the current upstream stable-signal digest, and the current
resolved ZFS patch version, against what is recorded on this repo's latest
promoted image.
Why: Scheduled runs should only spend build time when Kinoite stable has
advanced OR the OpenZFS release this run would build has changed -- otherwise a
patch release (including a security fix) could sit unbuilt indefinitely while
the base image itself stayed still. That release comes from the same selection
input resolution uses (`ci_tools.zfs_release.select_zfs_version`), so a newer
OpenZFS line that the upstream kernel needs also builds here.
Separately, a scheduled run builds when this repository's main branch has a
commit that changes the image and has never shipped. Merging to main starts a
push build, and a scheduled run that starts while that build is still running
cancels it (`concurrency` in build.yml). Without this check the scheduled run
would then skip, because no upstream signal moved, and the merged change would
never reach `:latest`.
Goal: Fail closed on unknown upstream state and skip only truly unchanged
scheduled runs.
"""

from __future__ import annotations

import json
import os
import re
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from http.client import HTTPException
from time import monotonic, sleep
from typing import TypeVar

from ci_tools.common import (
    REGISTRY_METADATA_TIMEOUT,
    REGISTRY_RETRY_ATTEMPTS,
    REGISTRY_RETRY_DELAY_SECONDS,
    CiToolError,
    normalize_owner,
    optional_env,
    registry_creds_from_env,
    require_env,
    require_env_or_default,
    skopeo_inspect_json,
    skopeo_inspect_json_optional,
    write_github_outputs,
)
from ci_tools.held_base_copy import (
    GATE_COPY_MISSING_REASON,
    held_base_copy_exists,
    held_base_copy_ref,
)
from ci_tools.prune_registry import STABLE_RE
from ci_tools.resolve_build_inputs import (
    BASE_IMAGE_LABEL,
    BASE_VERSION_LABEL,
    KERNEL_HOLD_MAX_DAYS,
    ZFS_VERSION_LABEL,
    dated_base_version_key,
    kernel_exceeds_maximum,
)
from ci_tools.zfs_release import resolve_linux_maximum, select_zfs_version

STABLE_SIGNAL_IMAGE_LABEL = "org.zfs-kinoite-complex.stable-signal-image"
STABLE_SIGNAL_DIGEST_LABEL = "org.zfs-kinoite-complex.stable-signal-digest"
KERNEL_HELD_FROM_LABEL = "org.zfs-kinoite-complex.kernel-held-from"
# BASE_IMAGE_LABEL, BASE_VERSION_LABEL and ZFS_VERSION_LABEL are imported above
# from resolve_build_inputs, which defines each once, and are re-read from here by
# promote_stable.py. BASE_VERSION_LABEL is inherited from the Kinoite base, so it
# names the dated base the image was built on.

# A literal copy of `on.push.paths-ignore` in .github/workflows/build.yml. A
# push that changes only these paths starts no build, so a commit that changes
# only these paths has nothing to ship. GitHub reads that list as literal YAML,
# so it cannot be generated from here; tests/test_check_stable_signal.py keeps
# the two equal.
PUSH_PATHS_IGNORE = (
    "README.md",
    "**/README.md",
    "docs/**",
    "**/*.md",
    ".editorconfig",
    ".gitignore",
    "LICENSE",
    ".claude/**",
    ".cursor/**",
    ".github/ISSUE_TEMPLATE/**",
    ".github/pull_request_template.md",
    ".github/prompts/**",
    ".github/labeler.yml",
    "tests/**",
    ".coverage-thresholds.json",
    ".mutation-survivors.json",
    "renovate.json",
)

GITHUB_API_URL = "https://api.github.com"
# The compare API returns at most this many files and silently drops the rest.
# A file list of this length may be incomplete, so it cannot prove that every
# change is in an ignored path.
COMPARE_FILES_CAP = 300
# How many `stable-*` audit tags, newest first, to inspect while looking for
# the one that shares `:latest`'s digest. Promotion writes the audit tag just
# before it moves `:latest`, so the newest one matches unless a promotion was
# cancelled between the two copies or `:latest` was moved by hand.
MAX_AUDIT_TAGS_INSPECTED = 10
# One deadline for the whole audit-tag walk, in seconds. Each registry read may
# take up to `REGISTRY_METADATA_TIMEOUT`, so ten slow inspects alone could
# outlast the preflight job's `timeout-minutes`. Past this deadline the walk
# stops and reports the shipped commit as unknown, which builds. The deadline is
# checked before each read, and every attempt of every read (the tag listing, each
# inspect and each retry) is given only the time left when that attempt starts,
# never more than `REGISTRY_METADATA_TIMEOUT` (`_attempt_budget`), so the walk
# itself never runs past it. The 5s delay before a retry is inside the walk too:
# no retry starts when its delay would reach the deadline.
#
# Worst case for the whole gate, in seconds. Only the walk retries; every other
# read is a single attempt, so there is nothing else to multiply:
#
#   audit-tag walk (tag list, <= 10 inspects, all retries and delays)    300
#   signal-image inspect                       1 x REGISTRY_METADATA_TIMEOUT 120
#   `:latest` inspect                          1 x REGISTRY_METADATA_TIMEOUT 120
#   held-base copy inspect                     1 x REGISTRY_METADATA_TIMEOUT 120
#   OpenZFS release pages     MAX_RELEASE_PAGES (5) x 30s GitHub call        150
#   META reads, floor line + 4 newer lines     5 x 30s GitHub call           150
#   META read for the held skip                1 x 30s GitHub call            30
#   compare API                                1 x 30s GitHub call            30
#                                                                     total 1020
#
# 1020s is 17 minutes, against the preflight job's 20-minute (1200s)
# `timeout-minutes` in build.yml. The 180s left over covers checkout, the tool
# install and up to six more META reads (a selection that tries up to eleven
# lines). `tests/test_check_stable_signal.py` computes the sum from these
# constants and fails when it reaches the job limit.
AUDIT_TAG_WALK_DEADLINE_SECONDS = 300.0


@dataclass(frozen=True)
class StableSignalDecision:
    """
    Resolved decision and metadata for the scheduled-build gate.

    `zfs_version` is the OpenZFS release the gate selected
    (`ci_tools.zfs_release.select_zfs_version`). It is only meaningful for the
    schedule-event path:
    non-schedule events leave it "" because the actual `zfs-version` image
    label is sourced from the real build's own resolution (see
    `build-zfs-akmods` in `build.yml`), not from this gate, so resolving it
    here a second time would just be a wasted network call.
    """

    should_build: bool
    reason: str
    stable_signal_ref: str
    stable_signal_digest: str
    zfs_version: str
    # The copy of `:latest`'s held base that the gate checked when it said
    # `kernel-held-copy-missing`; "" for every other reason. The main build compares it with the
    # copy it keeps, so a copy of a different base never reads as the gate's disagreement.
    held_copy_ref: str = ""


def _bypass_decision(stable_signal_image: str) -> StableSignalDecision:
    """
    Always build on push/manual events, but still record stable-signal provenance.

    Without a digest here, the candidate's stable-signal-digest label (and the
    label promoted onto `:latest`) would be empty, so the next scheduled run
    would always see "current-latest-missing-stable-signal-labels" and do a
    full rebuild even when Kinoite stable never moved. The lookup is
    best-effort: a registry hiccup must not fail a push/manual build, so any
    failure here just falls back to the previous empty-digest behavior.
    """
    stable_signal_digest = ""
    try:
        inspect_json = skopeo_inspect_json_optional(_docker_ref(stable_signal_image))
        if inspect_json is not None:
            stable_signal_digest = str(inspect_json.get("Digest") or "")
    except CiToolError:
        stable_signal_digest = ""

    return StableSignalDecision(
        should_build=True,
        reason="not-schedule-event",
        stable_signal_ref=stable_signal_image,
        stable_signal_digest=stable_signal_digest,
        zfs_version="",
    )


def _held_base_within_hold_window(base_version: str, today: date) -> bool:
    """
    True when a held image's base (`44.20261110.0`) is still inside the hold window.

    An unreadable version counts as outside it, so the gate builds rather than
    skips on a label it cannot read.
    """
    key = dated_base_version_key(base_version)
    if key is None:
        return False
    return (today - key[1]).days <= KERNEL_HOLD_MAX_DAYS


def _docker_ref(image_ref: str) -> str:
    """Return a `docker://` registry ref for `skopeo` commands."""
    if image_ref.startswith("docker://"):
        return image_ref
    return f"docker://{image_ref}"


def _github_glob_regex(pattern: str) -> re.Pattern[str]:
    """
    Translate one workflow path filter into a regular expression.

    GitHub's filter syntax is not `fnmatch`: `*` stops at `/`, `**` crosses
    it, and `**/` also matches no directory at all, so `**/*.md` matches a
    root `CHANGELOG.md` as well as `docs/a/b.md`. `fnmatch` lets `*` cross
    `/`, which would read `docs/*` as covering every nested file. Only the
    syntax `PUSH_PATHS_IGNORE` uses is translated; anything else is refused
    rather than guessed at, so adding a pattern with `?`, `[`, `]`, `!` or `+`
    to the list fails the tests instead of matching the wrong files. `?` is
    refused because GitHub reads it as "zero or one of the preceding
    character", not as one character, so translating it like a shell glob
    would match the wrong files. Three or more stars in a row are refused for the
    same reason: GitHub does not define them, and reading them one way or
    another changes which paths match.
    """
    if "***" in pattern:
        raise CiToolError(f"Unsupported path filter syntax in {pattern!r}")
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] in "?[]!+":
            raise CiToolError(f"Unsupported path filter syntax in {pattern!r}")
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def is_push_ignored_path(path: str) -> bool:
    """True when a push changing only `path` would start no build.yml run."""
    return any(_github_glob_regex(pattern).match(path) for pattern in PUSH_PATHS_IGNORE)


def _list_repository_tags(repository_ref: str, *, creds: str, timeout: float) -> list[str]:
    """
    Return every tag in `repository_ref`, through promotion's own lister.

    `ci_tools.promote_stable` imports this module for its label names, so a
    top-level import of it here would be circular.
    """
    from ci_tools.promote_stable import list_repository_tags

    return list_repository_tags(repository_ref, creds=creds, timeout=timeout)


T = TypeVar("T")


def _attempt_budget(deadline: float) -> float:
    """
    Return the seconds one registry read may take if it starts now.

    The time left before `deadline`, never more than `REGISTRY_METADATA_TIMEOUT`.
    Read at the start of every attempt, so a retry that starts late gets only
    what is left and not the budget its first attempt was given. Raises when
    nothing is left, which the caller turns into "unknown".
    """
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise CiToolError("The audit-tag walk reached its deadline")
    return min(REGISTRY_METADATA_TIMEOUT, remaining)


def _read_with_retries(read: Callable[[float], T], *, deadline: float) -> T:
    """
    Run one registry read, retrying a `CiToolError` before giving up.

    `read` is called with the time budget for that one attempt, computed when
    the attempt starts (`_attempt_budget`), and must not run longer.

    One transient registry error would otherwise read as "the shipped commit is
    unknown" and cost a full build and a new image digest for unchanged source.
    A retry only repeats the read: it either returns the registry's answer or
    raises again, and the caller still turns a raise into a build. No retry
    starts when its delay would run past `deadline`, and no attempt runs longer
    than the time left before it, so retries cannot stretch the walk beyond the
    bound `AUDIT_TAG_WALK_DEADLINE_SECONDS` sets.
    """
    for attempt in range(1, REGISTRY_RETRY_ATTEMPTS):
        budget = _attempt_budget(deadline)
        try:
            return read(budget)
        except CiToolError as exc:
            if monotonic() + REGISTRY_RETRY_DELAY_SECONDS >= deadline:
                raise
            print(
                f"Registry read attempt {attempt} of {REGISTRY_RETRY_ATTEMPTS} failed, "
                f"retrying in {REGISTRY_RETRY_DELAY_SECONDS}s: {exc}",
                flush=True,
            )
            sleep(REGISTRY_RETRY_DELAY_SECONDS)
    return read(_attempt_budget(deadline))


def find_shipped_commit(*, image_org: str, image_name: str, latest_digest: str, creds: str) -> str:
    """
    Return the short commit `:latest` was built from, or "" if it cannot be told.

    Promotion writes `stable-<run>-<sha7>` with the same digest just before it
    moves `:latest`, and `<sha7>` is the first 7 characters of that run's
    `GITHUB_SHA`. `:latest` carries no label with this repository's commit, so
    the audit tag is the only record of it, and it exists for every image
    promoted before this check did.

    Tags are inspected from the highest run number down, and the first one
    whose digest is `:latest`'s wins. An empty `:latest` digest, no matching
    tag among the newest `MAX_AUDIT_TAGS_INSPECTED`, any registry error that
    survives `REGISTRY_RETRY_ATTEMPTS` attempts, or running past
    `AUDIT_TAG_WALK_DEADLINE_SECONDS` returns "", which the caller
    turns into a build: not knowing what shipped is never read as "everything
    shipped".
    """
    if not latest_digest:
        return ""
    repository_ref = f"docker://ghcr.io/{image_org}/{image_name}"
    deadline = monotonic() + AUDIT_TAG_WALK_DEADLINE_SECONDS
    try:
        tags = _read_with_retries(
            lambda budget: _list_repository_tags(repository_ref, creds=creds, timeout=budget),
            deadline=deadline,
        )
        audit_tags = sorted(
            (tag for tag in tags if STABLE_RE.match(tag)),
            key=lambda tag: int(tag.split("-")[1]),
            reverse=True,
        )
        for tag in audit_tags[:MAX_AUDIT_TAGS_INSPECTED]:
            if monotonic() >= deadline:
                print(
                    f"Gave up reading the audit tags of {repository_ref} after "
                    f"{AUDIT_TAG_WALK_DEADLINE_SECONDS:.0f}s"
                )
                return ""
            inspect_json = _read_with_retries(
                lambda budget, tag=tag: (
                    skopeo_inspect_json(f"{repository_ref}:{tag}", creds=creds, timeout=budget)
                ),
                deadline=deadline,
            )
            if str(inspect_json.get("Digest") or "") == latest_digest:
                return tag.split("-")[2]
    except CiToolError as exc:
        print(f"Could not read the audit tags of {repository_ref}: {exc}")
    return ""


def fetch_commit_comparison(*, repository: str, base: str, head: str) -> dict:
    """
    Return the GitHub compare API's view of `base...head`.

    The preflight checkout is depth 1, so `git diff` would need a fetch first;
    the API needs only the job's `GITHUB_TOKEN`, which has `contents: read`.
    Every transport or payload failure is raised as `CiToolError`, including
    `http.client.HTTPException` (for example `IncompleteRead` when the
    connection drops mid-body), which is not an `OSError`.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "zfs-kinoite-complex",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = f"{GITHUB_API_URL}/repos/{repository}/compare/{base}...{head}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except (OSError, ValueError, HTTPException) as exc:
        raise CiToolError(f"Failed to compare {base}...{head} in {repository}: {exc}") from exc
    if not isinstance(payload, dict):
        raise CiToolError(f"Unexpected compare payload for {base}...{head} in {repository}")
    return payload


def unshipped_commits_reason(
    *, repository: str, shipped_commit: str, head_sha: str
) -> str | None:
    """
    Return a build reason when main has an image change `:latest` lacks, else None.

    None means `:latest` was built from `head_sha`, or every file changed
    since is one a push would not have built for. Every case this function
    cannot settle returns a build reason instead of raising, because a raise
    here would fail the scheduled run and leave the change unshipped all the
    same. Building is the safe side: promotion still refuses to move `:latest`
    backwards.
    """
    if not shipped_commit:
        return "unshipped-commits-source-unknown"
    if head_sha.startswith(shipped_commit):
        return None
    try:
        comparison = fetch_commit_comparison(
            repository=repository, base=shipped_commit, head=head_sha
        )
    except CiToolError as exc:
        # A 404 lands here too, for example after a force-push removed the
        # shipped commit from the repository.
        print(f"Unshipped-commit check could not compare: {exc}")
        return "unshipped-commits-compare-failed"

    status = comparison.get("status")
    if status == "identical":
        return None
    if status != "ahead":
        # `behind` or `diverged`: main no longer contains what shipped.
        return "unshipped-commits-history-diverged"

    files = comparison.get("files")
    if not isinstance(files, list):
        return "unshipped-commits-compare-failed"
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            return "unshipped-commits-compare-failed"
        paths = [entry["filename"]]
        # A rename is a change on both sides: moving a file out of the image
        # tree changes the image as much as moving one in.
        if isinstance(entry.get("previous_filename"), str):
            paths.append(entry["previous_filename"])
        if any(not is_push_ignored_path(path) for path in paths):
            return "unshipped-commits"
    if len(files) >= COMPARE_FILES_CAP:
        return "unshipped-commits-file-list-truncated"
    return None


def evaluate_stable_signal_gate(
    *,
    image_org: str,
    image_name: str,
    stable_signal_image: str,
    zfs_minor_version: str,
    creds: str,
    repository: str,
    head_sha: str,
    today: date | None = None,
) -> StableSignalDecision:
    """
    Compare upstream stable-signal state, AND the OpenZFS release a build would
    select now, against the last promoted image's labels.

    The upstream stable-signal image is authoritative for base-image cadence.
    Independently, the selected OpenZFS release is authoritative for ZFS
    cadence: a scheduled run must build when either one has moved, not just
    when the base image has. Without the ZFS check, a new OpenZFS patch
    (including a security fix) could sit unbuilt indefinitely as long as
    Kinoite stable itself did not move.

    The selection is made before any comparison, from the configured line,
    the line `:latest` runs, and the kernel of the upstream signal image (never
    `:latest`'s own kernel, which may be held). So a newer OpenZFS line that
    the upstream kernel needs builds on `zfs-version-advanced`, and once it has
    shipped the label equals the selection, so there is no nightly rebuild.

    The repo's own `:latest` image is only a provenance source for the last
    promoted values of both signals.

    Only when no other reason asks for a build does it look for a commit on
    main (`head_sha`, in `repository`) that changes the image and has not
    shipped. That check comes after every other build reason and before
    either skip, so it can only add builds: every reason above still builds
    whatever it finds, and neither skip can hide an unshipped change.
    """
    stable_signal_inspect = skopeo_inspect_json(_docker_ref(stable_signal_image))
    stable_signal_digest = str(stable_signal_inspect.get("Digest") or "")
    if not stable_signal_digest:
        raise CiToolError(
            f"Missing digest in skopeo inspect output for {_docker_ref(stable_signal_image)}"
        )

    # The newest upstream base's kernel. The signal image stands in for the
    # base image: both are the same Kinoite tag in ci/defaults.json.
    upstream_kernel = str((stable_signal_inspect.get("Labels") or {}).get("ostree.linux") or "")

    current_latest = f"ghcr.io/{image_org}/{image_name}:latest"
    current_latest_inspect = skopeo_inspect_json_optional(_docker_ref(current_latest), creds=creds)
    selection = select_zfs_version(
        configured_line=zfs_minor_version,
        latest_zfs_version=str(
            ((current_latest_inspect or {}).get("Labels") or {}).get(ZFS_VERSION_LABEL) or ""
        ),
        kernel_release=upstream_kernel,
    )
    current_zfs_version = selection.version
    if selection.moved:
        print(
            f"OpenZFS {selection.floor_line} does not support the upstream kernel "
            f"{upstream_kernel}; selected OpenZFS {current_zfs_version} on the newer "
            f"{selection.line} line."
        )
    if current_latest_inspect is None:
        return StableSignalDecision(
            should_build=True,
            reason="current-latest-missing",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    labels = current_latest_inspect.get("Labels") or {}
    previous_signal_image = str(labels.get(STABLE_SIGNAL_IMAGE_LABEL) or "")
    previous_signal_digest = str(labels.get(STABLE_SIGNAL_DIGEST_LABEL) or "")
    previous_zfs_version = str(labels.get(ZFS_VERSION_LABEL) or "")
    if not previous_signal_image or not previous_signal_digest:
        return StableSignalDecision(
            should_build=True,
            reason="current-latest-missing-stable-signal-labels",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    if not previous_zfs_version:
        return StableSignalDecision(
            should_build=True,
            reason="current-latest-missing-zfs-version-label",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    if previous_signal_image != stable_signal_image:
        return StableSignalDecision(
            should_build=True,
            reason="stable-signal-image-changed",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    if previous_zfs_version != current_zfs_version:
        return StableSignalDecision(
            should_build=True,
            reason="zfs-version-advanced",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    # While `:latest` is held on an older base, Kinoite still publishes a new
    # digest every day, but every one of them carries the kernel OpenZFS cannot
    # build for, so a rebuild would resolve the same held base again. Skip
    # until the upstream kernel is supported (the hold then lifts) or the held
    # base passes the hold window (the build then runs and fails, as it did
    # before holds existed). It asks whether the *selected* release supports the
    # upstream kernel. A newer line that does was already selected above and
    # built on `zfs-version-advanced`; this is the second guard.
    #
    # A held `:latest` past the window builds whether or not upstream moved,
    # so the run fails and says so instead of the gate skipping forever.
    #
    # A held `:latest` whose base copy is not confirmed readable builds too, and
    # that build makes the copy (`ci_tools/held_base_copy.py`). Without this, a
    # hold that began while the copy could not be made would skip every night
    # below and never get one, and would fail once quay.io deletes the held tag
    # after four weeks. The copy is read with a token, so this asks with this
    # job's token. "Missing", `denied`, 401 and 403 are all "not confirmed
    # readable": they build, never skip and never raise. The main build's
    # post-copy check uses the main job's own token, so it cannot tell that
    # this gate's read token could not see the copy. The build is told the
    # reason and the copy ref checked here instead (`GATE_REASON` and
    # `GATE_COPY_REF`), and it fails when it finds that same copy already
    # there, so a copy this gate cannot see fails that run instead of
    # rebuilding nightly.
    previous_kernel_held_from = str(labels.get(KERNEL_HELD_FROM_LABEL) or "")
    if previous_kernel_held_from:
        held_base_version = str(labels.get(BASE_VERSION_LABEL) or "")
        if not _held_base_within_hold_window(
            held_base_version, today or datetime.now(UTC).date()
        ):
            return StableSignalDecision(
                should_build=True,
                reason="kernel-held-past-hold-window",
                stable_signal_ref=stable_signal_image,
                stable_signal_digest=stable_signal_digest,
                zfs_version=current_zfs_version,
            )
        copy_ref = held_base_copy_ref(image_org, str(labels.get(BASE_IMAGE_LABEL) or ""))
        if not copy_ref or not held_base_copy_exists(copy_ref, creds=creds):
            return StableSignalDecision(
                should_build=True,
                reason=GATE_COPY_MISSING_REASON,
                stable_signal_ref=stable_signal_image,
                stable_signal_digest=stable_signal_digest,
                zfs_version=current_zfs_version,
                held_copy_ref=copy_ref,
            )
    held_upstream_kernel_unsupported = False
    if previous_signal_digest != stable_signal_digest and previous_kernel_held_from:
        held_upstream_kernel_unsupported = bool(upstream_kernel) and kernel_exceeds_maximum(
            upstream_kernel, resolve_linux_maximum(current_zfs_version)
        )

    if previous_signal_digest != stable_signal_digest and not held_upstream_kernel_unsupported:
        return StableSignalDecision(
            should_build=True,
            reason="stable-signal-advanced",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    # Every build reason above has passed, and both remaining paths skip. A
    # merged change whose own push build was cancelled (or failed) would sit
    # behind either skip forever, so look for one first.
    shipped_commit = find_shipped_commit(
        image_org=image_org,
        image_name=image_name,
        latest_digest=str(current_latest_inspect.get("Digest") or ""),
        creds=creds,
    )
    unshipped_reason = unshipped_commits_reason(
        repository=repository, shipped_commit=shipped_commit, head_sha=head_sha
    )
    if unshipped_reason is not None:
        return StableSignalDecision(
            should_build=True,
            reason=unshipped_reason,
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    if held_upstream_kernel_unsupported:
        return StableSignalDecision(
            should_build=False,
            reason="kernel-held-upstream-kernel-still-unsupported",
            stable_signal_ref=stable_signal_image,
            stable_signal_digest=stable_signal_digest,
            zfs_version=current_zfs_version,
        )

    return StableSignalDecision(
        should_build=False,
        reason="stable-signal-unchanged",
        stable_signal_ref=stable_signal_image,
        stable_signal_digest=stable_signal_digest,
        zfs_version=current_zfs_version,
    )


def main() -> None:
    image_name = require_env_or_default("IMAGE_NAME")
    stable_signal_image = require_env_or_default("STABLE_SIGNAL_IMAGE")
    event_name = optional_env("GITHUB_EVENT_NAME")

    if event_name and event_name != "schedule":
        decision = _bypass_decision(stable_signal_image)
    else:
        image_org = normalize_owner(require_env("GITHUB_REPOSITORY_OWNER"))
        creds = registry_creds_from_env(required=True)
        zfs_minor_version = require_env_or_default("DEFAULT_ZFS_MINOR_VERSION")

        decision = evaluate_stable_signal_gate(
            image_org=image_org,
            image_name=image_name,
            stable_signal_image=stable_signal_image,
            zfs_minor_version=zfs_minor_version,
            creds=creds,
            repository=require_env("GITHUB_REPOSITORY"),
            head_sha=require_env("GITHUB_SHA"),
        )

    write_github_outputs(
        {
            "should_build": "true" if decision.should_build else "false",
            "reason": decision.reason,
            "stable_signal_ref": decision.stable_signal_ref,
            "stable_signal_digest": decision.stable_signal_digest,
            "zfs_version": decision.zfs_version,
            "held_copy_ref": decision.held_copy_ref,
        }
    )

    print(
        "Stable-signal decision: "
        f"should_build={decision.should_build} "
        f"reason={decision.reason} "
        f"stable_signal_ref={decision.stable_signal_ref} "
        f"stable_signal_digest={decision.stable_signal_digest} "
        f"zfs_version={decision.zfs_version} "
        f"held_copy_ref={decision.held_copy_ref}"
    )


if __name__ == "__main__":
    main()
