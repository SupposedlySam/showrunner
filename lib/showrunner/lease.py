"""One session per worktree — the holder is a live process, not a note in a record.

A worktree has an *owner* on paper and no *holder* in fact. `campaign.json` records which
Crawler was spawned into a tree, and nothing consults that at the moment a second session
opens the directory and starts editing. The only thing standing in the way today is that
`worktree.crawler_name` is deterministic, so a re-spawn of the same leaf collides on the path
— which refuses the ORCHESTRATOR'S own duplicate and says nothing to a stranger. A coincidence
of naming is not a mutex.

**Built on `locks.Lock`, not beside it.** The primitive is already right and already carries
the four states that matter — an atomic `mkdir`, a holder that is a live PID, a boot token so
a claim from a previous boot cannot be mistaken for a running one, and `UNREADABLE` refusing
to reclaim what it cannot prove dead. Re-implementing any of that here would produce a second
mutex that drifts from the first, and the failure mode of a drifted mutex is silence.

What this module adds is only what a *tree* needs that a *resource* does not:

* **A name derived from the tree**, so the lock root — one absolute path shared by every
  worktree, validated at config load — holds one entry per tree.
* **`pid_basis`**, because a lease's PID is discovered rather than handed over (WL-01: no PID
  reaches a hook), and a lease whose liveness rests on a weaker fact has to say so.
* **A session id beside the PID.** The PID answers "alive?"; the session id answers "who?".
  Re-entry by the same session is not a hijack, and only the session id can tell them apart.

**What a lease does NOT cover**, because a guard that overstates its reach buys false
confidence: it is a fact that only Claude Code hooks consult. A human in `vim`, a shell
script, a `git checkout` — none of them ask, and the lease does not stop them. And it protects
the *tree*: two sessions in different trees still share the git common dir, the lock root, the
graph and the campaign record. `worktree.audit_shared` enumerates that, and callers should
print it rather than re-derive it.
"""

import os
import re
import shutil

from . import locks
from .util import (CODEX_APP_SERVER_BASIS, now, rel, same_session, session_pid, short_session,
                   stamp)

PREFIX = "worktree:"
INTERACTIVE = "interactive"


def lease_name(tree):
    return "%s%s" % (PREFIX, tree)


def tree_for(cfg, path=None):
    """The managed worktree containing `path`, or None when it is not in one.

    Resolved against `worktree_root` rather than against "is this a linked worktree", because
    a lease covers the trees this orchestrator PLACED and nothing else. A linked worktree
    somebody made by hand is not one it put a Crawler in, and claiming authority over it would
    be a guard inventing its own jurisdiction.
    """
    root = cfg.worktree_root
    if not root:
        return None
    root = os.path.realpath(root)
    target = os.path.realpath(path or os.getcwd())
    if target == root or not target.startswith(root + os.sep):
        return None
    rest = target[len(root) + 1:].split(os.sep)
    return rest[0] if rest and rest[0] else None


class Lease:
    """A worktree lease. Thin on purpose — the mutex is `locks.Lock`."""

    def __init__(self, cfg, tree):
        self.cfg = cfg
        self.tree = tree
        self.lock = locks.Lock(cfg.lock_root, lease_name(tree))

    # -- introspection -----------------------------------------------------
    def state(self):
        """(state, holder) straight from the lock. Never reinterpreted here.

        A pass-through, and it must stay one. Any 'helpful' collapsing at this layer — treating
        UNREADABLE as free, say, or aging a HELD lease out — would be this module quietly
        holding a different liveness rule than the one the device lane enforces, and two layers
        disagreeing about the rules silently is the failure BOUNDARY.md exists for.

        The holder that comes back now CARRIES `pid_basis`, which it did not when this was
        written: `Lock.acquire` had a write side with no read side, so a caller taking the
        holder from here got the basis missing and printed "?" in the hijack report — the one
        place the field exists for. Fixed at the lock (d89ab28), which is the right layer; the
        local workaround that reached through `Lock._read` is deleted rather than kept beside
        it, because two ways to get the same field is how they start disagreeing.
        """
        return self.lock.state()

    def holder(self):
        return self.lock.holder()

    def held_by_other(self, session):
        """True only when a DIFFERENT session holds this tree and is alive.

        The narrowest of the four states, and the only one that licenses refusing somebody.
        Re-entry by the same session is not a hijack; a stale lease is not a hijack; an
        unreadable one is not adjudicable from here at all.
        """
        state, h = self.state()
        if state != locks.HELD or not h:
            return False, h
        if session and h.get("session") == session:
            return False, h
        return True, h

    # -- mutation ----------------------------------------------------------
    def acquire(self, session, who=INTERACTIVE, pid=None, basis=None, wait=0):
        """Take the lease for this session. Returns (ok, holder).

        The PID is discovered when not supplied — a dispatched Crawler has one recorded at
        spawn, an interactive session does not, and `session_pid` says which it got.
        """
        if pid is None:
            pid, basis = session_pid()
        if pid is None:
            # No process to point at means no liveness, and a lease with no liveness is a note
            # that outlives whoever wrote it — exactly the campaign-record situation this
            # module exists to replace. Refuse to take it rather than take a hollow one.
            return False, {"why": "no session process could be resolved (basis %r), so this "
                                  "lease would have no liveness at all" % (basis or "unknown")}
        extra = {"pid_basis": basis or "supplied", "tree": self.tree}
        ok = self.lock.acquire(pid, who, session=session, wait=wait, extra=extra)
        return ok, self.holder()

    def release(self, session=None, force=False):
        """Release. Ownership is checked by SESSION, not by pid.

        The pid was discovered by walking an ancestry, so the process releasing may legitimately
        be a different child of the same session than the one that acquired. Keying release on
        the pid would refuse the true owner and hand `--force` to routine use — and an escape
        hatch reached routinely stops being an escape hatch.

        A MISSING SESSION IS NOT A MATCHING ONE. The check used to read `if not force and
        session and ...`, so calling `release()` with no session at all skipped ownership
        entirely and took anybody's lease — the caller who knows least got the most authority,
        which is the wrong way round for the one mutation on a mutex. `force` is now the only
        way past the check, and it has to be said out loud.
        """
        h = self.lock.holder()
        if not h:
            return False, "not held"
        if not force and not same_session(h.get("session"), session):
            return False, ("held by session %s, not you (%s) — pass force only if you know that "
                           "session is gone" % (h.get("session") or "?", session or "no session"))
        try:
            self.lock.release(force=True)
        except locks.Unwritable as exc:
            return False, str(exc)
        return True, "released"


REMEDIES = """\
  1. Your own tree, same starting point — the usual answer:
       {sr} worktree fork --from {tree}
     New worktree and branch off the same base commit.

  2. Read-only. Stay, read, do not write. Reads are never guarded.

  3. Take it over — NOT BUILT YET (WL-06). Said plainly rather than printed as though it
     works: a remedy naming a command that does not exist is worse than no remedy, and this
     project has shipped that twice. Until it lands, a holder you know is gone is cleared with
     `{sr} lease status` to confirm the state, then by hand.

  4. Leave."""

# ONE list of remedies, formatted into both the prompt and the refusal. They were written as
# two copies and the second sentence of each disagreed within a day — INV: two layers must
# never disagree about the rules silently, and a remedy list is a rule the reader acts on.
OPTIONS = """\
This worktree is held by another live session.

  holder   {who}  (session {session}, pid {pid}, alive, this boot)
  since    {since}
  basis    {basis}
{caveat}
Your writes here will be DENIED while that holds: `worktree guard` is registered on
PreToolUse and refuses exactly this case. Pick one:

""" + REMEDIES

DENIED = """\
showrunner: DENIED — {what} inside worktree {tree}, which another LIVE session holds.

  holder   {who}  (session {session}, pid {pid}, alive, this boot)
  since    {since}
  basis    {basis}
{caveat}
Two sessions editing one tree lose work silently — the second write wins and neither session
is told. This is the lease refusing, not a permissions error, and retrying will not help.

""" + REMEDIES



def app_server_caveat(cfg, tree, holder):
    """The words a reader of a lease held through a Codex app-server needs, or "".

    The lease stays HELD: the app-server is alive, and a live holder is never reclaimed by a
    guess. But one app-server hosts many threads, so its pid proves only that the Codex app is
    running, not that the holder's thread is still open, and only the reader can find that out.
    So the reader is told that, and given the one path to remove once they know."""
    if (holder or {}).get("pid_basis") != CODEX_APP_SERVER_BASIS:
        return ""
    return ("  NOTE     pid %s is a Codex app-server, which hosts many threads. It proves only "
            "that\n           the Codex app is running, not that the holder's thread is open. "
            "Once you\n           know that thread is gone, remove the lease:\n"
            "             rm -r '%s'\n" % (holder.get("pid"), Lease(cfg, tree).lock.dir))

