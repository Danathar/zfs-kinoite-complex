---
description: Rebuild with the exact inputs a past run used, for diagnosis
---

Follow [`.github/prompts/replay-a-build.prompt.md`](../../.github/prompts/replay-a-build.prompt.md).

That file is the procedure; do not restate it here. The two things that go
wrong:

- **`zfs_version` left empty in the lock file.** The resolver then chooses
  the version as a fresh run would, against the replayed base's kernel and with
  `:latest`'s line as the floor, so the replay can move to a newer patch or a
  newer OpenZFS line and stop reproducing the original ZFS version.
- **Dispatching with defaults.** `promote_to_stable` defaults to `true`. A
  diagnostic replay left at the default moves `:latest` to an image built for
  diagnosis, which `bootc upgrade` then pulls.

Do not propose the dispatch command for the maintainer to run without
`promote_to_stable=false`, and do not run it yourself: AGENTS.md section 0 rule
6 says registry tags are not an agent's to move.

Run to replay, if given: $ARGUMENTS
