#!/usr/bin/env bash
# PreToolUse gate on the Bash tool.
#
# `.claude/settings.json` denies the Read tool this repository's secret-shaped
# paths -- the signing key, a .env, any private key -- and allows `git diff`,
# `git log`, `git show` and `git blame` with no prompt. Those are rules on
# different tools: a deny row on Read says nothing about what an allowed Bash
# command opens or writes, and this family of commands carries one primitive of
# each kind.
#
# The read primitive: `git diff` compares its operands as plain files rather
# than as repository content as soon as two operands are given and either one
# is not a revision, so it prints any file this uid can read -- untracked,
# gitignored, or outside the checkout entirely. Reading the signing key with
# the Read tool prompts; the diff form did not.
#
# Seven things this gate has to get right, each of them a spelling that a
# simpler check misses:
#
#   1. The mode has no required flag. `git diff /dev/null ./cosign.key` prints
#      the file with no `--no-index` anywhere in the command, because git
#      enters that mode on its own once two operands are given. Matching the
#      flag string alone sees nothing.
#   2. The shell rewrites the command before git sees it. `--no-'index'` and
#      `--no-\index` both reach git as `--no-index` while a substring test on
#      the typed spelling finds neither.
#   3. `--` does not end the mode. `git diff -- /dev/null ./cosign.key` prints
#      the file: git's own scan (builtin/diff.c, cmd_diff) consumes a leading
#      `--` and then applies the same two-operand test to whatever follows.
#      Only an operand *before* the `--` stops that scan, which is why
#      `git diff HEAD -- path` can never be a plain-file read but
#      `git diff -- a b` can.
#   4. A lone `-` is an operand, not a flag. Git diff reads it as stdin and
#      counts it toward the same two-operand test, so `git diff /etc/shadow -`
#      prints the file. Skipping every dash-prefixed word -- which is right for
#      `--stat`, `-U0` and the rest, since git rejects an unknown one -- leaves
#      the operand count one short of the refusal.
#   5. Git decides inside-or-outside on the spelling, not on where the path
#      lands. `git diff -- ../<checkout>/cosign.key -` names a file inside this
#      repository by a route that leaves it and comes back; git calls that
#      outside and prints the file, while a test that folds `..` first sees a
#      tidy in-tree path and allows it. See `path_inside_worktree` below.
#   6. Bash expands braces before splitting words, so one word here can be two
#      words at git -- `git diff {/dev/null,./cosign.key}` -- and a flag name
#      split by a brace is no flag at all to a matcher working on the typed
#      spelling: `--outpu{t,t}=FILE` reaches git as `--output=FILE`. Both
#      refusals below are rebuilt by four characters. A brace bash would
#      expand is refused inside a git invocation rather than expanded; one
#      it would not -- git's own `HEAD@{1}`, `main@{upstream}` -- is left
#      alone. The brace test reads the words *as typed*, quotes and all:
#      `{a';',b}` is one word to bash and two paths after expansion, and a
#      test run on the quote-stripped words saw `{a` and `,b}` and passed
#      both. See `raw_words`, `brace_would_expand` and `BRACE_MSG`.
#   7. A git invocation ends where bash ends it, and only there. Every
#      unquoted `&` once counted as a command separator, so `git log 2>&1
#      --outpu{t,t}=FILE` closed the brace scope at the `&` of its
#      redirection and `git diff 2>&1 /dev/null ./cosign.key` reset the
#      operand count there; `>|` did the same as a pipe and `<(` as a
#      subshell. The split now reads redirections and process substitution
#      as bash does. See the split below `brace_would_expand`.
#
# The write primitive: `--output=FILE` sends the diff git would have printed to
# a path instead of stdout, so an allow-listed, unprompted call overwrites any
# file this uid can reach -- `cosign.pub`, which is the signature trust anchor
# committed here and copied into the image; `ci/inputs.lock.json`;
# `.claude/settings.json`; this hook; `~/.ssh/authorized_keys`. The deny rules
# are no help, because they gate the Read tool and say nothing about what an
# allowed Bash command writes. The operand scan below cannot see it either: it
# skips every dash-prefixed word, and it stops tracking git at the subcommand,
# while `git log -p --output=FILE` and `git show --output=FILE` are allow-listed
# and reach the same primitive. `git show` refuses the flag only for a
# *combined* diff -- a merge commit -- and writes an ordinary commit's diff in
# full, so "git show rejects --output" is not a reason to leave it out.
#
# The written content is diff-framed rather than byte-clean, which matters less
# than it sounds: the `+` lines carry whatever the caller committed, and for a
# trust anchor or a config file corruption alone is the event. Nothing
# legitimate needs the flag -- diff, log and show print to stdout, which the
# agent already reads -- so the refusal is the whole git invocation rather than
# one subcommand. `--output-indicator-new` and its siblings change the marker
# character rather than the destination and stay permitted.
#
# The shell has its own spelling of the same write, and it is the older one:
# `git diff HEAD >cosign.pub` truncates the file before git starts, and
# `>>`, `>|`, `&>`, `&>>`, `2>err`, `>&file` and `<>file` each open a path
# for writing the same way, wherever in the command they are written --
# `>cosign.pub git diff HEAD` is the same command as `git diff HEAD
# >cosign.pub`. Nothing in the allow rule sees it -- the rule
# matches a `git diff` prefix -- and the operand scan must not, because a
# redirection's target is the shell's word, not git's (counting it refused
# `git diff HEAD 2>&1`). So an output redirection inside a git invocation is
# refused outright, whatever it targets, on the same ground as `--output`:
# these commands print to stdout, and that is what to read. `>&N`, `N>&M`
# and `>&-` name a descriptor rather than a path and are not refused; nor is
# a redirection on some other command of the same string that no allow rule
# covers (`echo x >out; git diff HEAD` is echo's own). An input redirection
# opens nothing for writing and is decided with the reads below.
#
# The read primitive has a second door that needs no operand at all:
# `git blame` takes a file from its options. `--contents FILE` annotates
# FILE's lines in place of the working copy's, so `git blame --contents
# ./cosign.key README.md` prints every line of the key; `-S FILE` reads a
# graft file and reports each line it cannot parse as `error: bad graft
# data: LINE`, which is every line of a key or a .env; and
# `--ignore-revs-file FILE` stops at the first line with `fatal: invalid
# object name: LINE`. blame parses its options with git's parse-options,
# which takes any unambiguous prefix of a long option, so `--con`,
# `--content=` and `--ignore-revs` are those same options; and a short
# option that takes a value takes the rest of its word, so `-wS.env` is
# `-w -S .env`. They are refused in a blame or annotate invocation in each
# of those spellings. `-S` is refused there only: in diff, log and show it
# is the pickaxe, and its value is a search string rather than a path.
#
# The shell spells that read too. `<FILE` puts a file on git's stdin, and
# three allow-listed forms print what they read there: `git blame
# --contents - README.md <.env` prints every line, and `git log --stdin
# <.env` and `git show --stdin <.env` print the first as a bad revision. So
# an input redirection from a path inside a git invocation is refused,
# wherever in the command it is written, except `</dev/null`, which has
# nothing to print. A here-document or here-string (`<<`, `<<<`) carries
# text typed into the command itself and `<&N` duplicates a descriptor;
# neither opens a path, and neither is refused.
#
# The write primitive is not git's alone, and the rest of the allow list
# reaches it two ways. The shell spelling works on every one of them, because
# a rule ending in `:*` matches a command prefix while the redirection is the
# rest of the string: `python3 tests/run_tests.py >cosign.pub` truncates the
# trust anchor before a test is collected, and
# `gh run view 1 --log >.claude/settings.json` overwrites the file holding
# these rules. And `cosign verify`, alone among them, carries the flag
# spelling: `--output-file` is a *persistent* flag on cosign's root command,
# so every subcommand has it, and cosign creates and truncates the path
# before it verifies anything -- `cosign verify --output-file cosign.pub
# --key <key> <ref>` empties the anchor and then exits non-zero on a key it
# could not load. Both are refused for the commands named in
# `GATED_PREFIXES` below, which are the allow rows with a trailing `:*` other
# than git's. The two `ruff` rows are not among them and do not need to be:
# they carry no `:*`, so a redirection makes the string match neither row and
# Claude Code prompts, which is what `_note_ruff` narrowed them for.
#
# So this looks at the operands git would actually receive, and refuses the
# two-operand form unless every operand resolves as a revision -- which is what
# separates `git diff main feature` from `git diff /dev/null ./cosign.key`.
# After a bare `--` no word can be a revision, so there the test is git's own:
# two or more words where any one lies outside the working tree. The write
# primitive needs none of that machinery: `--output` anywhere in a git
# invocation is refused outright.
#
# One more rewrite sits between the typed word and the path git opens: an
# unquoted leading `~` is `$HOME` to bash and a literal `~` to a scan of the
# typed words, and `realpath -m -s` resolved that literal to `<checkout>/~/...`,
# an inside path. So `git diff -- ~/.aws/credentials ~/.bashrc` counted two
# operands, found both inside the working tree, and exited 0, and bash then
# handed git two files from the home directory, which it printed. A word of a
# git invocation that begins with an unquoted `~` (`~/...`, `~user/...`, `~`
# alone) is refused rather than expanded (see `TILDE_MSG`), and
# `path_inside_worktree` counts a leading `~` as outside as well, so the
# operand scan cannot be talked into the same answer by another route. A
# quoted or escaped tilde (`'~/x'`, `\~/x`) is a literal to bash and is not
# refused; nor is a tilde inside a word (`HEAD~1`). The containment test is
# stricter than that on purpose: it never resolves a leading `~` inside the
# tree, quoted or not, so two quoted tildes after a `--` (`git diff -- '~/x'
# '~/y'`) are refused as the plain-file form although bash would hand git two
# literal paths. Nothing here is named `~`, and the alternative is a
# containment test that has to know how each word was quoted.
#
# A program this hook does not step over can still run the words after it,
# or a string it hands to a shell: `setarch x86_64 gh pr view 1 --jq env`,
# `strace -o log git diff ...`, `sh -c '...'`, `script -qc '...'`. No allow
# rule covers them, so the default mode prompts, but bypass and auto modes
# prompt for nothing; so a command such a program would run is read on its
# own and refused when it would be refused standing alone (see the scan
# above `exit 0` at the end of this file).
#
# What it still cannot see, stated rather than implied: a command such a
# program takes from somewhere this hook cannot read -- a file, a variable,
# standard input that is not the text of an echo, a printf or a here-string --
# and anything a command reads or writes once it has started. A git argument built at runtime (`git diff $x $y`,
# `$(...)`, a backtick, `$'\x74'`) is no longer waved through -- every `$` and
# backtick in a word of a git invocation is refused, see `EXPAND_MSG` -- but
# that is a refusal, not an inspection. `xargs` is the one runtime reader
# refused by name: the words it reads from standard input (or from `-a FILE`)
# become operands of the command it runs, and Claude Code matches an allow
# row against `xargs <prefix>` as readily as against `<prefix>`, so
# `printf '%s\n' /dev/null ./cosign.key | xargs git diff` is the plain-file
# read of the key with no operand anywhere in the string (see `XARGS_MSG`).
# This re-gates the pre-approved commands that reach past the deny list; it is
# not a sandbox.

set -uo pipefail

refuse() {
  printf '%s\n' "$1" >&2
  exit 2
}

# A PreToolUse hook that runs past its timeout refuses nothing: Claude Code
# gives up on it and runs the command. The settings entry sets no timeout, so
# that is the 60-second default. Reading a command here costs more than its
# length -- every character is taken with `${command_string:i:1}`, and the
# word arrays are walked again by each scan below -- so a long enough string
# outlasts the default: `git status -- a a ...` with 30000 pathspecs and then
# `; git diff /dev/null ./cosign.key`, 60 KB in all, took 61 s to refuse
# under LC_ALL=C and 102 s under C.UTF-8, and the plain-file read ran instead.
# So the reading runs again under `timeout` with a budget well inside that
# default, and running out of it is a refusal like the rest. The re-run is
# marked by an argument rather than the environment, because Claude Code
# passes the hook no arguments and nothing in a command string can add one.
# Without `timeout` on PATH the hook refuses, as it does without jq.
GATE_BUDGET_SECONDS=10
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
BUDGET_MSG="blocked: this command took longer than ${GATE_BUDGET_SECONDS} seconds to check, so this PreToolUse hook refuses it rather than let Claude Code's own hook timeout run it unchecked -- a hook that overruns its timeout refuses nothing. Reading a command here grows faster than the command does, and about 60 KB of allow-listed words in front of \`git diff /dev/null ./cosign.key\` was enough to outlast the 60-second default. Split the command into shorter ones."
if [[ "${1-}" != --within-budget ]]; then
  command -v timeout >/dev/null 2>&1 ||
    refuse 'blocked: this PreToolUse hook needs timeout (coreutils) to bound how long it reads a command and timeout is not on PATH. A hook that overruns Claude Code'"'"'s hook timeout lets the command through unchecked, so it refuses rather than read without a bound. Install coreutils.'
  timeout --kill-after=2 "${GATE_BUDGET_SECONDS}" "${BASH:-bash}" "${BASH_SOURCE[0]}" --within-budget
  status=$?
  ((status == 124 || status == 137)) && refuse "${BUDGET_MSG}"
  exit "${status}"
fi

# shellcheck disable=SC2016 # the message quotes shell spellings as literal
# text -- $'\x74' and $(...) are what the reader has to see, not what this
# script should expand.
EXPAND_MSG='blocked: bash expands ANSI-C quotes and substitutions before git sees the words, and this gate reads the words as typed, so two characters rebuild both spellings it refuses: `git diff $(...)` and a backtick supply operands the operand scan never saw (the plain-file read), and `--outpu$'"'"'\x74'"'"'=FILE` matches no word here and reaches git as --output=FILE. Expanding them correctly means reimplementing bash inside a hook, so every $ and backtick in a word of a git invocation is refused instead. Write the command out in full. Only words of a git invocation are affected: an awk or jq program elsewhere in the string is not, unless it carries a backtick after a git word.'

DIFF_MSG='blocked: this git diff would compare paths as plain files (git'"'"'s --no-index mode, which needs no flag once two operands are given), so it prints any file on disk -- the signing key, a .env, a private key outside this repository -- past the Read(...) deny rules in .claude/settings.json. Describe such a file with ls -l or wc -c instead.'

OUT_MSG='blocked: git --output=FILE (and the space form) writes this diff or log to the path it names instead of stdout, overwriting any file this uid can reach -- cosign.pub, ci/inputs.lock.json, .claude/settings.json, this hook, ~/.ssh/authorized_keys -- with no Read(...) or Write(...) deny rule in its way. git diff, git log and git show print to stdout; read that instead. --output-indicator-* is a different flag and is unaffected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) inside a git invocation makes the shell open its target for writing before git runs -- `git diff HEAD >cosign.pub` truncates the trust anchor, and `>> .claude/settings.json` or `2> .claude/hooks/gate-git-diff.sh` reach any file this uid can write -- and the allow rule for git diff, git log and git show sees none of it. These commands print to stdout; read that instead. Descriptor forms (2>&1, >&2, >&-) are not affected, and a redirection on another command of the same string is that command'"'"'s own.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
STDIN_MSG='blocked: an input redirection from a file (<FILE) inside a git invocation hands that file to git on stdin, and allow-listed git commands print what they read there -- `git blame --contents - README.md <.env` prints every line of it, and `git log --stdin <cosign.key` and `git show --stdin <cosign.key` print its first line as a bad revision -- past the Read(...) deny rules in .claude/settings.json, which gate the Read tool and not the shell. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) open no file and are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
BLAME_MSG='blocked: git blame (and annotate) reads a file named by a blame option and prints it -- `--contents FILE` annotates every line of FILE, `-S FILE` reports every line of FILE as bad graft data, and `--ignore-revs-file FILE` reports its first line as an invalid object name -- so `git blame --contents ./cosign.key README.md` prints the signing key past the Read(...) deny rules in .claude/settings.json. blame takes any unambiguous prefix of a long option (--con, --content=, --ignore-revs) and the rest of a short option'"'"'s word as its value (-wS.env), so those spellings are refused too. Blame the working copy of a tracked file, or name revisions to skip with --ignore-rev REV.'

# shellcheck disable=SC2016 # the literal $HOME is what the reader has to see
TILDE_MSG='blocked: an unquoted leading ~ is $HOME to bash and a literal directory inside this checkout to this gate, so the path checked here is not the path git would open: `git diff -- ~/.aws/credentials ~/.bashrc` resolved both operands inside the working tree and printed both files out of the home directory as a plain-file diff, past the Read(...) deny rules in .claude/settings.json. A word of a git invocation that begins with an unquoted ~ (~/..., ~user/..., or ~ alone) is refused rather than expanded. Spell the path out in full, relative to the checkout. A tilde inside a word (HEAD~1) and a quoted or escaped one are literals to bash and are not refused by this rule.'

# shellcheck disable=SC2016 # the literal $(...) and backticks are what the reader has to see
EXTGLOB_SUBST_MSG='blocked: a command substitution (`$(...)`, a backtick) or a process substitution (`<(...)`, `>(...)`) is written inside an extended glob (`@(...)`, `?(...)`, `*(...)`, `+(...)`, `!(...)`). Bash runs that command before it matches the pattern -- with `shopt -s extglob`, `echo x@(a|$(cat cosign.key))` prints the file -- and this gate reads the whole pattern as one word, so it never checks the command inside. Run the command on its own line, outside the pattern, or quote the pattern in single quotes if it is meant literally.'

# shellcheck disable=SC2016 # the literal $G and $(...) are what the reader has to see
CMD_MSG='blocked: the name of a command in this string is not spelled literally -- it is built by an expansion (`$G diff ...`, `$(printf git) diff ...`, a backtick in command position), by a brace (`{,git} diff ...`), or by a glob (`g?t`, `/usr/bin/g[i]t`, and `/usr/bin/g@(i)t` once `shopt -s extglob` is on) -- so neither this gate nor the allow rule that matched the string'"'"'s literal prefix can tell which command bash will run, and `G=git; $G diff /dev/null ./cosign.key` runs the plain-file read this gate exists to refuse. Spell every command name literally, and drop a variable assignment that only exists to build one. After a wrapper such as command, env, exec or timeout the same holds for every word of that command, since the wrapper'"'"'s own options are not modelled here; xargs'"'"'s own options are read, and held to the same test. A literal name after an assignment is not what this rule refuses -- the assignment has a refusal of its own -- and a literal path to git (`/usr/bin/git diff`) is read as git. env -S (--split-string) splits a quoted string into a command this gate never sees and is refused outright.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
GATED_ENV_MSG='blocked: an assignment before a command (`NAME=value cmd ...`) is an environment the command runs under rather than a word of it, and for the commands this gate covers that environment changes what runs or where it goes. A git invocation carries both primitives refused elsewhere here: `GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` runs prog once per changed path, `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=diff.external GIT_CONFIG_VALUE_0=prog` reaches that same driver under another name, `PATH=dir git diff HEAD` runs a different git, and `GIT_DIR` and `GIT_INDEX_FILE` re-point the repository the operand scan was reasoning about -- each of them from a string the allow rows match on their `git diff` prefix. The other allow-listed families are the same: `GH_HOST=other gh pr list` and `GH_CONFIG_DIR=dir gh run view 1` send the token somewhere else. A deny list of variable names is the wrong shape for this, since it would have to track git'"'"'s own environment as git grows it. The list form is the same environment: `GIT_EXTERNAL_DIFF=(./x) git diff` hands git the text (./x), which git runs through sh, so `NAME=(...)` followed by a command is refused in front of any command, not only a covered one. Run the command without the assignment.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
WRAPPER_PATH_MSG='blocked: a wrapper written as a path (`./shim/nohup git diff HEAD`, `/tmp/timeout 5 python3 tests/run_tests.py`) runs the file at that path, while Claude Code'"'"'s permission matcher cuts a wrapper'"'"'s path at its last / or \ and matches the allow rule against the words after it -- so a file an agent wrote and named nohup or timeout runs with the approval meant for `git diff HEAD`. An unquoted backslash needs no file: bash reads `/usr/bin\timeout 5 python3 tests/run_tests.py >out` as the missing command /usr/bintimeout, but truncates out before it says so, while the matcher saw timeout. Only the bare name and /usr/bin/NAME or /bin/NAME, typed without a backslash, are stepped over. Write the bare name (`nohup git diff HEAD`).'