def enter(cfg, session, path=None, who=None):
    """SessionStart: work out who holds this tree and say so. Never blocks, never denies.

    SessionStart CANNOT block a session — that is a fact about the event, not a decision made
    here — so this is where the *prompt* lives and WL-05 is where the *enforcement* will. The
    two are kept apart on purpose: a prompt that reads like a refusal teaches a reader that
    refusals are advisory, and then the real one gets argued with.

    Returns (verdict, detail). Verdicts: 'not-a-worktree', 'acquired', 'own', 'hijack',
    'reclaimed', 'unreadable', 'no-liveness', 'unwritable'.
    """
    from . import events

    tree = tree_for(cfg, path)
    if not tree:
        # Silent. A session in the main checkout is the ordinary case, and an orchestrator that
        # narrates every non-event trains its reader to skim the one that matters.
        return "not-a-worktree", {}

    lease = Lease(cfg, tree)
    # SETTLED, for the same reason `Lock.acquire` uses it: this ACTS on the answer. An
    # UNREADABLE verdict here is a dead end that only a human can clear, and the commonest way
    # to see one is to read a lock another session is halfway through writing — which two
    # Crawlers starting in the same tree produce every time. A transient must not be handed to
    # somebody as a state requiring manual repair.
    state, h = lease.lock.settled_state()

    if state == locks.UNREADABLE:
        # Not adjudicable from here, and deliberately not "reclaim it and carry on". A partial
        # write by a LIVE holder reads exactly like a dead one; only a human can find out which.
        events.emit(cfg, "lease.unreadable", {"tree": tree, "session": session})
        return "unreadable", {"tree": tree, "holder": h or {}}

    if state == locks.HELD:
        if h and same_session(h.get("session"), session):
            return "own", {"tree": tree, "holder": h}
        # THE EVENT THIS WHOLE LEAF EXISTS TO PRODUCE. WL-05 may not build anything that
        # refuses until a hijack has actually been observed — no gate without a logged failure —
        # and a verdict printed to a terminal nobody kept is not an observation. The journal is
        # where it becomes one.
        events.emit(cfg, "lease.hijack", {
            "tree": tree,
            "intruder_session": session,
            "holder_session": h.get("session") if h else None,
            "holder_pid": h.get("pid") if h else None,
            "holder": h.get("who") if h else None,
        })
        return "hijack", {"tree": tree, "holder": h or {}}

    try:
        got, holder = lease.acquire(session, who=who or INTERACTIVE)
    except locks.Unwritable as exc:
        # SAID, NOT RAISED: a SessionStart hook cannot deny a session, and a refusal here would
        # be a traceback or a non-zero exit at startup. The tree is unprotected and the reader
        # is told why; nothing was taken.
        return "unwritable", {"tree": tree, "holder": h or {}, "why": str(exc)}
    if got and state == locks.STALE:
        # EMITTED AFTER THE ACQUIRE, not before it. This fired first, so an acquire that then
        # failed left the journal recording a reclaim that never happened — a viewer would show
        # a tree handed from a dead session to a live one while it was in fact still held.
        events.emit(cfg, "lease.reclaimed", {
            "tree": tree, "session": session,
            "dead_session": h.get("session") if h else None,
            "dead_pid": h.get("pid") if h else None,
        })
    if not got:
        # WHY IT FAILED IS RE-DERIVED, NOT INFERRED FROM THE BOOLEAN. `acquire` returns False
        # for two unrelated reasons — no resolvable pid, and losing the atomic mkdir to a
        # session that got there first — and this reported both as "no session process could be
        # resolved… this tree is unprotected". In the race that is the exact opposite of the
        # truth: somebody else holds it, they are live, and the reader was told nothing does.
        # The window is real and narrow — between `state()` reading FREE above and the mkdir
        # here — which is the same fan-out shape two Crawlers starting in one tree produce.
        hijack, other = lease.held_by_other(session)
        if hijack:
            events.emit(cfg, "lease.hijack", {
                "tree": tree,
                "intruder_session": session,
                "holder_session": (other or {}).get("session"),
                "holder_pid": (other or {}).get("pid"),
                "holder": (other or {}).get("who"),
                "raced": True,
            })
            return "hijack", {"tree": tree, "holder": other or {}}
        return "no-liveness", {"tree": tree, "holder": holder or {}}
    verdict = "reclaimed" if state == locks.STALE else "acquired"
    events.emit(cfg, "lease.acquired", {"tree": tree, "session": session,
                                        "basis": (holder or {}).get("pid_basis")})
    return verdict, {"tree": tree, "holder": holder or {}, "previous": h or {}}


# The carve-out, spelled tightly. `showrunner worktree fork` is the FIRST remedy the refusal
# prints, and a guard that denies its own remedy is a guard that gets switched off (INV5) —
# so these verbs pass even inside a tree somebody else holds.
#
# Tight on purpose, in the direction that fails CLOSED. `rm -rf x && showrunner worktree fork`
# is not a fork, and a carve-out that matched it would be a hole shaped exactly like the thing
# being guarded. So anything that could introduce a second command — a separator, a
# substitution, a newline — disqualifies the whole string, and the operator runs the verb on
# its own. Being refused once and retyping it plainly is the cost; the alternative is a
# bypass anybody can find by appending `&&`.
#
# THE FIRST VERSION OF THIS SAID ALL OF THAT AND LISTED ONLY THE SEPARATORS. `;`, `&`, `|`, a
# newline and `$(` were disqualifying; `>` and `<` were not, and both of these were allowed:
#
#     showrunner worktree list <(rm -rf ...)        the substitution runs whatever the outer
#                                                   command does, and bash runs it FIRST
#     showrunner worktree status > <somebody's tree>/src/main.py    truncates it
#
# The carve-out is an UNCONDITIONAL allow checked before any tree is resolved, so either one
# was a write into a tree a live session holds, through the one door the guard leaves open.
# A redirection IS a write — which is the thing being guarded — and a process substitution IS
# a second command, so both belong in a rule whose stated test is "could this introduce a
# second command or a write". Neither is spellable in a real showrunner invocation.
_OWN_VERB = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z_0-9]*=\S*\s+)*"    # leading FOO=bar
                       r"(?:[^\s;|&]*/)?showrunner\s+(?:worktree|lease)\b")
_CHAINED = re.compile(r"[;&|<>\n]|\$\(|`")


# Verbs whose OPERANDS are destroyed. `mv` is here because moving a directory away removes it
# from where its owner will look; `find` only with -delete or an -exec of rm.
_DESTROYING = {"rm", "rmdir", "unlink", "mv", "find", "git"}
_OPERATORS = {";", "&&", "||", "|", "&", "|&"}


def _argvs(command):
    """Each command's argv, with quotes RESOLVED rather than emptied.

    `reach._command_segments` empties quoted text so a phrase inside an argument is not read as
    a command. Here the quoted text IS the subject — `rm -rf "/repo/.showrunner/..."` must see
    its operand — so this tokenizes with the shell's own quoting rules and splits on operator
    tokens, which leaves a `|` inside quotes as part of its word. Heredoc bodies are dropped.
    """
    import shlex
    from .reach import _strip_heredocs
    text = _strip_heredocs(command or "").replace("\n", " ; ")
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|")
    lex.whitespace_split = True
    out, cur = [], []
    try:
        for tok in lex:
            if tok in _OPERATORS:
                if cur:
                    out.append(cur)
                cur = []
            else:
                cur.append(tok)
    except ValueError:              # an unbalanced quote: nothing a shell would run either
        return []
    if cur:
        out.append(cur)
    return out


def _destroyed_operands(argv):
    """The paths this argv would destroy, or [] if it destroys nothing."""
    while argv and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0])
                    or argv[0] in ("sudo", "command", "builtin", "nohup", "time")):
        argv = argv[1:]
    if not argv:
        return []
    verb = os.path.basename(argv[0])
    if verb not in _DESTROYING:
        return []
    args = argv[1:]
    if verb == "find":
        if "-delete" in args or ("-exec" in args and "rm" in args):
            return [a for a in args if not a.startswith("-") and not a.startswith("(")][:1] \
                or ["."]
        return []
    if verb == "git":
        # `git clean -x/-X` removes IGNORED files, and campaign state is ignored.
        if args[:1] == ["clean"] and any(re.match(r"^-[a-zA-Z]*[xX]", a) for a in args[1:]):
            paths = [a for a in args[1:] if not a.startswith("-")]
            return paths or ["."]
        return []
    operands = [a for a in args if not a.startswith("-")]
    if verb == "mv":
        return operands[:-1]            # the sources; the destination is not destroyed
    return operands


def scratch_destruction(cfg, session, command, cwd=None):
    """A Crawler's shell command that would destroy campaign scratch it does not own (#94).

    Returns [(operand, resolved)] for each such target, or []. The scratch root holds every
    Crawler's scratch and whatever the lead keeps there — briefs, recordings, evidence, often
    the only copy — and a Crawler's own dir is the one part of it that is its to remove. A
    consumer's write guard refused a Crawler's Write under that root and let its `rm -rf` of the
    same tree through, fifteen seconds later; the Crawler had `mkdir -p`'d the folder it was
    told to use and removed it as if it had made it.

    ONLY CRAWLERS, and only USE: the verb must be at a command boundary and the path must be its
    operand, so a path merely mentioned is not refused — the same line the rest of this guard
    draws. Still uncovered, named: a path built from a shell variable, a script that deletes
    once run, and a `python3 -c` that removes files.
    """
    if not command or not session:
        return []
    from .roles import crawler_scratch
    own = crawler_scratch(cfg, session)
    if not own:
        return []
    root = os.path.realpath(cfg.scratch_root)
    campaigns = os.path.dirname(os.path.dirname(root))
    protected = [root]
    if os.path.basename(campaigns) == "campaigns":
        protected = [os.path.join(campaigns, c, "scratch") for c in sorted(os.listdir(campaigns))]
        protected = [os.path.realpath(p) for p in protected] or [root]
    own = os.path.realpath(own)
    base = cwd or os.getcwd()
    hits = []
    for argv in _argvs(command):
        for operand in _destroyed_operands(argv):
            path = os.path.realpath(os.path.join(base, os.path.expanduser(operand)))
            inside = any(path == p or path.startswith(p + os.sep) for p in protected)
            # A target that CONTAINS the protected root destroys it too (`rm -rf .showrunner`).
            contains = any(p.startswith(path + os.sep) for p in protected)
            mine = path == own or path.startswith(own + os.sep)
            if (inside and not mine) or contains:
                hits.append((operand, path))
    return hits


def own_command(command):
    """True when `command` is a showrunner worktree/lease invocation AND NOTHING ELSE.

    Both halves matter. Matching the verb alone would pass any command that mentions it
    anywhere; requiring the whole string to be one simple command is what makes "it starts
    with our binary" mean "it IS our binary".
    """
    if not command or _CHAINED.search(command):
        return False
    return bool(_OWN_VERB.match(command))


# THE ESCAPE FOR A HAND-MADE TREE, read from the COMMAND TEXT and nowhere else: a prefix on the
# `git` argv (`SHOWRUNNER_HAND_WORKTREE=1 git worktree add ..`), through `env`, or an `export`
# earlier in the same command string. NOT from the hook's own environment. That is the
# harness's environment, fixed when the session was launched and invisible in the transcript,
# so honouring it would be a session-wide off switch nobody could see being thrown — and an
# `export` in an earlier Bash call does not reach it anyway, because the hook is not a child of
# the Bash tool's shell. Spelled on the call, it is one call's decision and it is on the record.
HAND_WORKTREE_ESCAPE = "SHOWRUNNER_HAND_WORKTREE"

# git's own options that take a SEPARATE value, before the subcommand and inside `worktree add`.
_GIT_VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
               "--config-env", "--exec-path"}
