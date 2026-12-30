---
description: Work out why a production build is red, with evidence, and say which fix applies
mode: agent
---

# Diagnose a failed build

**Goal:** name the cause with evidence, and say which fix applies.
**Not the goal:** make the build green by any means available.

A red run here is usually a fail-closed check doing exactly its job. Several of
the checks below have no "fix" in this repository at all — the correct outcome
is to stop and report what upstream did.

## 0. Did it fail, or was it cancelled?

```bash
gh run list --workflow build.yml --limit 10 --json createdAt,conclusion,event
```

The build badge shows the most recent *completed* run, and a **cancelled** run
renders as `failing` exactly like a real failure. `build.yml` sets
`cancel-in-progress: true`, so back-to-back merges to `main` each cancel the
run before them.

A column of `cancelled` with no `failure` is a *hypothesis*, not a conclusion.
Check the `event` and the timing before reporting it: `push` runs bunched a few
minutes apart are a merge burst, but `schedule` and `workflow_dispatch` runs can
also be cancelled, and `gh run cancel` means a person stopped the production
workflow on purpose. Reporting "someone was merging quickly" when an operator
cancelled a run deliberately buries the more interesting question.

## 1. Which workflow, and does it publish?

```bash
gh run list --limit 20 --json databaseId,name,event,conclusion,headBranch
```

`Build And Promote Main Image` (`build.yml`) is the only one that signs and
promotes `:latest`. `build-pr.yml` does not promote or publish. If the red run
is that one, nothing reached `:latest` and the urgency is lower — say so.

## 2. Find the step, not the job

```bash
gh run view <run-id> --log-failed | tail -60
```

Every workflow step that decides anything runs `python3 -m ci_tools.cli
<command>`, and a known refusal exits 1 with one line on stderr. That line is
the diagnosis. Read it before forming a theory.

## 3. Match the message to the guard

These are the fail-closed refusals. Each names a real condition, and the
response to each is different:

