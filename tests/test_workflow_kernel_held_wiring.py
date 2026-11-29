"""
Script: tests/test_workflow_kernel_held_wiring.py
What: Follows the held kernel from input resolution to the image label through the YAML that
carries it: the prepare-main-akmods action's output, the build-zfs-akmods job's output in
.github/workflows/build.yml, and the build-candidate-image job's `with:` into the
build-native-image action.
Doing: Parses the workflow and the two composite actions with PyYAML and asserts each hop names
the one before it.
Why: Promotion (ci_tools/promote_stable.py) and the scheduled gate (ci_tools/check_stable_signal.py)
learn that a candidate was held only from its org.zfs-kinoite-complex.kernel-held-from label.
Each hop above is one line of YAML, the action input defaults to "", and the unit tests of
either end feed their own values, so deleting any one of the three lines left the whole suite
green while every held image was labelled as not held: promotion then skips its refusal to move
`latest` back to an older base, and the gate rebuilds the same held base every day.
Goal: Make a broken hop fail on the pull request that breaks it.

PyYAML is not a pytest dependency; CI installs it by name (see .github/workflows/test.yml). The
import is guarded so the suite still runs under `python3 -m unittest discover -s tests` with
nothing installed, matching tests/test_action_build_native_image.py.
"""

from __future__ import annotations

import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
BUILD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build.yml"
PREPARE_ACTION = REPO_ROOT / ".github" / "actions" / "prepare-main-akmods" / "action.yml"
BUILD_ACTION = REPO_ROOT / ".github" / "actions" / "build-native-image" / "action.yml"

