"""
Script: ci_tools/resolve_build_inputs.py
What: Resolves and validates input references for one `main` workflow run.
Doing: Uses lock file or defaults, resolves digests/tags, and writes outputs.
Why: Keeps all jobs in the run on the same inputs.
Goal: Provide trusted base/build/kernel values for downstream steps.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from ci_tools.classify_akmods_failure import kernel_major_minor
from ci_tools.common import (
    REGISTRY_METADATA_TIMEOUT,
    REGISTRY_RETRY_ATTEMPTS,
    REGISTRY_TRANSFER_TIMEOUT,
    REPO_ROOT,
    CiToolError,
    cosign_verify,
    extract_fedora_version,
    git_ls_remote_resolve,
    is_missing_image_error,
    is_registry_permission_error,
    load_repo_defaults,
    normalize_owner,
    optional_env,
    registry_auth_dir,
    registry_auth_file,
    registry_creds_from_env,
    require_env,
    require_env_or_default,
    run_cmd,
    run_cmd_with_retries,
    run_json_cmd,
    skopeo_inspect_digest,
    skopeo_inspect_json,
    skopeo_inspect_json_optional,
    sort_kernel_releases,
    write_github_outputs,
)
from ci_tools.zfs_release import (
    resolve_linux_maximum,
    select_zfs_version,
    zfs_line_of,
)

TAG_FROM_REF_RE = re.compile(r"^[^@]+:([^/:@]+)$")
GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DATE_STAMPED_TAG_RE = re.compile(r"-[0-9]{8}(\.[0-9]+)?$")
PLAIN_VERSION_LABEL_RE = re.compile(r"^(?P<fedora>[0-9]+)\.(?P<stamp>[0-9]{8}(?:\.[0-9]+)?)$")
PREFIXED_VERSION_LABEL_RE = re.compile(
    r"^(?P<prefix>[^-]+)-(?P<fedora>[0-9]+)\.(?P<stamp>[0-9]{8}(?:\.[0-9]+)?)$"
)
# A Kinoite daily tag such as `44.20261110.0`. The arch-suffixed copies
# (`44.20261110.0-x86_64`) deliberately do not match: the plain tag is the one
# the rest of this module pins and records.
DATED_BASE_TAG_RE = re.compile(r"^(?P<fedora>[0-9]+)\.(?P<day>[0-9]{8})\.(?P<respin>[0-9]+)$")
# How old, by its own date, a base a held build stands on may be. Past this the
# run fails as it did before the hold existed: a held base is all of Fedora
# frozen on that day, security updates included, not only the kernel. The owner
# set 90 days (#628), because OpenZFS can take a couple of months to release
# support for a new kernel line. Input resolution and the scheduled gate
# (`ci_tools/check_stable_signal.py`) both read this one constant, so the gate
# can never keep skipping after the real build would already fail.
#
# Kinoite labels its images `quay.expires-after=4w`: quay.io deletes a dated
# tag after four weeks. A hold longer than that stands on this repository's own
# copy of the held base (`HELD_BASE_PACKAGE`), which the main build keeps with
# `ci_tools/held_base_copy.py`.
KERNEL_HOLD_MAX_DAYS = 90
# The GHCR package, under this repository's owner, that holds the copies of
# held bases. Each copy is the same digest as the base it was copied from and
# is tagged with that base's `org.opencontainers.image.version` exactly
# (`44.20261110.0`), the tag `choose_base_image_tag` tries first.
HELD_BASE_PACKAGE = "zfs-kinoite-complex-held-base"
# Inherited from the Kinoite base, so it names the dated base an image was built on.
BASE_VERSION_LABEL = "org.opencontainers.image.version"
# The digest-pinned base an image was built on, written by `build-native-image`.
BASE_IMAGE_LABEL = "org.zfs-kinoite-complex.base-image"
# The exact OpenZFS release an image carries, written by `build-native-image`.
# `ci_tools.check_stable_signal.ZFS_VERSION_LABEL` is the same name; that module
# imports this one, so it cannot be imported from there.
ZFS_VERSION_LABEL = "org.zfs-kinoite-complex.zfs-version"


class HeldBaseCopiesUnreadable(CiToolError):
    """
    The held-base copy package could not be read with the job's token.

    Every read of the package uses the job's token, so nothing depends on its visibility. GHCR
    answers a read of a package that does not exist yet, and sometimes a read the token is not
    allowed, with `denied` or a 403, so this never means
    "there are no copies". It means "not confirmed readable".
    """


@dataclass(frozen=True)
class ResolvedBuildInputs:
    """
    Resolved values that downstream workflow jobs need for one build run.

    We keep this as a dataclass so multiple commands can share the same resolved
    values without each command re-implementing the environment and registry
    lookup flow.

    Important policy note:
    - `detected_kernel_releases` records every detected kernel directory in the base image
    - `kernel_release` is the supported primary kernel this repo builds and validates against
    - `zfs_version` is the exact OpenZFS release this run builds (for example `2.4.3`),
      chosen by `ci_tools.zfs_release.select_zfs_version`, and `zfs_minor_version` is its
      line (for example `2.4`). After a move to a newer line the line is the selected one,
      not the configured one. The cache-reuse check and the scheduled-build gate compare
      on `zfs_version`, not the line, so a new OpenZFS patch on an unchanged line still
      forces a rebuild instead of being masked by a cache that only matches the line.
    - `latest_zfs_minor_version` is the line `:latest` ran before this build, or "" when it
      could not be told. The triage workflow compares it with `zfs_minor_version` to say
      when a promoted build moved to a newer OpenZFS line.
    - `zfs_version_locked` is true only when a lock file replay pinned `zfs_version`, so
      the version came from the lock and not from `select_zfs_version`. A replay whose
      lock names no version selects it live, and this stays false.
    """

    version: str
    kernel_release: str
    detected_kernel_releases: tuple[str, ...]
    base_image_ref: str
    base_image_name: str
    base_image_tag: str
    base_image_pinned: str
    base_image_digest: str
    build_container_ref: str
    build_container_pinned: str
    build_container_digest: str
    brew_image_ref: str
    brew_image_pinned: str
    brew_image_digest: str
    zfs_minor_version: str
    zfs_version: str
    akmods_upstream_ref: str
    use_input_lock: bool
    lock_file_path: str
    # The newest base image's kernel when this run held the base back because
    # OpenZFS does not support that kernel yet; "" when it did not.
    kernel_held_from: str = ""
    latest_zfs_minor_version: str = ""
    zfs_version_locked: bool = False


@dataclass(frozen=True)
class ConfiguredBuildInputs:
    """Top-level workflow inputs resolved before any registry lookups."""

    use_input_lock: bool
    lock_file_path: str
    build_container_ref: str
    base_image_ref: str
    brew_image_ref: str
    zfs_minor_version: str
    # Empty unless a lock file pinned an exact patch version. Replay mode must
    # not re-resolve this from the live OpenZFS release list, or the "replay"
    # would build a different ZFS version than the run it claims to reproduce.
    locked_zfs_version: str
    akmods_upstream_ref: str


@dataclass(frozen=True)
class BuildInputResolution:
    """
    Full resolution result, including debug-only metadata used in logs.

    `label_kernel_release` and `candidate_tags` help explain why a particular
    immutable base tag was selected, but only `inputs` needs to travel to later
    workflow steps.
    """

    inputs: ResolvedBuildInputs
    label_kernel_release: str
    candidate_tags: tuple[str, ...]


def extract_source_tag(image_ref: str) -> str:
    """Return the tag from an image ref like `name:tag`, or empty string."""
    match = TAG_FROM_REF_RE.match(image_ref)
    return match.group(1) if match else ""


def _resolve_akmods_ref_value(value: str, repo_url: str) -> str:
    if GIT_SHA_RE.match(value):
        return value
    if not repo_url:
        raise CiToolError("AKMODS_UPSTREAM_REPO is required to resolve non-SHA AKMODS_UPSTREAM_REF")
    return git_ls_remote_resolve(repo_url, value)


def choose_base_image_tag(
    *,
    source_tag: str,
    version_label: str,
    fedora_version: str,
    expected_digest: str,
    digest_lookup: Callable[[str], str],
) -> tuple[str, list[str]]:
    """
    Pick a stable base tag for this run.

    Rules:
    - If the source tag is already date-stamped, keep it.
    - Otherwise derive candidate tags from version label and choose the one
      that resolves to the expected digest.
    """
    # If we already got a date-stamped tag, treat it as stable for this run,
    # but still confirm it resolves to the expected digest so a moved tag
    # cannot slip through the early-return.
    if source_tag and DATE_STAMPED_TAG_RE.search(source_tag):
        if digest_lookup(source_tag) != expected_digest:
            raise CiToolError(
                f"Date-stamped source tag {source_tag} no longer resolves to digest "
                f"{expected_digest}"
            )
        return source_tag, [source_tag]

    candidate_tags: list[str] = []

    def append_candidate(tag: str) -> None:
        if tag and tag not in candidate_tags:
            candidate_tags.append(tag)

    prefixed_match = PREFIXED_VERSION_LABEL_RE.match(version_label)
    plain_match = PLAIN_VERSION_LABEL_RE.match(version_label)

    if prefixed_match:
        version_suffix = prefixed_match.group("stamp")
        label_prefix = prefixed_match.group("prefix")
        label_fedora_version = prefixed_match.group("fedora")
        normalized_suffix = version_suffix.split(".", 1)[0]
        append_candidate(version_label)
        append_candidate(f"{source_tag or label_prefix}-{version_suffix}")
        append_candidate(f"{fedora_version}-{version_suffix}")
        append_candidate(f"{fedora_version}-{label_fedora_version}.{version_suffix}")
        if normalized_suffix != version_suffix:
            append_candidate(f"{source_tag or label_prefix}-{label_fedora_version}.{normalized_suffix}")
            append_candidate(f"{source_tag or label_prefix}-{normalized_suffix}")
            append_candidate(f"{fedora_version}-{label_fedora_version}.{normalized_suffix}")
            append_candidate(f"{fedora_version}-{normalized_suffix}")
            append_candidate(f"{label_fedora_version}.{normalized_suffix}")
    elif plain_match:
        # Example label: 43.20260227.1
        # We only need the suffix part (20260227.1) to build candidate tags.
        version_suffix = plain_match.group("stamp")
        # ublue images commonly publish a tag equal to this label verbatim.
        append_candidate(version_label)
        append_candidate(f"{source_tag}-{version_suffix}" if source_tag else "")
        append_candidate(f"latest-{version_suffix}")
        append_candidate(f"{fedora_version}-{version_suffix}")
    else:
        raise CiToolError(
            "Failed to derive immutable base tag from "
            f"org.opencontainers.image.version={version_label}"
        )

    # Try each candidate tag and keep the first one that resolves to the same digest.
    # Digest match is the key safety check: tag text can move, digest does not.
    for candidate_tag in candidate_tags:
        candidate_digest = digest_lookup(candidate_tag)
        if candidate_digest == expected_digest:
            return candidate_tag, candidate_tags

    raise CiToolError(
        f"Failed to map digest {expected_digest} to an immutable tag. "
        f"Tried candidate tags: {' '.join(candidate_tags)}"
    )


def kernel_exceeds_maximum(kernel_release: str, linux_maximum: str) -> bool:
    """
    True when a kernel release's major.minor is newer than an OpenZFS `Linux-Maximum`.

    Either value failing to parse raises: the answer decides which base image
    the run builds on, so it is never guessed.
    """
    kernel = kernel_major_minor(kernel_release)
    maximum = kernel_major_minor(linux_maximum)
    if kernel is None:
        raise CiToolError(f"Cannot read a kernel version from {kernel_release!r}")
    if maximum is None:
        raise CiToolError(f"Cannot read a kernel version from OpenZFS Linux-Maximum {linux_maximum!r}")
    return kernel > maximum


def dated_base_version_key(version: str) -> tuple[int, date, int] | None:
    """
    Return a sortable (fedora, day, respin) key for `44.20261110.0`, or None.

    The same string is a Kinoite tag and the `org.opencontainers.image.version`
    label every image built on that base inherits.
    """
    match = DATED_BASE_TAG_RE.match(version)
    if not match:
        return None
    try:
        day = datetime.strptime(match.group("day"), "%Y%m%d").date()
    except ValueError:
        return None
    return int(match.group("fedora")), day, int(match.group("respin"))


def dated_base_tags_newest_first(
    tags: list[str], *, fedora_version: str, today: date, lookback_days: int
) -> list[str]:
    """
    Return the plain dated base tags for one Fedora release, newest first.

    Only tags dated from `lookback_days` before `today` up to `today` are kept, so a hold can
    never reach for an arbitrarily old base, and a tag dated in the future, which no real daily
    build can have, never outranks a real one.
    """
    earliest = today - timedelta(days=lookback_days)
    dated: list[tuple[tuple[int, date, int], str]] = []
    for tag in tags:
        key = dated_base_version_key(tag)
        if key is None or str(key[0]) != fedora_version or not earliest <= key[1] <= today:
            continue
        dated.append((key, tag))
    return [tag for _, tag in sorted(dated, reverse=True)]


def _utc_today() -> date:
    """Today's date in UTC, the calendar the dated base tags are stamped in."""
    return datetime.now(UTC).date()


