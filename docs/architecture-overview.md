# zfs-kinoite-complex Architecture Overview

If a term is unfamiliar, check the shared glossary first:
[`docs/glossary.md`](./glossary.md)

## Purpose

This project provides a controlled way to run ZFS on Kinoite with a native
`Containerfile` build.

The technical target is still the same:

1. track the moving Kinoite/Fedora kernel stream
2. build matching ZFS akmods, meaning the ZFS kernel-module packages built for that exact kernel set
3. install those RPMs (Red Hat Package Manager package files) into the final image
4. publish stable tags only after candidate succeeds

## Real Simplification Goals

This repository intentionally keeps three things out of the image build flow:

1. no generated recipe layer
2. no separate candidate image repository
3. no branch/candidate akmods alias repository flow

That means the main complexity now lives in two places only:

1. input pinning and akmods cache control in `ci_tools/`
2. image-build-time ZFS install logic in `containerfiles/zfs-akmods/install_zfs_from_akmods_cache.py`

One smaller cleanup also matters for readability:

- repo-owned data-shaping logic now lives in tracked Python helpers instead of
  inline workflow shell wherever that tradeoff is reasonable

## Outputs

### OS Image Repository

All operating-system image tags live in the same repository:

- candidate tag: `ghcr.io/danathar/zfs-kinoite-complex:candidate-<sha>-<fedora>`
- stable tag: `ghcr.io/danathar/zfs-kinoite-complex:latest`
- stable audit tag: `ghcr.io/danathar/zfs-kinoite-complex:stable-<run>-<sha>`

### Shared Akmods Cache Repository

The shared cache remains separate because it is a different kind of build output:

- `ghcr.io/danathar/zfs-kinoite-complex-akmods:main-<fedora>`
- `ghcr.io/danathar/zfs-kinoite-complex-akmods:main-<fedora>-x86_64`

Workflow jobs still check or publish the readable `main-<fedora>` tag, but the
final OS image build consumes that cache by digest:

- `ghcr.io/danathar/zfs-kinoite-complex-akmods@sha256:<digest>`

Why keep a separate akmods cache repository:

1. it keeps the final OS image tags readable
2. it preserves the existing akmods reuse model
3. the cache is build-time infrastructure, not the user-facing OS image

## How It Works

### 0. Scheduled-Build Gate

Before anything else runs, the `preflight` job in `build.yml` decides whether
a scheduled run should build at all. Push and manual (`workflow_dispatch`)
runs always build; only the daily `schedule` trigger is gated. This logic
lives in [`ci_tools/check_stable_signal.py`](../ci_tools/check_stable_signal.py).

The upstream `STABLE_SIGNAL_IMAGE` (`quay.io/fedora-ostree-desktops/kinoite:44` by
default; see [`ci/defaults.json`](../ci/defaults.json)) is treated as the
authoritative cadence signal for "has the upstream base image moved since we
last published?"

`STABLE_SIGNAL_IMAGE` should name the same upstream image as
`DEFAULT_BASE_IMAGE`. The gate is only meaningful when the image it watches is
the image the build actually consumes. Keep these two values pointed at the
same Fedora Kinoite major tag.

Both default to the explicit Fedora major tag `kinoite:44`, deliberately.
The major tag follows the supported Fedora Kinoite stream without silently
switching to a development or rawhide stream. If the supported Fedora major
changes, update both defaults and validate the corresponding akmods support
before promotion.

That tradeoff is the point: this image exists to carry ZFS, and a ZFS module
built against a kernel OpenZFS declines to support is a worse outcome than
temporarily staying on the previous Fedora major.

This repo's own `:latest` image only carries provenance: every
build writes four OCI labels onto the candidate (and promotion carries them
onto `:latest`):

- `org.zfs-kinoite-complex.stable-signal-image`: which upstream image was used as the signal
- `org.zfs-kinoite-complex.stable-signal-digest`: that image's digest at build time, or for a lock-file replay the digest of the older base it was built from, so the gate sees that `:latest` is behind
- `org.zfs-kinoite-complex.zfs-version`: the exact OpenZFS patch version this build resolved and installed
- `org.zfs-kinoite-complex.kernel-held-from`: the newest base image's kernel when the build was held on an older base (see "Kernel hold" below); empty otherwise

The gate compares the current upstream digest against the base-image signal
labels, AND independently compares the OpenZFS release a build would select now
(see "Choosing The OpenZFS Release" below and
[`ci_tools/zfs_release.py`](../ci_tools/zfs_release.py)) against the
`zfs-version` label, so a scheduled run builds when *either* one has moved.
Without the second check, a new OpenZFS patch release -- including a security
fix -- could sit unbuilt indefinitely as long as the Kinoite base image itself
did not change, because the base-image digest is all the gate used to compare.
It returns one of:

| Reason | Meaning | Builds? |
|---|---|---|
| `stable-signal-unchanged` | current `:latest` already reflects this exact upstream digest AND ZFS version, and the unshipped-commit check below found nothing to build | no |
| `stable-signal-advanced` | upstream digest moved since the last promoted image | yes |
| `zfs-version-advanced` | the OpenZFS release a build would select now differs from `:latest`'s `zfs-version` label: a newer patch on the current line, or a newer line the upstream kernel needs | yes |
| `stable-signal-image-changed` | `STABLE_SIGNAL_IMAGE` itself was reconfigured since the last promotion | yes |
| `current-latest-missing` | no `:latest` has ever been published | yes |
| `current-latest-missing-stable-signal-labels` | `:latest` exists but predates this gate, or was built by a non-schedule event before provenance was recorded | yes |
| `current-latest-missing-zfs-version-label` | `:latest` exists but predates the `zfs-version` label | yes |
| `not-schedule-event` | push or manual run; the gate is bypassed entirely | yes |
| `kernel-held-past-hold-window` | `:latest` is held and its base is older than the 90-day hold window (`KERNEL_HOLD_MAX_DAYS`, or its base version cannot be read), so the run builds whether or not upstream moved, and fails if there is still no supported base | yes |
| `kernel-held-copy-missing` | `:latest` is held inside the hold window, but this repository's copy of its base (the digest in `org.zfs-kinoite-complex.base-image`, in the `zfs-kinoite-complex-held-base` package) is not confirmed readable with the job's token (missing, `denied`, 401 or 403), so the run builds and that build makes the copy | yes |
| `unshipped-commits` | no other reason built, but main has a commit since the one `:latest` was built from that changes a path outside `on.push.paths-ignore`, so the run builds it even while `:latest` is held | yes |
| `unshipped-commits-source-unknown` | the commit `:latest` was built from cannot be told: `:latest` has no digest, the registry lookup of its audit tags failed, no `stable-*` audit tag among the newest ten shares its digest, or the walk over those tags passed its 300-second deadline. The shipped commit is matched by the 7-character SHA prefix in the audit tag. This keeps building every scheduled run until one build promotes | yes |
| `unshipped-commits-compare-failed` | the GitHub compare call failed (including a 404 after a force-push, and a connection dropped mid-response) or returned a payload the gate cannot read | yes |
| `unshipped-commits-history-diverged` | main is behind, or has diverged from, the commit `:latest` was built from | yes |
| `unshipped-commits-file-list-truncated` | the compare API listed its maximum of 300 files, none outside the ignored paths, so the rest are unknown | yes |
| `kernel-held-upstream-kernel-still-unsupported` | `:latest` is held on an older base, the upstream kernel is still newer than the selected OpenZFS release supports, the held base is inside the 90-day hold window, and its copy is readable with the job's token, so a rebuild would resolve the same held base | no |

