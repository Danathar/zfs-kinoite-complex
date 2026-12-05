# zfs-kinoite-complex Glossary

This page defines terms used across this repository's docs and workflow comments.

## Core Terms

- `CI`: continuous integration. In this repo, that means the GitHub Actions workflow runs in `.github/workflows`.
- `CD`: continuous delivery or continuous deployment. In this repo, the publishing and promotion steps in the `main` workflow are the closest thing to CD.
- `candidate`: test tag built first on `main` before promotion moves `latest`.
- `stable`: the normal user-facing tag, `latest`.
- `stable signal` / `stable-signal image`: the upstream image (`quay.io/fedora-ostree-desktops/kinoite:44` by default) used as one of two cadence signals for scheduled builds. When its digest, and the current resolved `zfs_version`, both match what is recorded on the last promoted image, and `main` has no commit since the one `:latest` was built from that changes a path a push would build for (the unshipped-commit check), the scheduled workflow run skips instead of rebuilding; if any of the three has moved, it builds. It should always name the same image as `DEFAULT_BASE_IMAGE`, so the gate watches the image the build actually consumes.
- `audit tag`: immutable stable tag written during promotion so one published snapshot can be referenced later.
- `artifact`: a saved output file from a workflow run that you can inspect or reuse later.
- `manifest`: a structured data file that records what a run produced or which exact inputs it used.
- `checked-in defaults`: version-controlled default values stored in this repo, here in `ci/defaults.json`, instead of being copied into several workflow files.
- `fork`: a copy of another repository under a different GitHub account or organization. In this repo, `Danathar/akmods` is the fork used as the akmods source repository.
- `workflow`: one named GitHub Actions automation file.
- `workflow run`: one execution of a GitHub Actions workflow from start to finish.
- `pipeline`: the ordered set of jobs/steps in one workflow run.
- `composite action`: a local reusable GitHub Action made from several smaller steps. This repo uses them to keep the workflow files shorter without moving logic out of version control.
- `build context`: the set of local files available to the container build.
- `Fedora stream` / `kernel stream`: the ongoing flow of new kernel releases over time.
- `tag`: a human-readable image label like `latest` or `candidate-deadbee-43`.
- `image ref`: text that points to a container image, usually `name:tag` or `name@sha256:digest`.
- `digest`: an immutable hash that identifies one exact image content snapshot.
- `GHCR`: GitHub Container Registry, the image registry behind `ghcr.io`.
- `image owner portion`: the owner or organization part of an image path, for example `danathar` in `ghcr.io/danathar/zfs-kinoite-complex`.
- `rebase` / `rebasing`: switching your installed OS image source to a different container image ref.
- `floating ref`: a tag-based ref such as `:latest` that can point to different content later.
- `pinned commit`: one exact Git commit SHA recorded on purpose so a build uses that exact source version and not whatever a branch tip points to later.
- `SHA`: short name for the long hash-like identifier Git uses for a commit object. In this repo, "pinned commit SHA" just means "the exact commit ID we want to build from."
- `digest-pinned ref`: an exact image pointer like `name@sha256:...`; it does not move unless you change the digest.
- `temporary checkout`: a short-lived local clone created only for the current CI run. In this repo, the akmods fork is cloned into `/tmp/akmods` and thrown away after the job ends.
- `signature`: cryptographic proof that an image digest was signed by a trusted key.
- `sigstore attachment`: the registry artifact where tools like cosign store image signatures in the legacy attachment layout used by containers/image policy checks.
- `OCI referrer`: newer registry mechanism for attaching related artifacts, including newer cosign bundle signatures, to an image digest.
- `Sigstore bundle`: newer Sigstore format that packages signature material and verification metadata together.
- `containers/image`: shared container-image library used by tools such as skopeo, podman, buildah, and bootc for image transport and policy checks.
- `stop instead of guessing`: if a required safety input is missing, stop with an error instead of guessing.
- `out-of-date module` / `out-of-date kmod`: a kernel module built for an older kernel release than the one currently in the base image.
- `hardening`: add safety checks or stricter rules so failures are less likely and easier to catch early.
- `PR`: pull request.
- `VM`: virtual machine.
- `OCI`: Open Container Initiative standards used for container image formats and registries.
- `OCI layout`: a local on-disk directory format for container images. In this repo, cache checks copy an image into that format before unpacking its filesystem layers for inspection.
- `Chunkah`: a tool ([`coreos/chunkah`](https://github.com/coreos/chunkah)) that re-layers an already-built container image into content-addressed chunks. It changes only how the image's filesystem content is split into layers; it does not add, remove, or modify any file.
- `rechunk` / `rechunking`: the act of running Chunkah over a built image. In this repo, rechunking happens after `bootc container lint` and before the image is pushed or signed.
- `content-based layering` / `content-addressed layers`: layers whose boundaries are chosen by the content itself (so unchanged content stays in a reusable layer across builds), instead of layers that simply reflect the order build steps happened to run in.
- `RPM`: Red Hat Package Manager package format. Fedora packages and kernel-module packages in this repo are all RPM files.
- `akmods`: Fedora-style tooling that builds kernel-module RPMs for a specific kernel release. In this repo, the "shared akmods cache image" is the container image that stores those prebuilt ZFS kernel-module RPMs.
- `YAML`: human-readable config format used by GitHub Actions workflows.
- `CLI`: command-line interface.

## Command Glossary

- `gh`: GitHub CLI.
- `skopeo`: reads/copies container images without running them.
- `podman`: builds and runs OCI containers locally.
- `buildah`: lower-level OCI image build tooling used by the GitHub Action in this repo.
- `rpm-ostree`: manages package layering/rebase on atomic Fedora systems like Kinoite.
- `bootc`: tooling for building and switching bootable OCI images.
- `bootc container lint`: validates that a bootc-style container image meets the structural requirements expected by the bootc update system.
- `cosign`: signs and verifies container images.
- `depmod`: regenerates kernel module dependency metadata so the kernel can find newly installed modules at boot time. Used after installing ZFS kernel modules.
- `just`: task runner used by the upstream akmods repository.
- `ostree container commit`: an explicit command that used to finalize package-layering changes inside a container build into the ostree commit format bootc-based systems expect. This repo's `build-image.sh` no longer calls it directly; `bootc container lint` (which the `Containerfile` already runs) performs the validation/finalization needed by this native bootc build.
- `systemctl preset`: applies vendor-supplied preset rules to enable or disable systemd units according to policy files shipped in the image. Used to activate brew services at build time.
- `tmpfiles.d`: systemd's mechanism for declaratively creating, deleting, or cleaning up files and directories at boot or on demand. This repo ships a `tmpfiles.d` entry for `pcp` state directories that ZFS dependencies pull in.
- `yq`: YAML processor used to update the upstream akmods target file.

## Configuration And Environment Variables

### Akmods Inputs

- `AKMODS_IMAGE`: exact shared akmods cache image ref used by the final image build to install ZFS RPMs. In CI this is digest-pinned.
- `AKMODS_IMAGE_TEMPLATE`: fallback cache-image template containing `{fedora}` for local builds that do not pass `AKMODS_IMAGE`.
- `AKMODS_REPO`: GHCR repository name for the shared akmods cache image.
- `AKMODS_UPSTREAM_REPO`: Git URL for the akmods fork this repo builds from.
- `AKMODS_UPSTREAM_REF`: exact akmods source commit or ref override used for a run.
- `AKMODS_UPSTREAM_TRACK`: floating akmods branch or tag resolved to a concrete SHA when no explicit upstream ref is pinned.
- `DEFAULT_AKMODS_REF`: process-level environment override that can force one akmods source ref for a run; it is not wired as a formal workflow-dispatch input.
- `AKMODS_BUILDDIR`: build directory handed to upstream akmods tooling; defaults to `build` under the `temporary checkout`.
- `KCPATH`: override for the directory where upstream akmods tooling expects its kernel RPMs and `cache.json`; by default it is derived from `AKMODS_BUILDDIR`.
- `ZFS_MINOR_VERSION`: OpenZFS minor line (for example `2.4`) that `zfs_version` is resolved on. In a run's outputs and build-input manifest it is the line actually built, which after an automatic move is newer than the configured one; `latest_zfs_minor_version` records the line `:latest` ran before that build. It is not passed to the akmods build: the fork stopped reading it, and gets the exact patch as `ZFS_VERSION` instead.
- `zfs_version`: the exact OpenZFS patch version (for example `2.4.3`) resolved on that line for one run, via [`ci_tools/zfs_release.py`](../ci_tools/zfs_release.py). The scheduled-build gate and the akmods cache-reuse check both compare on this exact value, not the minor line, so a new patch release forces a rebuild instead of being masked by a cache that only matches the line. The CI helpers read this value from the environment as `ZFS_VERSION`.
- `GITHUB_TOKEN` / `GH_TOKEN`: optional token `ci_tools/zfs_release.py` sends to the GitHub API when resolving `zfs_version`; without one the call uses the low unauthenticated rate limit shared by every hosted runner on the same IP.
- `PACKAGE_OWNER`: account that owns the container packages `ci_tools/prune_registry.py` prunes; `prune-registry.yml` sets it to the repository owner.
- `PACKAGES`: space-separated container packages `ci_tools/prune_registry.py` prunes; defaults to the image, its akmods cache and the held-base copies.
- `PRUNE_DELETE`: `true` makes `ci_tools/prune_registry.py` delete what it plans to; anything else is a dry run. `prune-registry.yml` sets it only for a manual dispatch with `delete: true`.
- `DEFAULT_ZFS_MINOR_VERSION`: checked-in default for `ZFS_MINOR_VERSION`, read from `ci/defaults.json` unless the environment overrides it.
- `AKMODS_KERNEL`: kernel flavor value passed to upstream akmods tooling; this repo uses `main`.
- `AKMODS_TARGET`: akmods target name; this repo uses `zfs`.
- `AKMODS_VERSION`: Fedora major version value passed to upstream akmods tooling.
- `AKMODS_DESCRIPTION`: human-readable description written into the akmods publish target config.
- `TMPDIR`: scratch directory the akmods podman commands use. `ci_tools/akmods_build_and_publish.py` points it at the host-backed `/var/lib/containers/akmods-tmp` while they run, then restores the previous value and removes that directory.

### Image Build Inputs

- `BASE_IMAGE`: base Fedora Kinoite image ref passed to the root `Containerfile`.
- `BREW_IMAGE`: Homebrew payload OCI image ref passed to the root `Containerfile`. CI passes the digest-pinned `DEFAULT_BREW_IMAGE` from `ci/defaults.json`; the `Containerfile` default is a local-build convenience only.
- `IMAGE_REPO`: final OS image repository path used when writing signing policy. In `build.yml`'s two signing jobs it is the `ghcr.io/<owner>/<name>` repository `ci_tools/sign_image.py` signs in, built from `ci/defaults.json` and the repository owner, never taken from a build job.
- `SIGNING_KEY_FILENAME`: public-key filename installed into the image for future signature verification.
- `DEFAULT_BASE_IMAGE`: checked-in default for the base image ref, read from `ci/defaults.json` unless the environment overrides it.
- `DEFAULT_BREW_IMAGE`: checked-in default for the Homebrew payload image ref, read from `ci/defaults.json` unless the environment overrides it.
- `STABLE_SIGNAL_IMAGE`: the image the scheduled-build gate watches as its `stable signal`; the checked-in value is the same ref as `DEFAULT_BASE_IMAGE`.

### Resolved Run Inputs

- `FEDORA_VERSION`: Fedora major version resolved from the selected base image.
- `KERNEL_RELEASE`: newest detected kernel release, treated as the supported primary kernel.
- `DETECTED_KERNEL_RELEASES`: space-separated list of every kernel release found in the base image.
- `BASE_IMAGE_REF`: base image ref before digest pinning.
- `BASE_IMAGE_NAME`: base image repository name without the selected tag.
- `BASE_IMAGE_TAG`: tag selected from the base image stream for this run.
- `BASE_IMAGE_PINNED`: digest-pinned base image ref used for the build.
- `BASE_IMAGE_DIGEST`: digest portion of the selected base image.
- `BUILD_CONTAINER_REF`: build-container image ref before digest pinning.
- `BUILD_CONTAINER_PINNED`: digest-pinned build-container ref used by the akmods job.
- `BUILD_CONTAINER_DIGEST`: digest portion of the selected build-container image.
- `BREW_IMAGE_REF`: Homebrew payload image ref before digest pinning.
- `BREW_IMAGE_PINNED`: digest-pinned Homebrew payload ref passed into the image build.
- `BREW_IMAGE_DIGEST`: digest portion of the selected Homebrew payload image.

### Signing And Registry

- `SIGNING_SECRET`: repository secret containing the cosign private key.
- `COSIGN_PRIVATE_KEY`: environment variable used by the signing helper to pass the private key to cosign.
- `COSIGN_PASSWORD`: password for an encrypted cosign private key; empty (the default) means the key is unencrypted.
- `COSIGN_PUBLIC_KEY_PATH`: overrides the public key file used for signature verification; empty (the default) uses the committed `cosign.pub`.
- `REGISTRY_ACTOR`: GitHub actor used as the registry username.
- `REGISTRY_TOKEN`: token used for GHCR authentication in helper commands.
- `REGISTRY_USER`: workflow-local registry username used by the Docker login step.
- `REGISTRY_PASSWORD`: workflow-local registry password or token used by the Docker login step.
- `IMAGE_ORG`: normalized image-owner portion used in GHCR paths.
- `IMAGE_REGISTRY`: GHCR registry path for this owner, `ghcr.io/` followed by `IMAGE_ORG`. Exported by the same helper call that exports `IMAGE_ORG`.
- `IMAGE_NAME`: final OS image repository name.
- `IMAGE_TAG`: image tag being pushed or promoted.
- `HAS_SIGNING_SECRET`: workflow-local boolean that records whether `SIGNING_SECRET` is configured.
- `CANDIDATE_DIGEST`: digest `sign-candidate-image` signed in this run, passed to `promote-stable`, which refuses when the candidate tag no longer resolves to it.
- `IMAGE_DIGEST`: digest of the image being signed. `ci_tools/sign_image.py` signs exactly this digest and never resolves a tag, because a tag another run can republish could have moved meanwhile.

### Workflow Control And Audit

- `USE_INPUT_LOCK`: whether input-lock replay mode is enabled.
- `LOCK_FILE`: input-lock path passed into the resolver.
- `LOCK_FILE_PATH`: input-lock path recorded in the build-inputs manifest.
- `KERNEL_HELD_FROM`: the newest base image's kernel when input resolution held the run on an older base because OpenZFS does not support that kernel yet; empty otherwise. Recorded in the build-inputs manifest as `kernel_held_from` and on the image as the `org.zfs-kinoite-complex.kernel-held-from` label (see "Kernel Hold" in [`architecture-overview.md`](./architecture-overview.md)).
- `GATE_REASON`: the scheduled-build gate's reason for this run (for example `kernel-held-copy-missing`), passed to the held-base copy step so it can tell when the gate said the copy was missing but this job's token finds it already readable; `not-schedule-event` for a push or a manual run, which have no copy check.
- `GATE_COPY_REF`: the copy of `:latest`'s held base that the gate checked when it said `kernel-held-copy-missing`, empty for any other reason. The copy step fails the run only when the copy it keeps is this same one and it already existed, and skips the check on a re-run (`GITHUB_RUN_ATTEMPT` above 1).
- `LATEST_ZFS_MINOR_VERSION`: the OpenZFS line (for example `2.4`) this repository's `:latest` ran before the run, read from its `org.zfs-kinoite-complex.zfs-version` label by input resolution; empty when it could not be told. Recorded in the build-inputs manifest as `latest_zfs_minor_version`, which `akmods-failure-triage.yml` compares with `zfs_minor_version` to open the "OpenZFS moved" notice after a promoted build moved to a newer line (see "Choosing The OpenZFS Release" in [`architecture-overview.md`](./architecture-overview.md)).
- `AKMODS_FAILURE_LOG`: path to the captured log used for failure classification: the akmods build log, or `artifacts/zfs-selection.log` when the preflight gate or the resolve step failed.
- `AKMODS_FAILURE_ONLY_KIND`: when set, the one failure kind the classifier reports (`zfs-metadata` for the gate and the resolve step); a failure of any other kind writes no payload. Unset for the akmods build.
- `ZFS_VERSION_LOCKED`: `true` when a lock file replay pinned the OpenZFS version, passed to the manifest writer, which records it as `zfs_version_locked`. The "OpenZFS moved from X to Y" notice says the version came from the lock only then; a replay whose lock names no version selects it live.
- `PROMOTED`: `true` when the run's promote-stable job succeeded, passed to `zfs-line-notice` by the triage workflow; the notice opens only for a promoted build.
- `RUN_URL`: the finished build's run URL, passed to `zfs-line-notice` for the notice's "Promoted by" line.
- `AKMODS_FAILURE_PAYLOAD_PATH`: path where the failure classifier writes the sticky-issue payload.
- `REQUIRE_MATCH`: when `true`, `check-akmods-cache` runs in strict mode after a rebuild, where a cache that does not carry the resolved `ZFS_VERSION` is a failure rather than a "rebuild needed" answer.
- `AKMODS_IMAGE_PINNED`: digest-pinned akmods cache ref that strict mode checks, the one `pin-akmods-cache` published; required when `REQUIRE_MATCH` is `true`, so the check never re-resolves the shared tag.
- `AKMODS_BUILT_IMAGE_ID`: local image ID (the sha256 of the image config) that `akmods-build-and-publish` records between `just build` and `just push` and publishes as the `built_image_id` step output; `pin-akmods-cache` refuses to pin the rebuilt cache unless the amd64 config behind the digest the shared tag resolves to hashes to this value, and refuses when it is empty or not a sha256 ID.
- `WORKFLOW_CONCLUSION`: conclusion of the build workflow run (`success`, `failure`, ...) that the akmods badge writer reports on.
- `BUILD_RAN`: whether that run actually built, so a successful gate-skipped schedule run leaves the akmods badge untouched.
- `FAILURE_PAYLOAD_PATH`: path of the classifier payload the akmods badge writer reads; the file `AKMODS_FAILURE_PAYLOAD_PATH` named when it was written.
- `BUILD_INPUTS_PATH`: path of the run's `build-inputs.json` the akmods badge writer reads, so a green build that held the kernel shows as held rather than in sync.
- `BADGE_OUTPUT_PATH`: path where a badge writer puts its shields.io JSON payload; each writer has its own default under `artifacts/`.
- `BOOT_TEST_IMAGE`: image the boot test boots, by tag or digest; `boot-test.yml` passes `:latest` unless a dispatch names another.
- `BOOT_TEST_WORK`: directory where the boot test writes its check script, VM logs and `result.json`; defaults to `artifacts/boot-test`.
