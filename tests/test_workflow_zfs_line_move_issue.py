"""
Script: tests/test_workflow_zfs_line_move_issue.py
What: Tests the two github-script steps in .github/workflows/akmods-failure-triage.yml that
serve the informational `OpenZFS moved from X to Y` issue: "Check whether this run promoted" and
"Open or update the OpenZFS line-move notice".
Doing: Takes each step's own `script:` text from the workflow and runs it under node with
stand-ins for `github`, `context` and `core` that record every API call, and checks the calls made
for each combination of promote-stable result and existing issues. The wording and the trigger
are tested in tests/test_zfs_line_notice.py.
Why: The notice must fire only when a promoted build moved to a newer OpenZFS line. A
build-inputs artifact also exists for a run that did not promote, so a notice keyed on the
manifest alone would announce a move that never reached `:latest`.
Goal: Make a change to what counts as promoted, or to whose issue the notice writes, fail on the
pull request that makes it.

This reads the workflow's own text. The tests skip without PyYAML or without node; the CI runner
image has both.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only where PyYAML is absent
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "akmods-failure-triage.yml"
BUILD_PATH = REPO_ROOT / ".github" / "workflows" / "build.yml"
RUNBOOK_PATH = REPO_ROOT / "docs" / "ai-ops-runbook.md"
NODE = shutil.which("node")

PROMOTED_STEP = "Check whether this run promoted"
NOTICE_STEP = "Open or update the OpenZFS line-move notice"
TITLE = "OpenZFS moved from 2.4 to 2.5"
BODY = "`:latest` now runs OpenZFS `2.5.1`, on the 2.5 line.\n\nThis is a notice."
BOT = "github-actions[bot]"
PROMOTE_JOB = "Promote Candidate To Stable"
RUN = {"id": 123, "html_url": "https://github.com/o/r/actions/runs/123", "head_sha": "0123abc"}

# Runs a step body the way actions/github-script does. Every API call and every output is
# recorded; the step's `env:` is handed over as `process.env`.
HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
Object.assign(process.env, input.env);
const calls = [];
const listForRepo = function listForRepo() { throw new Error('call it through paginate'); };
const listJobsForWorkflowRun = function listJobsForWorkflowRun() {
  throw new Error('call it through paginate');
};
const record = (name, result) => async (params) => { calls.push([name, params]); return result; };
const github = {
  paginate: async (method, params) => {
    if (method === listJobsForWorkflowRun) {
      calls.push(['listJobs', params]);
      return input.jobs;
    }
    if (method === listForRepo) {
      calls.push(['listIssues', params]);
      return input.issues;
    }
    throw new Error('unexpected paginate');
  },
  rest: {
    issues: {
      listForRepo,
      create: record('create', { data: { number: 99 } }),
      update: record('update', { data: {} }),
    },
    actions: { listJobsForWorkflowRun },
  },
};
const context = { repo: { owner: 'o', repo: 'r' }, payload: { workflow_run: input.run } };
const core = {
  info: () => {},
  setOutput: (name, value) => { calls.push(['setOutput', { name, value }]); },
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('github', 'context', 'core', input.script)(github, context, core).then(
  () => process.stdout.write(JSON.stringify(calls)),
  (error) => { console.error(error); process.exit(1); },
);
"""


def job(name: str = PROMOTE_JOB, conclusion: str = "success") -> dict:
    return {"name": name, "conclusion": conclusion}


def issue(number: int, title: str = TITLE, login: str = BOT, pull_request: bool = False) -> dict:
    entry: dict = {"number": number, "title": title, "user": {"login": login}}
    if pull_request:
        entry["pull_request"] = {"url": f"https://api.github.com/repos/o/r/pulls/{number}"}
    return entry


