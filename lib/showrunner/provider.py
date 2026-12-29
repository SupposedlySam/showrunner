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

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile

from . import dispatch, util
from .util import Refused

CLAUDE = "claude"
CODEX = "codex"

def for_name(name):
    """The provider called `name`, as `dispatch.resolve_provider` returns it."""
    return for_record({"provider": name, "crawler": "this Crawler"})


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

    def preflight(self, cfg, model, **_):
        """Nothing: a Claude spawn has always been checked by the steps around this call, and
        it runs no process and prints nothing here."""
        return None

    def launch_refusal(self):
        return None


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
    return [dispatch.codex_bin(cfg), "exec", "--json", "-C", cfg.abspath(record["worktree"])]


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

    def preflight(self, cfg, model, *, model_key=None, crawler, branch, worktree, where=None,
                  steps=None, facts=None):
        """Every check a Codex Crawler needs before anything is made for it, in order, each its
        own refusal (`Refused`, code 3). See `codex_preflight`."""
        return codex_preflight(cfg, model, model_key=model_key, crawler=crawler, branch=branch,
                               worktree=worktree, where=where, steps=steps, facts=facts)

    def launch_refusal(self):
        return CODEX_LAUNCH_REFUSAL


# THE ONE PLACE A CHECKED CODEX SETUP IS STILL NOT STARTED. Launching needs the per-Crawler home,
# its hooks and a session reader, which do not exist yet; a setup that passes every check is
# refused here, before anything is claimed or made.
CODEX_LAUNCH_REFUSAL = ("showrunner can check a Codex setup but cannot launch one yet. Every "
                        "check passed; nothing was created: no worktree, branch, scratch, "
                        "session binding or claim.")

# The Codex versions these checks and the plan's measurements were made against. Another
# version may parse the profile differently, so it is refused rather than trusted.
CODEX_VERSIONS = ("0.180.0",)

CODEX_PROFILE = "narrow"

# Removed from every check's environment. A key that exists only in the launcher's environment
# must not make a check pass, and the launcher's own Codex session must not be the one checked.
CODEX_CALL_STRIPPED = ("CODEX_API_KEY", "OPENAI_API_KEY", "CODEX_ACCESS_TOKEN") \
    + CODEX_PARENT_SESSION

# `codex login status` exits 0 when a credential is stored, and does not send it anywhere.
LOGIN_RC0_PROVES = ("rc 0 proves a credential is stored, not that it works: Codex checks it "
                    "when a request is sent")


def person_auth_path(environ=None):
    """The person's own Codex credential file: `$CODEX_HOME/auth.json`, else
    `~/.codex/auth.json`. Never opened here; only linked into a temporary home."""
    environ = os.environ if environ is None else environ
    home = environ.get("CODEX_HOME")
    if home:
        return os.path.join(os.path.expanduser(home), "auth.json")
    return os.path.join(os.path.expanduser("~"), ".codex", "auth.json")


def _remove_home(home):
    """Remove a temporary Codex home. The `auth.json` link is unlinked, never followed, before
    the rest goes; `rmtree` unlinks any other link in it too."""
    link = os.path.join(home, "auth.json")
    if os.path.islink(link):
        os.unlink(link)
    shutil.rmtree(home, ignore_errors=True)


@contextlib.contextmanager
def codex_home(person_auth):
    """A temporary CODEX_HOME (mode 0700, in the system temp folder, outside the repo) whose
    `auth.json` links to `person_auth`. Removed on every way out: refusal, success, exception
    and Ctrl-C. Every Codex call writes into its CODEX_HOME, so none is ever run with the
    person's own."""
    home = tempfile.mkdtemp(prefix="showrunner-codex-")
    try:
        os.chmod(home, 0o700)
        os.symlink(person_auth, os.path.join(home, "auth.json"))
        yield home
    finally:
        _remove_home(home)


