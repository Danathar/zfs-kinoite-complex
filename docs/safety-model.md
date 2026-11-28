# Safety Model And Recovery Policy

Read this before using `:latest` in a test environment. This repository builds
a testing-only Fedora Kinoite image with an out-of-tree ZFS kernel module; a bad image can
prevent a machine from booting or leave its ZFS pools unavailable.

Unlike `zfs-aurora-complex`, this repository is not used in production. Anyone
forking it or using its artifacts should treat them as test artifacts and
carefully evaluate whether they are suitable for their own machines or pools.

The author tests the image in virtual machines and intends to keep the build
and test pipeline active as images evolve. That testing goal does not change
the production boundary.

## What the image guarantees

The workflow is deliberately candidate-first:

1. resolve and record the Fedora Kinoite base, kernel set, OpenZFS release,
   akmods commit, Homebrew payload image, and cache digest
2. reuse or rebuild a signed akmods cache containing the supported primary
   kernel's `kmod-zfs` package
3. build and sign a candidate image
4. run image validation and promotion checks
5. move `latest` only after the exact signed candidate digest passes

If a candidate fails, the previous `latest` digest remains in place.

When the newest Fedora Kinoite base has a kernel the resolved OpenZFS release
does not support yet, step 1 does not fail. It holds the build on the newest
base from the last 90 days whose kernel OpenZFS does support, records that on
the image (the `org.zfs-kinoite-complex.kernel-held-from` label), and keeps a
"Kernel held" issue open until the hold lifts. Every later step is unchanged.
Because quay.io deletes a dated Kinoite tag after four weeks, a held main
build keeps its own copy of the held base, at the same digest, in the
`zfs-kinoite-complex-held-base` package, and a later held build may stand on
that copy only at the digest its signed `latest` was built on. A held candidate is never promoted over a `latest` on a newer
base. A held image is behind on all of Fedora, not only the kernel, which is
why the hold is limited to 90 days; see "Kernel Hold" in
[`architecture-overview.md`](./architecture-overview.md).

CI does not boot the image or import a real pool before promotion. The
`bootc container lint` check, package/module checks, and signature verification
run inside `build.yml` and stop promotion when they fail, but they are not a
substitute for testing the image on disposable hardware and test pools. The
unit tests are not among those gates: they run in `test.yml`, a separate
workflow that promotion does not wait on (see [`quality.md`](./quality.md)).

After promotion, `boot-test.yml` boots the published `:latest` after every build of `main` in a
throwaway VM on a GitHub runner, logs in over SSH, and checks that the ZFS
packages are installed, the module loaded at boot, and `zpool list` reaches it.
It reports; it does not stop or roll back a promotion, and it creates no pool.

## ZFS userspace and kernel-module versions

`DEFAULT_ZFS_MINOR_VERSION` selects the OpenZFS line used for the akmods build.
The Fedora Kinoite base may already contain ZFS userspace packages, so the
selected line must remain compatible with that base. A successful akmods build
alone does not prove that the final image's package transaction will succeed.

Do not change the ZFS line casually. When changing it, validate both the
akmods cache build and the final image composition before promoting anything.

The build changes the line on its own in one case only: the newest release on
the current line (the newer of `DEFAULT_ZFS_MINOR_VERSION` and the line
`:latest` runs) does not support the newest Kinoite kernel, and a newer line's
`x.y.1` or later release does. It never picks a newer line's `x.y.0`, never goes
back to an older line than `:latest` runs (promotion refuses that too), and
opens an informational "OpenZFS moved" issue when such a build is promoted. A
line change for any other reason, a Renovate bump included, is the owner's
decision. See "Choosing The OpenZFS Release" in
[`architecture-overview.md`](./architecture-overview.md).

The image supports the newest detected kernel as its primary kernel. Older
kernels that happen to remain in the base image are not promised to have a
matching ZFS module; image rollback is the supported recovery path.

## Pool recovery discipline

Do not run `zpool upgrade` merely because `zpool status` reports that newer
features are available. Importing a pool does not enable those features, but
`zpool upgrade` is a one-way compatibility decision. Keep the previous image
available as a rollback target until the new ZFS line and image have been
trusted on the machine. Nothing in this repository runs `zpool upgrade` or
creates pools. After a move to a newer OpenZFS line, existing pools are
untouched, but a pool created from then on gets the new line's features and
will not import on the previous image.

If the new deployment is bad:

```bash
sudo bootc rollback
sudo systemctl reboot
```

After reboot, inspect `bootc status`, verify that the expected deployment is
active, and confirm the pool state before attempting another upgrade.

## Updates and signing

This image does not make a failed candidate user-visible. Scheduled builds are
gated on movement of the Fedora Kinoite base, a newer OpenZFS patch, or a commit
on `main` that `:latest` was not built from and that changes a path a push
would build for; pushes and manual runs build when requested.

Published images and the shared akmods cache must be signed. The private key
belongs in the `production-signing` GitHub Environment as `SIGNING_SECRET`,
with that environment restricted to `main`. The repository contains only the
public verification key, `cosign.pub`.

The workflow also requires the repository owner to configure the relevant
GitHub package permissions, environment protection, and branch settings. Those
settings are external to the files committed here and must be reviewed before
using the image as a production update target.

## Operator checklist

Before switching a machine:

1. read the release notes and workflow result for the exact image digest
2. keep a known-good deployment available for rollback
3. confirm the image signature policy is installed and enforced
4. test ZFS import, `zpool status`, and module loading after reboot
5. do not run `zpool upgrade` until rollback is no longer needed

This is a testing image stream, not a production image and not a Fedora or
OpenZFS support commitment.