@unittest.skipIf(yaml is None, "PyYAML is not installed")
@unittest.skipIf(NODE is None, "node is not installed")
class ZfsLineMoveIssueTests(unittest.TestCase):
    def setUp(self) -> None:
        workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
        self.steps = {
            step["name"]: step for step in workflow["jobs"]["triage"]["steps"] if "name" in step
        }
        for name in (PROMOTED_STEP, NOTICE_STEP):
            self.assertIn(name, self.steps, f"no step named {name!r}; was it renamed?")
            self.assertTrue(
                self.steps[name]["uses"].startswith("actions/github-script@"),
                self.steps[name]["uses"],
            )

    def run_step(
        self, name: str, *, jobs: list[dict] | None = None, issues: list[dict] | None = None,
        env: dict | None = None,
    ) -> list[list]:
        payload = {
            "script": self.steps[name]["with"]["script"],
            "run": RUN,
            "jobs": jobs or [],
            "issues": issues or [],
            "env": env or {},
        }
        result = subprocess.run(
            [NODE, "-e", HARNESS],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=dict(os.environ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def promoted(self, jobs: list[dict]) -> str:
        calls = self.run_step(PROMOTED_STEP, jobs=jobs)
        outputs = [params["value"] for name, params in calls if name == "setOutput"]
        self.assertEqual(len(outputs), 1)
        return outputs[0]

    def notice(self, issues: list[dict] | None = None) -> list[list]:
        return self.run_step(
            NOTICE_STEP, issues=issues, env={"NOTICE_TITLE": TITLE, "NOTICE_BODY": BODY}
        )

    def writes(self, calls: list[list]) -> list[tuple[str, int | None]]:
        return [
            (name, params.get("issue_number"))
            for name, params in calls
            if name in {"create", "update"}
        ]

    def test_the_promote_job_name_is_the_one_build_yml_runs(self) -> None:
        build = yaml.safe_load(BUILD_PATH.read_text(encoding="utf-8"))
        self.assertEqual(build["jobs"]["promote-stable"]["name"], PROMOTE_JOB)
        self.assertIn(f"'{PROMOTE_JOB}'", self.steps[PROMOTED_STEP]["with"]["script"])

    def test_a_run_counts_as_promoted_only_when_the_promote_job_succeeded(self) -> None:
        self.assertEqual(self.promoted([job("Build Candidate Image"), job()]), "true")
        for jobs in (
            [],
            [job(conclusion="skipped")],
            [job(conclusion="failure")],
            [job(conclusion="cancelled")],
            [job("Build Candidate Image")],
        ):
            with self.subTest(jobs=jobs):
                self.assertEqual(self.promoted(jobs), "false")

    def test_the_jobs_listing_is_for_this_run_and_its_latest_attempt(self) -> None:
        calls = self.run_step(PROMOTED_STEP, jobs=[job()])
        listing = next(params for name, params in calls if name == "listJobs")
        self.assertEqual(listing["run_id"], RUN["id"])
        self.assertEqual(listing["filter"], "latest")

    def test_the_notice_is_created_with_the_title_and_body_it_was_handed(self) -> None:
        calls = self.notice()
        self.assertEqual(self.writes(calls), [("create", None)])
        created = next(params for name, params in calls if name == "create")
        self.assertEqual(created["title"], TITLE)
        self.assertEqual(created["body"], BODY)

    def test_a_repeat_updates_the_bots_open_notice(self) -> None:
        calls = self.notice(
            issues=[
                issue(7, login="someone"),
                issue(8, pull_request=True),
                issue(10, title="OpenZFS moved from 2.3 to 2.4"),
                issue(9),
            ]
        )
        self.assertEqual(self.writes(calls), [("update", 9)])
        updated = next(params for name, params in calls if name == "update")
        self.assertEqual(updated["body"], BODY)

    def test_the_runbook_describes_this_notice(self) -> None:
        runbook = RUNBOOK_PATH.read_text(encoding="utf-8")
        section = runbook.split("## The OpenZFS line-move notice\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`OpenZFS moved from X to", section)
        self.assertIn("informational and asks for nothing", section)
        self.assertIn("`zpool upgrade`", section)
        # Each cause the notice words, so a reader of the issue finds it described here.
        self.assertIn("a replay whose lock names no version", section)
        self.assertIn("a replay of a lock that pinned a version", section)
        self.assertIn("`use_input_lock`", section)
        self.assertIn("`zfs_version_locked`", section)


if __name__ == "__main__":
    unittest.main()