def codex_call(binary, argv, home, seconds):
    """(rc, stdout, stderr) of `binary argv` with CODEX_HOME=`home`, stdin closed, in its own
    process group, killed with the group when it outlives `seconds`. A timeout is a refusal."""
    env = dict(os.environ)
    for name in CODEX_CALL_STRIPPED:
        env.pop(name, None)
    env["CODEX_HOME"] = home
    shown = "codex %s" % " ".join(argv)
    try:
        proc = subprocess.Popen([binary] + list(argv), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                text=True, start_new_session=True)
    except OSError as exc:
        raise Refused("`%s` could not start: %s (dispatch.codex_bin is %r)"
                      % (shown, exc, binary), code=3)
    try:
        out, err = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise Refused("`%s` did not finish within %s s, the limit for each Codex call "
                      "(dispatch.codex_call_seconds). It was stopped; nothing was created."
                      % (shown, seconds), code=3)
    except BaseException:
        _kill_group(proc)
        raise
    return proc.returncode, out or "", err or ""


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    proc.communicate()


def _toml_str(value):
    """`value` as a TOML basic string: `\\` and `"` escaped, control characters as \\uXXXX."""
    out = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ord(ch) < 0x20 or ord(ch) == 0x7f:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return '"%s"' % "".join(out)