_ADD_VALUED = {"-b", "-B", "--reason"}
_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_UNFOLLOWABLE = re.compile(r"[$`*?]|^-$|^~[^/]")


def _escape_in(assignments):
    return assignments.get(HAND_WORKTREE_ESCAPE) == "1"


def _worktree_add(argv):
    """(dirs, path, commitish) for a `git [..] worktree add` argv, or None for anything else.

    `dirs` are the `-C` values in order — git applies them cumulatively, and a relative `<path>`
    resolves against where the last one leaves it, exactly as it would against the cwd.
    """
    if not argv or os.path.basename(argv[0]) != "git":
        return None
    dirs, i = [], 1
    while i < len(argv) and argv[i].startswith("-"):
        opt = argv[i]
        if opt in _GIT_VALUED:
            if opt == "-C" and i + 1 < len(argv):
                dirs.append(argv[i + 1])
            i += 2
            continue
        i += 1
    if argv[i:i + 2] != ["worktree", "add"]:
        return None
    rest, positional, i = argv[i + 2:], [], 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            positional.extend(rest[i + 1:])
            break
        if a in _ADD_VALUED:
            i += 2
            continue
        if not a.startswith("-") or a == "-":
            positional.append(a)
        i += 1
    if not positional:
        return None
    return dirs, positional[0], (positional[1] if len(positional) > 1 else None)


def hand_worktree(cfg, command, cwd=None):
    """A `git worktree add` whose target lands inside the worktree root (#122).

    Returns (refused, unresolved). `refused` is [(spelled, resolved, commitish)] for each add
    that resolves inside `cfg.worktree_root` and does not carry the escape; `unresolved` is
    [(spelled, why)] for each add whose target cannot be worked out without running something.

    WHY A REFUSAL, when `reach` only ever advises on the same command: a tree in the managed
    root LOOKS like one `spawn` made and has none of what makes it one — no lease, no claim, no
    scratch, no harness — and the next thing to notice is the refusal of its first commit, by
    which time the session is mid-task and `--no-verify` is the nearest exit. That is what was reported. A
    tree OUTSIDE the root is still legitimate somewhere, and keeps `reach`'s notice.

    RESOLVED THE WAY GIT DOES IT: the cwd, then every `cd` earlier in the command that names a
    literal path, then each `-C` in turn. A `cd` this cannot follow (a variable, a
    substitution, `cd -`) makes a later relative target UNRESOLVED, and so does a variable in
    the target or a `-C` — reported to the caller as a notice, never a silent pass and never a
    refusal of a path this did not actually work out.
    """
    if not command or not cfg.worktree_root:
        return [], []
    root = os.path.realpath(cfg.worktree_root)
    here, lost = os.path.realpath(cwd or os.getcwd()), None
    exported = {}
    refused, unresolved = [], []
    for argv in _argvs(command):
        argv = list(argv)
        argv[0] = argv[0].lstrip("({")
        if not argv[0]:
            argv = argv[1:]
        prefix = {}
        while argv and _ASSIGN.match(argv[0]):
            k, v = _ASSIGN.match(argv[0]).groups()
            prefix[k] = v
            argv = argv[1:]
        if argv and argv[0] == "export":
            for a in argv[1:]:
                m = _ASSIGN.match(a)
                if m:
                    exported[m.group(1)] = m.group(2)
            continue
        if argv and argv[0] == "env":
            argv = argv[1:]
            while argv and (_ASSIGN.match(argv[0]) or argv[0].startswith("-")):
                m = _ASSIGN.match(argv[0])
                if m:
                    prefix[m.group(1)] = m.group(2)
                argv = argv[1:]
        if not argv:
            continue
        if argv[0] in ("cd", "pushd"):
            operands = [a for a in argv[1:] if not a.startswith("-") or a == "-"]
            target = operands[0] if operands else "~"
            if _UNFOLLOWABLE.search(target):
                lost = "`%s %s`" % (argv[0], target)
            elif os.path.isabs(os.path.expanduser(target)):
                here, lost = os.path.realpath(os.path.expanduser(target)), None
            elif lost is None:
                here = os.path.realpath(os.path.join(here, target))
            continue
        add = _worktree_add(argv)
        if not add:
            continue
        dirs, path, commitish = add
        if _escape_in(dict(exported, **prefix)):
            continue
        spelled = " ".join(argv)
        parts = dirs + [path]
        bad = next((p for p in parts if _UNFOLLOWABLE.search(p)), None)
        if bad is not None:
            unresolved.append((spelled, "`%s` is not a literal path" % bad))
            continue
        base = here
        absolute = any(os.path.isabs(os.path.expanduser(p)) for p in parts)
        if lost and not absolute:
            unresolved.append((spelled, "it runs after %s, which this cannot follow" % lost))
            continue
        for p in parts:
            base = os.path.join(base, os.path.expanduser(p))
        resolved = os.path.realpath(base)
        if resolved == root or resolved.startswith(root + os.sep):
            refused.append((spelled, resolved, commitish))
    return refused, unresolved


HAND_WORKTREE_DENIED = """\
showrunner: DENIED — `git worktree add` into the managed worktree root {root}.

  {spelled}
  -> {resolved}

A tree here looks like one `spawn` made and has none of what makes it one: no lease, so a
second session can write into it; no claim, so `ready` cannot see the work; no scratch, and no
harness, so the first commit is refused by a gate you will then be tempted to `--no-verify`.

Make the tree the supported way — the same tree and branch, with all of the above:

    {sr} add "<title>"
    {sr} spawn <leaf> --actor <your name>{base}

Without `--launch`, `spawn` creates the tree and starts nothing: you work in it yourself.

For the rare tree that really must be made by hand, say so on the command:

    {escape}=1 git worktree add ...
"""


# Absolute-path-looking tokens in a shell command. NOT for denying on — see `guard` — only for
# saying that a command NAMES somebody else's tree. Quoted or bare, and anything that is not an
# absolute path is ignored: a relative path resolves against a cwd the guard already inspects.
_ABS_TOKEN = re.compile(r"""(?:^|[\s"'=(])(/[^\s"'`;|&)]+)""")


# A LITERAL absolute-path assignment, and nothing else. `T=$(...)` and `T=$OTHER` are
# deliberately unmatched: resolving them would mean executing them, which a guard must not do.
_LITERAL_ASSIGN = re.compile(r"(?:^|[;&|]\s*|\s)([A-Za-z_][A-Za-z0-9_]*)=\"?(/[^\s\"';|&]+)")
_VAR_USE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")


def command_paths(command):
    """Absolute paths a shell command mentions. Best-effort by construction.

    A LITERAL VARIABLE ASSIGNMENT IS RESOLVED, because that is the shape that occurs by
    DEFAULT rather than the edge case. An orchestrator reaches its worktrees through variables,
    so `T=/repo/.worktrees/other && echo x > $T/f` is the normal form under fan-out — and it was
    invisible while the spelled-out path was noticed. Reported as the case worth covering ahead
    of the others, and observed here the same day: a refusal elsewhere in this stack named a
    variable-built target as unresolvable rather than resolving it, so the shape was already
    familiar when the report arrived.

    ONLY LITERAL ASSIGNMENTS, and nothing is executed. `T=/abs/path` in the same command string
    is substituted; `T=$(cmd)`, `T=$OTHER` and anything assembled at runtime are not, because
    resolving those would mean running them — which a guard must never do.

    STILL UNCOVERED, and named rather than implied: a wrapper script, a heredoc body, a path
    assembled from parts, and a variable assigned anywhere but this command. Same blindness the
    dispatch guard states about itself. Stated here so the caller's message can say what it did
    not look at, because a notice that implies completeness is worse than none.
    """
    if not command:
        return []
    literal = dict(_LITERAL_ASSIGN.findall(command))
    expanded = command
    if literal:
        def _sub(m):
            return literal.get(m.group(1) or m.group(2), m.group(0))
        expanded = _VAR_USE.sub(_sub, command)
    out = []
    for m in _ABS_TOKEN.finditer(expanded):
        tok = m.group(1).rstrip(".,:")
        if tok not in out:
            out.append(tok)
    return out