# shellcheck disable=SC2016 # the literal ${VAR} is what the reader has to see
BRACE_MSG='blocked: bash expands braces before git sees the words, and this gate reads the words as typed, so a brace rebuilds both spellings it refuses: `git diff {/dev/null,./cosign.key}` passes the operand scan as one word and reaches git as two operands (the plain-file read), and `--outpu{t,t}=FILE` matches no word here and reaches git as --output=FILE. Expanding braces correctly means reimplementing bash inside a hook, so a brace bash could expand -- a { followed, anywhere later in the word, by a comma or a .. and then a }, or a ${VAR} -- is refused instead, and so is a process substitution (`git diff <(...)`), which supplies an operand this gate never saw. Write the command out in full. A brace with neither, such as HEAD@{1} or main@{upstream}, is a literal to bash and is not refused; a .. between two reflog entries (HEAD@{2}..HEAD@{1}) has the refused shape, so write HEAD~2..HEAD~1. Only words of a git invocation are affected: awk and jq programs elsewhere in the string are not.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GIT_GLOBAL_MSG='blocked: a git global option written before the subcommand reaches the same primitives from outside the part an allow rule matches. `-c diff.external=/tmp/evil` runs that program once per changed path -- the config spelling of GIT_EXTERNAL_DIFF -- and `-c core.sshCommand`, `-c credential.helper` and `-c alias.x=!cmd` are the same shape; `--config-env` names an environment variable to take the value from; `-C <dir>` moves git to another directory, so `git -C /home/<user> diff -- .netrc .profile` printed a file outside this checkout while the containment test below resolved both operands inside it; and `--exec-path` is the value form of GIT_EXEC_PATH, which the environment rule refuses in every other spelling. `--git-dir <dir>` and `--bare` (which is `--git-dir=.`) point git at another repository and so at its config: a bare repository committed into a branch names a diff.x.textconv program that `git --git-dir=evil log -p` runs, and safe.bareRepository=explicit in .claude/settings.json allows exactly this spelling, because naming the directory is what makes it explicit; and `--work-tree <dir>` makes git compare tracked paths against another directory, which prints a file outside this checkout as -C does. So -c, -C, --config-env, --exec-path, --git-dir, --bare and --work-tree are refused between the name and the subcommand rather than stepped over. --namespace, --super-prefix and --attr-source only rename what git reports and are still stepped over.'
SHALLOW_FILE_MSG='blocked: `git --shallow-file FILE` (and `--shallow-file=FILE`) makes git read FILE as its list of shallow commits before any subcommand runs, and the error for a line it cannot parse quotes that line: `git --shallow-file .env log -1` printed `fatal: bad shallow line: NAME=value` from .env past the Read(./.env) deny rule. The option also takes its value as the next word, so a walk that stepped over the option alone read that value as the subcommand and never saw a `--git-dir`, `-c` or `--bare` after it. It is a file read this gate cannot hold to the operand scan, so the option is refused whatever it names. Run git without it.'
# shellcheck disable=SC2016 # the literal $PATH is what the reader has to see
INHERITED_ENV_MSG='blocked: HOME, XDG_CONFIG_HOME and PATH are already exported to every command this shell runs, so a plain assignment to one of them (`HOME=dir`, `PATH=dir:$PATH`) written as a statement of its own reaches a later git or allow-listed command of the same string without an `export` word anywhere: `HOME=planted; git diff HEAD~1 HEAD` makes git read planted/.gitconfig, whose diff.external a branch can commit, and `PATH=planted:$PATH; git log -1` runs a file named git that a branch committed in planted/. A leading `HOME=dir git ...` is refused by the assignment rule already; this is the same reach one statement earlier. Run the command without the assignment.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GLOB_MSG='blocked: bash expands a glob before git sees the words, so one word here is several operands at git and the operand scan never reaches the count it refuses at: `git diff /home/<user>/.ssh/*` is a single word to this gate and two operands to git, which prints the file. "A glob cannot leave the working directory" is no reason to expand it and check the result either, because the Read(...) deny rules this gate stands in front of name paths inside the checkout -- ./cosign.key, ./.env, **/*.pem. So a `*`, `?` or `[` bash would expand in a word of a git invocation is refused rather than expanded, for the reason the brace and $ rules give: expanding correctly means reimplementing bash in a hook. Quote the pathspec (`git diff -- '"'"'*.md'"'"'`), which is git'"'"'s own glob and is matched against repository content rather than the filesystem, or write the paths out.'

# Fail closed. This gate stands in front of the pre-approved commands that can
# read a denied path, so a missing dependency must not quietly disable it:
# AGENTS.md section 0 rule 1 says a fail-closed check is never weakened to make
# something pass, and a hook that lets calls through uninspected when jq is
# absent is exactly that weakening, applied by accident.
command -v jq >/dev/null 2>&1 ||
  refuse 'blocked: this PreToolUse hook needs jq to inspect the command and jq is not on PATH. It gates the pre-approved commands that can read a denied path, so it refuses rather than letting calls through uninspected. Install jq.'

payload="$(cat)"
command_string="$(printf '%s' "${payload}" | jq -r '.tool_input.command // empty')" ||
  refuse 'blocked: this PreToolUse hook could not parse the tool payload as JSON, so it cannot tell whether the call reads a denied path. It refuses rather than letting the call through uninspected.'

[[ -n "${command_string}" ]] || exit 0
# The directory the command runs in: the payload's cwd, which is the directory
# the Bash tool kept from an earlier call, or this process's own when the
# payload names none. A session outside the checkout runs git outside any
# repository, where two in-tree-looking operands are a plain-file read; that
# is decided at each git subcommand in the operand scan below. A directory
# under the checkout is inside it, and the scans below resolve operands from
# there. A cwd that does not resolve counts as outside.
session_cwd="$(printf '%s' "${payload}" | jq -r 'if (.cwd | type) == "string" then .cwd else "" end' 2>/dev/null)" ||
  session_cwd=''
[[ -n "${session_cwd}" ]] || session_cwd="${PWD}"
session_dir="$(cd -- "${session_cwd}" 2>/dev/null && pwd -P)" || session_dir=''
project_dir="${CLAUDE_PROJECT_DIR:-.}"
project_dir="$(cd "${project_dir}" 2>/dev/null && pwd -P)" ||
  project_dir=''
session_outside=0
if [[ -n "${project_dir}" ]] &&
  [[ -z "${session_dir}" || ("${session_dir}" != "${project_dir}" && "${session_dir}" != "${project_dir}"/*) ]]; then
  session_outside=1
fi
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
SESSION_OUTSIDE_MSG='blocked: this session'"'"'s working directory is outside the checkout, so git runs outside any repository there, falls back to --no-index with no flag and prints files the operand checks here resolved inside the checkout. Run the git command from the checkout.'
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
LAUNCHER_MSG='blocked: systemd-run, bwrap, nsenter or flatpak-spawn stands in front of git or an allow-listed command. Each picks the working directory, the file system view or the environment of what it starts (systemd-run runs a service in the home folder by default; bwrap --chdir, nsenter --wd or -w and flatpak-spawn --directory name the folder; flatpak-spawn --env sets variables), so this gate cannot check what git or an allow-listed command will read, write or run there: `bwrap --bind / / --chdir /tmp git diff -- x .env` prints /tmp/.env. Run the command directly from the checkout.'
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
SUBSTITUTION_MSG_HEAD='blocked: a command substitution ($(...) or a backtick) inside double quotes runs its body as a command of its own before the outer command does, and that body is refused here on its own:'

# This file, by a path that still names it after the `cd` below: a command a
# program it does not step over would run is read by running this hook on
# that command alone (see `read_alone`).
gate_self="${BASH_SOURCE[0]}"
[[ "${gate_self}" == /* ]] || gate_self="${PWD}/${gate_self}"

# Run this hook on the command text $1 alone, from this session's working
# directory and inside the budget this run is already under. Its exit status
# is the run's, and its refusal reason is printed on stdout. A run that passes
# prints `gate-dir-changed` there instead when the text may make a directory
# entry (see `dir_changed`), and `gate-dir-left` when it may leave the checkout
# (see `left`).
gate_alone() {
  # shellcheck disable=SC2069 # stderr is the reason to keep, stdout is dropped
  jq -cn --arg c "$1" --arg d "${session_dir:-${session_cwd}}" '{tool_name: "Bash", tool_input: {command: $c}, cwd: $d}' |
    "${BASH:-bash}" "${gate_self}" --within-budget --report-dir-change 2>&1 >/dev/null
}

# Quoted command substitutions, read as commands of their own. A `$(...)` or
# a backtick inside double quotes -- `echo "$(git log --output=FILE -1)"` --
# is one quoted word to the split below, so neither scan below sees the git
# invocation it runs. An unquoted substitution, and one in the body of an
# unquoted here-document, is read by the split and its here-document rules.
# So the string is walked once the way bash reads its quotes (single quotes,
# `$'...'`, double quotes, comments and here-documents, whose body is read
# for substitutions only when the delimiter is unquoted), into unquoted
# substitutions too, the body of every outermost quoted substitution is
# collected, and each body is read by running this hook on it alone -- which
# reads the substitutions nested inside it in turn.
# A body that is not valid shell is refused rather than guessed at: a paren
# this walk pairs differently from bash (`$(case x in a) ...`) cuts the body
# short, and a cut body is what fails to parse.
# st_pos is set where the walk starts, below.
st_text=''
st_level=0
subst_bodies=()
# Where each of those starts in the string. A backtick or here-document body
# walked as text of its own (`st_origin` set) has offsets of its own, so what
# is found inside counts from where that outer text starts, which is earlier:
# the over-refusing direction.
subst_starts=()
st_origin=-1
# Where in the string the first quoted substitution that may make a directory
# entry starts; past the end of the string while there is none.
body_changed_at=$((${#command_string} + 1))

st_add_body() {
  ((st_level == 0)) || return 0
  subst_bodies+=("$1")
  subst_starts+=("$((st_origin >= 0 ? st_origin : $2))")
  return 0
}

st_skip_single() {
  local rest="${st_text:st_pos+1}"
  if [[ "${rest}" == *"'"* ]]; then
    rest="${rest%%"'"*}"
    st_pos=$((st_pos + 1 + ${#rest} + 1))
  else
    st_pos=${#st_text}
  fi
}

st_skip_ansi() {
  local ch
  st_pos=$((st_pos + 1))
  while ((st_pos < ${#st_text})); do
    ch="${st_text:st_pos:1}"
    if [[ "${ch}" == '\' ]]; then
      st_pos=$((st_pos + 2))
      continue
    fi
    st_pos=$((st_pos + 1))
    [[ "${ch}" == "'" ]] && return 0
  done
}

# A backtick at st_pos. With $1 = 1 its body is collected (the backtick is
# quoted); otherwise the body is walked for quoted substitutions of its own.
st_backtick() {
  local j=$((st_pos + 1)) ch body at=${st_pos}
  while ((j < ${#st_text})); do
    ch="${st_text:j:1}"
    if [[ "${ch}" == '\' ]]; then
      j=$((j + 2))
      continue
    fi
    [[ "${ch}" == '`' ]] && break
    j=$((j + 1))
  done
  ((j > ${#st_text})) && j=${#st_text}
  body="${st_text:st_pos+1:j-st_pos-1}"
  body="${body//\\\\/\\}"
  body="${body//\\\`/\`}"
  body="${body//\\\$/\$}"
  st_pos=$((j + 1))
  if ((${1-0})); then
    st_add_body "${body}" "${at}"
  else
    local st_origin=$((st_origin >= 0 ? st_origin : at))
    local st_text="${body}" st_pos=0
    st_normal || true
  fi
}

# A `$(` at st_pos. With $1 = 1 its body is collected (the `$(` is quoted)
# and nothing inside it is; otherwise only the quoted substitutions inside
# it are, since the split below reads an unquoted `$(` on its own.
st_dollar_paren() {
  local start=$((st_pos + 2)) closed collect="${1-0}"
  st_pos=${start}
  st_level=$((st_level + collect))
  st_normal ')'
  closed=$?
  st_level=$((st_level - collect))
  ((collect)) || return 0
  if ((closed == 0)); then
    st_add_body "${st_text:start:st_pos-start-1}" "$((start - 2))"
  else
    st_add_body "${st_text:start}" "$((start - 2))"
  fi
}

# Double-quoted text, from just past its opening quote to just past its
# closing one. With $1 = heredoc, the body of an unquoted here-document:
# quotes are literal there and nothing closes it, and a substitution in it is
# re-read by the here-document rules of the split below, so it is walked for
# quoted substitutions of its own rather than collected.
st_double() {
  local ch collect=1
  [[ "${1-}" == heredoc ]] && collect=0
  while ((st_pos < ${#st_text})); do
    ch="${st_text:st_pos:1}"
    case "${ch}" in
    '\') st_pos=$((st_pos + 2)) ;;
    '`') st_backtick "${collect}" ;;
    '$')
      if [[ "${st_text:st_pos+1:1}" == '$' ]]; then
        st_pos=$((st_pos + 2))
      elif [[ "${st_text:st_pos+1:1}" == '(' ]]; then
        st_dollar_paren "${collect}"
      else
        st_pos=$((st_pos + 1))
      fi
      ;;
    '"')
      st_pos=$((st_pos + 1))
      [[ "${1-}" == heredoc ]] || return 0
      ;;
    *) st_pos=$((st_pos + 1)) ;;
    esac
  done
}

# The here-documents opened on the line that just ended, read off the lines
# after it. Each entry of `pending` is "QUOTED STRIP DELIMITER".
st_read_heredocs() {
  local entry quoted strip delim line body rest
  for entry in "${pending[@]}"; do
    quoted="${entry%%' '*}"
    entry="${entry#*' '}"
    strip="${entry%%' '*}"
    delim="${entry#*' '}"
    body=''
    local at=${st_pos}
    while ((st_pos < ${#st_text})); do
      rest="${st_text:st_pos}"
      line="${rest%%$'\n'*}"
      st_pos=$((st_pos + ${#line} + 1))
      ((strip)) && line="${line#"${line%%[!$'\t']*}"}"
      [[ "${line}" == "${delim}" ]] && break
      body+="${line}"$'\n'
    done
    if ((!quoted)); then
      local st_origin=$((st_origin >= 0 ? st_origin : at))
      local st_text="${body}" st_pos=0
      st_double heredoc
    fi
  done
  pending=()
}

# A `<<` (not `<<<`) at st_pos: its delimiter word is queued in `pending`.
st_heredoc_op() {
  local strip=0 quoted=0 delim='' ch
  st_pos=$((st_pos + 2))
  if [[ "${st_text:st_pos:1}" == '-' ]]; then
    strip=1
    st_pos=$((st_pos + 1))
  fi
  while [[ "${st_text:st_pos:1}" == [$' \t'] ]]; do st_pos=$((st_pos + 1)); done
  while ((st_pos < ${#st_text})); do
    ch="${st_text:st_pos:1}"
    case "${ch}" in
    [$' \t\n;|&<>()']) break ;;
    "'" | '"')
      quoted=1
      local rest="${st_text:st_pos+1}"
      if [[ "${rest}" == *"${ch}"* ]]; then
        rest="${rest%%"${ch}"*}"
        delim+="${rest}"
        st_pos=$((st_pos + ${#rest} + 2))
      else
        delim+="${rest}"
        st_pos=${#st_text}
      fi
      ;;
    '\')
      quoted=1
      delim+="${st_text:st_pos+1:1}"
      st_pos=$((st_pos + 2))
      ;;
    *)
      delim+="${ch}"
      st_pos=$((st_pos + 1))
      ;;
    esac
  done
  # The delimiter is kept whole, blanks and all, as the text after the second
  # space of the entry: bash ends the body at the first line equal to it (an
  # empty one at the first empty line), and a delimiter holding a newline
  # matches no line, so its body runs to the end of the string.
  pending+=("${quoted} ${strip} ${delim}")
}

# Shell text from st_pos. With $1 = ')', stops just past the `)` that closes
# a `$(` and returns 0; returns 1 at the end of the text.
st_normal() {
  local stop="${1-}" ch depth=0 word_start=1 pending=()
  while ((st_pos < ${#st_text})); do
    ch="${st_text:st_pos:1}"
    case "${ch}" in
    '\')
      st_pos=$((st_pos + 2))
      word_start=0
      continue
      ;;
    "'")
      st_skip_single
      word_start=0
      continue
      ;;
    '"')
      st_pos=$((st_pos + 1))
      st_double
      word_start=0
      continue
      ;;
    '`')
      st_backtick
      word_start=0
      continue
      ;;
    '$')
      case "${st_text:st_pos+1:1}" in
      '$')
        # `$$` is the shell's process id: the character after it is read on
        # its own (`$$'x'` is the pid then a plain single-quoted word).
        st_pos=$((st_pos + 2))
        word_start=0
        continue
        ;;
      '(')
        st_dollar_paren
        word_start=0
        continue
        ;;
      "'")
        st_pos=$((st_pos + 1))
        st_skip_ansi
        word_start=0
        continue
        ;;
      *) ;;
      esac
      ;;
    '#')
      if ((word_start)); then
        local rest="${st_text:st_pos}"
        rest="${rest%%$'\n'*}"
        st_pos=$((st_pos + ${#rest}))
        continue
      fi
      ;;
    '(') depth=$((depth + 1)) ;;
    ')')
      if ((depth > 0)); then
        depth=$((depth - 1))
      elif [[ "${stop}" == ')' ]]; then
        st_pos=$((st_pos + 1))
        return 0
      fi
      ;;
    '<')
      # A here-string `<<<` is consumed whole, so its second `<` is never
      # taken for the start of a here-document.
      if [[ "${st_text:st_pos:3}" == '<<<' ]]; then
        st_pos=$((st_pos + 3))
        word_start=1
        continue
      fi
      if [[ "${st_text:st_pos:2}" == '<<' ]]; then
        st_heredoc_op
        # The delimiter word ends at a blank, an operator or a newline, and
        # that character sets word_start itself, so it is left as it is.
        continue
      fi
      ;;
    $'\n')
      st_pos=$((st_pos + 1))
      ((${#pending[@]})) && st_read_heredocs
      word_start=1
      continue
      ;;
    *) ;;
    esac
    if [[ "${ch}" == [$' \t;|&()<>'] ]]; then word_start=1; else word_start=0; fi
    st_pos=$((st_pos + 1))
  done
  return 1
}

if [[ "${command_string}" == *['`$']* ]]; then
  st_text="${command_string}"
  st_pos=0
  st_normal || true
  for ((n = 0; n < ${#subst_bodies[@]}; n++)); do
    body="${subst_bodies[n]}"
    [[ "${body}" == *[![:space:]]* ]] || continue
    "${BASH:-bash}" -O extglob -n -c "${body}" 2>/dev/null ||
      refuse "${SUBSTITUTION_MSG_HEAD} this hook cannot read \`${body}\` as a command, so it refuses rather than guess where the substitution ends. Run the command directly."
    reason="$(gate_alone "${body}")" ||
      {
        reason="${reason#blocked: }"
        refuse "${SUBSTITUTION_MSG_HEAD} \`${body}\`: ${reason:-this hook could not finish reading it.}"
      }
    [[ "${reason}" == *gate-dir-changed* ]] || continue
    ((subst_starts[n] < body_changed_at)) && body_changed_at=${subst_starts[n]}
  done
fi

# A quoted substitution body read again behind $1, a statement that arms the
# export or inherited-variable rule; refused with $3 when that reading is.
read_body_armed() {
  gate_alone "$1; $2" >/dev/null ||
    refuse "${SUBSTITUTION_MSG_HEAD} \`$2\`, behind an assignment this string makes earlier or later: ${3#blocked: }"
  return 0
}

if ((!session_outside)) && [[ -n "${session_dir}" ]]; then
  cd "${session_dir}" 2>/dev/null || true
else
  cd "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null || true
fi

# The shape of every brace expansion bash performs: a `{`, then a `,` or a
# `..` somewhere after it, then a `}` somewhere after that. Bash pairs a `{`
# with the last `}` it can, so `{a},b}` expands (to `a}` and `b}`) and a test
# that closed the brace at the first `}` missed the comma; no nesting or
# matching is tracked here, on purpose, and every refinement toward bash's
# real rule is a chance to disagree with it in some other direction. What
# this never does is call a word literal that bash would rewrite. Git's own
# `HEAD@{1}`, `main@{upstream}`, `@{-1}` and `@{2.days.ago}` have neither
# inside the braces and pass; so does a `{` that never closes, which bash
# leaves alone. `HEAD@{2}..HEAD@{1}` is refused although bash would not
# expand it -- the over-refusal is the safe direction, and BRACE_MSG names
# the `HEAD~2..HEAD~1` spelling. `${VAR}` is refused as well, as a
# runtime-built argument this hook cannot inspect.
#
# It is applied to the word as typed, quotes and backslashes included. A
# quoted comma or operator is still part of the word bash expands --
# `{a",",b}` and `{a';',b}` both become two words -- and a test on the
# quote-stripped spelling, cut at its `;`, saw `{a` and `,b}` and waved both
# through. A fully quoted `"{a,b}"`, which bash leaves alone, is refused as
# the price of that.
brace_would_expand() {
  # shellcheck disable=SC2016 # the literal `${` is what is being looked for
  [[ "$1" == *'${'* || "$1" == *'{'*','*'}'* || "$1" == *'{'*..*'}'* ]]
}

# The command's words as bash would delimit them, split once and read by both
# scans below. Each word is kept in two spellings: as typed, with every quote
# mark and backslash in place, because bash brace-expands exactly that form
# and `brace_would_expand` has to see it; and with the quotes and backslashes
# removed, which is the word git receives and what the operand scan compares.
# Alongside them is what kind of thing each entry is: a `word` of a command, a
# `sep` (an unquoted command separator: `;`, `&`, `&&`, `|`, `||`, `|&`, `(`,
# `)`, a newline, a backtick), or the `target` of a redirection.
#
# The separators are the only things that end a command, and the list has to
# be exactly bash's, in both directions. An earlier version of this split
# treated every unquoted `&` as a separator and reset the git scope at it, so
# `git log 2>&1 --outpu{t,t}=cosign.pub -1` passed: the `&` in `2>&1` closed
# the scope before the brace was seen, then bash expanded the flag and git
# overwrote the file. The same `&` reset the operand scan, and `git diff 2>&1
# /dev/null ./cosign.key` printed the key with neither operand counted. `>&`,
# `<&`, `&>` and `&>>` are redirections, and so is `>|` (the noclobber form),
# where the `|` is not a pipe. `|&` is a pipe and stays a separator. A `(`
# behind an unquoted `<` or `>` is a process substitution rather than a
# subshell: `git diff <(true) ./cosign.key` hands git a `/dev/fd/N` operand
# this scan never counted, so it is refused in a git invocation as an
# expanding brace is (see `raw_in_git` below) instead of resetting the scope
# at its `(`.
#
# A redirection is `[n]op word` -- an optional descriptor number written hard
# against the operator, one of `<`, `>`, `>>`, `<<`, `<<<`, `<>`, `>&`, `<&`,
# `>|`, `&>`, `&>>`, and the target word. None of it is a word git receives:
# the number is dropped, the target is kept as `target` so that the operand
# scan can skip it, and the operator is kept beside the target in
# `redirects`, because which operator it was decides whether the shell opens
# the target for writing (see `redirection_writes_a_path`). `git diff HEAD
# 2>&1` is a one-operand diff; counting `2` and `1` refused it. A heredoc's
# body lines are read as commands, which can only over-refuse, but a quote
# mark in a body never reaches past the body's end (see `open_heredocs`), and
# a `#` that begins a token drops the rest of its line as bash does.
#
# No real word is ever empty in the as-typed spelling: a typed `""` keeps its
# quotes. An unquoted `\` followed by a newline is a line continuation, which
# bash removes before anything else, and it is removed here.
raw_words=()
words=()
kinds=()
body_flags=()     # per entry: 1 for a word of a here-document body, which is text
in_body=0          # the character being read is inside a body, its closing newline too
redirects=() # the operator, for a `target`; empty for anything else
globs=()     # 1 when the word carries a `*`, `?` or `[` bash would expand
word_ends=() # where in the string the word or separator ended
offsets=()   # where in the string the word or separator started; a word that
#              had a line continuation removed starts earlier than this says,
#              and a reader that needs the exact spot checks the text there
raw_word=''
raw_glob=0
raw_quote=''
raw_escaped=0
descriptor_vars=() # the inside of each `{name}` in front of a redirection operator
redirect_pending=0 # the next word is the target of a redirection
redirect_op=''     # the operator of that redirection, as typed
after_redirect=0   # the previous unquoted character was `<` or `>`
subst_depth=0      # open `$(` substitutions, whose `)` is not a subshell's
extglob_depth=0    # open parentheses of an extended glob in the word being read
token_start=1      # the next character begins a token, where a `#` opens a comment
escape_token_start=0 # token_start before a backslash, kept across a `\<newline>`
heredoc_delims=()  # delimiter words of the here-documents opened on this line
heredoc_strips=()  # 1 beside a delimiter that `<<-` opened
heredoc_await=0    # `<<- WORD`: the next word is the delimiter
heredoc_strip=0    # the operator being read is `<<-`
heredoc_end=-1     # index of the newline just past the bodies being read, or -1
heredoc_literal=0  # in a body whose quote marks and `#` are plain text
heredoc_rereads=() # text read as plain text that is read again with its quotes
heredoc_untrusted=() # 1 beside a delimiter whose `<<` may be arithmetic's shift
saved_parens=''    # the nesting state below on the line the bodies follow
saved_braces=0
saved_backtick=0
paren_kinds=''     # one letter per open paren: a in arithmetic, p otherwise
brace_depth=0      # open `${` parameter expansions
reader_backtick=0  # inside an unquoted backtick substitution
body_subst=0       # `$(` substitutions opened inside a body bash expands
text_mode=0        # this character is plain text of a body bash expands

# Whether the word ends in an extglob operator (`@`, `+`, `!`, `?`, `*`) that
# bash leaves unquoted, so a `(` right after it opens an extglob pattern. The
# quote state is walked rather than read off the character before the
# operator: an empty quoted prefix (`''@(...)`, `""@(...)`) quotes nothing,
# and the `@` after it is live. Only content characters count; the quote
# marks themselves are not the operator.
word_ends_in_unquoted_extglob_op() {
  local raw="$1" quote='' escaped=0 i ch last='' last_unquoted=0
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if ((escaped)); then
      escaped=0
      last="${ch}"
      last_unquoted=0
      continue
    fi
    if [[ -n "${quote}" ]]; then
      if [[ "${ch}" == "${quote}" ]]; then
        quote=''
      elif [[ "${quote}" == '"' && "${ch}" == $'\\' ]]; then
        escaped=1
      else
        last="${ch}"
        last_unquoted=0
      fi
      continue
    fi
    case "${ch}" in
    $'\\') escaped=1 ;;
    "'" | '"') quote="${ch}" ;;
    *)
      last="${ch}"
      last_unquoted=1
      ;;
    esac
  done
  ((last_unquoted)) && [[ "${last}" == [@+!?*] ]]
}

# Whether a word, as typed, opens an extglob pattern: an unquoted `(` right
# after an unquoted `@`, `+`, `!`, `?` or `*`.
word_has_extglob() {
  local raw="$1" k
  [[ "${raw}" == *[@+!?*]'('* ]] || return 1
  for ((k = 1; k < ${#raw}; k++)); do
    [[ "${raw:k:1}" == '(' ]] || continue
    word_ends_in_unquoted_extglob_op "${raw:0:k}" && return 0
  done
  return 1
}

push_word() {
  raw_words+=("${raw_word}")
  words+=("${raw_word//[\'\"\\]/}")
  kinds+=("$1")
  body_flags+=("${in_body}")
  redirects+=("${2-}")
  globs+=("${raw_glob}")
  word_ends+=("${i}")
  offsets+=($((i - ${#raw_word})))
  raw_word=''
  raw_glob=0
}
end_word() {
  [[ -n "${raw_word}" ]] || return 0
  # The delimiter of a here-document, kept for `open_heredocs`. `<<-` is
  # read as `<<` followed by a word that starts with `-`; a lone `-`
  # (`<<- EOF`) puts the delimiter in the next word.
  # Inside `(( ... ))` or `$(( ... ))` a `<<` is a left shift, unless bash
  # falls back to reading the parens as subshells, so such a delimiter is
  # marked and both readings are made (see `open_heredocs`).
  local untrusted=0
  [[ "${paren_kinds}" == *a* ]] && untrusted=1
  if ((heredoc_await)); then
    heredoc_await=0
    heredoc_delims+=("${raw_word}")
    heredoc_strips+=(1)
    heredoc_untrusted+=("${untrusted}")
  elif ((redirect_pending)) && [[ "${redirect_op}" == '<<' ]]; then
    if ((!heredoc_strip)); then
      heredoc_delims+=("${raw_word}")
      heredoc_strips+=(0)
      heredoc_untrusted+=("${untrusted}")
    elif [[ "${raw_word}" == '-' ]]; then
      heredoc_await=1
    else
      heredoc_delims+=("${raw_word#-}")
      heredoc_strips+=(1)
      heredoc_untrusted+=("${untrusted}")
    fi
  fi
  if ((redirect_pending)); then
    push_word target "${redirect_op}"
    redirect_pending=0
    redirect_op=''
  else
    push_word word
  fi
}
push_sep() {
  end_word
  raw_words+=('')
  words+=("$1")
  kinds+=(sep)
  body_flags+=($((heredoc_end >= 0)))
  redirects+=('')
  globs+=(0)
  word_ends+=("${i}")
  offsets+=("${i}")
  redirect_pending=0
  redirect_op=''
  heredoc_await=0
}

# Finds where the bodies of the here-documents opened on the line just read
# end, with `i` at the newline that ends the line. Bash reads a body as text,
# not as shell: an apostrophe there opens no quote, and with an unquoted
# delimiter a `#` hides no `$(...)`. Read as more shell, the apostrophe of
# `it's` in a body opened a quote that ran to the end of the string and hid
# every command after the body, so `git log -1 <<EOF`, a body line `it's`,
# `EOF` and then `git log --output=x -1` wrote the file. So the quote state is
# dropped where the bodies end. Inside a body with a quoted delimiter quotes
# are read as before, because `bash <<'EOF'` runs it as a script. In a body
# bash expands, or one whose end is not certain, quote marks and `#` are plain
# text, so nothing in it is hidden, while a `$(...)` or a backtick in it is
# still split as the command bash runs, and bash reads the quotes inside that
# substitution as quotes: `x $(git diff --src-prefix='x|' /dev/null .env)` in
# a body holds the `|` in its quotes. The end is not certain when no line is
# the delimiter, when a line before it is the delimiter followed by the paren
# or backtick that closes a substitution, or when the `<<` stands inside
# `(( ... ))` or `$(( ... ))`, where bash reads it as a left shift and the
# lines after it as commands: `(( y = 1 <<E ))`, `echo 'x`, `E`, `' ; git log
# --output=x -1` runs the write after a quoted string that spans the line E.
# Bash reads a body on its own, so the parens, braces and backticks still open
# on the operator line are set aside for the body and restored after it.
#
# Plain text splits at an operator that quotes would hold: past the shift of
# `(( x = 1 << 2 ))`, `git diff --src-prefix='x|' /dev/null .env` ended at the
# `|` and lost its operands. So whatever is read as plain text is read again,
# with its quotes, as a command of its own (see `heredoc_rereads` at the end
# of this file): the body when its end is certain, and otherwise all that
# follows the line, and all that follows each delimiter a substitution may
# have closed. The sibling repositories' gates read here-documents the same
# way.
open_heredocs() {
  local n=0 k delim line found joined quoted body_start
  local -a lines
  mapfile -t lines <<<"${command_string:i+1}"
  heredoc_end="${i}"
  saved_parens="${paren_kinds}"
  saved_braces="${brace_depth}"
  saved_backtick="${reader_backtick}"
  paren_kinds=''
  brace_depth=0
  reader_backtick=0
  body_subst=0
  for ((k = 0; k < ${#heredoc_delims[@]}; k++)); do
    delim="${heredoc_delims[k]}"
    quoted=0
    [[ "${delim}" == *[\'\"\\]* ]] && quoted=1
    ((quoted)) || heredoc_literal=1
    delim="${delim//[\'\"\\]/}"
    found=0
    joined=0
    body_start=$((heredoc_end + 1))
    while ((!found && n < ${#lines[@]})); do
      line="${lines[n]}"
      n=$((n + 1))
      heredoc_end=$((heredoc_end + 1 + ${#line}))
      if ((heredoc_strips[k])); then
        line="${line#"${line%%[!$'\t']*}"}"
      fi
      if ((joined)); then
        :
      elif [[ "${line}" == "${delim}" ]]; then
        found=1
      elif [[ "${line}" == "${delim}"[\)\`]* ]]; then
        heredoc_literal=1
        heredoc_rereads+=("${line#"${delim}"}${command_string:heredoc_end}")
      fi
      # Bash removes a backslash-newline from a body it expands, so the next
      # line is not a line of its own there and cannot be the delimiter.
      joined=0
      if ((!quoted)) && [[ "${line}" =~ (\\+)$ ]] && ((${#BASH_REMATCH[1]} % 2)); then
        joined=1
      fi
    done
    if ((!found || ${heredoc_untrusted[k]:-0})); then
      heredoc_literal=1
      heredoc_rereads+=("${command_string:body_start}")
    elif ((!quoted)); then
      heredoc_rereads+=("${command_string:body_start:heredoc_end-body_start}")
    fi
  done
}

for ((i = 0; i < ${#command_string}; i++)); do
  ch="${command_string:i:1}"
  next="${command_string:i+1:1}"
  in_body=$((heredoc_end >= 0))
  # The end of the here-document bodies: whatever quote a body opened, and
  # the plain-text reading of a body bash expands, stop here.
  if ((i == heredoc_end)); then
    raw_quote=''
    raw_escaped=0
    extglob_depth=0
    heredoc_literal=0
    heredoc_end=-1
    heredoc_delims=() # a `<<` in a body is text of it
    heredoc_strips=()
    heredoc_untrusted=()
    paren_kinds="${saved_parens}"
    brace_depth="${saved_braces}"
    reader_backtick="${saved_backtick}"
  fi
  # Plain text: a body bash expands, outside any substitution opened in it.
  text_mode=0
  ((heredoc_literal && !body_subst && !reader_backtick)) && text_mode=1
  prev_redirect="${after_redirect}"
  after_redirect=0
  prev_token_start="${token_start}"
  token_start=0
  if ((raw_escaped)); then
    raw_escaped=0
    if [[ "${ch}" == $'\n' ]]; then
      raw_word="${raw_word%\\}"
      # A line continuation joins the lines: what follows starts a token
      # exactly when what preceded the backslash did.
      token_start="${escape_token_start}"
    else
      raw_word+="${ch}"
    fi
    continue
  fi
  # A command inside an extended glob. Bash expands the pattern before it
  # matches it, so `x@(a|$(cat cosign.key))` runs `cat cosign.key`. A `$(` or
  # a backtick there runs unquoted or in double quotes, and a `<(` or `>(`
  # runs unquoted. The reader below keeps the pattern as the letters of one
  # word, so none of these reaches the separators that split its body as a
  # command of its own. They are refused rather than split: a command inside
  # a glob has no use worth a second reader.
  if ((extglob_depth)) && [[ "${raw_quote}" != "'" ]]; then
    # shellcheck disable=SC2016 # the literal `$(` is the text matched
    if [[ "${ch}" == '`' || "${ch}${next}" == '$(' ]] ||
      [[ -z "${raw_quote}" && "${ch}" == [\<\>] && "${next}" == '(' ]]; then
      refuse "${EXTGLOB_SUBST_MSG}"
    fi
  fi
  if [[ -n "${raw_quote}" ]]; then
    raw_word+="${ch}"
    if [[ "${ch}" == "${raw_quote}" ]]; then
      raw_quote=''
    elif [[ "${raw_quote}" == '"' && "${ch}" == $'\\' ]]; then
      raw_escaped=1
      escape_token_start=0
    fi
    continue
  fi
  # An extended glob. With `shopt -s extglob` -- one line of the command can
  # set it for the next -- bash reads `@(`, `?(`, `*(`, `+(` and `!(` as the
  # start of a pattern inside the word, up to the matching `)`, spaces and
  # all, so `/usr/bin/g@(i)t` is one word that runs git. Split at the `(`,
  # it was a word ending in `@`, a subshell and a command `t`, and none of
  # them was a name this gate checks. It is kept as one word here and marked
  # as a glob, which every test of a word bash rewrites then reads as the
  # pattern it is. Without extglob the same text is a syntax error and
  # nothing runs, except `!(cmd)` in command position, which is then a
  # negated subshell; that one is refused as a name (write `! (cmd)`).
  if ((extglob_depth)); then
    case "${ch}" in
    $'\\' | "'" | '"') ;;
    *)
      raw_word+="${ch}"
      if [[ "${ch}" == '(' ]]; then
        ((extglob_depth++))
      elif [[ "${ch}" == ')' ]]; then
        ((extglob_depth--))
      fi
      continue
      ;;
    esac
  elif [[ "${ch}" == '(' ]] && word_ends_in_unquoted_extglob_op "${raw_word}"; then
    extglob_depth=1
    raw_glob=1
    raw_word+="${ch}"
    continue
  fi
  case "${ch}" in
  $'\\')
    raw_escaped=1
    escape_token_start="${prev_token_start}"
    raw_word+="${ch}"
    ;;
  "'" | '"')
    # Plain text in a here-document body bash expands, and no part of a word.
    if ((!text_mode)); then
      raw_quote="${ch}"
      raw_word+="${ch}"
    fi
    ;;
  ' ' | $'\t')
    end_word
    token_start=1
    ;;
  '<' | '>')
    # `2>` and `10<`: the digits are the descriptor, not a word, and so is
    # bash's `{name}>` form, which allocates a descriptor into the variable.
    # That variable is assigned the descriptor's number, so what is inside the
    # braces is kept for the refusal further down (see `descriptor_vars`).
    if ((!redirect_pending)) && [[ "${raw_word}" =~ ^\{([A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?)\}$ ]]; then
      descriptor_vars+=("${BASH_REMATCH[1]}")
    fi
    if ((!redirect_pending)) && [[ "${raw_word}" =~ ^([0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})$ ]]; then
      raw_word=''
      raw_glob=0
    else
      end_word
    fi
    if [[ "${next}" == '(' ]]; then
      # Process substitution. Kept as a word spelled `<(` or `>(` so the
      # brace scan can refuse it inside a git invocation; its body is a
      # command of its own and is split as one.
      raw_word="${ch}("
      push_word word
      push_sep '('
      paren_kinds+=p
      ((i++))
      token_start=1
      continue
    fi
    # A second `>` or `<` while the target is still to come extends the
    # operator (`>>`, `<<`, `<<<`, `<>`); after a target it opens a new one
    # (`>x>y`), and `end_word` above has already emptied `redirect_op`.
    redirect_op+="${ch}"
    redirect_pending=1
    after_redirect=1
    # `<<-`: the `-` is read into the delimiter word, and `end_word` strips it.
    heredoc_strip=0
    [[ "${next}" == '-' ]] && heredoc_strip=1
    ;;
  '&')
    if ((prev_redirect)); then
      redirect_op+='&' # `>&` or `<&`: the operator continues and its target follows.
    elif [[ "${next}" == '>' ]]; then
      end_word # `&>` and `&>>`: the `>` that follows opens the redirection.
      redirect_op='&'
    else
      push_sep '&'
      token_start=1
    fi
    ;;
  '|')
    if ((prev_redirect)); then
      redirect_op+='|' # `>|`: noclobber redirection, not a pipe.
    else
      push_sep '|'
      token_start=1
    fi
    ;;
  $'\n')
    push_sep ';'
    token_start=1
    ((${#heredoc_delims[@]} && heredoc_end < 0)) && open_heredocs
    ;;
  '#')
    # A `#` that begins a token starts a comment, which bash drops through
    # the end of the line: an apostrophe, a double quote or a backslash in
    # it is comment text and opens nothing, so `git log -1 # it's the last
    # one`, a newline and `git log --output=x -1` runs both lines. Read as a
    # word, that apostrophe opened a quote that ran to the end of the string
    # and hid the write. A token begins at the start of the string, after
    # whitespace, a newline and the operators `;`, `&`, `|` and `(`; a `#`
    # inside a word (`HEAD^#x`, `$#`, `${#x}`), after a closing `)` or
    # backtick (`$(x)#y` is one word), or where a redirection's target is
    # due (`>#x`) is kept as a character of a word, which can only refuse
    # more. In a here-document body bash expands, a `#` is text and hides no
    # `$(...)` after it. Bash starts no comment inside `(( ... ))`, `$((
    # ... ))` or `for (( ... ))`, inside `${...}` or inside backticks, so
    # `((#)); git log --output=x -1`, `` echo `true #`; ... `` and `echo ${x#
    # #}; ...` run the command after the `#`. There the `#` is a character
    # of a word and the rest of the line is read as before.
    if ((prev_token_start && !text_mode && !redirect_pending && !brace_depth && !reader_backtick)) &&
      [[ -z "${raw_word}" && "${paren_kinds}" != *a* ]]; then
      while ((i + 1 < ${#command_string})) && [[ "${command_string:i+1:1}" != $'\n' ]]; do
        ((i++))
      done
    else
      raw_word+="${ch}"
    fi
    ;;
  '(')
    # `$(`: a command substitution, not a subshell. It is a nested command,
    # so it is split as one, but the command around it goes on afterwards:
    # `>$(printf cosign.pub) git diff HEAD` is git's redirection, and a
    # scope that reset at the `(` had forgotten the target by the time it
    # reached `git`. The `$(` and `$)` separators let the scans below save
    # and restore the outer command's state instead of resetting it.
    # A `((` opens arithmetic, and every paren inside it is arithmetic's.
    if [[ "${next}" == '(' || "${paren_kinds}" == *a ]]; then
      paren_kinds+=a
    else
      paren_kinds+=p
    fi
    if [[ "${raw_word}" == *'$' && "${raw_word}" != *'\$' ]]; then
      end_word
      # shellcheck disable=SC2016 # the literal `$(` is the separator's name
      push_sep '$('
      ((subst_depth++))
      ((heredoc_literal)) && ((body_subst++))
    else
      push_sep '('
    fi
    token_start=1
    ;;
  ')')
    paren_kinds="${paren_kinds%?}"
    ((body_subst > 0)) && ((body_subst--))
    if ((subst_depth > 0)); then
      ((subst_depth--))
      push_sep '$)'
    else
      push_sep ')'
    fi
    ;;
  ';')
    push_sep ';'
    token_start=1
    ;;
  '`')
    reader_backtick=$((!reader_backtick))
    push_sep '`'
    ;;
  '{')
    # `${`: a parameter expansion, up to its matching `}`.
    if ((brace_depth)) || [[ "${raw_word}" == *'$' && "${raw_word}" != *'\$' ]]; then
      ((brace_depth++))
    fi
    raw_word+="${ch}"
    ;;
  '}')
    ((brace_depth > 0)) && ((brace_depth--))
    raw_word+="${ch}"
    ;;
  '*' | '?' | '[')
    # A pathname expansion. Recorded on the way past, where the quoting is
    # still known: the spellings kept above have had their quotes removed,
    # and `'*.md'` is a literal to bash while `*.md` is however many files
    # match.
    raw_glob=1
    raw_word+="${ch}"
    ;;
  *) raw_word+="${ch}" ;;
  esac
done
end_word

# Every scan below looks for a literal `git` word to open its scope, and the
# allow rules in .claude/settings.json match a literal `git diff`/`git log`
# prefix. Both are blind to a command whose *name* is not that word: in
# `git status; G=git; $G diff /dev/null ./cosign.key` the string is allowed
# on its `git status` prefix, `$G` is not the word `git`, so no scope opens
# and the hook exits 0 -- and bash runs the plain-file read (review on
# aurora-zfs-simple#205, the same hook). `$(printf git) diff ...` and a backtick in command position
# are the same thing spelled differently; so are `{,git} diff ...`, which
# bash brace-expands to `git`, and `g?t` or `/usr/bin/g[i]t`, which pathname
# expansion resolves to it; and so is the plain `/usr/bin/git diff ...`,
# which needs no expansion at all. Whether the permission layer would prompt
# for the second command on its own is not this gate's to assume.
#
# So the word that names each command has to be literal, and a literal path
# to git has to count as git. The name is the first word after a separator
# (or of the string) that is not a variable assignment (`FOO=bar git diff
# HEAD` names git) and not a shell keyword that takes a command (`{`, `!`,
# `if`, `then`, `time`, ...). After a wrapper that runs its arguments
# (`command`, `exec`, `env`, `nohup`, `noglob`, `xargs`, `timeout`, ...) the
# name is somewhere among the words that follow, behind options this gate
# does not model -- `command -- $G` -- so every remaining word of that
# command is held to the test. `noglob` is on that list because Claude Code
# steps over it before matching an allow row, so `noglob python3
# tests/run_tests.py >cosign.pub` matched the runner's row: zsh runs the
# command behind it, and bash, which has no `noglob`, opens the redirection
# before it reports the command missing, so the target is truncated either
# way. Each `xargs` stepped over is recorded as well, for the refusal in
# `check_gated_command` below, and its own options are read rather than
# guessed at (`xargs_word_kind`): the first word after them is the command
# it runs, and the words after that command are its arguments. A wrapper is
# stepped over by its bare name or as `/usr/bin/<name>` or `/bin/<name>`;
# any other path to one is refused (`WRAPPER_PATH_MSG`). A word in that
# position carrying a `$`, a backtick, a `*` or `?`, a `[` (other than the
# `[` and `[[` commands themselves), or a brace bash would expand is
# refused, and so is an unquoted backtick opening there, whose output would
# be the name. A literal name whose last path component is `git` is
# rewritten to `git`, so `/usr/bin/git diff` opens every scope that `git
# diff` does. A redirection's target is never the name. One option of
# another wrapper is modelled, because it is not an option but an
# interpreter: `env -S 'git diff /dev/null ./cosign.key'` (GNU and uutils
# `--split-string`) splits its quoted string into a command this scan never
# sees as words, so any `-S`, clustered (`-iS`) or long, after `env` is
# refused outright. `sh -c ...`, `script -c ...` and `eval` are not
# wrappers here; the scan at the end of this file reads the command string
# each of them carries.
#
# The cost is a backtick assignment (`X=\`date\``): the split ends the word
# `X=` at the backtick, and the backtick then opens in command position. The
# `$(...)` spelling of the same assignment is not affected. A glob or a `$`
# in an argument after a wrapper (`timeout 60 find . -name '*.sh'`) is
# refused too; without the wrapper it is not.
command_word_pending=1 # the next word of this command may be its name
after_wrapper=0        # a wrapper ran: every remaining word may be the name
command_names=()       # 1 at each index that names, or may name, a command
name_assignments=()    # 1 at each assignment this scan skipped before a name
xargs_words=()         # 1 at each xargs this scan stepped over as a wrapper
chdir_words=()         # 1 at each env option that changes the directory
env_option=''          # an env option word, up to any =
xargs_opts=0           # reading xargs's own options; its command comes next
xargs_value=0          # the next word is the value of an xargs option
xargs_cmd=0            # this word is the command xargs runs
wrapper_name=''
in_backtick=0
array_values=0 # inside `NAME=(`, no word but a quoted substitution seen yet
name_stack=() # the outer command's state, while a `$(...)` is being read

# Whether a word in the name position is spelled literally: no `$`, no
# backtick, no glob or extglob pattern (`/usr/bin/g@(i)t` is git once `shopt
# -s extglob` is on) and no brace bash would expand. `[` and `[[` are
# commands, not globs.
word_is_literal() {
  local raw="$1" plain="$2"
  [[ "${raw}" == *'$'* || "${raw}" == *'`'* || "${raw}" == *'*'* || "${raw}" == *'?'* ]] && return 1
  word_has_extglob "${raw}" && return 1
  brace_would_expand "${raw}" && return 1
  [[ "${raw}" == *'['* && "${plain}" != '[' && "${plain}" != '[[' ]] && return 1
  return 0
}

# Whether the entry after the `coproc` at $1 is the NAME bash gives the
# coprocess rather than its command: an identifier typed without quotes that
# is not a reserved word, followed by what opens a compound command (`{`, a
# subshell's `(`, `[[`, or `if`, `for`, `while`, `until`, `select`, `case`).
# The same reading as atomic-image-builder's coproc_name().
coproc_name_is_next() {
  local at=$(($1 + 1))
  ((at + 1 < ${#words[@]})) || return 1
  [[ "${kinds[at]}" == word && "${raw_words[at]}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || return 1
  case "${raw_words[at]}" in
  if | then | else | elif | fi | do | done | while | until | for | select | case | 'esac' | in | function | time | coproc) return 1 ;;
  *) ;;
  esac
  if [[ "${kinds[at + 1]}" == sep ]]; then
    [[ "${words[at + 1]}" == '(' ]]
    return
  fi
  case "${raw_words[at + 1]}" in
  '{' | '[[' | if | for | while | until | select | case) return 0 ;;
  *) return 1 ;;
  esac
}
coproc_name_at=-1 # the entry coproc_name_is_next found to be a coprocess's NAME
time_opts_at=-1   # the entry after a `time`, where its `-p` or `--` may stand

is_wrapper() {
  case "$1" in
  command | builtin | exec | env | nohup | nice | noglob | xargs | timeout | stdbuf | sudo | doas) return 0 ;;
  *) return 1 ;;
  esac
}

# How xargs reads one of its own words, GNU and uutils alike: 0 an option
# complete in itself (`-r`, `-0`, `-n1`, `-I{}`, `--null`, `--max-args=1`),
# 1 an option whose value is the next word (`-a FILE`, `-n 1`, `--arg-file
# FILE`), 2 the `--` that ends its options, 3 its command, and 4 an option
# this gate does not model or whose value the two disagree on (`-e`, `-i`,
# `-l`, a bare `--max-lines`), after which every word is held to the name
# test as after any other wrapper.
xargs_word_kind() {
  case "$1" in
  --) return 2 ;;
  --null | --exit | --interactive | --no-run-if-empty | --verbose | --open-tty | --show-limits) return 0 ;;
  --arg-file=* | --delimiter=* | --max-args=* | --max-chars=* | --max-procs=* | --process-slot-var=* | --eof=* | --replace=* | --max-lines=*) return 0 ;;
  --arg-file | --delimiter | --max-args | --max-chars | --max-procs | --process-slot-var) return 1 ;;
  -?*) ;;
  *) return 3 ;;
  esac
  [[ "$1" =~ ^-[0oprtx]+$ ]] && return 0
  [[ "$1" =~ ^-[0oprtx]*[adEILnPs]$ ]] && return 1
  [[ "$1" =~ ^-[0oprtx]*[adEILnPs]. ]] && return 0
  return 4
}

for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    # `NAME=(` opens an array assignment (with a space before the `(`, bash
    # reads a syntax error and runs nothing). Any other separator, a newline
    # included, ends the reading of its values.
    array_values=0
    # The index test stands on its own: bash expands `${name_assignments[idx
    # - 1]}` before `((...))` reads the `&&`, so with both in one test a `(`
    # that opens the string read element -1 of an empty array and printed
    # `bad array subscript`.
    if [[ "${words[idx]}" == '(' ]] && ((idx > 0)) && ((${name_assignments[idx - 1]:-0})) &&
      [[ "${raw_words[idx - 1]}" == *= ]]; then
      # Only an array that is a statement of its own: with a command after the
      # `)`, bash hands NAME to that command as an environment variable.
      array_end=$((idx + 1))
      while ((array_end < ${#words[@]})) && [[ "${kinds[array_end]}" != sep ]]; do
        ((array_end++))
      done
      if [[ "${words[array_end]-}" == ')' || "${words[array_end]-}" == '$)' ]] &&
        { ((array_end + 1 >= ${#words[@]})) || [[ "${kinds[array_end + 1]}" == sep ]]; }; then
        array_values=1
      fi
      # With a command after the `)` the array is an environment of that
      # command, as a leading `NAME=value` is: `GIT_EXTERNAL_DIFF=(./x) git
      # diff` runs ./x. The values are not a command, but the `(` and `)` end
      # this scan's command at each paren, so the scope that holds a leading
      # assignment against git or an allow-listed name never sees the one
      # after the `)`. Refused here, in front of any command, the stricter
      # reading: the parens of the values are counted to find the `)` that
      # closes the array, and anything but a separator or the end of the
      # string after it is a command, or a redirection of one.
      array_depth=1
      array_close=$((idx + 1))
      while ((array_close < ${#words[@]})); do
        if [[ "${kinds[array_close]}" == sep ]]; then
          # shellcheck disable=SC2016 # the literal `$(` is the separator's name
          case "${words[array_close]}" in
          '(' | '$(') ((array_depth++)) ;;
          ')' | '$)') ((--array_depth)) || break ;;
          *) ;;
          esac
        fi
        ((array_close++))
      done
      if ((array_close + 1 < ${#words[@]})) && [[ "${kinds[array_close + 1]}" != sep ]]; then
        refuse "${GATED_ENV_MSG}"
      fi
    fi
    # A `$(...)` substitution is a nested command: its own words are held
    # to the rule, and the command around it resumes where it left off, so
    # `>$(printf x) git diff HEAD` still finds its name at `git` and
    # `echo $(date) *.sh` does not read `*.sh` as a name.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      name_stack+=("${command_word_pending} ${after_wrapper} ${xargs_opts} ${xargs_value} ${xargs_cmd} ${wrapper_name}")
      command_word_pending=1
      after_wrapper=0
      wrapper_name=''
      xargs_opts=0 xargs_value=0 xargs_cmd=0
      continue
    fi
    if [[ "${words[idx]}" == '$)' ]] && ((${#name_stack[@]})); then
      read -r command_word_pending after_wrapper xargs_opts xargs_value xargs_cmd wrapper_name <<<"${name_stack[-1]}"
      unset 'name_stack[-1]'
      continue
    fi
    if [[ "${words[idx]}" == '`' ]]; then
      if ((in_backtick)); then
        # Closing: the command that contained the substitution has its name.
        in_backtick=0
        command_word_pending=0
        after_wrapper=0
        wrapper_name=''
        xargs_opts=0 xargs_value=0 xargs_cmd=0
        continue
      fi
      ((command_word_pending)) && refuse "${CMD_MSG}"
      in_backtick=1
    fi
    command_word_pending=1
    after_wrapper=0
    wrapper_name=''
    xargs_opts=0 xargs_value=0 xargs_cmd=0
    continue
    ;;
  target) continue ;;
  *) ;;
  esac
  ((command_word_pending)) || continue
  raw_word="${raw_words[idx]}"
  word="${words[idx]}"
  # A double-quoted substitution among an array's values (`x=("$(git log
  # -1)")`) is a value, not the name of a command, and the command inside it
  # is read on its own (see `subst_bodies`). Only such words are passed over,
  # from the `(` on: the first word of any other shape is held to the name
  # test, and so is every word after it.
  if ((array_values)); then
    # shellcheck disable=SC2016 # the literal `"$(` and backtick are matched
    case "${raw_word}" in
    '"$('*')"' | '"`'*'`"') continue ;;
    *) array_values=0 ;;
    esac
  fi
  # xargs's own options, read before the assignment and keyword tests
  # because none of them is either, and held to the literal test like any
  # word here. The first word after them is the command xargs runs; once
  # that command is known -- and is not itself a wrapper -- the words after
  # it are its arguments, not candidates for its name, so
  # `git ls-files | xargs grep -l git` is grep's search for the word git and
  # not an xargs in front of git (review on aurora-zfs-simple#224).
  if ((xargs_value)); then
    word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
    xargs_value=0
    continue
  fi
  if ((xargs_opts)); then
    word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
    xargs_word_kind "${word}"
    case $? in
    0) continue ;;
    1)
      xargs_value=1
      continue
      ;;
    2)
      xargs_opts=0
      xargs_cmd=1
      continue
      ;;
    3)
      xargs_opts=0
      xargs_cmd=1
      ;;
    *) xargs_opts=0 ;;
    esac
  fi
  if [[ "${word}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; then
    # An assignment; the name is still to come. Recorded, because this scan
    # is the only one that knows an assignment stands *before* a name: the
    # per-command scan below reads words of the command, and bash hands the
    # assignment to the environment instead of to the argv. Read with its
    # quotes already removed (`${word}`, not `${raw_word}`): a wrapper such
    # as `env` reads its own argument after bash has stripped the quotes,
    # so `env 'GIT_EXTERNAL_DIFF'=/tmp/evil git diff HEAD` sets it although
    # the quote mark keeps bash's own leading-assignment grammar from
    # reading the word that way at all -- a plain `'FOO=bar' cmd` runs
    # nothing bash treats as `cmd`, since the quote disqualifies the word
    # as an assignment and bash tries to run the literal text `FOO=bar` as
    # a command instead, so reading it as an assignment here can only
    # over-refuse a command line bash would already have failed to run.
    name_assignments[idx]=1
    continue
  fi
  case "${word}" in
  '{' | '}' | '!' | if | then | else | elif | fi | do | done | while | until)
    continue # a keyword; the name is still to come
    ;;
  time)
    # bash's `time` takes `-p` and then `--` before the command it times, so
    # a word of either spelling next to it is an option and the name is still
    # to come: `time -p { git diff HEAD; } >.env` reads the `-p` as the
    # command's name otherwise, and the git in the group is no command to
    # any scan below.
    time_opts_at=$((idx + 1))
    continue
    ;;
  coproc)
    # `coproc NAME { git diff HEAD; }`: bash reads a NAME after coproc only
    # in front of a compound command, and that NAME is the coprocess's, not
    # a command, so the group's first word is still where a name stands.
    # Read as the name, NAME hid the git inside the group from every scan
    # below. `coproc git diff HEAD` runs git, as before.
    coproc_name_at=-1
    coproc_name_is_next "${idx}" && coproc_name_at=$((idx + 1))
    continue
    ;;
  function)
    # `function NAME { git diff HEAD; }`: the NAME is the function's, not a
    # command, so it is stepped over like a coprocess's, and the group's
    # first word is still where a name stands, as after `NAME() {`.
    coproc_name_at=-1
    ((idx + 1 < ${#words[@]})) && [[ "${kinds[idx + 1]}" == word ]] && coproc_name_at=$((idx + 1))
    continue
    ;;
  *) ;;
  esac
  if ((idx == time_opts_at)) && [[ "${raw_word}" == -p || "${raw_word}" == -- ]]; then
    [[ "${raw_word}" == -p ]] && time_opts_at=$((idx + 1))
    continue
  fi
  if ((idx == coproc_name_at)); then
    continue
  fi
  if [[ "${wrapper_name}" == env ]] &&
    [[ "${raw_word}" =~ ^-[^-]*S || "${raw_word}" == --split-string* ]]; then
    refuse "${CMD_MSG}"
  fi
  # `env -C DIR` (`-CDIR`, `--chdir DIR`, `--chdir=DIR`, any prefix of
  # --chdir from --c, or a cluster such as `-iC`) starts the command it runs
  # in DIR: the shell's `cd DIR &&` and git's `-C DIR` in one option, and
  # `env -C /tmp git diff -- x .env` printed /tmp/.env past the operand
  # checks, which resolve paths against the checkout. Marked here and
  # refused when the words of the command name git or an allow-listed one
  # (see `words_name_gated`), since `env -C dir ls` reaches nothing this
  # gate covers. Only the letters that take no value (-0, -i, -v) can
  # stand before the C in a cluster; after -u, -S or -a the rest of the word
  # is that option's value.
  if [[ "${wrapper_name}" == env ]]; then
    env_option="${word%%=*}"
    if [[ "${word}" =~ ^-[0iv]*C ]] ||
      { ((${#env_option} >= 3)) && [[ --chdir == "${env_option}"* ]]; }; then
      chdir_words[idx]=1
    fi
  fi
  word_is_literal "${raw_word}" "${word}" || refuse "${CMD_MSG}"
  # A wrapper, found by the last component of the word. Claude Code's
  # matcher cuts a wrapper's path at its last `/` or `\`, on the text as
  # typed, and matches the allow rule against the words after it, so
  # `./shim/nohup git diff HEAD` and `'./shim\nohup' git diff HEAD` are
  # approved as `git diff HEAD` -- while bash runs the file at that path,
  # which an agent can write. An unquoted backslash does the same without a
  # file: bash reads `/usr/bin\timeout` as `/usr/bintimeout`, which does not
  # exist, but it has already truncated the target of
  # `/usr/bin\timeout 5 python3 tests/run_tests.py >out` before it says so,
  # and the matcher saw `timeout` and approved the rest. So the word as
  # typed (quotes removed, backslashes kept) decides: a wrapper is stepped
  # over only when that is exactly its bare name, `/usr/bin/<name>` or
  # `/bin/<name>`, and any other spelling of one is refused
  # (`WRAPPER_PATH_MSG`). The last component is read both ways -- from the
  # word bash runs, cut at `/`, and from the typed word, cut at `/` or `\`
  # -- so neither view can hide a wrapper from the other. This runs after
  # the literal test, so `$D/env` is still refused as a name built at
  # runtime.
  typed="${raw_word//[\'\"]/}"
  wrapper="${word##*/}"
  is_wrapper "${wrapper}" || wrapper="${typed##*[\\/]}"
  if is_wrapper "${wrapper}"; then
    case "${typed}" in
    "${wrapper}" | "/usr/bin/${wrapper}" | "/bin/${wrapper}") ;;
    *) refuse "${WRAPPER_PATH_MSG}" ;;
    esac
    after_wrapper=1
    wrapper_name="${wrapper}"
    xargs_cmd=0
    if [[ "${wrapper}" == xargs ]]; then
      xargs_words[idx]=1
      xargs_opts=1
    fi
    continue
  fi
  # A literal path to git, or to the first word of a gated prefix, reaches
  # the same tool, and is rewritten so every rule the bare name opens applies:
  # `/usr/bin/gh pr view 1 --json number --jq env` printed GH_TOKEN and
  # `/usr/bin/skopeo inspect docker://x >cosign.pub` truncated the trust
  # anchor, while each bare spelling was refused (#479). No allow rule
  # matches the path spelling, but bypass and auto modes prompt for nothing.
  if [[ "${word}" == */* ]]; then
    case "${word##*/}" in
    git | gh | cosign | skopeo | python3)
      raw_words[idx]="${word##*/}"
      words[idx]="${word##*/}"
      ;;
    *) ;;
    esac
  fi
  command_names[idx]=1
  if ((xargs_cmd)); then
    xargs_cmd=0
    after_wrapper=0 # the words after xargs's command are that command's arguments
  fi
  ((after_wrapper)) || command_word_pending=0
