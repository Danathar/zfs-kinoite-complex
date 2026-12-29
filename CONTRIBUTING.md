# Contributing

Read [`AGENTS.md`](./AGENTS.md) section 0 before your first change, and
[`docs/safety-model.md`](./docs/safety-model.md) for what this repository
actually guarantees today: it is testing-only, exercised in VMs, and not yet
used in production (see the warning in [`README.md`](./README.md#install)).
AGENTS.md's caution rules apply regardless — a bad image can still strand a
test machine or a real pool someone attached to try it — and they override the
general guidance that follows them, and they override this page too.

If a term is unfamiliar, check [`docs/glossary.md`](./docs/glossary.md) first.
If you are on the other side of a change,
[`docs/review-rubric.md`](./docs/review-rubric.md) is what a review here checks
and in what order.

## Submitting a change

New contributions are expected to be submitted under the
[GNU General Public License v3.0](./LICENSE). By submitting a contribution,
you agree that it may be distributed under GPL-3.0. This does not change the
Apache-2.0 terms under which previously released or contributed material
remains available, as described in the [README](./README.md#license).

1. Unit tests pass and `ruff check` is clean (see [Tests](#tests)).
2. Every changed line traces to the change you set out to make. Adjacent
   cleanups belong in their own pull request.
3. If you touched one of the safety-critical files named in `AGENTS.md`
   section 0 rule 2, say in the pull request body **what could reach a booted
   machine if the change is wrong**. That statement is the review, not a
   formality.
4. If you changed the ZFS line, the kernel it builds against, or anything
   pool-facing, address rollback explicitly: an image that activates newer
   pool features can leave the previous image unable to import those pools.

## Tests

[`docs/code-reading-guide.md`](./docs/code-reading-guide.md#running-tests) covers
the layout and the reading order. To match what
[`.github/workflows/test.yml`](./.github/workflows/test.yml) installs today:

```bash
pip install pytest "ruff==0.17.8" pyyaml
python3 -m pytest tests/ -v
ruff check ci_tools/ shared/ tests/ files/ containerfiles/
```

`ruff` is pinned because an unpinned local copy can enable or disable different
rules release to release and disagree with CI in either direction; a Renovate
custom manager in [`renovate.json`](./renovate.json) tracks that pin. `pyyaml`
is what the workflow and composite-action tests parse YAML with; they import it
behind `except ImportError` and skip without it, so leaving it out does not
fail the run — it quietly runs fewer tests than CI does. `pytest` is only a
runner here — the suite is `unittest.TestCase` throughout, so
`python3 -m unittest discover -s tests` also works with nothing installed at
all, which is useful when you have no network.

Add `pytest-cov` for the [Coverage](#coverage) section below. `test.yml`
installs it too, so the coverage numbers and the per-file gate you see locally
are the same ones CI produces on every pull request.

`tests/e2e/` is collected by that same command and needs nothing extra. It runs
the CLI as a real subprocess rather than importing it — see
[`tests/e2e/README.md`](./tests/e2e/README.md) — and moves no coverage
number, because the code it exercises runs in a child process.

**No test can start a real container, signing or network tool.** A test that
needs a shell starts it through `tests/bash_launcher.py`, which gives the shell
a PATH of stubs and a few plain utilities. Behind that, `tests/process_guard.py`
is a runtime backstop for the whole test process, installed by
`tests/conftest.py` under pytest (which is how CI and `tests/run_tests.py` run
the suite) and by `tests/_guard/__init__.py` under
`python3 -m unittest discover -s tests`, in both cases before any test module is
imported. Importing `tests/process_guard.py` also installs it, and
`tests/bash_launcher.py` imports it, so `python3 -m unittest tests.test_x` has it
too when that module imports either one. `tests/run_tests.py` refuses its
pytest-less fallback over a subdirectory of `tests/`, which would import no
`tests/_guard`. It does two things:

- It puts a directory of refusing stubs for every guarded tool (`buildah`,
  `podman`, `skopeo`, `cosign`, `docker`, `oras`, `gh`, `sudo`, `rpm-ostree`,
  `bootc`, `curl`, `python3`) first on the test process's own PATH, so
  `ci_tools` code that a test forgot to mock and that calls `podman` by name
  runs a stub that prints `unexpected podman` and exits 97.
- It adds an audit hook that looks at every process the test process is about
  to start and refuses the ones below. `subprocess.Popen`, `os.system`,
  `os.exec*` and `os.posix_spawn*` raise `ProcessRefused` in the test, naming
  it, before anything runs. `pty.spawn` is refused the same way, at its own
  `pty.spawn` event, before it forks. `os.spawn*` raises no event of its own on
  Linux: it forks, the refusal lands in the child at its `os.exec` event, and
  the child exits 127, so the caller sees exit status 127 rather than an
  exception. Nothing runs in either case. The hook works out the program that
  would really run (`executable=`, else `argv[0]`, looked through `env`,
  `timeout`, `nice`, `stdbuf`, `nohup`, `setsid` and `ionice`, with a bare name
  resolved on the PATH the child gets and a path resolved through symlinks) and
  refuses a guarded tool that is not a stub the launcher made, a shell or a
  script that opens with a shell shebang that the launcher did not start,
  `shell=True` and `os.system`, and `sys.executable` with a PATH that holds a
  real guarded tool. It refuses outright the programs that start another
  program in a way it does not follow: `xargs`, `flock`, `chrt`, `taskset`,
  `unshare`, `script`, `systemd-run`, `busybox`, the privilege tools `run0`,
  `pkexec`, `doas` and `su`, and the toolbox escapes `host-spawn`,
  `flatpak-spawn` and `distrobox-host-exec`. It refuses `sys.executable -c` unless
  the code begins with the prologue that installs the guard in the child;
  `process_guard.python_c(code)` builds that argv.

What that guarantees: whatever the test code looks like (a renamed import, a
plain string, `executable=`, an absolute path to `/usr/bin/podman`, a wrapper),
a guarded tool or a shell that is not the launcher's does not start from the
test process, and a child Python started with `-c` has the same hook. What it
does not: a child Python started with a script or `-m` has no hook of its own,
so it is covered only by the PATH it gets (a guarded tool it starts by name is a
stub, one it starts by absolute path is not seen). A program that a repository
script starts later is not seen either, because the hook sees only what this
process starts. A test module that imports neither `tests/process_guard.py` nor
`tests/bash_launcher.py`, run on its own by module name, has no hook. A call
that never starts a process is not relevant, since none of the guarded tools
runs in-process. The static scan in `tests/test_bash_launcher.py` stays because
it names the offending line at lint time, and it refuses `register_stub_dir`
and `launcher_call`, the two calls that tell the hook to let something through,
anywhere but `tests/bash_launcher.py`. The hook, not the scan, is the
guarantee, so the scan is not extended for each new spelling. A test the hook
refuses is fixed to go through the launcher, never exempted.

## Coverage

CI reports coverage on every pull request and push to `main`. Reproduce the
same number locally with the command that workflow step runs:

```bash
python3 -m pytest tests/ \
  --cov=ci_tools --cov=shared \
  --cov=containerfiles/zfs-akmods --cov=files/scripts \
  --cov-branch --cov-report=term-missing
```

**The percentage is reported, not gated.** There is no `--cov-fail-under`, and
no pull request is blocked on the percentage. The number exists so a reviewer
can read it off the job log instead of reconstructing it by hand.

### What *is* gated: per-module floors

[`.coverage-thresholds.json`](./.coverage-thresholds.json) records, for each
measured module, the number of statements the suite reaches today.
[`tests/check_coverage.py`](./tests/check_coverage.py) enforces those floors in
`test.yml`, and its module docstring carries the reasoning at length. In short:

- **Counts, not percent.** A percentage falls when code is added, so it
  punishes growth. A covered-statement count falls only when a test stops
  reaching lines that used to run.
- **Per module, not repository-wide.** One well-tested module cannot mask
  another that stopped being exercised at all.
- **Both directions.** A measured module with no floor fails, so new code
  arrives with a recorded decision. A floor naming a module the run did not
  measure also fails, so the manifest cannot rot after a rename.
- **Every shipped file, not only the measured ones.** The floors can only cover
  what `--cov` measures, which left a hole: a file that ships and executes but
  sits outside those paths had no entry anywhere. So the manifest has a second
  section, `unmeasured`, and every tracked `*.py`, `*.sh` and `Containerfile`
  outside `tests/` must appear in one section or the other. An entry there
  needs a **reason**, not just a listing — an empty reason is rejected, because
  it records no decision and only silences the check.

Today `unmeasured` holds `Containerfile` and `build_files/build-image.sh`: both
run only inside an image build, so nothing on the host reaches them. If you add
a shipped file and nothing else, the gate goes red. That is the point — the
choice gets made once, in the open, rather than drifting.

Raising a floor is evidenced -- the suite demonstrably reached those lines, and
the gate prints `could raise` when it does. Lowering one is evidenced by an
absence, and a deleted test and a deliberately removed code path look identical
from the count alone. So a lowered floor is a line in a diff with a reason in
the commit message, never something applied automatically.

This is not a coverage percentage in disguise. If your change legitimately
removes a code path, the floor moves down with it and you say so.

Ceilings are the same gate from the other side. `ceilings` in the same file
records, per module, how many statements coverage reports as missing today; a
module with no entry has a ceiling of 0. A new fail-closed `raise` with no test
leaves every floor passing, but it adds a missing statement, so the gate fails
and prints the module and the missing line numbers. Lowering a ceiling is
routine: add the test that reaches the guard, then drop the number; the gate
prints `coverage: could lower <module>: ceiling N, missing M` (without failing)
when a module sits under its ceiling, so spare room is not silently reused. Raising one
is a decision, made in the diff with a reason in the commit message.

`branch_ceilings` does the same for decisions. A statement ceiling cannot see an
`if` whose condition line ran but whose other way through no test took; the
branch ceiling counts those untaken outcomes per module (coverage's
`missing_branches`), with the same rules: no entry means 0, lowering is routine,
raising is a decision with a reason. The gate names each untaken outcome as
`FROM->TO` or `FROM->exit`, and prints `coverage: could lower branch ceiling
<module>: ceiling N, missing M` when there is room. Because the section exists,
a coverage report written without `--cov-branch` makes the gate exit 2 instead
of passing.

To run the gate the way `test.yml` does, add `--cov-report=json` to the command
above and then:

```bash
python3 tests/check_coverage.py
```

### Three tiers, and they answer different questions

This repository has one *measured* tier, one *unmeasured but unmocked* tier,
and one *real but unmeasured* tier. They are not interchangeable, and no one of
them alone means "tested".

| | What it measures | Where it runs | Instrumented? |
|---|---|---|---|
| **Unit coverage** | Decision logic, with **every** external call mocked | `test.yml`, on every PR and push | Yes |
| **End-to-end (`tests/e2e/`)** | The process boundary a workflow step depends on: exit status, and the `GITHUB_OUTPUT` file a later step reads | `test.yml`, on every PR and push | **No** — the code under test runs in a child process |
| **Production execution** | The same modules against a real registry, real `cosign`, real `git` remote, real `podman` | `build.yml`, `build-pr.yml`, `akmods-failure-triage.yml` — daily | **No** |

The first row is the important caveat. As
[`docs/code-reading-guide.md`](./docs/code-reading-guide.md#running-tests)
states, all subprocess, registry, and filesystem calls are mocked there so the
suite runs without network access or container tooling. That is the right
design for a fast suite, but it means **a module at 100% unit coverage may
never have had its real-world path exercised**, and a module in the 60s may be
running against a live registry several times a day.

The second row exists because of a specific blind spot in the first, and
[`tests/e2e/README.md`](./tests/e2e/README.md) states it: an in-process test
calls `main()`, so it never observes the exit status. A guard that reports a
problem on stderr and then exits `0` does not stop a workflow step running
under `set -e`, and the unit suite passes on it either way. That tier reaches
no registry, `cosign`, `podman`, or `git`, so it is not a substitute for the
third row.

So the tiers are close to orthogonal. Read them together or you will draw the
wrong conclusion from any one of them.

### Establishing whether a path runs in production

There is no coverage instrumentation on the production workflows, so today the
only way to answer this is by hand — `gh run list` for the trigger mix, then
the job logs for the branch you care about. For example, at the time of
writing, `build.yml`'s last 40 runs (2026-08-04 to 2026-09-02) were 29
`schedule` and 5 `push`, with **zero** `workflow_dispatch`. Any path reachable
only from a manual dispatch had therefore not run in production for a month.

This does not scale as a review practice, and that is a known gap rather than a
settled design — see [#10](https://github.com/Danathar/zfs-kinoite-complex/issues/10).
If you find yourself doing this archaeology repeatedly for the same file, say
so on that issue.

### Priority order for a real gap

Rank a coverage gap by how many tiers miss it, not by the percentage:

1. **Covered by neither.** The highest priority. The worked example is
   `resolve_build_inputs.py`'s replay mode (`use_input_lock=true`): it is
   reachable only from a manual `workflow_dispatch`, so its fail-closed
   validation guards had no unit tests *and* no production execution. It is
   also an incident-reproduction tool, meaning a broken guard would have
   surfaced only when someone needed to replay a build to diagnose an
   outage — the worst possible moment. See
   [#9](https://github.com/Danathar/zfs-kinoite-complex/issues/9).
2. **Runs in production, no unit test.** Real but unverified: you find out it
   broke by watching a build fail. Worth a test, lower urgency.
3. **Unit-tested only, where a real call would behave differently.** Mocks
   agree with whatever you told them. Registry error shapes, `cosign` output
   formats, and `skopeo` failure messages are the usual offenders.

### What not to file

- **The percentage itself.** A number moving from 78% to 76% is not a finding.
  Name the path and which tier misses it.
- **Coverage of a fail-closed guard obtained by weakening it.** `AGENTS.md`
  section 0 rule 1 is absolute: when a check fires because ZFS does not match
  the primary kernel, a signature will not verify, a digest does not match, or
  the akmods cache does not cover the required kernel, the fix is the
  underlying cause. Never relax the check, add a fallback, or make it
  best-effort — including to make a test easier to write.
- **A test that asserts only that something raises.** Prefer pinning the
  message or the specific guard. `assertRaises(CiToolError)` passes for any
  reason at all, including an unrelated missing environment variable, so it can
  report a guard as covered when the guard never ran.

### A note on mocked error paths

Because every external call is mocked, error-handling branches are the ones
most likely to be covered on paper and untested in fact. When a branch exists
to handle a *real* failure — a registry timeout, a rate limit, a malformed
manifest — prefer a test that produces the real failure shape over one that
patches the call to raise. [#13](https://github.com/Danathar/zfs-kinoite-complex/pull/13)
adds an example of this once merged: `tests/test_common.py` drives a genuine
`subprocess.TimeoutExpired` through `run_cmd` and asserts on the
classification consequence — specifically, that the resulting error message
is never mistaken for `_MISSING_IMAGE_ERROR_MARKERS` — rather than asserting
only that something raised.

### Mutation check: would a test notice the change breaking?

Coverage says a line ran, not that a test checks what it does. On every pull
request, the required `Mutation check (advisory)` job in `test.yml` runs
[`tests/mutation_check.py`](./tests/mutation_check.py): it makes small
deliberate breaks (a *mutant*: a flipped comparison, a changed number) on only
the lines you changed in the measured modules, runs the test files that import
each module, and lists every mutant no test failed on in the job's step
summary. It is a required check on `main` (hive pull requests merged with it
red, #655 and #656), so a survivor must be killed with a test, or accepted in
`.mutation-survivors.json` with a reason, before the pull request can merge.
The job keeps `continue-on-error` until part 2 of #657, so for now a survivor
shows on the summary without turning the check red; the rule is the same.

It also covers the git guard hook, `.claude/hooks/gate-git-diff.sh`, which is
bash and so not a measured module. When a pull request changes it, the check
breaks each changed line in a few fixed ways (drops one alternative from a
`case` pattern, deletes a `case` arm of one alternative whose body and `;;`,
`;&` or `;;&` are on the same line, turns a `refuse` call into `:`, swaps
`-eq`/`-ne` and `==`/`!=`, flips a `x=1` or `x=0` assignment, drops one `|`
branch from a regular expression assigned to a name ending in `_re` as one
quoted literal, #783) and runs the two
test files that run the hook against each one. These run in parallel, one throwaway copy of
the checkout per processor, so your own copy of the hook is never written; a
break that times out beside the others is run again alone (#727). Its
survivors go in the same report and the same ledger (#590).

It covers the workflows in `.github/workflows/` and the composite actions in
`.github/actions/` too. A changed line of the form `<key>: ${{ <expr> }}`
inside a `with:`, `env:` or `outputs:` block, or an action output's
`value: ${{ <expr> }}`, gets two mutants: the line deleted, and its value
replaced with `""`. Each runs against every test file whose text names that
file's path, for a workflow its directory and its file name apart, or for an
action its directory. A changed line of that form in a file no test names is
reported on its own (#602).

A run has a time budget, `--budget-seconds` (default 3000, fifty minutes, so it
ends before the 60 minutes the job is given). When it is spent no new hook or
workflow mutant starts, the ones running finish or time out, and the report
covers the mutants that finished and says how many never ran. A run that spent
its budget with a mutant unrun fails with a message naming the budget, so a
partial run never reads as a pass; the survivors it found are still listed. The
cosmic-ray run of a Python module cannot be stopped part way and is not bounded
by it (#745).

For each mutant it lists, either add a test that fails against it, or add it to
[`.mutation-survivors.json`](./.mutation-survivors.json) with the reason it
cannot matter: no input can tell it apart from the original, or it only makes a
check stricter. To run it locally, in a checkout you are not editing:

```bash
pip install pytest pyyaml "cosmic-ray==8.7.0"
python3 tests/mutation_check.py --base origin/main
```

## Documentation

[`docs/documentation-guide.md`](./docs/documentation-guide.md) is the map, and
its "Where To Put New Documentation" section says which file new prose belongs
in. Add new documents to that tree and to the router table in
[`README.md`](./README.md) in the same change.