def guard(cfg, session, tool=None, tool_input=None, cwd=None, sr=None):
    """PreToolUse verdict: (allow, message, detail). The teeth `enter` deliberately lacks.

    Of the four lease states it denies on exactly one — `held_by_other` — which is the
    narrowest and the only one that licenses refusing somebody. Separately, these shell commands
    are refused on USE whatever the lease says: `scratch_destruction` and `hand_worktree`. FREE, STALE and UNREADABLE all
    ALLOW, and that is not an oversight in any of the three: a free tree has no holder to
    protect, a stale one's holder is proved dead, and an UNREADABLE one cannot be adjudicated
    from here at all. Turning "I cannot tell" into a refusal would wedge a tree on a partial
    write, which is the failure `locks.py` refuses to make and this must not re-make one layer
    up (INV: two layers must never disagree about the rules silently).

    **WHAT IT LOOKS AT, and what that misses.** The tree of every path the payload names, the
    tree the session is standing in, AND the absolute paths a `Bash` command string contains —
    `command_paths()`, used below. Those are REPORTED, never refused: a path can be named
    without being written, and a guard that denies `echo /other/tree` is one people learn to
    route around.

    THIS PARAGRAPH SAID THE COMMAND STRING WAS "not parsed for paths, deliberately" for as long
    as it took to add `command_paths` and not update it — a stale claim in the docstring of the
    function whose behaviour changed, contradicting llms.txt, which was right. It was nearly
    used to answer a consumer's issue: the docstring is what a reader consults to decide whether
    a report is already covered, so a stale one manufactures a wrong verdict rather than an
    absent answer.

    Still uncovered, and named rather than implied: a path built from a shell VARIABLE, a
    wrapper script, or a heredoc — the blindness game_loop's own write guard names rather than
    pretends to cover. The lease stops a session that is WORKING in a tree, not every
    conceivable route into it.

    **An unidentifiable session ALLOWS, loudly.** With no session id there is no way to tell
    the holder from an intruder, and denying would refuse the holder's own writes — the guard
    blocking the work it was taken out for. So it allows and says the guard did not run, on
    the same posture as every other degraded guard here: fail open, never in silence.
    """
    tool_input = tool_input or {}
    command = tool_input.get("command") if (tool or "") == "Bash" else None

    if own_command(command):
        return True, ("allow: showrunner's own worktree/lease verb — the refusal's first "
                      "remedy is `worktree fork`, and a guard that denies its own remedy is "
                      "one that gets switched off"), {"carve_out": "own-verb"}

    targets = [tool_input[k] for k in ("file_path", "notebook_path", "path")
               if isinstance(tool_input.get(k), str) and tool_input.get(k)]
    if cwd:
        targets.append(cwd)

    # CAMPAIGN SCRATCH A CRAWLER DOES NOT OWN IS NOT ITS TO DESTROY (#94). A refusal on USE
    # only — a destructive verb whose operand is the path — so it does not break the
    # report-never-refuse rule for paths a command merely names, below.
    doomed = scratch_destruction(cfg, session, command, cwd)
    if doomed:
        return False, (
            "BLOCKED: this would destroy campaign scratch that is not yours:\n%s\n"
            "The scratch root holds every Crawler's scratch and the lead's own files — briefs, "
            "recordings, evidence — and often the only copy. Your own scratch dir is yours to "
            "clean; nothing else under it is, even a folder you `mkdir -p`'d, because that "
            "cannot tell you whether it already existed.\n"
            "Delete only files you created, by exact path, inside your own scratch dir. If "
            "something else there has to go, say so to the orchestrator."
            % "\n".join("  %s -> %s" % (o, p) for o, p in doomed)), {
                "scratch_destruction": [p for _, p in doomed], "tree": None, "holder": None}

    # A HAND-MADE TREE IN THE MANAGED ROOT (#122). Any session, held or not: the hazard is the
    # tree that has no lease, so whether this session holds one is not the question.
    hand, unfollowed = hand_worktree(cfg, command, cwd)
    if hand:
        spelled, resolved, commitish = hand[0]
        if sr is None:
            from .brief import sr_bin
            sr = sr_bin(cfg)
        return False, HAND_WORKTREE_DENIED.format(
            root=os.path.realpath(cfg.worktree_root), spelled=spelled, resolved=resolved,
            sr=sr, base=(" --base %s" % commitish) if commitish else " [--base <ref>]",
            escape=HAND_WORKTREE_ESCAPE), {"hand_worktree": [r for _, r, _ in hand],
                                           "tree": None, "holder": None}

    # A COMMAND THAT NAMES SOMEBODY ELSE'S TREE: reported, never refused (#58). Until now the
    # command string was not read at all, so `cd /tmp && python3 -c "open('/repo/.worktrees/
    # other/f','w')"` was invisible — the guard's precondition was where the shell stood while
    # its subject is what the command writes.
    #
    # IT ONLY EVER NOTICES. A path can be MENTIONED without being written — an echo, a grep
    # pattern, a message — and this repo has found the guard-that-matches-a-word defect five
    # times in code where the stakes were a false PASS. Here the stakes are a false REFUSAL,
    # which is worse: a guard that denies `echo /other/tree` is one people learn to route
    # around, and this file already argues that a guard whose reward for holding is a
    # workaround teaches every later session to bypass it. Weaker evidence gets a weaker
    # verdict rather than the same one.
    foreign = []
    if command and session:
        for tok in command_paths(command):
            t = tree_for(cfg, tok)
            if not t or t in foreign:
                continue
            hijacked, _h = Lease(cfg, t).held_by_other(session)
            if hijacked:
                foreign.append(t)

    def _noticed(msg, detail):
        if unfollowed:
            # SAID TO THE AGENT, not only printed: a plain stdout line on an allow does not
            # reach its context, and "could not tell" folded into silence is a pass.
            note = ("showrunner: a `git worktree add` here was NOT CHECKED against the worktree "
                    "root %s — %s. Inside that root it would be refused; use `showrunner spawn "
                    "<leaf> --actor <name>` (no `--launch`), or put %s=1 on the command if the "
                    "tree really must be made by hand."
                    % (os.path.realpath(cfg.worktree_root), "; ".join(
                        "%s: %s" % (s, why) for s, why in unfollowed), HAND_WORKTREE_ESCAPE))
            msg, detail = msg + "\n  " + note, dict(detail, notice=note)
        if not foreign:
            return True, msg, detail
        # A NOTICE TOO, for the same reason: `msg` is a plain stdout line on an allow, which
        # Claude Code shows in the transcript and never to the model.
        note = ("showrunner NOTE: this command NAMES %s, which another live session holds. "
                "Not refused — a path can be named without being written, and this cannot see "
                "one built from a variable, a wrapper or a heredoc. If you are writing there, "
                "stop: use `worktree fork` or ask its holder." % ", ".join(foreign))
        d = dict(detail, names_foreign_trees=foreign,
                 notice="\n".join(n for n in (detail.get("notice"), note) if n))
        return True, msg + "\n  " + note, d

    trees = []
    for target in targets:
        tree = tree_for(cfg, target)
        if tree and tree not in trees:
            trees.append(tree)

    if not trees:
        # The main checkout and everything outside the managed worktree root. Stated as a
        # LIMIT rather than left to look like coverage: `campaign.integrate` serialises the
        # main checkout with its own file lock, and a second answer here would be a rule in
        # two places. A lease covers trees this orchestrator PLACED and nothing else.
        return _noticed("allow: not inside a managed worktree", {"trees": []})

    if not session:
        return True, ("showrunner: THE WORKTREE GUARD DID NOT RUN — no session id reached it, "
                      "so it cannot tell the holder of %s from an intruder and will not refuse "
                      "the holder's own writes. This tree is UNGUARDED for this call; that is "
                      "said out loud rather than left to look like a pass."
                      % ", ".join(trees)), {"trees": trees, "degraded": "no-session"}

    for tree in trees:
        hijack, h = Lease(cfg, tree).held_by_other(session)
        if not hijack:
            continue
        h = h or {}
        if sr is None:
            from .brief import sr_bin
            sr = sr_bin(cfg)
        what = ("this command runs" if command else
                "this write lands" if targets else "this call acts")
        return False, DENIED.format(
            what=what, tree=tree, sr=sr,
            who=h.get("who") or "?", session=short_session(h.get("session")),
            pid=h.get("pid"), since=stamp(h.get("ts")),
            basis=h.get("pid_basis") or "unrecorded",
            caveat=app_server_caveat(cfg, tree, h)), {"tree": tree, "holder": h}

    return _noticed("allow: %s held by nobody else" % ", ".join(trees),
                    {"trees": trees})


GUARD_SHIM = os.path.join(".showrunner", "hooks", "worktree-guard.sh")
GUARD_HOOKS_DIR = os.path.join(".showrunner", "hooks")
GUARD_TOOLS = ("Write", "Edit", "NotebookEdit", "Bash")


def provision_hooks(cfg, worktree_path):
    """Copy showrunner's own hook shims into a fresh worktree. Returns [] or [action].

    THE ONLY REMEDY THIS OFFERED WAS ONE SOME INSTALLS CANNOT TAKE (#31). `git worktree add`
    carries TRACKED files only, so an untracked shim is present in the main checkout and absent
    in every worktree — the one place the guard exists to run — and `doctor` said so and told
    the reader to commit it. In a shared team repo where `.showrunner/` is in
    `.git/info/exclude` on purpose, committing it is exactly the thing that must not happen.
    The diagnosis was right and the remedy was unavailable.

    SHOWRUNNER HAD ALREADY SOLVED THIS SHAPE — for the other harness. `harness.provision` copies
    game_loop into each worktree for precisely this reason, and it is the arrangement
    showrunner's own docs tell a consumer to configure. Its own hooks were not covered by it,
    which is one mechanism with two answers depending on whose files it is.

    So the shims are provisioned, not tracked. Tracking still works and is still the simpler
    thing when a repo allows it: a worktree that already carries the file is left alone, and
    this reports nothing.
    """
    from . import worktree as W

    src = os.path.join(cfg.root, GUARD_HOOKS_DIR)
    if not os.path.isdir(src):
        return []
    dst = os.path.join(worktree_path, GUARD_HOOKS_DIR)
    copied = []
    for name in sorted(os.listdir(src)):
        s = os.path.join(src, name)
        d = os.path.join(dst, name)
        if not os.path.isfile(s) or os.path.exists(d):
            # Already there means git carried it — the file is TRACKED, which is the other
            # supported arrangement and needs nothing from here. Overwriting it with the working
            # copy would also make a spawned tree differ from a hand-made one for no stated
            # reason.
            continue
        os.makedirs(dst, exist_ok=True)
        shutil.copy2(s, d)
        os.chmod(d, 0o755)   # the mode is the difference between a guard and an inert file
        copied.append(name)
    if not copied:
        return []

    # AND THEN VERIFY WHAT WE JUST CREATED, which is this repo's own rule arriving on its own
    # code: a file that is neither tracked nor ignored is the one combination with no visible
    # state, and the next `git add -A` commits it. Caught by the suite immediately — the copied
    # shim landed on a Crawler's branch and then blocked the merge into a main checkout holding
    # the same path untracked. Provisioning a guard must not hand the Crawler a file that
    # wedges its own integration.
    rel_paths = [os.path.join(GUARD_HOOKS_DIR, n) for n in copied]
    check = W.unignored(worktree_path, rel_paths)
    if not check.stageable:
        return ["%s provisioned into the worktree (%s) — `git worktree add` carries tracked "
                "files only, so an install that is deliberately untracked would otherwise leave "
                "the guard absent in the one place it runs"
                % (GUARD_HOOKS_DIR, ", ".join(copied))]

    for rel_path in rel_paths:
        p = os.path.join(worktree_path, rel_path)
        if os.path.exists(p):
            os.remove(p)
    return ["NOT PROVISIONED: %s is neither tracked by git nor ignored, so copying it into the "
            "worktree would hand the Crawler a file its own `git add -A` commits onto its "
            "branch — which then collides with the same untracked path in the main checkout and "
            "wedges the merge. The copy was removed. Fix it at the source: TRACK the hooks (they "
            "then cross by themselves and this does nothing), or IGNORE them (and this "
            "provisions them). Neither-nor is the only state with no answer."
            % ", ".join(sorted(check.stageable))]