def list_base_image_tags(base_image_name: str) -> list[str]:
    """Return every tag in the upstream base image repository, read anonymously."""
    listing = run_json_cmd(
        ["skopeo", "list-tags", f"docker://{base_image_name}"], timeout=REGISTRY_METADATA_TIMEOUT
    )
    tags = listing.get("Tags")
    if not isinstance(tags, list):
        raise CiToolError(f"Missing tag list in skopeo list-tags output for {base_image_name}")
    return [str(tag) for tag in tags]


def held_base_repository(image_org: str) -> str:
    """Return this repository's held-base copy package, `ghcr.io/<owner>/<package>`."""
    return f"ghcr.io/{image_org}/{HELD_BASE_PACKAGE}"


def _held_copy_read_error(action: str, ref: str, exc: CiToolError) -> CiToolError:
    """
    Name a failed read of this repository's held base copy: what was being done, why it matters.

    The raw registry error alone ("denied", "unexpected EOF") does not say that the package is the
    held base copy, or that the held build has no other base to stand on once quay.io has deleted
    the upstream tag.
    """
    reason = (
        f"the job's token (REGISTRY_TOKEN) cannot read the {HELD_BASE_PACKAGE} package"
        if is_registry_permission_error(str(exc))
        else "the registry read failed"
    )
    return CiToolError(
        f"Could not {action} this repository's held base copy {ref}: {reason} ({exc}). "
        "There is no other base to build on: a held build stands on this copy because quay.io "
        "has deleted the upstream tag it replaces, and a lock-file replay of a run built on "
        "the copy has nothing else to read."
    )