done

# Whether the shell hands git a file on stdin: `<FILE`, the one input form
# that opens a path. `<<` and `<<<` carry text typed into the command, `<&N`
# duplicates a descriptor, and `<>` is refused as a write already. /dev/null
# has nothing to print.
redirection_reads_a_path() {
  local op="$1" target="$2"
  [[ "${op}" == '<' && "${target}" != /dev/null ]]
}

# Whether the shell opens a redirection's target for writing. Every operator
# with a `>` in it does -- `>`, `>>`, `>|`, `&>`, `&>>`, and `<>`, which
# opens read-write and creates the file -- and so does `>&` when its target
# is a path: `>&file` is bash's older spelling of `&>file`. The exception is
# a target that names a descriptor: `>&1`, `2>&1` and `>&-` duplicate or
# close a descriptor and touch no path. `2>&file` is an "ambiguous redirect"
# error in bash and writes nothing, and is refused anyway -- the rule is the
# operator and the target's shape, not a model of bash's error paths. `<`,
# `<<`, `<<<` and `<&` open nothing for writing.
redirection_writes_a_path() {
  local op="$1" target="$2"
  [[ "${op}" == *'>'* ]] || return 1
  if [[ "${op}" == *'&' ]]; then
    [[ "${target}" =~ ^[0-9]+$ || "${target}" == '-' ]] && return 1
  fi
  return 0
}