def guard_health(cfg):
    """Is the guard actually WIRED? Returns [(level, message)] for `doctor`.

    THE CHECK ONE LEVEL OUT FROM THE ONE THAT ALREADY EXISTS. `doctor` errors when the binary
    every brief names is missing; this asks the same question about the guard — not "does the
    verb work" but "would it ever run". A guard verb nobody registers has never once run, and
    that was true of `lock guard` for the whole life of this repo: it exists, it is correct,
    and `.claude/settings.json` names three game_loop hooks and none of ours.

    Nothing here is a runtime dependency. The guard fails OPEN and says so; this verb is where
    the loudness lives instead, because a PreToolUse hook cannot carry it without blocking the
    repair.
    """
    from .util import git

    out = []
    shim = os.path.join(cfg.root, GUARD_SHIM)
    if not os.path.exists(shim):
        out.append(("error", "the worktree guard's shim is MISSING (%s). Nothing is registered "
                             "to deny a write into a tree another session holds." % GUARD_SHIM))
    elif not os.access(shim, os.X_OK):
        out.append(("error", "%s exists but is not executable, so the hook cannot run it — the "
                             "guard is inert. `chmod +x %s`" % (GUARD_SHIM, GUARD_SHIM)))
    else:
        out.append(("ok", "worktree guard shim present and executable: %s" % GUARD_SHIM))

    # THE CROSSING, WHICH IS THE WHOLE POINT OF THE SHIM AND IS NOT IMPLIED BY ITS EXISTENCE.
    # `git worktree add` copies files from HEAD, not from the working tree — so a shim that is
    # untracked, or tracked but uncommitted, is present HERE and absent in every worktree made
    # from now on, which is precisely where the guard is for. Observed while building WL-05:
    # the first probe worktree came up with no shim in it at all. Same failure the harness
    # payload has, checked in the same place, for the same reason.
    # BOUND BEFORE THE BRANCH, because the remedy printed further down reads it and this block
    # does not always run. It was assigned inside, so a repo with no shim at all crashed the
    # whole check with an unbound local — a doctor that raises tells the reader nothing, which
    # is strictly worse than the false ERROR this change exists to remove.
    shim_ignored = False
    if os.path.exists(shim):
        rc, tracked, _ = git(["ls-files", "--error-unmatch", GUARD_SHIM], cwd=cfg.root)
        if rc != 0 or not (tracked or "").strip():
            # WARN, NOT ERROR, and the severity is copied rather than chosen: `doctor` already
            # reports "the harness payload is upgraded but NOT COMMITTED" as a warning, and
            # that is the identical failure — a worktree gets HEAD's copy, so an uncommitted
            # file is absent in every tree made from now on. Two checks about one mechanism
            # answering at two severities is the two-layers-disagree failure in miniature.
            # It is also the state EVERY fresh install passes through: install.sh places this
            # file and tells the consumer to commit it, so erroring here would make a correct
            # install's first `doctor` red for something it had just been told to do.
            # AND NOW THERE ARE TWO ANSWERS, so this must not print only one. `spawn`
            # provisions the hooks into each worktree (#31), which makes an IGNORED shim
            # perfectly fine — a shared repo that excludes `.showrunner/` on purpose cannot
            # take "commit it", and telling it so was a remedy that named the one action the
            # reader had already ruled out. What is NOT fine is neither-nor: git will not carry
            # it and provisioning refuses to, because copying it would hand the Crawler a file
            # its own `git add -A` commits onto its branch.
            rc_i, _, _ = git(["check-ignore", "-q", GUARD_SHIM], cwd=cfg.root)
            # RECORDED, because the remedy printed further down depends on it: in the ignored
            # arrangement `register` must not write the TRACKED settings file.
            shim_ignored = rc_i == 0
            if rc_i == 0:
                out.append(("ok", "%s is ignored rather than tracked, so `spawn` provisions it "
                                  "into each worktree — the arrangement for a repo that keeps "
                                  "showrunner out of its history" % GUARD_SHIM))
            else:
                out.append(("warn", "%s is NEITHER tracked NOR ignored, which is the one state "
                                    "with no answer: `git worktree add` carries tracked files "
                                    "only, and `spawn` will not provision a file the Crawler's "
                                    "own `git add -A` would then commit onto its branch. So the "
                                    "guard is ABSENT in every worktree — the one place it runs. "
                                    "Either `git add %s` (it then crosses by itself), or ignore "
                                    "it (`.gitignore`, or `.git/info/exclude` to keep it out of "
                                    "a shared repo) and spawn will carry it."
                                    % (GUARD_SHIM, GUARD_SHIM)))
        else:
            rc, pending, _ = git(["diff", "HEAD", "--name-only", "--", GUARD_SHIM], cwd=cfg.root)
            if rc == 0 and (pending or "").strip():
                out.append(("warn", "%s is tracked but its committed copy DIFFERS from the "
                                    "working one. A new worktree gets HEAD's version, so the "
                                    "guard that crosses is not the guard you are reading."
                                    % GUARD_SHIM))

    # THE REGISTRATION. Absence is an error, not a warning: the guard is exactly as present as
    # this entry, and the remedy is printed as literal JSON rather than as a command, because a
    # remedy naming a command that does not exist is worse than no remedy and no verb writes
    # this file today.
    settings_all = settings_candidates(cfg.root)
    settings = settings_all[0]
    registered, matcher = _guard_registration(settings_all)
    # NAME WHAT WAS READ. "registers no worktree-guard hook" reads as "you have not registered
    # it" when the honest sentence is "I did not look where you put it" — the consumer who
    # reported this could only tell the difference by reading the source.
    looked = " and ".join(rel_or(p, cfg.root) for p in settings_all)
    # A COMMAND, not JSON to paste. This printed the raw hook entry for a reader to copy, which
    # is a remedy that asks somebody to hand-edit the file the guard depends on — and `register`
    # exists precisely so they do not have to. INV: a printed remedy is a claim that a command
    # exists, and now one does.
    # THE REMEDY MUST MATCH THE ARRANGEMENT THIS SAME REPORT JUST ENDORSED. `register` writes
    # the TRACKED settings.json. In a repo that keeps showrunner out of its history — the
    # ignored-shim arrangement praised eleven lines above — following that fix commits five
    # of this tool's hooks into a file shared with developers who have their own install. The
    # consumer who reported this did not run it, and only because they read what it writes
    # first. An emphatic ERROR whose remedy is silently wrong for the case it just approved is
    # worse than no remedy.
    fix = "%s worktree register%s" % (_sr(cfg), " --local" if shim_ignored else "")
    if registered is None:
        out.append(("error", "no readable settings file (%s), so nothing registers the worktree "
                             "guard and it will never run. Fix: `%s`" % (looked, fix)))
    elif not registered:
        out.append(("error", "no worktree-guard hook in %s. The verb exists and has never once "
                             "run — which is exactly what was true of `lock guard` for this "
                             "repo's whole life. Fix: `%s`" % (looked, fix)))
    else:
        missing = [t for t in GUARD_TOOLS if t not in (matcher or "")]
        if missing:
            out.append(("warn", "the worktree guard is registered but its matcher (%r) does not "
                                "cover %s — writes through those tools are UNGUARDED."
                                % (matcher, ", ".join(missing))))
        else:
            out.append(("ok", "worktree guard registered on PreToolUse (%s)" % matcher))

    # THE SECOND GATE, checked the same way. An unregistered gate nobody mentions is the exact
    # failure #32 describes one layer up: every fact was computed and nothing consulted it.
    trigger = os.path.join(cfg.root, STOP_TRIGGER)
    if not os.path.exists(trigger):
        out.append(("warn", "%s is MISSING, so nothing refuses the orchestrator's turn-end while "
                            "a Crawler is alive and inert. Re-run install.sh." % STOP_TRIGGER))
    elif not os.access(trigger, os.X_OK):
        out.append(("warn", "%s exists but is not executable, so the Stop hook cannot run it. "
                            "`chmod +x %s`" % (STOP_TRIGGER, STOP_TRIGGER)))
    else:
        stop_reg, _ = _stop_registration(settings_all)
        if stop_reg:
            out.append(("ok", "inert-Crawler stop trigger registered on Stop"))
        else:
            # WARN, not error, and the difference is stated: the worktree guard protects work
            # from being silently overwritten, while this one protects a RUN from stalling. A
            # stalled run is expensive and recoverable; a clobbered tree is not.
            out.append(("warn", "nothing registers the inert-Crawler stop trigger on Stop, so a "
                                "turn-end will not be refused while a Crawler sits alive and "
                                "doing nothing — `waiting` already knows, and nobody asks it at "
                                "the moment it decides anything. Fix: `%s`" % fix))
    return out


def _register_lock(cfg):
    """One lock for both registrars, in showrunner's own state dir.

    Named for the FILE being guarded rather than for the caller, because `register_guard` and
    `register_stop_trigger` do a read-modify-write of the SAME settings.json — two locks would
    serialise each verb against itself and neither against the other, which is a mutex that looks
    present and is not.
    """
    os.makedirs(cfg.state_dir, exist_ok=True)
    return os.path.join(cfg.state_dir, "claude-settings.lock")