The `unshipped-commits` reasons exist because a scheduled run cancels a push
build still in progress (the `concurrency` group in `build.yml`). Without them
the scheduled run would then skip, on `stable-signal-unchanged` or while held on
`kernel-held-upstream-kernel-still-unsupported`, and the merged change would
never ship. The gate finds the commit `:latest` was built from through the
`stable-<run>-<sha7>` audit tag promotion writes with the same digest, matched
by that 7-character SHA prefix (`:latest` carries no label with this
repository's commit), and asks the GitHub compare API which files changed
between it and the current main. A change counts only if it touches a path a
push would have built for: the gate keeps a literal copy of
`on.push.paths-ignore`, matched with GitHub's glob rules, and a test keeps the
copy equal to the workflow. A rename counts if either name is outside those
paths. This check runs after every other build reason and before both skips, so
it can add builds but never block one, including a ZFS patch. Every case it
cannot settle builds, with its own reason, rather than failing the run. Two
consequences are intended: a push build that *failed* also leaves its commit
unshipped, so the next scheduled run retries it and a broken main fails every
night until it is fixed; and while the shipped commit cannot be told, every
scheduled run builds until one promotes.

Two more consequences are also intended. Re-running an old scheduled run
builds, because `main` is behind the commit `:latest` was built from
(`unshipped-commits-history-diverged`), and promotion then refuses that older
run, so the re-run ends red by design. A `:latest` moved by hand to an older
image is rebuilt forward the next night, even while held, because the commits
after the one that image was built from are unshipped. The registry reads that
find the shipped commit are retried, so a single transient registry error does
not by itself cause a build.

The `zfs-version` label baked onto the image is *not* sourced from this gate's
own resolution, unlike the stable-signal labels. It comes from the real
`build-zfs-akmods` job's own resolution -- the same value the akmods
cache-reuse check validated against and the same one actually installed --
so the label can never claim a version different from what the image really
carries.

The gate is fail-closed on unknown state: a registry error while checking the
upstream signal image always raises and fails the job. A registry error while
checking the repo's own `:latest` (auth failure, rate limit, network blip) is
treated the same way, *except* for a genuine "tag does not exist" response,
which is a normal `current-latest-missing` build reason. The point is that
"we couldn't tell" must never be silently treated as "nothing changed." The
same applies to the OpenZFS releases API call: a network failure or an
unparseable response raises and fails the job rather than silently falling
back to "no ZFS change detected."

Push and manual runs still resolve and record the current upstream
stable-signal digest (best-effort; a registry hiccup does not fail the build)
so the *next* scheduled run has fresh provenance to compare against. Without
this, a push build would leave the label empty, and the following scheduled
run would always see `current-latest-missing-stable-signal-labels` and do a
full rebuild even when the upstream base image had not moved. The `zfs-version`
label does not need this same bootstrapping step: it is always written by the
real `build-zfs-akmods` job for every event type, schedule included, so it is
never left empty by a push or manual run the way an unresolved stable-signal
digest would be.

The `akmods-failure-triage.yml` workflow (see "Operational Model" below)
checks for a `build-inputs-<run_id>` artifact before treating a run as a real
build. A gate-skipped scheduled run reports `success` but never reaches input
resolution, so it never uploads that artifact — this keeps a skipped run from
being mistaken for a green build and auto-closing sticky failure issues that
track a still-unfixed problem.

### 1. Input Resolution

The main workflow resolves and pins:

1. base image ref, digest, and stable tag
2. build container ref and digest for the akmods job
3. Homebrew payload image ref and digest (from `DEFAULT_BREW_IMAGE` in `ci/defaults.json`)
4. Fedora major version
5. every installed kernel found in `/lib/modules`
6. resolved akmods source commit SHA
7. the OpenZFS release to build and its line (see "Choosing The OpenZFS Release" below)

Those values are written to a saved workflow output file named `build-inputs-<run_id>` so the same input set can be replayed later.

The `main` workflow now wraps that whole preparation path in one local action:

- [`.github/actions/prepare-main-akmods/action.yml`](../.github/actions/prepare-main-akmods/action.yml)

That action does six things in one place:

1. resolve and record build inputs, and, when the run is held on an older base, keep a copy of that base before anything is compiled
2. upload the build-input manifest
3. verify whether the shared akmods cache can be reused
4. rebuild and republish the shared cache only when required
5. resolve the checked or rebuilt cache tag to the digest-pinned ref passed to the final image build
6. after a rebuild, verify that the cache at that pinned digest carries the resolved ZFS version

#### Choosing The OpenZFS Release

One function, `select_zfs_version` in `ci_tools/zfs_release.py`, decides which
OpenZFS release a run builds. Input resolution and the scheduled gate both call
it, and the kernel hold below reads the limit of the release it chose. It takes
the configured line (`DEFAULT_ZFS_MINOR_VERSION`), the line `:latest` runs (the
line of its `org.zfs-kinoite-complex.zfs-version` label), and the kernel of the
newest upstream base (the `ostree.linux` label of `DEFAULT_BASE_IMAGE`, or of the
stable-signal image in the gate). It never uses `:latest`'s own kernel, which may
be a held one.

1. The floor is the newer of the configured line and `:latest`'s line. It never
   selects an older line than `:latest` runs. When `:latest`, its label or a
   readable value is missing, the floor is the configured line.
2. If the newest release on the floor line supports the kernel
   (`Linux-Minimum` <= kernel <= `Linux-Maximum` in that release's `META`), it
   is chosen. This is the everyday case.
3. Otherwise newer lines are tried, oldest first. Each counts only by its newest
   non-draft, non-prerelease release with a patch number of at least 1, so an
   `x.y.0` is never chosen. The first one whose `META` range includes the
   kernel is chosen.
4. If none does, the floor line's newest release is kept, and the kernel hold
   below applies, or the run fails once the hold window is used up.

A `META` that cannot be read or parsed fails the run. It is never read as
"supported" or "unsupported". A lock-file replay that pins a version keeps it
and never moves to another line; one whose lock names no version selects as a
fresh run does, against the replayed base's kernel. The outputs and the build-input manifest name the
line actually built as `zfs_minor_version`, and record `:latest`'s line before
the build as `latest_zfs_minor_version`. Resolution reads `:latest`'s label with
the job's token (`REGISTRY_ACTOR`/`REGISTRY_TOKEN`); without one, as in a pull
request from a fork, the floor is the configured line.

A move is the only way the kernel can be supported, and it is never a step back:
promotion refuses a candidate on an older line than `:latest` (step 7 under
"Promotion And Signing"). When a promoted build is on a newer line than the
previous `:latest`, promotion writes a notice to its step summary, and
`akmods-failure-triage.yml` opens or updates one informational issue,
"OpenZFS moved from X to Y". Existing pools are untouched. A pool created from
then on gets the new line's features and will not import on the previous image,
and `zpool upgrade`, which nothing here runs, ends rollback.

#### Kernel Hold

Fedora can ship a kernel before OpenZFS supports it. Each OpenZFS release
names the newest kernel line it supports in its `META` file
(`Linux-Maximum: 7.2`), and its build refuses anything newer. Input resolution
reads that line for the release it selected
(`ci_tools/zfs_release.py`, `resolve_linux_maximum`) and compares it with the
newest base image's kernel label (`ostree.linux`).

When the kernel is newer, the run does not fail. It looks at the plain dated
tags (`44.20261110.0`) of the same Fedora release, no older than
`KERNEL_HOLD_MAX_DAYS` (90) by their own date, and builds on the newest one
whose kernel OpenZFS supports (`resolve_build_inputs.find_held_base`). The
newest supported upstream tag wins while one remains, and a tag dated after today
is ignored, upstream or copy. Only when none qualifies is this repository's own
copy of an earlier held base used, in the `zfs-kinoite-complex-held-base`
GHCR package. That order is also the newest base by date: quay.io expires dated
tags oldest first, so while any supported upstream tag remains it is at least as
new as every copy, and promotion's `refuse_held_base_older_than_latest` is never
tripped by the choice. It also means the first run, before the package exists,
never reads it. If nothing qualifies, the run fails as every run did before
holds existed. The chosen tag is then pinned by digest and its kernel read from
`/lib/modules` as usual, so every check after this point is unchanged: the
akmods cache must still cover that exact kernel and ZFS version, and the image
is still signed and verified. Pull request builds resolve their inputs the same
way, so they build on the held base too.

A copy is used as a base only at a digest a signed record names. Any workflow run
in this repository that declares `packages: write` can write the copy package,
so what sits in it, including a newer-looking tag, is not evidence of anything.
Resolution therefore never lists the package. It reads `:latest`, pins it by
digest, verifies its cosign signature against the committed `cosign.pub` (the
same check the akmods cache gets), and takes the digest from its
`org.zfs-kinoite-complex.base-image` label. It looks the copy up by that digest,
and it must carry a dated version label of this Fedora release inside the hold
window and a kernel OpenZFS supports. The tag it is then pinned and tagged by must
resolve to the same digest. This chose verifying `:latest` over signing each copy:
making a copy needs no key, so the copy job stays free of signing material, and
the signed `:latest` already says which base this repository shipped. If `:latest`
is missing, unsigned or unverifiable, records no base digest, or its base has no
copy that qualifies, the run fails and says which. One case fails by design: a
copy exists, but `:latest` was never built on it, for example because the held
build that made it failed before promotion and quay.io then deleted the held tag.
That copy is not trusted, and the run fails. In that state no held build can reach
`:latest`, so it clears when the hold lifts.

The copy exists because quay.io deletes a dated Kinoite tag after four weeks
(`quay.expires-after=4w`), and a hold may last longer. Every held main build
copies its base into the package. The copy step is in the `prepare-main-akmods`
action, right after input resolution and before the akmods compile, so a failing
copy fails in minutes instead of after a full ZFS rebuild
(`ci_tools/held_base_copy.py`). It copies with the options promotion uses
(`--preserve-digests --multi-arch=all`), tags the copy with the base's
`org.opencontainers.image.version` exactly, and checks that the copy is the same
digest. The quay.io source is read anonymously and only the GHCR destination gets
the GitHub token, so the token never reaches quay.io. A base that already is a
copy is verified, not copied onto itself. A failed copy fails the run; the next
run retries. Only that job copies: the gate reads only, and pull request
validation has no package-write token. While `:latest` is held and the copy of
its base is not confirmed readable, the scheduled gate builds with
`kernel-held-copy-missing` instead of skipping, so a hold cannot sit out the four
weeks without a copy.

Nothing depends on the package's visibility: a package this repository's workflow creates is
public, like the repository, and the copy is a byte-for-byte copy of Fedora's public image.
Trust comes from the digest in the signed `:latest`, not from who can read the package, and
nobody has to change the package's visibility. Every read of
a copy uses the job's own token (`REGISTRY_ACTOR` and `REGISTRY_TOKEN`): the read
of `:latest` and the inspect and `podman pull` of the copy in resolution, buildah's `FROM` in
`build-native-image`, the gate's existence check and pull request validation.
Upstream reads stay anonymous, and buildah's auth entry is keyed to the copy's
repository, so another owner's image in the same build (`ghcr.io/ublue-os/brew`)
is never offered the token. A lock-file replay of a run whose base was a copy
reads it with the job's token too. An anonymous GHCR read cannot tell a missing
package from a private one, and GHCR may answer even an authenticated read of a
package that was never created with `denied`, so nothing depends on telling
missing from denied: the copy step's probe of the tag before the first copy treats
`denied` as "no copy yet" and goes on to copy. The gate treats missing, `denied`, 401 and 403 alike as "the
copy is not confirmed readable": it builds with `kernel-held-copy-missing`, and
never skips or raises on it. The copy step ends by asking
`held_base_copy_exists`, the same function the gate calls, with the main job's token,
and fails the run loudly if it cannot see the copy. That check cannot catch a copy the
gate's own read token cannot see, so the copy step is also handed what the gate saw
(`GATE_REASON` and `GATE_COPY_REF`, the copy of `:latest`'s base the gate checked): when
the gate said `kernel-held-copy-missing` for a copy that this run finds already there
before it made anything, the two tokens disagree, and the run fails naming the package.
Otherwise the gate could keep seeing "missing" while the main job saw "present", and
every night would rebuild and look green. A single refused read by the gate looks the
same, so the message says to ignore it if the next scheduled run passes. The check
applies only to that same copy, because a run that resolves a different held base says
nothing about the gate's, and it is skipped from the second attempt of a run, because
"Re-run failed jobs" reuses the gate's answer from before this step made the copy. After a successful copy the next scheduled run
skips. When resolution does need a copy and cannot read it, it fails and names
the package and the token. A pull request from a fork has no package token, so
it cannot read the copy; that matters only once no supported upstream base is
left.

Old copies are cleaned up by the registry prune (`prune-registry.yml`,
`ci_tools/prune_registry.py`), with a rule of their own. A copy is kept while it
is the base of `:latest` or of a `stable-*` rollback image the prune keeps (read
from each one's `org.zfs-kinoite-complex.base-image` digest), while it is younger
than `KERNEL_HOLD_MAX_DAYS` (the same constant), or while it has a tag the tool
does not recognise. If a kept image records no base digest, every copy is kept.
Every other copy is planned for deletion. A copy is a multi-arch index: its
child manifests go with it, after it, and stay while any kept copy points at
them. As for every package, the weekly run only prints the plan, with the reason
for each copy, and only a dispatch with `delete: true` deletes.

A held run records the kernel it skipped as `kernel_held_from` in the
build-input manifest and as the `org.zfs-kinoite-complex.kernel-held-from`
image label. `akmods-failure-triage.yml` keeps a "Kernel held" issue open
while builds are held, and the OpenZFS/kernel badge says so. The issue carries
the hive tracking marker (`<!-- hive:tracking -->`), so agents and the hive
leave it alone and only the workflow closes it. The hold lifts by itself as soon
as an OpenZFS release supports the newer kernel: that release triggers a
scheduled build (`zfs-version-advanced`) when it is a new patch on the current
line, or an `x.y.1` or later on a newer line that the current line cannot match
(see "Choosing The OpenZFS Release"). The newest base then qualifies again and
the issue closes.

What a hold costs: the held base is all of Fedora as it was on that day, not
only its kernel, so Fedora updates (security fixes included) wait until the
hold lifts. Only this repository's own layers keep moving. That is why the
hold is limited to 90 days (`KERNEL_HOLD_MAX_DAYS`), an owner decision; input
resolution and the scheduled gate's window check read that one constant. With
no qualifying base in that window, upstream or copied, the run fails, as
every run did before holds existed.

A lock-file replay is never held: it rebuilds exactly the base it names.
Promotion refuses a held candidate whose base is older than `latest`'s (see
"Promotion And Signing").

### 2. Shared Akmods Cache Reuse Or Rebuild

The workflow checks whether the shared cache image already contains a matching
`kmod-zfs-<kernel_release>-<zfs_version>-...rpm` for the supported primary
kernel **and** the exact OpenZFS patch version resolved for this run (see
[`ci_tools/zfs_release.py`](../ci_tools/zfs_release.py)), **and** that the
cache is signed by this repo's own cosign key. Matching on the minor line
alone (for example any `2.4.*`) used to let a cache built for an older patch
on that line silently satisfy a newer one, so a new OpenZFS patch release
never actually forced a rebuild as long as the kernel and line stayed the
same.

The repo's policy is:

1. detect every installed kernel in the base image for visibility
2. choose the newest detected kernel as the supported primary kernel
3. require ZFS support only for that supported primary kernel, at the exact resolved patch version
4. use image rollback, not older bundled kernels in the same image, as the recovery path

That check now does one direct inspection path:

1. copy the shared cache image into a local Open Container Initiative (OCI) layout
2. unpack its filesystem layers
3. check whether the extracted RPM tree contains a matching `kmod-zfs` package for the supported primary kernel at the exact resolved ZFS version
4. only once that matches, verify the cache image's cosign signature against
   the committed `cosign.pub` (see
   [`ci_tools/check_akmods_cache.py`](../ci_tools/check_akmods_cache.py)'s
   `cosign_verify` call)

The signature check exists because this cache is a real supply-chain input,
not just build-time infrastructure: `main`'s workflow holds `packages: write`
and can rebuild and republish this same shared tag, so a matching filename
alone does not prove who produced the content being reused. A cache that
matches the kernel and ZFS version but fails signature verification is
treated the same as a cache miss. Only `main` runs may rebuild and republish
this cache: pull request runs use the read-only `prepare-validation-build`
step, which has no rebuild path at all, holds only `packages: read`, and fails
with an explanation instead. The signing key lives in a `main`-restricted
environment pull request runs cannot reach, so anything they published would
be unsigned and rejected by every later consumer anyway. When a `main` run does rebuild,
a dedicated `sign-akmods-cache` job (in `build.yml`, running in the
`production-signing` environment) signs the freshly published digest, reusing
`ci_tools/sign_image.py` unchanged.

One environment detail worth knowing: this signature check runs inside the
same `ghcr.io/ublue-os/devcontainer` container as the rest of the akmods job,
which ships its own preinstalled cosign (currently v2.4.1) rather than the
v3.1.6 this repo installs elsewhere via `install-signing-tools`. The
`cosign_verify` helper deliberately does not pass `--new-bundle-format=false`
(a flag v2.4.1 does not recognize at all) because both versions verify this
repo's legacy-format signatures correctly without it -- verified directly
against a real signed image before relying on it. `build-pr.yml`'s validation
job does not run inside that container, so it installs cosign explicitly via
`install-signing-tools` instead.

This job has no `docker/login-action` step, so `cosign_verify` has to supply
the GHCR credential itself. It does that through `DOCKER_CONFIG`, pointed at a
`0600` auth file that `ci_tools/common.py`'s `registry_auth_dir` writes for the
duration of that one command -- not through `--registry-username` /
`--registry-password`, which would put the token in `/proc/<pid>/cmdline` for
every other process on the runner to read. `skopeo_inspect_json` and
`skopeo_copy` use the same file via `--authfile`. See gotcha 6 in
[`docs/signing-and-bootc.md`](signing-and-bootc.md). Both cosign versions above
read `DOCKER_CONFIG` -- verified directly with cosign v2.4.1 and v3.1.3 (one
patch ahead of v3.1.2, the pin when this was checked, same release line)
against this repo's signed akmods image, including the negative case where a
wrong credential in the file is denied rather than silently falling back to an
anonymous pull.

Even when the shared cache is reusable, the workflows still clone the resolved
`Danathar/akmods` commit once per run.

Why:

1. a stale akmods ref can hide for a while if the workflow keeps reusing an older shared cache
2. cloning the resolved ref is the cheapest way to prove that the configured commit SHA
   still exists in the configured fork
3. this keeps branch, pull request, push, and schedule paths honest with each other

The akmods source commit is chosen by a cascade (see [`docs/akmods-fork-maintenance.md`](./akmods-fork-maintenance.md)):

1. explicit env override (`AKMODS_UPSTREAM_REF`)
2. non-empty pin in `ci/defaults.json`
3. floating `AKMODS_UPSTREAM_TRACK` ref resolved via `git ls-remote` on every run

The default is (3), so the build self-heals once upstream catches up after a transient incompatibility.

If yes:

- reuse the cache

If no:

1. clone the resolved `Danathar/akmods` fork commit
2. point its target output to `ghcr.io/<owner>/zfs-kinoite-complex-akmods`
3. build the shared cache image for the supported primary kernel
4. pin the freshly published `main-<fedora>` tag to a digest, then run
   `check-akmods-cache` in strict mode (`REQUIRE_MATCH=true`) against that
   digest, passed as `AKMODS_IMAGE_PINNED`, so the check never re-reads the
   mutable tag. It fails the run unless that digest carries a `kmod-zfs` for
   the primary kernel at the resolved ZFS version. It does not check the
   signature: nothing has signed the new cache yet. The `sign-akmods-cache`
   job signs that digest, and `promote-stable` waits for it. The pin itself is
   refused unless that digest's amd64 config hashes to the local image ID the
   build recorded before pushing (`AKMODS_BUILT_IMAGE_ID`), so an image another
   run pushed to the shared tag in between is never pinned or signed

Important design change:

- this repo no longer patches the cloned akmods `Justfile` at runtime
- the repo-specific publish-name logic now lives in the `Danathar/akmods`
  fork commit itself
- that keeps the runtime clone step boring: clone, check out the exact commit, verify the commit SHA, stop

Plain-language summary of how the akmods source is selected:

1. the source repository is still the configured fork, `Danathar/akmods`
2. `ci/defaults.json` *can* pin one exact commit via `AKMODS_UPSTREAM_REF`, but that
   field is **empty by default**, so the normal mode is floating: `AKMODS_UPSTREAM_TRACK`
   (default `main`) is resolved with `git ls-remote` at the start of every run
3. whichever commit that resolves to is then treated as fixed for the rest of the run —
   the workflow clones exactly that SHA into `/tmp/akmods` and verifies it
4. so pushing new commits to that fork **does** affect this repo without any edit here.
   The next run resolves the new SHA immediately; that new fork code only builds the
   shipped modules at the next akmods cache rebuild, since a reused cache is not rebuilt

See [`docs/akmods-fork-maintenance.md`](./akmods-fork-maintenance.md) for the full
resolution cascade, when to set a temporary pin, and the provenance caveat that follows
from point 4.

### 3. Native Final Image Build

The final image is defined by the repository root [`Containerfile`](../Containerfile).

It does five important things:

1. starts from the pinned `BASE_IMAGE`
2. imports Homebrew from the `ublue-os/brew` payload because Fedora Kinoite does not ship it; CI pins this payload too, passing the digest-pinned `DEFAULT_BREW_IMAGE` from `ci/defaults.json` as `BREW_IMAGE` and recording it in the `org.zfs-kinoite-complex.brew-image` label
3. runs [`build_files/check-brew-payload-inventory.sh`](../build_files/check-brew-payload-inventory.sh) against that payload **before** copying it in
4. runs [`build_files/build-image.sh`](../build_files/build-image.sh)
5. runs `bootc container lint`

The buildah invocation uses Docker v2s2 manifest format (`--format docker`)
rather than OCI image manifests. The reason recorded for that flag is that host
update tooling (`bootc upgrade` on booted machines) works more reliably with the
Docker format, but the flag only shapes the local image. The rechunk step below
replaces that image with one loaded from an OCI archive, and nothing later
converts it back, so every published image has an OCI manifest. The images
sampled from the registry on 2026-11-06 all did.

`check-brew-payload-inventory.sh` compares the brew payload's complete file list against
[`build_files/brew-payload.manifest`](../build_files/brew-payload.manifest) and fails the
build on any difference. `ci/defaults.json` pins which payload arrives, which makes it
reproducible but not reviewed: what a person sees when that pin is bumped is a 64-hex
digest, and reading what came with it means unpacking layers out of a registry. The
manifest is what somebody read, one path per line with a note on why each is allowed; the
check compares it against what actually landed and stops the build on any difference, so a
bump cannot add a file to the signed image without a person putting a line in that file. It
compares paths and not hashes on purpose — the 154MB tarball's bytes change on every
upstream release, and a check that fires every time is a check that gets skipped, whereas a
new *path* is new surface. It counts every non-directory entry rather than just regular
files and symlinks, because `COPY --from=brew` will carry a FIFO, a socket or a device node
into `/` just as happily. The payload is bind-mounted from the `brew` stage rather than
copied a second time, so reading a list of names costs the image nothing.

It is its own `RUN`, above `COPY --from=brew /system_files /`, rather than the first
function in `build-image.sh`, and that ordering is load-bearing. `build-image.sh` runs
*after* the copy, so a check written there would walk the payload using a shell and a
`find`, `sed` and `grep` the payload itself is in a position to have replaced — a payload
shipping `usr/bin/find` or `bin/sh` supplies the checker that is supposed to report it.
Above the copy, every tool comes from the Fedora base image and the payload is still
confined to a bind mount.

`build-image.sh` then:

1. installs the committed `cosign.pub` public key into the image trust-material path
2. enables brew setup/update services via `systemctl preset`
3. removes the brew payload's own login-shell fragments, installs
   [`files/etc/profile.d/brew-path.sh`](../files/etc/profile.d/brew-path.sh) in their place, and
   fails the build if the payload ever ships another one
4. installs a `PrivateTmp=yes` drop-in for `brew-setup.service`, and fails the build if
   that unit ever stages somewhere the drop-in does not contain
5. keeps Distrobox from the upstream Fedora Kinoite image
6. runs the ZFS install helper against the resolved akmods cache image reference
7. writes repository-specific signing policy for `ghcr.io/danathar/zfs-kinoite-complex`
8. installs the local `tmpfiles.d` declaration needed for `bootc container lint`
9. removes build-only runtime/container state

The inventory runs ahead of all of it because steps 2, 3 and 4 act on that payload: an
unknown file should stop the build before anything enables or reads a unit that came with
it.

Steps 3 and 4 stay as they are rather than folding into the inventory: the manifest says a
file is known, not that its contents are still what they were, and those two read inside
two of the files it lists. They read the image root rather than the bind mount, which is
also why they stay on this side of the copy.

Step 3 is a trust boundary, not tidying. `brew-setup.service` ends with
`chown -R 1000:1000 /home/linuxbrew`, so the Homebrew prefix is owned by the
desktop user on every booted machine, and the fragments the payload ships in
`/etc/profile.d` and the fish vendor directory `eval` and source code out of
that prefix in every login shell — root's included. The replacement puts the
prefix on `PATH` for the account that owns it and executes nothing from it, so
`brew` still works for that user and no login shell runs user-writable code as
root. The sweep is at build time because which files arrive in
`COPY --from=brew /system_files /` is a property of an image this repository
does not build.

Step 4 closes the other half of that boundary: how the prefix gets there.
`brew-setup.service` stages a 154MB tarball through the fixed path
`/tmp/homebrew` as root — `mkdir -p`, then `tar -C`, then
`cp -R -n /tmp/homebrew/… /home/linuxbrew`, then the `chown`. On a booted system
`/tmp` is a world-writable tmpfs and `mkdir -p` exits 0 on an existing symlink
rather than replacing it, so an account that creates that name first has root
extract through its symlink and has its own extra files copied into the prefix
UID 1000 then owns — which `brew-update.timer` runs as `User=1000` ten minutes
after boot. The drop-in gives the unit its own `/tmp` and `/var/tmp` instead of
restating upstream's `ExecStart=` chain, which a payload bump would silently
outdate; `/home/linuxbrew` is outside both, so the payload still lands where it
should. The accompanying check fails the build if a future payload stages
outside those two directories, where `PrivateTmp=` would no longer contain it.

There is no explicit `ostree container commit` step: the `RUN bootc container
lint` that follows performs the image validation/finalization needed by this
native bootc build, so a separate commit step is redundant.

For future Fedora package additions during image composition, use
`dnf5 -y install ...` in the container build. Distrobox does not need a local
install step here because Kinoite already includes it.

The signing-policy step is now a pure Python helper:

- [`files/scripts/configure_signing_policy.py`](../files/scripts/configure_signing_policy.py)

That removed the earlier shell script that embedded an inline Python block just
to write `policy.json`.

Fedora-version handling is intentionally dynamic here:

1. workflow runs normally pass a digest-pinned `AKMODS_IMAGE` build argument
2. local builds can rely on `AKMODS_IMAGE_TEMPLATE` instead
3. the helper fills in `{fedora}` by asking the selected base image which Fedora
   major version it is based on
4. that keeps the root `Containerfile` from hard-coding `43`, `44`, or any
   other future Fedora major version into its local-build fallback

#### Content-Based Layering With Chunkah

After `bootc container lint` passes, the workflow (not the `Containerfile`)
re-layers the locally built image with
[Chunkah](https://github.com/coreos/chunkah), meaning it re-splits the same
filesystem content into content-addressed layers instead of the layers
buildah produced. Chunkah does not add, remove, or change any file inside the
image; it only changes which layer each byte range lives in, so unrelated
future updates can reuse layers whose content has not changed instead of
re-pulling whole files that happen to share a layer with something that did
change.

This lives outside the `Containerfile` because it operates on the already-built
local image, between the build and the point where that image is pushed and
signed:

1. [`.github/actions/prepare-rechunk-host`](../.github/actions/prepare-rechunk-host/action.yml)
   runs at the top of each build job, before `build-native-image`, and prepares
   two things a default GitHub-hosted runner does not provide:
   - a version-matched `crun`/`buildah`/`podman`/`skopeo` set, installed
     unconditionally from Ubuntu's `resolute` apt suite; podman before 5
     silently drops Chunkah's layer annotations on push. The install is
     unconditional on purpose, and the step
     asserts podman `>= 5` after installing, so a regression in the suite
     fails the build. That floor does not make the annotations survive here:
     a check of the registry on 2026-11-06 found none on any layer of the
     published images sampled, for a reason not yet known. Updates reuse chunks
     by layer digest, and consecutive images still shared most of their layers.
   - container storage relocated onto the runner's larger `/mnt` disk, because
     rechunking briefly needs two unpacked copies of the image in storage at once
2. [`.github/actions/rechunk-native-image`](../.github/actions/rechunk-native-image/action.yml)
   runs after `build-native-image` and before `publish-native-image`. It rechunks
   the local image via `podman run --mount=type=image` against the Chunkah
   container, buffers the compressed result to an OCI archive on `/`, prunes all
   local container storage, then loads the archive with its temp directory
   pointed at `/mnt` -- so neither disk ever has to hold two unpacked copies of
   the image at once -- and finally re-tags the rechunked result back onto the
   same local tag `publish-native-image` expects.
3. `sign-candidate-image`'s last step copies the signed digest to the
   candidate tag with `skopeo copy --preserve-digests`, so that copy cannot
   silently re-encode the manifest and move off the digest the signature covers.
   `ci_tools/promote_stable.py`'s later `latest`/audit-tag copies already used
   `--preserve-digests` for the same reason.

The Chunkah container image (currently `v0.7.1`) is both version- and
digest-pinned as the `chunkah_image` input default inside
`rechunk-native-image/action.yml`, tracked by a Renovate custom manager in the
root [`renovate.json`](../renovate.json) whose regex captures both
`currentValue` and `currentDigest`. It is digest-pinned, not just
version-pinned, because this step rewrites the locally built image
immediately before it is pushed and signed -- a moved tag under the same
version would let unreviewed content in right before this repo's own
key signs it. Renovate owns essentially every other version bump in this
repo, including the GitHub Actions commit-SHA pins used throughout
`.github/actions/` and `.github/workflows/`, the `ruff` version pinned for CI
linting, and the OpenZFS minor release line in
[`ci/defaults.json`](../ci/defaults.json).

There is one deliberate exception. `ublue-os/remove-unwanted-software` in
[`prepare-rechunk-host/action.yml`](../.github/actions/prepare-rechunk-host/action.yml)
is pinned to a commit that upstream has not tagged (it merges their "v10" work,
but their tags still stop at `v9`), so there is no released version for
Renovate to anchor to and it does not appear in the dependency dashboard.
Do not "fix" this by adding a `# v10` comment. No such tag exists, so Renovate
would not find the declared version in the registry at all. It would not
propose anything: rolling back to `v9` in that situation requires
`rollbackPrs`, which defaults to `false` and is not enabled by this repo's
presets, and there is no version above `v10` to offer either. The annotation
would therefore be silently inert *and* untrue — strictly worse than the
current honest absence, because a future reader would see a version comment
and reasonably assume the pin is tracked.

The pin is an immutable SHA, so nothing drifts; the only cost is not being told
when upstream finally tags a release. Revisit when they do — at that point the
correct fix is to repin to the tagged commit and add the matching comment,
not to annotate the existing SHA.

### 4. Primary-Kernel ZFS Install Logic

This repo no longer tries to keep every bundled kernel inside the current image
ZFS-ready.

Instead, the helper does this:

1. inspect every kernel directory under `/lib/modules`
2. choose the newest detected kernel as the supported primary kernel
3. require one matching `kmod-zfs` RPM for that kernel
4. install ZFS userspace RPMs and that one primary `kmod-zfs` through `dnf5`
5. run `depmod -a <kernel>` for the supported primary kernel
6. fail the build if that supported kernel does not end up with a `zfs.ko` module (the check accepts uncompressed `zfs.ko` as well as Fedora's compressed forms `zfs.ko.xz` and `zfs.ko.zst`)

Why this is the chosen tradeoff:

1. the intended safety rule is "do not publish a new image unless the kernel it is expected to boot first has working ZFS"
2. if a deployed image still proves bad, the recovery path is rollback to the previous image
3. that makes support for older bundled kernels inside the current image optional rather than required
4. dropping that broader guarantee removes a large amount of build and compose complexity

Consequence:

- if the current image contains an older bundled kernel and someone boots that older kernel directly, ZFS is not guaranteed to work there
- the documented recovery path is to roll back the image instead

### Retired Design Note: The Older Multi-Kernel Fallback System

Earlier versions of this project used a more complex design.

That older design worked like this:

1. inspect every detected kernel in the base image
2. build kernel-module payloads for every detected kernel
3. merge those payloads back into one shared akmods cache image
4. install one `kmod-zfs` package normally through `rpm-ostree`
5. unpack the remaining kernel-module payloads directly into the image root
6. run `depmod` for every detected kernel

Why it existed:

1. some upstream base images exposed more than one installed kernel under `/lib/modules`
2. the older design tried to guarantee that ZFS would still work even if someone booted an older bundled kernel from the current image
3. that was a stronger guarantee than simple image rollback

Why this repo no longer uses that design:

1. the stated operator goal is simpler: do not publish a new image unless the primary kernel has matching ZFS support
2. if a deployed image still proves bad, the documented answer is to roll back to the previous image and stay there
3. once rollback became the chosen recovery model, supporting every bundled kernel inside the current image stopped being necessary
4. most of the remaining pipeline complexity lived in that broader guarantee

What was intentionally given up:

1. booting an older bundled kernel from the current image is no longer treated as a supported ZFS recovery path
2. the supported recovery path is now image rollback to the previous known-good image

### 5. Promotion And Signing

Publication signs the candidate digest before any user-facing tag is moved.

The publish action, in `build-candidate-image`, which holds no signing key:

1. pushes a transient `*-unsigned-<run_id>` tag
2. reports the digest podman stored for it

Then `sign-candidate-image`, the job that holds the key and runs only
code-owned code, with signing itself done by `python3 -I ci_tools/sign_image.py`:

1. confirms the transient tag resolves to that digest
2. signs and verifies that digest
3. copies the signed digest to the requested candidate tag

Nothing the build job runs needs the owner's approval, so the signing job takes
only the digest and the Fedora version from it. It works out the repository and
both tags from `ci/defaults.json`, the commit and the run.

The `*-unsigned-<run_id>` tag stays on the signed digest afterwards;
`prune-registry.yml` removes it, and other throwaway tags, after two weeks.

Promotion is a separate job.

It:

1. resolves the candidate tag digest
2. refuses to go on if that is not the digest `sign-candidate-image` signed in
   this run
3. re-verifies that digest's cosign signature against the committed `cosign.pub`
4. refuses to go on if a newer run has already promoted, that is if any
   `stable-<run>-<sha>` tag carries a higher run number than this run's
5. refuses to go on if this run's own `stable-<run>-<sha>` tag already holds
   another digest
6. refuses a held candidate (one with a `kernel-held-from` label) built on an
   older base than `latest`, compared by the `org.opencontainers.image.version`
   both inherit from their base
7. refuses a candidate on an older OpenZFS line than `latest`, compared by the
   line of each image's `zfs-version` label
8. copies that digest to `stable-<run>-<sha>` (the immutable audit tag)
9. copies that digest to `latest`
10. when the candidate is on a newer OpenZFS line than the previous `latest`,
   writes that notice to the run log and step summary

Step 2 exists because the candidate tag carries no run id, so every run of one
commit and Fedora version moves the same tag. A later run of the same commit
that does not promote can sign a new image under it, and re-running the earlier
run's failed promotion would then publish that image. "Re-run failed jobs" keeps
the outputs of jobs that already succeeded, so the re-run still compares against
the digest its own run signed. If this check refuses, neither tag moves.

Step 3 is deliberately redundant with the signing that already happened during
candidate publication. Promotion runs as a separate job on a fresh runner, and
it is the step that actually points `latest` at a digest, so it verifies
locally rather than inferring from an earlier job that the digest it is about
to promote is signed. It verifies with the same committed public key that is
baked into the image and enforced by booted systems, so a key mismatch or a
missing signature fails in CI instead of at a user's next `bootc upgrade`. If
verification fails, neither tag moves.

Step 4 exists because re-running an old, finished workflow run keeps that run's
number, and the `concurrency` cancel only stops runs that are still in
progress. Without it, a re-run of an older build would move `latest` back to an
older image, which may not be able to import pools whose features a newer image
enabled. This check allows a re-run of the same run (step 2 still applies); a
deliberate rollback is a new run, which gets a higher number. If this check
refuses, neither tag moves.

Step 5 covers that allowed re-run. "Re-run failed jobs" promotes the digest the
run already signed, so it can finish a promotion that stopped between the two
copies. "Re-run all jobs" builds a new image under the same run number, and
promoting it would take the audit tag off the image already published. If this
check refuses, neither tag moves.

Step 7 exists because input resolution never selects an older OpenZFS line than
`latest` runs, but a lock-file replay keeps its locked version and a manual
dispatch promotes by default, so a replay of an old lock could otherwise move
users back to an older line. With no `latest` it promotes. With a `latest`
whose `zfs-version` label is missing or unreadable, it promotes only when the
candidate's line is not older than the configured `DEFAULT_ZFS_MINOR_VERSION`,
and says so in the run log. A candidate without a readable `zfs-version` label
is refused. Like step 4, a refusal moves neither tag.

Audit-before-`latest` is deliberate: `build.yml` cancels an in-progress
promotion when a newer push starts a fresh run (see the workflow's
`concurrency` block), so if the job is cancelled between the two copies, an
audit record with no `latest` move is a safer partial state than a moved
`latest` with no audit record. Each copy uses skopeo's `--preserve-digests`
and `--multi-arch=all`, and is followed by inspecting the destination tag to
confirm it resolved to the exact candidate digest — this keeps the copy
fail-closed if a future manifest-list image or a change in skopeo's
conversion behavior would otherwise change the digest silently.

It does not sign `latest` again. Cosign signatures are tied to the digest, so
the candidate signature carries over when `latest` resolves to the same digest.

Because candidate and stable tags are in the same repository, the trust model is simpler:

- no second image path under `ghcr.io`
- no stable-vs-candidate policy drift
- no host-side repair script to normalize two repository names

The signer uses legacy cosign registry attachments because the bootc policy path
used here discovers signatures through containers/image
`use-sigstore-attachments`. See
[`docs/signing-and-bootc.md`](./signing-and-bootc.md) for the detailed signing
model and the cosign v3 compatibility flags.

## Operational Model

1. `build.yml`: candidate-first build and promotion
   - the workflow now uses small Python helpers for registry-context export and
     candidate-tag generation instead of inline shell snippets
   - scheduled runs are gated on the upstream base image advancing; see "0. Scheduled-Build
     Gate" above. Push and manual runs always build
2. `build-pr.yml`: read-only validation inputs plus no-push build
3. `test.yml`: Python unit tests for repository-owned CI helpers and image-build helpers
4. `akmods-failure-triage.yml`: `workflow_run` visibility workflow that opens, updates, and closes sticky akmods failure issues, and re-runs the failed pull request builds once a failure clears or a green build republishes the shared akmods cache
   - failed shared-akmods builds upload `akmods-failure.json` before the job exits;
     so does a preflight gate or a resolve step that could not read an OpenZFS
     `META` file, which is the one payload that exists without an akmods build
     having run
   - `upstream-compat` marks known ZFS/kernel compatibility failures; the build
     still fails and `latest` is not promoted
   - `zfs-metadata` marks a failed read of an OpenZFS `META` file while choosing
     the release; the run stays red and the next run tries again
   - when OpenZFS configure metadata shows `ZFS_META_KVER_MAX` below the
     resolved base-image kernel, the job summary and sticky payload call out
     that this is an intentional fail-closed protection
   - after a promoted build on a newer OpenZFS line than the previous `:latest`,
     it opens or updates one informational `OpenZFS moved from X to Y` issue
     (`zfs-line-notice`, see "Choosing The OpenZFS Release" above). Its steps run
     after the badge publish and are `continue-on-error`, so a failure in the notice
     never skips the badges or fails the job

## Design Principles

1. keep stable on the last known-good build when candidate fails
2. keep the final image repo single-path and boring
3. keep the shared akmods cache explicit and inspectable
4. pin run inputs so `latest` drift does not change behavior mid-run
5. keep the supported-kernel logic in Python, not inline workflow shell
6. keep workflow defaults in one checked-in file instead of copying them across YAML files

One unavoidable exception exists:

- GitHub resolves `jobs.<job>.container.image` before any step can run
- because of that, the akmods job in `build.yml` still carries one literal
  fallback build-container ref next to the checked-in defaults file
- there is deliberately no `workflow_dispatch` override for it: a free-text
  image for a privileged job cannot be made safe, so changing the build
  container is a reviewed edit to `ci/defaults.json` plus that literal
- every later step reads the checked-in defaults instead of repeating them