def _inside(path, root):
    path, root = os.path.realpath(path), os.path.realpath(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def branch_prefix():
    """The prefix every branch `spawn` makes starts with, read from `worktree.branch_for`."""
    from . import worktree
    probe = worktree.branch_for("x")
    return probe[:probe.rindex("/") + 1]


def profile_roots(cfg, crawler, branch, worktree_path):
    """The paths outside its own tree the narrow profile lets a Crawler write, or `Refused`.

    Each condition here is one under which the narrow roots would not fence what they are meant
    to; it is refused and never widened, because the wider profile lets a Crawler move the main
    branch and rewrite the hooks that guard it.
    """
    from .util import git
    prefix = branch_prefix()
    if not branch.startswith(prefix) or branch == prefix:
        raise Refused("branch %r is outside %s, the only branches the narrow profile lets a "
                      "Codex Crawler write. It is not widened." % (branch, prefix), code=3)
    rc, out, err = git(["rev-parse", "--git-common-dir"], cwd=cfg.root)
    if rc != 0:
        raise Refused("git could not name the common git directory of %s: %s"
                      % (cfg.root, (err or out).strip()), code=3)
    common = out.strip()
    if not os.path.isabs(common):
        common = os.path.join(cfg.root, common)
    common = os.path.realpath(common)
    expected = os.path.realpath(os.path.join(cfg.root, ".git"))
    if common != expected:
        raise Refused("the git common directory is %s, not %s. The narrow profile grants paths "
                      "under the main checkout's .git, so it would not fence this layout. It is "
                      "not widened." % (common, expected), code=3)
    locks = os.path.join(cfg.root, ".showrunner", "locks")
    if not _inside(cfg.lock_root, locks):
        raise Refused("lock_root is %s, outside %s. Opening it to a Codex Crawler would grant "
                      "writes outside showrunner's locks. It is not widened."
                      % (cfg.lock_root, locks), code=3)
    if not cfg.campaign:
        raise Refused("this is the repo-wide campaign, whose record is .showrunner itself, "
                      "beside the hooks and config. The narrow profile grants a campaign's "
                      "folder, and here that folder is all of .showrunner, so it is refused. "
                      "Use a named campaign: `showrunner campaign use <name>`.", code=3)
    state = cfg.state_dir
    for label, path in (("scratch_root", cfg.scratch_root), ("graph.db", cfg.graph_db)):
        if not _inside(path, state):
            raise Refused("%s is %s, outside the campaign folder %s that the narrow profile "
                          "grants, so a Codex Crawler could not write it. It is not widened."
                          % (label, path, state), code=3)
    tail = prefix.rstrip("/")
    return [os.path.join(common, "worktrees", os.path.basename(worktree_path)),
            os.path.join(common, "objects"),
            os.path.join(common, "refs", "heads", tail),
            os.path.join(common, "logs", "refs", "heads", tail),
            state,
            cfg.lock_root]


def narrow_profile(roots, home, person_auth):
    """The text of a Codex config.toml selecting the narrow profile: `roots` writable, loopback
    allowed, both `auth.json` paths denied (each also by its real path, which Seatbelt compares
    when a path goes through a link such as /var to /private/var), `approval_policy = "never"`
    and Codex's default environment excludes kept."""
    entries = {}
    for root in roots:
        entries[root] = "write"
    for path in (os.path.join(home, "auth.json"), person_auth):
        entries[path] = "deny"
        parent = os.path.realpath(os.path.dirname(path))
        entries[os.path.join(parent, os.path.basename(path))] = "deny"
        if os.path.exists(path):
            entries[os.path.realpath(path)] = "deny"
    lines = ['default_permissions = %s' % _toml_str(CODEX_PROFILE),
             'approval_policy = "never"',
             "",
             "[shell_environment_policy]",
             "ignore_default_excludes = false",
             "",
             "[permissions.%s]" % CODEX_PROFILE,
             'extends = ":workspace"',
             "",
             "[permissions.%s.filesystem]" % CODEX_PROFILE]
    lines += ["%s = %s" % (_toml_str(path), _toml_str(mode)) for path, mode in entries.items()]
    lines += ["",
              "[permissions.%s.network]" % CODEX_PROFILE,
              "enabled = true",
              "",
              "[permissions.%s.network.domains]" % CODEX_PROFILE,
              '"127.0.0.1" = "allow"',
              ""]
    return "\n".join(lines)


def _catalog(text):
    data = json.loads(text)
    return [m for m in data.get("models") or [] if isinstance(m, dict) and m.get("slug")]


def codex_preflight(cfg, model, *, model_key=None, crawler, branch, worktree, where=None,
                    steps=None, facts=None):
    """Run the Codex checks in order; the first that fails raises `Refused` (code 3).

    Returns {"version", "funding", "auth", "roots", "notes"}. `where(key)` names the file a
    config key came from; `steps`, when given, receives one (verdict, text) per check as it
    passes, so a dry run can show how far a refused setup got; `facts`, when given, is the
    dict filled and returned, so what was learned before a refusal is still readable. Nothing here prints a credential
    or reads `auth.json`: the funding kind is read from `codex login status`, whose output also
    holds part of the key and is never shown.
    """
    where = where or (lambda key: "config")
    steps = steps if steps is not None else []
    result = facts if facts is not None else {}
    result["notes"] = []

    def passed(text):
        steps.append(("ok", text))

    if not model:
        raise Refused("no model is set for this Codex Crawler. Codex would pick one from a "
                      "config.toml the Crawler's home does not have, a model nobody chose. Set "
                      "a lane rule's `model`, `dispatch.models_by_lane.<lane>` or "
                      "`dispatch.default_model`.", code=3)
    binary = dispatch.codex_bin(cfg)
    resolved = binary if os.sep in binary else shutil.which(binary)
    if not resolved or not (os.path.isfile(resolved) and os.access(resolved, os.X_OK)):
        raise Refused("the Codex binary %r is not an executable file or on PATH. Set "
                      "dispatch.codex_bin to its path." % binary, code=3)
    seconds = dispatch.codex_call_seconds(cfg)
    auth = person_auth_path()
    result["auth"] = auth
    auth_missing = not os.path.lexists(auth)
    with codex_home(auth) as home:
        rc, out, err = codex_call(resolved, ["--version"], home, seconds)
        version = out.strip()
        if rc != 0 or version not in ["codex-cli %s" % v for v in CODEX_VERSIONS]:
            raise Refused("`codex --version` (%s) gave rc %d and %r. showrunner checks Codex "
                          "only at %s, the version its measurements were made on."
                          % (resolved, rc, (version or err.strip())[:120],
                             ", ".join(CODEX_VERSIONS)), code=3)
        result["version"] = version
        passed("%s at %s" % (version, resolved))

        if auth_missing:
            raise Refused("no Codex sign-in: %s does not exist. Sign in with `codex login` "
                          "(with CODEX_HOME set as it is now, or unset for ~/.codex)." % auth,
                          code=3)
        # Codex 0.180.0 prints its login status on stderr; both streams are read.
        rc, out, err = codex_call(resolved, ["login", "status"], home, seconds)
        out = out + err
        if rc != 0:
            raise Refused("`codex login status` gave rc %d with %s linked into a temporary "
                          "home, so Codex finds no usable sign-in there. Sign in with "
                          "`codex login`. (Its output is not shown: it can hold part of a key.)"
                          % (rc, auth), code=3)
        if "API key" in out:
            result["funding"] = "API key"
        elif "ChatGPT" in out:
            result["funding"] = "ChatGPT"
        else:
            result["funding"] = "unknown kind"
        passed("signed in (%s, auth.json %s); %s" % (result["funding"], auth, LOGIN_RC0_PROVES))

        rc, out, err = codex_call(resolved, ["debug", "models"], home, seconds)
        try:
            catalog = _catalog(out) if rc == 0 else None
        except (ValueError, AttributeError, TypeError):
            catalog = None
        if catalog is None:
            raise Refused("`codex debug models` gave rc %d and no catalog Codex could be "
                          "checked against: %s" % (rc, (err or out).strip()[:200]), code=3)
        slugs = [m["slug"] for m in catalog]
        if model not in slugs:
            listed = [m["slug"] for m in catalog if m.get("visibility") != "hide"]
            raise Refused("model %r (from %s, %s) is not one Codex lists. Codex lists: %s. A "
                          "default chosen for Claude is not passed to Codex."
                          % (model, model_key or "?", where(model_key) if model_key else "?",
                             ", ".join(listed) or "(none)"), code=3)
        passed("model %s is in Codex's catalog" % model)

        roots = profile_roots(cfg, crawler, branch, worktree)
        text = narrow_profile(roots, home, auth)
        with open(os.path.join(home, "config.toml"), "w") as fh:
            fh.write(text)
        rc, out, err = codex_call(resolved, ["sandbox", "-P", CODEX_PROFILE, "-C", cfg.root,
                                             "--", "true"], home, seconds)
        if rc != 0:
            hint = ""
            if any('"' in r for r in roots):
                hint = (" A path here contains a double quote, which Codex %s cannot write into "
                        "its sandbox policy." % result["version"])
            raise Refused("`codex sandbox -P %s` refused the profile written for %s (rc %d): "
                          "%s.%s" % (CODEX_PROFILE, crawler, rc, (err or out).strip()[:300],
                                     hint), code=3)
        result["roots"] = roots
        passed("narrow profile for %s on %s accepted (%d roots)" % (crawler, branch, len(roots)))

    mode = (cfg.data.get("dispatch") or {}).get("permission_mode")
    if mode == "bypassPermissions":
        raise Refused("dispatch.permission_mode is bypassPermissions (set in %s). For a Codex "
                      "Crawler that means running with no sandbox, which showrunner never "
                      "chooses. Remove the key: bypassPermissions is already the default for "
                      "Claude Crawlers, so removing it changes nothing for them."
                      % where("dispatch.permission_mode"), code=3)
    if mode is not None:
        note = ("dispatch.permission_mode %r is a Claude setting and is not applied to Codex, "
                "which runs approval_policy \"never\" under the narrow profile" % mode)
        result["notes"].append(note)
        steps.append(("note", note))
    else:
        passed("no permission mode asks for no sandbox")
    return result
