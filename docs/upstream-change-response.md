# Upstream Change Response

The image depends on several moving inputs: Fedora Kinoite, its kernel,
OpenZFS, the `Danathar/akmods` fork, the build container, and the GitHub
Actions runner/toolchain. A red build is expected to stop promotion while the
last known-good image remains available.

For any other signal -- an agent's pull request, a sticky issue, a skipped
workflow -- start at [`ai-ops-runbook.md`](./ai-ops-runbook.md), which points
back here for build and upstream incidents.

## First triage

Identify the failed job and exact step before changing repository code:

1. determine whether the failure is in input resolution, akmods, image
   composition, signing, or promotion
2. record the base-image digest, Fedora version, kernel release, OpenZFS
   version, and akmods SHA from the `build-inputs-<run_id>` artifact
   (`artifacts/build-inputs.json`, under `inputs`); the cache image digest is
   not in that manifest, so take it from the akmods job log, which prints
   `Digest-pinned akmods cache image for final build:` when the cache was
   rebuilt and `Checked akmods cache digest:` when it was reused
3. compare the failed run with the most recent successful run
4. inspect the relevant upstream repository or runner change

If that artifact is missing, the run failed at or before input resolution:
either the `preflight` gate failed and `build-zfs-akmods` never started, the
akmods job's `podman build` smoke test failed before input resolution, or
`resolve-build-inputs` raised before the manifest was written. No job log
carries the six values in that case, because both resolvers print their
results only after they succeed and none of the values were resolved at all.
Take the configured starting points from `ci/defaults.json` at the run's
commit (`DEFAULT_BASE_IMAGE`, `DEFAULT_BUILD_CONTAINER_IMAGE`,
`DEFAULT_ZFS_MINOR_VERSION`, and `AKMODS_UPSTREAM_REF`, which floats on
`AKMODS_UPSTREAM_TRACK` when empty), treat the failing step's own error as
the finding, and record that the base-image digest, Fedora version, kernel
release, OpenZFS version, and akmods SHA do not exist for this run.

## Common failure classes

| Failure | First action |
|---|---|
| No matching `kmod-zfs` package | Confirm Fedora kernel/OpenZFS compatibility, then wait for or inspect `Danathar/akmods` |
| Final DNF transaction fails | Check the base image's existing ZFS userspace line and the configured OpenZFS line |
| Cache verification fails | Rebuild the cache on `main`; do not bypass signature or digest checks |
| Container build fails before steps run | Compare the job-level pinned build-container image and runner behavior |
| Signing fails | Check `SIGNING_SECRET`, environment restrictions, registry login, and the committed public key |
| Promotion fails | Keep `latest` unchanged; verify the candidate digest and signature before retrying |

## Response rules

Do not patch the cloned akmods checkout in a workflow run. If the akmods fork
needs a repository-specific fix, change that fork separately and let this repo
consume the resulting commit through its normal floating or explicit-ref
selection.

Do not weaken fail-closed checks to make a build green. When the newest base
image's kernel is ahead of OpenZFS support, no check is relaxed: input
resolution holds the build on the newest base from the last 90 days whose
kernel OpenZFS does support, upstream or in this repository's own copy
of an earlier held base (quay.io deletes a dated tag after four weeks), and a
"Kernel held" issue stays open until the hold lifts. The hold lifts by itself
as soon as an OpenZFS release supports the newer kernel, on the current line
or, when only a newer line does, from that line's `x.y.1` on (see "Choosing The
OpenZFS Release" and "Kernel Hold" in
[`architecture-overview.md`](./architecture-overview.md)). An OpenZFS release
signed by a key the akmods fork does not pin fails the build closed; the
failure summary names the key, and trusting it is the owner's decision. That is the one
sanctioned exception to "no fallback" in AGENTS.md section 0 rule 1: it picks
an older, verified input and leaves every match, digest and signature check in
place. If no such base exists, or the failure is anything else, the correct
short-term result is a red candidate and an unchanged stable image.

For a temporary emergency freeze, set `AKMODS_UPSTREAM_REF` to a known-good
commit in `ci/defaults.json`, validate the result, and clear the pin when the
upstream issue is resolved. See [`akmods-fork-maintenance.md`](./akmods-fork-maintenance.md).

## After recovery

Record the root cause, the exact input versions, and the validation performed.
If the response changes workflow or trust boundaries, add or update a unit
test and document the new invariant before promotion.
