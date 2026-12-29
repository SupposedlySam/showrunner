# Plan — Crawlers that run on Codex

**Status:** plan only. No code in `lib/showrunner` runs Codex. This page records how the public Codex
CLI behaves when a Crawler would use it, lists every place showrunner assumes Claude, and proposes
the seam and the leaves that would add a second provider.

**Measured on:** Codex CLI **0.180.0** (npm `@openai/codex`, native binary
`codex-darwin-arm64`), macOS arm64, Seatbelt sandbox. Every run had `CODEX_HOME` and `HOME`
inside a throwaway folder, a made-up model served on loopback by a fake Responses API, no
sign-in, no real key and no real model turn. Codex used a custom provider entry:

```toml
model = "gpt-5.5"
model_provider = "lab"
[model_providers.lab]
base_url = "http://127.0.0.1:<port>/v1"
wire_api = "responses"
env_key = "LAB_KEY"
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
```

**Read against:** the Codex source at tag `rust-v0.180.0` (commit `cc8ab2ea`). A row marked
**read** comes only from that source and was not run. A row marked **measured** was run as
described, and the quoted line is what Codex printed.

**Which showrunner the verb rows ran.** Rows V1–V9 and N1–N11 were measured on showrunner commit
`99a3edf`, where `session_pid` knew only Claude and a refused `ps` was a traceback. What showrunner
does today is in [section 2](#2-where-showrunner-assumes-claude); a row that differs says so.

**What a fake provider cannot show.** A signed-in account, a ChatGPT plan, real rate-limit values,
the server's own model catalog and the server's error texts all need a real sign-in. The list is
in [Confirmed only with a signed-in Codex](#confirmed-only-with-a-signed-in-codex).

---

## 1. What was measured

### 1.1 Session id and resume

| # | Command or setting | Deciding output | |
|---|---|---|---|
| S1 | `codex exec --json "<prompt>"` | The first stdout line is `{"type":"thread.started","thread_id":"<uuid v7>"}`, before `turn.started`. | measured |
| S2 | Choosing the id before launch | No CLI flag sets it. Only the Rust API (`with_thread_id_generator`) can. | read |
| S3 | Where the session is recorded | `CODEX_HOME/sessions/YYYY/MM/DD/rollout-<local time>-<thread id>.jsonl` | measured |
| S4 | `codex exec` exit code | rc 0 on a completed turn, rc 1 on a failed turn, rc -9 when killed. | measured |
| S5 | `codex exec` stderr | Always `Reading additional input from stdin. Close stdin to start the turn.`; launching with stdin from `/dev/null` starts the turn. | measured |
| S6 | `codex exec resume <id> "<msg>"`, no flags, from another cwd | The same `thread_id`, appended to the same rollout file. The command ran in the saved cwd, and the model was restored. | measured |
| S7 | The sandbox after S6, when the first turn was `-s workspace-write` | **Not restored.** `touch: second: Operation not permitted`. The rollout's `turn_context.sandbox_policy` is `{"type":"read-only"}`. | measured |
| S8 | `codex exec resume <id> -c sandbox_mode="workspace-write"` | `wrote`; turn_context `workspace-write` | measured |
| S9 | `codex exec -s workspace-write resume <id>` | `wrote`; turn_context `workspace-write` | measured |
| S10 | `codex exec resume <id> -s read-only` | rc 2 `error: unexpected argument '-s' found`. `-s` and `-C` go before `resume`; `-c` and `-m` may go after it. | measured |
| S11 | `codex exec -s read-only -C <main checkout> resume <id>` | The command ran in the main checkout and the write was denied. A resumed cwd follows the latest turn. | measured |
| S12 | `codex exec resume <id> -m <other model>` | A warning item: ``This session was recorded with model `gpt-5.5` but is resuming with `<other>` ``; the turn runs on the new model. | measured |

Rows S13–S18 use the narrow profile of section 1.3a. Each turn runs `git add -A && git commit` in the
worktree and writes a file in the Crawler's scratch.

| # | Command or setting | Deciding output | |
|---|---|---|---|
| S13 | `codex exec -s workspace-write -c default_permissions="narrow" -c approval_policy="never" -C <tree>`, and the same with `-c default_permissions` before `-s` | **`-s` wins in both orders.** The commit fails as in X3 and the scratch write prints `zsh:1: operation not permitted: <scratch>/…`. turn_context `active_permission_profile` is null and `sandbox_policy` names no extra writable roots. | measured |
| S14 | `codex exec -c default_permissions="narrow" -c approval_policy="never" -C <tree>`, no `-s` | Commit made, `SCRATCH_WROTE`, `CODEX_SANDBOX=seatbelt`. turn_context `active_permission_profile {"id":"narrow","extends":":workspace"}`, `sandbox_policy` `workspace-write` with the profile's six roots. | measured |
| S15 | `codex exec resume <id>` with no flags after S14 (the profiles are in `config.toml`, `default_permissions` came only from `-c`) | rc 1, stderr ``Error: config defines `[permissions]` profiles but does not set `default_permissions` ``. No turn runs. | measured |
| S16 | `codex exec resume <id> -c default_permissions="narrow" -c approval_policy="never"` after S14 | Commit made, `SCRATCH_WROTE`; the same thread id | measured |
| S17 | `codex exec -s workspace-write -c approval_policy="never" resume <id>` after S14 | The commit and the scratch write are both denied; turn_context `sandbox_policy` has no extra roots | measured |
| S18 | `default_permissions = "narrow"` and `approval_policy = "never"` at the top of the per-Crawler `config.toml`; bare `codex exec -C <tree>`, then bare `codex exec resume <id>` | Both turns: commit made, `SCRATCH_WROTE`, `active_permission_profile` `narrow`, six writable roots | measured |

### 1.2 Sandbox and approvals in a linked worktree

The setup is a git repo `main/` with a linked worktree `main/.worktrees/w`, Codex cwd = the worktree.

| # | Command or setting | Deciding output | |
|---|---|---|---|
| X1 | `codex exec` with no `-s` | read-only, approval `on-request`; exec rejects every escalation automatically. stderr: `This thread is configured to ask a human for approval. codex exec runs non-interactively and immediately rejects approval requests it receives.` | measured |
| X2 | `-s workspace-write`: write a file in the worktree | wrote | measured |
| X3 | `-s workspace-write`: `git commit` in the worktree | `Unable to create '<main>/.git/worktrees/w/index.lock': Operation not permitted` | measured |
| X4 | `-s workspace-write`: write into `<main>/.showrunner/` (scratch, locks) | `Operation not permitted` | measured |
| X5 | the same write with cwd = the main checkout | wrote. Only the cwd's tree is writable. | measured |
| X6 | `-s workspace-write`: `curl http://127.0.0.1:<port>` | rc 7 (connection refused by the sandbox) | measured |
| X7 | `--add-dir <main>/.git --add-dir <main>/.showrunner -c sandbox_workspace_write.network_access=true` | scratch, locks and loopback work; `git commit` still fails as in X3 | measured |
| X8 | `.git` inside a writable root | Read-only by default (with `.agents`, `.codex`, `.aws`); for a linked worktree both the `.git` pointer file and its gitdir are protected. | read |
| X9 | A permissions profile: `[permissions.crawler] extends=":workspace"` with write on `<main>/.git/worktrees/w`, `<main>/.git/objects`, `<main>/.git/refs`, `<main>/.git/logs` | **`git commit` succeeds.** A write to `packed-refs.lock` is still denied. | measured |
| X10 | Loopback in a profile | `[permissions.crawler.network] enabled=true` with `[permissions.crawler.network.domains] "127.0.0.1"="allow"` | measured |
| X11 | `--dangerously-bypass-approvals-and-sandbox` | No fence: every write and the network work, and `CODEX_SANDBOX` is unset. | measured |
| X12 | `ps` inside `-s workspace-write` | `zsh:1: operation not permitted: ps` | measured |
| X13 | `python3 -c 'os.kill(<codex pid>,0)'` in the sandbox | `PermissionError: [Errno 1] Operation not permitted` (the shell's own pid gives the same) | measured |
| X14 | `os.kill(<pid that does not exist>,0)` in the sandbox | `ProcessLookupError: [Errno 3] No such process`. Live and dead still differ. | measured |
| X15 | `sysctl` `KERN_PROC_PID` via ctypes, in the sandbox | rc 0, 648 bytes, `p_comm` "codex", `e_ppid` correct; for a dead pid rc 0, size 0 | measured |
| X16 | libproc `proc_pidinfo(PROC_PIDTBSDINFO)`, `proc_name`, `proc_pidpath`, in the sandbox | 136 bytes, ppid and comm "codex"; `proc_name` "codex"; the path ends in `aarch64-apple-darwin/bin/codex`; for a dead pid errno `No such process` | measured |
| X17 | Any showrunner command in the sandbox | stderr gains `python3: warning: confstr() failed with code 5: couldn't get path of DARWIN_USER_TEMP_DIR; using /tmp instead` | measured |

Rows X18–X21 ran with `codex sandbox -P <profile extending ":workspace"> -C <dir>`, outside any turn.

| # | Command | Deciding output | |
|---|---|---|---|
| X18 | `pgrep -P <own shell>` with a live child | `sysmon request failed with error: sysmond service not found`, `pgrep: Cannot get process list`, rc 3 | measured |
| X19 | libproc `proc_listchildpids(<own shell>)` and `proc_listpids(PROC_PPID_ONLY)`; sysctl `KERN_PROCARGS2` on the child | Both lists contain the child; `proc_listchildpids` returns a **count**, `proc_listpids` returns bytes. `KERN_PROCARGS2` rc 0, naming `/bin/sleep`. | measured |
| X20 | `lsof -d cwd -F pn -w` | rc 0, about as many processes as outside the sandbox | measured |
| X21 | `session_pid`; `claim`, `park` and `unpark` of a leaf, with `CODEX_THREAD_ID` set and no `CLAUDE_*` | The `codex` process, basis `ancestor-codex`; all three verbs succeed | measured |

### 1.3 showrunner verbs run from inside the sandbox

The setup is `showrunner init` in the throwaway main checkout, a user `roles.json` with `probe-lead`
(`acquire: claim`), and `SHOWRUNNER_SESSION` and `CLAUDE_CODE_SESSION_ID` set to a made-up id.
Each command is a separate command in the same `codex exec -s workspace-write` thread.

| # | Command | Deciding output | |
|---|---|---|---|
| V1 | `echo $PPID` | The native codex pid; zsh execs the last command, so a `python3` run last has codex as its parent. No sandbox process sits between them. | measured |
| V2 | cwd main: `showrunner role claim probe-lead --pid $PPID` | `CLAIMED probe-lead#0 (pid <codex> — liveness basis: supplied)`, rc 0 | measured |
| V3 | cwd main: `showrunner whoami` | `you are the SOLO here` … `role: probe-lead (claimed)`. The seat resolves by session id. | measured |
| V4 | cwd main: `showrunner role release probe-lead` | A traceback ending `PermissionError: [Errno 1] Operation not permitted: 'ps'` in `util.session_pid` through `util.run`, rc 1 | measured |
| V5 | cwd worktree: `showrunner role claim probe-lead --pid $PPID` | It never completed. Codex returned control to the model and the turn went on without it. The earlier seat's holder had exited, so the seat was stale. | measured |
| V5a | A cause that fits V5 | `locks.Lock.acquire` on a STALE lock does `rmtree(ignore_errors=True)` and retries with no pause and no deadline, so where the lock folder cannot be written it spins. Reproduced separately, without Codex (about 14,500 attempts in 5 s with `wait=0`); it matches what was seen but is not proven to be V5's cause. Today a stale lock that cannot be removed is refused with `Unwritable`, exit 2, and does not spin. | reproduced separately, not proven |
| V6 | cwd worktree: `showrunner whoami` | `you are the CRAWLER here` … `CLAIM IT: … role claim probe-lead` | measured |
| V7 | `python3 -c 'from showrunner.util import session_pid; session_pid()'` in the sandbox | The same `PermissionError … 'ps'` traceback | measured |
| V8 | the same with the sandbox off, Codex started from a Claude Code session | `session_pid` returned the **Claude Code process that launched Codex**, basis `ancestor-claude`, not Codex. `whoami` then said the seat `records pid <codex>, which is STILL ALIVE, and you are a different process`, and `role release` was refused with `not the lock owner`. | measured |
| V9 | `spawn --launch` starts the session with `start_new_session=True` and then exits | Once spawn's process exits, a launched session is reparented away from the orchestrator. V8 then applies only while `spawn` is still waiting on the first turn. | read (`dispatch.launch`) |

### 1.3a Writable roots for a Crawler in a linked worktree

A Crawler must write five things outside its own tree:

- the worktree's git directory, to commit;
- its scratch folder;
- the campaign record;
- the locks;
- llm_chat on loopback.

The setup: worktree `.worktrees/x` on branch `showrunner/x`, campaign `c`. Each command was run
with `codex sandbox -P <profile> -C <tree> -- sh -c '<command>'`, each profile extending `":workspace"`.

The **narrow** profile is the worktree's own tree plus:

```toml
[permissions.narrow.filesystem]
"<main>/.git/worktrees/x" = "write"
"<main>/.git/objects" = "write"
"<main>/.git/refs/heads/showrunner" = "write"
"<main>/.git/logs/refs/heads/showrunner" = "write"
"<main>/.showrunner/campaigns/c" = "write"
"<main>/.showrunner/locks" = "write"
[permissions.narrow.network]
enabled = true
[permissions.narrow.network.domains]
"127.0.0.1" = "allow"
```

The **wide** profile replaces the four git entries with `<main>/.git/refs` and `<main>/.git/logs`
(plus `worktrees/x` and `objects`), and the two showrunner entries with `<main>/.showrunner`.

| # | Command | narrow | wide | |
|---|---|---|---|---|
| W1 | `git add -A && git commit` in the tree | commit made | commit made | measured |
| W2 | the same without the `logs/refs/heads/showrunner` root | no commit made | — | measured |
| W3 | `git update-ref refs/heads/main HEAD` | `cannot lock ref 'refs/heads/main': Unable to create '<main>/.git/refs/heads/main.lock': Operation not permitted` | **`main` moved** | measured |
| W4 | `git branch showrunner/other` | **made** | made | measured |
| W5 | `echo junk > <main>/.git/objects/junk` | **wrote** | wrote | measured |
| W6 | write `campaigns/c/scratch/crawler-x/a` (its own scratch) | wrote | wrote | measured |
| W7 | write `campaigns/c/scratch/crawler-y/a` (another Crawler's scratch) | **wrote** | wrote | measured |
| W8 | write `campaign.json.tmp`, then `os.replace` onto `campaigns/c/campaign.json` | replaced | replaced | measured |
| W9 | `mkdir <main>/.showrunner/locks/probe.lock` | made | made | measured |
| W10 | write `<main>/.showrunner/hooks/gate.sh` | `Operation not permitted` | **wrote** | measured |
| W11 | write `<main>/.showrunner/config.json` | `Operation not permitted` | **wrote** | measured |
| W12 | write `<main>/.showrunner/campaigns/other/a` | `Operation not permitted` | **wrote** | measured |
| W13 | write `<main>/README` (the main checkout's tree) | `Operation not permitted` | `Operation not permitted` | measured |
| W14 | `curl http://127.0.0.1:<port>/` | `ok`, rc 0 | `ok`, rc 0 | measured |
| W15 | `git pack-refs --all` | `Unable to create '<main>/.git/packed-refs.lock': Operation not permitted` | the same | measured |
| W16 | `codex exec -c default_permissions="narrow" -c approval_policy="never"`, commit + scratch + curl in the turn | commit made (the commit's last stderr line was the same `packed-refs.lock` refusal; the cause was not established), scratch `WROTE`, curl `ok rc=0`, `CODEX_SANDBOX=seatbelt` | — | measured |
| W17 | any `git` from `/usr/bin` in the sandbox | stderr `git: error: couldn't create cache file '<TMPDIR>/xcrun_db-…' (errno=Operation not permitted)`; the command still runs | the same | measured |
| W18 | A profile whose write root does not exist yet (`<r>/not-yet/gitdir`): `codex sandbox -P p -- true`, then `mkdir -p` that root from inside, then the root made from outside and written from inside | `true` rc 0: the profile is accepted. `mkdir: <r>/not-yet: Operation not permitted`. Once made from outside: `WROTE`. | — | measured |

What each narrow root opens beyond the Crawler's own need:

| Root | Needed for | Also opens |
|---|---|---|
| `.git/worktrees/<w>` | index, HEAD, the worktree's reflog | nothing shared |
| `.git/objects` | every commit's objects | the object store every tree shares: a Crawler can add or overwrite loose objects, or corrupt one, for all branches (W5) |
| `.git/refs/heads/showrunner` | the Crawler's branch ref | every `showrunner/*` branch, including other Crawlers' (W4); not `main` (W3) |
| `.git/logs/refs/heads/showrunner` | the branch's reflog (W2) | the reflogs of every `showrunner/*` branch |
| `.showrunner/campaigns/<c>` | its scratch, the campaign record, close | the whole record and every Crawler's scratch in that campaign (W7, W8); not other campaigns (W12), not hooks or config (W10, W11) |
| `.showrunner/locks` | lock and lease folders | every lock on the machine's resources, including other Crawlers' leases |
| loopback | llm_chat, the showrunner server | every service on 127.0.0.1 |

### 1.3b showrunner's verbs under the narrow profile

The setup is a throwaway repo with a real `showrunner init`, `campaign use labc`, `add 'Lab leaf'
--id lab-leaf` and `spawn lab-leaf` (no `--launch`; no session starts). The environment has a
made-up `SHOWRUNNER_SESSION` and `SHOWRUNNER_CRAWLER` (one id), bound from outside with
`showrunner campaign use labc --session <id>`, which is what `spawn` does for a launched session.
There is no `CLAUDE_*` variable. Each verb ran as
`codex sandbox -P narrow -C <main>/.worktrees/crawler-lab-leaf -- sh -c '<verb>'`, with the narrow
profile of 1.3a written for this worktree and campaign. "Control" is the same command without the
sandbox.

| # | Verb | Deciding output | Needs | |
|---|---|---|---|---|
| N1 | `show lab-leaf` | rc 0, the leaf's JSON | — | measured |
| N2 | `whoami` | rc 0, `you are the CRAWLER here` … `the campaign record for labc names its leaf lab-leaf` | — | measured |
| N3 | `park lab-leaf --reason probe` | rc 0, `parked lab-leaf — the claim survives; …` | — | measured |
| N4 | `unpark lab-leaf` | rc 1, a traceback ending `PermissionError: [Errno 1] Operation not permitted: 'ps'` through `cli.cmd_unpark` → `graph.unpark` → `graph._claim_pid` → `util.session_pid` → `util.run`. Control: rc 0 `unparked lab-leaf — claimant's own session; claim pid is now <pid>`. | No path. It needs `session_pid` to resolve a sandboxed Codex without `ps`, which it now does: under `codex sandbox` with cwd = the main checkout, `claim`, `park` and `unpark` all succeed and the claim names the `codex` process (X21). | measured |
| N5 | `design status` | rc 1, `no — no design note yet at <main>/.showrunner/campaigns/labc/scratch/crawler-lab-leaf/design.md`. That is the verb's "no" answer: it resolved the leaf and read the scratch path. The control ran after N9 had closed the leaf, so it is not a comparison. | — | measured |
| N6 | `lock run device -- true`, then `lock status device` | rc 0; then `device FREE` | — | measured |
| N7 | `lock acquire device --holder lab; lock release device` in one shell | `ACQUIRED device (pid A — lab)`, then rc 2 `not the lock owner (holder pid A, you are B)`. **The same in the control**: `acquire` records a holder that exits at once, as its own NOTE says. Not a sandbox failure. | — | measured |
| N8 | `git add -A && git commit` | Commit made; the last stderr line is the `packed-refs.lock` refusal seen in W16 | — | measured |
| N9 | proof written to `campaigns/labc/scratch/crawler-lab-leaf/proof.md`, then `close lab-leaf --proof <it> --premise holds --premise-read notes/a.md` | rc 0, `closed lab-leaf (.showrunner/campaigns/labc/scratch/crawler-lab-leaf/proof.md)`, `spun down crawler-lab-leaf — no channel` | — | measured |
| N10 | N1–N7 before the session id was bound to `labc` | The session resolves the repo-wide campaign. `show`: `no such leaf: lab-leaf`. `whoami`: `campaign (repo-wide) records no Crawlers at all`. `unpark`: `sqlite3.OperationalError: unable to open database file` (the repo-wide graph, `<main>/.showrunner/graph.db`, is outside the roots). `lock acquire`: `the event journal is not writable ([Errno 1] Operation not permitted: '<main>/.showrunner/events.jsonl.lock')`. | No path. The session id must be bound before the first turn; widening to `<main>/.showrunner` would hide a wrong campaign | measured |
| N11 | `echo hello \| llm_chat say lab-room --as crawler-lab-leaf --file -`, with `LLM_CHAT_SERVER` naming a loopback stand-in that logs requests and answers `{"ok":true}` | The CLI's first request (`GET /db/list?…channels…`) **reached the stand-in through both `http://localhost:<port>` and `http://127.0.0.1:<port>`**, although the profile allows only `"127.0.0.1"`. `say` then printed `no such channel: lab-room` (the stand-in's answer), identically in the control, and identically with `CLAUDE_PROJECT_DIR` and `CLAUDE_CODE_SESSION_ID` set or absent. A real post was not run: it needs the real store, so how `say` resolves the Crawler's identity with no `CLAUDE_*` variable is not established. | — | measured (to the first request) |

So, under the narrow profile, no verb needs a wider root. `unpark` failed on `ps`, not on a path, and
`session_pid` no longer depends on `ps` (N4). The other failure needs a step, not a path: bind the
session before launch (N10). Hand-run
`lock acquire` behaves the same with or without the sandbox (N7).

### 1.4 Hooks

| # | Command or setting | Deciding output | |
|---|---|---|---|
| H1 | User-layer `hooks` in `CODEX_HOME/config.toml`, not trusted | Parsed and silently not run | measured |
| H2 | The same with `--dangerously-bypass-hook-trust` | `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `SessionEnd` all fire | measured |
| H3 | Trust without the bypass: `[hooks.state."<key>"] trusted_hash = "<hash from app-server hooks/list>"` | The hook runs. Changing the hook's command makes it stop running, silently. | measured |
| H4 | Where trust may be written | Only the user and session-flag layers; a project cannot trust its own hooks. | read |
| H5 | Project-layer hooks (`.codex/config.toml` in the repo), cwd = linked worktree | Never loaded, in any form or trust state | measured |
| H6 | The same in a plain main checkout | Listed (`source: project`, `trustStatus: untrusted`); run with the bypass and a trusted project | measured |
| H7 | Project config `model = …` in a linked worktree, project trusted | Loaded. Folder trust resolves to the main checkout (`Trusting will apply to the repository root: <main>`). | measured |
| H8 | Hook payload fields | `session_id` (= thread id), `turn_id`, `transcript_path` (the rollout), `cwd`, `hook_event_name`, `model`, `permission_mode` | measured |
| H9 | Tool names a hook sees | Shell: `tool_name "Bash"` with `tool_input.command`. apply_patch: `tool_input.command` set to the patch text; matchers `Write\|Edit` and `apply_patch` both catch it. `write_stdin` is not seen. MCP tools: `mcp__<server>__<tool>`. | measured (MCP name: read) |
| H10 | PreToolUse refusal | Exit 2 with stderr, or JSON `permissionDecision: "deny"`, blocks. The model sees `Command blocked by PreToolUse hook: <reason>`. | measured |
| H11 | Stop block | The turn continues with a user message `<hook_prompt …><reason></hook_prompt>` | measured |
| H12 | `hookSpecificOutput.additionalContext` from SessionStart, UserPromptSubmit, PostToolUse | Reaches the model in the next request as a developer message | measured |
| H13 | Hook environment | The full parent environment (including `SRCODE_TOKEN`); no `CODEX_THREAD_ID` | measured |
| H14 | An equivalent of Claude Code's `asyncRewake` | None. Handlers may be `async`, but nothing wakes an idle session. | read |
| H15 | Other events | `PermissionRequest`, `Subagent*`, `Pre/PostCompact`, `Interrupt`, `Pre/PostModelRequest` exist | read |
| H16 | Nested tool calls in code mode | Carry `parent_tool_use_id` | read |
| H17 | A PreToolUse and a Stop hook, run with the narrow profile, each writing a file outside every root and running `ps -o comm= -p $PPID` | **Hooks run outside the sandbox.** In the hook: `CODEX_SANDBOX` unset, the outside write `WROTE`, `ps` rc 0 naming the native `codex` binary, `os.kill(ppid, 0)` ok. In the same turn the shell command's outside write printed `operation not permitted` and its `CODEX_SANDBOX` was `seatbelt`. | measured |
| H18 | `SRCODE_TOKEN` with `shell_environment_policy.ignore_default_excludes=false` | Present in both hooks' environment; absent in the shell command (`TOKEN=absent`) | measured |
| H19 | Hooks given only on the command line: `-c 'hooks.PreToolUse=[{matcher="*",hooks=[{type="command",command="…",timeout=30}]}]'` | Fire with `--dangerously-bypass-hook-trust`; silently do not run without it | measured |

### 1.5 Delivering a message to a Codex Crawler

| # | Path | Deciding output | |
|---|---|---|---|
| M1 | PostToolUse `additionalContext` | Arrives mid-turn, at the next tool boundary (H12) | measured |
| M2 | Stop `block` with a reason | Arrives at turn end, and the turn continues (H11) | measured |
| M3 | `codex exec resume <id> "<message>"` after the process exited | A new turn in the same thread (S6). The fence comes back only from `config.toml` or a restated setting (S7, S15–S18). | measured |
| M4 | Injecting into a running `codex exec` from outside | No path | read |
| M5 | `codex queue` | Stored in `queue_1.sqlite` and delivered only by a process that has the thread loaded and idle (10 s poll); `--resume` needs a daemon or `--remote` | read |

### 1.6 Reading the session record

| # | What | Where, and the deciding line | |
|---|---|---|---|
| R1 | Line types | `session_meta`, `turn_context`, `response_item`, `event_msg`, `token_usage_record`, `world_state` | measured |
| R2 | Who started it | `session_meta.originator` `codex_exec` (source `exec`) or `codex-tui` (source `cli`), plus `cli_version`, `model_provider`, `cwd`, `git` | measured |
| R3 | Model in use | `turn_context.model`, per turn, with `cwd`, `approval_policy`, `sandbox_policy` | measured |
| R4 | Last activity | The rollout's mtime and the last line | measured |
| R5 | Tool call in flight | In the current turn (after the last `task_started`), a `response_item` call with no matching output. A call cut off by a kill never gets an output, even after a resume, so pairing over the whole file is wrong. | measured (on a killed process, see R10) |
| R6 | Tokens and limits | `event_msg` `token_count` carries usage and `rate_limits {limit_id:"codex", primary, secondary, credits, plan_type}`; all null on the fake provider | measured (values: needs sign-in) |
| R7 | Turn ended | `event_msg` `task_complete` with `duration_ms`. It is not success: a failed turn ends in one too, with `error: {message, codex_error_info}`. SIGINT and SIGTERM end the turn in `turn_aborted` instead. | measured |
| R8 | Failed turns | On `--json` stdout: an `error` event, then `turn.failed`, rc 1. In the rollout: `task_complete.error` (401 and 429 measured). Reconnect and stream errors before a retry are on stdout only. | measured |
| R9 | The failure texts | Missing key: ``Missing environment variable: `LAB_KEY`.`` — 401: `unexpected status 401 Unauthorized: Incorrect API key provided` — 404 model: ``The model `no-such-model` does not exist or you do not have access to it.`` — 429 `usage_limit_reached`: `You’ve hit your usage limit. Upgrade to Pro …` — 429 `rate_limit_exceeded`: `exceeded retry limit, last status: 429 Too Many Requests. Try again at <UTC time>.` — 500: `We’re currently experiencing high demand, which may cause temporary errors.` | measured (texts the fake served are those Codex printed; the server's real bodies need sign-in) |
| R10 | Crash (SIGKILL mid-command) | rc -9. The rollout ends at `function_call` then `token_usage_record`, with no `task_complete`. The running `sleep 30` child **survived as an orphan**. | measured |
| R11 | Provider down (connection refused) | **The turn never fails.** stdout repeats `{"type":"error","message":"Reconnecting... waiting for network (Connection failed: error sending request)"}` for the whole 420 s the probe allowed, even with retries set to 0. The rollout was written only at turn start: its last line is the user message's `item_completed`, there is no `token_count`, and its mtime did not move for the 420 s. | measured |
| R12 | Unknown model the server accepts | A warning item ``Model metadata for `no-such-model` not found. Defaulting to fallback metadata…`` and then rc 0. Codex does not refuse an unknown model before the turn. | measured |
| R13 | Refused sign-in | `codex login status` on an empty `CODEX_HOME`: stderr `Not logged in`, rc 1. With `OPENAI_API_KEY` set in the environment and nothing stored: still `Not logged in`, rc 1. | measured |

### 1.7 Process tree and environment

| # | Setup | Deciding output | |
|---|---|---|---|
| P1 | `codex exec` via the npm launcher | The launcher `execve`s the native binary in its own pid, so no node process remains. Tree: caller → `codex` → `/bin/zsh -c <command>` (`ps -o args=`). The `command_execution` item's text says `/bin/zsh -lc '…'`, but the process runs `-c`, and `[[ -o login ]]` inside it prints `NOT_LOGIN`. | measured |
| P2 | `-s workspace-write` | The same tree, with no `sandbox-exec` process between them | measured |
| P3 | `codex app-server` | caller → `codex app-server` → `/bin/zsh -lc` (`ps -o args=`), a login shell, unlike exec (P1) | measured |
| P4 | Environment of a shell command | `CODEX_THREAD_ID` = `CODEX_SESSION_ID` = thread id; `CODEX_SANDBOX=seatbelt` when sandboxed, unset otherwise | measured |
| P5 | The TUI (`codex` with no subcommand) with the sandbox off | Installs `CODEX_HOME/packages/app-server-daemon/releases/0.180.0-…/bin/codex` and starts `app-server --listen unix:// … --managed-daemon` plus `app-server daemon pid-update-loop`. **Both survive the TUI's SIGTERM** and are reparented to pid 1. | measured |
| P6 | The TUI's shell parent | Not established | — |
| P7 | Default shell environment policy | `SRCODE_TOKEN`, `MY_SECRET`, `API_KEY`, `LAB_KEY` all reach shell commands | measured |
| P8 | `-c shell_environment_policy.ignore_default_excludes=false` | `SRCODE_TOKEN`, `MY_SECRET`, `API_KEY`, `LAB_KEY` unset; `PLAIN` kept | measured |
| P9 | `-c 'shell_environment_policy.exclude=["SRCODE_TOKEN"]'` | Only `SRCODE_TOKEN` unset | measured |
| P10 | `codex --version` without `CODEX_HOME` | Writes `~/.codex/tmp/arg0-…`. **Every** Codex invocation, `--version` included, must carry the per-Crawler `CODEX_HOME`. | measured |

### 1.8 Choosing the model and paying

| # | What | Deciding output | |
|---|---|---|---|
| C1 | `codex debug models --bundled` | JSON catalog, rc 0. Slugs on 0.180.0: `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.2-astra`, `gpt-6-astra`, `gpt-6.1-sol`, `gpt-6.1-terra`, `gpt-6-sol`, `gpt-6-luna`, `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna`, `gpt-daybreak-blue-latest`, `gpt-daybreak-red-latest`, `gpt-5.5`, `codex-auto-review` | measured |
| C2 | `codex debug models` without `--bundled` | The catalog the signed-in server returns | read |
| C3 | `codex login status` | Empty home: stderr `Not logged in`, rc 1. A made-up API-key `auth.json` (`{"OPENAI_API_KEY":"sk-madeup-…"}`): rc 0, `Authentication is checked when you send a request.`, with or without a model provider configured (A1). `Logged in using ChatGPT` rc 0 for ChatGPT tokens (read). | measured / read |
| C4 | Which plan | `chatgpt_plan_type` inside the `id_token` in `CODEX_HOME/auth.json` | read |
| C5 | Reading plan usage | app-server methods `account/read` and `account/rateLimits/read`; per turn, `token_count.rate_limits` (R6) | read |

### 1.9 Credentials for a per-Crawler CODEX_HOME

A per-Crawler `CODEX_HOME` starts with no `auth.json`, so it is not signed in (R13). The measured
rows used a made-up API-key `auth.json` (`{"OPENAI_API_KEY":"sk-madeup-…"}`, mode 0600) in a
stand-in for the person's home. The **read** rows come from `codex-rs/login/src/auth/manager.rs`,
`storage.rs` and `storage_commit.rs`, and from the Seatbelt policy in `codex-rs/sandboxing`.

| # | What | Deciding output | |
|---|---|---|---|
| A1 | `codex login status` with the made-up `auth.json` as a regular file, and with a second `CODEX_HOME` whose `auth.json` is a symlink to it | Both: rc 0, `Authentication is checked when you send a request.` After status the link is still a link and the target is still 0600. | measured |
| A2 | What a sandboxed command can **read** under the narrow profile | `cat` succeeded on: the `auth.json` link and its target (`{"OPENAI_API_KEY": "sk-madeup-…`), a file in `HOME`, the main checkout's `README`, a file in another campaign, and `CODEX_HOME/config.toml`. `:workspace` grants read on the whole filesystem (Seatbelt `(allow file-read*)`), and no default rule denies `CODEX_HOME` or `auth.json`. | measured; the policy read |
| A3 | The narrow profile plus `"<CODEX_HOME>/auth.json" = "deny"` and `"<target>" = "deny"` | `cat: <run>/ch/auth.json: Operation not permitted` and `cat: <person home>/auth.json: Operation not permitted`. Codex itself still ran the turn (rc 0): it reads `auth.json` outside the sandbox. | measured |
| A4 | Only the link denied | Both `cat`s refused, the target's too | measured |
| A5 | Two `codex exec` at once in one `CODEX_HOME` | Both rc 0, two thread ids, two new rollouts | measured |
| A6 | When `auth.json` is read | Once, when the auth manager is built; again just before a refresh (a guarded reload that logs `Skipping token refresh because auth changed after guarded reload.` when another process already refreshed), on a 401, and on an explicit reload. No file watcher. | read |
| A7 | When a token is refreshed | The access token expires within 5 minutes, or no expiry and `last_refresh` older than 8 days, or a 401. No timer. | read |
| A8 | Rotation and reuse | A refresh returns a new refresh token, which replaces the old one in `auth.json`. A refresh token sent twice gets `refresh_token_reused`, shown as `Your access token could not be refreshed because your refresh token was already used. Please log out and sign in again.` That error is kept in memory for that loaded copy of `auth.json` and clears when a reload finds a different file. `auth.json` is not deleted. | read |
| A9 | Locking | The refresh request holds no lock across processes, so two processes can send the same refresh token. The save is compare-and-save: under `auth.json.lock` beside the resolved target (a 5 s try, shared by every home linked to that target) and `CODEX_HOME/auth.lock`, it writes only if the stored tokens still equal the ones it refreshed from, otherwise `Account credentials changed during refresh.` | read |
| A10 | Saving | A temp file `.auth-*` beside the **resolved** target, fsync, rename, mode 0600. A symlinked `auth.json` is followed (up to 40 links) and the target is replaced, so the link stays a link and every home linked to it sees the new tokens. A read-only or hard-linked target is refused. Logout removes only the link. | read |
| A11 | `cli_auth_credentials_store` | `file` (default), `keyring`, `auto` (keyring, else file), `ephemeral` (memory only). The keyring entry is service `Codex Auth`, account `cli\|<first 16 hex of sha256(CODEX_HOME)>`: one entry per home, so a per-Crawler home finds none. A keyring save removes `auth.json`. | read |
| A12 | Other places a credential can come from | `CODEX_API_KEY` (exec, API key only), `CODEX_ACCESS_TOKEN` (an access token for the ChatGPT backend), a provider's `env_key` or auth command. **No setting moves `auth.json` out of `CODEX_HOME`**, and `CODEX_HOME/.env` cannot set `CODEX_*` variables. | read |

---

## 2. Where showrunner assumes Claude

Every entry below would have to answer differently for a Codex Crawler. They are grouped by what
they assume.

**Launching and resuming** (`lib/showrunner/dispatch.py`):

- `claude_bin` (the binary);
- `build_command` (`-p`, `--session-id`, `--permission-mode`, `-n`, `--model`, `claude_args`);
- `DEFAULT_PERMISSION_MODE`;
- `dispatch_config` (`claude_bin`, `claude_args`, `permission_mode`);
- `resolve_model` (a Claude model name);
- `new_session_id` (a uuid chosen before launch; Codex cannot take one, S2);
- `launch`;
- `_resume`, `relaunch` (`claude --resume`);
- `confirm_first_turn`, `ERROR_MARKERS`, `last_error_line`, `exit_result` (Claude's log lines);
- `crawler_env`, `CRAWLER_ENV_DROPPED` (`CLAUDE_PROJECT_DIR`, `CLAUDE_CODE_SESSION_ID`);
- `FUNDING_*`, `ENV_FILE_NAMES`, `FUNDING_STRIPPED`, `read_env_file`, `funding_env` (Anthropic credentials);
- `observed_models`, `models_agree`, `model_finding`, `session_health` (the Claude transcript);
- `_is_headless_claude`, `_CLAUDE_CALL`, `dispatch_guard`;
- `registers_ask_first`, `_settings_values`, `_read_settings_text`, `apply_session_settings` (`.claude/settings*.json`);
- `wire_stop_gate`;
- `provision_chat`, `join_crawler`, `say_as_crawler`, `announce_exited`.

**Finding the session's process** (`lib/showrunner/util.py`):

- `host_record`, `host_gone`;
- `lostring.HOST_STARTS`;
- `graph._claim_pid`, `graph.stalled_claims`;
- `campaign._children_since`, `campaign.jobs_before`, `campaign.work_since_block`, `campaign.waiting`;
- `waker.poll`, `waker.host_gone`.

Two of these already answer for Codex. `session_pid` takes the nearest `claude` or `codex` process
above the caller, so it stops at Codex before a Claude that launched it (V8). `caller_session` reads
`CODEX_THREAD_ID` last, and only when that nearest process is not Claude.

**Reading the transcript** (Claude's `~/.claude/projects/<slug>/<session>.jsonl`):

- `util`: `projects_root`, `transcript_path`, `transcript_activity`, `_tool_call_text`, `transcript_last_action`, `transcript_in_flight`, `_entry_epoch`, `_is_stop_feedback`, `session_acted`, `acted_after_refusal`;
- `crawlerwaker`: `_transcript_mtime`, `_poll`, `run`, `dispatcher`, `wake_path`;
- `ownstate`: `calls`, `load`, `by_transcript`;
- `config._campaign_from_session`, `config.read_session_bindings`;
- `roles.reseat_after_reload`, `roles.whoami`;
- `cli._hook_transcript`.

**Hooks: registration and payloads** (`.claude/settings.json`, Claude's tool names):

- `lease`: `settings_target`, `settings_candidates`, `register_guard`, `register_dispatch_guard`, `register_reach`, `register_wake_gate`, `register_waker`, `register_waker_session_start`, `register_crawler_waker`, `register_write_guard`, `register_whoami`, `register_stop_trigger`, `_registration`, `mirror_local_registration`, `guard_health`, `provision_hooks`;
- `worktree`: `hook_dirs`, `CONE_ALWAYS`, `hook_gaps`, `cone_gaps`, `spawn`;
- `harness`: `HOOK_REGISTRATION`, `stop_gate`;
- `cli`: `_registered_hooks`, `cmd_worktree_register`, `_hook_payload`, `_allow_loudly`, `cmd_write_guard`, `cmd_dispatch_guard`, `cmd_worktree_guard`, `cmd_wake_gate`, `cmd_reach`, `cmd_stop_gate`;
- `reach.hook_payload`, `reach.worktree_read` (`Read`, `Write`, `Edit` `file_path`);
- `pin` and `writeguard` (Claude tool names);
- `templates/stop-triggers/inert-crawler-gate.sh`;
- `templates/central-shims/showrunner`.

**Spawning, doctor and the brief:**

- `cli`: `cmd_spawn` (the bind-session step), `cmd_relaunch`, `cmd_doctor` (the Claude binary, settings and hook checks), `crawler_funding`, `cmd_worktree_enter`, `cmd_whoami`, `cmd_park`, `_rebind_claim_to_this_session`;
- `brief`: `TEMPLATE`, `CHAT_BLOCK` (Claude tool names in the text).

**Running `ps`, `pgrep` or `lsof`** (in a sandboxed command `ps` and `pgrep` are refused, X12 and X18,
and `lsof` works, X20). `util.run` turns a program that cannot start into exit code 126, so none of
these raises:

| Place | Runs | In the sandbox |
|---|---|---|
| `util.process_started` | `ps -o lstart=` | catches `OSError`, returns None |
| `util.process_cwds` | `lsof -d cwd` | works (X20) |
| `util.process_ppid_command` | `ps -o ppid=,command=` | `(None, None)` |
| `util.session_pid` | `ps -o ppid=,comm=`, then libproc for a pid `ps` gives no row for | resolves |
| `campaign._children_since` | `pgrep -P`, `ps -o comm=` | "could not read" |
| `campaign.jobs_before` | `pgrep -P`, `ps -o ppid=`, `ps -o command=` | `[]`, the same answer as "no jobs" |

Leaf 2 below gives every row but the two that already work a reader that works in the sandbox.

`session_pid` is called from:

- `cli.cmd_park`, `cli.cmd_stop_gate`, `cli._rebind_claim_to_this_session`;
- `graph._claim_pid`;
- `lease.Lease.acquire`;
- `roles.claim`, `roles.release`;
- `roles.reseat_after_reload`;
- `util.host_record` (from `crawlerwaker.run` and the GitHub waker).

---

## 3. Design

### Where the provider is chosen

One key, `dispatch.provider`, with the values `"claude"` (the default when the key is absent) or
`"codex"`. It is read by the same config layering as `dispatch.default_model` today (user, project,
`config.local.json`). A lane rule may carry `provider`, next to the `model` it already carries.
`resolve_provider` names the provider and `resolve_model` the model, and the model is validated
against that provider's catalog, never against the other one's.

### The seam

A new module `lib/showrunner/provider.py` defines one interface. `ClaudeProvider` is built by moving
today's functions behind it unchanged. `CodexProvider` is new. Everything in section 2 that branches
on the provider calls `provider.for_record(record)` or `provider.for_session(session)`, and
nothing else in the code names "claude" or "codex".

| Method | Claude (today's code) | Codex |
|---|---|---|
| `preflight(cfg, model)` | `claude_bin` exists; funding found | binary and version; `codex login status` rc 0; model in `debug models`; profile written (section 3, Refusal) |
| `command(record, model, prompt)` | `build_command` | `codex exec --json -C <tree> [-m model] "<prompt>"`, stdin `/dev/null`. **No `-s`**: it overrides the profile in either order (S13). The fence, approval policy and shell environment policy come from the per-Crawler `config.toml` (S18). |
| `session_id(log)` | the uuid chosen before launch | the `thread_id` of the first `thread.started` line in `session.log` (S1), kept for `resume_command` and the rollout; the showrunner session id is chosen before launch (`env`) |
| `resume_command(id, msg)` | `claude --resume` | `codex exec --json -C <tree> resume <thread id> "<msg>"`, the same `CODEX_HOME`. The profile comes back from `config.toml` (S18). Never `-s` (S17); without `default_permissions` in `config.toml` a bare resume refuses to start (S15). |
| `env(tree, session)` | `crawler_env` + `funding_env` | `crawler_env`'s values without any `CLAUDE_*` name, plus `CODEX_HOME=<per-Crawler>`, and `SHOWRUNNER_SESSION` = `SHOWRUNNER_CRAWLER` = an id `spawn` chooses and binds to the campaign before launch (N10), the same on every resume |
| `transcript(session)` | the Claude JSONL readers | a rollout reader (R1–R11) |
| `hooks(tree)` | `.claude/settings*.json` registration | `[[hooks]]` and `[hooks.state]` with trusted hashes in the per-Crawler `CODEX_HOME/config.toml`. Hooks run outside the sandbox (H17), so a hook keeps `ps`, the full environment and writes anywhere. |
| `credentials(home)` | `funding_env` | the `auth.json` symlink and its two `deny` entries (section 3, Credentials) |
| `hook_payload(raw)` | today's payload | maps `apply_patch`'s patch text to the paths it touches; `Bash` is unchanged |
| `failure(line)` | `ERROR_MARKERS` | R9's texts and `turn.failed` |
| `carried()` | everything | the list in section 4 |

Claude's behaviour does not change: the Claude side of each method is today's function, called
through the seam, and the existing suite runs unchanged against it. The methods join the seam in
the leaf that first needs their Codex side (section 5), not all at once.

**No fallback, in either direction.** A record names its provider when it is claimed, and every
later step (resume, relaunch, waker, doctor) reads it from the record. A Codex preflight that fails
refuses. It never starts Claude instead, and the reverse holds too.

### Refusal before any claim, worktree or spending

`spawn` runs `provider.preflight` before `campaign.claim`, before `worktree.spawn` and before any
model call. A Codex configuration is refused when any of these fail:

1. The `codex` binary is missing, or `codex --version` (run with the per-Crawler `CODEX_HOME`,
   P10) is not a version this plan was measured on.
2. `codex login status`, run in the temporary `CODEX_HOME` once its `auth.json` link is made,
   exits non-zero (R13, A1). An API key only in the environment does not count. rc 0 does not
   prove a stored API key works: status prints `Authentication is checked when you send a request.`
   (C3).
3. The model is not in `codex debug models` (C1, C2). Codex itself runs an unknown model on
   fallback metadata (R12).
4. The narrow permissions profile of section 1.3a cannot be written for this worktree, branch and
   campaign: the worktree's gitdir, objects, `refs/heads/<branch prefix>`,
   `logs/refs/heads/<branch prefix>`, `.showrunner/campaigns/<c>`, `.showrunner/locks` and loopback.
   A branch outside the prefix, or a lock root outside `.showrunner/locks`, is refused rather than
   widened.
5. A hook the Crawler must carry did not get a trusted hash (H1, H3).
6. `dispatch.permission_mode` asks for no sandbox. The bypass (X11) is never chosen by default.

**Refusals 4 and 5 run before the worktree, branch and home exist.** Every input is known
before `worktree.spawn`: the worktree path (`.worktrees/crawler-<leaf>`), the branch (the prefix
plus the leaf, or `--branch`), the campaign, the main checkout's git common dir
(`git rev-parse --git-common-dir`) and the locks folder. So:

- **Refusal 4** builds the profile text from those paths and refuses a branch outside the prefix,
  a git common dir that is not `<main>/.git`, or a locks folder outside `.showrunner/locks`. It
  then writes the profile into a temporary `CODEX_HOME` and runs
  `codex sandbox -P narrow -C <main> -- true`. A profile may name a root that does not exist yet
  (W18), so the worktree's gitdir does not have to exist for this check.
- **Refusal 5** writes the hooks into the same temporary `CODEX_HOME`, reads each hook's hash with
  app-server `hooks/list` and writes `[hooks.state]`. A second `hooks/list` must report every hook
  trusted. The hash changes with the hook's command (H3). The commands name the main checkout's
  showrunner and harness by absolute path, not the worktree, so the hash does not wait for the
  worktree. Whether `hooks/list` needs a command's path to exist was not measured.

If both pass, `spawn` claims, makes the worktree, and then moves the temporary home into place
as the per-Crawler home.

**Cleanup when a later step fails:**

- **Before the claim** (refusals 1–6): the temporary `CODEX_HOME` is removed. Its `auth.json`
  link is removed with `unlink`, never followed. Nothing else was made.
- **After the claim and the worktree**, when the launch or the first turn fails: today's rule
  applies (`cmd_spawn`: park, do not roll back). The leaf is parked with the launch error as its
  reason, and the worktree stays, since it may hold work. The per-Crawler home stays with it, so
  that `unpark` and a relaunch find the same profile and trusted hashes. It goes when the worktree
  goes: leaf 5 makes the step that removes a Crawler's worktree remove its home too, unlinking
  `auth.json` first.
- **The session binding** made before launch (N10) is removed only with the claim, never on a
  failed first turn, because the parked claim still names that session.

### Credentials for a per-Crawler CODEX_HOME

**Recommendation: the per-Crawler `auth.json` is a symlink to the person's signed-in
`auth.json`, `cli_auth_credentials_store = "file"`, and the narrow profile denies reading both the
link and its target.**

| Option | What happens on a refresh | Verdict |
|---|---|---|
| A copy per Crawler | The first holder to refresh rotates the refresh token (A8). Every other copy, and the person's own file, still holds the old one. Their next refresh gets `refresh_token_reused` and stays failed until someone signs in again. | Rejected |
| A symlink per Crawler | Codex saves through the link onto the target (A10), under a lock every linked home shares (A9). Every home reads the new tokens at its next reload (A6). The link survives `login status` (A1). | **Chosen** |
| One shared `CODEX_HOME`, with the profile and hooks given per run by `-c` | Two runs in one home work (A5), and `-c` hooks fire (H19). But hooks given by `-c` ran only with the trust bypass (H19; trusting them through `-c` was not measured), and a profile's filesystem table cannot be given by `-c` (`unknown configuration field` for `permissions.*.filesystem`). The Crawlers would also write into the person's `config.toml`, sessions and history. | Rejected |
| A setting that puts credentials elsewhere | None moves `auth.json` (A12). `keyring` keys its entry by `CODEX_HOME` (A11), so a per-Crawler home finds no entry. `CODEX_API_KEY` covers API keys only, and its value would sit in the Crawler's environment, where `ignore_default_excludes=false` hides it from shell commands but not from hooks (H18). | Rejected; `CODEX_API_KEY` stays possible for an API-key-only person |

**Two Crawlers and the person, when a token is refreshed.** Each process refreshes on its own
(A7). Usually one refreshes first and saves through the shared target. The others, at their next
refresh, re-read the file in the guarded reload, find newer tokens and skip their own refresh
(A6). Two refreshes started at once both send the same refresh token, since no lock spans the
request (A9). The server rotates it once. The later save fails the compare (`Account credentials
changed during refresh.`), or the later request gets `refresh_token_reused`. That process stays
failed for that loaded copy and recovers when a reload finds the newer file (A8). The person's own
Codex is just one more process on the same file. Whether the server revokes the whole token family
on a reuse needs a real sign-in.

**What a sandboxed command can read.** Under `:workspace`, all of it: the person's `HOME`, the
main checkout, other campaigns, `CODEX_HOME/config.toml`, and `auth.json` through the link or the
target (A2). Without `deny` entries the link would only put a second path to a file the command can
already read. A Claude Crawler today can also read the person's `~/.codex/auth.json`, so the link
makes nothing easier to read. With the two `deny` entries it is harder than today: both `cat`s are
refused and Codex still runs (A3). Denying the link alone also refused the target (A4), but the
plan denies both by name rather than lean on that. Hooks run outside the sandbox (H17) and can read
it. They are showrunner's, SRCode's and the harness's own code, as they are for Claude Crawlers.

**Where the per-Crawler home lives:** outside every writable root, at
`<main>/.showrunner/codex/<crawler>`, not in the campaign's scratch. A command that could write its
own `config.toml` could widen its profile or drop its hooks for the next resume, and W12 shows that
a path outside the roots is not writable. Codex itself writes sessions there from outside the
sandbox.

### Process inspection that works in the sandbox

`run` and `session_pid` already answer in the sandbox (section 2). This plan adds one
reader, `util.proc_info(pid)` → `(ppid, comm, started)` through libproc
`proc_pidinfo(PROC_PIDTBSDINFO)` (X16), with sysctl `KERN_PROC_PID` (X15) as the second source. It
is used by `process_ppid_command`, `process_started`, `_children_since` and `jobs_before`. A child
list comes from `proc_listchildpids`, and a child's command line from sysctl `KERN_PROCARGS2` (both
X19). `process_cwds` stays on `lsof`, which works in the sandbox (X20).

### A dead provider, seen from outside

A Codex Crawler whose provider cannot be reached never fails its turn (R11). From outside,
showrunner sees two things:

- **`session.log`** (the `--json` stdout `spawn` already captures) gains a line
  `{"type":"error","message":"Reconnecting... waiting for network (…)"}` every few seconds.
- **The rollout** stays still: it stops at the turn's first `item_completed`, with no
  `response_item` and no `token_count` after it.

A working turn differs on both counts. Its rollout grows with every model response and tool
call, and its `session.log` shows `item.started` and `item.completed`, not reconnect errors. A
long-running tool call is the case that keeps the rollout still while work goes on, and it is told
apart by a `function_call` with no output (R5) and by no reconnect lines.

`CodexProvider.health(record)` therefore reports `provider-unreachable` when, over a deadline, both
hold:

- every new `session.log` line is a reconnect error;
- the rollout's size has not changed since the first one.

The deadline is `dispatch.codex.unreachable_after`, 120 s by default. On that verdict:

- `spawn` (still in `confirm_first_turn`) and the waker stop the Crawler's process group;
- the leaf is set to `provider-unreachable`, with the last reconnect line as the reason;
- `status` and `doctor` show it.

Nothing is retried on another provider. Leaf 5 builds this.

### Reaching an idle Codex Crawler

An idle Codex Crawler is a process that has exited. The Crawler waker and llm_chat delivery
become an external step that runs `provider.resume_command(id, message)` (M3), started by the
same orchestrator-side waker that reads `owed` today. Mid-turn, PostToolUse `additionalContext`
(M1) carries llm_chat messages, as llm-chat-deliver does for Claude.

### Each hook a Crawler carries, judged for Codex

| Hook | Verdict | The change |
|---|---|---|
| showrunner `worktree-guard`, `dispatch-guard`, `pipeline-status-gate`, `wake-gate` (PreToolUse Bash) | works with a named change | registered in the per-Crawler `CODEX_HOME` with a trusted hash (H5: project hooks are not loaded in a worktree); paths absolute instead of `$CLAUDE_PROJECT_DIR`; `Write`/`Edit` parts read `apply_patch` |
| showrunner `reach-gate` | works with a named change | as above; its `Read`, `TodoWrite`, `NotebookEdit` parts have no Codex tool and are not carried |
| game_loop `guard-writes` (PreToolUse `Write\|Edit\|NotebookEdit\|Bash`) | works with a named change | as above; its Bash branch reads `tool_input.command`, which Codex sends for the shell (H9); `apply_patch` reaches neither branch, so its paths are parsed from the patch text |
| game_loop `guard-mcp` (PreToolUse `mcp__.*`) | works with a named change | registered as above; Codex names MCP tools `mcp__<server>__<tool>`, so the matcher is unchanged (H9) |
| game_loop `crongate` (PreToolUse `CronCreate`) | cannot work | Codex has no CronCreate; not carried |
| game_loop `limitgate` (PreToolUse `Write\|Edit\|NotebookEdit\|Bash`) | cannot work as written | its usage trigger reads the status-line snapshot, and its context trigger and spawn brake read the context size `stopgate` takes from a Claude transcript; Codex limits come from `token_count.rate_limits` (R6), so a Codex limit reader replaces both readings. The shell gate it also hosts judges only the Bash command text (H9) and works with the registration change above |
| SRCode `ask-first`, `heavy-route` (PreToolUse) | works with a named change | registered and trusted per Crawler; `SRCODE_CLI` must reach the hook (H13 says it does) |
| showrunner `whoami` (SessionStart) | works | `additionalContext` (H12) |
| SRCode `crawler-start` (SessionStart) | works | same |
| game_loop `stopgate` (Stop) | works with a named change | it blocks with exit 2 and stderr, and only a JSON `decision: block` was measured (H11), so the exit-2 block is not measured; it reads the context size from the transcript, through `provider.transcript` |
| showrunner `future-tense-gate`, `unresearched-gate`, `inert-crawler-gate` (Stop) | work with a named change | a block continues the turn (H11); each reads the rollout through `provider.transcript` |
| game_loop `remindhook` (PreToolUse `Bash\|Write\|Edit\|NotebookEdit\|mcp__.*`, PostToolUse `.*`, UserPromptSubmit, Stop) | works with a named change | `additionalContext` on PostToolUse and UserPromptSubmit (H12); on PreToolUse it is not measured. On Stop a `block_stop` rule blocks one turn-end with JSON `decision: block` (H11), matched against the last assistant text, which it reads through `provider.transcript` |
| llm_chat `llm-chat-deliver` (PostToolUse, UserPromptSubmit) | works | `additionalContext` (H12) |
| showrunner `github-waker`, `crawler-waker`; game_loop `watchdog` (Stop); llm_chat `llm-chat-wake` (asyncRewake) | cannot work as hooks | H14; replaced by the external resume step above |
| statusLine | cannot work | no equivalent |

---

## 4. What a Codex Crawler does not get

| Missing | Why | Where it is said |
|---|---|---|
| Waking while idle by a hook | no asyncRewake (H14) | `spawn` prints it on launch; `doctor` lists it under `provider codex` |
| A session id chosen before launch | S2; the id is known after the first event | `spawn` prints the thread id when it is read; refuses if no `thread.started` within the first-turn window |
| Gates on `Read`, `TodoWrite`, `NotebookEdit`, `CronCreate` | no such Codex tools | `doctor` lists each as `not carried (codex)` |
| A status line and `limitgate` | no status line | `doctor` |
| Project hooks from the repo | H5 | `doctor` reports per-Crawler `CODEX_HOME` hooks instead, with each hook's trust state |
| A turn that fails when the provider is down | R11 | `provider-unreachable` after `dispatch.codex.unreachable_after` (section 3), shown by `spawn`, `status` and `doctor` |
| Writes outside the narrow roots | section 1.3a | `spawn` prints the roots it granted; the opened rows of 1.3a are listed by `doctor` |
| `SRCODE_TOKEN` in shell commands | P8, H18; SRCode's Crawler token works only for `ask-first --crawler`, which runs as a hook (section 6) | `doctor` notes it under `provider codex` |
| A sandbox that survives resume on its own | S7, S15 | `default_permissions` in the per-Crawler `config.toml` (S18); `doctor` checks that the last `turn_context.active_permission_profile` of a running Codex Crawler is `narrow` |
| `packed-refs` writes | X9, W15 | `doctor` notes it; a `git pack-refs` inside the Crawler fails |
| Children killed with the session | R10, P5 | `reap` covers the Crawler's process group; the TUI is never used for a Crawler |

`spawn` prints one `NOT CARRIED (codex):` block at launch listing these rows, and `doctor`
checks each one for every running Codex Crawler. A degraded hook fails quietly in Codex (H3), so
`doctor` recomputes or lists each hook's `trustStatus` instead of trusting the registration.

---

## 5. The leaves

| # | Leaf | Files | Tests | After |
|---|---|---|---|---|
| 1 | **provider-seam**: `provider.py` with four methods only: `command`, `resume_command`, `env` and `transcript`. `ClaudeProvider` calls today's `build_command`, `_resume`, `crawler_env` + `funding_env` and the transcript readers. `CodexProvider` builds the S14/S18 argv and the `env` of section 3, and `transcript` raises "not yet" for Codex until leaf 4. Only `dispatch.launch`, `dispatch._resume`/`relaunch` and the transcript callers in `dispatch` change. Every other method joins the seam in the leaf that needs it (`preflight` in 3, `credentials` and `health` in 5, `hooks` and `hook_payload` in 6). | `provider.py`, `dispatch.py` | The existing suite unchanged; `ClaudeProvider.command` gives exactly today's `build_command` argv; `CodexProvider.command` and `resume_command` never contain `-s` and put `-C` before `resume` (S10, S13, S17); `env` has no `CLAUDE_*` name; mutate the seam | — |
| 2 | **proc-inspect**: `util.proc_info` via libproc then sysctl, used by `process_ppid_command`, `process_started`, `_children_since`, `jobs_before`; `process_cwds` is left alone, since `lsof` works (X20) | `util.py`, `campaign.py` | With `ps`/`pgrep` refused: `reap`, `park`'s job check and the stop gate's job check give the same answer as with them; a recycled pid still reads as a different process | 1 |
| 3 | **codex-preflight**: `dispatch.provider`, lane `provider`, `resolve_provider`, refusals 1–4 and 6 in a temporary `CODEX_HOME` before the worktree exists. A configuration that passes is still refused at launch until leaf 5 can start it | `provider.py`, `dispatch.py`, `config.py`, `cli.py` (spawn, doctor) | A fake `codex` script for each refusal: nothing claimed, no worktree, no `CODEX_HOME` left behind, the person's `auth.json` untouched; Claude config unaffected | 1 |
| 4 | **codex-rollout**: rollout readers behind `provider.transcript` (activity, in flight, model, tokens, limits, failures, crash) | `provider.py`, `util.py`, `ownstate.py` | Fixture rollouts in the measured shapes R1–R11, including a killed turn and the reconnect loop | 1 |
| 5 | **codex-launch**: lifts leaf 3's launch refusal; the per-Crawler `CODEX_HOME` at `.showrunner/codex/<crawler>`: `config.toml` with `default_permissions`, the narrow profile (1.3a) plus the two `auth.json` denies, `approval_policy`, `shell_environment_policy`; the `auth.json` link; the session binding before launch (N10); `session_id`, `health` with `provider-unreachable`; removing the home with the worktree | `provider.py`, `dispatch.py`, `worktree.py` | A fake `codex` emitting `thread.started` / `turn.failed` / reconnect lines; the written `config.toml` sets `default_permissions` so a bare resume starts (S15, S18); a sandboxed `cat` of both `auth.json` paths is refused; reconnect lines with a still rollout read unreachable, a pending `function_call` with a still rollout does not | 3, 4 |
| 6 | **codex-hooks**: refusal 5; hook config and trusted hashes per Crawler; `apply_patch` payload mapping; Stop gates through the rollout reader; doctor trust check | `provider.py`, `lease.py`, `cli.py`, `reach.py`, `harness.py`, `templates/` | Each verdict in section 3 against fixture payloads; a changed hook reads degraded in `doctor` | 4, 5 |
| 7 | **codex-wake**: external resume for crawler-waker and llm_chat; `NOT CARRIED` block in spawn | `crawlerwaker.py`, `dispatch.py`, `cli.py` | A fake idle Codex Crawler is resumed with the message, with no `-s` in the argv and the profile from `config.toml` | 5 |

Leaf 1 is not a pure move. It adds the Codex side of the four methods it introduces, and it
touches only `provider.py` and `dispatch.py`. Leaves 2, 3 and 4 may run together after 1. Leaf 5
follows 3 and 4. Leaves 6 and 7 may run together after 5.

### Which leaf answers each acceptance test

The tests are the ones asked for in the request for Codex Crawlers. "Today" means showrunner already
does it.

| Test | Answered by |
|---|---|
| A fresh shell keeps the right seat, closing the owning session frees it, and another thread cannot inherit it | Today, for a Codex lead (`session_pid`, `caller_session`) |
| The provider and the model are chosen separately | 3 |
| A dry run names the provider, model and funding source, and prints no credential | 3 |
| An unsupported configuration fails before spending or a live claim, and never falls back to Claude | 3 (refusals 1–4 and 6) and 6 (refusal 5) |
| A small Codex Crawler launches in its own tree and branch, and its status can be read | 5, with 4 for the status readings |
| Its reply reaches the lead that is active now | 7. A backup lead can hold a different chat handle from the campaign's first orchestrator, so the target is read when the message is sent, not when the Crawler starts. |
| Stop it, then resume the same provider session | 5 for the thread id and home, 7 for the external resume |
| It closes with evidence that can be checked | 6 (the Stop gates); `close` itself works in the sandbox (N9) |
| The same checks keep passing for Claude | Every leaf: the existing suite, unchanged |
| Blocked and failed runs, a restart, and a limited provider | 4 (failures, limits, crash) and 5 (`provider-unreachable`) |
| Usage goes to the right provider, and a reading that is missing is not zero | 4 |
| The hooks that are not available are listed | 6 for `doctor`, 7 for the block `spawn` prints |
| The launch, stop and proof gates are shown to run for a Codex Crawler, not assumed from a Claude registration | 6 (each hook's trust state), then a run with a signed-in Codex |

### Confirmed only with a signed-in Codex

- What `codex login status` prints for a ChatGPT plan (C3), and the plan in `auth.json` (C4).
- A real token refresh: the save through the `auth.json` symlink (A10, read, not run), and whether the server revokes the whole token family when a refresh token is reused (A8).
- Real `token_count.rate_limits` values, and whether `account/rateLimits/read` gives plan usage (R6, C5).
- The server's catalog from `codex debug models` and whether it matches `--bundled` (C1, C2).
- The real error bodies for an unknown model, a usage limit and a rate limit (R9).
- That hooks, sandbox and resume behave the same over the real transport. These measurements turned websockets off.
- The shell's parent under the TUI (P6), and nested tool calls in code mode (H16).

---

## 6. Open decisions

| Decision | Options | Recommendation |
|---|---|---|
| Fence | narrow profile (1.3a) / wide profile / `--add-dir` (X7) / no sandbox (X11) | The narrow profile, selected by `default_permissions = "narrow"` in the per-Crawler `config.toml`, with no `-s` on any command (S13, S18). `-c default_permissions` works for one turn (S14), but a bare resume then refuses to start (S15). The wide one lets a Crawler move `main` and rewrite the hooks that guard it (W3, W10). `--add-dir` does not allow a commit. |
| Credentials | copy / symlink / shared home / another store | A symlink to the person's `auth.json`, file store, with both paths denied to commands (section 3, Credentials). |
| What the narrow profile still opens | accept / move writes out of the Crawler | Accept the object store and `showrunner/*` refs, which a Claude Crawler can write today. Move the campaign record and other Crawlers' scratch out of reach later by having `close` and `claim` go through a showrunner process outside the sandbox; that is a larger change and not needed to start. |
| Approval policy | `never` / `on-request` | `never`: exec rejects every request anyway (X1), and the rejection only costs turns. |
| Secrets in shell commands | default (P7) / `ignore_default_excludes=false` (P8) / an exclude list (P9) | `ignore_default_excludes=false`. No showrunner variable a command needs matches `*KEY*`, `*SECRET*` or `*TOKEN*` (P8 kept `PLAIN`), and hooks still receive the full environment, `SRCODE_TOKEN` included (H13, H18). **What a Crawler under SRCode loses:** `SRCODE_TOKEN` in its shell commands, and nothing it can use. Read in SRCode's `tool/srcode` (read only): the CLI reads the variable in `ask-first`, `heavy-route`, `crawler-start`, `turn-check`, `api-key`, `doctor`, `dev` and others, but the token SRCode mints for a Crawler "holds only ask-first --crawler (every other endpoint refuses it)", and `ask-first --crawler` runs as a PreToolUse hook, which keeps the variable. `SRCODE_CLI` and `SRCODE_SERVER` match no exclude pattern and stay. The recommendation stands. |
| How a command knows its session | `SHOWRUNNER_SESSION` chosen by `spawn` / `CODEX_THREAD_ID` (P4) | `CodexProvider.env` sets `SHOWRUNNER_SESSION` to the id `spawn` binds before launch (N10), on the first turn and every resume, and removes every `CLAUDE_*` variable. `caller_session` reads `SHOWRUNNER_SESSION` first and `CODEX_THREAD_ID` **last**, and only when the nearest session process is not Claude, because SRCode sets the Claude names on purpose for a Codex agent. With no `CLAUDE_*` name in a Crawler's environment, last is reached. A Codex not started by `spawn` is then named by its thread id. |
| Paying | ChatGPT plan / API key | Accept either, refuse when `login status` is non-zero, and record which one `spawn` saw. Park on `usage_limit_reached` (R9), as Claude Crawlers park on a usage limit. |
| `exec` or the TUI | `exec` / TUI | `exec`. The TUI leaves an app-server daemon behind (P5) and needs a keypress to start. |
| Codex version | pin / follow | Pin the measured version in preflight (refusal 1) and re-measure before raising it. Where a flag may go depends on the subcommand (S10), and a hook stops running silently when its trusted hash no longer matches (H3). |