def register_guard(cfg, local=False):
    """Add the guard's PreToolUse entry to .claude/settings.json. Returns (changed, message).

    SHIPS ITS OWN REGISTRATION, because the alternative is documented: `lock guard` has existed
    and been correct for this repo's whole life and has never once run, since nothing ever
    registered it. A guard verb whose registration is left as an instruction inherits that.

    Additive and idempotent. Every other key, and every other hook, is preserved — the file
    belongs to Claude Code and to whoever else registered a hook in it, and showrunner is a
    fourth entry beside them, not the owner. An unparseable file is REPORTED and left exactly
    as it is: silently rewriting a file we could not read is how somebody's hooks disappear.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"matcher": "|".join(GUARD_TOOLS),
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + GUARD_SHIM,
                        "timeout": 10,
                        "statusMessage": "showrunner: is this tree held by another session?"}]}

    # ONE LOCK AROUND THE WHOLE READ-MODIFY-WRITE, not just the write. Two installs racing —
    # and `install.sh` runs this on every invocation — could otherwise both read a file with no
    # entry and both append one, or the second could overwrite whatever the first added.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # THE LOCK LIVES IN OUR STATE DIR, NOT BESIDE THEIR FILE. It used to sit at
    # `.claude/settings.json.sr-lock.lock` — runtime state deposited in a directory that belongs
    # to Claude Code, ignored by nothing, and committed into this repo the first time `register`
    # ran. A consumer would get the identical stray file, and their `.gitignore` is not ours to
    # edit. `.showrunner/` already ignores `*.lock`, and runtime state living there is the
    # convention every other lock in this project follows.
    with file_lock(_register_lock(cfg)):
        return _register_locked(cfg, path, entry, json, atomic_write_json,
                                "PreToolUse", _guard_registration, "worktree guard")


def _register_locked(cfg, path, entry, json, atomic_write_json, event, present, what):
    data = {}
    if os.path.exists(path):
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return False, ("%s could not be read (%s) and was NOT modified — add the %s's %s "
                           "entry by hand, or `doctor` will keep reporting it missing."
                           % (rel_or(path, cfg.root), exc, what, event))
        if not isinstance(data, dict):
            return False, ("%s is not a JSON object and was NOT modified."
                           % rel_or(path, cfg.root))

    registered, _ = present(path)
    if registered:
        return False, ""

    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return False, ("%s has a non-object \"hooks\" key and was NOT modified."
                       % rel_or(path, cfg.root))
    pre = hooks.setdefault(event, [])
    if not isinstance(pre, list):
        return False, ("%s has a non-list \"hooks.%s\" and was NOT modified."
                       % (rel_or(path, cfg.root), event))
    pre.append(entry)

    # WRITE-THEN-RENAME, through the helper that already exists for this. A plain `open(w)` +
    # `json.dump` truncates the file first, so a crash, a full disk, or a second writer between
    # the truncate and the flush loses somebody's entire hook configuration — the exact outcome
    # this function's own docstring argues against when it refuses to rewrite a file it could
    # not read. `install.sh` calls this on EVERY run and `init` calls it too, so the window is
    # not rare. `.claude/settings.json` belongs to Claude Code and to whoever else registered a
    # hook in it; it is not ours to lose.
    atomic_write_json(path, data)
    return True, ("registered the %s in %s (%s)" % (what, rel_or(path, cfg.root), event))


def _sr(cfg):
    """The binary, named absolutely — a remedy is read from wherever the reader is standing."""
    from .brief import sr_bin
    return sr_bin(cfg)


def rel_or(path, root):
    try:
        return os.path.relpath(path, root)
    except ValueError:
        return path


STOP_TRIGGER = os.path.join(".showrunner", "hooks", "inert-crawler-gate.sh")
WHOAMI_HOOK = os.path.join(".showrunner", "hooks", "whoami.sh")
DISPATCH_SHIM = os.path.join(".showrunner", "hooks", "dispatch-guard.sh")


def register_dispatch_guard(cfg, local=False):
    """Register the dispatch guard on PreToolUse (Bash). Returns (changed, message).

    ON BASH SPECIFICALLY, because the matcher IS the fix: a consumer's version matched `Agent`
    and guarded the in-process subagent tool while every real dispatch went out through Bash.
    Registered separately from the worktree guard rather than folded into its entry — that one
    matches Write|Edit|NotebookEdit|Bash, and widening this to match them too would run a
    dispatch check on every file write for nothing.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"matcher": "Bash",
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + DISPATCH_SHIM,
                        "timeout": 10,
                        "statusMessage": "showrunner: is this session allowed to dispatch?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "PreToolUse",
            lambda p: _registration(p, "PreToolUse", "dispatch-guard"), "dispatch guard")


REACH_SHIM = os.path.join(".showrunner", "hooks", "reach-gate.sh")
REACH_TOOLS = ("Write", "Edit", "NotebookEdit", "Bash", "TodoWrite", "Read")


def _widen_matcher(cfg, paths, event, marker, tools, json, atomic_write_json):
    """Add any of `tools` missing from OUR entry's matcher, in the file that holds it.

    Returns a message when a file was rewritten, "" otherwise (not registered, already wide
    enough, or unreadable — an unreadable file is left alone, as `_register_locked` does).
    """
    for path in paths:
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for entry in (data.get("hooks") or {}).get(event) or []:
            if not isinstance(entry, dict):
                continue
            if not any(isinstance(h, dict) and marker in str(h.get("command") or "")
                       for h in entry.get("hooks") or []):
                continue
            have = [t for t in str(entry.get("matcher") or "").split("|") if t]
            missing = [t for t in tools if t not in have]
            if not missing:
                return ""
            entry["matcher"] = "|".join(have + missing)
            atomic_write_json(path, data)
            return ("widened the %s matcher in %s to cover %s"
                    % (marker, rel_or(path, cfg.root), ", ".join(missing)))
    return ""


def register_reach(cfg, local=False):
    """Register the reach gate on PreToolUse. Returns (changed, message).

    REGISTERED BY DEFAULT, AND THE ARGUMENT FOR NOT DOING SO DID NOT SURVIVE CONTACT (#reach).
    It shipped wired by hand on the reasoning that it is ADVICE, so a repo that does not want the
    nudges could simply leave it out. A consumer measured the cost of that: zero references in
    either settings layer, and across one session they hand-rolled a worktree wrapper, a dispatch
    script and a layer guard — then piped a payload into `reach` and got the sentence they had
    needed hours earlier. The verb built so that an agent need not already know this tool was
    itself reachable only by an agent who already did.

    That is the defect `dispatch-guard.sh`'s own header names — a guard is exactly as present as
    its registration — arriving in the verb whose whole job is to name it.

    THE COST OF REGISTERING IT IS NEAR ZERO, which is what makes the trade one-sided: it never
    refuses, and it is silent unless it has something specific to say. An opt-out is removing the
    entry; an opt-in is knowing it exists, which is the thing being fixed.

    EVERY TOOL A RULE FIRES ON, matching what the rules actually cover: a worktree by hand and a
    branch are Bash, a memory write is Write/Edit/NotebookEdit, a private work list is TodoWrite,
    and a read inside another session's worktree is Read (or a Bash read).

    AN EXISTING ENTRY IS WIDENED, not left alone. Registration is idempotent by returning early
    when our entry is present, so a tool added to REACH_TOOLS after a repo registered would never
    reach that repo: the rule ships and its hook is never called for it.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    with file_lock(_register_lock(cfg)):
        widened = _widen_matcher(cfg, settings_candidates(cfg.root), "PreToolUse", "reach-gate",
                                 REACH_TOOLS, json, atomic_write_json)
    if widened:
        return True, widened
    entry = {"matcher": "|".join(REACH_TOOLS),
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + REACH_SHIM,
                        "timeout": 10,
                        "statusMessage": "showrunner: is there a verb for what this is doing?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "PreToolUse",
            lambda p: _registration(p, "PreToolUse", "reach-gate"), "reach gate")


WAKE_SHIM = os.path.join(".showrunner", "hooks", "wake-gate.sh")


def register_wake_gate(cfg, local=False):
    """Register the wake gate on PreToolUse (Bash). Returns (changed, message).

    REGISTERED BY DEFAULT, for the reason `register_reach` records at length and paid for once
    already: the thing being fixed IS not knowing, so an opt-in reaches only the agents who did
    not need it. The operator who asked for this said it plainly -- "I have to tell them
    manually, none of them know" -- and an unregistered gate would have left that exactly true.

    BASH ONLY, and narrower than the reach gate's five tools on purpose. Long unattended work is
    a process: a test suite, a build, a deploy, a backgrounded call, a dispatch. An `Edit` is
    never the thing that leaves a session unreachable for twenty minutes, so matching it would
    add reasons to fire without adding a case worth firing on -- and every needless fire spends
    the attention the real one depends on.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"matcher": "Bash",
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + WAKE_SHIM,
                        "timeout": 15,
                        "statusMessage": "showrunner: can anything wake you back to a goal?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "PreToolUse",
            lambda p: _registration(p, "PreToolUse", "wake-gate"), "wake gate")


WAKER_SHIM = os.path.join(".showrunner", "hooks", "github-waker.sh")


def register_waker(cfg, local=False):
    """Register the GitHub waker on Stop with asyncRewake. Returns (changed, message).

    REGISTERED BY DEFAULT, because it is inert until a project configures `waker`: unconfigured,
    it exits at once. And in a linked worktree it exits at once too, so the Crawlers that inherit
    the registration are never held at their turn-end by it.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + WAKER_SHIM,
                        "asyncRewake": True,
                        "timeout": 604800,
                        "statusMessage": "showrunner: watching GitHub for activity"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        changed, msg = _register_locked(
            cfg, path, entry, json, atomic_write_json, "Stop",
            lambda p: _registration(p, "Stop", "github-waker"), "GitHub waker")
        if changed or msg:
            return changed, msg
        return _raise_waker_timeout(cfg, path, entry["hooks"][0]["timeout"], json,
                                    atomic_write_json)


def register_waker_session_start(cfg, local=False):
    """Register the GitHub waker on SessionStart (startup, resume) with asyncRewake too. Returns
    (changed, message).

    A WAKER STARTS ONLY AT A TURN END, so a session resumed under a new host (SRCode restarts it
    on every launch) was watched by nobody until its first turn ended; the old host's waker, if
    any, is an orphan and now exits. MEASURED on Claude Code 2.1.322 under `claude -p` stream-json:
    an asyncRewake SessionStart hook does not hold startup (`init` at 0.23 s, against 15.25 s for
    the same hook without asyncRewake), and its exit 2 at 15 s started a turn. The shim is told
    `session-start`, so its heartbeat stamp is not read as a turn end.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"matcher": "startup|resume",
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + WAKER_SHIM + " session-start",
                        "asyncRewake": True,
                        "timeout": 604800,
                        "statusMessage": "showrunner: watching GitHub for activity"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "SessionStart",
            lambda p: _registration(p, "SessionStart", "github-waker"),
            "GitHub waker on SessionStart")


def _raise_waker_timeout(cfg, path, want, json, atomic_write_json):
    """An entry registered with a shorter timeout is raised in place. Returns (changed, message).

    The harness kills an async hook at its timeout, so an entry left at the old 1860 would stop a
    week-long waker after half an hour, which is the deafness the longer budget exists to end.
    Only the waker's own entry is touched, and only upward.
    """
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False, ""
    raised = False
    for group in (data.get("hooks") or {}).get("Stop") or []:
        for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
            if (isinstance(hook, dict) and WAKER_SHIM in str(hook.get("command", ""))
                    and isinstance(hook.get("timeout"), (int, float)) and hook["timeout"] < want):
                hook["timeout"] = want
                raised = True
    if not raised:
        return False, ""
    atomic_write_json(path, data)
    return True, ("raised the GitHub waker's timeout to %ds in %s, so the harness does not end "
                  "it before its budget" % (want, rel_or(path, cfg.root)))