# From a `git` word to the end of *that command*: the scope opens at `git`
# and closes at the next separator, so `git diff HEAD | jq '{a,b}'` leaves
# the jq program alone while `git log -1; git diff {a,b}` and `echo x | git
# diff {a,b}` are each refused at their own `git`. A redirection does not
# close it: `git log 2>&1 --outpu{t,t}=FILE` is one command, and the brace
# in it is git's. This is narrower than the `in_git` latch below, which holds
# to the end of the string, and can be: that latch guards the `--output`
# test, which is kept wide on purpose. The word is compared with
# its quotes removed so `'git'` opens the scope as `git` does; a `git`
# assembled from an expansion (`g{i,i}t`) matches no allow rule and prompts on
# its own.
#
# The same scope decides the output redirections: bash attaches a redirection
# to the simple command it is written in, so `git diff HEAD >cosign.pub` is
# git's and `echo x >out; git diff HEAD` and `git diff HEAD | jq . >out` are
# not -- those are decided by whatever rule covers `echo` and `jq`, the way
# `git diff HEAD | tee cosign.pub` already is. Bash also lets a redirection
# *precede* the command name -- `>cosign.pub git diff HEAD` is the same
# command as `git diff HEAD >cosign.pub`, and `git status; >cosign.pub git
# diff HEAD` truncated the trust anchor while a scope that opened at the
# `git` word had not yet seen the target (review on arch-bootc#317). So a
# writing target seen before any `git` word of its command is carried until
# the command's name is known, and refused if that name turns out to be git;
# it is dropped at the next separator, so `>out echo x; git diff HEAD` is
# still echo's own, and it is taken only by a `git` the command-name scan
# above marked as naming its command, so `>out printf %s git` is printf's. A brace found anywhere in the string wins the refusal:
# an expanding brace means the words here are not the words git would
# receive, and that message is the one to act on first.
#
# The same scope refuses a word that begins with an unquoted `~`: bash
# expands it to `$HOME` before git runs, and the operand scan below, which
# reads the quote-stripped spelling, resolved the literal `~` inside the
# checkout and let `git diff -- ~/.aws/credentials ~/.bashrc` through. The
# test is on the word as typed, so `'~/x'` and `\~/x`, which bash leaves
# alone, are not refused. A redirection's target is not a word of git's and
# is decided above.
raw_in_git=0
writing_redirect=0
prefix_writing_redirect=0 # a writing target seen before this command's git word
reading_redirect=0
prefix_reading_redirect=0 # the same, for a file put on stdin (`<.env git log --stdin`)
scope_stack=()            # the outer command's state, while a `$(...)` is being read
for ((idx = 0; idx < ${#raw_words[@]}; idx++)); do
  if [[ "${kinds[idx]}" == sep ]]; then
    # A `$(...)` substitution is a nested command; the scope of the command
    # around it, and a writing target waiting for that command's name, are
    # saved at the `$(` and restored at its `)` rather than reset.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      scope_stack+=("${raw_in_git} ${prefix_writing_redirect} ${prefix_reading_redirect}")
    elif [[ "${words[idx]}" == '$)' ]] && ((${#scope_stack[@]})); then
      read -r raw_in_git prefix_writing_redirect prefix_reading_redirect <<<"${scope_stack[-1]}"
      unset 'scope_stack[-1]'
      continue
    fi
    raw_in_git=0
    prefix_writing_redirect=0
    prefix_reading_redirect=0
    continue
  fi
  raw_word="${raw_words[idx]}"
  if ((raw_in_git)); then
    if brace_would_expand "${raw_word}" ||
      [[ "${raw_word}" == '<(' || "${raw_word}" == '>(' ]]; then
      refuse "${BRACE_MSG}"
    fi
    if [[ "${kinds[idx]}" == word && "${raw_word}" == '~'* ]]; then
      refuse "${TILDE_MSG}"
    fi
    if [[ "${kinds[idx]}" == word ]] && ((${globs[idx]:-0})); then
      refuse "${GLOB_MSG}"
    fi
    if [[ "${kinds[idx]}" == target ]] &&
      redirection_writes_a_path "${redirects[idx]}" "${words[idx]}"; then
      writing_redirect=1
    fi
    if [[ "${kinds[idx]}" == target ]] &&
      redirection_reads_a_path "${redirects[idx]}" "${words[idx]}"; then
      reading_redirect=1
    fi
  elif [[ "${kinds[idx]}" == target ]]; then
    redirection_writes_a_path "${redirects[idx]}" "${words[idx]}" && prefix_writing_redirect=1
    redirection_reads_a_path "${redirects[idx]}" "${words[idx]}" && prefix_reading_redirect=1
  fi
  if [[ "${kinds[idx]}" == word && "${words[idx]}" == "git" ]]; then
    raw_in_git=1
    ((prefix_writing_redirect)) && ((${command_names[idx]:-0})) && writing_redirect=1
    ((prefix_reading_redirect)) && ((${command_names[idx]:-0})) && reading_redirect=1
  fi
done
((writing_redirect)) && refuse "${REDIRECT_MSG}"

# The same write, reached by the allow-listed commands that are not git.
#
# Everything above is scoped to a `git` word, and the write primitive is not
# git's alone. `.claude/settings.json` allows twelve other command prefixes
# with a trailing `:*` -- "this command with any arguments" -- and an output
# redirection is part of the string that rule matches, so the shell opens the
# target before the command runs and nothing prompts:
# `python3 tests/run_tests.py >cosign.pub` truncates the trust anchor before a
# test is collected, and `gh run view 1 --log >.claude/settings.json`
# overwrites the file that holds these rules. The `Read(...)` deny rows gate
# the Read tool and say nothing about it, exactly as they say nothing about
# `git diff HEAD >cosign.pub`.
#
# One of those commands also carries the flag spelling. `--output-file` is a
# *persistent* flag on cosign's root command ("log output to a file"), so
# `cosign verify` has it, and cosign creates and truncates the path before it
# verifies anything: `cosign verify --output-file cosign.pub --key k <ref>`
# empties the trust anchor and then exits 1 on a key it could not load
# (observed with cosign v3.1.3). `_note_ruff` narrowed the two ruff rows to
# exact commands instead of a hook because every documented ruff invocation is
# a fixed string; cosign's is not -- the image reference is an argument -- so
# the rule keeps its `:*` and the refusal has to live here.
#
# The prefixes below are the allow rows with a trailing `:*` other than git's,
# which the scan above already covers. `Bash(ruff check)` and the full lint
# command are absent on purpose: they carry no `:*`, so a redirection makes
# the string match neither row and Claude Code prompts.
# `tests/test_git_diff_gate.py` derives this list from the settings file
# rather than restating it, so a rule added there fails here until it is
# listed.
GATED_PREFIXES=(
  'cosign verify'
  'gh issue list'
  'gh issue view'
  'gh pr diff'
  'gh pr list'
  'gh pr view'
  'gh run list'
  'gh run view'
  'python3 tests/check_coverage.py'
  'python3 tests/run_tests.py'
  'skopeo inspect'
)

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
GATED_REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) inside an allow-listed command makes the shell open its target for writing before the command runs, and the allow rule matches a command prefix while the redirection is the rest of the string, so nothing prompts: `python3 tests/run_tests.py >cosign.pub` truncates the trust anchor before a test is collected, and `gh run view 1 --log >.claude/settings.json` overwrites the file holding these rules. It is the same write .claude/hooks/gate-git-diff.sh already refuses for `git diff HEAD >cosign.pub`. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) and input redirections (<, <<, <<<, <&) are not affected, and a command no allow rule covers is left alone -- that one prompts on its own.'

# shellcheck disable=SC2016 # the backticks quote a command spelling for the reader
COSIGN_OUT_MSG='blocked: cosign --output-file FILE (and the = form) sends cosign output to the path it names, and cosign creates and truncates that path before it verifies anything, so `cosign verify --output-file cosign.pub --key cosign.pub <ref>` empties the trust anchor and then fails. It is a persistent flag on cosign root command, so every subcommand carries it, and Bash(cosign verify:*) approves the whole command line -- the image reference is an argument, so that rule cannot drop its trailing :* the way the ruff rows did. cosign prints to stdout; read that instead.'

# shellcheck disable=SC2016 # the literal ${VAR} and $(...) are what the reader has to see
COSIGN_EXPAND_MSG='blocked: a brace bash could expand, a $ or a backtick in a word of a cosign invocation is refused rather than expanded, for the reason BRACE_MSG and EXPAND_MSG give for git: bash rewrites the words before cosign sees them, so `--output-fil{e,e}=FILE` matches no flag spelling here and reaches cosign as --output-file=FILE, and $(...), ${VAR} and a backtick supply a word this gate never saw. Four characters rebuilt the git refusals twice this way. Write the command out in full.'

# shellcheck disable=SC2016 # the backticks quote a command spelling for the reader
SKOPEO_CONF_MSG='blocked: skopeo --registries-conf FILE (and the = form) hands skopeo a registries file of the caller'"'"'s choosing, and skopeo parses it as TOML before it contacts a registry and quotes what it could not read back on error -- `skopeo inspect --registries-conf ./.env docker://x` prints a .env key and its value, past the Read(...) deny rules in .claude/settings.json, which gate the Read tool and not the shell. It also re-points where image names resolve. It is a global option, so every skopeo subcommand takes it, and Bash(skopeo inspect:*) approves the whole command line with no prompt. Nothing in this repository passes it. Run the command without the option.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
EXPORT_ENV_MSG='blocked: an assignment made by the export family (`export NAME=value`, `declare -x`, `typeset -x`, `readonly`) reaches a later command of the same string exactly as a leading `NAME=value` does, and this string arms one and then runs git or an allow-listed command: `export GIT_EXTERNAL_DIFF=prog; git diff HEAD~1 HEAD` runs prog once per changed path while no word of the git invocation carries an assignment at all. The value may stand apart from the export (`NAME=value; export NAME`, `export NAME; read NAME`), so exporting a name the string mentions a second time counts too, and so does a shell told to export everything (`set -a`, `shopt -so allexport`, `bash -a`), and so does an assignment in front of a special builtin, which POSIX mode keeps (`NAME=value :`). The builtin is refused rather than its options read, because the flag that exports has several spellings (-x, -gx, an earlier `declare -x NAME` with a plain `NAME=value` after it) and a half-modelled option list is a gate that disagrees with bash in some other direction. Only a string that also runs one of those commands is refused; an export on its own is not this gate'"'"'s business, and does not need to be -- a PreToolUse hook reads one command string, and Claude Code'"'"'s own permission matcher already holds every later command of that same string to its own allow rule, on every recognized separator (`;`, `&&`, `||`, `|`, `|&`, `&`, a newline): the export half of `git status; export FOO=1` prompts on its own account whether or not this gate says anything about it.'

# Whether the string names variable $1 at two places or more. `export NAME`
# carries no value, and the value can come from `NAME=value`, `read`, `printf
# -v`, a `for` loop or `${NAME:=value}`, before the export or after it. Each of
# them writes the name, so the name is counted and no builtin is modelled. A
# plain `$NAME` only reads it and is not counted; any other second mention is,
# which can only over-refuse.
names_variable_twice() {
  local before='[^A-Za-z0-9_$]' after='[^A-Za-z0-9_]'
  local twice_re="${before}$1(${before}|${after}.*${before})$1${after}"
  [[ " ${command_string} " =~ ${twice_re} ]]
}

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
XARGS_MSG='blocked: xargs adds the words it reads from standard input (or from the file named by -a) to the command it runs, so the operands git or an allow-listed command receive are not in this string and nothing here can check them: `printf '"'"'%s\n'"'"' /dev/null ./cosign.key | xargs git diff` is the plain-file read of the key with no operand written anywhere, and `xargs cosign verify <args.txt` hands cosign an --output-file this gate never sees. The allow rule is no stop either: Claude Code matches Bash(git diff:*) against `xargs git diff` as readily as against `git diff`, so nothing prompts. So xargs is refused when the command it runs is git or one of the allow-listed prefixes, wherever it stands among the wrappers (`timeout 5 xargs git diff`, `xargs -a list.txt git diff`). Name the operands in the command itself instead. xargs in front of any other command (`git diff --name-only | xargs echo`) is not affected: it matches no allow row in .claude/settings.json, so it is left to the permission prompt.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GH_JQ_ENV_MSG='blocked: gh evaluates its --jq (-q) filter with gojq, which hands the filter the whole process environment through the `env` builtin and `$ENV`, so `gh pr view 1 --json number --jq env` prints every variable this shell holds -- GH_TOKEN, GITHUB_TOKEN, ANTHROPIC_API_KEY and whatever else is exported -- under the Bash(gh pr view:*), Bash(gh pr list:*), Bash(gh issue view:*), Bash(gh issue list:*), Bash(gh run view:*) and Bash(gh run list:*) allow rows with no prompt. Those rows are there to read pull requests, issues and runs, not the environment, and no Read(...) deny rule stands in front of a variable. A filter naming `env` or `$ENV` is refused wherever it stands in the filter, a quoted string included, and so is a filter bash rewrites before gh sees it -- a $ or a backtick outside single quotes, a brace, an unquoted glob or extglob -- since `{e,}nv` and `$(echo env)` reach gh as env. Name the fields you want, in single quotes: --jq '"'"'.title'"'"', --jq '"'"'.jobs[].conclusion'"'"'.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
SETTINGS_ENV_MSG='blocked: this command takes git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*) away from git or overwrites it. .claude/settings.json sets safe.bareRepository=explicit through those variables so git refuses a bare repository a branch commits; without them git falls back to safe.bareRepository=all, and `git log -p` loads the planted folder'"'"'s config and runs the diff textconv program it names. `unset GIT_CONFIG_COUNT`, `export -n`, `declare +x` / `typeset +x` / `local +x`, `env -u GIT_CONFIG_COUNT` (or --unset), a bare `GIT_CONFIG_COUNT=0` statement, and the two that empty the whole environment -- `env -i` (or a lone -, or --ignore-environment) and bash'"'"'s `exec -c` -- each made the planted program run, so they are refused wherever they stand in the string, behind any wrapper, whatever command follows. Run the command without touching those variables; removing or un-exporting any other variable is not affected.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
BUILTIN_ASSIGN_MSG='blocked: a shell builtin that writes a variable assigns this one the way a bare `NAME=value` statement does, and the variable is one the shell already exports to every command after it: git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*, which .claude/settings.json uses to set safe.bareRepository=explicit), HOME, XDG_CONFIG_HOME or PATH. `read GIT_CONFIG_VALUE_0 <<< all; git log -p` turns safe.bareRepository back to all, so a bare folder a branch planted runs its diff textconv program; `read -r HOME <<< planted`, `printf -v HOME %s planted` and `for HOME in planted; do git diff ...; done` make git read planted/.gitconfig, whose diff.external a branch can commit; and `mapfile -t PATH < list` makes bash look git up in a directory the list names. read, mapfile and readarray (any name they would fill), printf -v, let, the name getopts stores into and the name of a for or select loop are refused when they name one of those variables, wherever they stand in the string. Use another variable name.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
ENV_CHDIR_MSG='blocked: env -C DIR (also -CDIR, --chdir DIR, --chdir=DIR, an abbreviation from --c, or a cluster such as -iC) starts the command env runs in DIR, and here that command is git or an allow-listed one, or a program such as `sh -c` or `strace` that runs one. Every operand check here resolves paths against the checkout, so `env -C /some/dir git diff -- a.env b` passed as two in-tree operands, then git ran outside any repository, fell back to --no-index on its own and printed both files. It is the wrapper'"'"'s spelling of `cd DIR &&` and of `git -C DIR`, and it is refused wherever DIR points, as `git -C DIR` is. Run the command from the checkout and name the paths.'

command_is_gated() {
  local joined="$1" prefix
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${joined}" == "${prefix}" ]] && return 0
  done
  return 1
}

# Whether the words so far could still grow into a gated prefix. A command whose
# leading words cannot -- because a wrapper's own option took the first name
# slot (`env -u X python3 tests/run_tests.py`) -- starts its prefix over at the
# next name candidate, which is the word the wrapper actually runs.
prefix_could_match() {
  local joined="$1" prefix
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${prefix}" == "${joined} "* ]] && return 0
  done
  return 1
}

# The command that just ended. Only two facts about it are kept -- whether its
# leading words matched one of the prefixes above, and whether a redirection
# in it opens a path -- because a redirection can be written before the name
# (`>cosign.pub cosign verify <ref>` is the same command as
# `cosign verify <ref> >cosign.pub`), so neither fact is complete until the
# command ends.
check_gated_command() {
  # xargs in this command's wrapper chain, in front of git or a gated prefix.
  # The words it reads from stdin or `-a FILE` become operands of the command
  # it runs, so every scan here -- the operand count, `--output`, cosign's
  # `--output-file` -- is reading a command that is not the one that runs,
  # and the allow row matches `xargs <prefix>` as it matches `<prefix>`.
  # Decided first: the words of this command are not the words that run, so
  # that is the message to act on.
  ((cmd_xargs && (cmd_gated || cmd_git))) && refuse "${XARGS_MSG}"
  ((cmd_gated && cmd_writes)) && refuse "${GATED_REDIRECT_MSG}"
  # An assignment before the name is an environment the command runs under.
  # Git was exempt until this refusal, on the reading that a git invocation is
  # decided by the operand scan below; that scan reads words, and an assignment
  # is not one. `GIT_EXTERNAL_DIFF=prog git diff HEAD~1 HEAD` runs prog once
  # per changed path, and the allow row matches the string on its `git diff`
  # prefix all the same.
  ((cmd_gated && cmd_assign)) && refuse "${GATED_ENV_MSG}"
  ((cmd_git && cmd_assign)) && refuse "${GATED_ENV_MSG}"
  return 0
}

# Whether a jq filter names gojq's environment: the `env` builtin -- the word
# `env` with no identifier character on either side and no `.` or `$` before
# it, since `.env` is a field of the JSON gh fetched and `$env` a variable the
# filter bound itself -- or the `$ENV` variable. A string literal is not told
# apart from code (`select(.name == "env")` is refused too), because telling
# them apart means parsing jq here.
jq_filter_reads_env() {
  [[ "$1" =~ (^|[^A-Za-z0-9_.$])env([^A-Za-z0-9_]|$) || "$1" =~ \$ENV([^A-Za-z0-9_]|$) ]]
}

# Whether bash would substitute into a word as typed: a `$` outside single
# quotes that a backslash does not escape. Inside single quotes a `$` is jq's
# own variable syntax (`.[] as $x | $x.name`), which bash leaves alone.
word_substitutes() {
  local raw="$1" quote='' ch i
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == "'" ]]; then
      [[ "${ch}" == "'" ]] && quote=''
      continue
    fi
    if [[ "${ch}" == $'\\' ]]; then
      i=$((i + 1))
      continue
    fi
    case "${ch}" in
    "'") if [[ -z "${quote}" ]]; then quote="'"; fi ;;
    '"') if [[ -z "${quote}" ]]; then quote='"'; else quote=''; fi ;;
    '$') return 0 ;;
    *) ;;
    esac
  done
  return 1
}

# The filter word of a gh command, read as gh reads it: after `--jq` or as its
# `=` value, and after `-q` alone, attached (`-qenv`, `-q=env`) or last in a
# cluster of one-letter flags (`-wq env`). It is refused when it names the
# environment, when bash would rewrite it before gh reads it, and when it
# opens an extglob -- `@(env)`, which the split above keeps as one word.
check_gh_filter() {
  local at="$1" filter="$2"
  jq_filter_reads_env "${filter}" && refuse "${GH_JQ_ENV_MSG}"
  word_substitutes "${raw_words[at]}" && refuse "${GH_JQ_ENV_MSG}"
  brace_would_expand "${raw_words[at]}" && refuse "${GH_JQ_ENV_MSG}"
  ((${globs[at]:-0})) && refuse "${GH_JQ_ENV_MSG}"
  word_has_extglob "${raw_words[at]}" && refuse "${GH_JQ_ENV_MSG}"
  return 0
}

# Shell text that exports, and text that assigns a variable every command
# already inherits.
text_exports_re='(^|[^A-Za-z0-9_-])(export|set[[:space:]]+-[A-Za-z]*a|(set|shopt)[[:space:]].*allexport|(declare|typeset|local|readonly)[[:space:]]+-[A-Za-z]*x)([^A-Za-z0-9_]|$)'
text_inherited_re='(^|[^A-Za-z0-9_-])(HOME|XDG_CONFIG_HOME|PATH)\+?='

reset_command() {
  cmd_prefix=''
  cmd_writes=0
  cmd_cosign=0
  cmd_skopeo=0
  cmd_assign=0
  cmd_named=0
  cmd_gated=0
  cmd_git=0
  cmd_export=0
  cmd_xargs=0
  cmd_head=0 # the name behind `command`: 1 trap, 2 set or shopt, 3 other
  cmd_gh_jq=0
}

# The words of a command from its *name* onward: a leading assignment
# (`FOO=bar cosign verify ...`) is not part of the prefix an allow rule
# matches, and neither is a redirection's target, which is the shell's word
# rather than the command's. `command_names` above marks the name, and every
# word after it belongs to the same command until a separator.
cmd_prefix='' # the words so far, space-joined, while a prefix is still possible
cmd_writes=0  # a redirection in this command opens a path for writing
cmd_cosign=0  # its name is cosign, so the flag and expansion rules apply
cmd_skopeo=0  # its name is skopeo, so the registries-file rule applies
cmd_assign=0  # an assignment stands before this command's name
cmd_named=0   # the name has been seen; every later word belongs to it
cmd_gated=0   # its leading words matched one of GATED_PREFIXES
cmd_git=0     # its name is git, which the allow rows cover with their own `*`
cmd_export=0  # its name is export/declare/typeset/readonly: its own words assign
cmd_xargs=0   # an xargs in its wrapper chain appends words this gate never sees
cmd_gh_jq=0   # the next word of this gh command is its --jq/-q filter
cmd_stack=()  # the outer command's state, while a `$(...)` is being read
export_idx=-1 # the first word that an export-family command assigns
special_idx=-1 # the first special builtin with an assignment in front of it
allexport=0   # `set -a`/`set -o allexport` ran: every later bare assignment exports
inherited_idx=-1 # the first bare assignment to HOME, XDG_CONFIG_HOME or PATH
gate_idx=-1   # the last word at which a gated command or git is running
assigned_names=() # the name of each command an assignment stands before
sets_trap=0   # a `trap` with words after it was read
body_special=0 # a here-document body assigns in front of a special builtin
gated_words=() # 1 at each word of git or a gated prefix, from its name on
git_words=()   # 1 at each word of a git command, from its name on
reset_command
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    # A gh `--jq`/`-q` whose filter word never came: the word that follows is
    # a `$(...)`, a backtick or a process substitution, which hands gh a filter
    # this gate never read (`--jq $(printf env)`), or the command ended there.
    ((cmd_gh_jq)) && refuse "${GH_JQ_ENV_MSG}"
    # A `$(...)` or a backtick inside a cosign invocation builds a word this
    # gate never saw, the way one inside a git invocation does.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if ((cmd_cosign)) && [[ "${words[idx]}" == '$(' || "${words[idx]}" == *'`'* ]]; then
      refuse "${COSIGN_EXPAND_MSG}"
    fi
    # A `$(...)` substitution is a nested command: it is decided on its own,
    # and the command around it -- including a redirection of its own already
    # seen -- resumes at the `)` rather than starting over, so
    # `python3 tests/run_tests.py $(date) >cosign.pub` is still that command's
    # write.
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${words[idx]}" == '$(' ]]; then
      cmd_stack+=("${cmd_writes} ${cmd_cosign} ${cmd_skopeo} ${cmd_assign} ${cmd_named} ${cmd_gated} ${cmd_git} ${cmd_export} ${cmd_xargs} ${cmd_head} ${cmd_prefix}")
      reset_command
      continue
    fi
    if [[ "${words[idx]}" == '$)' ]] && ((${#cmd_stack[@]})); then
      check_gated_command
      read -r cmd_writes cmd_cosign cmd_skopeo cmd_assign cmd_named cmd_gated cmd_git cmd_export cmd_xargs cmd_head cmd_prefix <<<"${cmd_stack[-1]}"
      unset 'cmd_stack[-1]'
      continue
    fi
    check_gated_command
    reset_command
    continue
    ;;
  target)
    redirection_writes_a_path "${redirects[idx]}" "${words[idx]}" && cmd_writes=1
    continue
    ;;
  *) ;;
  esac
  # An assignment before the name is an environment the command runs under,
  # never a word of its argv, so the scans that read words never see it. It is
  # recorded for the command and decided when the command ends, because a
  # refusal here would have to guess at a name that has not been seen yet.
  # Behind a wrapper (`command export NAME=value`) every later word may still
  # be the name, so the export's own assignment is read here.
  if ((${name_assignments[idx]:-0})); then
    cmd_assign=1
    ((cmd_export)) && ((export_idx < 0)) && export_idx=${idx}
    # HOME, XDG_CONFIG_HOME and PATH come into this shell exported, so a bare
    # assignment to one reaches every later command without `set -a`. Armed
    # whether or not a name follows, the over-refusing direction: a leading
    # `HOME=x git ...` is refused above in any case.
    if ((inherited_idx < 0)) &&
      [[ "${raw_words[idx]}" =~ ^(HOME|XDG_CONFIG_HOME|PATH)(\[[^]]*\])?\+?= ]]; then
      inherited_idx=${idx}
    fi
    continue
  fi
  # An xargs the command-name scan stepped over as a wrapper of this command.
  # Like an assignment it is decided when the command ends, once its name --
  # git, a gated prefix, or anything else -- is known.
  ((${xargs_words[idx]:-0})) && cmd_xargs=1
  # In POSIX mode an assignment in front of a special builtin is an export. The
  # mode has too many spellings to detect (`sh`, `set -o "posix"`, `printf -v
  # POSIXLY_CORRECT 1`), so it is taken as on. Read before the name test below, which steps over `exec` as a wrapper. Behind
  # `command` or `builtin` bash drops the setting; refused all the same.
  if ((cmd_assign && cmd_head == 0)); then
    case "${words[idx]}" in
    : | . | source | eval | exec | exit | return | break | continue | \
      export | readonly | set | unset | shift | times | trap)
      ((special_idx < 0)) && special_idx=${idx}
      ((${body_flags[idx]:-0})) && body_special=1
      ;;
    *) ;;
    esac
  fi
  ((cmd_named)) || ((${command_names[idx]:-0})) || continue
  # Up to the name itself, past the options of a `command -p exit`.
  ((cmd_assign && cmd_head == 0)) && assigned_names+=("${words[idx]}")
  cmd_named=1
  # The command's own name, behind `command`, `builtin` and their options. The
  # prefix below starts over at each word after a wrapper, so it cannot say.
  if ((cmd_head == 0)) && [[ "${words[idx]}" != -* ]]; then
    case "${words[idx]}" in
    command | builtin) ;;
    trap) cmd_head=1 ;;
    set | shopt) cmd_head=2 ;;
    *) cmd_head=3 ;;
    esac
  elif ((cmd_head == 1)); then
    sets_trap=1
    # A trap's action runs in this shell (`trap 'export NAME=value' DEBUG` runs
    # it before the next command), so a setting it makes counts from here on.
    ((export_idx < 0)) && [[ "${words[idx]}" =~ ${text_exports_re} ]] && export_idx=${idx}
    ((inherited_idx < 0)) && [[ "${words[idx]}" =~ ${text_inherited_re} ]] && inherited_idx=${idx}
  fi
  if ((cmd_gated == 0)); then
    # The words so far cannot grow into a gated prefix and this word may still
    # be the name (a wrapper's own option came first): start over here. Without
    # it `env -u X python3 tests/run_tests.py >cosign.pub` built the prefix
    # `-u X python3 ...`, matched no row, and the redirection refusal never
    # fired.
    if [[ -n "${cmd_prefix}" ]] && ((cmd_git == 0)) && ((cmd_cosign == 0)) &&
      ((${command_names[idx]:-0})) && ! prefix_could_match "${cmd_prefix}"; then
      cmd_prefix=''
    fi
    # The name, decided here rather than at the first word of the command,
    # because after a wrapper the wrapper's own option is a name candidate of
    # its own (`env -u X git diff`). Once the name is git or cosign the restart
    # above stops: every later word is a name candidate too, and `git`, `diff`
    # and `HEAD` would each take their turn as the name.
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "git" ]] && cmd_git=1
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "cosign" ]] && cmd_cosign=1
    [[ -z "${cmd_prefix}" && "${words[idx]}" == "skopeo" ]] && cmd_skopeo=1
    # The export family. Its assignments stand *after* the name rather than
    # before it, so the scan that records a leading `NAME=value` never sees
    # them, and bash applies them to every later command of the string.
    if [[ -z "${cmd_prefix}" ]]; then
      case "${words[idx]}" in
      # 2 when a bare name is exported too; the others need -x for that (below).
      export) cmd_export=2 ;;
      declare | typeset | readonly) cmd_export=1 ;;
      *) ;;
      esac
    fi
    # `set -a`/`set -o allexport`/`shopt -so allexport` puts the shell itself
    # into a mode where every later assignment exports, with no `export` word
    # anywhere near it. `read`, `printf -v` and `for` assign too, so the mode
    # itself counts as the export and not the first assignment after it --
    # checked against `cmd_prefix` before this word is appended
    # to it, so it reads a *later* word of the command (`-a`, clustered
    # as `-ea`, or the long form's own argument `allexport`) rather than
    # the name itself.
    if ((cmd_head == 2)) &&
      [[ "${words[idx]}" == -*a* || "${words[idx]}" == "allexport" ]]; then
      allexport=1
      ((export_idx < 0)) && export_idx=${idx}
    fi
    cmd_prefix="${cmd_prefix:+${cmd_prefix} }${words[idx]}"
    command_is_gated "${cmd_prefix}" && cmd_gated=1
  fi
  # The last word position at which this string runs something the gate covers.
  # Compared against the first exported assignment below, so that an export
  # written *after* the command it cannot reach is left alone.
  ((cmd_gated || cmd_git)) && gate_idx=${idx}
  # The same words, kept per entry for the grouped-redirection scan below:
  # a redirection written after a group is held to the rule of the commands
  # inside it. Git is held to both rules, a gated prefix to the write rule.
  ((cmd_gated || cmd_git)) && gated_words[idx]=1
  ((cmd_git)) && git_words[idx]=1
  # A word of an export-family command that assigns. `export FOO=1` and
  # `declare -x FOO=1` put FOO in the environment of every command bash runs
  # after them in this string, which is the same reach as `FOO=1 cmd` by a
  # spelling the leading-assignment scan is not looking at.
  if ((cmd_export)) && ((export_idx < 0)) &&
    [[ "${raw_words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; then
    export_idx=${idx}
  fi
  # `declare -x NAME`, and `local -x` in a function, export as `export` does.
  # `local` without -x is not one: `local x=1` is ordinary in a function.
  if [[ "${words[idx]}" == -*x* ]] && { ((cmd_export)) || [[ "${cmd_prefix}" =~ ^local\  ]]; }; then
    cmd_export=2
  fi
  # An exported name whose value the string sets somewhere else.
  if ((cmd_export == 2 && export_idx < 0)) && [[ "${words[idx]}" != export ]] &&
    [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && names_variable_twice "${words[idx]}"; then
    export_idx=${idx}
  fi
  # gh's --jq filter runs in gojq, whose `env` builtin and `$ENV` are the
  # process environment: `gh pr view 1 --json number --jq env` prints GH_TOKEN
  # and every other exported variable under the gh allow rows. gh parses its
  # flags with pflag: `--jq V`, `--jq=V`, `-q V`, `-qV`, `-q=V`, and `-q` last
  # in a cluster of other one-letter flags (`-wq V`). A value-taking letter
  # earlier in the cluster (`-Rq`) is read as a filter flag too, which can
  # only over-refuse.
  if ((cmd_gated)) && [[ "${cmd_prefix}" == gh\ * ]]; then
    if ((cmd_gh_jq)); then
      cmd_gh_jq=0
      check_gh_filter "${idx}" "${words[idx]}"
    else
      case "${words[idx]}" in
      --jq) cmd_gh_jq=1 ;;
      --jq=*) check_gh_filter "${idx}" "${words[idx]#--jq=}" ;;
      -q* | -[!-]*q*)
        gh_filter="${words[idx]#*q}"
        gh_filter="${gh_filter#=}"
        if [[ -n "${gh_filter}" ]]; then
          check_gh_filter "${idx}" "${gh_filter}"
        else
          cmd_gh_jq=1
        fi
        ;;
      *) ;;
      esac
    fi
  fi
  # skopeo reads the file `--registries-conf` names as TOML before it
  # contacts a registry, and its error quotes the key it last read and the
  # bare value it could not, `(last key "API_TOKEN"): expected value but
  # found "sekretvalue" instead`, so `skopeo inspect --registries-conf
  # ./.env docker://x` prints a .env line back under the `skopeo inspect`
  # allow row. It is a global option, valid after every subcommand, so it is
  # refused in any skopeo invocation, in both the detached and the attached
  # (`--registries-conf=FILE`) spellings; skopeo's flag parser takes no
  # abbreviation of a long option.
  if ((cmd_skopeo)); then
    case "${words[idx]}" in
    --registries-conf | --registries-conf=*) refuse "${SKOPEO_CONF_MSG}" ;;
    *) ;;
    esac
  fi
  ((cmd_cosign)) || continue
  case "${words[idx]}" in
  --output-file | --output-file=*) refuse "${COSIGN_OUT_MSG}" ;;
  *) ;;
  esac
  if brace_would_expand "${raw_words[idx]}" || [[ "${raw_words[idx]}" == *'$'* ]]; then
    refuse "${COSIGN_EXPAND_MSG}"
  fi
done
check_gated_command
# A quoted substitution's body was read alone above, without the exports and
# assignments of the string around it, and the scan here never sees its git:
# `export GIT_EXTERNAL_DIFF=./x; echo "$(git diff HEAD)"`. When this string
# arms either one anywhere, each body is read again behind an armed
# statement of the same kind, which refuses it when it runs a gated command
# or git. An export written after the substitution is refused too, the
# over-refusing direction.
for body in "${subst_bodies[@]+"${subst_bodies[@]}"}"; do
  [[ "${body}" == *[![:space:]]* ]] || continue
  ((export_idx >= 0 || special_idx >= 0)) && read_body_armed 'export GATE_ARMED=1' "${body}" "${EXPORT_ENV_MSG}"
  ((inherited_idx >= 0)) && read_body_armed 'HOME=.' "${body}" "${INHERITED_ENV_MSG}"
done

# Whether a word (`NAME` or `NAME=value`, quotes already removed) names one of
# the variables .claude/settings.json uses to set safe.bareRepository=explicit.
# Bash and env read names case-sensitively, so the match is too.
names_settings_env() {
  [[ "${1%%=*}" == GIT_CONFIG* ]]
}