PREPARE_USES = "./.github/actions/prepare-main-akmods"
BUILD_USES = "./.github/actions/build-native-image"
LABEL = "org.zfs-kinoite-complex.kernel-held-from"


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def step_using(job: dict, uses: str) -> dict:
    steps = [step for step in job.get("steps", []) if step.get("uses") == uses]
    if len(steps) != 1:
        raise AssertionError(f"expected exactly one step using {uses}, found {len(steps)}")
    return steps[0]


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class KernelHeldWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = load(BUILD_WORKFLOW)["jobs"]

    def test_the_prepare_action_returns_what_input_resolution_wrote(self) -> None:
        action = load(PREPARE_ACTION)
        resolve = [step for step in action["runs"]["steps"] if step.get("id") == "resolve"]
        self.assertEqual(len(resolve), 1)
        self.assertEqual(
            action["outputs"]["kernel_held_from"]["value"],
            "${{ steps.resolve.outputs.kernel_held_from }}",
        )

    def test_the_akmods_job_exports_the_prepare_step_output(self) -> None:
        job = self.jobs["build-zfs-akmods"]
        prepare = step_using(job, PREPARE_USES)
        self.assertEqual(
            job["outputs"]["kernel_held_from"],
            f"${{{{ steps.{prepare['id']}.outputs.kernel_held_from }}}}",
        )

    def test_the_candidate_build_labels_the_image_with_the_akmods_job_output(self) -> None:
        job = self.jobs["build-candidate-image"]
        self.assertIn("build-zfs-akmods", job["needs"])
        build = step_using(job, BUILD_USES)
        self.assertEqual(
            build["with"]["kernel_held_from"],
            "${{ needs.build-zfs-akmods.outputs.kernel_held_from }}",
        )

    def test_the_build_action_turns_the_input_into_the_label_promotion_reads(self) -> None:
        # tests/test_action_build_native_image.py runs the step and checks the label value;
        # this pins that the label name is the one the readers look up.
        from ci_tools import check_stable_signal, promote_stable

        self.assertEqual(check_stable_signal.KERNEL_HELD_FROM_LABEL, LABEL)
        self.assertEqual(promote_stable.KERNEL_HELD_FROM_LABEL, LABEL)
        self.assertIn(f"{LABEL}=${{KERNEL_HELD_FROM}}", BUILD_ACTION.read_text(encoding="utf-8"))

    def test_the_copy_step_lives_in_the_prepare_action_right_after_resolution(self) -> None:
        # Right after resolve and before the akmods compile, so a failing copy fails fast
        # instead of after a full ZFS rebuild (scheduled runs force one).
        names = [step.get("name") for step in load(PREPARE_ACTION)["runs"]["steps"]]
        copy = names.index("Keep a copy of the held base image")
        self.assertEqual(names[copy - 1], "Resolve build inputs for this run")
        self.assertLess(copy, names.index("Build and publish shared self-hosted ZFS akmods image"))
        # And not a second time in the workflow, where it would run after the compile.
        for job in self.jobs.values():
            for step in job.get("steps", []):
                self.assertNotIn("copy-held-base", str(step.get("run", "")))

    def test_the_copy_step_is_handed_the_held_base_and_the_registry_login(self) -> None:
        steps = load(PREPARE_ACTION)["runs"]["steps"]
        copies = [step for step in steps if step.get("name") == "Keep a copy of the held base image"]
        self.assertEqual(len(copies), 1)
        outputs = "${{ steps.resolve.outputs."
        self.assertEqual(copies[0]["if"], "steps.resolve.outputs.kernel_held_from != ''")
        self.assertEqual(
            copies[0]["env"],
            {
                "KERNEL_HELD_FROM": f"{outputs}kernel_held_from }}}}",
                "BASE_IMAGE_NAME": f"{outputs}base_image_name }}}}",
                "BASE_IMAGE_DIGEST": f"{outputs}base_image_digest }}}}",
                "GATE_REASON": "${{ inputs.gate_reason }}",
                "GATE_COPY_REF": "${{ inputs.gate_copy_ref }}",
                "REGISTRY_ACTOR": "${{ inputs.registry_actor }}",
                "REGISTRY_TOKEN": "${{ inputs.registry_token }}",
            },
        )
        self.assertIn("python3 -m ci_tools.cli copy-held-base", copies[0]["run"])

    def test_the_main_job_hands_the_prepare_action_the_gates_reason(self) -> None:
        # The copy step compares the gate's `kernel-held-copy-missing` with what this job's
        # token can read; without the reason it cannot tell the two tokens disagree.
        with_ = step_using(self.jobs["build-zfs-akmods"], PREPARE_USES)["with"]
        self.assertEqual(with_["gate_reason"], "${{ needs.preflight.outputs.reason }}")
        self.assertIn("preflight", self.jobs["build-zfs-akmods"]["needs"])
        inputs = load(PREPARE_ACTION)["inputs"]
        self.assertEqual(inputs["gate_reason"]["default"], "")
        self.assertFalse(inputs["gate_reason"]["required"])

    def test_the_main_job_hands_the_prepare_action_the_copy_the_gate_checked(self) -> None:
        # The check compares this with the copy the run keeps; without it a copy of another
        # base would read as the gate's disagreement and fail every night.
        with_ = step_using(self.jobs["build-zfs-akmods"], PREPARE_USES)["with"]
        self.assertEqual(with_["gate_copy_ref"], "${{ needs.preflight.outputs.held_copy_ref }}")
        self.assertEqual(
            self.jobs["preflight"]["outputs"]["held_copy_ref"],
            "${{ steps.gate.outputs.held_copy_ref }}",
        )
        inputs = load(PREPARE_ACTION)["inputs"]
        self.assertEqual(inputs["gate_copy_ref"]["default"], "")
        self.assertFalse(inputs["gate_copy_ref"]["required"])

    def test_the_main_job_hands_the_prepare_action_the_package_write_token(self) -> None:
        job = self.jobs["build-zfs-akmods"]
        self.assertEqual(job["permissions"]["packages"], "write")
        with_ = step_using(job, PREPARE_USES)["with"]
        self.assertEqual(with_["registry_actor"], "${{ github.actor }}")
        self.assertEqual(with_["registry_token"], "${{ github.token }}")

    def test_resolution_reads_the_copy_with_the_same_login(self) -> None:
        steps = load(PREPARE_ACTION)["runs"]["steps"]
        resolve = next(step for step in steps if step.get("id") == "resolve")
        self.assertEqual(resolve["env"]["REGISTRY_ACTOR"], "${{ inputs.registry_actor }}")
        self.assertEqual(resolve["env"]["REGISTRY_TOKEN"], "${{ inputs.registry_token }}")

    def test_the_gate_reads_with_its_own_job_token(self) -> None:
        job = self.jobs["preflight"]
        self.assertEqual(job["permissions"]["packages"], "read")
        gate = next(step for step in job["steps"] if step.get("id") == "gate")
        self.assertEqual(gate["env"]["REGISTRY_ACTOR"], "${{ github.actor }}")
        self.assertEqual(gate["env"]["REGISTRY_TOKEN"], "${{ github.token }}")

    def test_both_image_builds_pass_a_token_for_the_copy_base(self) -> None:
        candidate = step_using(self.jobs["build-candidate-image"], BUILD_USES)["with"]
        self.assertEqual(candidate["registry_username"], "${{ github.actor }}")
        self.assertEqual(candidate["registry_password"], "${{ github.token }}")
        pr_workflow = load(REPO_ROOT / ".github" / "workflows" / "build-pr.yml")
        (pr_job,) = pr_workflow["jobs"].values()
        validation = step_using(pr_job, BUILD_USES)["with"]
        self.assertEqual(validation["registry_username"], "${{ github.actor }}")
        self.assertEqual(validation["registry_password"], "${{ github.token }}")
        self.assertEqual(pr_job["permissions"]["packages"], "read")
        prepare = next(step for step in pr_job["steps"] if step.get("id") == "prepare")
        self.assertEqual(prepare["env"]["REGISTRY_ACTOR"], "${{ github.actor }}")
        self.assertEqual(prepare["env"]["REGISTRY_TOKEN"], "${{ github.token }}")


if __name__ == "__main__":
    unittest.main()
