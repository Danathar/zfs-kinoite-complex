"""
Script: tests/test_write_build_inputs_manifest.py
What: Tests for the build-inputs manifest writer.
Doing: Writes a manifest into a temporary artifact directory and validates its schema.
Why: The manifest is the audit trail for replaying and investigating CI runs.
Goal: Keep the recorded input fields stable as the workflows evolve.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ci_tools.write_build_inputs_manifest as script


def _env() -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY": "Danathar/zfs-kinoite-complex",
        "GITHUB_WORKFLOW": "Build And Promote Main Image",
        "GITHUB_RUN_ID": "123456",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_RUN_NUMBER": "99",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": "deadbeefcafefeed1234567890abcdef12345678",
        "GITHUB_ACTOR": "dbaggett",
        "USE_INPUT_LOCK": "false",
        "LOCK_FILE_PATH": "ci/inputs.lock.json",
        "FEDORA_VERSION": "43",
        "KERNEL_RELEASE": "6.18.16-200.fc43.x86_64",
        "DETECTED_KERNEL_RELEASES": "6.18.13-200.fc43.x86_64 6.18.16-200.fc43.x86_64",
        "BASE_IMAGE_REF": "quay.io/fedora-ostree-desktops/kinoite:44",
        "BASE_IMAGE_NAME": "quay.io/fedora-ostree-desktops/kinoite",
        "BASE_IMAGE_TAG": "45",
        "BASE_IMAGE_PINNED": "quay.io/fedora-ostree-desktops/kinoite@sha256:base",
        "BASE_IMAGE_DIGEST": "sha256:base",
        "BUILD_CONTAINER_REF": "ghcr.io/ublue-os/devcontainer:latest",
        "BUILD_CONTAINER_PINNED": "ghcr.io/ublue-os/devcontainer@sha256:build",
        "BUILD_CONTAINER_DIGEST": "sha256:build",
        "BREW_IMAGE_REF": "ghcr.io/ublue-os/brew@sha256:brew",
        "BREW_IMAGE_PINNED": "ghcr.io/ublue-os/brew@sha256:brew",
        "BREW_IMAGE_DIGEST": "sha256:brew",
        "ZFS_MINOR_VERSION": "2.4",
        "ZFS_VERSION": "2.4.3",
        "AKMODS_UPSTREAM_REF": "abcdef1234567890abcdef1234567890abcdef12",
    }


class WriteBuildInputsManifestTests(unittest.TestCase):
    def test_writes_manifest_with_expected_schema_and_resolved_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact_dir = Path(temp_dir) / "artifacts"
            artifact_path = artifact_dir / "build-inputs.json"

            with (
                patch.object(script, "ARTIFACT_DIR", artifact_dir),
                patch.object(script, "ARTIFACT_PATH", artifact_path),
                patch.dict(os.environ, _env(), clear=True),
            ):
                script.main()

            document = json.loads(artifact_path.read_text(encoding="utf-8"))

        self.assertEqual(document["schema_version"], 1)
        self.assertTrue(document["generated_at"].endswith("Z"))
        self.assertEqual(document["repository"], "Danathar/zfs-kinoite-complex")
        self.assertEqual(document["workflow"], "Build And Promote Main Image")
        self.assertEqual(
            document["run"],
            {
                "id": 123456,
                "attempt": 2,
                "number": 99,
                "ref": "refs/heads/main",
                "sha": "deadbeefcafefeed1234567890abcdef12345678",
                "actor": "dbaggett",
            },
        )
        self.assertEqual(
            set(document["inputs"].keys()),
            {
                "use_input_lock",
                "lock_file_path",
                "fedora_version",
                "kernel_release",
                "detected_kernel_releases",
                "base_image_ref",
                "base_image_name",
                "base_image_tag",
                "base_image_pinned",
                "base_image_digest",
                "build_container_ref",
                "build_container_pinned",
                "build_container_digest",
                "brew_image_ref",
                "brew_image_pinned",
                "brew_image_digest",
                "zfs_minor_version",
                "zfs_version",
                "akmods_upstream_ref",
                "kernel_held_from",
                "latest_zfs_minor_version",
                "zfs_version_locked",
            },
        )
        self.assertFalse(document["inputs"]["use_input_lock"])
        self.assertEqual(
            document["inputs"]["detected_kernel_releases"],
            ["6.18.13-200.fc43.x86_64", "6.18.16-200.fc43.x86_64"],
        )
        self.assertEqual(document["inputs"]["base_image_digest"], "sha256:base")
        self.assertEqual(
            document["inputs"]["brew_image_pinned"], "ghcr.io/ublue-os/brew@sha256:brew"
        )
        self.assertEqual(document["inputs"]["zfs_minor_version"], "2.4")
        self.assertEqual(document["inputs"]["zfs_version"], "2.4.3")
        self.assertEqual(
            document["inputs"]["akmods_upstream_ref"],
            "abcdef1234567890abcdef1234567890abcdef12",
        )
        # Unset unless the run held the base; an absent variable is not an error.
        self.assertEqual(document["inputs"]["kernel_held_from"], "")
        self.assertEqual(document["inputs"]["latest_zfs_minor_version"], "")
        self.assertIs(document["inputs"]["zfs_version_locked"], False)

    def test_zfs_version_locked_is_true_only_for_a_lock_that_pinned_a_version(self) -> None:
        for value, expected in (("true", True), ("false", False), ("", False)):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as temp_dir:
                    artifact_dir = Path(temp_dir) / "artifacts"
                    artifact_path = artifact_dir / "build-inputs.json"
                    with (
                        patch.object(script, "ARTIFACT_DIR", artifact_dir),
                        patch.object(script, "ARTIFACT_PATH", artifact_path),
                        patch.dict(os.environ, _env() | {"ZFS_VERSION_LOCKED": value}, clear=True),
                        patch("builtins.print"),
                    ):
                        script.main()
                    document = json.loads(artifact_path.read_text(encoding="utf-8"))
                self.assertIs(document["inputs"]["zfs_version_locked"], expected)

    def test_records_the_kernel_a_held_run_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact_dir = Path(temp_dir) / "artifacts"
            artifact_path = artifact_dir / "build-inputs.json"

            with (
                patch.object(script, "ARTIFACT_DIR", artifact_dir),
                patch.object(script, "ARTIFACT_PATH", artifact_path),
                patch.dict(
                    os.environ, _env() | {"KERNEL_HELD_FROM": "7.3.4-200.fc44.x86_64"}, clear=True
                ),
            ):
                script.main()

            document = json.loads(artifact_path.read_text(encoding="utf-8"))

        self.assertEqual(document["inputs"]["kernel_held_from"], "7.3.4-200.fc44.x86_64")

    def test_records_the_line_latest_ran_before_this_build(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            artifact_dir = Path(temp_dir) / "artifacts"
            artifact_path = artifact_dir / "build-inputs.json"

            with (
                patch.object(script, "ARTIFACT_DIR", artifact_dir),
                patch.object(script, "ARTIFACT_PATH", artifact_path),
                patch.dict(
                    os.environ,
                    _env() | {"ZFS_MINOR_VERSION": "2.5", "LATEST_ZFS_MINOR_VERSION": "2.4"},
                    clear=True,
                ),
            ):
                script.main()

            document = json.loads(artifact_path.read_text(encoding="utf-8"))

        self.assertEqual(document["inputs"]["zfs_minor_version"], "2.5")
        self.assertEqual(document["inputs"]["latest_zfs_minor_version"], "2.4")


if __name__ == "__main__":
    unittest.main()