def trusted_held_copy_digest(
    *, image_org: str, image_name: str, creds: str | None, key_path: str | None = None
) -> str:
    """
    Return the one digest a held-base copy may have, from this repository's signed `:latest`.

    The copy package is writable by any workflow run in this repository that declares
    `packages: write`, so what is in it is not evidence of anything. The only record this
    repository signs is its own promoted image. This reads `:latest`, pins it by digest, checks
    its cosign signature against the committed `cosign.pub` (the same check the akmods cache
    gets), and returns the digest of the base it was built on, from its
    `org.zfs-kinoite-complex.base-image` label. A copy is used as a base only at that digest.

    Raises `CiToolError`, naming the reason, when `:latest` is missing, unsigned or unverifiable,
    or records no base digest. Nothing here falls back to an unverified copy.
    """
    if not creds:
        raise HeldBaseCopiesUnreadable(
            f"The held base copy at {held_base_repository(image_org)} is trusted "
            "only through this repository's signed :latest image, which needs the job's token "
            "to read, but REGISTRY_ACTOR and REGISTRY_TOKEN are not both set for this step. A "
            "pull request from a fork cannot read it."
        )
    latest_ref = f"ghcr.io/{image_org}/{image_name}:latest"
    try:
        latest = skopeo_inspect_json_optional(f"docker://{latest_ref}", creds=creds)
    except CiToolError as exc:
        raise CiToolError(
            f"Cannot trust a held base copy: reading {latest_ref} failed ({exc})"
        ) from exc
    latest_digest = str((latest or {}).get("Digest") or "")
    if not latest_digest:
        raise CiToolError(
            f"Cannot trust a held base copy: {latest_ref} does not exist, so no signed image "
            "records which base a copy may be."
        )
    pinned_latest = f"ghcr.io/{image_org}/{image_name}@{latest_digest}"
    try:
        cosign_verify(
            pinned_latest, key_path=key_path or str(REPO_ROOT / "cosign.pub"), creds=creds
        )
    except FileNotFoundError as exc:
        raise CiToolError(
            f"Cannot trust a held base copy: cosign is not installed on this runner, so the "
            f"signature on {latest_ref} ({latest_digest}) could not be checked and the base it "
            "records is not trusted. Install cosign before input resolution."
        ) from exc
    except CiToolError as exc:
        raise CiToolError(
            f"Cannot trust a held base copy: the signature on {latest_ref} ({latest_digest}) "
            f"did not verify against cosign.pub, so the base it records is not trusted ({exc})"
        ) from exc
    recorded_base = str(((latest or {}).get("Labels") or {}).get(BASE_IMAGE_LABEL) or "")
    _, separator, base_digest = recorded_base.rpartition("@")
    if not separator or not re.fullmatch(r"sha256:[0-9a-f]{64}", base_digest):
        raise CiToolError(
            f"Cannot trust a held base copy: the signed {latest_ref} has no usable "
            f"{BASE_IMAGE_LABEL} label ({recorded_base!r}), so it records no base digest."
        )
    return base_digest


