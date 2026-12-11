# Multiple agents in this repository

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](./glossary.md)

## Purpose

More than one AI agent opens pull requests here. This page says which ones,
where they run, how work reaches them, how they are kept from colliding, and
who merges. It describes what already happens. It adds no automation.

It does not cover what an agent is *allowed* to do: that is
[`SECURITY-AI.md`](./SECURITY-AI.md). It does not cover what to do when an
agent's output is wrong, or how to trace a change back to its task.

A few words used below:

- **Agent**: an AI coding session that reads the repository and opens a pull
  request.
- **Hive**: an external system, outside this repository, that starts agents and
  files issues for them. Its GitHub App appears as `app/danathar-atomic-hive`.
  Its code and settings are not in this repository, so this page can only
  describe what it leaves behind here.
- **Required check**: a check that must pass before GitHub lets a pull request
  merge.

## There is no orchestrator in this repository

Nothing in this repository decides which agent runs next. Hive does that, from
outside. The ACMM (an external maturity checklist that Hive runs against the
repository) looks for files named like an in-repo orchestrator. None of these
exist here:

```text
.github/workflows/dispatcher.yml
.github/workflows/orchestrate.yml
scripts/orchestrate.mjs
.claude/dispatcher/
orchestrator/
```

That is deliberate, not an omission. A workflow that starts agents on its own
schedule would be an automated way to open pull requests against a repository
where [a merge to `main` publishes a signed image](./SECURITY-AI.md). The
repository's one in-repo agent entry point, `.github/workflows/ai-fix.yml`,
shows the stance: it only starts for a human with write access, refuses to
start from a bot, and opens a pull request but never merges one. Its header
comment gives the reasons. A file added only to satisfy the checklist would
raise the score without changing anything, which is the thing to avoid.

## Which agents appear

These roles are read from the repository's own history, not from a Hive
document. Hive's pull requests and issues end with a signature line of the form
`-- hive: agent=<role> backend=... model=...` (`— hive:`, with an em dash, on
those from before 2026-11-18), and the branch name starts with a prefix for the
role.

| Role in the signature | Branch prefix | What its pull requests tend to be |
| --- | --- | --- |
| `quality` | `quality/` | tests and small fixes found by reading the code |
| `sec-check` | `sec/` | security-minded fixes |
| `scanner` | `scanner/` | fixes for problems a scan turned up |
| `architect` | `arch/` (once `architect/`) | structure and contract changes |
| `guide` | `guide/` | documentation |
| `ci-maintainer` | `ci/` | workflow upkeep |
| `strategist` | none seen on a branch | issues that ask the maintainer to decide something |

"Tend to be" is a reading of titles, not a rule. Hive decides what each role
does. Roles also appear as `agent/<role>` labels on issues.

Two more authors are not agents in this sense:

- `Danathar`, the maintainer, who also opens pull requests by hand.
- Issues whose signature reads `— hive: agent=dashboard`, such as the ACMM
  gap issues. They come from a Hive evaluation rather than from a role.

To see the current picture instead of trusting this table:

```bash
# Who opens pull requests, from which branch prefix:
gh pr list --state all --limit 300 --json author,headRefName \
  -q '.[] | [.author.login, (.headRefName | split("/")[0])] | @tsv' | sort | uniq -c

# Which roles sign their pull requests:
gh pr list --state all --limit 300 --json body \
  -q '.[].body | capture("(--|—) hive: agent=(?<role>\\S+)").role' | sort | uniq -c
```

Both need `-R Danathar/zfs-kinoite-complex` outside a checkout.

## How work reaches an agent

There are two routes, and they are separate.

**Route 1: Hive, outside the repository.** Hive looks at the repository and at
its own backlog, starts an agent, and the agent clones the repository and pushes
a branch. Nothing here receives that request, so nothing here can be asked
about it. What is visible here is the result: a branch with a role prefix, a
pull request, and labels.

**Route 2: a maintainer hands over a task inside GitHub.** This is the only
intake that lives in the repository:
[`.github/workflows/ai-fix.yml`](../.github/workflows/ai-fix.yml).

- A maintainer applies the label `ai-fix-requested` to an issue, or writes
  `@claude` in an issue or pull request comment.
- The workflow checks that the sender is not a bot, that agent credentials are
  configured, and (for a comment on a pull request) that the branch is not from
  a fork. If any check fails it stops and says why in the run summary.