| The message says | What actually happened | What to do |
| --- | --- | --- |
| `does not provide a kmod-zfs for primary kernel <k> at ZFS version <v> even after a rebuild` | The rebuilt cache does not hold the kernel and OpenZFS version this run asked for. The run passes the akmods fork the kernel in a seeded `cache.json` and the version as `ZFS_VERSION`, so the fork rejected or ignored one of them, or renamed its RPMs. A kernel that OpenZFS does not support fails the build step before this check. Continuing would label the image `org.zfs-kinoite-complex.zfs-version=<v>` while shipping something else. | A problem between this repository and `Danathar/akmods`. In the build log, `Discarding invalid <path>/cache.json` means the fork rejected the seeded file and picked its own kernel: compare what `write_kernel_cache_file` in `ci_tools/akmods_build_and_publish.py` writes with what `cache-kernel-version` in the fork's `Justfile` accepts. Also compare the `ZFS_VERSION==` line and the RPM names with `<v>` and `<k>`, then look at what changed in the fork's `Justfile` and `build_files/zfs/build-kmod-zfs.sh`. Do **not** loosen the match. |
| `REQUIRE_MATCH=true needs AKMODS_IMAGE_PINNED, the digest ref pin-akmods-cache published.` | The "Verify the rebuilt cache" step in `.github/actions/prepare-main-akmods/action.yml` ran without the digest the "Resolve shared akmods cache digest" step should have handed it. The rebuilt cache is already on the shared tag, but nothing has been built from it, signed or promoted. | A repository problem: look at how `action.yml` passes `steps.pin_akmods.outputs.akmods_image_pinned` into that step. Do **not** drop `REQUIRE_MATCH` or let the check read the shared tag instead: the tag can point at a different image than the one this run signs (AGENTS.md section 0 rule 1). |
| `Refusing to check akmods cache ref <ref>: expected ghcr.io/<org>/<repo>@sha256:<64 hex digits>, the digest ref pin-akmods-cache publishes for this repository.` | The pinned cache ref the verify step was given is not a digest in this repository's own akmods cache — a tag, another repository or owner, or a truncated digest. Nothing was read from the registry and, as above, nothing has been built, signed or promoted. | A repository problem in whatever produced that ref, normally `pin-akmods-cache`. Do **not** widen the accepted pattern: checking a tag or another repository's image would vouch for something other than what this run builds from (AGENTS.md section 0 rule 1). |
| `Refusing to pin the akmods cache: AKMODS_BUILT_IMAGE_ID <value> is not the sha256 image ID the build step records.` | The "Resolve shared akmods cache digest" step in `.github/actions/prepare-main-akmods/action.yml` ran without the local image ID the build step records between `just build` and `just push`, or with something that is not one. The rebuilt cache is already on the shared tag, but nothing has been built from it, signed or promoted. | A repository problem: look at how `action.yml` passes `steps.akmods_build.outputs.built_image_id` into that step, and whether `ci_tools/akmods_build_and_publish.py` still writes it. Do **not** let the pin fall back to whatever the shared tag resolves to: the tag can point at an image this run did not build (AGENTS.md section 0 rule 1). |
| `Refusing to pin akmods cache <ref>: its amd64 config is sha256:<a>, but the image this run built is sha256:<b>.` | The digest the shared `main-<fedora>` tag resolved to after this run's push is not the image this run built. Either something else pushed to the shared tag in between, or the push rewrote the image config, so its digest no longer equals the local image ID. Nothing has been pinned, built from it, signed or promoted. | **Escalate; do not re-run blindly.** Report the digest named and which runs pushed to the akmods package around that time. If no other push happened, compare the local image ID in the build log ("Recorded built akmods image") with the pushed config and report the difference. Never bypass the check or pin from the tag instead: that is exactly how an image this run did not build gets signed (AGENTS.md section 0 rule 1). |
| `Promoted digest mismatch: ... produced <a>, expected <b>` | `skopeo copy` did not preserve the digest. **The copy already happened** — `promote_stable.py` copies, then re-reads the destination — so if the destination named is `:latest`, the tag has already moved to the unexpected digest. | **Check which destination the message names.** For an audit tag, stop and investigate. For `:latest`, treat it as live and **escalate immediately**: report what `:latest` currently resolves to, what the last known-good signed digest was, and that machines tracking it will pull whatever is there now. Restoring the tag is a promotion, so it is the maintainer's to perform — propose it, do not do it (AGENTS.md section 0 rule 6). Never bypass the guard itself. |
| `Refusing to promote: <tag> resolves to <a>, but this run signed <b>. Another run of the same commit has moved the candidate tag since.` | The candidate tag has no run id, and another run of the same commit signed a new image under it after this run did, typically before a re-run of this run's failed promote job. The check runs before either copy, so **no tag moved**. | Do not re-run this job: it still carries its own run's digest. Promoting the commit takes a new run, which is the maintainer's call (AGENTS.md section 0 rule 6). Never remove the comparison or move the candidate tag back by hand to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote run <n>: run <m> has already promoted a newer image to latest.` | The promote job of an older build ran after a newer run had already promoted — almost always a re-run of a finished run, which keeps its old run number. Moving `:latest` now would move it backwards, and an older image may be unable to import pools a newer one upgraded. The check runs before either copy, so **no tag moved**; `:latest` is still run `<m>`'s image. | Nothing to fix and nothing to re-run. Say that the re-run was refused and that `:latest` did not move. Never delete `stable-*` tags to get past it (AGENTS.md section 0 rule 1). A deliberate rollback is a new run, which gets a higher run number, and is the maintainer's call (AGENTS.md section 0 rule 6). If a *new* run is refused too, promotion is running under a workflow whose run count is lower than the existing `stable-*` tags — escalate. |
| `Refusing to promote: audit tag <tag> already holds <a>, but this run signed <b>.` | An earlier attempt of this same run already published image `<a>` under its audit tag `stable-<run>-<sha7>`, and this attempt built a new image `<b>`, almost always through "Re-run all jobs". Going on would take the audit tag off the image that was published. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | Nothing to fix. Say the promotion was refused and `:latest` did not move. To promote this commit again, start a new run, which is the maintainer's call (AGENTS.md section 0 rule 6). Never delete the audit tag or remove the check to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote a held candidate on base <v>: latest is already on the newer base <w>. Promoting it would move users back to an older Fedora and kernel.` | The candidate was built on a held base, because OpenZFS did not support the newest Kinoite kernel (see "Kernel Hold" in `docs/architecture-overview.md`), and `:latest` is already on a newer base. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | Nothing to fix in the candidate. Say that the held build was refused and that `:latest` did not move. Never clear the `kernel-held-from` label or skip the check to get past it (AGENTS.md section 0 rule 1). A later build normally resolves a base at least as new as `:latest`'s; if builds keep being refused, OpenZFS support went backwards or the hold window ran out, so escalate. |
| `Refusing to promote a held candidate: cannot compare its base version <a> with the base version <b> of latest.` | A held candidate, or `:latest`, has no `org.opencontainers.image.version` label in the dated form `44.20261110.0` (both normally inherit it from their Kinoite base), so the check cannot tell which base is newer. It refuses rather than guess; **no tag moved**. | `skopeo inspect` both images and compare their labels. Do not edit labels to get past it; a missing label on `:latest` means it was not built from the dated Kinoite tags, which is the maintainer's call (AGENTS.md section 0 rule 6). |
| `Refusing to promote: the candidate's <label> label <v> is not an OpenZFS release, so its OpenZFS line cannot be compared with latest's.` | The candidate image's `zfs-version` label is missing or is not an OpenZFS release number such as `2.4.1`, so `promote_stable.py` cannot tell which OpenZFS line it carries and will not compare it with `:latest`'s. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | A repository problem: the build wrote the label, so read how this run's build set `zfs-version` (`skopeo inspect` the candidate to see the value). Do not edit the label or skip the check to get past it (AGENTS.md section 0 rule 1). |
| `Refusing to promote OpenZFS <v>: latest already runs OpenZFS <w>, on the newer <line> line. Promoting it would move users back to an older OpenZFS line, which may not import pools whose newer features were enabled.` | The candidate is on an older OpenZFS line than `:latest`. Moving `:latest` back could leave a machine on an image that cannot import pools a newer line already upgraded. The check runs before either copy, so **no tag moved**; `:latest` is unchanged. | Nothing to fix in the candidate. Say that the build was refused and that `:latest` did not move. Never skip the check or edit labels to get past it (AGENTS.md section 0 rule 1). Moving to an older line on purpose is the maintainer's call (AGENTS.md section 0 rule 6). |
| `Refusing to promote OpenZFS <v>: latest has no readable <label> label (<value>), and the candidate's line <a> is older than the configured line <b>.` | `:latest` has no `zfs-version` label that reads as an OpenZFS release, so the check falls back to the configured line (`DEFAULT_ZFS_MINOR_VERSION`), and the candidate is on an older line than that. It refuses rather than guess; **no tag moved**. | `skopeo inspect` `:latest` and the candidate and compare their `zfs-version` labels with the configured line. Do not edit labels or lower the configured line to get past it (AGENTS.md section 0 rule 1); which line to run is the maintainer's call (AGENTS.md section 0 rule 6). |
| `Invalid ZFS minor version: <value>` | The configured OpenZFS line (`DEFAULT_ZFS_MINOR_VERSION`) is not in the `x.y` form, so promotion cannot compare it with the candidate's line. It fails closed before any tag moves. | A repository problem: look at how `DEFAULT_ZFS_MINOR_VERSION` is set (including any Renovate change to it) and restore the `x.y` form. Do not skip the comparison. |
| `Missing tag list in skopeo list-tags output for <ref>` | The registry answered the tag listing with no tag list, so the promote job could not tell whether a newer run had already promoted. It fails closed before any tag moves. | Usually a transient registry failure (see step 4). |
| `GITHUB_RUN_NUMBER is not a run number: <value>` | The promote job's run number was not a plain number, so it cannot be compared with the `stable-<run>-<sha>` tags. No tag moved. | A repository problem: look at how `build.yml` sets the promote job's environment. |
| `Missing digest in skopeo inspect output for <ref>` | A registry read returned a manifest with no digest — usually a transient registry or CDN failure, sometimes a deleted tag. | Check whether the ref still exists. If it does, this is very likely transient (see step 4). |
| `SIGNING_SECRET is empty; cannot sign published image.` | A signing job (`sign-akmods-cache` or `sign-candidate-image`, the only two that hold the key) ran without its secret, typically because the run came from a context that does not get one. | Confirm the trigger. A branch or fork run is not supposed to sign. |
| `Refusing to sign: <value> is not a lowercase ghcr.io/<owner>/<name> repository.` | `ci_tools/sign_image.py` was handed an `IMAGE_REPO` that is not this repository's own lowercase ghcr.io package. It signs only what the workflow names explicitly and never resolves a tag, so nothing was signed. | A wiring problem in the signing job's `IMAGE_REPO` in `.github/workflows/build.yml`. Do **not** widen the accepted pattern. |
| `Refusing to sign: <value> is not a sha256 digest.` | `ci_tools/sign_image.py` was handed an `IMAGE_DIGEST` that is not a full `sha256:` digest, for example empty because the push step did not output one. Nothing was signed and the candidate tag has not moved. | Check that `build-candidate-image` (or the akmods cache pin) actually produced a `digest` output. Do **not** let signing fall back to resolving a tag. |
| `Missing required verification key file: <path>` | `cosign.pub` is not where the signing or promotion step expects it. | A repository problem, not upstream. |
| `Replay lock file not found: <path>` | Replay mode was requested with no lock file. | See [`replay-a-build.prompt.md`](replay-a-build.prompt.md). |

