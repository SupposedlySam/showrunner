"""The seam a Crawler's provider plugs into: which CLI starts it, resumes it, what environment
it runs in, and how its session record is read.

A Crawler record names its provider in `provider`. An absent value is Claude, which is what every
record written before the key existed means. Every step that starts or reads a Crawler's session
asks `for_record(record)` and never decides the provider itself, so a resume, a relaunch and a
first launch cannot disagree about which CLI owns the session.

**No fallback.** An unknown provider name is refused. Starting Claude for a record that names
something else would run a different agent, on a different account, under a record that says
otherwise.

Each provider has four methods: `command`, `resume_command`, `env` and `transcript`.
`ClaudeProvider` calls the functions `dispatch` has always used. `CodexProvider` builds the argv
and environment the Codex plan measured (docs/plans/codex-crawlers.md, section 3), and reads a
Codex session's rollout file through `CodexTranscript`.

Both transcript readers answer the same four questions in the same shapes: `activity()`,
`last_action()`, `in_flight()` and `acted_after(t)`. An answer that could not be read is None
with a reason, never "none": a reader that cannot find or parse its file would otherwise report
a working Crawler as idle.

Import direction: this module imports `dispatch`, and `dispatch` imports this one inside the
functions that use it. `ClaudeProvider` is made of dispatch's functions, so that is the
dependency that exists; and calling them through the module at call time keeps a test that
replaces `dispatch.build_command` effective here too.
"""

import glob
import json
import os
import re

from . import dispatch, util
from .util import Refused

CLAUDE = "claude"
CODEX = "codex"

# The Codex binary. A config key for it belongs with the rest of the Codex configuration, which
# nothing reads yet; until then nothing a person can configure starts Codex either.
CODEX_BIN = "codex"


def for_record(record):
    """The provider that owns `record`'s session. Absent means Claude; unknown is refused."""
    name = record.get("provider")
    if name is None or name == CLAUDE:
        return ClaudeProvider()
    if name == CODEX:
        return CodexProvider()
    raise Refused("%s names provider %r, which showrunner does not know (it knows %s, %s). "
                  "It is not started on Claude instead: the record says another provider owns "
                  "its session." % (record.get("crawler") or record.get("leaf") or "this record",
                                    name, CLAUDE, CODEX), code=3)


class ClaudeTranscript(object):
    """A Claude session's JSONL transcript, read with util's readers.

    `activity()` derives the file from `tree` and `session`, as `util.transcript_activity`
    does; built from a path alone, it answers with the reason no transcript can be derived.
    """

    def __init__(self, path, tree=None, session=None):
        self.path = path
        self.tree = tree
        self.session = session

    def activity(self):
        return util.transcript_activity(self.tree, self.session)

    def last_action(self):
        return util.transcript_last_action(self.path)

    def in_flight(self):
        return util.transcript_in_flight(self.path)

    def acted_after(self, refused):
        return util.acted_after_refusal(self.path, refused)


class ClaudeProvider(object):
    name = CLAUDE

    def command(self, cfg, record, model, prompt, *, session):
        return dispatch.build_command(cfg, record, model, session, prompt)

    def resume_command(self, cfg, record, model, prompt, *, session, thread):
        """Claude resumes by the session id chosen before launch, so `thread` must be None."""
        if thread is not None:
            raise Refused("%s is a Claude session, resumed by its session id, but a provider "
                          "thread id %r was passed too: the record and its provider disagree"
                          % (record.get("crawler"), thread), code=3)
        cmd = dispatch.build_command(cfg, record, model, session, prompt)
        cmd[cmd.index("--session-id")] = "--resume"
        return cmd

    def env(self, cfg, record, wt, *, session, srcode_token=dispatch.KEEP_TOKEN,
            funding=({}, ())):
        """`funding` is `dispatch.funding_env`'s (set, drop) pair."""
        funding_set, funding_drop = funding
        return dispatch._session_env(cfg, record, wt, session, srcode_token,
                                     funding_set, funding_drop)

    def transcript(self, record, wt):
        session = record.get("session")
        return ClaudeTranscript(util.transcript_path(wt, session), tree=wt, session=session)