def _base_kernel_is_supported(inspect_json: dict, linux_maximum: str) -> bool:
    """True when a base image's `ostree.linux` label is readable and within `linux_maximum`."""
    kernel_label = str((inspect_json.get("Labels") or {}).get("ostree.linux") or "")
    if kernel_major_minor(kernel_label) is None:
        return False
    return not kernel_exceeds_maximum(kernel_label, linux_maximum)


def find_held_base(
    *,
    base_image_name: str,
    copy_repository: str,
    fedora_version: str,
    linux_maximum: str,
    today: date,
    list_tags: Callable[[str], list[str]] = list_base_image_tags,
    trusted_copy_digest: Callable[[], str],
    inspect: Callable[[str], dict] = skopeo_inspect_json,
    inspect_copy: Callable[[str], dict],
) -> tuple[str, str, str]:
    """
    Return `(repository, tag, trusted_digest)` of the newest base whose kernel OpenZFS supports.

    Upstream first: candidates are one Fedora release's dated tags no older than
    `KERNEL_HOLD_MAX_DAYS` by their own date and none dated after `today`, and the newest
    supported one wins while one remains. Its `trusted_digest` is "" because the caller pins it
    from the quay.io tag as before.

    Only when no upstream tag qualifies is this repository's copy package consulted, and then
    never by listing it, because anything that can write the package can plant a tag in it.
    `trusted_copy_digest()` returns the one digest a copy may have, taken from this repository's
    signed `:latest` (see `trusted_held_copy_digest`). The copy at that digest is looked up by
    digest, and it qualifies only if its own version label is a dated base of this Fedora release
    inside the window and its kernel is supported. If `:latest` cannot be verified, the copy is
    missing, or it does not qualify, the run fails naming that reason; nothing falls back to a
    newer-looking tag.

    The caller still pins the base by digest and reads the real kernel from `/lib/modules` before
    building on it.
    """
    window = {
        "fedora_version": fedora_version,
        "today": today,
        "lookback_days": KERNEL_HOLD_MAX_DAYS,
    }
    for tag in dated_base_tags_newest_first(list_tags(base_image_name), **window):
        if _base_kernel_is_supported(inspect(f"docker://{base_image_name}:{tag}"), linux_maximum):
            return base_image_name, tag, ""

    trusted_digest = trusted_copy_digest()
    copy_ref = f"docker://{copy_repository}@{trusted_digest}"
    try:
        copy_inspect = inspect_copy(copy_ref)
    except CiToolError as exc:
        message = str(exc)
        if is_registry_permission_error(message):
            raise HeldBaseCopiesUnreadable(
                f"{copy_repository} could not be read with the job's token (REGISTRY_TOKEN): "
                f"the package may not exist yet, or the token may not be allowed to read it "
                f"({message.strip()})"
            ) from exc
        if is_missing_image_error(message):
            raise CiToolError(
                f"No Fedora {fedora_version} base image from the last {KERNEL_HOLD_MAX_DAYS} days "
                f"in {base_image_name} has a kernel OpenZFS supports (Linux-Maximum "
                f"{linux_maximum}), and the base the signed :latest was built on "
                f"({trusted_digest}) has no copy in {copy_repository}. A copy made by a build "
                "that never became :latest is not trusted, so there is no base to hold the "
                "build on."
            ) from exc
        raise
    version = str((copy_inspect.get("Labels") or {}).get(BASE_VERSION_LABEL) or "")
    key = dated_base_version_key(version)
    in_window = (
        key is not None
        and str(key[0]) == fedora_version
        and today - timedelta(days=KERNEL_HOLD_MAX_DAYS) <= key[1] <= today
    )
    if not in_window or not _base_kernel_is_supported(copy_inspect, linux_maximum):
        raise CiToolError(
            f"No Fedora {fedora_version} base image from the last {KERNEL_HOLD_MAX_DAYS} days, in "
            f"{base_image_name} or in this repository's copy at {copy_ref}, has a kernel "
            f"OpenZFS supports (Linux-Maximum {linux_maximum}): the copy the signed :latest was "
            f"built on is version {version!r}, which is outside the hold window, another Fedora "
            "release, or on an unsupported kernel, so there is no base to hold the build on."
        )
    return copy_repository, version, trusted_digest


