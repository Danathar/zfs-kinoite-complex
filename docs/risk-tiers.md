# Risk tiers

How much scrutiny a change needs here, and why the answer is not "how many
lines did it touch".

The usual proxies do not work in this repository. A one-line diff in
`promote_stable.py` can move `:latest` to something unsigned; a thousand-line
documentation rewrite cannot reach a booted machine at all. So tiers are
assigned by **what the change can cause**, not by size, and the `area/*` labels
that [`.github/labeler.yml`](../.github/labeler.yml) attaches are a first
approximation of that.

[`review-rubric.md`](./review-rubric.md) is what a reviewer does. This page is
how much of it to do.

## The tiers

### Tier 3 — can reach a booted machine

**Anything touching the seven files in `AGENTS.md` section 0 rule 2**, plus the
ZFS line, anything pool-facing, the files the image installs onto every booted
machine, every workflow file, the policy file that says what each workflow's
token may do, the ruleset that keeps `main` behind a pull request, the file
that says whose review GitHub asks for, and the files that decide what an
agent may run here without a prompt.
Labelled `area/safety-critical`.

- `.github/workflows/build.yml`
- `.github/actions/publish-native-image/`
- `.github/actions/install-signing-tools/`, the local action the signing jobs
  run: it installs the cosign binary that receives the signing key
- `ci_tools/sign_image.py`
- `ci_tools/promote_stable.py`
- `ci_tools/check_akmods_cache.py`
- `containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py`
- `files/scripts/configure_signing_policy.py`
- `files/`, because the image build copies what is under it onto every booted
  machine: the ZFS module autoload, the PrivateTmp=yes drop-in that hardens
  brew's first-boot unit, a login-shell PATH fragment and tmpfiles.d entries