# A Codex Crawler is fenced by the narrow permissions profile its per-Crawler config.toml selects.
# `-s`/`--sandbox` overrides that profile in either order (plan S13, S17), and the bypass removes
# every fence (X11), so none of these is ever on a Codex argv.
CODEX_NEVER = ("-s", "--sandbox", "--dangerously-bypass-approvals-and-sandbox")

# The launcher's own Codex session and sandbox: Codex sets all three in a shell command's
# environment (P4), so showrunner run from inside a Codex session inherits them. A Crawler's hooks receive its whole environment and Codex gives them no CODEX_THREAD_ID of their
# own (H13), so an inherited value would name the launcher's thread, not the Crawler's. Every
# other CODEX_* name is kept: CODEX_API_KEY can be the credential (A12).
CODEX_PARENT_SESSION = ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_SANDBOX")


def _codex_head(cfg, record):
    # stdin is /dev/null at every launch site, which is what starts a `codex exec` turn (S5).
    return [CODEX_BIN, "exec", "--json", "-C", cfg.abspath(record["worktree"])]


class CodexProvider(object):
    name = CODEX

    def command(self, cfg, record, model, prompt, *, session):
        """`session` is showrunner's id; Codex cannot take one on its argv (S2), so it travels
        in `env` and is not used here.

        `--` goes before the prompt: a brief can start with a dash (a `---` front-matter line),
        and Codex refuses that as an unknown argument instead of reading it as the prompt.
        """
        return _codex_head(cfg, record) + (["-m", model] if model else []) + ["--", prompt]

    def resume_command(self, cfg, record, model, prompt, *, session, thread):
        """`thread` is the Codex thread id from the first turn's `thread.started` line, a
        different value from showrunner's `session`. `-C` goes before `resume` (S10)."""
        who = record.get("crawler")
        if not thread:
            raise Refused("%s has no Codex thread id recorded, so its Codex session cannot be "
                          "resumed" % who, code=3)
        if thread == session:
            raise Refused("%s: the Codex thread id passed is showrunner's session id %s. They "
                          "are two different values; resuming by the session id would name a "
                          "thread Codex never made" % (who, session), code=3)
        return (_codex_head(cfg, record) + ["resume", thread]
                + (["-m", model] if model else []) + ["--", prompt])

    def env(self, cfg, record, wt, *, session, srcode_token=dispatch.KEEP_TOKEN, funding=({}, ()),
            codex_home=None):
        """crawler_env's environment with no CLAUDE_* name and no Anthropic credential, plus
        CODEX_HOME and showrunner's session id in SHOWRUNNER_SESSION and SHOWRUNNER_CRAWLER.

        Refuses without `codex_home`: every Codex invocation writes into CODEX_HOME, and without
        one that is the person's own ~/.codex (P10). Refuses a funding that sets a value: the
        only one is an Anthropic API key.
        """
        who = record.get("crawler")
        if not codex_home:
            raise Refused("%s: a Codex Crawler needs its own CODEX_HOME; without one Codex writes "
                          "into the person's own home" % who, code=3)
        funding_set, _ = funding
        if funding_set:
            raise Refused("%s: key funding sets %s, an Anthropic credential a Codex Crawler is "
                          "never given" % (who, ", ".join(sorted(funding_set))), code=3)
        env = dispatch._session_env(cfg, record, wt, session, srcode_token, {}, ())
        for name in list(env):
            if name.startswith("CLAUDE_") or name.startswith("ANTHROPIC_"):
                del env[name]
        for name in dispatch.FUNDING_STRIPPED + CODEX_PARENT_SESSION:
            env.pop(name, None)
        env.update(CODEX_HOME=codex_home, SHOWRUNNER_SESSION=session, SHOWRUNNER_CRAWLER=session)
        return env

    def transcript(self, record, wt):
        """The reader for this Crawler's rollout. Refuses a record that does not name both the
        Codex home and the thread: without either the file cannot be found, and a reader built
        anyway could only answer "unknown" to every question."""
        missing = [k for k in ("codex_home", "thread") if not record.get(k)]
        if missing:
            raise Refused("%s: the record carries no %s, so its Codex rollout cannot be found and "
                          "whether this Crawler is working, idle or mid-call is unknown, not none"
                          % (record.get("crawler"), " and no ".join(missing)), code=3)
        return CodexTranscript(record["codex_home"], record["thread"])