def latest_zfs_version_label() -> str:
    """
    Return the `zfs-version` label of this repository's `:latest`, or "".

    "" means there is no `:latest` yet, or it carries no label. The read uses the
    job's token when `REGISTRY_ACTOR` and `REGISTRY_TOKEN` are both set and is
    anonymous otherwise, so a step without credentials still learns the floor
    instead of quietly dropping to the configured line. Any other registry
    failure raises, a refused token included: an unknown floor must not be read
    as "no floor". A caller that cannot read `:latest` fails; it does not fall
    back to the configured line.
    """
    image_org = normalize_owner(require_env("GITHUB_REPOSITORY_OWNER"))
    latest_ref = f"docker://ghcr.io/{image_org}/{require_env_or_default('IMAGE_NAME')}:latest"
    latest = skopeo_inspect_json_optional(latest_ref, creds=registry_creds_from_env())
    return str(((latest or {}).get("Labels") or {}).get(ZFS_VERSION_LABEL) or "")


def _load_lock_file(lock_file_path: str) -> dict:
    # Lock file is a plain JSON object saved from a previous run.
    lock_path = Path(lock_file_path)
    if not lock_path.exists():
        raise CiToolError(f"Replay lock file not found: {lock_file_path}")
    with lock_path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def detect_base_image_kernel_releases(image_ref: str, *, creds: str | None = None) -> list[str]:
    """
    Inspect the base image filesystem and return every installed kernel release.

    We intentionally inspect `/lib/modules` from a real container view instead
    of trusting a single metadata label, because installonly kernel packages
    can leave more than one kernel in the final merged root filesystem.

    The image is pulled explicitly first. `podman run` would pull it implicitly,
    but that implicit pull was the only registry transfer in this repository
    with nothing retrying it: `skopeo copy` passes `--retry-times`, and `podman
    pull` takes `--retry`, while `podman run` exposes no such flag. This is the
    first registry read of the build, so one truncated blob from quay.io's CDN
    ended the whole run before a single akmod was compiled, with the resolve
    step reporting `unexpected EOF` (run 34266369977). Both belts are worn: the
    `--retry` podman applies inside one invocation, and `run_cmd_with_retries`
    around the invocation itself. Each wrapper attempt gets one-third of the
    transfer timeout, so exhausting all three still leaves the 90-minute job
    time to report the failure instead of being killed during the last pull.
    """
    # `creds` is given only when the base is this repository's copy; the auth file
    # carries it for that one registry and never appears in the command line.
    with registry_auth_dir(creds, image_ref) as auth_dir:
        pull_command = ["podman", "pull", "--retry", str(REGISTRY_RETRY_ATTEMPTS)]
        if auth_dir:
            pull_command.extend(["--authfile", registry_auth_file(auth_dir)])
        pull_command.append(image_ref)
        try:
            run_cmd_with_retries(
                pull_command,
                capture_output=False,
                timeout=REGISTRY_TRANSFER_TIMEOUT / REGISTRY_RETRY_ATTEMPTS,
            )
        except CiToolError as exc:
            if not creds:
                raise
            raise _held_copy_read_error("pull", image_ref, exc) from exc
    # Now a local image; `podman run` transfers nothing and keeps its unbounded
    # runtime, which is a `find` over /lib/modules.
    output = run_cmd(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "/bin/sh",
            image_ref,
            "-lc",
            "find /lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'",
        ]
    )
    detected_kernel_releases = sort_kernel_releases(output.splitlines())
    if not detected_kernel_releases:
        raise CiToolError(f"No installed kernel directories found in {image_ref}")
    return detected_kernel_releases


def write_resolved_build_outputs(inputs: ResolvedBuildInputs) -> None:
    """
    Export resolved build values to GitHub step outputs.

    Keeping this in one helper ensures every workflow path writes the same
    output names, which keeps downstream jobs honest across main, branch, and
    PR validation.
    """

    write_github_outputs(
        {
            "version": inputs.version,
            "kernel_release": inputs.kernel_release,
            "detected_kernel_releases": " ".join(inputs.detected_kernel_releases),
            "base_image_ref": inputs.base_image_ref,
            "base_image_name": inputs.base_image_name,
            "base_image_tag": inputs.base_image_tag,
            "base_image_pinned": inputs.base_image_pinned,
            "base_image_digest": inputs.base_image_digest,
            "build_container_ref": inputs.build_container_ref,
            "build_container_pinned": inputs.build_container_pinned,
            "build_container_digest": inputs.build_container_digest,
            "brew_image_ref": inputs.brew_image_ref,
            "brew_image_pinned": inputs.brew_image_pinned,
            "brew_image_digest": inputs.brew_image_digest,
            "zfs_minor_version": inputs.zfs_minor_version,
            "zfs_version": inputs.zfs_version,
            "akmods_upstream_ref": inputs.akmods_upstream_ref,
            "use_input_lock": "true" if inputs.use_input_lock else "false",
            "lock_file_path": inputs.lock_file_path,
            "kernel_held_from": inputs.kernel_held_from,
            "latest_zfs_minor_version": inputs.latest_zfs_minor_version,
            "zfs_version_locked": "true" if inputs.zfs_version_locked else "false",
        }
    )