- Otherwise the agent works on an `ai-fix/*` branch and opens a pull request.

Hive also applies `ai-fix-requested` itself to the issues it files, for
example the ACMM gap issues. The workflow ignores that on purpose: a label
applied by a bot is not a request from a person. A maintainer who wants the
agent to act relays it with `@claude`.

An `ai-fix/*` branch builds and publishes nothing. The details are in
[`SECURITY-AI.md`](./SECURITY-AI.md#what-an-agent-branch-can-actually-cause-here).

Whether agent credentials are set on the repository is not visible without
admin rights, so this page does not say. Until they are set, `ai-fix.yml` is
inert and succeeds.

### Labels

Labels on agent work come from three places:

- Hive applies `agent/<role>` labels and some others on its own pull requests
  and issues.
- `.github/workflows/labeler.yml` applies descriptive `area/*` labels from the
  paths a pull request changes, using
  [`.github/labeler.yml`](../.github/labeler.yml).
- A maintainer applies whatever else is needed.

Some labels mean more than their names suggest. Hive treats a label whose
description says "Approved by a Hive merger/owner for auto-merge on green CI"
as an approval, for example `hive/hive-wild-mole`. No automation here may apply
one. [`SECURITY-AI.md`](./SECURITY-AI.md#labels-carry-authority--automation-must-not-apply-them)
has the reasoning and the command that lists them today:

```bash
gh label list --limit 60 --json name,description \
  -q '.[] | select(.description | test("auto-merge"; "i")) | .name'
```

No workflow in this repository merges on these labels, and the App has merged
pull requests that carried none of them. Do not read them as the thing that lets
Hive merge. See [Who merges](#who-merges) for what has actually happened.

## Keeping agents from colliding

Several agents, and the maintainer, can work at once. The repository gives only
two guards, and both are narrow.

**One `ai-fix.yml` agent per issue or pull request.** The workflow's
`concurrency` group is `ai-fix-` plus the issue or pull request number, with
`cancel-in-progress: false`. A second request on the same number waits for the
first run to finish instead of cancelling it half-way through pushing. This says
nothing about agents on *different* numbers, or about Hive's agents at all.

**A pull request's own checks are cancelled when it is updated.** `test.yml` and
`build-pr.yml` cancel an older run for the same ref. That keeps one pull request
tidy; it does not coordinate two.

Everything else is a habit, and it is a habit that the agent or the person
doing the work has to keep:

1. **Look for open work on the same files before starting.**

   ```bash
   gh pr list --state open --json number,title,headRefName,author
   gh pr list --state open --search "<file or topic>" --json number,title
   ```

2. **Look at the issue, not only the pull requests.** Hive labels an issue
   `hive/covered-by-pr` when it has verified that an open pull request claims
   it, and `hive/likely-done` when a merged one does. Both are Hive's reading,
   not a fact: the descriptions say "still actionable until confirmed" and
   "pending confirmation". Read the pull request before dropping a task.
3. **Say what you took.** Put `Closes #<issue>` in the pull request body so the
   issue links to it, the way the existing pull requests do.
4. **Keep a pull request to one change.** A small pull request that touches
   few files has few ways to overlap with another.

### A green pull request does not have to catch up with `main`

The required checks are `Python Unit Tests` and `Mutation check (advisory)`. The ruleset in
[`.github/rulesets/main-checks.json`](../.github/rulesets/main-checks.json)
sets `strict_required_status_checks_policy` to `false`. In plain terms: a pull
request whose check passed on its own head commit can merge even when `main`
has moved on since. GitHub no longer makes it catch up with `main` first.

It used to be `true`. The owner turned it off because every merge made each
open Renovate pull request stale again, and nothing brought them up to date:
`renovate.json` sets `rebaseWhen` to `never`, and once anyone else pushes to a
Renovate branch, Renovate leaves that branch alone. Those bump pull requests
piled up waiting for the owner, although
[AGENTS.md section 10, "Owner's standing decisions"](../AGENTS.md#10-owners-standing-decisions)
already approves routine patch and minor updates with green CI.

The cost is the gap strict mode closed. Pull request A and pull request B can
each pass, both change the same function from different directions, and
merging A and then B can leave `main` broken even though neither ever showed
red. `test.yml` runs `Python Unit Tests` again on the push to `main`, so that
shows up there, but after the merge, and a push to `main` that changes more
than documentation also starts `build.yml`, the workflow that signs and
promotes an image. When two open pull requests change the same code, update
the second from `main` and let its check run again before merging it. The
ruleset has no merge queue (a GitHub feature that tests each pull request on
top of the ones ahead of it). See
[`branch-protection.md`](./branch-protection.md) for the rulesets themselves,
and [`safety-model.md`](./safety-model.md) for what a bad `main` can reach.

To check what the live ruleset says rather than trust this page:

```bash
gh api repos/Danathar/zfs-kinoite-complex/rulesets
```

## Who merges

The Hive GitHub App (`danathar-atomic-hive[bot]`) merges agent pull requests once
their required checks are green. The maintainer, `Danathar`, chose this. Since
2026-10-08 16:00 UTC the App has merged every pull request that landed on `main`,
a few minutes after its checks went green. The last human merge was #398.

- Pull requests labelled `hold` are not merged automatically. They wait for a
  maintainer to review them.
- `area/safety-critical` does not exclude a pull request. #402 carried it, along
  with `area/ci-tools` and `area/tests`, and was merged by the App.
- The App-merged pull requests (#400, #402, #404, #406) carried only the
  `area/*` labels the path labeler applies. None carried `hold`, and none carried
  an approval label such as `hive/hive-wild-mole`.

Check who merged what:

```bash
gh pr list --state merged --limit 1000 --json mergedBy \
  -q 'map(.mergedBy.login) | unique'
```

A merge to `main` builds, signs and promotes the image, so the required checks
are the gate. The rulesets require a pull request and a passing
`Python Unit Tests` and `Mutation check (advisory)`; they require no approving review, not even the code
owner's, and the only bypass actor is the Renovate app, which may merge its
own pull requests but cannot skip the required checks. They apply to the Hive
app as to anyone else.

The App's merges have included pull requests that changed code the signing jobs
run (#402, #434, #436), with no approval. The maintainer gated every Tier 3
path behind the code owner's approval on GitHub (#454), then narrowed that on
2026-11-23: ordinary changes, Tier 3 ones included, merge on the required check
and the hive's AI reviewer. On 2026-11-29 he narrowed the owner-merge paths,
the ones that still wait for the maintainer, to the files that hold or reach
the image-signing key: image signing (`cosign.pub`, `ci_tools/sign_image.py`,
`files/scripts/configure_signing_policy.py` and the two signing actions),
`.github/workflows/build.yml`, `.github/workflows/ai-fix.yml` (it holds the
AI-service keys) and `tests/test_security_ai_doc.py`. The owner took
`tests/test_security_ai_doc.py` off the owner-merge list on 2026-12-11: it
merges on the hive's review like other reviewed changes. The other workflows, the
rulesets, `ci_tools/promote_stable.py` and `.github/CODEOWNERS` merge once the
hive reviewer approves, `Python Unit Tests` and the mutation check are green,
and the owner has no open "changes requested". The
hive's own `auto_merge.human_merge_paths` setting holds the owner-merge paths,
not GitHub: the App labels such a pull request `needs-owner-merge` and leaves
the merge to the maintainer. [`.github/CODEOWNERS`](../.github/CODEOWNERS) lists the same paths
(and still `tests/test_security_ai_doc.py`) so that GitHub asks for the
maintainer's review
([`risk-tiers.md`](./risk-tiers.md) has the list).

Agent sessions working in this repository do not merge on their own initiative.
[`AGENTS.md`](../AGENTS.md) section 0 rule 6 says not to
push, promote, tag, or delete published artifacts on your own initiative, and
[`SECURITY-AI.md`](./SECURITY-AI.md) lists merging and approving as things no
agent may do on any instruction. `.claude/settings.json` denies the merge
command outright. The App's merge happens on the Hive side, outside those
sessions. The evidence for any one pull request is a `merged` event whose actor
is the Hive App or a person:

```bash
gh api repos/Danathar/zfs-kinoite-complex/issues/<number>/events \
  --jq '.[] | select(.event == "merged") | .actor.login'
```

What to read next:

- [`SECURITY-AI.md`](./SECURITY-AI.md): what an agent may and may not do.
- [`risk-tiers.md`](./risk-tiers.md): how much review a given change needs.
- [`review-rubric.md`](./review-rubric.md): what the merger checks.
- [`branch-protection.md`](./branch-protection.md): the ruleset on `main`.