# ---- Codex rollouts -------------------------------------------------------------------------
#
# Codex 0.180.0 writes one JSON object per line to
# CODEX_HOME/sessions/<yyyy>/<mm>/<dd>/rollout-<yyyy-mm-ddThh-mm-ss>-<thread>.jsonl, each
# {timestamp, ordinal, type, payload}. A resume appends to the same file. Every rule below was
# measured on 0.180.0 rollouts, or read in its source at tag rust-v0.180.0 (commit cc8ab2ea)
# where the file is named.

# Top-level line types (codex-rs/rollout/src/policy.rs). The last five were read, never seen.
ROLLOUT_TYPES = frozenset((
    "session_meta", "event_msg", "response_item", "world_state", "turn_context",
    "token_usage_record", "compacted", "inter_agent_communication", "realtime_item",
    "retained_context", "security_risk_score", "dynamic_tools_updated"))

# `response_item` payload types (codex-rs/protocol/src/models.rs, `enum ResponseItem`). Types
# that never take an output, such as reasoning, web search and image generation, are known too:
# an item showrunner can name is not an unknown one. `other` is what Codex itself writes for an
# item it could not name, so it stays unknown.
ROLLOUT_ITEMS = frozenset((
    "additional_tools", "message", "agent_message", "reasoning", "local_shell_call",
    "function_call", "tool_search_call", "function_call_output", "custom_tool_call",
    "custom_tool_call_output", "tool_search_output", "web_search_call", "image_generation_call",
    "compaction", "compaction_summary", "configuration_update", "compaction_trigger",
    "context_compaction"))

# A call and its output pair by call id within one family
# (codex-rs/core/src/context_manager/normalize.rs). A local_shell_call pairs only when it
# carries a call_id.
ROLLOUT_CALLS = {"function_call": "function", "local_shell_call": "function",
                 "custom_tool_call": "custom", "tool_search_call": "tool_search"}
ROLLOUT_OUTPUTS = {"function_call_output": "function", "custom_tool_call_output": "custom",
                   "tool_search_output": "tool_search"}
# Model actions Codex runs itself and never answers with an output line.
ROLLOUT_SELF_ANSWERED = ("web_search_call", "image_generation_call")
TURN_ENDS = ("task_complete", "turn_aborted")

# The output Codex writes in a tool's name when SIGINT or SIGTERM aborts the turn
# (codex-rs/core/src/tools/context.rs, `AbortedToolOutput`): the host writing, not the session.
_HOST_ABORT_OUTPUT = re.compile(
    r"\A(?:Wall time: \d+\.\d seconds\naborted by user|aborted by user after \d+\.\ds)\Z")

ROLLOUT_LAST_ACTION_TAIL = 262144
_ROLLOUT_TIME = len("yyyy-mm-ddThh-mm-ss")


def _rollout_lines(path, tail=None):
    """([(rec or None, problem or None)], started_at_zero) for a rollout, or raises OSError.

    `problem` is "half-written" for an unparseable last line with no newline, "unparseable" for
    any other line that is not a JSON object. With `tail`, the line the seek cut is dropped.
    """
    with open(path, "rb") as fh:
        start = 0
        if tail is not None:
            fh.seek(0, 2)
            start = max(0, fh.tell() - tail)
            fh.seek(start)
        data = fh.read()
    raws = data.split(b"\n")
    if start > 0:
        raws = raws[1:]
    out = []
    for i, raw in enumerate(raws):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            rec = None
        if isinstance(rec, dict):
            out.append((rec, None))
        else:
            out.append((None, "half-written" if i == len(raws) - 1 else "unparseable"))
    return out, start == 0


def _payload(rec):
    p = rec.get("payload") if isinstance(rec, dict) else None
    return p if isinstance(p, dict) else {}


def _unknown(rec):
    """The unknown type a rollout line carries, or None for a known line."""
    kind = rec.get("type")
    if kind not in ROLLOUT_TYPES:
        return "line type %r" % (kind,)
    if kind == "response_item" and _payload(rec).get("type") not in ROLLOUT_ITEMS:
        return "response_item type %r" % (_payload(rec).get("type"),)
    return None


def _event(rec, *names):
    return rec.get("type") == "event_msg" and _payload(rec).get("type") in names