def _resolve_default_akmods_ref() -> str:
    """
    Pick the akmods source commit using a cascade that prefers explicit overrides.

    Order:
    1. `DEFAULT_AKMODS_REF` env (process-level override)
    2. `AKMODS_UPSTREAM_REF` env (explicit pin from caller)
    3. `AKMODS_UPSTREAM_REF` in `ci/defaults.json` (non-empty → explicit pin)
    4. `AKMODS_UPSTREAM_TRACK` (env or defaults) resolved via `git ls-remote` against `AKMODS_UPSTREAM_REPO`

    The point of (4) is self-healing: when no explicit pin is set, the build floats
    to whatever commit the tracking ref currently points at, so a red build caused
    by a transient upstream mismatch clears itself once upstream catches up.
    """
    defaults = load_repo_defaults()
    repo_url = optional_env("AKMODS_UPSTREAM_REPO") or defaults.get("AKMODS_UPSTREAM_REPO", "").strip()
    explicit = optional_env("DEFAULT_AKMODS_REF") or optional_env("AKMODS_UPSTREAM_REF")
    if explicit:
        return _resolve_akmods_ref_value(explicit, repo_url)

    pinned = defaults.get("AKMODS_UPSTREAM_REF", "").strip()
    if pinned:
        return _resolve_akmods_ref_value(pinned, repo_url)

    track = optional_env("AKMODS_UPSTREAM_TRACK") or defaults.get("AKMODS_UPSTREAM_TRACK", "").strip()
    if not track:
        raise CiToolError(
            "No akmods source commit is configured. Set AKMODS_UPSTREAM_REF (env or "
            "ci/defaults.json) or AKMODS_UPSTREAM_TRACK for floating resolution."
        )

    if not repo_url:
        raise CiToolError("AKMODS_UPSTREAM_REPO is required to resolve AKMODS_UPSTREAM_TRACK")

    return git_ls_remote_resolve(repo_url, track)


def resolve_configured_inputs() -> ConfiguredBuildInputs:
    """Resolve top-level workflow inputs before any registry lookups happen."""

    use_input_lock = optional_env("USE_INPUT_LOCK", "false").lower() == "true"
    lock_file_path = require_env("LOCK_FILE")
    build_container_ref = require_env("BUILD_CONTAINER_REF")
    default_akmods_ref = _resolve_default_akmods_ref()

    if use_input_lock:
        lock_data = _load_lock_file(lock_file_path)
        base_image_ref = str(lock_data.get("base_image") or "")
        lock_build_container_ref = str(lock_data.get("build_container") or "")
        # Optional in the lock file: empty falls back to the checked-in default,
        # like zfs_version. A replay that wants to reproduce the original brew
        # payload must set this to the pinned ref from the run's build-inputs
        # artifact.
        brew_image_ref = str(lock_data.get("brew_image") or "")
        zfs_minor_version = str(lock_data.get("zfs_minor_version") or "")
        locked_zfs_version = str(lock_data.get("zfs_version") or "")
        akmods_upstream_ref = str(lock_data.get("akmods_upstream_ref") or "")

        if not base_image_ref:
            raise CiToolError("Lock file missing required field: base_image")
        if "REPLACE_ME" in base_image_ref:
            raise CiToolError("Lock file base_image still contains placeholder value")
        if lock_build_container_ref and "REPLACE_ME" in lock_build_container_ref:
            raise CiToolError("Lock file build_container still contains placeholder value")
        if brew_image_ref and "REPLACE_ME" in brew_image_ref:
            raise CiToolError("Lock file brew_image still contains placeholder value")
        if lock_build_container_ref and build_container_ref != lock_build_container_ref:
            raise CiToolError(
                "Replay mismatch: build container "
                f"({build_container_ref}) does not match lock file "
                f"({lock_build_container_ref}). The build container is no longer "
                "settable per run -- the workflow_dispatch override was removed "
                "because it selected the image for a privileged job. To replay "
                "this lock file, set DEFAULT_BUILD_CONTAINER_IMAGE in "
                f"ci/defaults.json to {lock_build_container_ref} (and the matching "
                "literal in each workflow's `container:` block) via a reviewed pull "
                "request, or update the lock file to the current build container."
            )

        if not brew_image_ref:
            brew_image_ref = require_env_or_default("DEFAULT_BREW_IMAGE")
        if not zfs_minor_version:
            zfs_minor_version = require_env_or_default("DEFAULT_ZFS_MINOR_VERSION")
        if not akmods_upstream_ref:
            akmods_upstream_ref = default_akmods_ref
    else:
        base_image_ref = require_env_or_default("DEFAULT_BASE_IMAGE")
        brew_image_ref = require_env_or_default("DEFAULT_BREW_IMAGE")
        zfs_minor_version = require_env_or_default("DEFAULT_ZFS_MINOR_VERSION")
        locked_zfs_version = ""
        akmods_upstream_ref = default_akmods_ref

    return ConfiguredBuildInputs(
        use_input_lock=use_input_lock,
        lock_file_path=lock_file_path,
        build_container_ref=build_container_ref,
        base_image_ref=base_image_ref,
        brew_image_ref=brew_image_ref,
        zfs_minor_version=zfs_minor_version,
        locked_zfs_version=locked_zfs_version,
        akmods_upstream_ref=akmods_upstream_ref,
    )


