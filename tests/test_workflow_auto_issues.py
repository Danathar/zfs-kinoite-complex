"""
Script: tests/test_workflow_auto_issues.py
What: Tests .github/workflows/auto-issues.yml -- which workflows it watches, and what its one shell
body does with a finished run -- by extracting the body from the workflow and executing it against
a recording `gh` stub.
Doing: Parses the workflows with PyYAML. Joins the `workflow_run` list to every scheduled workflow's
`name:`. Runs the step under the shell GitHub uses for `shell: bash`, with `gh` replaced by a
script that records each call and its body and answers `gh issue list` from a fixture.
Why: A scheduled run that fails tells nobody; this workflow is what turns it into an issue. It can
stop doing that without any visible change: a watched workflow renamed, a new scheduled workflow
never added, a failed issue listing read as "no issue open", or a stranger's issue with the same
title taking the report.
Goal: Make each of those fail here, on the pull request that causes it, rather than as a silent
week of red scheduled runs.

This runs the workflow's own text. Copying the step into the test would assert that the copy works.

PyYAML is guarded for the reason tests/test_workflow_nightly_compliance.py gives.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

from tests.bash_launcher import BASH, run_bash

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
WORKFLOW_PATH = WORKFLOW_DIR / "auto-issues.yml"
STEP = "Track the scheduled run"

# Scheduled workflows this one deliberately does not watch, by `name:`, with the reason. A new
# scheduled workflow must land in `workflows:` or here, so the choice is made in a diff.
UNWATCHED = {
    "Build And Promote Main Image": (
        "akmods-failure-triage.yml files every failed scheduled build, akmods or not, because "
        "only it can tell a gate-skipped green run from a real one before closing; see the "
        "workflow header."
    ),
}

# The launcher puts `--norc --noprofile` in front of these.
GITHUB_BASH_ARGS = ["-eo", "pipefail"]

REPO = "Danathar/zfs-kinoite-complex"
TITLE = "Scheduled run failing: Nightly compliance"
BOT = {"login": "app/github-actions", "is_bot": True}
HUMAN = {"login": "someone", "is_bot": False}

GH_STUB = """#!/bin/bash
n=$(( $(cat "$GH_LOG/count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$GH_LOG/count"
printf '%s\\n' "$@" > "$GH_LOG/call-$n.argv"
case "$1 $2" in
  "issue list")
    if [ "${GH_LIST_RC:-0}" -ne 0 ]; then
      echo "gh: HTTP 502" >&2
      exit "$GH_LIST_RC"
    fi
    cat "$GH_LOG/open-issues.json"
    ;;
  "issue create"|"issue comment")
    cat > "$GH_LOG/call-$n.body"
    ;;
esac
"""


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML reads the bare key `on` as the boolean True.
    triggers = workflow.get("on", workflow.get(True))
    return triggers if isinstance(triggers, dict) else {}


@unittest.skipIf(yaml is None, "PyYAML is not installed")
class WatchedWorkflowsTests(unittest.TestCase):
    """The `workflow_run` list against the scheduled workflows that exist."""

    def setUp(self) -> None:
        self.watched = set(_triggers(_load(WORKFLOW_PATH))["workflow_run"]["workflows"])
        self.names = {}
        self.scheduled = set()
        for path in sorted([*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")]):
            workflow = _load(path)
            self.names[workflow["name"]] = path.name
            if "schedule" in _triggers(workflow):
                self.scheduled.add(workflow["name"])

    def test_every_watched_name_is_a_workflow(self) -> None:
        # workflow_run matches on `name:`; a renamed workflow silently stops being watched.
        self.assertEqual(sorted(self.watched - set(self.names)), [])

    def test_every_scheduled_workflow_is_watched_or_deliberately_unwatched(self) -> None:
        self.assertEqual(sorted(self.scheduled - self.watched - set(UNWATCHED)), [])

    def test_unwatched_entries_name_scheduled_workflows_that_are_not_watched(self) -> None:
        self.assertEqual(sorted(set(UNWATCHED) - self.scheduled), [])
        self.assertEqual(sorted(set(UNWATCHED) & self.watched), [])


@unittest.skipIf(yaml is None, "PyYAML is not installed")
@unittest.skipIf(BASH is None, "bash is not installed")
@unittest.skipIf(shutil.which("jq") is None, "jq is not installed")
class TrackStepTests(unittest.TestCase):
    """Executes the step's shell body against a recording `gh`."""

    def setUp(self) -> None:
        step = next(
            step
            for job in _load(WORKFLOW_PATH)["jobs"].values()
            for step in job["steps"]
            if step.get("name") == STEP
        )
        self.assertEqual(step.get("shell"), "bash")
        self.body = step["run"]
        self.assertNotIn("${{", self.body)

        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.log = self.root / "gh-log"
        self.log.mkdir()

    def _run(
        self,
        *,
        conclusion: str,
        open_issues: list[dict] | None = None,
        event: str = "schedule",
        head_branch: str = "main",
        head_repo: str = REPO,
        list_rc: int = 0,
        workflow: str = "Nightly compliance",
    ) -> subprocess.CompletedProcess[str]:
        (self.log / "open-issues.json").write_text(json.dumps(open_issues or []), encoding="utf-8")
        # The step finds jq on the runner's PATH; the launcher links the real one in, with the
        # `cat` the stub reads its fixtures with. `gh` is the recording stub.
        return run_bash(
            [*GITHUB_BASH_ARGS, "-c", self.body],
            stubs={"gh": GH_STUB},
            utilities=("cat", "jq"),
            env={
                "HOME": str(self.root),
                "GH_LOG": str(self.log),
                "GH_LIST_RC": str(list_rc),
                "GH_TOKEN": "stub",
                "REPO": REPO,
                "DEFAULT_BRANCH": "main",
                "WORKFLOW": workflow,
                "EVENT": event,
                "HEAD_BRANCH": head_branch,
                "HEAD_REPO": head_repo,
                "HEAD_SHA": "0123abcd",
                "CONCLUSION": conclusion,
                "RUN_URL": "https://github.com/Danathar/zfs-kinoite-complex/actions/runs/42",
            },
        )

    def _calls(self) -> list[list[str]]:
        """Each recorded gh argv, in call order."""

        count_file = self.log / "count"
        count = int(count_file.read_text()) if count_file.exists() else 0
        return [
            (self.log / f"call-{n}.argv").read_text(encoding="utf-8").splitlines()
            for n in range(1, count + 1)
        ]

    def _writes(self) -> list[list[str]]:
        return [call for call in self._calls() if call[:2] != ["issue", "list"]]

    def _body(self, n: int) -> str:
        return (self.log / f"call-{n}.body").read_text(encoding="utf-8")

    def test_a_failure_with_no_issue_open_opens_one(self) -> None:
        result = self._run(conclusion="failure")
        self.assertEqual(result.returncode, 0, result.stderr)
        writes = self._writes()
        self.assertEqual(len(writes), 1, writes)
        self.assertEqual(writes[0][:2], ["issue", "create"])
        self.assertIn(TITLE, writes[0])
        self.assertNotIn("--label", writes[0])
        body = self._body(2)
        self.assertIn("actions/runs/42", body)
        self.assertIn("0123abcd", body)

    def test_a_timeout_counts_as_a_failure(self) -> None:
        self._run(conclusion="timed_out")
        self.assertEqual([call[:2] for call in self._writes()], [["issue", "create"]])

    def test_a_further_failure_comments_on_the_bots_open_issue(self) -> None:
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        result = self._run(conclusion="failure", open_issues=issues)
        self.assertEqual(result.returncode, 0, result.stderr)
        writes = self._writes()
        self.assertEqual(len(writes), 1, writes)
        self.assertEqual(writes[0][:3], ["issue", "comment", "7"])
        self.assertIn("actions/runs/42", self._body(2))

    def test_an_issue_someone_else_opened_with_the_same_title_is_not_used(self) -> None:
        issues = [{"number": 3, "title": TITLE, "author": HUMAN}]
        self._run(conclusion="failure", open_issues=issues)
        writes = self._writes()
        self.assertEqual([call[:2] for call in writes], [["issue", "create"]])

    def test_another_workflows_issue_is_not_used(self) -> None:
        issues = [{"number": 5, "title": "Scheduled run failing: Prune registry", "author": BOT}]
        self._run(conclusion="failure", open_issues=issues)
        self.assertEqual([call[:2] for call in self._writes()], [["issue", "create"]])

    def test_a_pass_closes_the_bots_open_issue(self) -> None:
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        result = self._run(conclusion="success", open_issues=issues)
        self.assertEqual(result.returncode, 0, result.stderr)
        writes = self._writes()
        self.assertEqual(len(writes), 1, writes)
        self.assertEqual(writes[0][:3], ["issue", "close", "7"])

    def test_a_pass_never_closes_someone_elses_issue(self) -> None:
        issues = [{"number": 3, "title": TITLE, "author": HUMAN}]
        self._run(conclusion="success", open_issues=issues)
        self.assertEqual(self._writes(), [])

    def test_a_skipped_run_neither_opens_nor_closes(self) -> None:
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        for conclusion in ("skipped", "action_required"):
            with self.subTest(conclusion=conclusion):
                result = self._run(conclusion=conclusion, open_issues=issues)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._calls(), [])

    def test_a_cancelled_unattended_run_opens_an_issue_that_says_so(self) -> None:
        # What GitHub calls a run whose job was stopped by its `timeout-minutes`.
        cases = (
            ("Nightly compliance", "schedule"),
            ("Prune registry", "schedule"),
            ("Agent audit trail", "schedule"),
            ("Boot test", "workflow_run"),
        )
        for workflow, event in cases:
            with self.subTest(workflow=workflow):
                (self.log / "count").unlink(missing_ok=True)
                result = self._run(conclusion="cancelled", workflow=workflow, event=event)
                self.assertEqual(result.returncode, 0, result.stderr)
                writes = self._writes()
                self.assertEqual([call[:2] for call in writes], [["issue", "create"]])
                self.assertIn(f"Scheduled run failing: {workflow}", writes[0])
                body = self._body(2)
                self.assertIn(f"The scheduled **{workflow}** workflow was cancelled on `main`", body)
                self.assertIn("a run stopped at a job's time limit", body)
                self.assertIn("- Conclusion: `cancelled`", body)

    def test_a_cancelled_scheduled_run_comments_and_never_closes(self) -> None:
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        result = self._run(conclusion="cancelled", open_issues=issues)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[:3] for call in self._writes()], [["issue", "comment", "7"]])
        self.assertIn("Failed again (`cancelled`)", self._body(2))

    def test_a_cancelled_push_or_pull_request_run_neither_opens_nor_closes(self) -> None:
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        for event in ("push", "pull_request"):
            with self.subTest(event=event):
                result = self._run(conclusion="cancelled", event=event, open_issues=issues)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._calls(), [])

    def test_runs_that_say_nothing_about_main_are_ignored(self) -> None:
        cases = {
            "another branch": {"head_branch": "feature"},
            "another repository": {"head_repo": "someone/zfs-kinoite-complex"},
            "a push": {"event": "push"},
            "a pull request": {"event": "pull_request"},
            "a workflow_run of a workflow other than Boot test": {"event": "workflow_run"},
        }
        for label, overrides in cases.items():
            with self.subTest(label):
                result = self._run(conclusion="failure", **overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._calls(), [])

    def test_a_dispatched_run_neither_opens_nor_closes(self) -> None:
        # Prune registry's schedule is a dry run and a dispatch can delete: a green dispatch (or
        # dry run) is not evidence about the other mode, and a person dispatching is watching.
        issues = [{"number": 7, "title": TITLE, "author": BOT}]
        for conclusion in ("failure", "success", "cancelled"):
            with self.subTest(conclusion=conclusion):
                result = self._run(
                    conclusion=conclusion, event="workflow_dispatch", open_issues=issues
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self._calls(), [])

    def test_a_boot_test_the_build_started_opens_and_closes_its_issue(self) -> None:
        # Boot test has no schedule: build.yml's completion starts it, so its
        # unattended runs arrive as workflow_run events.
        title = "Scheduled run failing: Boot test"
        result = self._run(conclusion="failure", workflow="Boot test", event="workflow_run")
        self.assertEqual(result.returncode, 0, result.stderr)
        writes = self._writes()
        self.assertEqual([call[:2] for call in writes], [["issue", "create"]])
        self.assertIn(title, writes[0])

        (self.log / "count").unlink()
        issues = [{"number": 13, "title": title, "author": BOT}]
        result = self._run(conclusion="success", workflow="Boot test", event="workflow_run", open_issues=issues)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[:3] for call in self._writes()], [["issue", "close", "13"]])

    def test_a_failed_issue_listing_fails_the_step_instead_of_filing_a_duplicate(self) -> None:
        result = self._run(conclusion="failure", list_rc=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self._writes(), [])


if __name__ == "__main__":
    unittest.main()
