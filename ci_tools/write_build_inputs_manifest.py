"""
Script: ci_tools/write_build_inputs_manifest.py
What: Writes a JSON record of the exact inputs used for this run.
Doing: Collects workflow/run metadata and resolved image refs, then writes `artifacts/build-inputs.json`.
Why: Makes failed runs easier to investigate and rerun with the same inputs.
Goal: Save an exact input record for each run.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from ci_tools.common import optional_env, require_env

ARTIFACT_DIR = Path("artifacts")
ARTIFACT_PATH = ARTIFACT_DIR / "build-inputs.json"


def main() -> None:
    generated_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    document = {
        "schema_version": 1,
        "generated_at": generated_at,
        "repository": require_env("GITHUB_REPOSITORY"),
        "workflow": require_env("GITHUB_WORKFLOW"),
        "run": {
            "id": int(require_env("GITHUB_RUN_ID")),
            "attempt": int(require_env("GITHUB_RUN_ATTEMPT")),
            "number": int(require_env("GITHUB_RUN_NUMBER")),
            "ref": require_env("GITHUB_REF"),
            "sha": require_env("GITHUB_SHA"),
            "actor": require_env("GITHUB_ACTOR"),
        },
        "inputs": {
            "use_input_lock": require_env("USE_INPUT_LOCK").lower() == "true",
            "lock_file_path": require_env("LOCK_FILE_PATH"),
            "fedora_version": require_env("FEDORA_VERSION"),
            "kernel_release": require_env("KERNEL_RELEASE"),
            "detected_kernel_releases": require_env("DETECTED_KERNEL_RELEASES").split(),
            "base_image_ref": require_env("BASE_IMAGE_REF"),
            "base_image_name": require_env("BASE_IMAGE_NAME"),
            "base_image_tag": require_env("BASE_IMAGE_TAG"),
            "base_image_pinned": require_env("BASE_IMAGE_PINNED"),
            "base_image_digest": require_env("BASE_IMAGE_DIGEST"),
            "build_container_ref": require_env("BUILD_CONTAINER_REF"),
            "build_container_pinned": require_env("BUILD_CONTAINER_PINNED"),
            "build_container_digest": require_env("BUILD_CONTAINER_DIGEST"),
            "brew_image_ref": require_env("BREW_IMAGE_REF"),
            "brew_image_pinned": require_env("BREW_IMAGE_PINNED"),
            "brew_image_digest": require_env("BREW_IMAGE_DIGEST"),
            "zfs_minor_version": require_env("ZFS_MINOR_VERSION"),
            "zfs_version": require_env("ZFS_VERSION"),
            "akmods_upstream_ref": require_env("AKMODS_UPSTREAM_REF"),
            # Empty unless the run held the base image on an older kernel; the
            # triage workflow reads it to open or close the "Kernel held" issue.
            "kernel_held_from": optional_env("KERNEL_HELD_FROM"),
            # The OpenZFS line `:latest` ran before this build, or empty when it
            # could not be told. The triage workflow compares it with
            # zfs_minor_version to open the "OpenZFS moved" notice after a
            # promoted build moved to a newer line.
            "latest_zfs_minor_version": optional_env("LATEST_ZFS_MINOR_VERSION"),
            # True only when a lock file replay pinned the OpenZFS version. The
            # "OpenZFS moved" notice says the version came from the lock only
            # then; a replay whose lock names no version selected it live.
            "zfs_version_locked": optional_env("ZFS_VERSION_LOCKED") == "true",
        },
    }

    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    ARTIFACT_PATH.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    print(ARTIFACT_PATH.read_text(encoding="utf-8"), end="")


if __name__ == "__main__":
    main()