def resolve_build_inputs() -> BuildInputResolution:
    """
    Resolve one complete set of build inputs from env and registry state.

    This is the core logic behind the main workflow and the non-main validation
    workflows. Sharing it here means every path pins the same base image, build
    container, Fedora version, and supported primary kernel.
    """

    configured = resolve_configured_inputs()
    use_input_lock = configured.use_input_lock
    lock_file_path = configured.lock_file_path
    build_container_ref = configured.build_container_ref
    base_image_ref = configured.base_image_ref
    zfs_minor_version = configured.zfs_minor_version
    akmods_upstream_ref = configured.akmods_upstream_ref

    # A base that is this repository's copy, such as a lock-file replay of a run that
    # was built on it, can only be read with the job's token. Every other base is read
    # anonymously.
    kernel_held_from = ""
    copy_repository = ""
    copy_creds: str | None = None
    owner = optional_env("GITHUB_REPOSITORY_OWNER")
    copy_package = held_base_repository(normalize_owner(owner)) if owner else ""
    if copy_package and (
        base_image_ref == copy_package
        or base_image_ref.startswith((f"{copy_package}:", f"{copy_package}@"))
    ):
        if not base_image_ref.startswith(f"{copy_package}@sha256:"):
            raise CiToolError(
                f"The base {base_image_ref} names this repository's held-base copy without a "
                "digest. Any workflow run in this repository can write or move a tag in that "
                "package, so a replay must pin the copy by its digest (@sha256:...)."
            )
        copy_creds = registry_creds_from_env()
        if not copy_creds:
            raise HeldBaseCopiesUnreadable(
                f"The base {base_image_ref} is this repository's held-base copy, "
                "which is read with the job's token, but REGISTRY_ACTOR and REGISTRY_TOKEN "
                "are not both set for this step."
            )

    def copy_read_options() -> dict[str, str]:
        """The token option for a read of the copy; nothing for any upstream read."""
        return {"creds": copy_creds} if copy_creds else {}

    # Read base image metadata from registry.
    # Labels carry kernel information and stream version information.
    base_inspect_json = skopeo_inspect_json(f"docker://{base_image_ref}", **copy_read_options())
    base_image_name = str(base_inspect_json.get("Name") or "")
    base_image_digest = str(base_inspect_json.get("Digest") or "")
    labels = base_inspect_json.get("Labels") or {}
    label_kernel_release = str(labels.get("ostree.linux") or "")
    base_image_version_label = str(labels.get(BASE_VERSION_LABEL) or "")

    if not base_image_name or not base_image_digest:
        raise CiToolError(f"Failed to resolve base image digest for {base_image_ref}")
    if not label_kernel_release:
        raise CiToolError(f"Failed to read ostree.linux label from {base_image_ref}")

    # Which OpenZFS release to build. A lock file replay must reuse the exact
    # patch version the locked run built, and never moves to another line.
    # Re-resolving it live would make replay non-reproducible: the cache check
    # requires an exact match, so a replay of an older run would reject the
    # cache, rebuild, and ship a newer ZFS than the run being reproduced.
    # Every other run selects against the newest base's kernel (read above,
    # before any hold), with `:latest`'s line as the floor; see
    # `select_zfs_version`.
    latest_zfs_version = latest_zfs_version_label()
    #
    # A replay whose lock names no version selects one exactly as a fresh run
    # does, against the replayed base's kernel and with `:latest`'s line as the
    # floor. Re-resolving on the lock's own line, with no floor, would build a
    # whole image from an older line than `:latest` runs, which promotion then
    # refuses. There is no Kinoite reason to differ: the selection reads only the
    # base's kernel label, never the base's contents.
    if configured.locked_zfs_version:
        zfs_version = configured.locked_zfs_version
    else:
        selection = select_zfs_version(
            configured_line=zfs_minor_version,
            latest_zfs_version=latest_zfs_version,
            kernel_release=label_kernel_release,
        )
        zfs_version = selection.version
        if selection.moved:
            print(
                f"OpenZFS {selection.floor_line} does not support the newest base's kernel "
                f"{label_kernel_release}; building OpenZFS {zfs_version} from the newer "
                f"{selection.line} line instead."
            )
    # The outputs and the manifest name the line actually built, not the configured one.
    zfs_minor_version = zfs_line_of(zfs_version) or zfs_minor_version

    # Hold the base on the newest image whose kernel this OpenZFS release
    # supports, instead of building on one it cannot (the ZFS build would fail
    # there anyway). A lock-file replay is never held: it must rebuild exactly
    # the base it names. The held base may come from this repository's own
    # copy package; `base_image_name` then names that package, so
    # everything below pins, pulls and tags the copy, and reads it with the
    # job's token (`copy_creds`). Upstream reads stay anonymous.
    linux_maximum = "" if use_input_lock else resolve_linux_maximum(zfs_version)
    if not use_input_lock and kernel_exceeds_maximum(label_kernel_release, linux_maximum):
        kernel_held_from = label_kernel_release
        image_org = normalize_owner(require_env("GITHUB_REPOSITORY_OWNER"))
        copy_repository = held_base_repository(image_org)
        held_creds = registry_creds_from_env()
        held_repository, held_tag, trusted_digest = find_held_base(
            base_image_name=base_image_name,
            copy_repository=copy_repository,
            fedora_version=extract_fedora_version(label_kernel_release),
            linux_maximum=linux_maximum,
            today=_utc_today(),
            list_tags=list_base_image_tags,
            trusted_copy_digest=lambda: trusted_held_copy_digest(
                image_org=image_org,
                image_name=require_env_or_default("IMAGE_NAME"),
                creds=held_creds,
            ),
            inspect=skopeo_inspect_json,
            inspect_copy=lambda ref: skopeo_inspect_json(ref, creds=held_creds),
        )
        if held_repository == copy_repository:
            copy_creds = held_creds
        base_image_name = held_repository
        held_ref = f"docker://{base_image_name}:{held_tag}"
        try:
            held_inspect_json = skopeo_inspect_json(held_ref, **copy_read_options())
        except CiToolError as exc:
            if not copy_creds:
                raise
            raise _held_copy_read_error("read", held_ref, exc) from exc
        base_image_digest = str(held_inspect_json.get("Digest") or "")
        if trusted_digest and base_image_digest != trusted_digest:
            raise CiToolError(
                f"The held base copy tag {base_image_name}:{held_tag} resolves to "
                f"{base_image_digest or 'no digest'}, not {trusted_digest}, the base the signed "
                ":latest was built on. Refusing to build on it."
            )
        held_labels = held_inspect_json.get("Labels") or {}
        label_kernel_release = str(held_labels.get("ostree.linux") or "")
        base_image_version_label = str(held_labels.get(BASE_VERSION_LABEL) or "")
        if not base_image_digest:
            raise CiToolError(f"Failed to resolve base image digest for {base_image_name}:{held_tag}")

    base_image_pinned = f"{base_image_name}@{base_image_digest}"
    detected_kernel_releases = detect_base_image_kernel_releases(base_image_pinned, **copy_read_options())
    kernel_release = detected_kernel_releases[-1]
    fedora_version = extract_fedora_version(kernel_release)
    source_tag = extract_source_tag(base_image_ref)

    # Helper function:
    # input tag -> lookup digest in registry.
    # Return empty string when an upstream lookup fails so tag selection can
    # continue. A copy is tagged with its version label exactly, the first
    # candidate, so an error reading the copy is the answer rather than a
    # miss: report it, instead of the vague "Failed to map digest" it would
    # otherwise end in.
    def lookup_digest(candidate_tag: str) -> str:
        candidate_ref = f"docker://{base_image_name}:{candidate_tag}"
        try:
            return skopeo_inspect_digest(candidate_ref, **copy_read_options())
        except CiToolError as exc:
            if not copy_creds:
                return ""
            reason = (
                f"the job's token (REGISTRY_TOKEN) cannot read the {HELD_BASE_PACKAGE} package"
                if is_registry_permission_error(str(exc))
                else "the registry read failed"
            )
            raise CiToolError(
                f"Could not read this repository's held base copy {candidate_ref}: {reason} ({exc})"
            ) from exc

    base_image_tag, candidate_tags = choose_base_image_tag(
        source_tag=source_tag,
        version_label=base_image_version_label,
        fedora_version=fedora_version,
        expected_digest=base_image_digest,
        digest_lookup=lookup_digest,
    )

    build_container_inspect = skopeo_inspect_json(f"docker://{build_container_ref}")
    build_container_name = str(build_container_inspect.get("Name") or "")
    build_container_digest = str(build_container_inspect.get("Digest") or "")

    if not build_container_name or not build_container_digest:
        raise CiToolError(f"Failed to resolve build container digest for {build_container_ref}")

    build_container_pinned = f"{build_container_name}@{build_container_digest}"

    # The brew payload is copied wholesale into the final image's root and its
    # services are enabled at build time, so it is a real supply-chain input.
    # Pin it to a digest here like the base image, so the build consumes an
    # exact payload and the run records which one.
    brew_image_ref = configured.brew_image_ref
    brew_inspect = skopeo_inspect_json(f"docker://{brew_image_ref}")
    brew_image_name = str(brew_inspect.get("Name") or "")
    brew_image_digest = str(brew_inspect.get("Digest") or "")

    if not brew_image_name or not brew_image_digest:
        raise CiToolError(f"Failed to resolve brew image digest for {brew_image_ref}")

    brew_image_pinned = f"{brew_image_name}@{brew_image_digest}"

    return BuildInputResolution(
        inputs=ResolvedBuildInputs(
            version=fedora_version,
            kernel_release=kernel_release,
            detected_kernel_releases=tuple(detected_kernel_releases),
            base_image_ref=base_image_ref,
            base_image_name=base_image_name,
            base_image_tag=base_image_tag,
            base_image_pinned=base_image_pinned,
            base_image_digest=base_image_digest,
            build_container_ref=build_container_ref,
            build_container_pinned=build_container_pinned,
            build_container_digest=build_container_digest,
            brew_image_ref=brew_image_ref,
            brew_image_pinned=brew_image_pinned,
            brew_image_digest=brew_image_digest,
            zfs_minor_version=zfs_minor_version,
            zfs_version=zfs_version,
            akmods_upstream_ref=akmods_upstream_ref,
            use_input_lock=use_input_lock,
            lock_file_path=lock_file_path,
            kernel_held_from=kernel_held_from,
            latest_zfs_minor_version=zfs_line_of(latest_zfs_version),
            zfs_version_locked=bool(configured.locked_zfs_version),
        ),
        label_kernel_release=label_kernel_release,
        candidate_tags=tuple(candidate_tags),
    )