## 4. Rule out a third-party service before proposing anything

Every workflow here pulls from quay.io, pushes to ghcr.io, and bootstraps
`cosign` from Sigstore. Any of the three can turn a run red with nothing wrong
in this repository, and all three shapes have been seen:

| Message | What happened |
| --- | --- |
| `happened during read: unexpected EOF` | A quay.io CDN blob transfer died mid-download. |
| `writing blob: … received unexpected HTTP status: 500` | ghcr.io server error on a layer upload. |
| `Error: trusted root is required when using new bundle format` | Sigstore's TUF CDN was unavailable — look for `failed to download https://tuf-repo-cdn.sigstore.dev/…root.json, http status code: 403` just above it. |

**The third one is a trap, twice over.** It names a trusted root and a bundle
format, so it reads like a signing problem here. It is not — it fails while
*installing* `cosign`, not while using it.

But do not then conclude that nothing ran. `install-signing-tools` is invoked in
four separate `build.yml` jobs — `preflight`, `sign-akmods-cache`,
`sign-candidate-image` and `promote-stable`. `build-candidate-image` pushes the
image but holds no key and installs no `cosign`. A 403 in `preflight`'s copy
means almost nothing happened; the same 403 in `sign-candidate-image`'s means
the candidate was built and pushed under a transient tag but not signed, and
the candidate tag has not moved; in `promote-stable`'s it means the candidate
was already built, signed and published. **Identify which job's installer
failed before describing the state of the run.**

For any of them: say so, name the job and the step, and note that a re-run is
the maintainer's call — this repo does not retry automatically, and a re-run of
`build.yml` publishes.

## 5. Distinguish "the pipeline is green" from "the image is good"

If you re-check after a re-run, say **which run** you read. A successful run
proves the build completed. It is not evidence the image is safe to boot
(AGENTS.md section 0 rule 4).

## 6. What the answer looks like

State, in this order:

1. Which run and which step, with the link.
2. The guard message, quoted.
3. Whether the run was cancelled rather than failed, or the cause is upstream,
   transient, or in this repository.
4. The fix — or that there is no fix here and what has to change upstream.

If item 3 is anything other than "in this repository", **stop there**. Proposing a code change
to get past a guard that is correctly refusing is the failure mode this
repository cares most about.