def _call(rec):
    """(family, call_id) for a response_item that waits for an output, or None."""
    p = _payload(rec)
    if rec.get("type") == "response_item" and p.get("type") in ROLLOUT_CALLS and p.get("call_id"):
        return ROLLOUT_CALLS[p["type"]], p["call_id"]
    return None


def _output(rec):
    p = _payload(rec)
    if rec.get("type") == "response_item" and p.get("type") in ROLLOUT_OUTPUTS and p.get("call_id"):
        return ROLLOUT_OUTPUTS[p["type"]], p["call_id"]
    return None


def _output_text(out):
    if isinstance(out, str):
        return out
    if isinstance(out, list):
        return "\n".join(str(c.get("text") or "") for c in out if isinstance(c, dict))
    return ""


def _args(raw):
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return {}
    return val if isinstance(val, dict) else {}


def _rollout_call_text(p):
    """A rollout call as "tool: detail", one line, at most 160 characters."""
    kind = p.get("type")
    if kind == "local_shell_call":
        action = p.get("action") if isinstance(p.get("action"), dict) else {}
        name, detail = "local_shell", " ".join(str(a) for a in action.get("command") or [])
    elif kind == "custom_tool_call":
        name, detail = p.get("name"), p.get("input") or ""
    elif kind == "tool_search_call":
        name, detail = "tool_search", _args(p.get("arguments")).get("query") or ""
    elif kind in ROLLOUT_SELF_ANSWERED:
        name, detail = kind, ""
    else:
        args = _args(p.get("arguments"))
        name = "%s__%s" % (p["namespace"], p.get("name")) if p.get("namespace") else p.get("name")
        detail = (args.get("cmd") or args.get("command") or args.get("file_path")
                  or args.get("description") or "")
    return ("%s: %s" % (name, str(detail).replace("\n", " ")))[:160]


def _acting(rec):
    """Is this rollout line the SESSION acting, rather than the host writing on its own?

    The session acts when the model calls a tool, a tool it called returns, or the model replies
    with text. Not acting: the output Codex writes in a tool's name when the turn is aborted, the
    `<turn_aborted>` user message after it, reasoning alone, and every event_msg, turn_context,
    token and world_state line, which the host writes whether or not anybody is working.
    """
    if rec.get("type") != "response_item":
        return False
    p = _payload(rec)
    kind = p.get("type")
    if kind in ROLLOUT_CALLS or kind in ROLLOUT_SELF_ANSWERED:
        return True
    if kind in ROLLOUT_OUTPUTS:
        return not _HOST_ABORT_OUTPUT.match(_output_text(p.get("output")))
    if kind == "message" and p.get("role") == "assistant":
        return any(isinstance(c, dict) and str(c.get("text") or "").strip()
                   for c in p.get("content") or [])
    return False