- `cosign.pub`, `ci/defaults.json`'s ZFS and base-image values
- `.github/workflows/`, every workflow and not only `build.yml`, because once a
  workflow is on `main` any job in it can declare the production-signing
  environment and be handed the key that signs the published image. Only
  `build.yml` and `.github/workflows/ai-fix.yml` are owner-merge paths (below); a change to
  another workflow merges on the hive reviewer's approval and green checks.
  Renovate's own patch, minor, digest and pin updates merge
  themselves on green CI (see
  [`branch-protection.md`](./branch-protection.md#renovate-merges-its-own-non-major-updates))
- `.github/policies/workflow-permissions.json`, because a token that gains
  `packages: write` can push an image to the registry these machines pull from
- `.github/rulesets/`, because the ruleset in it is what keeps `main`, and so
  the signing build, behind a pull request. Loosening it reopens the direct
  push; see [`branch-protection.md`](./branch-protection.md)
- `.github/CODEOWNERS`, because it lists the owner-merge paths below. A line
  dropped from it stops GitHub asking for the owner's review on that path
- `.claude/settings.json`, `.claude/hooks/`, `.claude/commands/`, `tests/run_tests.py`:
  together these are the agent permission boundary. The settings file is the permission table: its deny list keeps
  signing, registry pushes, merges and workflow dispatch away from an agent,
  its allow list is what runs with no prompt, and its hooks block is what
  registers `.claude/hooks/gate-git-diff.sh` at all. The gate is what keeps the
  allow-listed git, gh, skopeo and cosign commands from reading or writing
  past those rules, and the runner is what keeps the one allow-listed test
  command from importing code that is not in the diff. A command file looks
  like documentation, but its frontmatter can grant tools for as long as the
  command runs. By path alone each of these was Tier 1, which an agent may
  change unattended, and a change that drops one refusal hands every later
  session a denied operation with no prompt in front of it; see
  [SECURITY-AI.md](./SECURITY-AI.md)

**What it requires:** the full rubric. The safety-critical statement is
mandatory and is the review, not a formality (`CONTRIBUTING.md` item 3). If the
ZFS line or anything pool-facing moves, rollback must be addressed explicitly —
an image that activates newer pool features can leave the previous image unable
to import those pools, which breaks the recovery path everything else assumes.

**Never in this tier, regardless of who asks:** weakening a fail-closed check.
That is not a tier, it is a refusal (`AGENTS.md` section 0 rule 1).

**Who merges a Tier 3 change.** Since the owner's decision of 2026-11-23, most
Tier 3 changes merge on the required check and the hive's AI reviewer, with no
owner review. The tier still sets what review they need, above. The
exception is the **owner-merge paths**, which are the files that hold or reach
the image-signing key: `cosign.pub`, `ci_tools/sign_image.py`,
`files/scripts/configure_signing_policy.py`,
`.github/actions/install-signing-tools/`,
`.github/actions/publish-native-image/` and `.github/workflows/build.yml`. The
list also holds `.github/workflows/ai-fix.yml`, which holds the AI-service
keys. The owner narrowed it to these on 2026-11-29. The owner took
`tests/test_security_ai_doc.py` off the owner-merge list on 2026-12-11: it
merges on the hive's review like any other `tests/` change (Tier 1). The other
workflows, `.github/rulesets/`,
`ci_tools/promote_stable.py` and `.github/CODEOWNERS` are still Tier 3 but are
not on it: they merge once the hive reviewer approves, `Python Unit Tests` and
the mutation check are green, and the owner has no open "changes requested".
The `production-signing` environment still has only a branch policy and no
required reviewer, so a workflow off the list could request it; the reviewer
and the evidence this tier requires are what look for that.
An agent may not complete a change
to one of the owner-merge paths unattended. It may propose one, with the analysis, on a branch.
The hive enforces this, not GitHub: its `auto_merge.human_merge_paths` setting
lists these paths, and it labels a pull request that touches one
`needs-owner-merge` and leaves the merge to the owner.
[`.github/CODEOWNERS`](../.github/CODEOWNERS) lists the same paths so that
GitHub asks for the owner's review
([`branch-protection.md`](./branch-protection.md#the-ruleset)).

**An OpenZFS line bump is never routine.** `ci/defaults.json` is not an
owner-merge path, and "Routine updates" in `AGENTS.md` section 10 approves
minor dependency updates on green CI, so a Renovate bump of
`DEFAULT_ZFS_MINOR_VERSION` could otherwise merge as one. It cannot: the
exception in that section overrides both "Routine updates" and "Repeating an
earlier decision". Another repository's choice is never approval here. The hive
may merge such a pull request only when this repository's own `:latest` already
runs exactly that line and the diff changes only `DEFAULT_ZFS_MINOR_VERSION` to
it, which records a move the automatic selection already made ("Choosing The
OpenZFS Release" in [`architecture-overview.md`](./architecture-overview.md)).
Every other line bump waits for the owner.

### Tier 2 — can break the build or a published artifact indirectly

The rest of the image and the decision logic: `Containerfile`,
`build_files/`, the other `ci_tools/` and `shared/` modules, `ci/defaults.json`,
and `renovate.json`. Labelled `area/build`, `area/ci`, `area/ci-tools`; the
workflow files the CI label also matches are Tier 3.

**What it requires:** rubric sections 1, 4, 5 and 6. A green unit suite is not
sufficient evidence — `Containerfile` and `build_files/` execute only inside an
image build, so say how the change was verified or say plainly that it was not.

Watch specifically for a new external action in a composite action under
`.github/actions/`. A widened `permissions:` block, a new secret reference, a
new `environment:` or a new external action in a workflow is a Tier 3 question,
and the reviewer should read it as one. A
widened block cannot arrive alone: the unit suite fails until
`.github/policies/workflow-permissions.json` changes in the same pull request,
and that file is Tier 3.

### Tier 1 — can only break CI or mislead a reader

`tests/`, `.coverage-thresholds.json`, `.mutation-survivors.json`,
`.github/policies/tmp-paths.json`, docs, and agent instructions. Labelled
`area/tests`, `area/docs`, `area/agent-config`.

**What it requires:** rubric sections 5 and 7. Two specific things still bite at
this tier:

- **A test that does not test.** `assertRaises(CiToolError)` alone passes for
  any reason at all, including an unrelated missing environment variable.
- **Doc drift.** This repository has shipped prose that contradicted the code.
  A doc change that makes an existing sentence false is a defect, not a nit.

A lowered coverage floor is Tier 1 by path and Tier 2 by meaning — it is a claim
that a code path went away. Say which.

### Tier 0 — cannot affect anything that runs

Nothing here reaches CI or the image: `README.md` badges, `LICENSE`,
`.editorconfig`, `.gitignore`.

Worth knowing because `build.yml` and `build-pr.yml` both set
`paths-ignore` for `**/*.md` and `docs/**`, so a documentation-only change
**starts no build at all**. `build.yml` also ignores tests, agent settings and
the other paths its `paths-ignore` lists, so merging a change to only those
publishes nothing, though its pull request still builds an image. That is a useful property when merging a batch — see
[`quality.md`](./quality.md) on why back-to-back merges turn the build badge
red.

## Assigning a tier when the labels disagree

The labels are path-based and a change can carry several. **Take the highest
tier any label implies**, and note that `area/*` labels are descriptive only:
they never mean approval, which is the whole reason they live in their own
namespace ([`SECURITY-AI.md`](./SECURITY-AI.md), "Labels carry authority").

Two cases the paths get wrong on their own:

| Looks like | Actually |
| --- | --- |
| A test-only diff that deletes a test exercising a fail-closed guard | Tier 2. The guard stops being covered, and the floor in `.coverage-thresholds.json` is the only thing that notices. |
| A docs-only diff that edits `AGENTS.md` | Tier 2. It changes what future agent sessions are told to do. What they are permitted to do is `.claude/settings.json` and the files Tier 3 lists beside it. |

When two readings are defensible, take the higher one and say why in the pull
request. The cost of over-reviewing a change here is minutes; the cost of
under-reviewing one is an image on somebody's machine.