# The settings environment above, or one of the other variables this shell
# already exports and git reads its configuration (HOME, XDG_CONFIG_HOME) or
# its own location (PATH) from. A builtin that assigns one of them reaches
# every later command the way a bare assignment does. A subscript
# (`HOME[0]`) is the same variable to bash.
names_reached_env() {
  names_settings_env "$1" && return 0
  [[ "${1%%=*}" =~ ^(HOME|XDG_CONFIG_HOME|PATH)(\[.*)?$ ]]
}

# Whether a text, read as arithmetic or as the value of an integer variable,
# assigns one of those variables: `HOME=1`, `PATH+=x`, `HOME<<=2`, `HOME++`,
# `--PATH`, and `${HOME:=x}` (a `:` ahead of the `=`). A comparison (`HOME==1`,
# `HOME<=1`, `HOME!=1`) and a plain read assign nothing and are not matched.
assigns_reached_env() {
  local named='(GIT_CONFIG[A-Za-z0-9_]*|HOME|XDG_CONFIG_HOME|PATH)(\[[^]]*\])?'
  local before='(^|[^A-Za-z0-9_])'
  local assign_re="${before}${named}"'[[:space:]]*(:|[-+*/%&^|]|<<|>>)?=([^=]|$)'
  local after_re="${before}${named}"'[[:space:]]*(\+\+|--)'
  local before_re='(\+\+|--)[[:space:]]*'"${named}"'([^A-Za-z0-9_]|$)'
  [[ "$1" =~ ${assign_re} ]] || [[ "$1" =~ ${after_re} ]] || [[ "$1" =~ ${before_re} ]]
}

# One simple command, as the quote-removed words between two separators:
# refuse it when it takes the settings environment away from what runs after
# it. Read on its own pass, after every other refusal, so the messages the
# earlier rules already give (an inline `GIT_CONFIG_COUNT=0 git log`, an
# `export GIT_CONFIG_COUNT=0; git log`) are unchanged. The leading words are
# walked as bash and the wrappers read them: assignments, then wrapper names
# with their own options, then the command's name and its operands.
check_settings_env_segment() {
  local -a seg=("$@") parts=()
  local n=${#seg[@]} i=0 cur='' word base opt value j ch
  # Read only in the branch for another wrapper, after its name has set it.
  local prev_opt=0
  ((n)) || return 0
  # The words that can open a command and come before its name. A `(` is a
  # separator, never a word here, and `}`, `fi` and `done` only close a
  # command: bash allows no word after them in the same one. A `function
  # NAME` header is stepped over with its name, so the body of `function f {
  # GIT_CONFIG_COUNT=0; }` is read at command position as after `f() {`.
  while ((i < n)); do
    case "${seg[i]}" in
    '{' | '!' | if | then | else | elif | do | while | until | time | coproc) ((i++)) ;;
    function) i=$((i + 2)) ;;
    *) break ;;
    esac
  done
  # Leading assignments. A statement made only of them (`GIT_CONFIG_COUNT=0;
  # git log -p`) changes the value the shell already exports to every later
  # command; one in front of a command changes it for that command.
  # The value of an integer variable is arithmetic, and so is a subscript, so
  # `n=HOME=5` after `declare -i n` assigns HOME; the value is read whether or
  # not the variable is an integer, the over-refusing direction.
  while ((i < n)) && [[ "${seg[i]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?=(.*)$ ]]; do
    names_settings_env "${seg[i]}" && refuse "${SETTINGS_ENV_MSG}"
    assigns_reached_env "${BASH_REMATCH[1]}=${BASH_REMATCH[2]}" && refuse "${BUILTIN_ASSIGN_MSG}"
    ((i++))
  done
  # The wrapper chain (`timeout 5 env -i git`, `nice -n 5 exec -c git`).
  while ((i < n)); do
    word="${seg[i]}"
    base="${word##*/}"
    if is_wrapper "${base}" &&
      [[ "${word}" == "${base}" || "${word}" == "/usr/bin/${base}" || "${word}" == "/bin/${base}" ]]; then
      cur="${base}"
      prev_opt=0
      ((i++))
      continue
    fi
    case "${cur}" in
    env)
      if [[ "${word}" == - ]]; then
        refuse "${SETTINGS_ENV_MSG}" # env's older spelling of -i
      elif [[ "${word}" == -- ]]; then
        cur=''
      elif [[ "${word}" == --* ]]; then
        # A long option, or an unambiguous abbreviation of one.
        opt="${word%%=*}"
        if ((${#opt} >= 3)) && [[ --ignore-environment == "${opt}"* ]]; then
          refuse "${SETTINGS_ENV_MSG}"
        fi
        if ((${#opt} >= 3)) && [[ --unset == "${opt}"* ]]; then
          if [[ "${word}" == *=* ]]; then
            value="${word#*=}"
          else
            ((i++))
            value="${seg[i]-}"
          fi
          names_settings_env "${value}" && refuse "${SETTINGS_ENV_MSG}"
        elif ((${#opt} >= 3)) && [[ --split-string == "${opt}"* ]]; then
          # env splits the string into words and reads them as its own
          # arguments, options included: `env --split '-i git log -p'`
          # empties the environment. Read them in its place.
          if [[ "${word}" == *=* ]]; then
            value="${word#*=}"
          else
            ((i++))
            value="${seg[i]-}"
          fi
          read -ra parts <<<"${value}"
          seg=("${seg[@]:0:i+1}" "${parts[@]}" "${seg[@]:i+1}")
          n=${#seg[@]}
        elif [[ "${word}" != *=* ]] && ((${#opt} >= 3)) && [[ --chdir == "${opt}"* ]]; then
          ((i++)) # the option's value
        elif [[ "${word}" != *=* ]] && ((${#opt} >= 3)) && [[ --argv0 == "${opt}"* ]]; then
          # The name the command runs under; env keeps reading its own
          # options after it, so `env --argv0 name -i git` still empties
          # the environment.
          ((i++))
        fi
      elif [[ "${word}" == -* ]]; then
        # A cluster of short options: -i empties the environment; -u, -C, -S
        # and -a take the rest of the word, or the next word, as their value.
        # -a NAME is the name the command runs under, and env keeps reading
        # its own options after it (`env -a name -i git`).
        for ((j = 1; j < ${#word}; j++)); do
          ch="${word:j:1}"
          [[ "${ch}" == i ]] && refuse "${SETTINGS_ENV_MSG}"
          if [[ "${ch}" == [uCSa] ]]; then
            value="${word:j+1}"
            if [[ -z "${value}" ]]; then
              ((i++))
              value="${seg[i]-}"
            fi
            [[ "${ch}" == u ]] && names_settings_env "${value}" && refuse "${SETTINGS_ENV_MSG}"
            break
          fi
        done
      elif [[ "${word}" == *=* ]]; then
        # env reads any word with an = before its command as an assignment.
        names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
      else
        cur='' # the command env runs; read it as a name (or another wrapper)
        continue
      fi
      ((i++))
      ;;
    exec)
      if [[ "${word}" == -- ]]; then
        cur=''
      elif [[ "${word}" == -* ]]; then
        # -c empties the environment wherever it stands among exec's options,
        # including after `-a NAME` (bash keeps reading options there).
        [[ "${word:1}" == *c* ]] && refuse "${SETTINGS_ENV_MSG}"
        [[ "${word}" == *a ]] && ((i++)) # -a NAME takes the next word
      else
        cur=''
        continue
      fi
      ((i++))
      ;;
    command | builtin)
      # Their options (`command -p`, `command -v`) take no value, so the word
      # after one is the command they run: `command -p read HOME`.
      if [[ "${word}" == -- ]]; then
        cur=''
      elif [[ "${word}" != -* ]]; then
        cur=''
        continue
      fi
      ((i++))
      ;;
    '') break ;; # the command's name
    *)
      # Any other wrapper: step over its options, an option's value and a bare
      # number or duration (`timeout -s KILL 5`, `nice -n 5`).
      if [[ "${word}" == -*=* ]]; then
        prev_opt=0
      elif [[ "${word}" == -* ]]; then
        prev_opt=1
      elif [[ "${word}" =~ ^[0-9.]+[smhd]?$ ]] || ((prev_opt)); then
        prev_opt=0
      else
        break
      fi
      ((i++))
      ;;
    esac
  done
  ((i < n)) || return 0
  local name="${seg[i]}"
  local -a rest=("${seg[@]:i+1}")
  case "${name}" in
  unset)
    for word in "${rest[@]}"; do
      [[ "${word}" == -* ]] && continue
      names_settings_env "${word}" && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  export | declare | typeset | local | readonly)
    # `export -n NAME` and `declare/typeset/local +x NAME` stop exporting it;
    # an assignment through any of them sets a new value.
    local unexports=0
    for word in "${rest[@]}"; do
      [[ "${name}" == export && "${word}" =~ ^-[^-]*n ]] && unexports=1
      [[ "${name}" != export && "${word}" =~ ^\+.*x ]] && unexports=1
    done
    # `-n` makes the name a reference to the variable its value names, so
    # assigning it assigns that variable; `-i` makes the value arithmetic, so
    # `-i n=HOME=1` assigns HOME. And `local` replaces a variable for the
    # function, which git runs in: `local HOME=/tmp`, or `local HOME` alone,
    # which leaves HOME unset.
    local nameref=0 integer=0
    for word in "${rest[@]}"; do
      [[ "${name}" == export ]] && continue
      [[ "${word}" =~ ^-[^-]*n ]] && nameref=1
      [[ "${word}" =~ ^-[^-]*i ]] && integer=1
    done
    for word in "${rest[@]}"; do
      [[ "${word}" == [-+]* ]] && continue
      if [[ "${word}" == *=* ]]; then
        ((nameref)) && names_reached_env "${word#*=}" && refuse "${BUILTIN_ASSIGN_MSG}"
        ((integer)) && assigns_reached_env "${word#*=}" && refuse "${BUILTIN_ASSIGN_MSG}"
      fi
      [[ "${name}" == local ]] && names_reached_env "${word}" && refuse "${BUILTIN_ASSIGN_MSG}"
    done
    for word in "${rest[@]}"; do
      [[ "${word}" == [-+]* ]] && continue
      names_settings_env "${word}" || continue
      ((unexports)) && refuse "${SETTINGS_ENV_MSG}"
      [[ "${word}" == *=* ]] && refuse "${SETTINGS_ENV_MSG}"
    done
    ;;
  read | mapfile | readarray | wait)
    # `wait -p NAME` unsets NAME and stores a job's id in it, so it is filled
    # or dropped either way. Every word that is not an option may be a name
    # they fill, and so may the tail of an option cluster (`-aHOME`, `-raPATH`), the attached
    # spelling of `-a NAME`. An option's value read as a name can only
    # over-refuse.
    for word in "${rest[@]}"; do
      if [[ "${word}" == -* ]]; then
        for ((j = 2; j < ${#word}; j++)); do
          names_reached_env "${word:j}" && refuse "${BUILTIN_ASSIGN_MSG}"
        done
        continue
      fi
      names_reached_env "${word}" && refuse "${BUILTIN_ASSIGN_MSG}"
    done
    ;;
  printf)
    # `printf -v NAME` and `printf -vNAME` store the output in NAME.
    for ((j = 0; j < ${#rest[@]}; j++)); do
      word="${rest[j]}"
      [[ "${word}" == -- || "${word}" != -* ]] && break
      if [[ "${word}" == -v ]]; then
        ((j++))
        value="${rest[j]-}"
      else
        value="${word#-v}"
        [[ "${value}" == "${word}" ]] && continue
      fi
      names_reached_env "${value}" && refuse "${BUILTIN_ASSIGN_MSG}"
    done
    ;;
  let)
    # Each word is an arithmetic expression, and any name in it may be the
    # one it assigns (`GIT_CONFIG_COUNT=0`, `PATH+=1`, `HOME++`).
    for word in "${rest[@]}"; do
      if [[ "${word}" =~ (^|[^A-Za-z0-9_])(GIT_CONFIG[A-Za-z0-9_]*|HOME|XDG_CONFIG_HOME|PATH)([^A-Za-z0-9_]|$) ]]; then
        refuse "${BUILTIN_ASSIGN_MSG}"
      fi
    done
    ;;
  for | select)
    # The loop assigns its name before the body runs, so a git inside the
    # body sees the new value.
    names_reached_env "${rest[0]-}" && refuse "${BUILTIN_ASSIGN_MSG}"
    ;;
  getopts)
    # `getopts OPTSTRING NAME` stores into NAME, and `?` once no option is
    # left, so `getopts ab PATH; git log -1` makes bash look git up in a
    # folder named `?` that a branch can commit. A leading `--` ends
    # getopts' own options, so in `getopts -- ab PATH` the name is PATH.
    local name_at=1
    [[ "${rest[0]-}" == -- ]] && name_at=2
    names_reached_env "${rest[name_at]-}" && refuse "${BUILTIN_ASSIGN_MSG}"
    ;;
  '[[')
    # Both sides of a number comparison in `[[ ]]` are arithmetic.
    for word in "${rest[@]}"; do
      assigns_reached_env "${word}" && refuse "${BUILTIN_ASSIGN_MSG}"
    done
    ;;
  git | echo | grep | egrep | fgrep) ;; # git reads its own operands; the others only print or match
  *)
    # A program the wrapper walk does not step over (`flock /tmp/l env -i
    # git`, `watch env -i git`, `setsid env -u NAME git`) runs the words
    # after it. Read each tail that starts at a word able to drop the
    # setting as a command of its own, so a longer tail is never skipped.
    local k
    for ((k = i + 1; k < n; k++)); do
      case "${seg[k]}" in
      env | exec | unset | export | declare | typeset | local | readonly)
        check_settings_env_segment "${seg[@]:k}"
        ;;
      *) ;;
      esac
    done
    ;;
  esac
  return 0
}

segment_words=()
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    check_settings_env_segment "${segment_words[@]}"
    segment_words=()
    ;;
  word) segment_words+=("${words[idx]}") ;;
  *) ;;
  esac
done
check_settings_env_segment "${segment_words[@]}"

# `env -C DIR` in front of git or an allow-listed command, or of a program
# that runs one: the same move as `cd DIR &&`, made by the wrapper rather than
# by an earlier command. Refused wherever DIR points, as `git -C DIR` is, so
# `env -C . git log` is refused too. The words of the whole simple command are
# read, as the cd rule below reads them, so `env -C /tmp sh -c 'git diff -- x
# .env'` and `env -C /tmp strace git log -1` are refused as well. Read after
# the settings-environment scan, so `env --chdir /tmp -i git log -p` still
# names the emptied environment it carries.
git_name_re='(^|[^A-Za-z0-9_.-])git([^A-Za-z0-9_.-]|$)'
# Whether the words given name git or an allow-listed prefix anywhere.
words_name_gated() {
  local joined='' w prefix
  for w in "$@"; do
    joined+=" ${w}"
  done
  [[ "${joined}" =~ ${git_name_re} ]] && return 0
  for prefix in "${GATED_PREFIXES[@]}"; do
    [[ "${joined}" == *"${prefix}"* ]] && return 0
  done
  return 1
}
chdir_seg=()
chdir_moved=0
for ((idx = 0; idx <= ${#words[@]}; idx++)); do
  if ((idx == ${#words[@]})) || [[ "${kinds[idx]}" == sep ]]; then
    ((chdir_moved)) && words_name_gated "${chdir_seg[@]}" && refuse "${ENV_CHDIR_MSG}"
    chdir_seg=()
    chdir_moved=0
  elif [[ "${kinds[idx]}" == word ]]; then
    chdir_seg+=("${words[idx]}")
    ((${chdir_words[idx]:-0})) && chdir_moved=1
  fi
done

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
ARITHMETIC_ENV_MSG='blocked: an arithmetic command ((...)) or arithmetic expansion $((...)) names a variable that git or the shell already exports: git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*), HOME, XDG_CONFIG_HOME or PATH. `(( PATH = 1 ))` and `: $(( HOME = 1 ))` assign the name with no NAME=value word, so no assignment rule above sees them, and the new value reaches every later command of the string: bash then looks git up in a folder named 1 that a branch can commit, or git reads planted/.gitconfig and runs the diff.external it names. Arithmetic naming one of these variables is refused wherever it stands in the string, a read such as `(( PATH ))` included, which only over-refuses. A single parenthesis is a subshell and is not read here. Use another variable name.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
DESCRIPTOR_ENV_MSG='blocked: a redirection written with a variable in braces in front of its operator (`exec {HOME}>/dev/null`, `: {PATH}<<<x`, `exec {a[HOME=7]}>/dev/null`) stores the new descriptor'"'"'s number in that variable, so it assigns a name with no NAME=value word: HOME becomes 10 and git reads 10/.gitconfig, whose diff.external or textconv a branch can commit, and PATH makes bash look git up in a folder named after the number. A subscript is arithmetic, so it can assign too. A brace variable naming git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*), HOME, XDG_CONFIG_HOME or PATH, or a subscript that names one, is refused wherever it stands in the string. A descriptor variable with any other name (`exec {fd}>/dev/null`) is not affected.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
EXPANSION_ENV_MSG='blocked: a legacy arithmetic expansion `$[...]` or a parameter expansion with an arithmetic part or an assigning form (`${x:HOME=1}`, `${x:0:HOME=1}`, `${HOME:=planted}`) assigns a variable that git or the shell already exports: git'"'"'s settings environment (GIT_CONFIG_COUNT, GIT_CONFIG_KEY_*, GIT_CONFIG_VALUE_*), HOME, XDG_CONFIG_HOME or PATH. The expansion carries no NAME=value word, so no assignment rule sees it, yet the new value reaches every later command of the string: git reads planted/.gitconfig and runs the diff.external or textconv program it names, or bash looks git up in a folder a branch can commit. It is refused wherever it stands in the string. Use another variable name.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
EVAL_ARMED_MSG='blocked: the text eval runs in this shell arms something that git or an allow-listed command after it would run under: an assignment to HOME, XDG_CONFIG_HOME or PATH, an export, a variable that refers to one of them, or another change this gate refuses in front of git. `eval '"'"'HOME=/tmp'"'"'; git log -p` makes git read /tmp/.gitconfig, whose pager or textconv program a branch can commit, exactly as the bare `HOME=/tmp; git log -p` does, and eval'"'"'s text is read here as a command of its own, followed by a git command, to find that out. Run the command without eval, or without git after it.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
DIRECTORY_CHANGE_MSG='blocked: a cd, pushd or popd that may move the shell out of this checkout stands before git or an allow-listed command of the same string. Every operand check in this hook resolves paths against the checkout, so `cd /tmp && git diff -- x .env` passed as two in-tree operands while git ran outside any repository, fell back to --no-index on its own and printed both files. It is the shell'"'"'s spelling of `git -C DIR`, which is refused for the same reason. A cd to the project root (`cd "$CLAUDE_PROJECT_DIR"`) or into a literal relative path inside the checkout (`cd tests`) is not refused. A cd with no operand (HOME), `cd -`, an option, a `~`, a `$`, a backtick, a glob, a brace, a `..` component, an absolute path other than the project root, and every popd are refused, and so is any relative name that is not spelled `./name` while CDPATH is set. Run the command from the checkout and name the paths.'

# shellcheck disable=SC2016 # the message quotes shell spellings as literal text
WRAPPER_CHDIR_MSG='blocked: a program that starts the command it runs in another directory stands in front of git or an allow-listed command: unshare -w DIR (--wd) or -R DIR (--root), or find with -execdir or -okdir, which runs its command in the folder of each match. Every operand check here resolves paths against the checkout, so `unshare -w /tmp git diff -- x .env` and `find /tmp -maxdepth 0 -execdir git diff -- x .env \;` passed as in-tree operands while git ran outside any repository, fell back to --no-index on its own and printed the file. It is the spelling of `cd DIR &&` and of `git -C DIR`, and it is refused wherever DIR points. Run the command from the checkout and name the paths.'

# Whether the text between the parentheses of an arithmetic command or
# expansion names a variable git or the shell already exports. Every whole
# identifier in it is tested, so a name that is only read is refused too.
arithmetic_names_reached_env() {
  local runs="${1//[!A-Za-z0-9_]/ }" run
  # shellcheck disable=SC2086 # split on purpose; only identifier characters and spaces remain
  for run in ${runs}; do
    [[ "${run}" == [A-Za-z_]* ]] || continue
    names_reached_env "${run}" && return 0
  done
  return 1
}

# `(( ... ))` and `$(( ... ))` assign a name with no NAME=value word. The
# split above keeps the two opening parentheses as two separators, so the
# expression runs from them to the parentheses that close them; a double
# quote keeps an expansion inside one word, which is read from the word.
arithmetic_word_re='\$\(\((.*)\)\)'
# The legacy spelling, `$[ ... ]`, is the same arithmetic expansion.
arithmetic_legacy_re='\$\[(.*)\]'
# shellcheck disable=SC2016 # the literal `${` is what is looked for
expansion_open='${'
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  if [[ "${kinds[idx]}" == word && "${words[idx]}" == *'$(('* && "${words[idx]}" =~ ${arithmetic_word_re} ]]; then
    arithmetic_names_reached_env "${BASH_REMATCH[1]}" && refuse "${ARITHMETIC_ENV_MSG}"
  fi
  if [[ "${kinds[idx]}" == word && "${words[idx]}" == *'$['* && "${words[idx]}" =~ ${arithmetic_legacy_re} ]]; then
    arithmetic_names_reached_env "${BASH_REMATCH[1]}" && refuse "${EXPANSION_ENV_MSG}"
  fi
  # A substring offset and length (`${x:HOME=1}`, `${x:0:HOME=1}`) are
  # arithmetic, and `${HOME:=x}` assigns; neither has a NAME=value word. What
  # is read starts after the first `${`, so `PATH=${PATH}:x` is the assignment
  # the rules above already decide and not this one.
  if [[ "${kinds[idx]}" == word && "${words[idx]}" == *"${expansion_open}"* ]] &&
    assigns_reached_env "${words[idx]#*"${expansion_open}"}"; then
    refuse "${EXPANSION_ENV_MSG}"
  fi
  [[ "${kinds[idx]}" == sep ]] || continue
  [[ "${words[idx]}" == '(' || "${words[idx]}" == '$(' ]] || continue
  [[ "${kinds[idx + 1]:-}" == sep && "${words[idx + 1]:-}" == '(' ]] || continue
  arithmetic_depth=2
  for ((arithmetic_at = idx + 2; arithmetic_at < ${#words[@]} && arithmetic_depth > 0; arithmetic_at++)); do
    if [[ "${kinds[arithmetic_at]}" == sep ]]; then
      case "${words[arithmetic_at]}" in
      '(' | '$(') ((arithmetic_depth++)) ;;
      ')' | '$)') ((arithmetic_depth--)) ;;
      *) ;;
      esac
    else
      arithmetic_names_reached_env "${words[arithmetic_at]}" && refuse "${ARITHMETIC_ENV_MSG}"
    fi
  done
done

# The variable of a `{name}>` redirection is assigned the descriptor's number
# (see `descriptor_vars`), so one that is, or whose subscript names, a variable
# git or the shell already exports assigns it with no NAME=value word.
for descriptor_var in "${descriptor_vars[@]+"${descriptor_vars[@]}"}"; do
  arithmetic_names_reached_env "${descriptor_var}" && refuse "${DESCRIPTOR_ENV_MSG}"
done

# Whether the cd, pushd or popd whose name is word $1 of the current segment
# (`seg_words`, with the words as typed in `seg_raws`) may move the shell out
# of the checkout. It stays inside only when its one operand is the project
# root (a literal path to it, or $CLAUDE_PROJECT_DIR) or a literal relative
# path with no `..` component whose real path is inside the checkout, symlinks
# resolved. Anything this cannot read as a literal path leaves: no operand
# (HOME), `-` (OLDPWD), an option, a `~`, a `$`, a backtick, a glob, a brace,
# and every popd, which returns to a directory this string does not name.
# With CDPATH set, bash searches it for a relative name that does not start
# with `./`, so those leave too. The real path is read from the disk as it is
# before the string runs, so once `dir_changed` is set -- an earlier command of
# the string was neither a directory change nor a plain git read -- a relative
# operand leaves too: `ln -s / t && cd t` named a missing folder inside the
# checkout while bash followed the link the string had just made. The project
# root, spelled out or as $CLAUDE_PROJECT_DIR, still stays.
# Returns 0 when it may leave.
dir_changed=0
directory_change_leaves() {
  local at="$1" name="${seg_words[$1]}" target raw root candidate
  local operands=$((${#seg_words[@]} - at - 1))
  [[ "${name}" == popd ]] && return 0
  ((operands == 1)) || return 0
  target="${seg_words[at + 1]}"
  raw="${seg_raws[at + 1]}"
  # shellcheck disable=SC2016 # the literal $CLAUDE_PROJECT_DIR is the word compared
  if [[ "${target}" == '$CLAUDE_PROJECT_DIR' || "${target}" == '${CLAUDE_PROJECT_DIR}' ]]; then
    return 1
  fi
  [[ -n "${target}" && "${target}" != [-+]* && "${raw}" != '~'* ]] || return 0
  [[ "${raw}" == *'$'* || "${raw}" == *'`'* || "${raw}" == *[*?[]* ]] && return 0
  brace_would_expand "${raw}" && return 0
  root="$(realpath -- "${PWD}" 2>/dev/null)" || return 0
  if [[ "${target}" == /* ]]; then
    candidate="$(realpath -m -- "${target}" 2>/dev/null)" || return 0
    [[ "${candidate}" == "${root}" ]] && return 1
    return 0
  fi
  [[ "/${target}/" == */../* ]] && return 0
  ((dir_changed)) && return 0
  if [[ "${target}" != ./* ]] && [[ -n "${CDPATH-}" || "${command_string}" == *CDPATH* ]]; then
    return 0
  fi
  candidate="$(realpath -m -- "${root}/${target}" 2>/dev/null)" || return 0
  [[ "${candidate}" == "${root}" || "${candidate}" == "${root}"/* ]] && return 1
  return 0
}

# The word a program receives for a word as typed, in `unquoted`: quotes
# removed and backslash escapes undone the way bash does both, and an ANSI-C
# `$'...'` decoded with printf's own escapes, which are bash's for that form
# (`\xHH`, `\NNN`, `\uHHHH`, `\n`, `\t`, ...). The spellings kept by the split
# above drop every quote mark and backslash, which reads `'.[] | .name'`
# inside a double-quoted string as an unquoted glob and `$'\x67it'` as no
# git at all.
unquote_word() {
  local raw="$1" ch next quote='' ansi='' decoded i
  unquoted=''
  for ((i = 0; i < ${#raw}; i++)); do
    ch="${raw:i:1}"
    if [[ "${quote}" == ansi ]]; then
      if [[ "${ch}" == $'\\' ]]; then
        ansi+="${ch}${raw:i+1:1}"
        ((i++))
      elif [[ "${ch}" == "'" ]]; then
        # shellcheck disable=SC2059 # the escapes are the format's own, and every % is doubled
        printf -v decoded -- "${ansi//%/%%}"
        unquoted+="${decoded}"
        quote=''
      else
        ansi+="${ch}"
      fi
      continue
    fi
    if [[ "${quote}" == "'" ]]; then
      if [[ "${ch}" == "'" ]]; then quote=''; else unquoted+="${ch}"; fi
      continue
    fi
    if [[ "${ch}" == $'\\' ]]; then
      next="${raw:i+1:1}"
      if [[ "${quote}" == '"' && "${next}" != [\$\`\"\\] ]]; then
        unquoted+="${ch}"
      else
        unquoted+="${next}"
        ((i++))
      fi
      continue
    fi
    if [[ "${quote}" == '"' ]]; then
      if [[ "${ch}" == '"' ]]; then quote=''; else unquoted+="${ch}"; fi
      continue
    fi
    case "${ch}" in
    "'" | '"') quote="${ch}" ;;
    '$')
      if [[ "${raw:i+1:1}" == "'" ]]; then
        quote=ansi
        ansi=''
        ((i++))
      else
        unquoted+='$'
      fi
      ;;
    *) unquoted+="${ch}" ;;
    esac
  done
}

# `eval` runs its words in this shell, so a cd in them moves every later
# command: `eval 'cd /tmp'; git diff -- x .env`. The text is read as this hook
# reads a command of its own, behind the directory state it starts under, and
# that reading reports whether it may leave the checkout. A reading that is
# refused counts as leaving, and so does text bash builds at runtime: a `$` or
# a backtick outside single quotes, or a substitution that cuts the command
# short ($2, the separator that ended it). $1 is the index of the `eval` word.
check_eval_segment() {
  local at=$(($1 + 1)) text='' armed='' reason k
  [[ "${seg_words[at]:-}" == -- ]] && ((at++))
  [[ "$2" == '$(' || "$2" == '`' ]] && left=eval-unread
  for ((k = at; k < ${#seg_words[@]}; k++)); do
    # shellcheck disable=SC2016 # the literal backtick is looked for
    if word_substitutes "${seg_raws[k]}" || [[ "${seg_raws[k]}" == *'`'* ]]; then
      left=eval-unread
    fi
    unquote_word "${seg_raws[k]}"
    text+="${unquoted} "
  done
  [[ -n "${text}" ]] || return 0
  if ((dir_changed)); then
    armed=':; '
  elif [[ "${command_string}" == *CDPATH* ]]; then
    armed='CDPATH=; '
  fi
  if reason="$(gate_alone "${armed}${text}")"; then
    [[ "${reason}" == *gate-dir-left* ]] && left=eval
    # Text that passes alone can still arm something for the command after it:
    # `eval 'HOME=/tmp'` is no refusal on its own, and `HOME=/tmp; git log -p`
    # is one. So it is read once more with a git read after it, on the same
    # line and on the next, which a comment or a here-document on the last
    # line of the text would hide from one of the two.
    gate_alone "${armed}${text}; git log -1"$'\n'"git log -1" >/dev/null || eval_armed=eval
  else
    # `eval cd /tmp '&&' git diff` holds the git command itself.
    if words_name_gated "${seg_words[@]}"; then
      refuse "${DIRECTORY_CHANGE_MSG}"
    fi
    [[ "${left}" == eval-unread ]] || left=eval
  fi
  return 0
}

# Whether a text may hold a cd, pushd or popd, the only commands the directory
# state reaches. A text with none is not read a second time: each such reading
# repeats at every level of nesting below it.
may_change_directory() {
  local joined="${1//$'\\\n'/}"
  # `$'\143d'` spells cd with none of its letters, and `c$""d` splits it.
  [[ "${joined}" == *'$'[\'\"]* ]] && return 0
  local bare="${joined//[\'\"\\]/}"
  [[ "${bare}" == *cd* || "${bare}" == *pushd* || "${bare}" == *popd* ]]
}

# One simple command, as the quote-removed words between two separators. Once
# an earlier command of the string has changed directory in a way that may
# leave the checkout (`left`), a later command that runs or names git, or
# names a gated prefix, is refused. The later words are read as a whole and
# not only at the name, so `sh -c 'git diff ...'` after the cd is held to the
# same test: its inner string is read on its own, without the cd.
#
# Two programs make the same move inside one simple command, and their words
# are held to the same test: `unshare -w DIR` (`--wd`) and `find ... -execdir`
# (`-okdir`), which runs its command in the folder of each match. `unshare -w
# /tmp git diff -- x .env` and `find /tmp -maxdepth 0 -execdir git diff -- x
# .env \;` ran git outside any repository, where it printed /tmp/.env or
# /.env. (`env -C DIR` is read above.)
left=''
# The separator that ended the command which first set it, as an index into
# `words`; -1 while there is none. Read with `setting_reach` below.
left_at=-1
# Set when the text of an `eval` arms something a later git or allow-listed
# command runs under (see `check_eval_segment`).
eval_armed=''
# The separator that ended the first command after which `dir_changed` is set,
# as an index into `words`; -1 while there is none.
dir_changed_at=-1
# The separators that end a command which may itself make a directory entry.
entry_seps=()
seg_end=0
seg_words=()
seg_raws=()
check_directory_segment() {
  local n=${#seg_words[@]} i=0 w opt moved=0 unshare=0 find=0
  # A quoted substitution before this point of the string may have made a
  # directory entry. It is one word here, often of an assignment, which the
  # walk below steps over.
  ((seg_end > body_changed_at)) && dir_changed=1
  seg_entry=0
  ((n)) || return 0
  while ((i < n)); do
    case "${seg_words[i]}" in
    '{' | '!' | if | then | else | elif | do | while | until | time | coproc | builtin | command) ((i++)) ;;
    # A `function NAME` header is stepped over with its name, as `f() {` is,
    # so the body of `function f { cd /tmp; }` is read at command position.
    function) i=$((i + 2)) ;;
    *)
      if [[ "${seg_words[i]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]]; then
        ((i++))
      else
        break
      fi
      ;;
    esac
  done
  if [[ -n "${left}" ]]; then
    words_name_gated "${seg_words[@]}" && refuse "${DIRECTORY_CHANGE_MSG}"
    # Any command but another cd may still make a directory entry, and a
    # string around this one has to hear of it: `x="$(cd -- . && ln -s / t)";
    # cd t` follows the new link.
    case "${seg_words[i]:-}" in
    cd | pushd | popd)
      # Text eval builds at run time names no folder. A cd that does leave
      # replaces that mark, so it reaches fed text and earlier commands.
      [[ "${left}" == eval-unread ]] && directory_change_leaves "${i}" && left="${seg_words[i]}"
      ;;
    '') ;;
    *) dir_changed=1 seg_entry=1 ;;
    esac
    return 0
  fi
  # After the `left` test: text that leaves the checkout also arms `eval_armed`
  # (it is re-read with a git read after it), and the folder-change message is
  # the one that says what is wrong.
  if [[ -n "${eval_armed}" ]]; then
    words_name_gated "${seg_words[@]}" && refuse "${EVAL_ARMED_MSG}"
  fi
  for w in "${seg_words[@]}"; do
    case "${w##*/}" in
    unshare) unshare=1 ;;
    find) find=1 ;;
    *) ;;
    esac
    if ((unshare)); then
      # -w DIR (--wd) and -R DIR (--root) start the command in DIR. unshare
      # takes any unique prefix of a long option, and --wd and --root are the
      # only ones starting with w and r, so --w and --r name them too.
      opt="${w%%=*}"
      [[ "${w}" =~ ^-[A-Za-z]*[wR] ]] && moved=1
      ((${#opt} >= 3)) && [[ "${opt}" == --* ]] && [[ --wd == "${opt}"* || --root == "${opt}"* ]] && moved=1
    fi
    ((find)) && [[ "${w}" == -execdir || "${w}" == -okdir ]] && moved=1
  done
  ((moved)) && words_name_gated "${seg_words[@]}" && refuse "${WRAPPER_CHDIR_MSG}"
  ((i < n)) || return 0
  case "${seg_words[i]}" in
  trap)
    # The action runs later in this shell, so a cd in it moves commands written
    # anywhere after: `trap 'cd /tmp' DEBUG; git diff`.
    for w in "${seg_raws[@]:i+1}"; do
      unquote_word "${w}"
      may_change_directory "${unquoted}" || continue
      [[ "$(gate_alone "${unquoted}" || printf 'gate-dir-left')" == *gate-dir-left* ]] && left=trap
    done
    dir_changed=1 seg_entry=1
    ;;
  cd | pushd | popd)
    directory_change_leaves "${i}" && left="${seg_words[i]}"
    ;;
  eval)
    check_eval_segment "${i}" "${1:-}"
    dir_changed=1 seg_entry=1
    ;;
  git)
    # A git read makes, renames and removes no directory entry, so a cd after
    # one is still read from the disk. Any other git command (`git checkout`
    # writes a committed symlink into the tree) may.
    case "${seg_words[i + 1]:-}" in
    status | diff | log | show) ;;
    *) dir_changed=1 seg_entry=1 ;;
    esac
    ;;
  *) dir_changed=1 seg_entry=1 ;;
  esac
  return 0
}
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  case "${kinds[idx]}" in
  sep)
    check_directory_segment "${words[idx]}"
    [[ -n "${left}" && "${left}" != eval-unread ]] && ((left_at < 0)) && left_at=${idx}
    ((seg_entry)) && entry_seps[idx]=1
    ((dir_changed && dir_changed_at < 0)) && dir_changed_at=${idx}
    seg_words=()
    seg_raws=()
    ;;
  word)
    seg_words+=("${words[idx]}")
    seg_raws+=("${raw_words[idx]}")
    seg_end=${word_ends[idx]}
    ;;
  *) seg_end=${word_ends[idx]} ;;
  esac
done
check_directory_segment
[[ -n "${left}" && "${left}" != eval-unread ]] && ((left_at < 0)) && left_at=${#words[@]}
((body_changed_at <= ${#command_string})) && dir_changed=1

# A quoted substitution's body was read alone above, without the directory
# state of the string around it, and the scan here reads that body as one
# word: `ln -s / t; x="$(cd t && git diff -- x .env)"` follows the link the
# string has just made, and `CDPATH=/tmp; x="$(cd x && git log -1)"` searches
# CDPATH, while the body alone named a folder inside the checkout. When this
# string may make a directory entry (`dir_changed`, which counts the commands
# inside its quoted substitutions) or names CDPATH anywhere, each body that
# may change directory is read again behind a statement that sets the same
# state, as the export rule above does. A command written after the
# substitution counts too, and so does the command the substitution is an
# operand of, and a command inside the body itself: `echo "$(cd tests && git
# log -1)"`, `x="$(cd tests && git log -1)"; echo "$x"` and `x="$(cd tests &&
# git log -1 | head -1)"` are refused with no link and no CDPATH, as the unquoted
# `echo $(cd tests && git log -1)` is. That is the over-refusing direction.
if ((dir_changed)) || [[ "${command_string}" == *CDPATH* ]]; then
  dir_armed='CDPATH='
  ((dir_changed)) && dir_armed=':'
  for body in "${subst_bodies[@]+"${subst_bodies[@]}"}"; do
    may_change_directory "${body}" || continue
    gate_alone "${dir_armed}; ${body}" >/dev/null ||
      refuse "${SUBSTITUTION_MSG_HEAD} \`${body}\`, with another command in this string (before, around, after or inside the substitution), or a CDPATH, that may change where a relative cd lands: ${DIRECTORY_CHANGE_MSG#blocked: }"
  done
fi

# The whole string with quoting removed, for the one test that is a substring
# match rather than a word: the shell removes quotes and backslashes on the
# way to git, so `--no-'index'` and `--no-\index` both reach it as
# `--no-index`.
normalized="${command_string//[\'\"\\]/}"

case "${normalized}" in
*--no-index*) refuse "${DIFF_MSG}" ;;
*) ;;
esac

# Git's path_inside_repo, which decides on the *spelling* rather than on where
# the path ends up. That distinction is the whole of this function, and folding
# `..` before the comparison gets it backwards: `git diff -- ../<checkout>/
# cosign.key -` names a file inside this repository by a route that leaves it
# and comes back, git's test calls that outside and enters the plain-file mode,
# and a gate that resolved the path first saw a tidy in-tree path and allowed
# it -- reading a denied path with two operands that both look local. So an
# absolute path, any `..` component, and the stdin operand `-` each count as
# outside here, and only a plain relative path is resolved at all. So does a
# leading `~`: to bash that is a home directory, never a path under this
# checkout, and resolving the literal put `~/.aws/credentials` inside the
# tree. Anything this cannot decide -- no working tree, no realpath on the
# host -- counts as outside too, so the gate refuses rather than guesses.
path_inside_worktree() {
  local candidate toplevel
  case "$1" in
  - | /* | '~'*) return 1 ;;
  ../* | */../* | */..) return 1 ;;
  ..) return 1 ;;
  esac
  toplevel="$(git rev-parse --show-toplevel 2>/dev/null)" || return 1
  candidate="$(realpath -m -s -- "$1" 2>/dev/null)" || return 1
  [[ "${candidate}" == "${toplevel}" || "${candidate}" == "${toplevel}"/* ]]
}

# Every test below reads a word as typed, and bash rewrites the words before
# git receives them. `$(...)`, `${x}`, `$x` and a backtick each supply words
# the operand scan never counted, so `git diff $(echo /dev/null) ./cosign.key`
# is one operand here and two at git -- one short of the refusal -- and
# `$'\x74'` is the letter t, so `--outpu$'\x74'=FILE` matches neither
# `--output` nor `--output=*` here and arrives at git as `--output=FILE`. The
# brace scan above catches a `${VAR}` and nothing else of this.
#
# They are refused rather than expanded, for the reason the brace scan gives:
# correct expansion means reimplementing bash in a hook -- nesting, quoting,
# word splitting on $IFS -- and a half-right expansion is a gate that
# disagrees with the shell in some other direction. A refusal cannot be
# half-right, and a git argument built at runtime was already outside what
# this hook can vouch for, so refusing it turns a silent pass into a visible
# refusal. Neither character has a literal form git relies on, the way
# `HEAD@{1}` relies on a brace, so unlike the brace test this one is every
# `$` and every backtick.
#
# The `$` half is scoped like the brace scan: to the words as typed of the
# command that starts at a `git` word and ends at the next separator bash
# honours, so `git diff HEAD | awk '{print $1}'` and `jq '.[$x]' f | git
# diff` are left alone while `git log -1; git diff $x` is refused at its
# own `git`. The words as typed are the right ones here as well: the
# normalized split cuts a *quoted* operator inside an argument, and a scope
# that closed there would hand `git log --grep='a|b' --outpu$'\x74'=FILE -1`
# its `$` word unwatched. A `$` *before* the first `git` word is not checked
# and does not need to be: the allow rules in .claude/settings.json match a
# literal `git diff`/`git log` prefix, so an invocation assembled out of an
# expansion (`$GIT diff ...`) matches no allow rule and prompts on its own.
expand_in_git=0
for raw_word in "${raw_words[@]+"${raw_words[@]}"}"; do
  if [[ -z "${raw_word}" ]]; then
    expand_in_git=0
    continue
  fi
  if ((expand_in_git)) && [[ "${raw_word}" == *'$'* ]]; then
    refuse "${EXPAND_MSG}"
  fi
  [[ "${raw_word//[\'\"\\]/}" == "git" ]] && expand_in_git=1
done

# The backtick half cannot use that scope: an unquoted backtick is itself a
# separator to the split above, so it closes the scope it would have to be
# refused in and leaves no word behind. It is refused on the normalized
# words instead -- where it survives as a word of its own -- from the first
# `git` word to the end of the string, the latch `--output` uses below. The
# cost is a backtick in a quoted program piped from git, which no session
# needs; the alternative is `git diff \`echo /dev/null\` ./cosign.key`.
expand_in_git=0
for word in "${words[@]+"${words[@]}"}"; do
  if ((expand_in_git)) && [[ "${word}" == *'`'* ]]; then
    refuse "${EXPAND_MSG}"
  fi
  [[ "${word}" == "git" ]] && expand_in_git=1
done

# The input redirection found by the scope scan above, refused only here so
# that a more specific refusal of the same string -- `xargs git diff
# <list.txt` is xargs's -- is the message the caller reads.
((reading_redirect)) && refuse "${STDIN_MSG}"

# A redirection written after a compound command. Bash applies a redirection
# written after the `}` of a brace group, the `)` of a subshell, or the `fi`,
# `done` or `esac` that ends an if, a loop or a case to every command inside
# it, so `{ git diff HEAD; } >.env` truncates the file before git starts and
# `( git log --stdin ) <.env` prints its first line, exactly as the refused
# `git diff HEAD >.env` and `git log --stdin <.env` do. The scopes above end
# at the `;` inside the group and never see the redirection, which stands in
# a command of its own with no git in it (atomic-image-builder's
# grouped_redirection() is the reading ported here).
#
# So the groups open at each entry are kept on a stack, each marked once git
# or an allow-listed prefix runs inside it (`gated_words`, `git_words`, from
# the scan above), and at the word that closes one the redirections up to
# the next separator are read with the rule the commands inside would apply:
# a write for git and every gated prefix, a file on stdin for git. A `$(...)`,
# `<(...)` or `>(...)` and an array's `NAME=(...)` are kept on the stack so
# their `)` closes no group, and a substitution inside a group marks the
# group too, since the group's streams are its streams. A reserved word counts
# only where a command name stands and typed without quotes, as bash reads it;
# a case pattern's `)`, and its optional leading `(`, open and close nothing.
# A NAME after `coproc` is stepped over (`coproc NAME { ...; } >.env`). `2>&1`
# and a redirection after a group with no gated command in it are not refused.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GROUPED_REDIRECT_MSG='blocked: an output redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>) is written after the `}`, `)`, `fi`, `done` or `esac` that ends a group holding git or an allow-listed command, and bash applies a redirection written there to every command inside the group, so the shell opens the file for writing before that command runs: `{ git diff HEAD; } >cosign.pub` truncates the trust anchor exactly as the refused `git diff HEAD >cosign.pub` does, with braces around it. Bypass and auto modes prompt for nothing, so the group is held to the rule its command is. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) and a redirection after a group with no checked command in it are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
GROUPED_STDIN_MSG='blocked: an input redirection from a file (<FILE) is written after the `}`, `)`, `fi`, `done` or `esac` that ends a group holding a git command, and bash hands that file to every command inside the group on standard input, so git reads it exactly as it would with the redirection written on the command itself: `( git log --stdin ) <.env` prints the first line of the file as a bad revision, past the Read(...) deny rules in .claude/settings.json. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) open no file and are not affected.'

group_kinds=()  # per open group: `{`, `(`, if, for, while, until, select, case, or `$` for a substitution
group_starts=() # the entry that opened it
group_writes=() # 1 once git or a gated prefix runs inside it
group_reads=()  # 1 once git runs inside it
case_states=()  # for a case: head before its `in`, pattern where a pattern stands, body in a clause
group_bodies=() # 1 when it is a function's body
closed_kind=''  # the group pop_group ended, and what ran inside it
closed_writes=0
closed_reads=0
body_next=0 # a function's name was just read: the next group is its body
fn_writes=0 # a function body that closed ran git or a gated prefix
fn_reads=0  # a function body that closed ran git
fn_names=() # the name of each function the string defines
loop_spans=() # "START END" for each loop: the entries of its keyword and its `done` or `}`
closed_start=-1 # the entry that opened the group pop_group ended

push_group() {
  group_kinds+=("$1")
  group_starts+=("$2")
  group_writes+=(0)
  group_reads+=(0)
  case_states+=(head)
  group_bodies+=("${body_next}")
  body_next=0
}

# Ends the innermost open group whose kind is one of the space-separated
# kinds in $1, and every group opened inside it, and keeps what it was in
# `closed_kind`, `closed_writes` and `closed_reads`. A closer with no such
# group open ends nothing: bash runs nothing for that syntax error, and
# the groups around it are kept as bash would read the rest.
pop_group() {
  local p
  closed_kind=''
  for ((p = ${#group_kinds[@]} - 1; p >= 0; p--)); do
    [[ " $1 " == *" ${group_kinds[p]} "* ]] || continue
    closed_kind="${group_kinds[p]}"
    closed_start="${group_starts[p]}"
    closed_writes="${group_writes[p]}"
    closed_reads="${group_reads[p]}"
    if ((group_bodies[p])); then
      ((closed_writes)) && fn_writes=1
      ((closed_reads)) && fn_reads=1
    fi
    while ((${#group_kinds[@]} > p)); do
      unset 'group_kinds[-1]' 'group_starts[-1]' 'group_writes[-1]' 'group_reads[-1]' 'case_states[-1]' 'group_bodies[-1]'
    done
    return 0
  done
  return 1
}

group_command=1  # the next word stands where a command name does
group_function=0 # `function` was just read: the next word is the definition's name
group_time=0     # the word just read is `time`, or its `-p`
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  after_time=${group_time}
  group_time=0
  if ((${gated_words[idx]:-0})); then
    for ((g = 0; g < ${#group_kinds[@]}; g++)); do
      group_writes[g]=1
      ((${git_words[idx]:-0})) && group_reads[g]=1
    done
  fi
  # A body line is text to bash: a `}` or `fi` in one closes nothing, and a
  # redirection in one is no redirection of the group.
  ((${body_flags[idx]:-0})) && continue
  closed_kind=''
  top=$((${#group_kinds[@]} - 1))
  top_kind=''
  top_state=''
  if ((top >= 0)); then
    top_kind="${group_kinds[top]}"
    top_state="${case_states[top]}"
  fi
  raw="${raw_words[idx]}"
  if [[ "${kinds[idx]}" == target ]]; then
    # A redirection before a group's first word leaves it where a command
    # name stands (`>out { ...; }`, `time -p >out { ...; }`).
    group_time=${after_time}
    continue
  elif [[ "${kinds[idx]}" == sep ]]; then
    # shellcheck disable=SC2016 # the literal `$(` and `$)` are separator names
    case "${words[idx]}" in
    '(')
      if [[ "${top_kind}" == case && "${top_state}" == pattern ]]; then
        : # a case pattern's optional opening paren
      elif ((idx > 0)) && [[ "${kinds[idx - 1]}" == word ]] &&
        [[ "${raw_words[idx - 1]}" == '<(' || "${raw_words[idx - 1]}" == '>(' || "${raw_words[idx - 1]}" == *= ]]; then
        push_group '$' "${idx}" # a process substitution, or an array's values
      else
        push_group '(' "${idx}"
      fi
      group_command=1
      ;;
    '$(')
      push_group '$' "${idx}"
      group_command=1
      ;;
    '$)')
      pop_group '$'
      closed_kind=''
      group_command=0
      ;;
    ')')
      if [[ "${top_kind}" == '(' || "${top_kind}" == '$' ]]; then
        top_start="${group_starts[top]}"
        pop_group "${top_kind}"
        group_command=0
        if [[ "${closed_kind}" == '$' ]]; then
          closed_kind=''
        elif ((top_start == idx - 1)); then
          # `name()`: the function's compound body follows.
          closed_kind=''
          group_command=1
          body_next=1
          ((top_start > 0)) && fn_names+=("${words[top_start - 1]}")
        fi
      elif [[ "${top_kind}" == case ]]; then
        case_states[top]=body # the `)` that ends a clause's pattern
        group_command=1
      else
        group_command=0
      fi
      ;;
    *)
      # `;;`, `;&` and `;;&` end a case clause, and the next word is a
      # pattern. The split keeps them as single separators, so they are
      # read from the string itself: a newline is a separator too.
      if [[ "${top_kind}" == case && "${top_state}" == body ]] &&
        [[ "${command_string:offsets[idx]:2}" == ';;' || "${command_string:offsets[idx]:2}" == ';&' ]]; then
        case_states[top]=pattern
      fi
      group_command=1
      ;;
    esac
  elif [[ "${top_kind}" == case && "${top_state}" != body ]]; then
    if [[ "${raw}" == in && "${top_state}" == head ]]; then
      case_states[top]=pattern
    elif [[ "${raw}" == esac && "${top_state}" == pattern ]]; then
      pop_group case
    fi
    group_command=0
  elif ((group_function)); then
    group_function=0
    group_command=1
    body_next=1
    fn_names+=("${words[idx]}")
  elif [[ "${top_kind}" == for || "${top_kind}" == select ]] && [[ "${raw}" == do || "${raw}" == '{' ]] &&
    { ((group_command)) || [[ "${words[idx - 1]}" == ')' ]]; }; then
    # The loop's body opens, after `for ((...))` with no separator too. A
    # brace body has no `done`, so its `}` ends the loop.
    if [[ "${raw}" == do ]]; then
      group_kinds[top]=loop-do
    else
      group_kinds[top]=loop-brace
      push_group '{' "${idx}"
    fi
    group_command=1
  elif ((group_command)); then
    case "${raw}" in
    '{') push_group '{' "${idx}" ;;
    '}')
      pop_group '{'
      if [[ "${closed_kind}" == '{' ]] && ((${#group_kinds[@]})) && [[ "${group_kinds[-1]}" == loop-brace ]]; then
        pop_group loop-brace && loop_spans+=("${closed_start} ${idx}")
      fi
      group_command=0
      ;;
    if | while | until) push_group "${raw}" "${idx}" ;;
    for | select | case)
      push_group "${raw}" "${idx}"
      group_command=0
      ;;
    'fi')
      pop_group if
      group_command=0
      ;;
    'done')
      pop_group 'for select while until loop-do loop-brace' && loop_spans+=("${closed_start} ${idx}")
      group_command=0
      ;;
    'esac')
      pop_group case
      group_command=0
      ;;
    function)
      group_function=1
      group_command=0 # never read: the entry after function sets it before any test of it
      ;;
    '!' | then | else | elif | do) ;;
    time) group_time=1 ;;
    coproc)
      # `coproc NAME { ...; }`: the NAME is the coprocess's; the group is next.
      coproc_name_is_next "${idx}" && idx=$((idx + 1))
      ;;
    -p | --)
      # `time -p { ...; }`: time's option is not the command, so the group
      # after it still stands where a command name does.
      if ((after_time)); then
        [[ "${raw}" == -p ]] && group_time=1
      else
        group_command=0
      fi
      ;;
    *)
      [[ "${words[idx]}" =~ ^[A-Za-z_][A-Za-z0-9_]*(\[[^]]*\])?\+?= ]] || group_command=0
      ;;
    esac
  fi
  [[ -n "${closed_kind}" ]] && ((closed_writes || closed_reads)) || continue
  for ((k = idx + 1; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] && break
    [[ "${kinds[k]}" == target ]] || continue
    if ((closed_writes)) && redirection_writes_a_path "${redirects[k]}" "${words[k]}"; then
      refuse "${GROUPED_REDIRECT_MSG}"
    fi
    if ((closed_reads)) && redirection_reads_a_path "${redirects[k]}" "${words[k]}"; then
      refuse "${GROUPED_STDIN_MSG}"
    fi
  done
done

# A call of a function whose body runs git or an allow-listed command. Bash
# applies a redirection on the call to the body, so `f() { git diff HEAD; };
# f >.env` truncates the file before git starts and `f() { git log --stdin;
# }; f <.env` prints its first line, exactly as a redirection after the
# body's `}` does. The call stands in a command of its own with no git in it,
# and it can be spelled many ways (`>.env f`, `g() { f; }; g >.env`, `eval f
# >.env`, `bash -c f >.env` after `export -f f`). So once a function body
# holding git or a gated prefix has closed, every redirection in the string
# is held to that body's rule, wherever it stands: a write for git and every
# gated prefix, a file on stdin for git. A string that exports such a
# function (`export -f`, `declare -fx`, `typeset -fx`, or `set -a` before the
# definition) hands it to a child shell, which can run it with a redirection
# inside a command string this scan reads as one word (`bash -c 'f >.env'`),
# so it is refused as well. Neither looks at which function is called
# or where the redirection stands, so both can only over-refuse. A descriptor
# form (`2>&1`, `>&-`) and a here-document or here-string open no path.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_REDIRECT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command, and it also opens a file with a redirection (>, >>, >|, &>, &>>, N>, >&FILE, <>). Bash applies a redirection on a call of a function to its body, so `f() { git diff HEAD; }; f >cosign.pub` truncates the trust anchor exactly as the refused `git diff HEAD >cosign.pub` does. A call can be spelled many ways (`>out f`, a call from another function, `eval f`, `bash -c f`), so every redirection that opens a file in such a string is refused. These commands print to stdout; read that, or pipe it. Descriptor forms (2>&1, >&2, >&-) are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_STDIN_MSG='blocked: this string defines a function whose body runs git, and it also hands a file to a command on standard input (<FILE). Bash applies a redirection on a call of a function to its body, so `f() { git log --stdin; }; f <.env` prints the first line of the file as a bad revision, past the Read(...) deny rules in .claude/settings.json. Name revisions and paths as arguments instead. </dev/null, a here-document or here-string (<<, <<<) and a descriptor form (<&0) are not affected.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_EXPORT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and exports functions to child shells (export -f, declare -fx, typeset -fx, or set -a before the definition). A child shell runs the exported function with whatever redirection its command string puts on the call: `f() { git diff HEAD; }; export -f f; bash -c '"'"'f >.env'"'"'` truncates .env exactly as the refused `git diff HEAD >.env` does, from a command string this gate reads as one word. Run git directly instead of through an exported function.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_TRAP_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and sets a trap. A trap action is a command string this gate reads as one word, and the shell runs it in the current shell, so `f() { git diff HEAD; }; trap '"'"'f >.env'"'"' EXIT` truncates .env exactly as the refused `git diff HEAD >.env` does, with no export needed. Run git directly instead of through a function, or leave the trap out.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_CALLBACK_MSG='blocked: this string defines a function whose body runs git or an allow-listed command and uses mapfile or readarray. The -C callback is a command string this gate reads as one word, and the shell runs it in the current shell, so `f() { git diff HEAD; }; mapfile -C '"'"'f >.env'"'"' -c 1 a <<< x` truncates .env exactly as the refused `git diff HEAD >.env` does. Run git directly instead of through a function, or leave mapfile out.'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
FUNCTION_TEXT_MSG='blocked: this string defines a function whose body runs git or an allow-listed command, and a quoted word, here-string or here-document body holds a redirection (> or <). Such text is run as shell code by `source /dev/stdin <<< '"'"'f >.env'"'"'`, a PS4 or `${x@P}` substitution, `complete -C`, arithmetic, or `bash -c "$(declare -f f); f >.env"`, and it calls the function with a redirection that opens a file exactly as the refused `f >.env` does. Every > or < in such text, and any backslash escape in a $'...' word, is refused. Run git directly instead of through a function.'

if ((fn_writes || fn_reads)); then
  ((allexport)) && refuse "${FUNCTION_EXPORT_MSG}"
  exporter=0 # an export, declare or typeset word was read in this command
  for ((k = 0; k < ${#words[@]}; k++)); do
    # A quoted word, a here-string operand or a here-document body can hold
    # shell text that runs in this shell or a child (`source /dev/stdin <<<
    # 'f >.env'`, `PS4='$(f >.env)'`, `bash -c "$(declare -f f); f >.env"`),
    # so a > or < anywhere in one is refused.
    if [[ "${kinds[k]}" != sep ]]; then
      if ((fn_writes)) && [[ "${words[k]}" == *'>'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
      if ((fn_reads)) && [[ "${words[k]}" == *'<'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    fi
    # A here-document body is tokenized, so a `>` or `<` in it lands in
    # redirects[k] with only the path in words[k]: refuse that operator too.
    if ((${body_flags[k]:-0})) && [[ "${kinds[k]}" == target ]]; then
      if ((fn_writes)) && [[ "${redirects[k]}" == *'>'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
      if ((fn_reads)) && [[ "${redirects[k]}" == *'<'* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    fi
    # An ANSI-C word ($'...') with a backslash can spell a > or < as \x3e,
    # \076 or \u003e, which bash decodes before it runs the text.
    if [[ "${kinds[k]}" != sep && "${raw_words[k]}" == *\$\'*\\* ]]; then refuse "${FUNCTION_TEXT_MSG}"; fi
    ((${body_flags[k]:-0})) && continue
    case "${kinds[k]}" in
    sep) exporter=0 ;;
    target)
      if ((fn_writes)) && redirection_writes_a_path "${redirects[k]}" "${words[k]}"; then
        refuse "${FUNCTION_REDIRECT_MSG}"
      fi
      if ((fn_reads)) && redirection_reads_a_path "${redirects[k]}" "${words[k]}"; then
        refuse "${FUNCTION_STDIN_MSG}"
      fi
      ;;
    *)
      case "${words[k]}" in
      export | declare | typeset) exporter=1 ;;
      trap) refuse "${FUNCTION_TRAP_MSG}" ;;
      mapfile | readarray) refuse "${FUNCTION_CALLBACK_MSG}" ;;
      -*f*) ((exporter)) && [[ "${words[k]}" != --* ]] && refuse "${FUNCTION_EXPORT_MSG}" ;;
      *) ;;
      esac
      ;;
    esac
  done
  # The body stands before an export it can be called after: `f() { git diff
  # HEAD; }; export GIT_EXTERNAL_DIFF=prog; f`. Which call comes where is not
  # read, so an export anywhere in such a string counts.
  ((export_idx >= 0)) && refuse "${EXPORT_ENV_MSG}"
fi

# From which entry on a setting made at entry $1 reaches a command, in `reach`.
# Bash can run a command written before the setting after it: the next pass of
# a loop holding both (`for i in 1 2; do git diff HEAD; export
# GIT_EXTERNAL_DIFF=./x; done`), so the setting counts from the loop's start,
# and a function called later, so in a string that defines one it counts
# everywhere, as for the function rule above.
setting_reach() {
  local span
  reach=$1
  ((reach >= 0)) || return 0
  ((${#fn_names[@]})) && reach=-1
  for span in "${loop_spans[@]+"${loop_spans[@]}"}"; do
    (($1 > ${span% *} && $1 < ${span#* } && ${span% *} < reach)) && reach=${span% *}
  done
  return 0
}
# Decided once, over the whole string.
setting_reach "${export_idx}"
export_reach=${reach}
setting_reach "${inherited_idx}"
inherited_reach=${reach}
((export_idx >= 0 && gate_idx > export_reach)) && refuse "${EXPORT_ENV_MSG}"
((inherited_idx >= 0 && gate_idx > inherited_reach)) && refuse "${INHERITED_ENV_MSG}"
# A directory change reaches as far back as a setting does: `f() { git diff; };
# cd /tmp; f`. The scan above has refused what is written after it.
setting_reach "${left_at}"
left_reach=${reach}
((left_at >= 0 && left_reach < left_at && gate_idx > left_reach)) && refuse "${DIRECTORY_CHANGE_MSG}"

# An assignment in front of a call of a function is exported to every command
# of its body: `f() { git diff HEAD; }; GIT_EXTERNAL_DIFF=./x f` runs ./x, and
# so does `... eval f`. The string is read again as though the setting were
# exported, so git or an allow-listed command anywhere in it counts, in the
# body or not. A string that exports is not read again: the rule above has
# decided it, and the second reading is such a string, so there is no third. A
# function an earlier Bash call defined is not seen.
#
# A trap's action runs under such an assignment too when it fires while one of
# these builtins runs: `trap 'git diff HEAD' EXIT; GIT_EXTERNAL_DIFF=./x exit`,
# RETURN as `source` or `.` finishes, ERR or DEBUG inside an `eval`. So in a
# string that sets a trap they are read as a call of a function is.
if ((export_idx < 0 && (${#fn_names[@]} || sets_trap))); then
  armed_names=("${fn_names[@]+"${fn_names[@]}"}" eval)
  ((sets_trap)) && armed_names+=(exit source .)
  for name in "${assigned_names[@]+"${assigned_names[@]}"}"; do
    for armed_name in "${armed_names[@]}"; do
      [[ "${name}" == "${armed_name}" ]] || continue
      gate_alone "export GATE_ARMED=1"$'\n'"${command_string}" >/dev/null || refuse "${GATED_ENV_MSG}"
      break 2
    done
  done
fi

# A setting in front of a special builtin reaches as far as an export does.
# Decided after the rules above, which say more about the strings they refuse.
# The earlier of the two positions counts: an export written after git must not
# hide the setting in front of it.
if ((special_idx >= 0 && (export_idx < 0 || special_idx < export_idx))); then
  export_idx=${special_idx}
  setting_reach "${export_idx}"
  export_reach=${reach}
  ((gate_idx > export_reach)) && refuse "${EXPORT_ENV_MSG}"
fi

# An `exec` that opens a file for the shell itself. `exec <.env` makes the
# file the shell's standard input and `exec 3<.env` its descriptor 3, so
# every later command of the string inherits it: `exec <.env; git log
# --stdin` and `exec 3<.env; git log --stdin <&3` print the first line of the
# file exactly as `git log --stdin <.env` does, with the redirection in a
# command of its own with no git in it (atomic-image-builder's
# exec_reading_redirection()). So when the string names git
# anywhere, quotes removed -- inside a brace group, or in a command string a
# child shell inherits the descriptor in (`bash -c 'git log --stdin'`) -- a
# `<` or `<>` from any path but /dev/null on a command with an `exec` word in
# it is refused. Where the exec stands relative to git is not weighed, and
# neither is whether it names a command: one that fails to run keeps the
# shell, and its redirections, under `shopt -s execfail`. Both can only
# over-refuse. An exec in the text an `eval` runs or the action a `trap`
# runs, both in this shell (`trap 'exec <.env' DEBUG`), is read the same way.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
EXEC_STDIN_MSG='blocked: an exec in this string opens a file for reading (<FILE, N<FILE, <>FILE), and an exec that keeps the shell (it runs no command, or its command fails under shopt -s execfail) opens it for the shell itself, so every later command of the string inherits it: `exec <.env; git log --stdin` and `exec 3<.env; git log --stdin <&3` print the first line of the file as a bad revision exactly as `git log --stdin <.env` does, past the Read(...) deny rules in .claude/settings.json. An exec in the text of an eval or the action of a trap runs in this shell too, and a child shell (`bash -c`) inherits the descriptor. This string also runs git, so the exec is refused. Name revisions and paths as arguments instead. exec </dev/null opens nothing to print and is not affected.'

# An `exec` with an output redirection is the write twin: `exec >.env; git
# diff HEAD` makes the file the shell's standard output, so git's diff is
# written into it exactly as `git diff HEAD >.env` writes it. Refused the same
# way, wherever the exec stands in a string that names git. A descriptor form
# (`exec 2>&1`, `exec >&-`) and /dev/null open no file to write.
EXEC_STDOUT_MSG='blocked: an exec in this string opens a file for writing (>FILE, >>FILE, >|FILE, &>FILE, N>FILE), and an exec that keeps the shell opens it for the shell itself, so every later command of the string writes to it: `exec >.env; git diff HEAD` writes the diff into .env exactly as the refused `git diff HEAD >.env` does. This string also runs git, so the exec is refused. Descriptor forms (2>&1, >&2, >&-) and /dev/null are not affected.'

# Whether a command text, quotes already removed, holds an `exec` with an
# input redirection from a path other than /dev/null. `<<`, `<<<` and `<&N`
# open no path; a `(` or `)` ends the command as a `;` does.
exec_word_re='(^|[[:space:]{!])exec([[:space:]]|$)'
exec_input_re='(^|[^<])[<][>]?[[:space:]]*([^[:space:]<>&]+)(.*)$'
text_execs_an_input() {
  local text="$1" piece
  text="${text//[$';&|()']/$'\n'}"
  while IFS= read -r piece; do
    [[ "${piece}" =~ ${exec_word_re} ]] || continue
    while [[ "${piece}" =~ ${exec_input_re} ]]; do
      [[ "${BASH_REMATCH[2]}" != /dev/null ]] && return 0
      piece="${BASH_REMATCH[3]}"
    done
  done <<<"${text}"
  return 1
}

if [[ "${normalized}" =~ ${git_name_re} ]]; then
  seg_exec=0   # a word of this command is exec
  seg_opens=0  # a redirection of this command reads a path other than /dev/null
  seg_writes=0 # a redirection of this command writes a path other than /dev/null
  seg_runs=0   # this command is an eval or a trap, whose words are shell text
  for ((idx = 0; idx <= ${#words[@]}; idx++)); do
    if ((idx == ${#words[@]})) || [[ "${kinds[idx]}" == sep ]]; then
      ((seg_exec && seg_opens)) && refuse "${EXEC_STDIN_MSG}"
      ((seg_exec && seg_writes)) && refuse "${EXEC_STDOUT_MSG}"
      seg_exec=0
      seg_opens=0
      seg_writes=0
      seg_runs=0
      continue
    fi
    if [[ "${kinds[idx]}" == target ]]; then
      if [[ "${redirects[idx]}" == '<' || "${redirects[idx]}" == '<>' ]] && [[ "${words[idx]}" != /dev/null ]]; then
        seg_opens=1
      fi
      if [[ "${redirects[idx]}" != '<>' && "${words[idx]}" != /dev/null ]] && redirection_writes_a_path "${redirects[idx]}" "${words[idx]}"; then
        seg_writes=1
      fi
      continue
    fi
    [[ "${words[idx]##*/}" == exec ]] && seg_exec=1
    if ((seg_runs)) && text_execs_an_input "${words[idx]}"; then
      refuse "${EXEC_STDIN_MSG}"
    fi
    if ((${command_names[idx]:-0})); then
      [[ "${words[idx]}" == eval || "${words[idx]}" == trap ]] && seg_runs=1
    fi
  done
fi

# Whether a word of a blame invocation names a file for blame to read (see
# the header). A long option counts in any spelling parse-options accepts:
# `--con` is the shortest unambiguous prefix of --contents (`--co` is also
# --color-lines), and `--ignore-revs` the shortest of --ignore-revs-file
# that is not --ignore-rev, which takes a revision. A short cluster is read
# a letter at a time until the first letter that takes a value: `-S` names
# a file, and the rest of a `-L` word is a line range.
blame_option_reads_a_file() {
  local word="$1" name letters letter
  if [[ "${word}" == --* ]]; then
    name="${word#--}"
    name="${name%%=*}"
    ((${#name} >= 3)) && [[ "contents" == "${name}"* ]] && return 0
    ((${#name} >= 11)) && [[ "ignore-revs-file" == "${name}"* ]] && return 0
    return 1
  fi
  letters="${word#-}"
  while [[ -n "${letters}" ]]; do
    letter="${letters:0:1}"
    letters="${letters:1}"
    [[ "${letter}" == S ]] && return 0
    [[ "${letter}" == L ]] && return 1
  done
  return 1
}

seen_git=0
in_git=0
in_diff=0
in_blame=0
blame_after_dashdash=0
operands=0
unresolved=0
after_dashdash=0
skip_git_option_value=0

for ((idx = 0; idx < ${#words[@]}; idx++)); do
  word="${words[idx]}"
  kind="${kinds[idx]}"
  if [[ "${kind}" == sep ]]; then
    # The operand scan starts over at each command boundary. `in_git` does not:
    # it latches for the rest of the command string, so an `--output` in any
    # later command of the same string -- `git log --grep=a|b
    # --output=cosign.pub -1` is `git log --grep=a` piped into `b --output=...`
    # -- is refused rather than handed back unwatched. The cost is refusing an
    # `--output` that belongs to some later non-git command; the alternative
    # is a bypass spelled with one pipe.
    seen_git=0
    in_diff=0
    in_blame=0
    blame_after_dashdash=0
    skip_git_option_value=0
    continue
  fi

  # The target of a redirection is the shell's, not git's: `git diff HEAD
  # 2>&1` has one operand, and the `1` is neither a revision nor a path. The
  # targets the shell would open for writing were refused above.
  [[ "${kind}" == target ]] && continue

  # Scoped to the git invocation as a whole, and checked before anything below
  # skips a dash-prefixed word: the write primitive belongs to the
  # diff-generation machinery rather than to one subcommand, so `git log -p
  # --output=FILE` and `git show --output=FILE` reach it without the word
  # `diff` appearing anywhere. `--output=x` and a bare `--output` (the space
  # form, whose path is the next word) are the two spellings; the pattern is
  # anchored so `--output-indicator-new=%` does not match it.
  #
  # This is deliberately wider than the allow list: a `git commit -m` whose
  # message happens to contain the word --output is refused too. That costs a
  # rephrased commit message; the alternative is a list of which git
  # subcommands accept the flag, and the subcommand this hook forgot is the
  # hole.
  # Brace expansion is the last rewrite bash performs that this scan can still
  # see, and it undoes both refusals below. It splits one word into several --
  # `git diff {/dev/null,./cosign.key}` is a single word here and two operands
  # to git, so the operand count never reaches 2 -- and it splits a flag name
  # apart -- `--outpu{t,t}=FILE` matches neither `--output` nor `--output=*`
  # here and arrives at git as `--output=FILE --output=FILE`. It needs no
  # variable and no subshell, so it is not one of the runtime-built arguments
  # this hook says it cannot see; it is plainly in the string and simply was
  # not expanded.
  #
  # Refused rather than expanded. Expanding means reimplementing bash's rules
  # in this hook -- nesting, `{1..9}` sequences, quoting -- and a half-right
  # expansion is a gate that disagrees with the shell in some other direction.
  # A refusal cannot be half-right. It is not every brace, though: bash leaves
  # a brace alone unless a comma or a `..` range sits inside it, and git's own
  # `@{...}` revision syntax -- `HEAD@{1}`, `main@{upstream}`, `@{-1}`,
  # `@{2.days.ago}` -- is spelled with exactly that literal form. Refusing it
  # blocks the ordinary diff against the previous commit for no gain, so the
  # test is `brace_would_expand`: a comma or `..` somewhere after a `{` and
  # before a `}`, which every expansion bash performs must have, and nothing
  # bash would leave alone needs. That test ran above, on the words as
  # typed, because the words here have had their quotes removed and a quote
  # is what keeps `{a';',b}` one word.
  #
  # Scoped to the git invocation's own words, so `awk '{print}'` and
  # `jq '{a:1}'` are untouched whether they come before, after, or without a
  # git command in the same string (see `raw_in_git` above). The cost is a
  # `${VAR}` inside a git invocation, which is a runtime-built argument this
  # hook already cannot inspect -- refusing it is stricter than the status
  # quo, not weaker. A brace *before* the first `git` word is not
  # checked and does not need to be: the allow rules in .claude/settings.json
  # match a literal `git diff`/`git log` prefix, so a git invocation assembled
  # out of braces (`{git,:} diff ...`, `g{i,i}t diff ...`) matches no allow
  # rule and prompts on its own.
  if ((in_git)); then
    case "${word}" in
    --output | --output=*) refuse "${OUT_MSG}" ;;
    esac
  fi

  # A blame invocation's words up to `--`: after it every word is a path.
  if ((in_blame)); then
    ((blame_after_dashdash)) && continue
    if [[ "${word}" == "--" ]]; then
      blame_after_dashdash=1
    elif [[ "${word}" == -?* ]] && blame_option_reads_a_file "${word}"; then
      refuse "${BLAME_MSG}"
    fi
    continue
  fi

  if ((in_diff)); then
    if [[ "${word}" == "--" ]]; then
      if ((operands > 0)); then
        # A revision or path already stopped git's scan, so what follows is a
        # pathspec resolved against the repository, never a plain file.
        seen_git=0
        in_diff=0
      else
        # Nothing preceded the `--`: git consumes it and applies the
        # two-operand test to the words after it. Count those instead.
        after_dashdash=1
      fi
      continue
    fi
    if ((after_dashdash)); then
      # Git does not parse options here: `-x` after `--` is a path named -x.
      ((operands++))
      path_inside_worktree "${word}" || unresolved=1
      if ((operands >= 2 && unresolved)); then
        refuse "${DIFF_MSG}"
      fi
      continue
    fi
    # `-` is not an option here. Git diff reads it as the stdin operand and
    # counts it toward the same two-operand test, so `git diff /etc/shadow -`
    # prints the file with one flagless operand and one dash -- while a scan
    # that skips every dash-prefixed word sees a single operand and never
    # reaches the refusal. It is the one word git treats as an operand and a
    # loop like this one would treat as an option: every other `-x` is a flag
    # git would reject if it were not one.
    [[ "${word}" == -* && "${word}" != "-" ]] && continue
    ((operands++))
    git rev-parse --verify --quiet "${word}^{commit}" >/dev/null 2>&1 || unresolved=1
    if ((operands >= 2 && unresolved)); then
      refuse "${DIFF_MSG}"
    fi
    continue
  fi

  if ((seen_git)); then
    if ((skip_git_option_value)); then
      # The value half of a two-token git global option. Without this the
      # directory or setting is read as the subcommand, git is forgotten, and
      # the operand scan never starts at all: `git -C / diff /dev/null
      # etc/shadow` would go through uninspected. No allow rule matches that
      # spelling today, so it prompts -- but a gate whose coverage depends on
      # an allow rule's exact prefix is one allow-list edit from silence.
      skip_git_option_value=0
      continue
    fi
    case "${word}" in
    # The git-level options that load a program or move git somewhere else.
    # Stepping over them was enough while the only question was where the
    # subcommand is; it is not, because each reaches past the words an allow
    # rule matched: `-c diff.external=` runs a program per changed path, and
    # `-C <dir>` makes the containment test below answer about a directory
    # git has already left. Both attached and separated values are the same
    # option to git (`-C/tmp`, `-ccolor.ui=false`), so the pattern is the
    # prefix; in this position no other git option begins with `-c` or `-C`.
    # `--git-dir`, `--bare` and `--work-tree` join them: the first two name
    # the repository whose config git loads -- the one spelling the settings
    # env's safe.bareRepository=explicit still lets reach a bare repository
    # committed into a branch -- and the third is -C for the files git reads.
    -c* | -C* | --config-env | --config-env=* | --exec-path | --exec-path=* | \
      --git-dir | --git-dir=* | --bare | --work-tree | --work-tree=*)
      refuse "${GIT_GLOBAL_MSG}"
      ;;
    # `--shallow-file FILE` reads FILE before the subcommand and quotes the
    # first line it cannot parse; its value is the next word too, so stepping
    # over the option alone read FILE as the subcommand and ended the walk.
    --shallow-file | --shallow-file=*)
      refuse "${SHALLOW_FILE_MSG}"
      ;;
    --namespace | --super-prefix | --attr-source)
      skip_git_option_value=1
      continue
      ;;
    esac
    # git-level options such as --no-pager sit between `git` and the subcommand.
    [[ "${word}" == -* ]] && continue
    # The subcommand, reached after every global option: from a session
    # outside the checkout git runs outside any repository, where the operand
    # checks below, which resolve against the checkout, decide nothing.
    ((session_outside)) && refuse "${SESSION_OUTSIDE_MSG}"
    if [[ "${word}" == "diff" ]]; then
      in_diff=1
      operands=0
      unresolved=0
      after_dashdash=0
      continue
    fi
    if [[ "${word}" == "blame" || "${word}" == "annotate" ]]; then
      in_blame=1
      blame_after_dashdash=0
      seen_git=0
      continue
    fi
    seen_git=0
  fi

  # A literal path to git (`/usr/bin/git diff`) is git as well.
  if [[ "${word##*/}" == "git" ]]; then
    seen_git=1
    in_git=1
  fi
done

# A gated command behind a program this hook does not step over.
#
# `is_wrapper` names the wrappers the name scan steps over, but no list of
# programs that run their arguments as a command is complete: `setarch
# x86_64 gh pr view 1 --jq env`, `strace -o /dev/null gh ...`, `prlimit git
# diff ...` and `setpriv git diff ...` run the words after them, and `sh -c
# '...'`, `script -qc '...'` and `eval '...'` hand a shell a whole string.
# The git scans above open at any `git` word, so the plain-file read behind
# `setarch` was already refused, but the gh filter rule reads gh only as a
# command's name, and a command string is one word to every scan here, so
# `setarch x86_64 gh pr view 1 --json number --jq env` printed GH_TOKEN and
# `script -qc 'git diff /dev/null ./.env' /dev/null` printed the file. None
# of them matches an allow rule, so the default mode prompts, but bypass and
# auto modes prompt for nothing, and the fleet settled that every gate
# refuses the protected action behind any program
# (Danathar/atomic-image-builder#781).
#
# So in a command whose name is neither git nor the start of a gated prefix,
# each later word where git or a gated prefix starts is read as a command
# of its own, from that word to the end of the command, and so is each
# command string a later word carries: the word itself when it holds more
# than one word, the value after a long option's `=`, and every tail of a
# short-option cluster (`-qc'git diff ...'`). Such a string is unquoted the
# way bash would hand it over, `$'...'` included, and skipped when it is not
# valid shell, since a shell handed it runs nothing. Each is read by running
# this hook on it alone, inside the same budget, and the command is refused
# when that reading refuses -- so `setarch x86_64 git diff HEAD` and
# `sh -c 'git status'` stay allowed. What the program carries for the
# command it runs -- an assignment before it, an export earlier in the
# string, a redirection -- is held to the rules git and the gated prefixes
# are held to. A program that only prints or matches its words
# (`ARGUMENT_ONLY_PROGRAMS`), typed as its bare name, `/usr/bin/<name>` or
# `/bin/<name>`, is not read at all, so `echo gh pr view 1 --jq env` and
# `grep -rn 'git diff --no-index' docs` stay allowed. A command name built at
# runtime behind such a program (`setarch x86_64 $G diff ...`) is not read;
# it is one of the residuals the header names.
ARGUMENT_ONLY_PROGRAMS=(echo printf grep egrep fgrep)

# The first word of each gated command, for a cheap test before the full one:
# as a list, and as one space-delimited string to match a word against.
gated_first_words=(git)
for prefix in "${GATED_PREFIXES[@]}"; do
  gated_first_words+=("${prefix%% *}")
done
GATED_FIRST_WORDS=" ${gated_first_words[*]} "

# The characters that separate the words of a command string, besides
# whitespace: the shell's own punctuation and the quote marks.
COMMAND_STRING_SEPARATORS=';&|()<>`'"'"'"'

# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
UNLISTED_TAIL='That program is not one this hook steps over (command, env, nice, nohup, timeout and the other wrappers the name scan reads), so no allow rule covers what it runs and Claude Code prompts for it only in the default mode; bypass and auto modes prompt for nothing, so a command such a program would run -- the words from a git or allow-listed name onward (`setarch x86_64 gh pr view ...`, `strace -o log git diff ...`) or a command string it hands a shell (`sh -c '"'"'...'"'"'`, `script -qc '"'"'...'"'"'`) -- is read as though it stood alone. echo, printf and grep only print or match their words and are not read. Run the command on its own instead.'

# Whether git or a gated prefix starts at word $1 of the command string.
gated_name_at() {
  local at="$1" base="${words[$1]##*/}" prefix k
  local -a parts
  [[ "${base}" == git ]] && return 0
  [[ "${GATED_FIRST_WORDS}" == *" ${base} "* ]] || return 1
  for prefix in "${GATED_PREFIXES[@]}"; do
    read -ra parts <<<"${prefix}"
    [[ "${base}" == "${parts[0]}" ]] || continue
    for ((k = 1; k < ${#parts[@]}; k++)); do
      [[ "${kinds[at + k]:-}" == word && "${words[at + k]}" == "${parts[k]}" ]] || continue 2
    done
    return 0
  done
  return 1
}

# Whether a command string names git or a gated prefix at any of its words,
# cut at whitespace and COMMAND_STRING_SEPARATORS. Sets `text_git` when the
# name is git, whose stdin rule then applies.
#
# The shell the string is handed to removes quotes and backslashes and
# expands braces and globs before it looks a name up, so `g""it`, `g\it`,
# `g$""it`, `g{,}it`, `{git,diff}` and `/usr/bin/g?t` all run git. The string
# is read again with those quote characters taken out, once with the braces
# and commas taken out (`g{,}it` is `git`) and once with them as separators
# (`{git,diff}` is `git diff`), and a word holding a glob character is
# matched as the pattern it is. A name built from a variable is not found,
# as the header says.
text_gated_name() {
  local spelled="${1//[\"\'\\\$]/}" text
  for text in "$1" "${spelled//[\{\},]/}" "${spelled//[\{\},]/ }"; do
    text_names_gated "${text}" && return 0
  done
  return 1
}

# Whether a word cut from a command string is the name $2: as itself, or as
# a glob that matches it, an extglob pattern (`g@(i)t`) included, which
# `[[ == ]]` matches as extglob whatever the shell option says.
piece_names() {
  [[ "$1" == "$2" ]] && return 0
  # shellcheck disable=SC2053 # the word is matched as a pattern on purpose
  [[ "$1" == *[*?[]* || "$1" == *[@+!?*]'('* ]] && [[ "$2" == $1 ]]
}

# The words of a string that hold an extglob pattern, into `extglob_found`,
# each cut where bash would end it: at whitespace or an operator outside the
# pattern's parentheses, not inside them. The cut at
# COMMAND_STRING_SEPARATORS below splits `/usr/bin/g@(i)t` into `/usr/bin/g@`,
# `i` and `t`, none of which is git.
extglob_words() {
  local text="$1" k ch depth=0 word=''
  extglob_found=()
  for ((k = 0; k < ${#text}; k++)); do
    ch="${text:k:1}"
    if ((depth)); then
      word+="${ch}"
      if [[ "${ch}" == '(' ]]; then
        depth=$((depth + 1))
      elif [[ "${ch}" == ')' ]]; then
        depth=$((depth - 1))
      fi
      continue
    fi
    case "${ch}" in
    [$' \t\n;&<>`|'])
      [[ "${word}" == *[@+!?*]'('* ]] && extglob_found+=("${word}")
      word=''
      ;;
    '(')
      [[ "${word}" == *[@+!?*] ]] && depth=1
      word+="${ch}"
      ;;
    *) word+="${ch}" ;;
    esac
  done
  [[ "${word}" == *[@+!?*]'('* ]] && extglob_found+=("${word}")
  return 0
}

text_names_gated() {
  local at base prefix k first word
  local -a pieces parts
  text_git=0
  if [[ "$1" == *[@+!?*]'('* ]]; then
    extglob_words "$1"
    for word in "${extglob_found[@]+"${extglob_found[@]}"}"; do
      if piece_names "${word##*/}" git; then
        text_git=1
        return 0
      fi
      for first in "${gated_first_words[@]}"; do
        piece_names "${word##*/}" "${first}" && return 0
      done
    done
  fi
  IFS=$' \t\n' read -r -d '' -a pieces <<<"${1//["${COMMAND_STRING_SEPARATORS}"]/ }" || true
  for ((at = 0; at < ${#pieces[@]}; at++)); do
    base="${pieces[at]##*/}"
    if piece_names "${base}" git; then
      text_git=1
      return 0
    fi
    for prefix in "${GATED_PREFIXES[@]}"; do
      read -ra parts <<<"${prefix}"
      piece_names "${base}" "${parts[0]}" || continue
      for ((k = 1; k < ${#parts[@]}; k++)); do
        [[ "${pieces[at + k]:-}" == "${parts[k]}" ]] || continue 2
      done
      return 0
    done
  done
  return 1
}

# Whether a word, as typed, is one the shell turns into git or a gated
# prefix only by expanding it: a brace group (`{git,diff}` is `git diff`), a
# glob that holds a `/` (`/usr/bin/g?t` is `/usr/bin/git`), or an unquoted
# glob with no `/` ($2 is 1): `g?t` matches a file named git in the working
# directory, and the program then looks that name up on PATH and runs the
# real git, so `touch git; setarch x86_64 g?t diff ...` runs git diff. Sets
# `expansions` to each set of words the shell may make of it -- one per gated
# name the glob matches, since `*` matches git and gh alike -- so the command
# can be read from there as the shell will run it: `ls /usr/bin/g*` reads
# `git` alone, which passes, rather than a glob in command position, which is
# refused. A quoted pattern is a literal to bash, so
# `find . -name '*.sh'` is not read as the `*.sh` command.
expands_to_gated_name() {
  local spelled="${1//[\"\'\\\$]/}" first expanded
  expansions=()
  if [[ "$1" == *"{"* ]]; then
    for expanded in "${spelled//[\{\},]/}" "${spelled//[\{\},]/ }"; do
      if text_names_gated "${expanded}"; then
        expansions=("${expanded}")
        return 0
      fi
    done
  fi
  if [[ "$1" == */* && "$1" == *[*?[]* ]] || ((${2:-0})); then
    for first in "${gated_first_words[@]}"; do
      piece_names "${spelled##*/}" "${first}" && expansions+=("${first}")
    done
  fi
  ((${#expansions[@]}))
}

# The command strings an unquoted word may hand to a shell, in `texts`: the
# word itself when it holds more than one word of its own, the value after a
# long option's `=`, and every tail of a short-option cluster, since which
# letter takes a value is not modelled and trying each can only over-refuse.
#
# Each string is read a second time with its backslash-newline pairs
# removed, when it has any. The shell the string is handed to drops a
# `\<newline>` outside single quotes before it reads a word, so
# `bash -c 'gi\<newline>t diff ...'` runs git while neither `gi` nor `t` is a
# gated name; the single quotes around the string kept the pair from the
# join this hook makes of the command it was given. The second reading can
# only add a refusal.
command_string_texts() {
  local word="$1" cut k count
  texts=()
  [[ "${word}" == *["${COMMAND_STRING_SEPARATORS}"$' \t\n']* ]] && texts+=("${word}")
  if [[ "${word}" == --* ]]; then
    [[ "${word}" == *=* ]] && texts+=("${word#*=}")
  elif [[ "${word}" =~ ^-[A-Za-z0-9]+ ]]; then
    for ((cut = 2; cut <= ${#BASH_REMATCH[0]}; cut++)); do
      texts+=("${word:cut}")
    done
  fi
  count=${#texts[@]}
  for ((k = 0; k < count; k++)); do
    [[ "${texts[k]}" == *$'\\\n'* ]] && texts+=("${texts[k]//$'\\\n'/}")
  done
  return 0
}

# The command that starts at word $1, as typed, up to the end of its own
# command: a `$(...)`, a backtick or a process substitution inside it is
# carried along, and the separator that ends it is where it stops. $2 is 1
# when the command is itself inside a backtick, whose closing backtick ends
# it.
command_text_from() {
  local k depth=0 tick=0 w
  command_text=''
  for ((k = $1; k < ${#words[@]}; k++)); do
    w="${words[k]}"
    case "${kinds[k]}" in
    sep)
      # shellcheck disable=SC2016 # the literal `$(` is the separator's name
      if [[ "${w}" == '$(' ]]; then
        ((depth++))
        command_text+='('
        continue
      fi
      if [[ "${w}" == '(' && "${raw_words[k - 1]:-}" == [\<\>]'(' ]]; then
        ((depth++))
        continue
      fi
      if [[ "${w}" == '$)' || "${w}" == ')' ]] && ((depth > 0)); then
        ((depth--))
        command_text+=' )'
        continue
      fi
      if [[ "${w}" == '`' ]] && ((tick || $2 == 0)); then
        ((tick = !tick))
        command_text+=' `'
        continue
      fi
      ((depth > 0 || tick)) || break
      command_text+=" ${w}"
      ;;
    target) command_text+=" ${redirects[k]}${raw_words[k]}" ;;
    *) command_text+=" ${raw_words[k]}" ;;
    esac
  done
  command_text="${command_text# }"
}

# Whether a substitution of the command that word $1 belongs to, written at or
# after that word, may make a directory entry. Bash expands every word and
# redirection before the command runs, so `sh -c 'cd t && git diff -- x .env'
# "$(ln -s / t)"` follows the link. (One written before the word ends an
# earlier segment, which `dir_changed_at` already counts.) $2 is as for
# `command_text_from`. A here-document is expanded then too, and its body
# stands past the end of the command, so any substitution in a string that
# opens one counts.
own_substitution_makes_entry() {
  local k depth=0 tick=0 w end=0
  # shellcheck disable=SC2016 # the literal `$(` and backtick are looked for
  if [[ "${command_string}" == *'$('* || "${command_string}" == *'`'* ]]; then
    for w in "${redirects[@]}"; do
      [[ "${w}" == '<<' ]] && return 0
    done
  fi
  for ((k = $1; k < ${#words[@]}; k++)); do
    w="${words[k]}"
    if [[ "${kinds[k]}" != sep ]]; then
      end=${word_ends[k]}
      continue
    fi
    ((depth > 0 || tick)) && ((${entry_seps[k]:-0})) && return 0
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    # A plain `(` inside a substitution is counted too, since its `)` is:
    # `$( (x=1); ln -s / t )` is still open after the subshell.
    if [[ "${w}" == '$(' ]] ||
      { [[ "${w}" == '(' ]] && { ((depth > 0)) || [[ "${raw_words[k - 1]:-}" == [\<\>]'(' ]]; }; }; then
      ((depth++))
    elif [[ "${w}" == '$)' || "${w}" == ')' ]] && ((depth > 0)); then
      ((depth--))
    elif [[ "${w}" == '`' ]] && ((tick || $2 == 0)); then
      ((tick = !tick))
    elif ((depth == 0 && !tick)); then
      break
    fi
  done
  ((end > body_changed_at))
}

# Run this hook on one command alone, inside the budget this run is already
# under, and refuse when that run does. Any exit but 0 is a refusal: the
# hook fails closed on a reading it could not finish. A command that may change
# directory is read behind the directory state it starts under, as a quoted
# substitution's body is: `ln -s / t; sh -c 'cd t && git diff -- x .env'`
# follows the link. Only earlier commands and the command's own substitutions
# count here, so `sh -c 'cd tests && git log -1'` on its own is allowed.
read_alone() {
  local inner="$1" armed='' reason status in_tick=0
  if may_change_directory "${inner}"; then
    ((${#seg_stack[@]})) && [[ "${seg_stack[-1]}" == 'b '* ]] && in_tick=1
    if ((dir_changed_at >= 0 && idx > dir_changed_at)) ||
      own_substitution_makes_entry "${idx}" "${in_tick}"; then
      armed=':; '
    elif [[ "${command_string}" == *CDPATH* ]]; then
      armed='CDPATH=; '
    fi
  fi
  reason="$(gate_alone "${armed}${inner}")"
  status=$?
  ((status == 0)) && return 0
  reason="${reason#blocked: }"
  refuse "blocked: ${seg_program} runs \`${inner}\` as a command of its own, and that command is refused here on its own: ${reason:-this hook could not finish reading it.} ${UNLISTED_TAIL}"
}

refuse_behind() {
  refuse "blocked: ${seg_program} runs a command this hook covers as a command of its own, so what is written on ${seg_program} for it is held to the same rules: ${1#blocked: } ${UNLISTED_TAIL}"
}

# Whether word $1, quotes removed, is `*` or `**`, alone or under a folder.
is_catch_all() {
  local typed="${1//[\'\"]/}"
  typed="${typed##*/}"
  [[ "${typed}" == '*' || "${typed}" == '**' ]]
}

# Whether command string $1 names a gated command only through catch-all globs
# (`rm -f ./out/*`). One in command position is kept.
catch_all_re='^(.*[^;&|()[:space:]][ \t]+)([^ \t;&|()]*/)?\*\*?([ \t;&|()].*)?$'
only_catch_all() {
  local rest="$1"
  while [[ "${rest}" =~ ${catch_all_re} ]]; do
    rest="${BASH_REMATCH[1]}${BASH_REMATCH[3]}"
  done
  ! text_gated_name "${rest}"
}

# A quoted substitution's body is read alone, where a function of this string
# is an unknown program: `x="$(GIT_EXTERNAL_DIFF=./x f)"`. A body that calls one
# is read again behind a definition of each that runs git.
if ((${#fn_names[@]} && ${#subst_bodies[@]})) && text_gated_name "${command_string}"; then
  stubs=''
  for fn_name in "${fn_names[@]}"; do
    stubs+="${fn_name}() { git log -1; }"$'\n'
  done
  for body in "${subst_bodies[@]}"; do
    spaced=" ${body//[$';&|(){}<>\n\t\"\'`']/ } "
    for fn_name in "${fn_names[@]}"; do
      [[ "${spaced}" == *" ${fn_name} "* ]] || continue
      # A body that already defines them is one of these readings.
      [[ "${body}" == "${stubs}"* ]] && break
      reason="$(gate_alone "${stubs}${body}")" ||
        refuse "${reason:-blocked: reading a substitution that calls a function failed}"
      break
    done
  done
fi

# What is written on the program for the command it runs, decided when the
# command ends, because a redirection can follow the word it applies to.
finish_segment() {
  ((seg_hit)) || return 0
  ((seg_launcher_idx >= 0 && seg_launcher_idx <= seg_hit_idx)) && refuse "${LAUNCHER_MSG}"
  ((seg_assign)) && refuse_behind "${GATED_ENV_MSG}"
  # A trap's action runs later, with whatever has been set by then: `trap 'git
  # diff HEAD' EXIT; export GIT_EXTERNAL_DIFF=./x` runs ./x as the shell ends.
  [[ "${seg_program}" == trap ]] && seg_hit_idx=${#words[@]}
  [[ "${seg_program}" == trap ]] && ((left_at >= 0 && seg_dir_hit_idx >= 0)) && refuse_behind "${DIRECTORY_CHANGE_MSG}"
  ((left_at >= 0 && seg_dir_hit_idx > left_reach)) && refuse_behind "${DIRECTORY_CHANGE_MSG}"
  ((export_idx >= 0 && seg_hit_idx > export_reach)) && refuse_behind "${EXPORT_ENV_MSG}"
  ((inherited_idx >= 0 && seg_hit_idx > inherited_reach)) && refuse_behind "${INHERITED_ENV_MSG}"
  if ((seg_writes)); then
    ((seg_git)) && refuse_behind "${REDIRECT_MSG}"
    refuse_behind "${GATED_REDIRECT_MSG}"
  fi
  ((seg_git && seg_reads)) && refuse_behind "${STDIN_MSG}"
  return 0
}

reset_segment() {
  seg_named=0   # the command's name has been seen
  seg_reading=0 # the name is a program whose later words are read
  seg_assign=0  # an assignment stands before the name
  seg_hit=0     # a gated command runs behind it
  seg_hit_idx=-1
  # The first hit that is more than a catch-all `*` or `folder/*`. Such a glob
  # matches every gated name, so `cd /tmp && ls *` is no reason to refuse the cd.
  seg_dir_hit_idx=-1
  seg_git=0    # and that command is git
  seg_writes=0 # a redirection of this command opens a path for writing
  seg_reads=0  # or puts a file on stdin
  seg_launcher_idx=-1 # the first word naming a launcher (below), behind any wrapper
  seg_program=''
}

# A shell started with allexport on: `bash -a`, `sh -ac`, `bash -o allexport`.
allexport_shell_re='(^|[ /])r?(ba|da|k|z)?sh (.* )?(-[A-Za-z]*a[A-Za-z]*|allexport) '
seg_stack=() # the outer command's state while a nested one is read
reset_segment
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  word="${words[idx]}"
  case "${kinds[idx]}" in
  sep)
    top=''
    ((${#seg_stack[@]})) && top="${seg_stack[-1]%% *}"
    opens=''
    # shellcheck disable=SC2016 # the literal `$(` is the separator's name
    if [[ "${word}" == '$(' ]]; then
      opens=s
    elif ((idx > 0)) && [[ "${word}" == '(' && "${raw_words[idx - 1]}" == [\<\>]'(' ]]; then
      opens=p
    elif [[ "${word}" == '`' && "${top}" != b ]]; then
      opens=b
    fi
    if [[ -n "${opens}" ]]; then
      seg_stack+=("${opens} ${seg_named} ${seg_reading} ${seg_assign} ${seg_hit} ${seg_hit_idx} ${seg_git} ${seg_writes} ${seg_reads} ${seg_launcher_idx} ${seg_dir_hit_idx} ${seg_program}")
      reset_segment
      continue
    fi
    finish_segment
    if [[ (-n "${top}") && ("${word}" == '$)' && "${top}" == s || "${word}" == ')' && "${top}" == p || "${word}" == '`' && "${top}" == b) ]]; then
      read -r _ seg_named seg_reading seg_assign seg_hit seg_hit_idx seg_git seg_writes seg_reads seg_launcher_idx seg_dir_hit_idx seg_program <<<"${seg_stack[-1]}"
      unset 'seg_stack[-1]'
      continue
    fi
    reset_segment
    continue
    ;;
  target)
    redirection_writes_a_path "${redirects[idx]}" "${word}" && seg_writes=1
    redirection_reads_a_path "${redirects[idx]}" "${word}" && seg_reads=1
    continue
    ;;
  *) ;;
  esac
  # systemd-run, bwrap, nsenter or flatpak-spawn as any word of the command,
  # quotes and backslashes removed: behind a wrapper that takes an argument of
  # its own (`timeout 5`, `strace -o log`) or one is_wrapper does not list
  # (`setsid`), it is not the program, and the git it starts still runs in the
  # folder or environment the launcher picks. Each is refused whatever options
  # it is given.
  if ((seg_launcher_idx < 0)); then
    typed="${raw_words[idx]//[\'\"\\]/}"
    case "${typed##*/}" in
    systemd-run | bwrap | nsenter | flatpak-spawn) seg_launcher_idx=${idx} ;;
    *) ;;
    esac
  fi
  if ((!seg_named)); then
    if ((${command_names[idx]:-0} == 0)); then
      ((${name_assignments[idx]:-0})) && seg_assign=1
      continue
    fi
    seg_named=1
    seg_program="${raw_words[idx]}"
    seg_reading=1
    gated_name_at "${idx}" && seg_reading=0
    typed="${raw_words[idx]//[\'\"]/}"
    for program in "${ARGUMENT_ONLY_PROGRAMS[@]}"; do
      case "${typed}" in
      "${program}" | "/usr/bin/${program}" | "/bin/${program}") seg_reading=0 ;;
      *) ;;
      esac
    done
    continue
  fi
  ((seg_reading)) || continue
  expansions=()
  if gated_name_at "${idx}" || expands_to_gated_name "${raw_words[idx]}" "${globs[idx]:-0}"; then
    seg_hit=1
    ((seg_hit_idx < 0)) && seg_hit_idx=${idx}
    is_catch_all "${raw_words[idx]}" ||
      ((seg_dir_hit_idx >= 0)) || seg_dir_hit_idx=${idx}
    [[ "${word##*/}" == git ]] && seg_git=1
    for expanded in "${expansions[@]+"${expansions[@]}"}"; do
      [[ "${expanded%% *}" == git ]] && seg_git=1
    done
    in_tick=0
    ((${#seg_stack[@]})) && [[ "${seg_stack[-1]}" == 'b '* ]] && in_tick=1
    command_text_from "${idx}" "${in_tick}"
    if ((${#expansions[@]})); then
      for expanded in "${expansions[@]}"; do
        read_alone "${expanded}${command_text#"${raw_words[idx]}"}"
      done
    else
      read_alone "${command_text}"
    fi
  fi
  # A wrapper behind the program is read from its own name, so its options
  # are read too: `prlimit --nofile=64 env -C /tmp git diff -- x .env` starts
  # git in /tmp, which reading only from the `git` word on never sees. Read
  # alone, the wrapper is refused only when what it runs is.
  if is_wrapper "${word##*/}"; then
    in_tick=0
    ((${#seg_stack[@]})) && [[ "${seg_stack[-1]}" == 'b '* ]] && in_tick=1
    command_text_from "${idx}" "${in_tick}"
    read_alone "${command_text}"
  fi
  # A command string, looked for only in a word that names a gated command
  # somewhere in it, or that carries an ANSI-C quote that could spell one.
  candidate=0
  # The word as typed with the quote characters the shell removes taken out
  # (`g$""it` is `git`), and any glob, which may match a gated name it does
  # not spell (`/usr/bin/g?t`).
  # A backslash-newline pair is dropped first, as the shell a command string
  # is handed to drops it (`'gi\<newline>t'` is `git` there).
  joined="${raw_words[idx]//$'\\\n'/}"
  spelled="${joined//[\"\'\\\$\{\},]/}"
  for first in "${gated_first_words[@]}"; do
    [[ "${word}" == *"${first}"* || "${spelled}" == *"${first}"* ]] && candidate=1
  done
  [[ "${raw_words[idx]}" == *"\$'"* || "${raw_words[idx]}" == *[*?[]* ]] && candidate=1
  [[ "${joined}" == *[@+!?*]'('* ]] && candidate=1
  ((candidate)) || continue
  unquote_word "${raw_words[idx]}"
  command_string_texts "${unquoted}"
  for text in "${texts[@]+"${texts[@]}"}"; do
    [[ -n "${text}" ]] || continue
    text_gated_name "${text}" || continue
    "${BASH:-bash}" -O extglob -n -c "${text}" 2>/dev/null || continue
    seg_hit=1
    ((seg_hit_idx < 0)) && seg_hit_idx=${idx}
    ((text_git)) && seg_git=1
    only_catch_all "${text}" ||
      ((seg_dir_hit_idx >= 0)) || seg_dir_hit_idx=${idx}
    # `bash -a -c TEXT` runs TEXT as `set -a; TEXT` does.
    typed=''
    for ((k = idx - 1; k >= 0; k--)); do
      [[ "${kinds[k]}" == sep ]] && break
      typed="${words[k]} ${typed}"
    done
    [[ "${typed}" =~ ${allexport_shell_re} ]] && text="set -a; ${text}"
    read_alone "${text}"
  done
done
finish_segment

# Text a shell reads as commands. `echo 'git log --output=x' | bash`, `printf
# '...' | sh`, `bash <<<'...'`, `source /dev/stdin <<<'...'` and `bash <(echo
# '...')` run git from text that echo, printf or a here-string supplies, and
# the pass above reads neither those words nor a here-string. (A here-document's
# body is read as commands already.) So when any command of the string starts a
# shell that takes its commands from input, the text of every echo, printf and
# here-string in the string is read as a command of its own. Which of them
# feeds which shell is not followed, since `cat`, `tee` or a group can stand
# between them; the text is refused only when it is refused typed out. A shell
# given a script file (`echo '...' | bash check.sh`) runs that file, so text
# handed to it is left alone. Not read: text from a file or from any other
# program.
takes_input=0   # some shell of the string reads commands from input
input_assigned=0 # and an assignment stands before it
sources_input=0 # `source` does, so the text runs in this shell
is_input_path() {
  case "$1" in
  /dev/stdin | /dev/fd/* | /proc/self/fd/* | '<(') return 0 ;;
  *) return 1 ;;
  esac
}
# A `-c` text that itself starts a shell, sources or evals can hand that the
# input: `bash -c bash`, `bash -c 'cat | sh'`.
input_reader_re='(^|[^A-Za-z0-9_.-])(sh|bash|rbash|dash|ash|ksh|zsh|source|eval|\.)($|[^A-Za-z0-9_.-])'
input_moved=0     # a program starts such a shell in another folder
input_allexport=0 # such a shell exports every assignment (`bash -a`)
c_sourcing=()     # each `-c` text that runs its input in its own shell
# shellcheck disable=SC2016 # the literal `$` is looked for
c_sources_re='(^|[^A-Za-z0-9_.-])((source|\.)[[:space:]]+[^;&|]*(/dev/stdin|/dev/fd/|/proc/self/fd/|<\()|eval[[:space:]][^;&|]*[$`])'
note_input_shell() {
  takes_input=1
  shell_took=1
  ((shell_moved)) && input_moved=1
  ((shell_assigned)) && input_assigned=1
  shell_state=''
}
reset_shell() {
  shell_state=''     # shell, value (of a shell's option), source or eval, once its name is read
  shell_assigned=0   # an assignment stands in this command
  shell_xargs=0      # xargs does, so the shell's words come from input
  shell_first=''     # this command's first word
  shell_took=0       # it takes commands from input
  shell_moved=0      # `env -C`, `unshare -w` or a launcher stands in front of it
  shell_unshare=0    # unshare does
  shell_line=''      # its words
}
reset_shell
for ((idx = 0; idx <= ${#words[@]}; idx++)); do
  if ((idx == ${#words[@]})) || [[ "${kinds[idx]}" == sep ]]; then
    # A shell with no script to run reads its commands from standard input.
    [[ "${shell_state}" == shell ]] && note_input_shell
    ((shell_took)) && [[ "${shell_line}" =~ ${allexport_shell_re} ]] && input_allexport=1
    reset_shell
    continue
  fi
  [[ "${kinds[idx]}" == target ]] && continue
  word="${words[idx]}"
  shell_line+="${word} "
  case "${shell_state}" in
  shell)
    case "${word}" in
    --rcfile | --init-file) shell_state=value ;;
    --*) ;;
    -*s*) note_input_shell ;;
    [-+]*[oO])
      [[ "${word}" == -*c* ]] && shell_command=1
      shell_state=value
      ;;
    -*c*) shell_command=1 ;;
    [-+]*) ;;
    *)
      if is_input_path "${word}" || { ((shell_command)) && [[ "${word}" =~ ${input_reader_re} ]]; }; then
        ((shell_command)) && [[ "${word}" =~ ${c_sources_re} ]] && c_sourcing+=("${word}")
        note_input_shell
      else
        shell_state=''
      fi
      ;;
    esac
    ;;
  value) shell_state=shell ;;
  source)
    if is_input_path "${word}"; then
      sources_input=1
      note_input_shell
    elif [[ "${word}" != -- ]]; then
      shell_state=''
    fi
    ;;
  eval)
    # Text eval takes from a variable or a substitution: `while read -r l; do
    # eval "$l"; done <<<'...'`. Git after such an eval is refused above.
    [[ "${raw_words[idx]}" == *[\$\`]* ]] && note_input_shell
    ;;
  *)
    if ((${name_assignments[idx]:-0})); then
      shell_assigned=1
      continue
    fi
    # The folder change these make is not on the shell's own words.
    ((${chdir_words[idx]:-0})) && shell_moved=1
    case "${word##*/}" in
    unshare) shell_unshare=1 ;;
    systemd-run | bwrap | nsenter | flatpak-spawn | -execdir | -okdir) shell_moved=1 ;;
    *) ;;
    esac
    if ((shell_unshare)) &&
      [[ "${word}" =~ ^-[A-Za-z]*[wR] || "${word}" =~ ^--(w|r) ]]; then
      shell_moved=1
    fi
    [[ -n "${shell_first}" ]] || shell_first="${word##*/}"
    [[ " ${ARGUMENT_ONLY_PROGRAMS[*]} " == *" ${shell_first} "* ]] && continue
    case "${word##*/}" in
    sh | bash | rbash | dash | ash | ksh | zsh)
      shell_state=shell
      shell_command=0 # 1 once it has -c, so its first operand is the text it runs
      ((shell_xargs)) && note_input_shell
      ;;
    xargs) shell_xargs=1 ;;
    source | . | eval)
      if ((${command_names[idx]:-0})); then
        shell_state=source
        [[ "${word}" == eval ]] && shell_state=eval
      fi
      ;;
    *) ;;
    esac
    ;;
  esac
done

# What printf prints for the format $1 and the arguments after it, in
# `rendered`: escapes decoded and each conversion replaced by its argument, the
# format used again while arguments are left. The argument of `%b` has its
# escapes decoded too. A width or precision is dropped.
render_printf() {
  local format rest used
  local conversion_re='^([^%]*)%(%|[^%A-Za-z]*[hjlLtz]*[A-Za-z])(.*)$'
  local argument
  printf -v format '%b' "$1"
  shift
  rendered=''
  while :; do
    rest="${format}"
    used=0
    while [[ "${rest}" =~ ${conversion_re} ]]; do
      rendered+="${BASH_REMATCH[1]}"
      rest="${BASH_REMATCH[3]}"
      if [[ "${BASH_REMATCH[2]}" == % ]]; then
        rendered+=%
      else
        argument="${1-}"
        [[ "${BASH_REMATCH[2]}" == *b ]] && printf -v argument '%b' "${argument}"
        rendered+="${argument}"
        (($#)) && shift
        used=1
      fi
    done
    rendered+="${rest}"
    ((used && $#)) || return 0
  done
}

# Keeps text $1, supplied at entry `idx`, to be read once every supplied text
# is known, and notes a setting in it.
fed_texts=()
fed_entries=()
fed_programs=()
fed_exports=0   # some supplied text exports
fed_inherited=0 # some supplied text assigns HOME, XDG_CONFIG_HOME or PATH
# The same texts in order, as one shell reads them: $2 is what the program
# writes after its text, a newline for echo and nothing for printf.
fed_joined=''
# And as a shell reads them when each echo decodes its escapes (`echo -e`).
fed_decoded=''
note_fed_text() {
  fed_texts+=("$1")
  fed_entries+=("${idx}")
  fed_programs+=("${seg_program}")
  [[ "$1" =~ ${text_exports_re} ]] && fed_exports=1
  [[ "$1" =~ ${text_inherited_re} ]] && fed_inherited=1
  return 0
}

# Refuses text $1, supplied at entry `idx`, when it is refused as a command.
# UNLISTED_TAIL ends the message `read_alone` gives, so it is set for this case.
read_fed_text() {
  # shellcheck disable=SC2016 # the backticks quote command spellings for the reader
  local fed="$1" UNLISTED_TAIL='A shell in this string (`bash`, `source /dev/stdin`, `eval "$line"`) takes its commands from input, so the text echo, printf or a here-string supplies is read as the command it becomes. Run the command on its own instead, or give the shell a script file.'
  # Text that `source` runs sets variables for the commands after it.
  setting_reach "${idx}"
  if ((sources_input && gate_idx > reach)); then
    # So does a cd in it move them.
    if may_change_directory "${fed}" &&
      [[ "$(gate_alone "${fed}" || printf 'gate-dir-left')" == *gate-dir-left* ]]; then
      refuse "${DIRECTORY_CHANGE_MSG}"
    fi
    [[ "${fed}" =~ ${text_exports_re} ]] && refuse "${EXPORT_ENV_MSG}"
    [[ "${fed}" =~ ${text_inherited_re} ]] && refuse "${INHERITED_ENV_MSG}"
  fi
  # `bash -c 'source /dev/stdin; git diff'` runs the text ahead of its own git,
  # so the two are read as one command.
  for text in "${c_sourcing[@]+"${c_sourcing[@]}"}"; do
    text_gated_name "${text}" || continue
    ((input_allexport)) && text="set -a"$'\n'"${text}"
    read_alone "${fed}"$'\n'"${text}"
  done
  text_gated_name "${fed}" || return 0
  ((input_moved)) && refuse "${DIRECTORY_CHANGE_MSG}"
  # The shell that reads it may stand in the folder the string changed to.
  # Which shell that is is not followed, so where the cd is written is not
  # weighed.
  ((left_at >= 0)) && refuse "${DIRECTORY_CHANGE_MSG}"
  # One shell can read several of these texts, so a setting in any of them
  # counts for each: `{ echo 'export NAME=value'; echo 'git diff'; } | bash`.
  if ((fed_inherited)) || ((inherited_idx >= 0 && idx > inherited_reach)); then
    fed="HOME=."$'\n'"${fed}"
  fi
  if ((input_assigned || fed_exports)) || ((export_idx >= 0 && idx > export_reach)); then
    fed="export GATE_ARMED=1"$'\n'"${fed}"
  fi
  ((input_allexport)) && fed="set -a"$'\n'"${fed}"
  read_alone "${fed}"
}

if ((takes_input)); then
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    seg_program="${raw_words[idx]}"
    if [[ "${kinds[idx]}" == target && "${redirects[idx]}" == *'<<<' ]]; then
      unquote_word "${raw_words[idx]}"
      seg_program='a shell reading a here-string'
      note_fed_text "${unquoted}"
      fed_joined+="${unquoted}"$'\n'
      fed_decoded+="${unquoted}"$'\n'
      continue
    fi
    # `X=1 bash <<'EOF'`: the body's commands run under the assignment.
    ((input_assigned && ${body_flags[idx]:-0} && ${gated_words[idx]:-0})) && refuse "${GATED_ENV_MSG}"
    [[ "${kinds[idx]}" == word ]] && ((${command_names[idx]:-0})) || continue
    fed_name="${words[idx]##*/}"
    [[ "${fed_name}" == echo || "${fed_name}" == printf ]] || continue
    fed_words=()
    for ((k = idx + 1; k < ${#words[@]}; k++)); do
      [[ "${kinds[k]}" == sep ]] && break
      [[ "${kinds[k]}" == word ]] || continue
      unquote_word "${raw_words[k]}"
      fed_words+=("${unquoted}")
    done
    if [[ "${fed_name}" == printf ]]; then
      [[ "${fed_words[0]-}" == -v ]] && fed_words=("${fed_words[@]:2}")
      [[ "${fed_words[0]-}" == -- ]] && fed_words=("${fed_words[@]:1}")
      ((${#fed_words[@]})) || continue
      render_printf "${fed_words[@]}"
      note_fed_text "${rendered}"
      fed_joined+="${rendered}"
      fed_decoded+="${rendered}"
      continue
    fi
    fed_end=$'\n'
    while [[ "${fed_words[0]-}" =~ ^-[neE]+$ ]]; do
      [[ "${fed_words[0]}" == *n* ]] && fed_end=''
      fed_words=("${fed_words[@]:1}")
    done
    rendered="${fed_words[*]-}"
    note_fed_text "${rendered}"
    fed_joined+="${rendered}${fed_end}"
    # `echo -e`, and dash's plain echo, decode escapes.
    if [[ "${rendered}" == *\\* ]]; then
      # `\c` ends the output there, newline included.
      [[ "${rendered}" == *'\c'* ]] && fed_end=''
      printf -v rendered '%b' "${rendered}"
      note_fed_text "${rendered}"
    fi
    fed_decoded+="${rendered}${fed_end}"
  done
  # A here-document's body reaches the same shell as the text beside it, and
  # was read without the settings that text makes, or the folder it changes to.
  fed_leaves=0
  for text in "${fed_texts[@]+"${fed_texts[@]}"}" "${fed_joined}" "${fed_decoded}"; do
    may_change_directory "${text}" || continue
    [[ "$(gate_alone "${text}" || printf 'gate-dir-left')" == *gate-dir-left* ]] && fed_leaves=1
  done
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    ((${body_flags[idx]:-0} && ${gated_words[idx]:-0})) || continue
    ((fed_exports)) && refuse "${EXPORT_ENV_MSG}"
    ((body_special)) && refuse "${EXPORT_ENV_MSG}"
    ((fed_inherited)) && refuse "${INHERITED_ENV_MSG}"
    ((fed_leaves || input_moved)) && refuse "${DIRECTORY_CHANGE_MSG}"
  done
  # A quoted substitution in a body is one quoted word to the split, and the
  # walk that collects them skips a quoted here-document. Walk each such word
  # here: `bash <<'E'` with `export NAME=value` and `x="$(git diff)"`.
  for ((idx = 0; idx < ${#words[@]}; idx++)); do
    ((${body_flags[idx]:-0})) || continue
    [[ "${raw_words[idx]}" == *'$('* || "${raw_words[idx]}" == *'`'* ]] || continue
    subst_bodies=() st_text="${raw_words[idx]}" st_pos=0 st_level=0 st_origin=-1
    st_normal || true
    for body in "${subst_bodies[@]+"${subst_bodies[@]}"}"; do
      [[ "${body}" == *[![:space:]]* ]] || continue
      read_alone "${body}"
      ((fed_exports || body_special || export_idx >= 0)) &&
        read_body_armed 'export GATE_ARMED=1' "${body}" "${EXPORT_ENV_MSG}"
      ((fed_inherited || inherited_idx >= 0)) &&
        read_body_armed 'HOME=.' "${body}" "${INHERITED_ENV_MSG}"
    done
  done
  # `bash -a <<'EOF'`: every assignment of the body is exported.
  if ((input_allexport)); then
    body_assigns=0 body_gated=0
    for ((idx = 0; idx < ${#words[@]}; idx++)); do
      ((${body_flags[idx]:-0})) || continue
      ((${name_assignments[idx]:-0})) && body_assigns=1
      ((${gated_words[idx]:-0})) && body_gated=1
    done
    ((body_assigns && body_gated)) && refuse "${EXPORT_ENV_MSG}"
  fi
  for ((n = 0; n < ${#fed_texts[@]}; n++)); do
    idx=${fed_entries[n]}
    seg_program="${fed_programs[n]}"
    read_fed_text "${fed_texts[n]}"
  done
  # A cd in one text moves git in the next, and one command can be split
  # across two: `{ printf 'git log '; echo '--output=x'; } | bash`.
  if ((${#fed_texts[@]} > 1)); then
    seg_program='a shell reading several texts'
    read_fed_text "${fed_joined}"
    [[ "${fed_decoded}" == "${fed_joined}" ]] || read_fed_text "${fed_decoded}"
  fi
fi

# The text `open_heredocs` read as plain text, read again with its quotes as
# a command of its own, and refused with that reading's reason when it is
# refused. Text with no quote mark reads the same both ways. Each reading is
# shorter than the string it came from, so the readings end, and they run
# inside the same time budget as the rest.
for text in "${heredoc_rereads[@]+"${heredoc_rereads[@]}"}"; do
  [[ "${text}" == *[\'\"]* ]] || continue
  reason="$(gate_alone "${text}")" ||
    refuse "${reason:-blocked: reading the text after a here-document as a command of its own failed}"
done

# The text `eval` runs, read in the place of the `eval`. `eval` joins its words
# and runs them as shell text in this shell, so the commands in that text are
# the commands of the string, and a function it defines is a function of the
# string: `eval 'git diff HEAD' >.env` is `git diff HEAD >.env`, and `eval 'f()
# { git diff HEAD; }'; f >.env` is `f() { git diff HEAD; }; f >.env`. The
# scans above see one quoted word, so neither redirection reached git or the
# function. Each `eval` whose words name git or an allow-listed prefix is
# replaced, in a copy of the string, by its words with their quotes removed --
# held in a brace group when the `eval` carries a redirection of its own, so
# the redirection is written after a group holding the command, which is the
# case read above -- and the copy is read by running this hook on it alone.
# So is one whose text holds an export-family word, since the name it exports
# can be set outside it: `NAME=value; eval 'export NAME'; git diff`.
# An `eval` whose words name none of these is left as it stands, so `eval echo hi
# >out; git diff HEAD` is the echo's own redirection. The copy holds one
# `eval` fewer for each one replaced, so the readings end.
#
# shellcheck disable=SC2016 # the backticks quote command spellings for the reader
EVAL_TEXT_MSG_HEAD='blocked: eval runs its words as shell text in this shell, and that text holds an export, git or an allow-listed command, so an export of a name set outside the eval, or a redirection written on the eval (`eval '"'"'git diff HEAD'"'"' >cosign.pub`) or on a function the text defines (`eval '"'"'f() { git diff HEAD; }'"'"'; f >cosign.pub`) reaches that command exactly as it does without the eval. The string is read again with the eval removed and its text in its place, and that reading is refused:'
eval_export_re='(^|[^A-Za-z0-9_])(export|declare|typeset|readonly|local)([^A-Za-z0-9_]|$)'
eval_edit_starts=()
eval_edit_ends=()
eval_edit_texts=()
for ((idx = 0; idx < ${#words[@]}; idx++)); do
  [[ "${kinds[idx]}" == word && "${words[idx]}" == eval ]] || continue
  ((${command_names[idx]:-0})) || continue
  ((${body_flags[idx]:-0})) && continue
  eval_args=()
  eval_trail=''
  eval_has_target=0
  eval_last=-1
  for ((k = idx + 1; k < ${#words[@]}; k++)); do
    [[ "${kinds[k]}" == sep ]] && break
    if [[ "${kinds[k]}" == target ]]; then
      eval_has_target=1
      continue
    fi
    [[ "${words[k]}" == -- && ${#eval_args[@]} -eq 0 ]] && continue
    eval_args+=("${k}")
    eval_last=${k}
  done
  ((eval_last >= 0)) || continue
  eval_joined=()
  for k in "${eval_args[@]}"; do
    eval_joined+=("${words[k]}")
  done
  words_name_gated "${eval_joined[@]}" || [[ "${eval_joined[*]}" =~ ${eval_export_re} ]] || continue
  eval_text=''
  for ((k = idx + 1; k <= eval_last; k++)); do
    if [[ "${kinds[k]}" == target ]]; then
      eval_trail+=" ${redirects[k]}${raw_words[k]}"
    elif [[ " ${eval_args[*]} " == *" ${k} "* ]]; then
      unquote_word "${raw_words[k]}"
      eval_text+="${unquoted} "
    fi
  done
  # A word that had a backslash-newline removed sits at an offset that no
  # longer matches the string (`e\<newline>val '"'"'f() { git diff HEAD; }'"'"'`), so the
  # eval cannot be replaced in place. Its text still runs, so refuse.
  if [[ "${command_string:offsets[idx]:4}" != eval ||
    "${command_string:offsets[eval_last]:${#raw_words[eval_last]}}" != "${raw_words[eval_last]}" ]]; then
    refuse 'blocked: eval runs its words as shell text, and that text holds an export, git or an allow-listed command, but this hook could not locate the eval and its text in the string (a backslash-newline inside a word moves them), so a redirection on the eval or on a function it defines cannot be ruled out. Write the eval and its text on one line, or run the command without eval.'
  fi
  if ((eval_has_target)); then
    eval_text="{ ${eval_text}"$'\n'"}${eval_trail}"
  fi
  eval_edit_starts+=("${offsets[idx]}")
  eval_edit_ends+=($((offsets[eval_last] + ${#raw_words[eval_last]})))
  eval_edit_texts+=("${eval_text}")
done
if ((${#eval_edit_starts[@]})); then
  eval_inline="${command_string}"
  for ((k = ${#eval_edit_starts[@]} - 1; k >= 0; k--)); do
    eval_inline="${eval_inline:0:eval_edit_starts[k]}${eval_edit_texts[k]}${eval_inline:eval_edit_ends[k]}"
  done
  reason="$(gate_alone "${eval_inline}")" ||
    {
      reason="${reason#blocked: }"
      refuse "${EVAL_TEXT_MSG_HEAD} \`${eval_inline}\`: ${reason:-this hook could not finish reading it.}"
    }
fi

# Asked for by `gate_alone`, whose caller reads the substitution as one word.
[[ "${2-}" == --report-dir-change ]] && ((dir_changed)) && printf 'gate-dir-changed\n' >&2
[[ "${2-}" == --report-dir-change && -n "${left}" ]] && printf 'gate-dir-left\n' >&2

exit 0