def main() -> None:
    resolution = resolve_build_inputs()
    inputs = resolution.inputs

    # Export resolved values for downstream workflow steps.
    write_resolved_build_outputs(inputs)

    print(f"Resolved base image: {inputs.base_image_pinned}")
    print(f"Resolved base image tag: {inputs.base_image_name}:{inputs.base_image_tag}")
    print(f"Resolved build container: {inputs.build_container_pinned}")
    print(f"Resolved brew image: {inputs.brew_image_pinned}")
    if resolution.label_kernel_release != inputs.kernel_release:
        print(
            "Base image label/kernel directory mismatch: "
            f"label={resolution.label_kernel_release} newest_dir={inputs.kernel_release}"
        )
    print(f"Supported primary kernel release: {inputs.kernel_release}")
    print(
        "Detected kernel releases in base image: "
        f"{' '.join(inputs.detected_kernel_releases)}"
    )
    print(f"Fedora version: {inputs.version}")
    print(f"ZFS minor version: {inputs.zfs_minor_version}")
    print(
        "OpenZFS line of :latest before this build: "
        f"{inputs.latest_zfs_minor_version or 'unknown'}"
    )
    print(f"Resolved ZFS version: {inputs.zfs_version}")
    if inputs.kernel_held_from:
        print(
            f"Kernel held: the newest base image has kernel {inputs.kernel_held_from}, which "
            f"OpenZFS {inputs.zfs_version} does not support yet; building on "
            f"{inputs.base_image_name}:{inputs.base_image_tag} ({inputs.kernel_release}) instead."
        )

    # Helpful for debugging: shows exactly which tags were considered.
    if resolution.candidate_tags:
        print(f"Base-tag candidates checked: {' '.join(resolution.candidate_tags)}")


if __name__ == "__main__":
    main()
