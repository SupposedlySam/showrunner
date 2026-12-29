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
and environment the Codex plan measured (docs/plans/codex-crawlers.md, section 3), and cannot
read its session records yet.

Import direction: this module imports `dispatch`, and `dispatch` imports this one inside the
functions that use it. `ClaudeProvider` is made of dispatch's functions, so that is the
dependency that exists; and calling them through the module at call time keeps a test that
replaces `dispatch.build_command` effective here too.
"""

import os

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
    """A Claude session's JSONL transcript, read with util's readers."""

    def __init__(self, path):
        self.path = path

    def in_flight(self):
        return util.transcript_in_flight(self.path)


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
        return ClaudeTranscript(util.transcript_path(wt, record.get("session")))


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
        raise Refused("%s: Codex session records cannot be read yet, so whether this Crawler is "
                      "working, idle or mid-call is unknown, not none" % record.get("crawler"),
                      code=3)
