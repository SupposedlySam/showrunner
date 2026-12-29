# showrunner

**A multi-agent orchestrator for Claude Code — the one who runs the whole crawl.**

If [`game_loop`](https://github.com/SupposedlySam/game_loop) keeps a single Crawler alive, honest,
and safe through one unattended session, `showrunner` runs the *show*: it decomposes the quest,
sends a party of Crawlers into separate rooms in parallel, enforces the party-wide rules that no
single Crawler can see, and keeps the campaign coherent across sessions.

> Status: **implemented and self-hosting.** The orchestration loop is real code
> ([`lib/showrunner/`](lib/showrunner/)), it installs in one line with no packages, and it runs
> against its own issue list — see [Dogfooding](#dogfooding-showrunner-on-its-own-issues).
> `python3 test/run.py` → **no setup beyond Python 3 and git.** It prints its own count.

## Requirements

- **Python 3.7+** (standard library only — nothing to install)
- **git**
- **[Claude Code](https://claude.com/claude-code)** for the Crawlers themselves

`br` and `tmux` are **optional**. Everything showrunner guarantees works without them.

## Install

```bash
git clone https://github.com/SupposedlySam/showrunner.git
cd showrunner
./install.sh /path/to/your/project
```

Then, in your project:

```bash
$EDITOR .showrunner/config.json      # resources, lanes, inject, checks
./.showrunner/bin/showrunner doctor  # refuses configs that would degrade silently
./.showrunner/bin/showrunner baseline
```

`showrunner` is the project-local binary `./.showrunner/bin/showrunner` — not a global command.

### Getting started (for an agent)

Follow this verbatim. For the interactive path, which asks only what it cannot detect, use the
`sr-install` skill instead.

```bash
git clone --branch stable https://github.com/SupposedlySam/showrunner.git <clone>
<clone>/install.sh <repo>              # SHARED: payload and gates committed for the team
#   <clone>/install.sh --local <repo>  # or: for you only, nothing reaches git
#   <clone>/install.sh --central <repo> && <clone>/bin/showrunner self --pin stable \
#       --dest ~/.claude/showrunner-central      # or: one machine-wide copy of the code
cd <repo>
./.showrunner/bin/showrunner --version
./.showrunner/bin/showrunner doctor
./.showrunner/bin/showrunner baseline
```

What each must say:

- **`--version`** names a commit: `copied from <sha12> (clean) · https://github.com/SupposedlySam/showrunner.git`
  for a copy, `pinned <sha12> (stable)` for central. `dirty` means the copied code is not that
  commit. `no commit names this code` means the install recorded nothing (see
  [Which code am I running?](llms.txt)); re-install from the clone.
- **`doctor`** exits 0 with no `ERROR` line. Each `ERROR` names its fix. A copy warns that whether
  it is *behind* cannot be told locally; that is expected, and the upgrade check below answers it.
- **`baseline`** refuses (exit 2) until `checks` in `.showrunner/config.json` names the project's
  real test command, because a placeholder check measures nothing. Set it, then run `baseline` on a
  known-good tree.

**The release ref.** The tag `stable` on the public repo marks the newest release and moves with
each one; `stable-<sha8>` marks each release immutably. No account is needed to ask for it:

```bash
git ls-remote --tags https://github.com/SupposedlySam/showrunner refs/tags/stable
```

`./.showrunner/bin/showrunner --version --json` prints one object that a program can compare
against that sha:

```json
{"dirty": false, "provenance": "copy", "refs": {"branch": null, "tags": ["stable", "stable-0123abcd"]},
 "sha": "<40-hex>", "source": "https://github.com/SupposedlySam/showrunner.git", "version": "0.1.0"}
```

`provenance` is `pinned`, `checkout`, `copy`, `declared` or `unknown`; `sha` is null only for
`unknown`; `dirty` is null when nothing looked; `refs` is null when nothing recorded them. It exits
0 whenever it can answer, `unknown` included.

`./.showrunner/bin/showrunner guide` lists every verb with what it is for, when to use it and one
example; `guide <verb>` adds its flags, and `guide --json` prints the same as one object,
`{"schema": 1, "version": <sha or null>, "index": true, "verbs": [{"verb", "purpose", "when",
"example", "hook", "roles", "flags": [{"flag", "help", "default"}]}]}`. `purpose` and `flags` are
read from the parser, so they match `--help`. `guide --index [--role worker|lead]` is one line per
verb a person runs, with hook-only verbs left out. It reads no config and writes nothing. See
[Which verb fits?](llms.txt).

### Upgrading

```bash
# a clone-based install (shared, --local): the mode is kept, no flag needed
git -C <clone> fetch --tags --force && <clone>/install.sh --ref stable <repo>
# central: re-pin the shared copy from the clone; every repo wired to it moves at once
git -C <clone> fetch --tags --force && <clone>/bin/showrunner self --pin stable --dest ~/.claude/showrunner-central
```

`--force` is needed because `stable` moves, and git does not overwrite an existing tag without it.
`--ref stable` installs the tag's tree from a temporary export, so it leaves the clone's checkout where it is.
Then check that `./.showrunner/bin/showrunner --version --json` reports the `sha` that
`git ls-remote` gives for `stable`, and that `doctor` shows no `ERROR`.

An install that is itself a git checkout is compared offline: on a branch, against its upstream,
saying CANNOT TELL when the upstream it tracks cannot be read; on a branch that tracks nothing,
against the local `stable` tag, and ok with "nothing was compared" when there is no such tag;
detached (as `clone --branch stable` leaves it), against the local `stable` tag, saying CANNOT TELL
when there is none. `doctor` never fetches, so that tag is as new as the last `fetch --tags --force`.

The installer touches **only the target repo**, with one exception it asks about: `--skills` links
the Claude Code skills (`showrunner`, `sr-status`, `sr-doctor`, `sr-install`) into
`~/.claude/skills`, which is the one thing written outside your project. Given neither flag it
asks, and only when there is a terminal to ask at; `--no-skills` never touches `~/.claude` and
does not ask.

### Installing for yourself, not for the team

That install is **shared**, on purpose: the payload and the gates are committed, and everyone who
clones the repo gets both. If you want showrunner for yourself only:

```bash
./install.sh --local /path/to/your/project
```

Hooks go into the untracked `.claude/settings.local.json` instead of the source-controlled
`.claude/settings.json`, and what the install writes is excluded in `.git/info/exclude`. A
`--local` install leaves `git status` **clean** — that is the whole promise, and it is why the
exclusion is not appended to `.gitignore`: that file is source-controlled, so ignoring the payload
there would make a private decision arrive as a tracked diff on everybody else's next pull.

Two things worth knowing before you use it:

- **`spawn` carries the untracked registration into each Crawler tree.** `git worktree add` copies
  tracked files only, so without that a `--local` install would produce worktrees with no
  `.claude` at all — no worktree guard, no dispatch guard, no seat announcement, no reach gate —
  while the main checkout reported every one of them registered and healthy.
- **Do not end up in both layers.** Registration is idempotent within the file it writes and
  cannot see the other one, so a shared install followed by a local one leaves every guard firing
  twice. `showrunner doctor` names any hook registered in both; which copy to remove depends on
  whose file it is, so the tool reports it and does not choose.
- **A re-install keeps the mode it finds.** `./install.sh /path` on a `--local` install stays
  local, and on a `--central` one stays central, which is what an upgrade needs. A mode changes
  only with its flag: `--shared` moves a local install's hooks to `.claude/settings.json` and
  stops excluding `.showrunner/`, and `--copy` turns a central install back into a local copy.

## The cast

| Piece | Role |
|-------|------|
| **`showrunner`** (this repo) | The orchestrator. Owns the work-graph, routes work to lanes, holds party-wide locks, spawns + monitors Crawlers, integrates their results. |
| **`game_loop`** (optional) | Per-Crawler survival rails — autonomy + safety + honesty, enforced by Claude Code hooks. Independently useful for solo runs. |
| **`br`** (optional) | An existing beads work-graph. showrunner ships its own; if you already run `br`, it defers to yours. |
| **Crawler** | One Claude Code agent in its own git worktree, with its own scratch dir and its own brief. |

Dependency arrow points one way: **`showrunner` → `game_loop` + `br`.** Neither knows showrunner exists.

## Why it's a separate thing from game_loop

Two different axes:

- **`game_loop` is vertical** — depth and integrity *within one session*. Its power is its narrowness
  ("enforcement lives in tools, never instructions"; "name a real file"). Bloating it with a tracker
  or an orchestrator would wreck that.
- **`showrunner` is horizontal** — breadth *across work and agents*: a dependency graph, parallel
  lanes, shared locks, resume. That's a different job, so it's a different repo.

## The one hard rule it exists to enforce

Parallelism has a serialization point that no single Crawler can enforce, because none of them can see
the others: **shared, single-consumer resources** (a device, a deploy target, a bound port). showrunner
owns the **cross-process lock** that makes "only one Crawler in the boss room at a time" *physically
true*, not a wish in a prompt.

```bash
showrunner lock run device --holder crawler-a -- ./deploy.sh
```

The command runs in the caller's own directory, so from a Crawler's worktree `./deploy.sh` is that
branch's script, not the main checkout's. The lock records `--session`, or a launched Crawler's
`SHOWRUNNER_CRAWLER` when none is given, and `lock guard` lets that same session through.

The holder is a **live PID** — the consuming process itself. A dead holder is stale and reclaimable; a
holder recorded on a previous boot cannot possibly still be running. One reclaimer at a time may
remove a stale lock, and only after reading it again. A stale lock this process cannot remove, or a
lock root it cannot write, is refused at once with its path and the system's reason, rather than
waited on as if it were busy. Named resources are independent,
so unrelated work never queues behind unrelated work, and the lock root is **one absolute path shared
by every worktree**, validated at config load. A worktree-relative lock root is refused outright,
because N worktrees would get N sibling lock directories and the mutex would silently do nothing —
which is the worst available failure, since it looks like it is working.

### The built-in `suite` lock: heavy test suites, machine-wide

A resource can take **N holders** (`"capacity": N`, default 1) and can be **machine-scoped**
(`"scope": "machine"`): its slots then live under one per-user root (`~/.config/showrunner/locks`)
shared by every repo, instead of under the repo's lock root (`"scope": "repo"`, the default). Each
slot is the same live-PID lock as above, so a dead holder's slot is reclaimed by proof of death and
an unreadable one is refused, slot by slot. A capacity-1 resource is the single lock directory it
always was.

One resource is built in and needs no config: **`suite`**, machine-scoped, capacity 1 below 12
logical CPUs and 2 at 12 or more. Wrap any test suite heavy enough that two at once hurt the
machine — in a `.game_loop/verify.yaml` line, for example:

```bash
showrunner lock run suite --wait -- flutter test
```

`--wait` with no value waits with no deadline (`--wait SECONDS` sets one; `0`, the default,
refuses at once). While it waits it prints one line to stderr naming each holder, its pid, its repo
and since when, again only when the holders change, and one line when it acquires, with how long it
waited. It works from a Crawler's worktree and from a repo whose config declares no resources.
`lock status` lists `suite` with its slots and holders.

Inside a Crawler's tree, `.showrunner/bin/showrunner` works the same as in the main checkout, so a
verify line can call it by that relative path. `.showrunner/bin` is gitignored and `git worktree
add` carries tracked files only, so `spawn`, `worktree fork` and `resume` create a real
`.showrunner/bin/` directory in the tree holding one symlink per entry of the main checkout's,
always the main checkout's, even for a lead's children. A symlink rather than a copy because the
entrypoint finds its library beside its realpath; per entry rather than one link for the
directory because the `bin/` ignore rule matches directories only, and a linked directory would
be committed by the Crawler's `git add -A`. The links are ignored, so `gc` and the close checks do
not count them as work. A repo that does not ignore `.showrunner/bin` gets no links and a
`NOT PROVISIONED` line in the spawn report saying why; a main checkout with no `.showrunner/bin`
(a clone of showrunner itself) gets nothing linked, and the report says so. `doctor` warns about a
tree whose links are missing or resolve anywhere else.

Override it like any resource, in the project or the user-level config:
`{"name": "suite", "capacity": 3}` keeps the machine scope and changes only the capacity. A project
`resources` list replaces the user's wholesale, so a project that configures resources and wants a
machine-wide `suite` override lists it too. `suite` has no `match` patterns, so it routes no leaf,
blocks no `lock guard` and changes no lane in a repo that does not declare it with patterns.

**An outside policy can set the count.** A resource entry may carry `"capacity_from": "<path>"`, an
absolute path or one starting with `~`, in the project or user-level config:
`{"name": "suite", "capacity_from": "~/.config/slots/suite"}` works for the built-in `suite` with no
other change. The file holds one whole number, surrounding whitespace allowed, and showrunner reads
it each time it considers a slot: on every attempt of `lock run`, including each poll of a queued
`--wait`, on every `lock guard` check, and in `lock status` and `doctor`. A process that watches the
machine (memory pressure, someone at the keyboard) rewrites the file; showrunner keeps the mutex and
the queue and holds no policy of its own.

- A missing or unreadable file, or content that is not a whole number from 1 to 256, falls back to
  the capacity the resource has without the file (its `capacity`, else the computed default). A
  policy that is down never blocks work and never invents a count. The minimum is therefore 1: a
  policy can narrow a pool to one consumer but cannot stop it.
- A count below the slots already held stops nothing. Those slots stay held, show as HELD, and are
  released normally; a new take waits until fewer slots are held than the current count, and never
  uses a slot numbered above it.
- `lock status` prints the count with its source: `from <path>`, `fallback: <why>`, `configured` or
  `default`. `doctor` prints the count and source of every resource that has `capacity_from`, as a
  warn when it fell back. The BLOCKED lines of `lock run` and `lock guard` and the `--wait` line give
  the current count and its source.

> **What the lock does not cover**, stated in the guard itself: `lock guard` is a verb matcher, and a
> rogue raw command that matches no pattern escapes it. Routing and guarding are optimisations; the
> lock is the guarantee only where the *consumer* takes it. Belt and suspenders.

## The loop

```
showrunner ready                # the only work-discovery entrypoint: unblocked, UNCLAIMED leaves
  └─ showrunner plan            # group them into waves whose file sets do not overlap
  └─ for each leaf in a wave:
       showrunner spawn <leaf> --launch
                                # worktree INSIDE the repo + private scratch + injected secrets
                                #   + a brief that demands the premise be verified first,
                                #   then STARTS a real session in it on the lane's model.
                                #   Omit --launch to prepare the room and start it yourself.
       Crawler works under game_loop (kept alive, honest, safe)
       showrunner close <leaf> --proof <real artifact> --premise <verdict> --premise-read <file>
  └─ showrunner integrate       # serial merge, checks re-run on each MERGED result
  └─ showrunner reap            # reclaim what dead Crawlers left claimed
     repeat until ready is dry
```

The mechanics that carry the weight, each with the failure it exists to prevent.

**Proof-of-done gate.** A leaf cannot close unless it cites a real, non-empty artifact that is *newer
than the claim* — an artifact older than the work is evidence about something else. The proof is
recorded on the close, because existence is checkable and *relevance is not*, and the gate says so.

**Premise verification.** `--premise` is a required argument, not an aside, because **an issue's
premise does not always survive contact with the codebase**. A Crawler that
fixes a bug that is not there is indistinguishable from one that did the work — same commit, same
green tests, same satisfied gate — because the gate checks that work *happened*, not that it was
*needed*. `--refuted` is a first-class successful outcome, distinct from done and from failed.

**Shared-code check (`--matches`).** `showrunner add <title> --matches <symbol or path>` (repeat
the flag or separate with commas; `edit --matches` replaces the values) names a component the leaf
must share code with, not copy. The brief states each value as a requirement and says that close
checks it. `close` then reads the leaf's diff, base to branch tip (`base...branch`, committed work
only), and refuses unless each value passes one of these text-level tests:

- a path passes when the diff changes the file, or an added line names the path or its basename,
  or an import-shaped added line names its module name, or a symbol the diff defines is used in
  that file at the tip;
- a symbol passes when an added line references it on a word boundary, or the diff changes the
  file that defines it and an added line in another file references a name defined in that file.

A definition is not a reference, so a lookalike that declares the same class again does not pass.
The check is approximate: it parses no language and resolves no import, so a pass means the diff
touches the component, not that it shares it well. The refusal names each value that failed, the
tests tried, the range and the files in the diff. When the sharing is real and the tests cannot
see it, `close --matches-waived "<how the code is shared>"` (or `--matches-waived-file PATH`)
closes anyway, records the reason on the close and prints it on stderr. A refuted or unreachable
close skips the check, `--leave-children` does not waive it, and a waiver on a leaf without
`--matches` is refused. The `br` backend refuses `--matches`, because it has nowhere to keep the
value for close to check.

**Copy-phrase check at `integrate`.** A Crawler's handback often says it copied something ("stays
card-local", "mirrors FeedCard", "copied from feed.py"), and a lead reading it as status lets the
copy merge. Before merging each branch, `integrate` scans two pieces of local text: the leaf's
close reason (the handback, without the tags close appends) and every commit message on
`base..branch`. It reads no chat room. The phrases live in one list in `lib/showrunner/copyphrases.py`:
"stays/kept local", any "X-local" ("card-local", "badge-local"), "not shared yet", "mirrors" (and
"mirrored", "mirroring"), "copied from", "copy of", "duplicated", "kept separate", "inline copy",
"local copy", "copy-pasted" and "forked from". Matching ignores case and respects word boundaries,
so "mirrors" hits and "mirrorset" does not. `copy_phrases.extra` in config adds patterns (regular
expressions, matched the same way); one that does not compile is a config error.

A branch with a hit is held with status `copy-phrase` and not merged. For each hit, the output
prints the phrase, the sentence it sits in, and where it was found (`close reason`, or
`commit <sha>`). The other branches are judged on their own, and integrate exits 2 with
`HELD FOR A COPY PHRASE`. `--dry-run` applies the same check. To merge anyway, answer each hit:

```
showrunner integrate --accepts "card-local: the badge really is specific to this card"
showrunner integrate --accepts-file <path>     # one "<phrase>: <reason>" per line, # comments
```

An accepts names a phrase by the text that matched or by its list label, ignoring case. It applies
to every branch in the run where that phrase hit. An accepts naming a phrase that hit in no branch
refuses the whole run before anything merges, so a waiver cannot be written blind. Each accepted
phrase and reason is printed as `COPY PHRASE ACCEPTED` and recorded on the leaf (a
`copy-accepted` graph event) and on the integration record (`accepted_copy`). If git cannot read a
branch's commit messages, the branch is held as `could-not-scan`, and no `--accepts` clears that,
because "could not look" is not "clean". After merging, integrate prints one `--matches at close:`
line naming the merged leaves that carried `--matches`, with `passed` or `waived` as close
recorded it. That is what close recorded, not a fresh check.

A phrase list is a weak net. It catches a Crawler that says it copied, in words on the list.
Phrases known to slip past are listed next to the phrases themselves: "kept it self-contained",
"its own version", "a parallel implementation", "re-implemented the same logic", and a copy
nobody mentioned in prose. A clean scan does not mean nothing was copied. `--matches` at close
is the structural check.

**Dependency-gated fan-out.** Blocked work is hidden, so a shared prerequisite gates everything behind
it; the moment it closes, its dependents become ready and fan out together.

**Each Crawler is a real session, not a subagent.** `showrunner spawn <leaf> --launch` starts
`claude -p` inside the worktree, on the model that leaf's lane declares. A subagent would be the
easier thing to build and the wrong one: game_loop's rails are Claude Code hooks registered per
project, its usage park and watchdog key on a session, and the model it observes is read from a
session transcript. A Crawler that is not a session has no commit gate of its own, no Stop gate,
and nothing to reap when it dies — which is the entire point of sending one somewhere unattended.
The worktree carries the hooks because `.claude/settings.json` is tracked and `git worktree add`
copies tracked files.

Without `--launch`, spawn prepares the room and stops, and **nothing starts until you start the
agent yourself** — `plan → route → spawn → integrate` without `--launch` has no step that runs
anything.

**A launched Crawler carries `SHOWRUNNER_CRAWLER`**, set to its own session id, and that is the
guaranteed marker a rule keys on to tell a Crawler's session from the orchestrator's: an
`{"env": "SHOWRUNNER_CRAWLER"}` probe sees it in hooks as well as in the Bash tool. It is the session
id, not a flag, because `lock guard` compares it to a lock holder's session, and `lock run` records
it — so a Crawler passes its own lock and no other. The launch environment also sets
`CLAUDE_PROJECT_DIR` and `CLAUDE_CODE_SESSION_ID` to the Crawler's own tree and session, and drops
`SRCODE_HOST` and `SRCODE_STATUSLINE`, since those mean SRCode hosts the session and a person reads
it. Every other variable is inherited, including the rest of `SRCODE_*`, except `SRCODE_TOKEN`:
when `SRCODE_CLI` offers `crawler-settings`, the Crawler gets a token minted by
`srcode crawler-settings --json`, which SRCode accepts only for the Crawler ask-first hook and
`GET /resources`, so a Crawler cannot `decide`, `pin` or `forward` as the orchestrator. When the
mint fails, the Crawler gets no token, or the spawn is refused if the settings it launches with register
the ask-first hook, which would deny every call.

**A Crawler launches with exactly one `--settings`.** Claude Code applies only the last
`--settings` it is given (measured on Claude Code 2.1.337), so a second flag would drop the
project's hooks. When `srcode crawler-settings --json` answers a non-empty `settings` path, the
file the host made for that session, showrunner merges it into the last `--settings` value in
`dispatch.claude_args` (inline JSON, or a file relative to the Crawler's tree) and passes the
result instead. The merge is written to `crawler-settings.json` in the Crawler's scratch, mode
0600. The rules:

- objects merge key by key, so `env` combines by name and `hooks` by event;
- arrays keep the project's entries, then add each of the host's that is not already present, so
  hooks from both files run and the same file merged with itself repeats nothing;
- anything else, a type mismatch included, takes the host's value (`apiKeyHelper`, an `env` name
  both files set).

A `settings` that is absent, null or empty leaves the launch exactly as `dispatch.claude_args`
says. A `settings` file that cannot be read, or is not a JSON object, refuses the spawn: launching
on the project file alone could hand a Crawler a key helper its agent must not have. The ask-first
check above reads the merged settings. `resume` and `relaunch` ask again and merge again, so a
resumed Crawler gets its agent's current settings. `spawn --dry-run` does not ask the host, so the
command it prints shows the project settings only.

**A finished Crawler spins itself down.** Closing a leaf marks its Crawler finished and
closes its chat room immediately — both safe, because the leaf is already closed. Before the
room closes, the Crawler posts the leaf's outcome and the first line of its reason, addressed to
the orchestrator: the closure itself is announced with no audience, so without that message
nothing wakes an idle orchestrator, and `close` says so when the post fails. The
*process* is deliberately left alone at that moment: a Crawler closes its own leaf from inside
its own session, so it is mid-call right then, and terminating it would truncate the work it
just certified. `showrunner reap` takes a process that is still alive well after its leaf
closed (SIGTERM, never SIGKILL), and closes rooms belonging to Crawlers that died without
closing anything. **It signals only a process it can prove is the Crawler's**: pids are recycled
within one boot, so a launch records the process's start time, a live pid whose process started at
a different moment belongs to someone else, and "cannot tell" never licenses a signal. Under repeated fan-out those two leaks — a stacking process and a room per
dead Crawler — are what fill a machine and make a channel list unreadable.

**A Crawler can also stop without dying, and that is the harder one.** Its turn-end gate refuses
while its leaf is still open — correct, and the reason it does not exit with work unfinished —
but a headless session has nothing to deliver "go back to work" to itself. It stays alive and
inert, and every signal reads healthy: a live pid, an open leaf, a report already on disk, `reap`
correctly proposing nothing. `showrunner reconcile` reports those as **BLOCKED**, ranked above
LIVE precisely because they *are* live. Such a Crawler wakes, reports and closes correctly the
moment a message reaches it.

A parked leaf is accounted for, so its Crawler reads **PARKED** even when it was refused or its
harness stood down, and the verdict says whether its process is still running. A BLOCKED Crawler
whose process has exited after a stand-down is said to have exited, with
`showrunner resume <leaf>` as the remedy rather than a message.

A tree's harness is a second fact, stated beside the verdict and never in its place. While the
Crawler's process is alive and the verdict is LIVE or BLOCKED, the harness leads the line —
**HARNESS DRIFTED (LIVE)** or **HARNESS UNDETERMINED** — because its commit gate can still
certify against rules the project no longer has. Wherever the verdict is PARKED, PARKED leads and
the harness follows; with no process the harness always follows, and nothing exited is called
running. A Crawler still running on a parked leaf reads LIVE and names the park with its reason,
so every Crawler `waiting` lists as parked is printed by name. A watcher park whose watcher is
gone reads **PARK LAPSED**, and `waiting` does not count it as parked either. The other surfaces
follow the same rule: `status` tags such a leaf `lapsed`, not `parked`, with a `park lapsed:` line
naming the dead watcher (a Crawler that has also exited is tagged `exited`); `plan`'s LIVE CLAIMS and
the live-overlap refusal say `PARK LAPSED` instead of `PARKED`; and the `in_progress` rows of
`status --json` and `snapshot` keep `parked` as the raw park column and carry `park_lapsed`, the
reason, or `""` while the park counts. A lead's own park is not judged by this rule. Drifted trees whose
verdict asks nothing of you — MERGED — safe to clean up, NOTHING TO INTEGRATE, RETIRED, GONE —
and with nothing printed beneath them are counted on one summary line instead of listed; every
other verdict keeps its own line whatever its harness. `reconcile --json` carries `harness`,
`harness_note` (the sentence, or null) and `drift_folded`.

One way in is a Crawler ending its turn to wait on its own background job — a suite or
mutant sweep sent to the background, waiting for a notification that may never arrive. So when the
refusing session still has a Bash-tool job running, the refusal names it with its pid and says to
wait for it in the foreground, then close; the brief says the same up front. One foreground call is
capped at 10 minutes and a full mutant sweep is longer, so both say how to wait for a job that does
not fit: run it in the background of the session (never `nohup` or detached) and wait with repeated
foreground waits of under 10 minutes each, an until-loop on its exit or its output.

**Talking to a running Crawler is unbundled — and under `--launch`, not optional.** Clone a chat
tool and point showrunner at it; nothing is vendored and no package manager is assumed:

```bash
git clone https://github.com/SupposedlySam/llm_chat.git ../llm_chat
```

```jsonc
// ~/.config/showrunner/config.json — one chat tool serves every repo, so this belongs at
// USER level, not per-project. See the four layers below. ABSOLUTE paths here: a relative
// one resolves against whichever repo is asking, which is not one place.
"dispatch": {
  "chat": {
    "enabled": true,
    "cli":       "/abs/path/to/llm_chat/bin/llm_chat",
    "installer": "/abs/path/to/llm_chat/install.sh"
  }
}
```

`spawn --launch` then opens a room per Crawler, installs the tool into its worktree, **joins the
Crawler to that room on its behalf**, and tells it in its brief to ask rather than guess.

**`cli` must be the llm_chat the project's own hooks run.** `doctor` reads the `llm-chat-*` hook
commands in the main checkout's `.claude/settings.json` and `settings.local.json` and ERRORs when
`dispatch.chat.cli` lives in a different directory, printing both paths and the config edit; it
also ERRORs when `cli` and `installer` sit in different git checkouts. `spawn --launch` refuses on
either before creating a worktree, branch or claim, because otherwise every brief names the
config's copy and spawn installs that copy's hooks beside the project's own. When the hooks cannot
say (none registered, a settings file unreadable, or hooks in two directories) `doctor` warns and
`spawn` proceeds, printing why in its report. The comparison is against what the project runs, so
any layout works, vendored or not.

**The join is not left to the Crawler**, because a Crawler goes straight to the work — which is
what the brief's own task section optimises for — and an unjoined Crawler receives nothing: every
correction reads `nobody else is in this room yet` and sits unread until after it closes. And
since `showrunner edit` refuses to rewrite a brief already in somebody's hands, the room is the
only way to correct a running Crawler.

Membership is keyed to the Crawler's session, so `spawn` generates that id before it opens the
room, joins from inside the Crawler's own worktree, and then **verifies the membership actually
got recorded** rather than trusting the exit code. If the join does not happen the brief says so
and tells the Crawler to join — a Crawler wrongly told it is already reachable will not join, and
will read the silence as the orchestrator having nothing to say.

**A launched Crawler may post only in its own room.** After opening the room and before joining
the Crawler to it, `spawn --launch` runs `<chat cli> restrict --project <worktree> --rooms <its
room>` from your checkout. From then on any session whose project or current directory is that
worktree, under any name, can `say`, `join`, `open`, `topic`, `briefing`, `close`, `reopen`,
`mode` and `delete` only in that room, and is refused (exit 1, naming the room it tried and the
room it may use) anywhere else. Reading, `pending`, `owed`, `channels` and `leave` stay open. The
Crawler's close notice is posted in its own room, so it still goes out. `spawn` without
`--launch` restricts nothing: that tree is worked in by an orchestrator who keeps its rooms.
Every path that removes a Crawler tree (`gc`, `gc --idle`, `integrate`'s reclaim) lifts the
restriction afterwards, so a tree made at that path again is not confined to the old room.

The dispatch report names the restriction either way. If `restrict` fails, for example with an
llm_chat that predates it, the report says the tree is NOT restricted and why, and the dispatch
goes on, as it does when the chat install fails. Restrictions are machine-wide and need llm_chat's
`restrict` (llm_chat aa071ba or later). What it does not stop: a raw request to the chat server's
local API, which has no authentication, and a `CLAUDE_PROJECT_DIR=` override run from a directory
outside the worktree. It keeps a Crawler doing the ordinary thing out of other rooms; it is not a
lock. A tree removed by hand, outside showrunner, keeps its entry until something lifts it, and a
tree made at that path again is confined by it.

**Leaving `chat` out does not leave dispatch working the same minus the conversation.** A Crawler
whose turn-end is refused by the stop gate stays alive and inert until something external prompts
it, and the room is the only thing that can. So with `chat` disabled, "inert until rung"
becomes "inert": `waiting` reports the Crawler BLOCKED (exit 3), and nothing showrunner owns can
deliver the message it needs — `reap` correctly proposes nothing, because it is alive. Chat is load-bearing for **correctness** under
`--launch`, not a convenience. Without it, prefer `spawn` without `--launch` and drive the
Crawlers yourself.

**`dispatch.galley`: UI review in Galley, optional.** [Galley](https://github.com/SupposedlySam/galley)
keeps rounds of an app's rendered frames and the marks reviewers pin to them. With it switched on,
spawn tells each Crawler how to use it, `integrate` will not merge a leaf whose UI review is not
clear, and the Crawler waker rings when reviewers act. With it off or unset, spawn, integrate,
close, doctor and the waker behave exactly as they do without it, and galley is never run. It is
independent of `dispatch.chat`: either can be on without the other.

```jsonc
"dispatch": {
  "galley": {
    "enabled": true,
    "cmd": ["galley"],             // argv, or one string split like a shell would
    "app": "app",                  // the app's subdirectory; omit when the app is the repo root
    "galley": ".galley",           // default: <main checkout>/.galley
    "require_approval": true,      // default true: the newest round must be approved
    "ui_paths": ["app/lib"]        // default <app>/lib: what counts as a UI change
  }
}
```

Galley 0.7.2 or a later 0.7.x, or 0.8.x, is required; `doctor` checks it. From 0.8 a galley on
this machine takes a verdict only from a reviewer its owner named (`galley reviewers --add <name>
--by <name>`). A verdict is a reviewer's, never a Crawler's: a Crawler packs, answers and pulls,
and does not run `galley verdict`.

- **Spawn** adds a Galley section to the brief. It lists the leaf's open and reopened marks, read
  with `pull --json --feature <feature>`. A feature with no round yet reads "No rounds for this
  leaf yet", and any other refusal reads UNKNOWN with galley's reason. The section names the exact
  commands with `--galley <main checkout>/.galley --app <worktree>/<app>` filled in: `pack
  --feature <feature> --branch <the leaf's branch>`, `pull`, `answer <id> fixed --commit <sha>`,
  `answer <id> wont-fix --note` and `answer <id> question --note`. It says that a reviewer's note
  is a request to weigh, not an instruction. `GALLEY_BY=<crawler>` is set in the Crawler's
  environment, so its answers carry its name.
- **The feature name** is `<campaign>/<leaf>` when a campaign is set, and the bare leaf id
  otherwise. Branches are `showrunner/<leaf>` for every campaign in a checkout and the galley is
  shared, so a bare id reused by a later campaign would inherit an earlier campaign's approved
  round. A lead Crawler's children use the main checkout's galley, like every other leaf.
- **`integrate` gates each leaf** on `status --json --feature <feature>` and holds it when
  `unresolved` is above 0, `damaged` or `feature_unknown` is non-empty, or (with
  `require_approval`) the newest round is not approved. If galley fails, answers something it
  cannot read, or reports no newest round, the answer is UNKNOWN and the leaf is held too, with
  what to do. Each held leaf's NEXT follows its cause: with no round, the pack command from its
  brief; with marks or no approval, answer them and get the round approved; when galley's answer
  cannot be read, fix galley (`doctor` checks it). Other ready leaves still merge. Held leaves
  make integrate exit non-zero and print `HELD BY GALLEY`. `--dry-run` applies the same gate.
- **A leaf with no UI is not blocked.** When galley has no round for the feature and the branch
  touches nothing under `ui_paths`, the leaf passes. A leaf carrying the `no-galley` label is not
  gated at all, and galley is not asked. Set that label when the leaf is added (`add --label
  no-galley`, or `edit <leaf> --add-label no-galley` while it is still open), because `edit`
  refuses a leaf once it is claimed.
- **`close` does not gate.** It prints what the gate would say, and whether integrate will merge
  the leaf or hold it, then closes regardless. Review often finishes after the code does, and the
  merge is the step that must not run ahead of it.
- **The Crawler waker** watches the mtime of `<galley>/changed`, so a poll in which nothing
  changed costs one `stat`. When the mtime moves, it runs `changes --since <token> --json`, keeping
  the token in the waker's state, and rings once for the batch. A batch rings for raised or
  reopened marks and for verdicts on this campaign's dispatched leaves. It also rings for a mark
  whose round is unknown (`raised_in` null, or a round no `rounds` answer names), which it never
  drops. Each damaged mark rings once. A verdict an agent gave for its reviewer reads "by Rae
  (via claude)". Rounds map to features through `rounds --json`, extended
  by each batch's `rounds`. A token galley refuses is replaced with a fresh one from `changes
  --json`, and the ring says that events in between were not read. A galley linked to a server
  (it has `server.json`) has no `changed` file, so it is not watched; `doctor` says so.
- **`doctor`** checks that `--version --json`, run from the app directory, answers 0.7.2 or a
  later 0.7.x, or 0.8.x, and that the galley directory is git-ignored. It warns "nothing to gate
  on yet" when `status --json` has no newest round. From 0.8, for a galley that is not linked, it
  reads `reviewers --json` and warns when the list is empty or unknown: no round can be approved,
  so with `require_approval` integrate holds every leaf that changes UI. The warning names the
  fix, `galley reviewers --add <name> --by <name>`, which the project's human runs.
- **Galley calls are not serialized.** Galley locks its own writes, so Crawlers run it whenever
  they need to.

**A watchdog probe has a cost budget, and blowing it disarms the watchdog.** `waiting` is the
command a consumer's idle watchdog runs, under a fixed timeout — and game_loop reads a timeout as
"the probe did not run at all", reports a broken watchdog, and then stops scheduling re-checks. A
slow probe does not degrade that mechanism, it switches it off — and Crawlers that die in the
silence are found only when a human goes looking.

Branch questions come from one `for-each-ref` per pass rather than a `rev-parse` per branch, and
`waiting` asks for a shallow pass, because it reads alive/parked/blocked and never touches merged,
empty, uncommitted, harness or model. Its cost is bounded by how many Crawlers are *alive*, not by
how many the campaign has recorded. The suite asserts that shape rather than a wall-clock time: a
timing assertion measures the machine, and a machine can be slow for a reason no code change
fixes — security software intercepting every process spawn, for instance.

**A worktree is reclaimed when its work lands.** `spawn` makes one tree per leaf, and `reap` only
handles claims and locks whose owners are dead, so without reclamation trees accumulate — and the
cost is not only disk: every tree is another copy of the repo for antivirus and indexers to
rescan continuously, on a machine that looks idle.

Every brief promises it: Crawlers are told their tree is removed once the work integrates, and
that sentence is the justification for the whole scratch-dir discipline. A tree left behind would
leave the rule standing on an argument that does not hold.

`integrate` reclaims a tree at the moment it becomes provably redundant — the branch is
merged, so every commit survives and `spawn` can recreate the tree. `showrunner gc` does the same
retroactively and is **dry-run by default**. Three conditions are all required, and `unknown` is
not one of them: merged, clean, and not alive. `reconcile` answers clean/dirty/**unknown**, and a
failed read must never license a delete, with somebody's only copy of their work on the other
side of it. Everything held back is printed with its reason, and `doctor` reports how many trees
exist, because that count is not a number anyone discovers on purpose. What `spawn` itself wrote
into a tree — its hook registrations above all — is fingerprinted when it writes it and is not
counted as uncommitted work, until the Crawler edits it. `status` names `gc` once the worktree
count passes `gc_nudge_at`.

**What counts as integrated, and against what.** With no `--base`, `gc` judges against the remote's
default branch (`origin/HEAD`), because the main checkout's HEAD may be a feature branch somebody is
working on. If `origin/HEAD` does not resolve it uses HEAD. Either way it prints which base it used
and why, and every tree it holds against a base that is not the default branch says so in its
reason. It also notes when the local branch of that name is ahead of the remote, because work
`integrate` merged and nobody pushed reads as held. A branch is integrated when any of four things
holds. Its commits are ancestors of the base. Or the base already carries every byte it changed (a
squash-merge). Or the branch's whole change landed as one commit: a commit in the base since the
merge-base has the same `git patch-id --stable` as the branch's diff, which catches a squash-merge
whose files the base edited again afterwards (a squash edited at merge time does not match, and is
held). Or its tip is an ancestor of another leaf's branch that is integrated on one of the first
three grounds, which covers the early leaves of a squash-merged PR whose later commits rewrote the
same lines. The reclaim line names which rule applied, and a patch-id match names the landing commit
and its subject. Without `--online`, `gc` reads no PR state and makes no network call. A tree it
holds whose branch's upstream git has pruned as `[gone]` says "possibly squash-merged; re-run with
--online". `[gone]` appears only after a fetch with `--prune`, so a clone that never prunes shows no
hint. `gc --online` adds one more ground for a tree held only for not being integrated: a merged
GitHub PR. It looks the PR up by head ref under three kinds of branch: the leaf's own branch, the
branch `showrunner carry` recorded for it, and any other local branch that carries the leaf by one
of the two exact tests below, found without the network. Each is asked about under its upstream
branch when one is configured and under its own name otherwise. That is one `gh` call per head ref,
shared by every leaf that reaches it. The tree counts as integrated only when the PR is merged, its
merge commit is reachable from the base, and the leaf's work is on the PR's head by an exact test:
its tip is an ancestor of the head (pushed, or merged in), or every commit in `merge-base..tip` has
a patch-id-equal commit on the head (`git cherry` prints no `+`: cherry-picked or rebased). A leaf
whose own commits include a merge passes only the ancestry test. Containment of a leaf's diff in a
larger diff is not a ground. The head is fetched from `refs/pull/<n>/head` when the deleted branch
left no local copy. The owner and repo come from the base remote's configured URL. If any step
cannot be done, the tree stays held and its reason says which step: `gh` is missing or fails, the
remote is not on GitHub, the head cannot be fetched, local branches could not be searched, or a git
check fails. A PR-proved leaf also anchors the via ground, so a leaf stacked under it reclaims
through it. The reclaim line names the PR, its head and merge SHAs and which test held; a leaf
proved through another branch reads "carried via <branch> (PR #n, ...)".

**Carrying a leaf onto a ticket branch.** When a lead merges, cherry-picks or rebases several leaves
onto one differently named branch and opens one PR from it, `showrunner carry <leaf> --into
<branch>` records that branch on the leaf's entry in the campaign record. It makes no network call.
It refuses, recording nothing, when no Crawler entry names the leaf with a branch, when the leaf's
branch or `<branch>` is not a local branch, when `<branch>` is the leaf's own, or when the leaf's
work is on `<branch>` by neither exact test. A record is not a proof: `gc --online` still judges
the leaf against that branch's merged PR head. While the carrying branch still exists locally, `gc
--online` finds it without a record. A tree spawned
before fingerprints existed is checked structurally. Its `.claude/settings.json` is compared as
parsed JSON, so whitespace and a lost trailing newline are not changes. It may add only hook
commands registered in the main checkout's `settings.json` or `settings.local.json`, plus a
`statusLine` that HEAD lacked and that matches one of those layers. That `statusLine` is the one the
harness installer writes when spawn provisions the tree.

**The patch-id cache.** The patch-id ground keeps its patch-ids in
`<scratch_root>/_cache/landed.json` (by default `.showrunner/scratch/_cache/landed.json`), which the
state dir's `.gitignore` already covers. It stores, by full SHA, each `(merge-base, base)` range's
patch-ids, each `(merge-base, branch tip)` diff's patch-id, and each `(merge-base, branch tip)`
list of changed paths that `content_in_base` reads. A later `reconcile`, `gc` or
`snapshot` whose base has not moved reads no `git log -p`. When the base moves forward, it reads
only the new commits, from the old base to the new one. A base that was rewritten (the old base is
not an ancestor of the new one), or a patch-id that occurs more than once, makes it read the whole
range again. The file is read in full or not at all. It is ignored entirely when it is missing, does
not parse, fails validation, carries another format version, or has a different signature. The
signature covers the git arguments used, `git --version`, the repo's `diff.*`, `submodule.*` and
`core.quotePath` config, and the content of `.gitmodules`. A git
failure is never stored. Each save keeps, for each of the four bases most recently named (`HEAD`,
`origin/main`, ...), the entries that base's last pass used, so `reconcile` on `HEAD` and `gc` on
`origin/main` do not evict each other's entries. `snapshot` saves it too:
it is derived local state, not the campaign record, which `snapshot` still never writes. The cache changes only how often git is asked, never what the patch-id ground
answers.

Removal re-reads each tree's status immediately before deleting it, with the same provisioning
split classification uses, so work that appeared after `gc` looked still holds the tree. It forces
the removal only when what remains is spawn's provisioning — git's own cleanliness check knows
nothing about provisioning and refuses every such tree — and removes a tree git already calls
clean without force. Then it looks at the directory: a tree git refused, or reported removed and
left on disk, is printed FAILED with the reason, stays out of the reclaimed total, and makes
`gc --apply` exit 1. `integrate` removes through the same step and reports a refusal the same way.

**Every idle worktree, not only the campaign's.** A busy checkout accumulates trees made by other
tooling, trees dirty only with harness output and refuted work kept on purpose, none of which plain
`gc` touches. `showrunner gc --idle 24h` covers every worktree git has registered, keeps any tree
in use — locked, named with `--keep`, a live Crawler, an in-progress claim, a held lease, a process
inside it, or activity inside the window — and with `--apply` archives the rest before removing
them: the uncommitted diff as a patch, the untracked files as a tarball, a JSON record, and a
pinned `refs/worktree-archive/<name>` when no branch holds HEAD. The branch is never touched, so
removal is lossless and the bar can be aggressive. Directories under the worktree root that git
does not know are reported, never removed. `doctor` counts the idle ones beside its worktree
warning. `showrunner gc --idle 24h --keep <tree>` keeps one tree regardless.

**A stopped Crawler is resumed, not respawned.** `showrunner resume <leaf>` restarts its recorded
session in its own worktree with its uncommitted work intact — after a spend limit, a usage
window or a crash — and records the new process so `waiting` and `reap` see it. It refuses when
the tree is gone or a live process still owns the session. It takes the leaf id or the Crawler's
name, and releases any lock that Crawler held whose holder is proved dead, naming each one.
`showrunner resume <leaf> --prompt-file -` says what to tell it, and
`showrunner resume <leaf> --dry-run` shows the command.

A resume that launches its Crawler ends any park on the leaf, whatever kind it was (plain,
watcher or deadline): the claim names the new process and the park is cleared in the same write,
so `waiting`, `status` and `reconcile` read the Crawler as live. It prints one `unparked` line
naming the reason and watcher it cleared, and writes the same `leaf.unparked` event `unpark`
does, with `"how": "resumed"`. `relaunch` does the same. A `--dry-run` clears nothing and says
which park it would clear; a launch that fails leaves the park as it was; a first turn that fails
parks the leaf again with that failure as the reason. Once the park is gone, a resumed Crawler
that exits again is an ordinary dead claim, which `reap --apply` releases. On the br backend
there is no park to clear.

**A Crawler moves between plan and key funding by relaunch.**
`showrunner relaunch <leaf> --funding key --env-file <path>` and
`showrunner relaunch <leaf> --funding plan` stop the Crawler's live process with SIGTERM and
resume the same session in the same worktree, keeping its claim and room. A process that is still
alive after SIGTERM is never sent SIGKILL: relaunch refuses and changes nothing, so two writers
never share a tree. A Crawler that is not running is simply resumed on the new funding. The seat
check is `resume`'s, so a Crawler cannot relaunch itself or another Crawler.

The env-file holds `NAME=value` lines and may set only `ANTHROPIC_API_KEY`. It must be readable
by its owner alone (`chmod 600`); a group- or world-readable file is refused with the reason. It
is read at every launch, and only its path is recorded. The key is never put in argv, the
campaign record, graph events, the journal or any output. Key funding also sets
`SRCODE_KEY_SESSION` to the Crawler's own session id, which is the session a key-funded check
compares against. Plan funding removes `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and
`SRCODE_KEY_SESSION`, including values the launcher inherited.

Every later `resume`, including the ones the waker and watchdog suggest, keeps the recorded
funding. If a key-funded Crawler's env-file is gone or loosened, `resume` refuses rather than
starting the session on the plan. `spawn --launch` starts a Crawler on `inherited` funding: the
launcher's environment, unchanged. The Crawler's `funding` (`plan`, `key` or `inherited`) and
`funding_changed_at` appear in the campaign record, `showrunner status --json` and
`showrunner show <leaf>`. Each change writes a `crawler.funding` event. The resumed session is
told that it was relaunched to change funding, and it is given the tool call that had not
returned when it was stopped, or told that none was in flight.
`showrunner relaunch <leaf> --funding plan --prompt "<text>"` (or
`showrunner relaunch <leaf> --funding plan --prompt-file -`) adds what to tell it after that
notice. `showrunner relaunch <leaf> --funding key --env-file <path> --dry-run` checks the
env-file and shows the command without signalling or starting anything.
`showrunner relaunch <leaf> --funding plan --session <id>` names the calling session for the
seat check when the caller's own cannot be found.

**What a compacted agent gets back.** An agent several compactions deep can lose which campaign
it is on and what verbs exist, and stop using the tool at all — doing the work by hand in a repo
carrying a live campaign. `whoami`, which runs on SessionStart — compaction included — carries the
campaign's *state* rather than the bare fact that one exists: how many leaves, how they split by
status, and how many are READY right now. It names the few verbs the session's seat uses most,
one line each with the purpose read off the argparse parser, and then the `guide --index --role
<role>` command that lists the rest: the worker index for a Crawler, the lead index for an
orchestrator or solo session. The full index is not printed, because the greeting is cached into
every request of every wired session. A seat that cannot be resolved gets every verb and is told
so. A role note is printed as written, followed by its size in bytes and the file it came from. When the binary the hook runs predates `--index`, the hook
says so and names the re-pin.

**Two shapes: startup and compact.** `whoami.sh` passes SessionStart's `source` as `whoami
--source`. On `compact` it prints the compact greeting: the same seat, campaign and ready-count,
ENFORCED/PUBLISHED lines, short verb list, guide pointer and role note, with the explanatory
prose the session read at startup said in one line each. Every other source (startup, resume,
clear, an unknown value or none) gets the startup greeting, so an unrecognized source fails open
to the longer one. The role note is re-printed after a compaction because it is the project's
rules and the session has just lost them; a role in `roles.json` that sets `"note_on_compact":
false` gets one line in its place naming the file and `showrunner whoami --note`, which prints
the note as written. A binary older than `--source` refuses the flag, and the hook then asks
again without it and gets the startup greeting.

**And `reach` names the mechanism at the moment of reach.** An agent that cannot remember a tool
does not stop working; it reaches for what it knows — `git worktree add`, a private todo list, a
note in a memory file — and each of those produces a plausible result, which is why nothing ever
objected. A PreToolUse hook reads the payload and, when it has something specific, says which
verb serves that intent. It is advice and never a refusal, because every reach it names is
legitimate somewhere and a gate that blocks a legitimate shape trains its own bypass. The one
place a reach is not legitimate is refused by a different hook: a `git worktree add` into
`worktree_root` is denied by the worktree guard, which names `showrunner spawn <leaf> --actor
<name>` without `--launch` instead (`SHOWRUNNER_HAND_WORKTREE=1` on the command lets one through).
The notice is silent otherwise, because a notice on every call is an alarm that is always on. Rules naming
game_loop's `harden` stay quiet in repos without game_loop, and every verb a rule names is
verified against the parser by the suite.

One rule names no verb. A Read, or a Bash `cat`/`sed`/`head`/`tail`, of a file inside another
session's tree under `worktree_root` loads that tree's CLAUDE.md and `.claude/rules/` into the
reader's context, and they are re-sent at every compaction. When the tree carries either on the path
to the file and the reader is not the Crawler that owns it, `reach` names the cheaper routes —
`git -C <main checkout> show <branch>:<path>`, `git diff HEAD...<branch>`, or asking that Crawler in
its room — once per tree per session, remembered in `.showrunner/reach-told.json`. A seat that
cannot be resolved is told. For this rule the hook's matcher includes `Read`, and `worktree
register` widens an existing registration that lacks it.

**And `wake-gate` says, once, that long work is about to start with nothing able to wake you back
to a goal.** With no mandate bound, `game_loop doorbell` answers "there is nothing to wake this
run FOR", so a wake arriving mid-run drops an agent into a prompt with a hole where the goal goes
and the run gets re-derived from scratch.

None of that information is missing elsewhere: the SessionStart banner prints `MANDATE: none
(Stop gate inert)` and `doorbell` explains the fix to anyone who runs it. Agents start unattended
runs unarmed anyway. That makes it a **delivery** problem rather than a documentation one —
session-start text is read once, before the agent knows the work ahead is long, and by then the
banner is far upstream. What works is speaking at the moment, so this speaks at the moment.

Bash only, since long unattended work is a process and an `Edit` is never what makes a session
unreachable for twenty minutes. Silent when a mandate is bound, when game_loop is absent, for
ordinary commands, and after the first telling in a session. Never refuses. A backgrounded call
counts because the caller *said* it outlives the turn; the patterns behind that are anchored on
runners rather than words like "test" that appear in ordinary prose, because a false positive
spends the attention the true ones depend on. Heredoc bodies and quoted text are ignored, so a
commit message that mentions `make` is prose, not a build. And `armed` reports **armed, unarmed, absent or
unknown** separately — a doorbell that could not be run says nothing about whether a goal is
bound, so it is never filed under "fine".

**A Crawler's tree can be sparse, and the cone can narrow the work but never the rails.** On a
monorepo, a campaign of full-tree worktrees can fill a disk. `showrunner spawn <leaf> --sparse app audio`,
or `sparse_by_label` in config, writes only those directories plus root files — before any file
lands, not afterwards. Every cone also carries `.claude/` and each tracked directory a registered
hook points into, derived from both settings layers; the tree is checked for them after checkout
and a gap refuses the spawn, because a hook whose file is missing fails open and silently. And for
**every** spawn, sparse or not, each registered hook must find the FILE it runs in the finished
tree — not merely its directory, because a project guard inside a harness directory the harness
installer does not provision arrives as a present directory and a missing gate — tracked or
untracked, or the spawn is refused. `doctor` reports existing trees with such a gap.
Declared paths outside the cone are warned at spawn and named in the brief. An `inject` entry
outside the cone is skipped and named in the spawn report: nothing in that tree can use it, and
the `.gitignore` covering it usually sits beside it, outside the cone too. The main checkout
stays full: git adds `extensions.worktreeConfig = true` to **that repository's own `.git/config`**
to keep the sparse setting per-worktree. That file is local and never committed, and your global
`~/.gitconfig` is not touched.

**A guard finds its project from its own location before it gives up.** `cwd` and
`CLAUDE_PROJECT_DIR` alone would let a tool call from a scratch directory with no harness variable
— including a raw `claude -p` — go unchecked while the hook answering it sits inside the project.
The fallback is a parameter only the guard verbs pass,
because a guard must answer about a call happening now while every other verb may refuse; making it
global would turn `ready` outside a repo into a quiet answer about showrunner's own checkout. A shim
genuinely outside any repo still fails open and still says so.

**A guard that fails open is COUNTED, not just announced.** When a guard cannot do its check —
no repo, unreadable config — it allows the call and prints a notice saying it did not check. That
notice alone is quiet: it arrives beside a *successful* tool result, which is the channel an agent
mid-task skims. Rewording it louder would treat a delivery problem as a copywriting problem. Every
fail-open appends to `.showrunner/fail-open.jsonl`, and
`doctor` reports how many calls went unchecked — a count is the fact a per-call banner cannot
carry, and `doctor` is read by somebody who has stopped to look. Both entrypoints record through
the same funnel, and an unparseable ledger reports UNKNOWN rather than none. Each row records WHY:
the guard, a cause (`binary-failed`, `no-repo`, `no-binary`, `bad-payload`, `raised`,
`degraded`), its evidence (the binary and its exit code, the first stderr line, or the
exception), and the cwd and `CLAUDE_PROJECT_DIR` it ran under. `doctor` groups the count by guard
and cause and shows each group's latest evidence, so "fix what degraded" has something to act on.

**The launch binary is configurable, and `doctor` resolves it.** `dispatch.claude_bin` defaults
to `claude` on PATH. On a machine whose only `claude` is bundled inside an editor extension —
not on PATH, no standalone install — every `spawn --launch` fails and the whole parallel lane is
unavailable, and a spawn discovers that only after it has created a worktree, a branch and a
claim. An unresolvable binary is therefore an ERROR from `doctor`, which is what that verb is for.

**A launch that fails parks the leaf rather than stranding it.** `spawn` records first and
starts second, which is the right order, and so it needs a compensating action. A failed start
would otherwise leave the leaf `in_progress`, claimed by the invoking shell's pid — gone seconds
later — so it would be out of `ready` and invisible to the only discovery surface. It is parked
with the launch error as its reason: it survives `reap`, stays visible, and its worktree is kept,
because that tree may hold the only copy of real work. Deliberately not a rollback — and
deliberately not a steer to `reap`, which can propose closing chat rooms belonging to another
agent's Crawlers, sweeping far wider than the failure.

**`doctor` prints the launch binary's version.** Beside the resolve check it runs
`<claude_bin> --version` and prints the answer. It does not compare that version with the
configured model; the CLI's own refusal is the authority on what it supports.

**`spawn --launch` and `resume` watch the first turn.** After starting the session they wait up
to `dispatch.first_turn_seconds` (default 5; 0 turns the watch off) for its session.log to grow
or its process to exit. A session that exits with an `API Error` (or another error marker) in its
log — a binary too old for the configured model, for one — has the line printed, the leaf parked
with it as the reason, and the command exits 2. The remedy it prints is `showrunner resume <id>`
alone, since `resume` ends the park when it launches. Output means it is producing; nothing within the
bound prints "still running", because a slow start is not a failure, and the caller is never held
past the bound.

**A Crawler whose process is gone while its leaf is still claimed EXITED WITHOUT CLOSING, and
is said so.** `status` marks the leaf `exited` rather than `claimed`, with its pid, how the run
ended, and the remedy `showrunner resume <id>`; it is not also steered to `reap`. How it ended
is the last `"type": "result"` line in its session.log (`terminal_reason` and `result`), which
`claude -p` writes when `dispatch.claude_args` asks for `--output-format json` or `stream-json`;
with plain-text output it is the log's last error line, and with neither it says "no result
line". An `api_error`, or a plain `API Error:` line, is called retryable. `reconcile` prints an
EXITED WITHOUT CLOSING line under the tree's verdict with the same reason and remedy, and a dead
holder is never folded into the harmless-drift summary line. The Crawler waker tells you, once
per exit (see below). A park excuses a dead holder only while the park counts: a watcher park
whose watcher is gone accounts for nobody, so a Crawler that exited under one is reported EXITED
WITHOUT CLOSING by `status`, `reconcile` and `waiting`, which names the dead watcher beside how the
run ended.

**Config is four layers, and only the middle one ships.** Each is overlaid on the one above:

| | |
|---|---|
| built-in defaults | the tool's own answer |
| `~/.config/showrunner/config.json` | **the user** — set once, applies to every repo on this machine |
| `.showrunner/config.json` | the project, tracked and shipped to every clone |
| `.showrunner/config.local.json` | **this machine**, untracked — an absolute path only you have |

Dicts merge key by key; **lists and scalars replace wholesale**, at every layer. So a
`dispatch.chat` you configured once at user level survives a project that sets only
`dispatch.default_model`, while a project's `lanes` replaces the user's entirely — half a lane
is a configuration nobody wrote. An empty value is a value: a project writing `"checks": []`
overrides a user-level list rather than inheriting it. `showrunner doctor` prints which
user-level file, if any, was merged, because a merged config cannot be asked where a value came
from.

**`doctor` also reports, per leaf key, which layer's value won and which was shadowed** —
naming the two files, and marking a shadowed *user-level* value distinctly rather than burying
it among `ok` lines. The limit: it reports at **leaf-value** granularity, not dict granularity.
A top-level key set in two layers with disjoint sub-keys — `dispatch.chat` at user level,
`dispatch.default_model` at project level, the exact pair above — is a merge, not a shadow, and
produces no line at all; only a dotted path whose own scalar-or-list value was actually replaced
by a lower layer counts as shadowed. It says nothing about a value that only ever existed at one
layer, and nothing about DEFAULTS, which is the tool's own answer rather than a file.

**The project beats the user — which is the opposite of `roles.json`,** the other file in that
same directory. The two are different kinds of thing: `roles.json` is *permission*, so it comes
from user level **only** — a project's `roles` and `seat_roles` are reported and ignored, because
a project that could add a role could grant the session editing it any seat; `config.json`
is *preference*, so the project wins, because a repo is the better authority on its own lanes,
checks and resources.

**Some keys are refused at user level**, loudly, naming the file: `project_name` (it feeds the
chat channel prefix and orchestrator identity — machine-wide, every repo would open rooms under
one prefix), `lock_root` (one absolute root shared by
unrelated repos makes them serialize against each other — a mutex that is quietly the wrong
one), and `graph.db` / `baseline`, which are one campaign's state and mean nothing machine-wide.

**The model is declared, observed, and compared — never enforced.** A lane names a model,
`spawn --launch` passes it, game_loop records what actually ran, and `showrunner reconcile`
reports a mismatch or a mid-run fallback. Nothing blocks: an Opus-priced Crawler doing Sonnet work
produces perfectly good output, which is exactly why nothing else notices and why it can run for a
week. A missing observation reads as UNKNOWN rather than as agreement.

**Collision prediction.** The graph answers "what is unblocked?" — a question about *dependencies*. It
models nothing about what two agents will *touch*. `showrunner plan` estimates each leaf's blast
radius and refuses to fan out two leaves whose estimates intersect. The estimate does not need to be
good, only conservative: a false collision costs one wave of latency, a missed one costs a merge
conflict in an unattended run with nobody watching. Shared surfaces (the one test file every change
touches) are configured as such and owed to serialized integration instead of blocking parallelism.

**...and it counts what is already running.** `plan` groups `ready` work, which is unblocked *and
unclaimed*, so a Crawler working right now is absent from the **input** and its files were never
considered occupied; `overlap` measures committed diffs, so a Crawler twenty minutes in with nothing
committed is not an in-flight branch by that definition — and a branch existing is not enough, since
it counts branches with commits. Between them, the whole working life of a Crawler up to its first
commit would be invisible. So `plan` reports live claims **beside** its waves (the grouping itself
ignores them, because "how would I group this if nothing were running" is a real question before a
campaign starts), and `showrunner spawn` refuses a leaf whose estimate collides with a live claim.
The refusal is overridden by naming what it overrides — `--despite-live <leaf>`, which must name
every colliding leaf — because a guard answered by a reflexive `--force` teaches every later session
to bypass it. It is an **estimate**, from declared paths and grepped symbols, and says so wherever it
is printed: `overlap` measures, this guesses about work that has produced nothing measurable yet.
Only firm evidence blocks — a path the brief names or declares, a file carrying a symbol it
backticks, a configured glob. A file reached only because it mentions a bare identifier from the
brief's prose is reported as prose-only overlap, because briefs in one campaign share boilerplate,
and a refusal that fires on every pair turns `--despite-live` into a reflex. The same holds for a
path most of the campaign's briefs name in prose, like a house line pointing at a rules file: it is
reported, not blocking. A path declared with `--path` always blocks, and a `--path` glob such as
`'mobile/**'` expands against the tracked files. A leaf with nothing firmer still blocks on those
matches, since they are its whole estimate. A leaf with no estimate at all collides with everything,
and the refusal says why: the declared path that matched no tracked file, or a directory its prose
names without backticks, which never counts.

**A leaf whose branch is never integrated cannot collide.** An A/B evaluation runs one task twice,
each arm on its own branch, and compares them; the briefs are near-identical by design, so every
pair "overlaps", and the overlap costs nothing because the branches never meet at merge.
`showrunner add <title> --no-integrate` marks such a leaf: the live-overlap refusal and `plan`
pass any pair that includes it, and `integrate` refuses to merge it.

**A base that is missing work the leaf depends on is REFUSED, not reported.** `spawn` cuts from
the primary checkout's HEAD unless told otherwise, and that default is invisible and
context-dependent: the identical command is right or wrong depending on where an unrelated checkout
happens to be pointing. Printing the base is not enough — a printed line arrives *after* the
worktree, branch, brief and claim exist, and under `--launch`, after the Crawler is already
running.

The failure is silent and plausible, which is what earns a refusal here. The worktree exists, the
branch exists, the code compiles, and every file the brief names is present — just older. A Crawler
that does not think to run `git log -1` finds the function it was sent to fix, finds it does not have
the problem described, and reports **premise refuted** with real evidence: every word true of the
tree it was given and false of the tree under review. That is the most expensive wrong answer this
tool can produce, because refuted is a legitimate close and reads as a successful run.

So `spawn` exits 3 before creating anything when a dependency's branch is definitely not an ancestor
of the base, overridden by `--despite-base <leaf>` naming which one — the same rule as
`--despite-live`. A dependency that *cannot* be checked stays a warning: refusing there would block
work on the strength of not having looked.

**The second arm needs no graph edge**, because the base a leaf depends on may be named only in
the *brief's prose*, which showrunner cannot read and must not pretend to. An **implicit** base is
refused whenever the checkout is not standing on the default branch: defaulting to HEAD "is
defensible for a leaf off `main`; it is wrong the moment a campaign has more than one branch in
flight." `--base HEAD` is the confirmation: the same commit the default would have used, differing
only in that somebody typed it — and showrunner tells the two apart, because a guard asking for a
decision has to be able to see one being made. A repo with no `origin/HEAD`, `main` or `master`,
or a detached HEAD, warns and allows: cannot-tell must not refuse. `showrunner show <leaf>` reports
`crawler_base` — what was asked for, the resolved sha, the branch.

**An implicit base on the default branch is refused when it is behind its upstream.** A working
checkout is routinely stale and dirty, so nobody pulls it for the agents, and a Crawler built on it
can conflict with, or undo, work that has already landed. `spawn` counts how far the base is behind
the last-fetched `origin/<default>` (it does not fetch, so the count is a floor) and refuses an
unnamed base that is behind, naming `--base origin/<default>`; `--base HEAD` acknowledges it.
`spawn.default_base` in config — `"origin/main"`, say — makes the upstream what an unnamed base
means, and that counts as a decision.

**A leaf's body is the text stored at `add` or the last `edit`, not the file it came from.** Lines
appended to a `--body-file` afterwards never reach the Crawler, so the file's path is remembered
and `spawn` refuses when it has drifted from the stored body.
`showrunner edit <leaf> --body-file <file>` stores the current file;
`showrunner spawn <leaf> --despite-stale-body` proceeds on the stored copy. `status` lists leaves
whose body file has drifted.

**`add` and `spawn` name the merged PRs of every issue a leaf body cites.** An issue left open for
a follow-up still reads as owed from its comments, while the PR that shipped it shows only in its
timeline. For each `#N` (the base remote's repo: the remote of `spawn.default_base`, else origin)
and `owner/repo#N`, one GitHub GraphQL call per repo reads the timeline's closing,
cross-referencing and connected PRs, and stderr gets one line per issue: the merged PRs by number
and title, `checked — no merged PR`, or `could NOT check` with the reason (gh missing or failing, a
remote not on GitHub, the time budget spent). When the look fails, the commits on
`<remote>/<default>` that mention `#N` are printed beside the failure, never in place of it. It
prints and never refuses. At most 10 issues are looked up and the rest are named as not checked;
each call has 15 seconds, and none starts after 30.

**A base can also be behind in the other direction: the default branch may have deleted what the
leaf is about to change.** An older base still has the file, so the Crawler changes it, tests it
green and closes — for code that no longer exists on the default branch. `spawn` compares each
declared leaf path between the base and `origin/<default>` (the local default branch when there is
no remote ref; it does not fetch) and refuses a path deleted there since their merge-base, naming
the commit, because its subject says whether the code moved or was removed.
`showrunner spawn <leaf> --despite-deleted <path>` accepts it, naming each path. A path merely
changed there is a note about a likely conflict, not a refusal. Both reach the brief.

**An owner agent is woken by GitHub, not by remembering to look.** `worktree register` wires a
Stop hook with `asyncRewake`, and the same on SessionStart (startup, resume), that, while the
session is idle, polls the repositories the `waker`
section of config names, through GraphQL because the REST budget is shared by every agent on the
machine, and wakes the session on a new issue or pull request, a comment, a review verdict or
inline review comment, and a merge, close or reopen, which arrive as no comment at all.
`waker.upstream` watches only the items one author opened on somebody else's repository. Each
poll is a probe and then a fetch. The probe asks every watched item, in every state, only for its
number, state and `updatedAt`. GitHub charges for the connection sizes a query asks for, not for
what it returns, so the probe is the cheap part. The fetch is one more query, for the comments
and reviews of the items that moved since they were last judged: new ones, or ones whose
`updatedAt` or state changed. A quiet poll sends the probe alone. Every kind of event above moves
`updatedAt`, as checked against GitHub. A review's move can land seconds after the review itself,
so an item updated within the last two minutes is fetched once more on the next poll. A moved
item the fetch does not return is logged `fetch-failed`, not judged, and fetched again on the
next poll. The probe and the fetch each fail closed: neither ever reports "nothing new" when it
could not read. A state saved before the probe existed fetches every item once, and the events it
has already seen keep that fetch from ringing again.
The agent's own writing is counted and never reported, and it is judged by `waker.signature` alone:
a comment, review or PR body whose last signature is that one, with or without Claude Code's
attribution line after it. Not by the account, which the agent shares with its maintainer and
perhaps with other agents, and not by the attribution line, which every Claude Code agent's PR
carries — so agents posting under one account must each configure a distinct signature, and with
none configured nothing counts as own writing and everything rings, saying why. Every decision
(rang, own, seen, older-than-window, fetch-failed) is logged with its reason to
`waker-decisions.jsonl` beside the waker's state, a bounded tail whose path `doctor` prints. Anything
whose author's login is not in `waker.trusted_logins` (compared ignoring case) is marked as a
claim to verify. Trust goes by login only, because a profile display name can be set by anyone; a
`waker.trusted_names` still in config loads, is not used, and is listed under `ignored`. It never runs
in a Crawler's worktree, and with nothing configured it exits at once. Each turn-end starts a
waker, so several can be alive at once; each event still rings once, because the newest waker owns
the watch and every poll compares against the saved state under a lock. A new waker sleeps only
what is left of `waker.poll_sec` since the last look, so an event that arrived during a long turn
rings when that turn ends, and turn-ends however frequent never look more than once per
`poll_sec`. A merge, close or reopen the agent made itself does not ring, and it is judged by
evidence, because a state change carries no signature. The first evidence is the session's own
transcript: a successful tool call that made that change to that item number in that repository,
dated at or up to `waker.own_state_window_sec` (default 120) seconds before it. The calls read are
`gh pr merge|close|reopen`, `gh issue close|reopen`, `gh api` with a mutating method on the item or
its `/merge`, and the GitHub MCP's `mergePullRequest` and `closePullRequest`. A `gh` call with no
`--repo` acts on the remote of the directory it ran in. The fallback is the item's newest comment
or review: own-signed and within that window of the change, on either side. With neither, the
change rings, and the decision log's reason names the call and its time, or says why each rule
found nothing. An issue GitHub closed because a pull request or commit said "Fixes #N" is judged
by that closer, read from the issue's closing event: it does not ring when the closing PR, or a
PR that carried the closing commit, was merged within the window of the close by a merge these
rules call the agent's own, or when the closing commit is the new tip of a successful `git push`
in the transcript to that repository, at or up to the window before the close. Only the tip
counts, because whether a commit lies inside a pushed range takes the repository's history, and
a `git push -q` prints no range at all; such a close falls back to the rules above. A closer by
anybody else, or none (closed by hand), rings, and the reason names the closer.
`showrunner waker --once` looks once and reports; `SHOWRUNNER_GH` names the `gh` binary when it
is not on PATH.

**`doctor` prints what the waker effectively watches**, after the user, project and local layers
merge: the repos, the upstream searches, the signature (or "none: everything rings, and the wake
text says so"), the trust sets, `poll_sec` and `budget_sec`, each with the layer and file it came
from (`default` when no file sets it, and for a zero `poll_sec` or `budget_sec`, which the waker
replaces with the built-in value). An entry the waker drops as malformed is a `warn`, not shown
as watched. With no `waker.repos` or `waker.upstream` in any layer it reads "inert: no waker
config". The decision log line says "not written yet" in one of two ways. When there is no look
on record, it says no look has been recorded. When the state shows a look, it says how long ago
that look was: only a judged event is logged, so a waker watching a quiet repo writes no log.
`showrunner waker --show` prints the same watch without the rest of doctor, and
`waker --show --json` prints it as JSON for a host to parse. The schema is
`showrunner.waker-watch/1`, and every key is always present: `schema`, `state`
(`watching`|`inert`), `inert_reason`, `repos`, `upstream` (`[{repo, author}]`), `signature`,
`signature_note`, `trusted_logins`, `poll_sec`, `budget_sec`,
`ignored` (`[{key, value, why}]`), `source` (`{<key>: {layer, path}}` for the six watch keys,
layer one of `user`|`project`|`local`|`default`), `state_dir` and `decisions_log`. `--show` never
looks at GitHub.

**A wake that never became a turn is reported at the next session start.** Both wakers exit
after ringing, and the next one starts only when a turn ends, so a ring the host never delivers
(the hosting `claude` process gone or restarted) leaves nothing watching. Each ring is therefore
recorded in the waker's state, under the lock that advances it, with its time, its text and the
events it covered. At SessionStart (startup, resume and compaction) `whoami.sh` runs
`showrunner waker --session-start`, which reports any ring with no turn-end stamp after it in
`hook-heartbeat.jsonl` (a stamp in the same second does not count as after it), as "GitHub
activity rang at <time> but no turn followed", or the same for the Crawler waker. It marks each
one reported, so it is reported once. It then looks at GitHub once, through the waker's locked
compare-and-advance with a 5-second timeout, and reports what arrived since in the same block,
recorded as seen so the next waker does not ring it again. A look that fails or times out says
so and is never "nothing new". The report reaches the agent with its first turn, since a
SessionStart hook cannot start one, and the waker starts again when that turn ends. Neither
check runs in a Crawler's worktree, and with no ring and no `waker` configured nothing is
printed. `SHOWRUNNER_LOSTRING=off` turns the check off, for a harness that drives the hook against
a real checkout and must neither call GitHub nor mark that checkout's rings reported.

**While the session is idle the two wakers cover each other, so a dropped ring is late, not
lost.** The host sometimes drops an asyncRewake wake with no restart and no SessionStart after
it, and the session just stays idle. So each waker watches the other's recorded rings. A ring
counts as dropped when `waker_cover.window_sec` (default 60) has passed since it, no turn-end stamp
of its waker came after it, and the session's transcript has not been written since. A delivered
wake is written to the transcript at once, so a turn still running is not mistaken for a drop.
The host hands each hook the transcript path on stdin; without one the heartbeat is the only
guard. For a dropped ring the other waker rings once ("The GitHub waker rang at <time> and no
turn followed: <its text>"), marks it `covered` so it is never rung a third time, and exits, as
any ring does. It also logs a `covered-dropped-ring` line with both times to
`waker-decisions.jsonl`, so the host's drop rate can be read from the record. A ring a turn
followed is marked `delivered` and never rung. SessionStart does not report a covered ring again.
It reports the cover ring, which is recorded as a ring of the covering waker, if that one was
dropped too. While a GitHub waker runs, the Crawler waker stays alive with no Crawlers to
watch: it idles on a stat per `crawler_waker.poll_sec` and does not read the campaign. It covers
a GitHub ring within one of those polls after the window, and the GitHub waker covers a Crawler
ring at its own `waker.poll_sec`, so neither costs more while idle. Cover needs both wakers. With
no `waker` configured, or with `crawler_waker.enabled` false, the remaining waker's drops are
reported only at SessionStart. A cover ring can itself be dropped, and then SessionStart reports
it. `waker_cover.enabled: false` turns cover off.

**A waker serves one host, and stops when that host is gone.** A waker is a child of the
`claude` process whose turn end or session start launched it, and it outlives that process: when
the host is replaced (an app that resumes the session under a new `claude -p`) the old waker is
reparented to launchd. So each waker records its host at start, as the pid and that process's
start time (a recycled pid with another start time counts as gone). It checks the host at every
poll, and again under the lock just before it rings or covers. With the host gone it exits 0
having rung nothing, advanced nothing and given up the watch, and logs one `host-gone` line
(`host_pid`, `by`, where it checked) to `waker-decisions.jsonl`. A waker that cannot tell keeps
working. Every ring records `host` and `waker_started`. At SessionStart `whoami.sh` hands
`waker --session-start` the session's transcript (`SHOWRUNNER_TRANSCRIPT`). A ring counts as
rung under a host that had already gone when, in that transcript, a `SessionStart:startup` or
`resume` came after its waker started and before the ring, and the transcript does not hold the
wake's text. With the transcript, a ring counts as heard only when an entry dated at or after it
carries its text: the user entry a delivered wake becomes, or the `queued_command` attachment of
one that arrived during a turn. A later turn end is not enough, because a turn the user started
ends after a dropped ring too. The turn-end rule above applies only with no readable transcript. Its waker's start is the recorded `waker_started`, or for an older ring that waker's
last turn-end stamp. A ring whose recorded host is still running never counts. Such a ring is
reported once, whatever it was marked, with the events it marked seen ("GitHub activity rang at
<time> under a host that had already gone ... It marked these seen, so no later look rang them:
<events>"). A cover ring quoting it is not repeated. An unreadable transcript is said, not read
as no host change. The SessionStart registration of the GitHub waker watches a resumed session
before its first turn ends. Measured on Claude Code 2.1.322 under `claude -p` stream-json, an
asyncRewake SessionStart hook does not hold startup, and its exit 2 starts a turn. Its heartbeat
stamp is `github-waker-start`, which is not read as a turn end.

**A second spawn of a leaf a live process holds is refused before anything is created**, naming
the holder's pid and tree. And the "worktree path already exists" refusal, whose way out is to
remove the tree, checks the campaign record first: when a live Crawler stands in that tree it
says so and prints no removal commands, because an empty `git status` there means only that the
Crawler has not committed yet.

**A window reload does not cost the seat.** Reloading a VS Code window restarts the extension
host under a new pid, so the recorded holder is dead, the lock correctly reports STALE, and the
resolver correctly skips it — every step right and the outcome useless, because the same logical
session comes back and cannot see its own seat, and would re-claim on every reload.

The two facts age differently, which is what makes it decidable: the Claude session id is
unchanged across a reload while the pid is not. So a seat whose **session matches** and whose
**pid is gone** is rebound, and the announcement SAYS a reload happened — a silent re-seat is
indistinguishable from never having lost it, and the caller may owe setup it did the first time.

Three answers, not two. A pid that is **still alive** is never displaced: two live processes under
one session id is what `claude --resume` produces, and both resolve to the seat because the
session is the unit of identity — what does not happen is the pid moving. An **empty** session id
matches nothing on either side, or any unidentified session would inherit any unidentified seat —
and that holds everywhere a session is compared (seats, lease ownership, releases, mapped seats),
through one function. A
**different** session inherits nothing however dead the pid. The id itself is discovered from the
environment rather than demanded as a flag, because a mechanism nobody should have to think about
must not require knowing about it.

**Claims carry liveness.** A claim records the owning PID and a boot token. Without that, a Crawler
that dies leaves its leaf claimed forever — `ready` means unblocked *and unclaimed*, so the work
silently leaves the queue, `ready` goes dry, and the loop terminates **reporting success** on work
nobody did. `showrunner reap` reclaims loudly and is dry-run by default; an abandoned worktree may
hold the only copy of real work, so it is surfaced, never deleted. A *parked* Crawler — at a usage limit,
or after a failed first turn — is not dead and its claim survives; `waiting` and `reconcile` state
the reason its park recorded.

**Integration means green on the merged result.** Green on a branch is evidence about a trunk that no
longer exists once the second branch lands — two Crawlers adding an entry to the same dispatch table
touch different lines and still break the trunk. Merges are serial, checks re-run after each, and the
run stops and rewinds on the first failure rather than stacking onto a broken trunk. The criterion is
**no *new* failures versus a recorded baseline**, never "all green": a repo with pre-existing failures
cannot satisfy "all green", so that version of the gate gets switched off on contact with reality.

**showrunner greets its own sessions.** A guard that reads only showrunner's own state sees a
session that never registered as holding no lease and being no Crawler, and correctly exits 0
while it works — so a repo can have showrunner installed, wired and carrying a campaign while every
worker session goes around it. `showrunner whoami` fires on **SessionStart**, whose `compact` source re-announces it, in the compact shape, after every
compaction, and says what this session IS. The compaction is the point: a rule that survives only
until the next compaction is a rule for the first hour.

The seat is **derived, never declared** — a linked worktree is a CRAWLER, the main checkout of a
repo carrying a campaign is the ORCHESTRATOR, no campaign is SOLO, and UNKNOWN is a real answer
announced as one. A seat kept in a one-word file is a claim that goes stale: a file that says
`worker`, written mid-run, lets every guard that reads it exit 0 for the rest of the run.

**The cheap dispatch path has a gate on it.** `spawn --launch` is the correct way to start a
Crawler; the competing path is one Bash line — a raw headless `claude` — which gets no worktree,
no lease, no claim a reaper can reclaim, no leaf-scoped stop gate and no room. `dispatch guard`
refuses it from a session whose role may not create one. It matches a dispatch, not a mention:
`claude` has to be the command word of a simple command (after a separator, an env assignment, a
wrapper like `nohup` or `env`, a group, `$(…)`, or inside `bash -c`) with `-p`/`--print` among
that command's own arguments. The word in a heredoc, a commit message or a grep pattern, next to
some other command's `-p`, is allowed. Registered on **Bash**, which is the
mechanism actually used: a matcher on `Agent` guards only the in-process subagent tool and sees
none of the real dispatches.

**A hook is only as present as its registration — and an untracked registration does not cross
into a worktree.** `git worktree add` copies tracked files only, which is why the shim must be
either tracked or provisioned. The same is true of the settings file that *registers* it: without
it, a `--local` install would produce worktrees with no `.claude` directory at all, so every hook
showrunner owns would be absent from every Crawler while the main checkout reported them all
registered and healthy. Provisioning the shim files is not enough; a provisioned shim nothing
registers never runs. `spawn` merges showrunner's own entries into the tree — merged, not copied,
because the file also carries your statusLine, permissions and unrelated hooks.

The ordering is the other half: Claude Code reads settings
at **startup**, so a hook registered after `spawn --launch` returns is not read by the Crawler
that spawn just started. If a guard of yours must be live for a Crawler's first tool call, it has
to be registered before the spawn — and in the tracked layer if you want git to carry it for you.

**A line that says ENFORCED has to be one showrunner refuses.** Not every policy line is:
`writes` is enforced only where a write guard covers Bash as well as the edit tools — one
registered for `Write|Edit|NotebookEdit` alone is walked past by a heredoc. Announcing enforcement you
do not perform is worse than announcing nothing: it is the sentence that stops somebody checking.

`may_create` is enforced at **both** paths — the sanctioned `spawn --launch` as well as the raw
`claude -p` the announcement steers you away from, from one shared function so the two cannot
disagree. `writes` is **ENFORCED** by showrunner's own write guard, which is **opt-in** —
`showrunner worktree register --write-guard` wires it on the edit tools AND Bash, and neither the
installer nor a plain `worktree register` does, because on a seat no role maps the fallback may
write nothing and an upgrade must never make a repo read-only. Once wired, it refuses a write the session's role does not permit, including a
heredoc, `sed -i`, `tee`, a redirection or inline `python3` that writes — the route a subagent
took around an Edit refusal. Until it is registered the line reads **PUBLISHED**, and `doctor`
says which. `showrunner write-guard --command "<bash>"` judges a command by hand.

**Roles are yours; showrunner checks the shape.** It never learns what a role *means* — the way
lane rules already work. It knows two acquisition modes, `claim` (a session takes an open seat,
exclusive, with pid+boot liveness) and `assign` (written by whoever created the session), and it
refuses a configuration that cannot resolve: a dangling `reports_to`, a cycle, an org with no
root, nothing claimable at all, or a fallback role that may create something. Definitions live at
a user-level path, because an in-repo config is writable by the very session it constrains.

**A seat with no role is a guard that gets routed around.** An unmapped Crawler resolves to the
fallback and runs under the fallback's policy *inside the worktree `spawn` has just made for it* —
with a deny-everything fallback, a leaf finishes only by routing its evidence around the write
guard with shell redirection. `seat_roles` maps a derived seat onto
one of your roles, `{"seat_roles": {"crawler": "worker", "solo": "worker"}}`, and the campaign
record is the assignment being read back: `spawn` names the tree's leaf before the session exists.
The keys are the derived seats — `crawler`, `orchestrator`, `solo` — and **`solo` is how an
operator says a session is not doing campaign work**: in a checkout that carries a campaign,
`showrunner campaign use <a-new-name>` moves the seat to `solo`, and a `solo` mapping gives it a
writable role without touching the campaign's own seats. Permission is **user level ONLY**; a
project's `roles` and `seat_roles` are reported and ignored, because mapping a seat the user left
*unmapped*, or defining a claimable role in the repo and claiming it, would hand a session any
role in the catalog — and an operator who has mapped nothing has not consented to anything. Only a worktree the record NAMES resolves, so `git
worktree add` grants nothing, and **`orchestrator` ships unmapped on purpose**: standing in the
main checkout is a location, not a record, and authority by location is the failure this seam
exists to prevent. `doctor` refuses a seat mapped at a role nothing defines — that seat resolves to the
fallback, so one typo buys the whole write denial back and nothing else would have said so.

**Both acquisition modes need a path, or every session gets the fallback whatever its roles
say.** `assign` is read through `seat_roles`; `claim` is written by `role claim` — not the `claim`
verb, which claims a *leaf*.

```
showrunner role claim campaign-lead --who agent-a   # a role declaring acquire=claim
showrunner role roster                              # every seat, its state, its liveness basis
showrunner role release campaign-lead
```

A role declaring `assign` is refused here — its meaning is that whoever created the session
decided, so claiming it would be self-nomination into a seat the model says cannot be
self-nominated; `seat_roles`, or the `spawn --role` that dispatched it, is how that one is
obtained. **A claim's pid is discovered, not handed
over:** liveness is a pid plus a boot token, so a seat keyed to the short-lived process that made
the call reports success and reads STALE the instant that call returns, and `whoami` announces the
fallback again. `lock acquire` warns about exactly this. A pid that cannot be resolved is refused rather than recorded, because a claim
with no liveness is not a weaker claim — it is a lock nothing can ever reclaim.

**One role per session per campaign; the holder relabels in place.** A second `role claim` from a
session that already holds a role in this campaign is refused. The same role in another campaign
is fine, because capacity is counted per campaign. `role claim <role> --who <name>` from the
holder changes the label and keeps the seat (`RELABELED`). `--who` labels a seat for the roster,
and `spawn --actor` names a Crawler's worktree and branch. The two are independent.

**`role roster` lists every role that applies here, held or not.** Each row gives the capacity
and its scope (`1 per campaign`), the campaign, whether it is the lead role for this repo or
campaign, each holder with who and session, and `held by you`. An open seat says so, and roles
scoped elsewhere are counted, not dropped. `role roster --all` emits the rows as JSON.

**SEAT vs ROLE.** The seat is where a session stands, derived and never chosen: `crawler`,
`orchestrator` (the main checkout of a campaign with recorded Crawlers), or `solo` (the main
checkout, no campaign started; `campaign show` says `none started`). The role is what it may do.
A seat never grants a role. A session holds none until it claims or is assigned one, and the
banner says what to do from each seat. The orchestrator seat is shown the exact claim command for
the lead role here. A solo session is told that holding nothing is fine until there is parallel
work, and that the first `add` starts a campaign. The `seat_roles` remedy is offered only where no
claimable role applies. A slim lead role (`writes` limited to `docs/**`, `tool/**`,
`.showrunner/**`, `.game_loop/**`, `*.md`) still reads, diffs, runs the suite, integrates and
writes its release note. It is refused feature code in main and in every Crawler's tree. An
owner who wants feature code written dispatches it. A feature-code merge conflict goes back to a
Crawler, and `integrate` prints that `NEXT:` step.

**`lead_for` names the lead role.** It goes in the user roles file, and a project config cannot
scope a role. Each entry is one of:

- `"*"`: the default lead. Only one role may carry it.
- a repo path: that repo's lead.
- `"path#campaign"`: the lead of that one campaign. `"path#"` names the repo-wide campaign.

The most specific entry wins. A tie is reported as TIED, never picked silently. The repo is
matched on its common git dir, so the lead survives a linked worktree. A `lead_for` role must be
`claim`, and outside the places it names, `role claim` refuses it.

```json
{"roles": {"owner":    {"acquire": "claim", "lead_for": ["*"], "may_create": ["worker"]},
           "web-lead": {"acquire": "claim", "lead_for": ["/src/app#web"], "may_create": ["worker"]},
           "worker":   {"acquire": "assign", "reports_to": "owner"}}}
```

**A Crawler can lead a campaign of its own.** `spawn <leaf> --role <role>` records an `assign`
role in the Crawler's entry. The dispatcher's `may_create` must name that role, at every tier. A
recorded Crawler cannot `role claim`.

The campaign it leads is derived as `<parent>/<leaf>`. `whoami` prints `your leaf: X in P` and
`you lead: P/X`:

- The lead verbs resolve to the sub-campaign: `add`, `spawn`, `ready`, `status`, `reconcile`,
  `integrate`, `plan`, `dep`, `list`, `edit`, `resume`, and `role claim`/`release`/`roster`.
- `close`, `park` and its own-leaf verbs resolve to the parent.
- `SHOWRUNNER_CAMPAIGN` is only an explicit override, and a launched Crawler does not inherit it.

Its children branch from the Crawler's branch, and its `integrate` merges into that branch, never
main. Main gets the work only when the parent integrates the Crawler. The parent's `reconcile`
and `gc` leave the child's leaves alone. The Crawler's `close` is refused (exit 3) while a child
has not reached its branch, and `--leave-children` closes anyway with a warning naming each
child.

**A guard cannot consume prose.** A hook author who needs the resolved role and can only read
prose reimplements the resolver — and a copy drifts: a copy that does not resolve through
`seat_roles` enforces the deny-everything fallback while the announcement names another role. `showrunner whoami --porcelain` emits
the seat, the resolved role, how it resolved, the `writes`/`may_create`/`reports_to` a guard
enforces, and a Crawler's `scratch` path — found by session when asked from outside its tree, so a
guard judging a write by the target's tree can still allow it. `whoami` renders that same dict, so the two cannot disagree. Branch on `enforced`; a null
`role` is not "no restriction", and the porcelain exits non-zero if it could not resolve so a
parser can fail closed.

**A campaign is smaller than a repo.** The natural unit of a body of work is often a story, and
the handoff a showrunner charges is only paid for by the parallelism it buys — so several
campaigns in one checkout is the ordinary case. `SHOWRUNNER_CAMPAIGN` scopes graph, record, events
and scratch. **Locks deliberately do not follow it:** a lock names a physical resource shared by
the machine, so two campaigns flashing the same TV must serialize against each other.

**Many agents in one repo: `showrunner campaign use <name>`.** It binds THIS session, so each
agent resolves its own campaign — including from its hooks, which is the part nothing else could
do. Nothing shared is written, so two agents in one monorepo can each hold `campaign-lead` in
their own campaign without colliding.

```bash
showrunner campaign use my-campaign   # bind this session
showrunner campaign show              # what this session resolves, and what named it
showrunner campaign show --json       # the same facts as one JSON object, for a program
showrunner campaign use --repo-wide   # bind the unnamed repo-wide campaign
showrunner campaign clear             # unbind (falls back to the checkout default, which is
                                      # NOT the same as --repo-wide)
```

**A program reads `campaign show --json`, never the text.** It prints one object and nothing
else on stdout; the text's wording is for people and may change.

| field | value |
|---|---|
| `campaign` | the resolved name, or `null` for the repo-wide one |
| `default` | `true` exactly when `campaign` is `null` |
| `started` | the campaign has a leaf or a recorded Crawler — the same test as the text's `none started` |
| `named_by` | the layer that named it: `explicit`, `environment`, `session`, `config`, or `null` when nothing did |
| `you_lead` | the next-tier sub-campaign this session leads as a recorded Crawler (`<parent>/<leaf>`), else `null` — NOT the session's role; always `null` in a main checkout, even for the session holding the lead role |
| `role` | the role this session holds here: `{"name", "source", "slot", "who", "lead"}`, or `null` when it holds no claim and has no assigned role, or has no session id (then `bound_known` is `false`) |
| `role.source` | `"claim"` — a `role claim` it holds in this campaign, decided as `role roster`'s "held by you", with its `slot` and `--who`; `"assigned"` — a recorded Crawler's role from its campaign record, reported in the sub-campaign it leads, with `slot` and `who` `null` |
| `role.lead` | `true` when that role is the lead role here — the roster's `LEAD` marker, from `lead_for` |
| `session` | the session id looked up, or `null` when there is none |
| `bound` | this session's binding: a name, `""` for a deliberate repo-wide binding, `null` for none |
| `bound_known` | `false` when there was no session id to look up, so `bound: null` means "could not look" |
| `orchestrator_identity` | the chat identity `spawn` joins Crawler rooms under, honouring `dispatch.chat.identity` and `chat.channel_prefix` — use it rather than rebuilding it |

Resolution is **explicit argument > environment > this session's binding > checkout config**. A
Crawler dispatched with `SHOWRUNNER_CAMPAIGN` set therefore keeps the campaign it was dispatched
into, whatever anybody binds afterwards.

**`spawn --launch` binds each Crawler's own session to the campaign that placed it**, so the
Crawler resolves the campaign whose record names its worktree rather than the repo-wide one, which
would deny it every write inside its own tree.

**`campaign` in `.showrunner/config.local.json` is the checkout's default**, for a checkout that
works one named campaign. Hooks are spawned with the *session's* environment, not the shell where
you typed `export`, so the environment alone cannot name a campaign for them — `campaign use`
(per session) or this default (per checkout) can. The environment still wins where it is set.

```json
{ "campaign": "my-campaign" }
```

**A run that could not measure anything is not a degraded comparison.** `check` does not let
reduced resolution read as a clean comparison, nor *no* resolution read as reduced. A suite that could not reach the world did not measure anything, and its failure count
carries no information — so a VOID run exits **3**, distinct from 2, because "your code broke" and
"nothing was measured" must not be the same number.

**showrunner runs a pinned copy of itself.** It develops itself, so its guards run the very code
being edited — and one syntax error under `lib/showrunner/` kills every verb at import, which would
leave the worktree guard exiting 1 with empty stdout: neither a refusal nor an announcement, so editing
the tool would silently disarm it. The hooks resolve a gitignored `.showrunner_self` pin first, so the
plumbing runs code a mid-edit cannot break, and `doctor` says how far behind that pin has drifted.

## Lanes

| Lane | Runs | Parallel? |
|------|------|-----------|
| **Headless** | tests, backend, pure logic, analyze | ✅ one worktree Crawler per ready leaf, in collision-free waves |
| **Serialized** | anything touching a single-consumer resource | ❌ one at a time, behind the named lock |
| **Orchestration** | showrunner itself: graph, routing, review gates, integration | single |

Routing is config, and **conservative by default**: an unmatched leaf serializes and says so out loud.
The costs are not symmetric — a wrongly-headless leaf collides on a single-consumer resource hours in
with nobody watching; a wrongly-serialized leaf just runs slower. Every decision is logged with the
rule that produced it, so a wrong route is diagnosable after the fact rather than re-derived from
behaviour. A rule's `match` names `labels`, `title` and/or `paths` (regexes; every field it names
must hit, and any pattern within a field may), so work is routed by the files it touches with a
`paths` match — showrunner itself knows nothing about what a file contains. `add` prints the lane,
resource and rule it routed each leaf to.

## What a Crawler actually gets

`showrunner spawn` creates all of it and refuses if any of it is unsafe:

- **A worktree inside the repo** (`.worktrees/<crawler>/`, gitignored by showrunner itself). The
  sibling-directory instinct is wrong: a Crawler's own write guard treats everything outside the
  project as read-only, so a sibling worktree is a workspace it is structurally forbidden to work in.
  Inside also means each Crawler gets its own copy of the harness — **a Crawler editing the guard can
  only brick itself**, not the whole party. Some test runners skip dot-directories when they look
  for packages (Dart's `sip test` is one), so a Crawler under `.worktrees/` can silently run zero
  tests; set `worktree_root` to a visible directory such as `worktrees` in a repo whose runner does.
- **Optionally, a sparse tree** — only the directories its leaf needs (`--sparse`, or
  `sparse_by_label`), with `.claude/` and every hook directory always included.
- **Its own scratch directory**, in the **main checkout** rather than the worktree, because it must
  outlive the tree: `gc` treats a dead Crawler's scratch as possibly the only copy of real work. A
  write guard that judges a path by the TREE it is in would read it as the main checkout, so a
  directory inside a Crawler's recorded scratch resolves to THAT Crawler's seat — the record names
  it exactly as it names the worktree, and nothing else under the scratch root does. game_loop's
  write guard reaches the main checkout from a tree only through its same-repository rule, which
  stops at a nested git repository, so spawn also writes exactly this one path into the tree's
  gitignored `.game_loop/config.local.json` as `allow_write_roots` and reports it as
  `scratch write root:`. A clone or throwaway repo in the Crawler's own scratch can then be written
  and removed; one in a sibling's scratch still cannot. Nothing else from the main checkout's
  `config.local.json` reaches the tree, so a waiting probe armed there stays the main checkout's.
  The tree check reads that one entry as clean, and any other difference in the file still reports
  notes-drifted. game_loop's own `local_override.keys` judges it when the porcelain carries one: the
  tree may add only that entry to `allow_write_roots`, and may lack main's keys but hold none main
  lacks. An older game_loop names only the file, so the tree's file is recomputed instead, and the
  check's line says which judged it. A key the tree holds with main's exact value is not in that
  list, because it is the same policy. A drifted harness script beside the entry is never excused.
- **Its PR, standing, when the campaign declares it.** A human writes
  `dispatch.crawler_standing_writes` in the project's `.showrunner/config.json`, in the shape of
  game_loop's `gh_standing_writes`: `{"owner/name": ["pr create"]}`. spawn copies it into the tree's
  `.game_loop/config.local.json` as `gh_standing_writes` and reports it as `standing writes:`, so
  the Crawler opens its PR with no authorize and is still refused on any other repo. It is read
  from the main checkout's project file only. spawn refuses, with the reason and before creating
  anything, when the value is set or changed in a user or local layer, names any repo but the
  campaign's own GitHub remote, or holds a grant game_loop's `gh_standing_policy` rejects (that
  check is game_loop's own, asked of it). `doctor` names the allowance, or the refusal. With none
  declared the tree's file is unchanged. The tree check excuses `gh_standing_writes` only when it
  equals the declared allowance. Posting in the Crawler's own room needs no seeding: game_loop allows
  `mcp__llm_chat__say` in every project as a built-in standing write, in every room. A long close
  reason still goes on
  stdin instead (`--reason-file -`), so no file needs writing at all. Two Crawlers reaching for
  `commitmsg.txt` in one shared temp dir means one can commit the other's commit message onto its
  own changes — a real commit, a plausible message, describing work it does not contain, every gate
  green. Crawlers are the same model solving similar tasks from similar
  prompts, so they converge on the same obvious filename far more often than independent actors would.
  Only its own dir is its to delete: a Crawler's `rm`, `mv`, `find -delete` or `git clean -x`
  aimed at other campaign scratch — a sibling's, or the lead's briefs and recordings — is refused
  by the worktree guard. That is a refusal on USE (the path is the destroyed operand), so a path
  merely mentioned in a command is still only reported.
- **The gitignored files the build actually needs**, from an explicit configured list — symlinked
  where possible, added to the worktree's exclude file so `git add -A` cannot stage them, and verified
  after injection. A missing declared path **aborts the spawn**, because a Crawler that cannot reach a
  service will write the service up as broken in the same confident tone as a real finding.
- **An audit of what it still shares.** A worktree isolates tracked files and *nothing else* — not the
  harness's state directory, not lock paths, not caches, not anything resolved from an absolute path
  or from a hook's own script location. The brief names the shared-state case and says what to do
  instead, because `--no-verify` starts looking reasonable exactly when an agent is stuck under a
  mandate to finish.

## Design notes and the lead's ack

A Crawler can be asked to write down its design and get the lead's ack before it writes product
code. showrunner keeps the note's location, the ack, and one read-only question a tool can ask.
It does not decide what a note must contain.

**The note** lives at one fixed path per leaf: `<the Crawler's scratch dir>/design.md`. spawn's
brief names that path. showrunner does not check the note's headings or any other content: the
tool that gates on the ack decides what it requires and checks it itself, which is why `status`
returns the note's absolute path.

**The ack** is written from the lead's seat only:

```
showrunner design ack <leaf> [--who <name>]
showrunner design unack <leaf>
```

`design ack` is refused (exit 3) when there is no note at that path yet, and from a Crawler's seat:
a caller standing in any leaf's `claim_tree` or any recorded Crawler's worktree, or carrying the
session of any open claim (from `--session`, the session's own id, or `SHOWRUNNER_CRAWLER`). That
check holds with no roles configured. When roles are configured, the seat must also pass the check
`spawn --launch` uses: its role's `may_create` must allow dispatch. Run from a Crawler's
worktree, `design ack` resolves to the campaign that Crawler leads, and naming its own leaf there
is refused as well. The ack
records who, when, the session and the note's sha256 in the campaign record (`campaign.json`,
under `design_acks`), as a graph event (`design_acked`) and as a journal event (`design.acked`).
Editing the note afterwards withdraws the ack, because `status` compares hashes rather than
reading a flag. `design unack` removes it.

**The question** is read-only and takes no lock:

```
showrunner design status --tree <path> [--json]
```

It answers for the leaf whose OPEN claim owns the worktree containing `<path>`, matched the way
`stop-gate --tree` matches. With no `--tree` it uses `$GAME_LOOP_REPO`, then the working
directory, so a Crawler can ask from inside its own worktree.

| answer    | exit | when |
|-----------|------|------|
| `yes`     | 0    | an ack exists and the note's current sha256 equals the acked one |
| `no`      | 1    | no note yet; a note but no ack; or the note changed since the ack (the reason names both hashes) |
| `none`    | 3    | not a leaf's tree: the main checkout, the lead's tree, a worktree no open claim owns, a repo with no showrunner config. Said only after every campaign's graph was read |
| `unknown` | 4    | could not tell: an unreadable graph, a tree git cannot resolve, two open claims on one tree, any exception |

Exit 2 stays argparse's usage error, so no answer exits 2. It never crashes: every failure is
`unknown`, never `none`. A caller whose environment carries `SHOWRUNNER_CRAWLER` gets `unknown`
where it would otherwise get `none`, because a Crawler must not read as an ordinary session.

`--json` prints exactly four keys: `{"answer", "leaf", "note", "why"}`. `leaf` and `note` are
`null` when there is no owning leaf; `note` is the absolute path where the note goes, present even
before it exists.

**Finding the binary.** spawn exports `SHOWRUNNER_BIN` into each Crawler's environment: the
absolute path of the showrunner that spawned it, whenever that file is executable. A guard
running inside a Crawler calls `"$SHOWRUNNER_BIN" design status --tree "$PWD" --json` and needs
no PATH lookup.

## Integration commits and provenance

A provenance check that compares a commit's staged files against the set *this session* edited fires
on **every** integration commit an orchestrator makes, correctly by its own definition: the
integrating session never edits those files — Crawlers wrote them, in worktrees, and `git merge`
brought them in. Silence is the wrong fix; a warning that fires every time is one people learn to
scroll past, and then it stops working for the case it was built for.

```bash
showrunner integration-commit --crawler crawler-a --crawler crawler-b
```

The honest version is a **different question**: *does the staged set match the union of what the
merged Crawlers edited?* That is answerable, strictly more useful, and it catches the real
orchestration failure — a file appearing in an integration commit that **no Crawler ever touched**.

## Dogfooding: showrunner on its own issues

showrunner's own issues run through showrunner's own graph, and its hooks guard the sessions that
edit it (through the pinned copy above). Running it is what surfaces the second-order defects — a
fix that turns a loud failure into a silent one only shows up once the fix is running — so
`--launch` against a real repo is part of how this tool is tested, not an afterthought.

## Verifying it

```bash
python3 test/run.py            # CORE assertions — Python 3 + git, nothing else
python3 test/mutate.py         # which producers anything would NOTICE if they broke
python3 test/corpus.py         # the turn-end gates, measured against a real transcript
bash prototype/demo.sh         # the original shell POC; it prints its own pass/skip counts
```

`test/run.py` exits **3** — not 1 — when it did not run every group it defines. A suite that
skipped groups silently prints the same green line as one that ran them all, so "nothing ran"
and "something failed" are deliberately different codes.

The CORE half runs green on a clean clone with **zero setup**. Assertions that genuinely need external
tooling (`br`, `tmux`) **skip loudly, naming the missing dependency**, rather than failing obscurely —
a repo claiming a passing suite should ship one a stranger can run.

## Prototype

[`prototype/`](prototype/) holds the original shell proof-of-concept, kept for the record. The
primitives it proved now live in [`lib/showrunner/`](lib/showrunner/); see
[`prototype/README.md`](prototype/README.md) for what changed in the lift and why.

## Generic, not project-specific

Like `game_loop`, showrunner is generic; a project's specifics (which resources are single-consumer,
which verbs are "serialized," the graph location, the owed checks) are **config, not code** — see
[`.showrunner/config.json`](.showrunner/config.json) for this repo's own.

## Watching a campaign while it runs

`status` and `reconcile` answer *what is true now*. Neither answers *what just happened*, and a
viewer that polls a snapshot and diffs it invents transitions it never saw and misses any pair
that cancels out between polls. So every state change is appended to a journal, and one verb
streams it:

```bash
showrunner snapshot            # the whole world in one call and one instant
showrunner watch --follow      # then the deltas. One JSON object per line.
```

The two are a pair. An event saying `leaf.closed` is a **delta against a picture**, so a viewer
needs the picture first — and building it from `status` + `reconcile` + `waiting` + `plan` costs
four round trips and returns a composite of instants that never co-existed. They join on a
`cursor`: `snapshot`'s names the last event it could have seen, so `watch --since <that>` gives
exactly what is not already reflected, with no overlap and no gap. Each Crawler row carries its
merge state (`merged`, `content_in_base` for squash-merges, `landed_as` for a squash-merge the
base edited again, `branch_exists`, `integrated_via`, `leaf_status`), so a viewer can tell landed
work from work waiting on review; llms.txt says what each value means.

**A host that must not change the repo has a fixed set of verbs that write nothing**, `snapshot`,
`status` and `doctor` among them; llms.txt lists them under "Read-only verbs". `waiting` is the
exception by design: it records its verdict in `waiting.jsonl`, the evidence that the watchdog's
probe fires, so ask with `waiting --porcelain --no-record` to get the same answer without the
record.

```jsonc
{"kind":"leaf.claimed","seq":2,"leaf":"gh-15","actor":"crawler-a","instance":"/path/to/repo"}
{"type":"ready","replayed":2,"seq":2,"cursor":"fd4620f33271@2","project":"showrunner"}
{"type":"heartbeat","seq":2,"dropped":0,"unparseable":0}
```

Three properties, each with a reason:

- **A viewer asks the verb; it never reads `.showrunner/`.** The journal's name and layout are
  showrunner's business, and a consumer that reaches past the verb couples itself to a layout
  that is free to change.
- **Replay comes before follow.** Attaching to a running campaign is never a blank screen — and a
  blank screen cannot be told apart from a broken pipe.
- **A heartbeat, because the journal is sparse.** An orchestrator can integrate for twenty minutes
  without writing one event. A view built on the journal alone freezes exactly when the work is
  hardest, which is when someone is most likely watching it. The heartbeat also carries the count
  of events that could **not** be written and lines that could not be parsed, so "nothing is
  happening" and "I have not been able to see" stay different answers. A journal that cannot be
  read at all is a **refusal**, not an empty replay.
- **Refusals are events too.** `lock.refused` is what lets a view draw a *queue*; with only
  `lock.acquired` a contended resource and an idle one are the same picture — and the
  serialization point is the thing no single Crawler can observe, which is why showrunner owns it
  at all. It lists every holder of the pool in `holders` with the pool's `capacity`, beside
  `held_by`/`held_pid` (the first holder); the BLOCKED line names each holder too, because at
  capacity above 1 the first holder is not necessarily the one that frees first.
  `lock.reclaimed` stays distinct from `lock.released`: a reaper taking a resource off a dead
  holder is not the holder handing it back, and only one of them says something went wrong.

The cursor names the instance that minted it, and `--since` refuses one from a different
showrunner: a sequence number counts within one journal, and several showrunners in several repos
is the ordinary case. Design notes, and what a server built on this must not do with that cursor,
are in [`docs/plans/observability.md`](docs/plans/observability.md).

## Running more than one orchestrator

A graph that survives sessions is a graph more than one agent will open — several Claude Code
sessions driving one build is a supported shape, not an accident. The state showrunner shares
between them is protected:

| Shared state | The race | Protection |
|---|---|---|
| a leaf claim | check-then-write lets concurrent claims win the same leaf | one conditional `UPDATE` — exactly one winner (`python3 test/run.py`, group *More than one orchestrator may share this state*) |
| the campaign record | read-modify-write loses concurrent spawns | `flock` + write-then-rename — every spawn survives |
| the main checkout | two `integrate` runs rewinding each other | exclusive, and it **refuses** rather than queueing |

Take work with the primitive built for it, not by reading `ready` and claiming the first entry —
`ready` hands the same list to everyone who asks:

```bash
showrunner claim --next --actor crawler-a     # atomically take ANY free leaf; exit 1 when dry
```

Losing a race there is not an error: it means a sibling got there first, which is the system
working. Concurrent orchestrators against as many leaves each claim a distinct leaf and none of
them fails — asserted in the suite.

Two things stay deliberately single: **integration** (it merges, runs checks, and rewinds with
`git reset --hard`, so two at once would rewind each other's work) and any **single-consumer
resource** you have configured. Both refuse loudly instead of waiting silently, because a
multi-minute silent wait is indistinguishable from a hang.

`showrunner waiting` answers in three codes: **0** waiting, **1** not waiting, **3** a Crawler is
BLOCKED or STALLED — alive with a frozen transcript (the session file and every `*.jsonl` under
its `subagents/` folder, since a foreground subagent writes only there), wedged mid-tool-call or looping, reported
with how long it has been quiet and its last action, so a watchdog wired to `waiting` rings for a
stall with no cron of your own. That is the recomputable fact an idle watchdog needs, since it cannot see a subagent. A
Crawler refused at a turn-end is live and is deliberately counted as NEITHER waiting nor parked:
it is doing nothing, only a message restarts it, and calling that "waiting" would silence the
watchdog on the one run that needs it.

A lead can wait on something no Crawler runs, such as the next commit on `origin/main`. It claims
the leaf itself and parks it with the pid of the background process that will wake it:
`showrunner park <leaf> --reason "..." --watcher-pid <pid>`. `park` records that pid together with
its start time. `waiting` then counts the park, under `parked_leads`, only while a process with that
pid and that start time is running. A recycled pid does not count, and neither does the lead's own
claim pid, because the asking session is always alive. A lead park with no watcher, or with one
that has exited, does not count as waiting. It is listed under `unwatched_leads` with the reason,
so the lead can see why the watchdog still rings, and `park` says so when no watcher is given.

A lead waiting on a scheduled slot, such as a one-shot timer for a daily job, has no process to
watch between firings. It parks with a deadline instead: `showrunner park <leaf> --reason "..."
--until <when>`, where `<when>` is a duration (`30m`, `2h`, `1d`), a date (`2026-09-30`, meaning
the end of that day, or `2026-09-30T17:00`) or epoch seconds. `waiting` counts the park only
while the deadline is ahead, and reports its `until` and `seconds_left`. Once the deadline
passes, the park goes under `unwatched_leads` with the lapse as its reason, so a timer that
failed to fire makes the watchdog ring again. The deadline is self-declared, so `park` refuses
one further out than the config key `park.until_max_sec`, as well as one already past and a bare
small number such as `2`, which could mean minutes or days. Given both `--until` and
`--watcher-pid`, the park counts only while both hold: the watcher is alive and the deadline is
ahead. A deadline never masks a dead watcher, and it bounds a watcher that hangs.

A Crawler can wait the same way on its own background waiter, the process it started to wake it
on an outside event. It starts the waiter in the background, runs `showrunner park <leaf>
--reason "..." --watcher-pid <the waiter's pid>`, ends its turn, and runs `showrunner unpark
<leaf>` when the waiter wakes it. While that pid and start time are alive, `waiting` lists the
Crawler under `parked_crawlers` with its `watcher_pid`, and neither the inert-Crawler gate nor its
own `stop-gate` refuses. Once the waiter exits, the park no longer excuses it: a Crawler still
running is listed as BLOCKED with the dead watcher named, and its own turn-end is refused; one
whose process has exited too, without a stand-down, is listed as EXITED WITHOUT CLOSING, with the
dead watcher named and `showrunner resume <leaf>` as the remedy. `park` refuses the Crawler's
own claim pid and the calling session's pid. It also refuses `--until` on a Crawler's leaf, because
a Crawler waits on a process it started, not on a deadline it declares. A Crawler park without a
watcher is a usage-limit pause and is excused as before.

`unpark` keeps the claim's pid while that process is alive, whoever runs it. Only the claimant's
own session (same session id, or the claim's tree when no session id is known) may record its pid
in place of a dead one; a lead unparking a Crawler's leaf never puts its own pid on the claim.

Processes a dead Crawler left running in its worktree — a test runner, a build daemon — are found
by working directory and listed by `status` and `reconcile`. `gc` will not remove a tree with one
running in it, and `showrunner reap --apply` stops only those proven to be the Crawler's
(reparented to init and started after its dispatch); one merely sitting in the tree is reported.

BLOCKED has its own exit code so that the case a gate exists for never produces the same number as
an ordinary quiet campaign. Build on `--porcelain`: a verb whose finding, verdict and
status live on three channels gets integrated against incorrectly, and `waiting || exit 0` still
swallows the blocked case, because that idiom collapses every non-zero code.

**Arming that watchdog is a manual step, once per install.** Point it at
`.showrunner/hooks/waiting-probe.sh`, **not** at `showrunner waiting` directly — the probe maps
the three codes above onto the two-plus-unknown contract a watchdog expects, so a BLOCKED Crawler
reads as "not waiting" rather than as a broken probe, and it never answers "waiting" from inside a
worktree, where a Crawler would otherwise silence its own watchdog with a sibling's liveness.
`showrunner doctor` names the file and says whether it is armed.

**Waiting on your own Crawlers: `showrunner waiting --follow`, in the background.** It blocks
while the answer is "waiting" and exits with the answer a single call gives the moment that
changes: the Crawler closed or died (1), or it is BLOCKED or STALLED (3); `showrunner waiting --follow --interval 60` sets the seconds
between looks. Run it with your
harness's background-command facility and end the turn; its exit wakes the session. That is
the backstop for a spin-down notice that never lands and for a chat waker that died, because a
watchdog that checks once per turn-end goes quiet for as long as the answer is "waiting".

**An idle orchestrator is woken when a Crawler needs it, with nothing polling.** The Crawler
waker (`.showrunner/hooks/crawler-waker.sh`) is a Stop hook with `asyncRewake`, registered by
`init` and `worktree register`. The harness starts it after each of your turns, so a session
restart cannot kill it the way it kills a background poll, and it needs no mandate. Using
`waiting`'s own classification, it wakes you when a Crawler stays BLOCKED past the quiet window
(`crawler_waker.quiet_sec`, default 180 s), when game_loop stands down after repeated refusals
with the leaf still open, when a Crawler STALLS, when a Crawler CLOSES a leaf that is not yet
integrated, naming the close reason and `showrunner integrate --only <leaf>`, or when a launched
Crawler's process EXITS WITHOUT CLOSING its leaf. A dead process cannot post, so for an exit the
waker posts in the Crawler's room, as the Crawler: the leaf, how the run ended, and the
`showrunner resume <leaf>` to run. That message is the wake, as a close's is; with no room, or a
post that fails, it rings instead. Once per exit (pid and its start time), not per poll. A close your
turn-end already saw, one the Crawler's room announced, or one already integrated does not ring,
and each event rings once however many wakers are alive. It does not wake on the refusal itself, which
is the gate working: a refused Crawler usually acts again within a second and closes its leaf by
itself. The wake names the Crawler, its leaf, why, and the commands to look:
`showrunner status`, `showrunner show <leaf>`. A block already outstanding when your turn ended
does not wake you, and a Crawler released and refused again does. It is silent in a Crawler's
worktree, costs a stat per Crawler per poll while idle, and `doctor` says whether it is
registered and when it last rang. With no Crawler alive it stays only to cover a GitHub waker's
dropped ring (see the cross-cover paragraph above), and with none configured it exits.

**Orchestrating a campaign in another repo.** `spawn --launch` records the dispatching session on
the Crawler's entry and in a per-user index (`~/.config/showrunner/dispatched/<session>.json`).
That session's Crawler waker, running in its own checkout, watches those campaigns too, and its
wake commands start with `cd <repo> && SHOWRUNNER_CAMPAIGN=<campaign>`. After a launch, spawn
names what will wake you: the Crawler's room, or a registered Crawler waker. When nothing will,
because the session's checkout has no waker registered, or the session stands in a linked
worktree (a Crawler leading its own children), it prints `NOTHING WILL WAKE YOU` and the exact
`waiting --follow` command to run in the background. It reads the registration and does not
prove the harness fires it. `spawn --launch` and `resume` also re-seat a seat whose session id
matches and whose pid has died, so a host restart under the same session does not cost the seat.

It cannot arm it for you: a probe an agent can set is a watchdog an agent can switch off, and one
that always exits 0 reads as "always waiting". Until it is armed, an orchestrator that has
correctly dispatched a full wave looks exactly like one that fell asleep, gets rung, and
eventually pages you for a run that was behaving perfectly.

## What a Crawler's harness gets

A harness that resolves its commit gate **per tree** — the correct design, since what a change
owes is a fact about a tree — must refuse when the tree being committed carries no record. That
lands on the orchestrator, because `git worktree add` copies **tracked files only**: an untracked
harness never crosses, and the Crawler is denied its first commit.

The loud failure is the easy one. The quiet one is why `showrunner spawn` provisions the harness
itself rather than running its installer: an installer seeds user-owned files **only if absent**,
so a fresh install in a worktree yields a blank `verify.yaml` — **a commit gate that owes nothing
and reports success** — plus default invariants and default write roots. Nothing errors. The party
simply plays by two rule sets, and the weaker one is the one running unattended in N worktrees.

So showrunner prefers the harness's **own installer** when one is configured, because that is the
thing that knows how to provision a tree from a parent rather than from blank templates. Failing
that it copies the harness minus whatever it declares as runtime state — read from the harness's
*own* ignore file, because session state belongs to a session and must never be handed to a
Crawler.

It **never copies the hook-registration file**, because the installer *merges* its hooks, preserving the project's own statusLine, permissions and unrelated
hooks, and warning about a pre-existing non-harness hook on an event it manages — a stray Stop
hook from an older harness fights it over turn-ends and presents as "the orchestrator is
mysteriously flaky". A wholesale copy discards the settings and silently drops the warning.

And showrunner does **not** compare the rule files itself. It asks the harness, which answers
about its own trees: which files are rules, which are notes, and whether this tree matches its
parent. A list hardcoded here would drift — one that knows nothing of the harness's notes tier
cannot see a diverged ledger. A verdict of drifted or undetermined aborts the spawn; "could not
tell" and "matched" are never the same answer.

## Docs

- [`docs/DESIGN.md`](docs/DESIGN.md) — the design notes and what remains open.
- [`docs/BOUNDARY.md`](docs/BOUNDARY.md) — who owns what across showrunner and `game_loop`, the
  standing direction for cross-repo fixes, and what showrunner currently assumes about the layer
  below (with the line numbers it was verified against).
- [`llms.txt`](llms.txt) — the operational brief, if you are an agent.

Design records for things that are **built**, each stating which steps are not:

- [`docs/plans/worktree-lease.md`](docs/plans/worktree-lease.md) — one session per worktree,
  enforced by a lease and a PreToolUse guard rather than described by the campaign record. The
  guard denies, from a tracked shim, registered, with `doctor` checking all three. `worktree
  takeover` is the step that is not built.
- [`docs/plans/central-install.md`](docs/plans/central-install.md) — opt-in `install.sh --central`:
  one machine-wide copy of the code, every project keeping its own config. Works end to end and
  is reversible; `doctor`'s central checks and the campaign record's central SHA are not built,
  so a mid-campaign `self --pin` is invisible to a running campaign.