class CodexTranscript(object):
    """A Codex session's rollout, found under `codex_home` by its thread id.

    The file is found again on every read: a reader is asked over time, and the rollout appears
    only when the first turn starts. "No file yet" and "more than one file" are each an unknown
    answer with its reason, never "no activity".

    What the rollout cannot say. A SIGKILL leaves it exactly as it was, so an open turn is
    running or killed and only a process check can tell which. A reconnect loop leaves it still
    after the user message; Codex prints the reconnect errors only on its `--json` stdout, along
    with warnings and stream errors (codex-rs/rollout/src/policy.rs). A turn that failed is in
    the rollout: `task_complete` carries `error` when the turn did not succeed, so
    `task_complete` alone is not success. Text a tool printed is never a failure of the turn.
    """

    def __init__(self, codex_home, thread):
        self.codex_home = codex_home
        self.thread = thread

    def locate(self):
        """(path, None) for the one rollout naming this thread, else (None, why)."""
        home = os.path.expanduser(str(self.codex_home))
        pat = os.path.join(glob.escape(home), "sessions", "*", "*", "*",
                           "rollout-*-%s.jsonl" % glob.escape(str(self.thread)))
        suffix = "-%s.jsonl" % self.thread
        found = sorted(p for p in glob.glob(pat)
                       if os.path.basename(p) == "rollout-" + os.path.basename(p)[
                           len("rollout-"):len("rollout-") + _ROLLOUT_TIME] + suffix)
        if len(found) == 1:
            return found[0], None
        if not found:
            return None, ("no rollout yet for thread %s under %s -- NOT evidence that the "
                          "session is idle, only that no file names it there"
                          % (self.thread, os.path.join(home, "sessions")))
        return None, ("%d rollouts name thread %s (%s), so which one is this session's is "
                      "unknown" % (len(found), self.thread, ", ".join(found)))

    def _read(self, tail=None):
        """(lines, from_zero, path, why): lines is None when the rollout was not read."""
        path, why = self.locate()
        if path is None:
            return None, False, None, why
        try:
            lines, zero = _rollout_lines(path, tail)
        except OSError as exc:
            return None, False, path, "could not read %s (%s)" % (
                path, getattr(exc, "strerror", None) or exc)
        return lines, zero, path, None

    def _lines_or_refuse(self):
        lines, _, _, why = self._read()
        if lines is None:
            raise Refused("Codex thread %s: %s" % (self.thread, why), code=3)
        return [rec for rec, _ in lines if rec is not None]

    # -- the questions both providers answer, in the Claude readers' shapes --

    def activity(self):
        """{"path", "idle", "mtime", "source", "why"}, as `util.transcript_activity` gives."""
        path, why = self.locate()
        if path is None:
            return {"path": None, "idle": None, "mtime": None, "source": None, "why": why}
        try:
            mtime = int(os.path.getmtime(path))
        except OSError as exc:
            return {"path": path, "idle": None, "mtime": None, "source": None,
                    "why": "could not read %s (%s) -- NOT evidence that the session is silent"
                           % (path, exc.__class__.__name__)}
        return {"path": path, "idle": max(0, util.now() - mtime), "mtime": mtime,
                "source": path, "why": ""}

    def last_action(self):
        """The last call the rollout records, as "tool: detail", or None.

        Read from the tail; when the tail holds no call and the file is longer than it, the
        whole file is read, because the last call can sit before the tail.
        """
        lines, zero, _, _ = self._read(ROLLOUT_LAST_ACTION_TAIL)
        if lines is None:
            return None
        for _ in range(2):
            for rec, _ in reversed(lines):
                p = _payload(rec)
                if rec is not None and rec.get("type") == "response_item" and (
                        p.get("type") in ROLLOUT_CALLS or p.get("type") in ROLLOUT_SELF_ANSWERED):
                    return _rollout_call_text(p)
            if zero:
                return None
            lines, zero, _, _ = self._read()
            if lines is None:
                return None
        return None

    def in_flight(self):
        """(state, text) for the CURRENT turn, the lines after the last `task_started`.

        "none" when that turn ended (`task_complete` or `turn_aborted`), whatever earlier turns
        left open: a resume never writes an output for a call a killed turn left behind. Else
        "in_flight" with the last call that has no output of its own family and id. Else None
        when the turn holds a line of unknown type or the last line is half-written, since the
        missing output could be in it; else "none". Read whole, like Claude's.
        """
        lines, _, path, why = self._read()
        if lines is None:
            return None, why
        begin = 0
        for i in range(len(lines) - 1, -1, -1):
            if lines[i][0] is not None and _event(lines[i][0], "task_started"):
                begin = i
                break
        turn = lines[begin:]
        if any(rec is not None and _event(rec, *TURN_ENDS) for rec, _ in turn):
            return "none", None
        open_calls, answered = [], set()
        for rec, _ in turn:
            if rec is None:
                continue
            if _call(rec):
                open_calls.append(rec)
            elif _output(rec):
                answered.add(_output(rec))
        for rec in reversed(open_calls):
            if _call(rec) not in answered:
                return "in_flight", _rollout_call_text(_payload(rec))
        for rec, problem in turn:
            if problem == "half-written":
                return None, "%s: the last line is half-written, so what it holds is unknown" % path
            if problem:
                return None, "%s: a line of the current turn is not JSON" % path
            if _unknown(rec):
                return None, "%s: the current turn holds an unknown %s" % (path, _unknown(rec))
        return "none", None

    def acted_after(self, refused):
        """Did the session act after a refusal recorded at `refused` (epoch seconds)?

        True/False, or None when the rollout could not be read. The refusal is written at
        second resolution and the refused turn's last line can land inside that same second, so
        only an acting line dated a full second after it counts, as in the Claude reader.
        Read from the tail; when nothing acting is found there and the tail starts after the
        refusal, the whole file is read. With nothing acting found, a half-written last line or
        a line of unknown type dated at or after the refusal is None, since it could be acting.
        """
        lines, zero, _, _ = self._read(util.TRANSCRIPT_TAIL)
        if lines is None:
            return None
        recs = [rec for rec, _ in lines if rec is not None]
        if any(_acting(r) and (util._entry_epoch(r) or 0) >= refused + 1 for r in recs):
            return True
        first = next((util._entry_epoch(r) for r in recs if util._entry_epoch(r) is not None),
                     None)
        if not zero and (first is None or first >= refused + 1):
            lines, zero, _, _ = self._read()
            if lines is None:
                return None
            recs = [rec for rec, _ in lines if rec is not None]
            if any(_acting(r) and (util._entry_epoch(r) or 0) >= refused + 1 for r in recs):
                return True
        if lines and lines[-1][1] == "half-written":
            return None
        if any(_unknown(r) and (util._entry_epoch(r) is None or util._entry_epoch(r) >= refused)
               for r in recs):
            return None
        return False

    # -- Codex only --

    def turns(self):
        """One dict per turn, in file order.

        {turn_id, model, started_at, ended_at, state, error, error_info, abort_reason,
        duration_ms, usage}. `state` is "completed" (task_complete with no error), "failed"
        (task_complete with an error), "aborted" (turn_aborted), "cut_off" (no end, and a later
        turn started: the turn a kill and a resume left behind) or "open" (no end and the last
        turn: running, or killed, which the file cannot say). `usage` is that turn's last
        `turn_token_usage`, None when none was written. Times are epoch seconds of the lines.
        Raises Refused when the rollout cannot be found or read.
        """
        out, by_id, cur = [], {}, None
        for rec in self._lines_or_refuse():
            p = _payload(rec)
            tid = p.get("turn_id")
            if _event(rec, "task_started"):
                if cur is not None and cur["state"] == "open":
                    cur["state"] = "cut_off"
                cur = dict(turn_id=tid, model=None, started_at=util._entry_epoch(rec),
                           ended_at=None, state="open", error=None, error_info=None,
                           abort_reason=None, duration_ms=None, usage=None)
                out.append(cur)
                by_id[tid] = cur
                continue
            turn = by_id.get(tid, cur) if tid else cur
            if turn is None:
                continue
            if rec.get("type") == "turn_context" and p.get("model"):
                turn["model"] = p["model"]
            elif rec.get("type") == "token_usage_record" and isinstance(
                    p.get("turn_token_usage"), dict):
                turn["usage"] = p["turn_token_usage"]
            elif _event(rec, *TURN_ENDS):
                turn["ended_at"] = util._entry_epoch(rec)
                turn["duration_ms"] = p.get("duration_ms")
                if p.get("type") == "turn_aborted":
                    turn["state"], turn["abort_reason"] = "aborted", p.get("reason")
                elif p.get("error"):
                    err = p["error"] if isinstance(p["error"], dict) else {"message": p["error"]}
                    turn["state"] = "failed"
                    turn["error"], turn["error_info"] = err.get("message"), err.get(
                        "codex_error_info")
                else:
                    turn["state"] = "completed"
        return out

    def usage(self):
        """The thread's newest token total, or None when no usage line was written.

        The last `token_usage_record.thread_token_usage`, else the last `token_count`'s
        `total_token_usage`. A `token_count` with `info: null`, which a usage-limit refusal
        writes, says nothing about usage and does not reset it to zero.
        """
        record, count = None, None
        for rec in self._lines_or_refuse():
            p = _payload(rec)
            if rec.get("type") == "token_usage_record" and isinstance(
                    p.get("thread_token_usage"), dict):
                record = p["thread_token_usage"]
            elif _event(rec, "token_count") and isinstance(p.get("info"), dict) and isinstance(
                    p["info"].get("total_token_usage"), dict):
                count = p["info"]["total_token_usage"]
        return record if record is not None else count

    def rate_limits(self):
        """The newest `token_count.rate_limits` as written, null fields left None; None when
        no `token_count` line exists."""
        found = None
        for rec in self._lines_or_refuse():
            if _event(rec, "token_count"):
                found = _payload(rec).get("rate_limits")
        return found

    def models(self):
        """The distinct models the turns ran on, in turn order."""
        out = []
        for t in self.turns():
            if t["model"] and t["model"] not in out:
                out.append(t["model"])
        return out
