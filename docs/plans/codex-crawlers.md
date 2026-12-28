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
| V5a | A cause that fits V5 | `locks.Lock.acquire` on a STALE lock does `rmtree(ignore_errors=True)` and retries with no pause and no deadline, so where the lock folder cannot be written it spins. Reproduced separately, without Codex (about 14,500 attempts in 5 s with `wait=0`); it matches what was seen but is not proven to be V5's cause. It is its own leaf. | reproduced separately |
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

### 1.5 Delivering a message to a Codex Crawler

| # | Path | Deciding output | |
|---|---|---|---|
| M1 | PostToolUse `additionalContext` | Arrives mid-turn, at the next tool boundary (H12) | measured |
| M2 | Stop `block` with a reason | Arrives at turn end, and the turn continues (H11) | measured |
| M3 | `codex exec resume <id> "<message>"` after the process exited | A new turn in the same thread (S6), with the sandbox flags restated (S7–S9) | measured |
| M4 | Injecting into a running `codex exec` from outside | No path | read |
| M5 | `codex queue` | Stored in `queue_1.sqlite` and delivered only by a process that has the thread loaded and idle (10 s poll); `--resume` needs a daemon or `--remote` | read |

### 1.6 Reading the session record

| # | What | Where, and the deciding line | |
|---|---|---|---|
| R1 | Line types | `session_meta`, `turn_context`, `response_item`, `event_msg`, `token_usage_record`, `world_state` | measured |
| R2 | Who started it | `session_meta.originator` `codex_exec` (source `exec`) or `codex-tui` (source `cli`), plus `cli_version`, `model_provider`, `cwd`, `git` | measured |
| R3 | Model in use | `turn_context.model`, per turn, with `cwd`, `approval_policy`, `sandbox_policy` | measured |
| R4 | Last activity | The rollout's mtime and the last line | measured |
| R5 | Tool call in flight | A `response_item` `function_call` with no matching output after it | measured (on a killed process, see R10) |
| R6 | Tokens and limits | `event_msg` `token_count` carries usage and `rate_limits {limit_id:"codex", primary, secondary, credits, plan_type}`; all null on the fake provider | measured (values: needs sign-in) |
| R7 | Turn done | `event_msg` `task_complete` with `duration_ms` | measured |
| R8 | Failed turns | On `--json` stdout: an `error` event, then `turn.failed`, rc 1 | measured |
| R9 | The failure texts | Missing key: ``Missing environment variable: `LAB_KEY`.`` — 401: `unexpected status 401 Unauthorized: Incorrect API key provided` — 404 model: ``The model `no-such-model` does not exist or you do not have access to it.`` — 429 `usage_limit_reached`: `You’ve hit your usage limit. Upgrade to Pro …` — 429 `rate_limit_exceeded`: `exceeded retry limit, last status: 429 Too Many Requests. Try again at <UTC time>.` — 500: `We’re currently experiencing high demand, which may cause temporary errors.` | measured (texts the fake served are those Codex printed; the server's real bodies need sign-in) |
| R10 | Crash (SIGKILL mid-command) | rc -9. The rollout ends at `function_call` then `token_usage_record`, with no `task_complete`. The running `sleep 30` child **survived as an orphan**. | measured |
| R11 | Provider down (connection refused) | **The turn never fails.** stdout repeats `{"type":"error","message":"Reconnecting... waiting for network (Connection failed: error sending request)"}` for the whole 420 s the probe allowed, even with retries set to 0. The rollout was written only at turn start: its last line is the user message's `item_completed`, there is no `token_count`, and its mtime did not move for the 420 s. | measured |
| R12 | Unknown model the server accepts | A warning item ``Model metadata for `no-such-model` not found. Defaulting to fallback metadata…`` and then rc 0. Codex does not refuse an unknown model before the turn. | measured |
| R13 | Refused sign-in | `codex login status` on an empty `CODEX_HOME`: stderr `Not logged in`, rc 1. With `OPENAI_API_KEY` set in the environment and nothing stored: still `Not logged in`, rc 1. | measured |

### 1.7 Process tree and environment

| # | Setup | Deciding output | |
|---|---|---|---|
| P1 | `codex exec` via the npm launcher | The launcher `execve`s the native binary in its own pid, so no node process remains. Tree: caller → `codex` → `/bin/zsh -lc <command>`. | measured |
| P2 | `-s workspace-write` | The same tree, with no `sandbox-exec` process between them | measured |
| P3 | `codex app-server` | caller → `codex app-server` → `/bin/zsh -lc` | measured |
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
| C3 | `codex login status` | stderr `Not logged in` rc 1 (measured); `Logged in using ChatGPT` rc 0; `API key configured - <first 8>…<last 5>` rc 0 (read) | measured / read |
| C4 | Which plan | `chatgpt_plan_type` inside the `id_token` in `CODEX_HOME/auth.json` | read |
| C5 | Reading plan usage | app-server methods `account/read` and `account/rateLimits/read`; per turn, `token_count.rate_limits` (R6) | read |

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

- `SESSION_PROCESS` ("claude"), `RESOLVED_BASIS` ("ancestor-claude"), `session_pid`;
- `host_record`, `host_gone`;
- `caller_session` (`SHOWRUNNER_SESSION`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_SESSION_ID`);
- `lostring.HOST_STARTS`;
- `graph._claim_pid`, `graph.stalled_claims`;
- `campaign._children_since`, `campaign.jobs_before`, `campaign.work_since_block`, `campaign.waiting`;
- `waker.poll`, `waker.host_gone`.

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

**Running `ps`, `pgrep` or `lsof`** (each one hits the X12 wall in a sandboxed command, and only
`process_started` survives it):

| Place | Runs | In the sandbox |
|---|---|---|
| `util.process_started` | `ps -o lstart=` | catches `OSError`, returns None |
| `util.process_cwds` | `lsof -d cwd` | through `util.run`; not measured |
| `util.process_ppid_command` | `ps -o ppid=,command=` | through `util.run`: raises |
| `util.session_pid` | `ps -o ppid=,comm=` | **raises** (V4, V7) |
| `campaign._children_since` | `pgrep -P`, `ps -o comm=` | through `util.run`: raises |
| `campaign.jobs_before` | `pgrep -P`, `ps -o ppid=`, `ps -o command=` | through `util.run`: raises |

`util.run` turns `FileNotFoundError` and `TimeoutExpired` into exit codes, but a refused exec
raises `PermissionError`, and that escapes.

**The sibling leaf `codex-session-process` does three of these:**

- `util.run` converts a refused program into an exit code;
- `util.session_pid` falls back to libproc on macOS;
- the walk takes the nearest of `codex` and `claude`, so it stops at Codex before a launching Claude (V8).

The rest of this plan builds on that. The callers it leaves running `ps`, `pgrep` or `lsof` are
`util.process_ppid_command`, `util.process_cwds`, `campaign._children_since` and
`campaign.jobs_before`, plus `util.process_started`, which degrades to None. After that leaf they
answer "unreadable" instead of crashing, and leaf 2 below gives them a reader that works in the
sandbox.

`session_pid` is called from:

- `cli.cmd_park`, `cli.cmd_stop_gate`, `cli._rebind_claim_to_this_session`;
- `graph._claim_pid`;
- `lease.Lease.acquire`;
- `roles.claim`, `roles.release`;
- `roles.reseat_after_reload`, which catches it, so `whoami` survives;
- `util.host_record` (from `crawlerwaker.run` and the GitHub waker).

---

## 3. Design

### Where the provider is chosen

One key, `dispatch.provider`, with the values `"claude"` (the default when the key is absent) or
`"codex"`. It is read by the same config layering as `dispatch.default_model` today (user, project,
`config.local.json`). A lane rule may carry `provider`, next to the `model` it already carries.
`resolve_model` returns a `(provider, model)` pair, and the model is validated against that
provider's catalog, never against the other one's.

### The seam

A new module `lib/showrunner/provider.py` defines one interface. `ClaudeProvider` is built by moving
today's functions behind it unchanged. `CodexProvider` is new. Everything in section 2 that branches
on the provider calls `provider.for_record(record)` or `provider.for_session(session)`, and
nothing else in the code names "claude" or "codex".

| Method | Claude (today's code) | Codex |
|---|---|---|
| `preflight(cfg, model)` | `claude_bin` exists; funding found | binary and version; `codex login status` rc 0; model in `debug models`; profile written (section 3, Refusal) |
| `command(record, model, prompt)` | `build_command` | `codex exec --json -s workspace-write -c approval_policy="never" -C <tree> [-m model] "<prompt>"`, stdin `/dev/null` |
| `session_id(log)` | the uuid chosen before launch | the `thread_id` of the first `thread.started` line in `session.log` (S1) |
| `resume_command(id, msg)` | `claude --resume` | `codex exec -s workspace-write -C <tree> resume <id> "<msg>"` (restating the sandbox, S7) |
| `env(tree, session)` | `crawler_env` + `funding_env` | `crawler_env` minus `CLAUDE_*`, plus `CODEX_HOME=<per-Crawler>` and `SHOWRUNNER_SESSION=<thread id>` on resume |
| `process_names` | `("claude",)` | `("codex",)` |
| `transcript(session)` | the Claude JSONL readers | a rollout reader (R1–R11) |
| `hooks(tree)` | `.claude/settings*.json` registration | `[[hooks]]` and `[hooks.state]` with trusted hashes in the per-Crawler `CODEX_HOME/config.toml` |
| `hook_payload(raw)` | today's payload | maps `apply_patch`'s patch text to the paths it touches; `Bash` is unchanged |
| `failure(line)` | `ERROR_MARKERS` | R9's texts and `turn.failed` |
| `carried()` | everything | the list in section 4 |

Claude's behaviour does not change. The first leaf moves the code without editing it, and the
existing suite runs unchanged against it.

**No fallback, in either direction.** A record names its provider when it is claimed, and every
later step (resume, relaunch, waker, doctor) reads it from the record. A Codex preflight that fails
refuses. It never starts Claude instead, and the reverse holds too.

### Refusal before any claim, worktree or spending

`spawn` runs `provider.preflight` before `campaign.claim`, before `worktree.spawn` and before any
model call. A Codex configuration is refused when any of these fail:

1. The `codex` binary is missing, or `codex --version` (run with the per-Crawler `CODEX_HOME`,
   P10) is not a version this plan was measured on.
2. `codex login status` exits non-zero (R13). An API key only in the environment does not count.
3. The model is not in `codex debug models` (C1, C2). Codex itself runs an unknown model on
   fallback metadata (R12).
4. The narrow permissions profile of section 1.3a cannot be written for this worktree, branch and
   campaign: the worktree's gitdir, objects, `refs/heads/<branch prefix>`,
   `logs/refs/heads/<branch prefix>`, `.showrunner/campaigns/<c>`, `.showrunner/locks` and loopback.
   A branch outside the prefix, or a lock root outside `.showrunner/locks`, is refused rather than
   widened.
5. A hook the Crawler must carry did not get a trusted hash (H1, H3).
6. `dispatch.permission_mode` asks for no sandbox. The bypass (X11) is never chosen by default.

### Process inspection that works in the sandbox

`codex-session-process` gives `run` and `session_pid` their sandbox answers (section 2). This plan
adds one reader, `util.proc_info(pid)` → `(ppid, comm, started)` through libproc
`proc_pidinfo(PROC_PIDTBSDINFO)` (X16), with sysctl `KERN_PROC_PID` (X15) as the second source. It
is used by `process_ppid_command`, `process_started`, `_children_since` and `jobs_before`. A child
list comes from `proc_listchildpids`, which was not measured here. `process_cwds` stays on `lsof`
and reports "unreadable" inside the sandbox: it is called from orchestrator-side `idle` and
`orphan_processes`, never from a Crawler's own command.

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
| game_loop `guard-writes` | works with a named change | as above, `apply_patch` paths parsed |
| game_loop `guard-mcp` | works with a named change | matcher `mcp__.*` (H9) |
| game_loop `crongate` | cannot work | Codex has no CronCreate; not carried |
| game_loop `limitgate` | cannot work as written | Codex limits come from `token_count.rate_limits` (R6), not a status line; a Codex limit reader replaces it |
| SRCode `ask-first`, `heavy-route` (PreToolUse) | works with a named change | registered and trusted per Crawler; `SRCODE_CLI` must reach the hook (H13 says it does) |
| showrunner `whoami` (SessionStart) | works | `additionalContext` (H12) |
| SRCode `crawler-start` (SessionStart) | works | same |
| showrunner `future-tense-gate`, `unresearched-gate`, `inert-crawler-gate`; game_loop `stopgate` (Stop) | work with a named change | a block continues the turn (H11); each reads the rollout through `provider.transcript` |
| game_loop `remindhook`, llm_chat `llm-chat-deliver` (PostToolUse, UserPromptSubmit) | work | `additionalContext` (H12) |
| showrunner `github-waker`, `crawler-waker`; game_loop `watchdog`; llm_chat `llm-chat-wake` (asyncRewake) | cannot work as hooks | H14; replaced by the external resume step above |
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
| A sandbox that survives resume on its own | S7 | built into `resume_command`; `doctor` checks the last `turn_context.sandbox_policy` of a running Codex Crawler |
| `packed-refs` writes | X9, W15 | `doctor` notes it; a `git pack-refs` inside the Crawler fails |
| Children killed with the session | R10, P5 | `reap` covers the Crawler's process group; the TUI is never used for a Crawler |

`spawn` prints one `NOT CARRIED (codex):` block at launch listing these rows, and `doctor`
checks each one for every running Codex Crawler. A degraded hook fails quietly in Codex (H3), so
`doctor` recomputes or lists each hook's `trustStatus` instead of trusting the registration.

---

## 5. The leaves

| # | Leaf | Files | Tests | After |
|---|---|---|---|---|
| 1 | **provider-seam**: `provider.py` with `ClaudeProvider` built by moving today's functions; call sites in section 2 go through it | `provider.py`, `dispatch.py`, `cli.py`, `util.py`, `lease.py`, `crawlerwaker.py`, `roles.py` | The existing suite unchanged; one test asserts `ClaudeProvider.command` gives exactly today's `build_command` argv; mutate the seam | — |
| 2 | **proc-inspect**: `util.proc_info` via libproc then sysctl, used by `process_ppid_command`, `process_started`, `_children_since`, `jobs_before`; `process_cwds` reports unreadable (`run`, `session_pid` and nearest-wins are `codex-session-process`'s) | `util.py`, `campaign.py` | With `ps`/`pgrep` refused: `reap`, `park`'s job check and the stop gate's job check give the same answer as with them; a recycled pid still reads as a different process | 1 and `codex-session-process` |
| 3 | **codex-preflight**: `dispatch.provider`, lane `provider`, `(provider, model)` from `resolve_model`, the six refusals | `provider.py`, `dispatch.py`, `config.py`, `cli.py` (spawn, doctor) | A fake `codex` script for each refusal: nothing claimed, no worktree, no `CODEX_HOME` left behind; Claude config unaffected | 1 |
| 4 | **codex-rollout**: rollout readers behind `provider.transcript` (activity, in flight, model, tokens, limits, failures, crash) | `provider.py`, `util.py`, `ownstate.py` | Fixture rollouts in the measured shapes R1–R11, including a killed turn and the reconnect loop | 1 |
| 5 | **codex-launch**: per-Crawler `CODEX_HOME` with the narrow profile (1.3a), `shell_environment_policy`, model; `command`, `session_id`, `resume_command`, `health` with `provider-unreachable` | `provider.py`, `dispatch.py`, `worktree.py` | A fake `codex` emitting `thread.started` / `turn.failed` / reconnect lines; resume argv restates the profile; reconnect lines with a still rollout read unreachable, a pending `function_call` with a still rollout does not | 3, 4 |
| 6 | **codex-hooks**: hook config and trusted hashes per Crawler; `apply_patch` payload mapping; Stop gates through the rollout reader; doctor trust check | `provider.py`, `lease.py`, `cli.py`, `reach.py`, `harness.py`, `templates/` | Each verdict in section 3 against fixture payloads; a changed hook reads degraded in `doctor` | 4, 5 |
| 7 | **codex-wake**: external resume for crawler-waker and llm_chat; `NOT CARRIED` block in spawn | `crawlerwaker.py`, `dispatch.py`, `cli.py` | A fake idle Codex Crawler is resumed with the message and the sandbox flag | 5 |

Leaves 2, 3 and 4 may run together after 1 (2 also waits for `codex-session-process`). Leaf 5
follows 3 and 4. Leaves 6 and 7 may run together after 5. The stale-lock spin (V5a) is its own
leaf, outside this list, and leaf 5 needs it before a Codex Crawler may claim from its worktree.

### Confirmed only with a signed-in Codex

- What `codex login status` prints for a ChatGPT plan and for a stored API key (C3), and the plan in `auth.json` (C4).
- Real `token_count.rate_limits` values, and whether `account/rateLimits/read` gives plan usage (R6, C5).
- The server's catalog from `codex debug models` and whether it matches `--bundled` (C1, C2).
- The real error bodies for an unknown model, a usage limit and a rate limit (R9).
- That hooks, sandbox and resume behave the same over the real transport. These measurements turned websockets off.
- The shell's parent under the TUI (P6), and nested tool calls in code mode (H16).

---

## 6. Open decisions

| Decision | Options | Recommendation |
|---|---|---|
| Fence | narrow profile (1.3a) / wide profile / `--add-dir` (X7) / no sandbox (X11) | The narrow profile, selected with `-c default_permissions=<name>` (W16). The wide one lets a Crawler move `main` and rewrite the hooks that guard it (W3, W10). `--add-dir` does not allow a commit. |
| What the narrow profile still opens | accept / move writes out of the Crawler | Accept the object store and `showrunner/*` refs, which a Claude Crawler can write today. Move the campaign record and other Crawlers' scratch out of reach later by having `close` and `claim` go through a showrunner process outside the sandbox; that is a larger change and not needed to start. |
| Approval policy | `never` / `on-request` | `never`: exec rejects every request anyway (X1), and the rejection only costs turns. |
| Secrets in shell commands | default (P7) / `ignore_default_excludes=false` (P8) / an exclude list (P9) | `ignore_default_excludes=false`. No showrunner variable a command needs matches `*KEY*`, `*SECRET*` or `*TOKEN*` (P8 kept `PLAIN`), and hooks still receive the full environment (H13). |
| How a command knows its session | `CODEX_THREAD_ID` (P4) / `SHOWRUNNER_SESSION` set on resume | `CodexProvider.env` removes every `CLAUDE_*` variable, and `caller_session` reads `CODEX_THREAD_ID` after `SHOWRUNNER_SESSION` and before the Claude ones. It names the thread in every shell command, first turn or resumed. |
| Paying | ChatGPT plan / API key | Accept either, refuse when `login status` is non-zero, and record which one `spawn` saw. Park on `usage_limit_reached` (R9), as Claude Crawlers park on a usage limit. |
| `exec` or the TUI | `exec` / TUI | `exec`. The TUI leaves an app-server daemon behind (P5) and needs a keypress to start. |
| Codex version | pin / follow | Pin the measured version in preflight (refusal 1) and re-measure before raising it. Where a flag may go depends on the subcommand (S10), and a hook stops running silently when its trusted hash no longer matches (H3). |