CRAWLER_WAKER_SHIM = os.path.join(".showrunner", "hooks", "crawler-waker.sh")


def register_crawler_waker(cfg, local=False):
    """Register the Crawler waker on Stop with asyncRewake. Returns (changed, message).

    Registered for every checkout, and silent in a linked worktree, so the Crawlers that inherit
    the registration are never held at their turn-end by it. The week-long timeout matches the
    GitHub waker's: the harness kills an async hook at its timeout.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + CRAWLER_WAKER_SHIM,
                        "asyncRewake": True,
                        "timeout": 604800,
                        "statusMessage": "showrunner: watching for a Crawler that needs you"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "Stop",
            lambda p: _registration(p, "Stop", "crawler-waker"), "Crawler waker")


WRITE_SHIM = os.path.join(".showrunner", "hooks", "write-guard.sh")


def register_write_guard(cfg, local=False):
    """Register the write guard on PreToolUse, edit tools AND Bash (#95). (changed, message).

    Both, in ONE matcher, because the failure it exists for is the route between them: a guard on
    the edit tools alone is walked past by a heredoc, and the reported bypass was exactly that.
    """
    import json
    from .util import atomic_write_json, file_lock
    from .writeguard import MATCHER

    path = settings_target(cfg.root, local)
    entry = {"matcher": MATCHER,
             "hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + WRITE_SHIM,
                        "timeout": 20,
                        "statusMessage": "showrunner: may this role write there?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        return _register_locked(
            cfg, path, entry, json, atomic_write_json, "PreToolUse",
            lambda p: _registration(p, "PreToolUse", "write-guard"), "write guard")


def write_guard_enforces(cfg):
    """True only when the write guard is registered on Bash AND an edit tool, in either layer."""
    try:
        registered, matcher = _registration(settings_candidates(cfg.root), "PreToolUse",
                                            "write-guard")
    except Exception:                                   # noqa: BLE001
        return False
    m = matcher or ""
    return bool(registered) and "Bash" in m and ("Edit" in m or "Write" in m)


def register_whoami(cfg, local=False):
    """Announce the seat at SessionStart (#36). Returns (changed, message).

    SessionStart fires on every source, `compact` included, so one registration covers the seam
    that matters. The reported failure had showrunner installed, wired, and carrying a campaign —
    and every compaction refreshed the harness that owned these events while eroding the tool
    that owned neither. A rule that survives only until the next compaction is a rule for the
    first hour.

    THE PostCompact ENTRY IS RETIRED, not left: SessionStart(compact) already delivers the same
    announcement, so a second registration printed it twice into the window it exists to keep
    short. An install that still carries ours has it removed; anyone else's is left alone.
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + WHOAMI_HOOK,
                        "timeout": 20,
                        "statusMessage": "showrunner: what is this session?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with file_lock(_register_lock(cfg)):
        present = lambda p: _registration(p, "SessionStart", "whoami.sh")   # noqa: E731
        changed, note = _register_locked(cfg, path, entry, json, atomic_write_json,
                                         "SessionStart", present,
                                         "seat announcement (SessionStart)")
        notes = [note] if note else []
        for candidate in (settings_target(cfg.root, False), settings_target(cfg.root, True)):
            if _retire_postcompact_whoami(candidate, json, atomic_write_json):
                changed = True
                notes.append("retired the PostCompact seat announcement in %s — SessionStart "
                             "fires on compaction too, so it was arriving twice"
                             % rel_or(candidate, cfg.root))
    return changed, "\n".join(notes)


def _retire_postcompact_whoami(path, json, atomic_write_json):
    """Remove OUR whoami hook from PostCompact in `path`. True if the file changed."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return False
    hooks = data.get("hooks") if isinstance(data, dict) else None
    entries = hooks.get("PostCompact") if isinstance(hooks, dict) else None
    if not isinstance(entries, list):
        return False
    ours = lambda h: isinstance(h, dict) and \
        str(h.get("command", "")).endswith(WHOAMI_HOOK)                  # noqa: E731
    kept, changed = [], False
    for e in entries:
        inner = e.get("hooks") if isinstance(e, dict) else None
        if not isinstance(inner, list) or not any(ours(h) for h in inner):
            kept.append(e)
            continue
        changed = True
        rest = [h for h in inner if not ours(h)]
        if rest:
            kept.append(dict(e, hooks=rest))
    if not changed:
        return False
    if kept:
        hooks["PostCompact"] = kept
    else:
        del hooks["PostCompact"]
    atomic_write_json(path, data)
    return True


def register_stop_trigger(cfg, local=False):
    """Add the inert-Crawler Stop trigger to .claude/settings.json. Returns (changed, message).

    SAME ARGUMENT AS THE WORKTREE GUARD, one event over: a gate whose registration is left as an
    instruction is one that never runs. `waiting` already knew a Crawler was alive and inert;
    nothing consulted it at the one moment that decides anything, and the human was who noticed
    the run had stalled (#32).
    """
    import json
    from .util import atomic_write_json, file_lock

    path = settings_target(cfg.root, local)
    entry = {"hooks": [{"type": "command",
                        "command": "\"$CLAUDE_PROJECT_DIR\"/" + STOP_TRIGGER,
                        "timeout": 30,
                        "statusMessage": "showrunner: is a Crawler waiting on a message?"}]}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # THE LOCK LIVES IN OUR STATE DIR, NOT BESIDE THEIR FILE. It used to sit at
    # `.claude/settings.json.sr-lock.lock` — runtime state deposited in a directory that belongs
    # to Claude Code, ignored by nothing, and committed into this repo the first time `register`
    # ran. A consumer would get the identical stray file, and their `.gitignore` is not ours to
    # edit. `.showrunner/` already ignores `*.lock`, and runtime state living there is the
    # convention every other lock in this project follows.
    with file_lock(_register_lock(cfg)):
        return _register_locked(cfg, path, entry, json, atomic_write_json,
                                "Stop", _stop_registration, "inert-Crawler stop trigger")


def _registration(settings_path, event, marker):
    """(registered, matcher) for OUR entry on `event`, matched by `marker` in its command.

    `settings_path` may be ONE path or a list of them, searched in order. A hook counts as
    registered if it appears in ANY of them.

    THAT IS NOT A CONVENIENCE. This read `.claude/settings.json` alone, and a consumer reported
    `doctor` endorsing their arrangement in one line and erroring on it eleven lines later: the
    repo keeps showrunner out of its history, so the hooks are in the UNTRACKED
    `.claude/settings.local.json` — which is where `dispatch.py` itself says they belong, and
    which `cli.py`'s own hook-wiring net already reads. The pair existed in this codebase and
    was not carried one function over.

    `registered` is None when NO candidate file could be read — a state kept distinct from
    False, because "nobody configured hooks here" and "hooks are configured and ours is not
    among them" are different problems with different remedies. One unreadable file among
    several readable ones is not None: the answer is whatever the readable ones say.

    Keyed on the EVENT as well as the command, because showrunner registers on several and a
    detector that only knew one would report the Stop trigger as missing while it sat there
    working, or as present because a PreToolUse entry happened to match.
    """
    import json
    paths = [settings_path] if isinstance(settings_path, str) else list(settings_path)
    any_readable = False
    for path in paths:
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        any_readable = True
        for entry in (data.get("hooks") or {}).get(event) or []:
            if not isinstance(entry, dict):
                continue
            for hook in entry.get("hooks") or []:
                if isinstance(hook, dict) and marker in str(hook.get("command") or ""):
                    return True, entry.get("matcher") or ""
    return (False, None) if any_readable else (None, None)


def mirror_local_registration(cfg, tree):
    """Carry an UNTRACKED registration into a worktree. Returns a note, or "".

    `git worktree add` copies TRACKED files only. So a registration written to
    `.claude/settings.local.json` — the only place hooks can go in a repo that excludes this
    tool from its history, and the arrangement `doctor` explicitly endorses — does not cross
    into a single Crawler tree. Measured: a `--local` install produces worktrees with no
    `.claude` directory at all, so the worktree guard, the dispatch guard, the seat announcement
    and the reach gate are ALL absent from every Crawler, while the main checkout reports every
    one of them registered and healthy.

    That is this repo's own sentence — a guard is exactly as present as its registration — with
    the registration in a file that cannot reach the thing it guards. The tracked arrangement was
    never affected, which is why it survived: every check reads the main checkout, and the main
    checkout is correct.

    MERGED, NEVER COPIED. `harness.py` refuses to copy a hook-registration file for exactly this
    reason: the file carries the project's own statusLine, permissions and unrelated hooks, and a
    wholesale copy discards them. Only entries whose command names a showrunner shim are carried,
    and an entry already present is left alone.

    Best-effort: a spawn must not fail because a settings file could not be merged. The tree is
    still created, and the note says what did not happen rather than leaving it silent.
    """
    import json

    from .util import atomic_write_json

    src = os.path.join(cfg.root, ".claude", "settings.local.json")
    if not os.path.isfile(src):
        return ""
    try:
        with open(src) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return "could not read %s to carry its hooks into the tree: %s" % (rel(src, cfg.root), exc)

    # ANY HOOK THE PROJECT REGISTERS, not only showrunner's own. The first version carried
    # `.showrunner/hooks/` entries and nothing else, which is the same defect one project over:
    # a worktree would get showrunner's guards and NOT the harness's, while the main checkout
    # reported both registered. A Crawler's tree needs every guard the project runs, and which
    # of them showrunner happens to own is not a distinction the tree cares about.
    #
    # `$CLAUDE_PROJECT_DIR` is the test because it is what makes an entry portable: a hook named
    # by an absolute path outside the project would be carried into a tree where it may not
    # exist, and one named relative to the project resolves correctly wherever the tree is.
    ours = {}
    for event, entries in (data.get("hooks") or {}).items():
        for entry in entries or []:
            for hook in entry.get("hooks") or []:
                if "$CLAUDE_PROJECT_DIR" in str(hook.get("command") or ""):
                    ours.setdefault(event, []).append(entry)
                    break
    if not ours:
        return ""

    dest = os.path.join(tree, ".claude", "settings.local.json")
    try:
        existing = {}
        if os.path.isfile(dest):
            with open(dest) as fh:
                existing = json.load(fh)
        hooks = existing.setdefault("hooks", {})
        added = 0
        for event, entries in ours.items():
            have = hooks.setdefault(event, [])
            seen = {str(h.get("command")) for e in have for h in (e.get("hooks") or [])}
            for entry in entries:
                cmds = {str(h.get("command")) for h in (entry.get("hooks") or [])}
                if cmds - seen:
                    have.append(entry)
                    added += 1
        if not added:
            return ""
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        atomic_write_json(dest, existing)
        return ("carried %d untracked hook registration(s) into the tree — `git worktree add` "
                "copies tracked files only, so a --local registration would not have reached it"
                % added)
    except (OSError, ValueError) as exc:
        return "could not write %s: %s" % (rel(dest, cfg.root), exc)


def settings_target(root, local=False):
    """Which settings layer a registration WRITES.

    `--local` exists because `doctor` endorses an arrangement its own remedy would break. A repo
    that keeps showrunner out of its history puts the hooks in the UNTRACKED
    `settings.local.json`; running the printed `worktree register` there would commit five
    of this tool's hooks into a file shared with developers who have their own install.

    Reported by a consumer who did not run the remedy, and only because they read what it writes
    first. A printed fix that is silently wrong for the case the same report just praised is
    worse than printing no fix at all.
    """
    name = "settings.local.json" if local else "settings.json"
    return os.path.join(root, ".claude", name)


def settings_candidates(root):
    """Both layers a Claude Code hook can legitimately live in, tracked first.

    `settings.local.json` is untracked by design, which is the ONLY place hooks can go in a repo
    that keeps showrunner out of its history — the arrangement `doctor` explicitly endorses one
    line before it used to error on it.
    """
    return [os.path.join(root, ".claude", "settings.json"),
            os.path.join(root, ".claude", "settings.local.json")]


HOOKS_DIR_FRAGMENT = os.path.join(".showrunner", "hooks") + os.sep


def double_registered(root):
    """Hooks of OURS registered in BOTH settings layers. A sorted list of shim names, or [].

    A HOOK REGISTERED TWICE FIRES TWICE. `_register_locked` is idempotent within the file it
    writes and cannot see the other layer, so the two arrangements compose into a repo where
    every guard runs twice per tool call — two subprocesses, two notices, and a Stop trigger
    refusing a turn-end on the strength of two identical answers.

    IT IS ONE ORDINARY SEQUENCE AWAY, not a corner: `showrunner init` registers in the tracked
    `settings.json`, and `worktree register --local` then adds the same hooks to the untracked
    `settings.local.json`. Measured before this existed — both files carried the worktree guard,
    and nothing anywhere said so.

    REPORTED, NEVER REPAIRED AUTOMATICALLY, and that is the design rather than laziness. The
    tracked file may belong to a team that registered these hooks deliberately; deleting their
    entries because one developer ran an installer flag would be this tool editing shared source
    control on a private decision. The operator is told which shims collide and chooses.

    OURS IS DERIVED, NOT LISTED. Any hook command pointing into `.showrunner/hooks/` is one of
    ours, so a shim added later is covered without anybody remembering — the same reason the
    prose-file twins and the flag inventory are derived from the parser rather than enumerated.

    llm_chat measured this exact shape in their own installer: two copies of a hook deliver every
    message twice while advancing the cursor once, which reads from outside as the other agent
    repeating itself.
    """
    import json
    seen = {}
    for path in settings_candidates(root):
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            # UNREADABLE IS NOT EMPTY. A file that could not be parsed might hold anything, so it
            # is skipped rather than counted as "nothing registered here" — which would report a
            # genuine double as clean, in the direction nobody checks.
            continue
        if not isinstance(data, dict):
            continue
        for entries in (data.get("hooks") or {}).values():
            for entry in entries or []:
                for hook in (entry or {}).get("hooks") or []:
                    cmd = (hook or {}).get("command") or ""
                    if HOOKS_DIR_FRAGMENT in cmd:
                        seen.setdefault(os.path.basename(cmd.strip('"')), set()).add(path)
    return sorted(shim for shim, paths in seen.items() if len(paths) > 1)


def _guard_registration(settings_path):
    return _registration(settings_path, "PreToolUse", "worktree-guard")


def _stop_registration(settings_path):
    return _registration(settings_path, "Stop", "inert-crawler-gate")


def base_sha_of(cfg, tree):
    """The commit the held tree started from, read from the campaign record.

    Recorded at spawn precisely because git CANNOT reconstruct it afterwards: a fully-merged
    branch and one that never received a commit both have the base as their merge-base. So a
    fork that guessed with `merge-base` would silently start from the wrong place whenever the
    held tree had already merged, and produce a tree that looks right.

    Returns None when unknown, and callers must treat that as "ask", never as "use HEAD".
    """
    from . import campaign
    for entry in campaign.load(cfg).get("crawlers", []):
        if os.path.basename(str(entry.get("worktree") or "")) == tree:
            return entry.get("base_sha")
    return None


def fork(cfg, tree, session, base=None, name=None):
    """A tree of your own, from the same commit the held one started at.

    The answer the hijack prompt offers first, and the reason it is a VERB rather than a
    paragraph: told to "just make another worktree", a reader picks HEAD, which is not where
    the held tree started and is the one detail that makes the two trees incomparable.

    Returns (path, detail). Raises Refused on anything it will not guess at.
    """
    from . import harness
    from .util import Refused, git, slug

    src = tree_for(cfg, os.path.join(cfg.worktree_root, tree))
    if not src:
        raise Refused("%r is not a worktree under %s" % (tree, cfg.worktree_root))
    if base is None:
        base = base_sha_of(cfg, tree)
    if not base:
        raise Refused(
            "no recorded base commit for %r, and this will not guess one. git cannot tell a "
            "merged branch from an empty one after the fact, so a guessed base is wrong exactly "
            "when the held tree has already merged — silently, and the fork would look fine. "
            "Pass --base <commit> if you know it." % tree)

    # RESOLVE TO A SHA BEFORE CREATING ANYTHING, for the reason `spawn` does it: afterwards git
    # cannot tell a fully-merged branch from one that never received a commit, so the symbolic
    # ref is not recoverable as the thing it meant at this instant. A caller passing `--base
    # HEAD` also made the report say `base HEAD ... not HEAD`, which is a sentence that argues
    # with itself — observed on the first real fork.
    rc, resolved, _ = git(["rev-parse", "%s^{commit}" % base], cwd=cfg.root)
    if rc != 0 or not resolved.strip():
        raise Refused("git cannot resolve base %r in %s" % (base, cfg.root))
    base = resolved.strip()

    # THE NAME IS DERIVED FROM A PREFIX, so two sessions whose ids share their first 8
    # characters derive the same one — and the second then failed with "worktree path already
    # exists", which blames the path and sends the reader looking at the filesystem instead of
    # at the collision. Real session UUIDs make this rare, not impossible, and `--name` is the
    # answer either way; the refusal now says so.
    derived = name is None
    name = name or slug("%s-fork-%s" % (tree, (session or "x")[:8]), 60)
    if derived and os.path.exists(os.path.join(cfg.worktree_root, name)):
        raise Refused(
            "fork: %r already exists. The name is derived from the tree and the first 8 "
            "characters of your session id, so another session whose id starts the same way "
            "already forked this tree — this is a name collision, not a leftover directory. "
            "Pass --name <something> to choose your own." % name)
    from . import worktree as W
    path = W.create(cfg, name, "showrunner/%s" % name, base)
    injected, problems = W.inject(cfg, path)
    provisioned, hp, hw = harness.provision(cfg, path)
    provisioned = list(provisioned) + W.provision_bin(cfg, path)
    if hp and harness.spec(cfg)["require"]:
        W.remove(cfg, name, force=True)
        git(["branch", "-D", "showrunner/%s" % name], cwd=cfg.root)
        raise Refused("fork aborted — the new tree's harness is not the project's:\n  - %s"
                      % "\n  - ".join(hp))

    # THE RESULT OF THE ACQUIRE IS THE ANSWER, not a side effect. This discarded it and the CLI
    # printed "lease held by you" unconditionally — so in the state where `enter` itself refuses
    # ("no session process could be resolved, this tree is unprotected"), `fork` moved the user
    # to a fresh tree, told them it was leased, and left it FREE. That lands on the recovery
    # path: fork is the FIRST remedy the hijack refusal offers, so the failure is reserved for
    # someone already being told their tree was taken.
    lease = Lease(cfg, name)
    try:
        got, holder = lease.acquire(session, who=INTERACTIVE)
    except locks.Unwritable as exc:
        # The tree exists by now; refusing would hide it. It is reported as not leased, why
        # included, exactly as an unresolvable pid is.
        got, holder = False, {"why": str(exc)}
    from . import events
    events.emit(cfg, "lease.forked", {"from": tree, "tree": name, "session": session,
                                      "base": base, "leased": bool(got)})
    return path, {"tree": name, "base": base, "from": tree, "injected": injected,
                  "provisioned": provisioned, "warnings": hw, "leased": bool(got),
                  "lease_holder": holder or {},
                  "problems": [] if not hp else hp}


def status(cfg, tree=None):
    """Every lease under this repo's lock root, or one. Read-only."""
    root = cfg.lock_root
    names = []
    if tree:
        names = [lease_name(tree)]
    elif os.path.isdir(root):
        names = sorted(d[:-len(".lock")] for d in os.listdir(root)
                       if d.startswith(PREFIX) and d.endswith(".lock"))
    out = []
    for name in names:
        t = name[len(PREFIX):]
        lease = Lease(cfg, t)
        state, h = lease.state()
        out.append({
            "tree": t,
            "state": state,
            "holder": h or {},
            "pid_basis": (lease.holder() or {}).get("pid_basis") if h else "",
            "caveat": app_server_caveat(cfg, t, h) if state == locks.HELD else "",
            "path": os.path.join(cfg.worktree_root, t),
            "exists": os.path.isdir(os.path.join(cfg.worktree_root, t)),
            "checked": now(),
        })
    return out
