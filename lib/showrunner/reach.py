"""What an agent REACHED FOR, and the mechanism it should have reached for instead.

THE REPORTED FAILURE. An agent several compactions deep had lost which campaign it was on and
what verbs existed, and "wasn't even using it" — it did the work by hand in the main checkout of
a repo carrying a live campaign. An agent that cannot remember a tool does not stop working; it
reaches for what it already knows. `git worktree add`, a raw dispatch, a hand-rolled todo list,
a note written into a memory file. Every one of those is a working action that produces a
plausible result, which is why nothing ever objected.

WHY THIS IS ADVICE AND NEVER A REFUSAL. Each reach named here is legitimate somewhere: people do
create worktrees by hand, and a memory file is the right home for plenty of things. A gate that
blocks a legitimate shape trains its own bypass, and the bypass outlives the lesson — the same
argument `pipeline-status-gate.sh` makes for noticing rather than denying. So this only ever adds
`additionalContext` to a call that proceeds.

WHY IT FIRES AT THE MOMENT OF REACH. SessionStart announces the tool, compaction included; that
announcement is read once and competes with everything else in the window. The moment an agent
types `git worktree add` is the moment it has a specific intent that a specific verb serves, and
it is the only moment at which naming that verb costs nothing to act on.

THE RULES NAME MECHANISMS, AND THE MECHANISMS ARE CHECKED. A table like this rots the first time
a verb is renamed, and a rule pointing at a verb that no longer exists is worse than no rule: it
teaches that the tool cannot do the thing. So every `verb` a rule names is verified against
`roles.verb_inventory()` — the parser's own list — by the suite, and a rule naming a dead verb
fails the run rather than misleading a reader.

FOREIGN MECHANISMS ARE DETECTED, NEVER ASSUMED. Some advice belongs to game_loop, which is a
separate project this repo consumes and does not modify. A rule carrying `requires` names a path
that must exist before the rule may speak, so a repo without game_loop is never told to run a
command it does not have.
"""
import json
import os
import re

# Each rule: (name, tools, pattern, verb, message).
#   tools   — tool names this can fire on; empty means any.
#   pattern — matched against the payload's searchable text, case-insensitively.
#   verb    — the showrunner verb the message names, or "" when it names none. CHECKED.
#   requires— path that must exist under the repo root for the rule to speak, a predicate
#             `f(root) -> bool` asked only once the pattern matched, or "".
#             A predicate marked `takes_call = True` is asked `f(root, call)` with the hook
#             payload, for a rule that depends on where the session stands.
#   message — the text, or `f(root, call) -> str` built after `requires` passed; "" is silent.


def _no_waker_configured(root):
    """True when this repo has no `waker` watch, so a hand check of GitHub has a product."""
    try:
        from . import config, waker
        return waker.spec(config.load(start=root)) is None
    except Exception:                                           # noqa: BLE001
        return False


# ------------------------------------------------------------ reading another session's tree
# CLAUDE CODE LOADS A DIRECTORY'S INSTRUCTIONS THE FIRST TIME A SESSION READS A FILE BENEATH IT,
# and then KEEPS them: measured across this machine's transcripts, most nested loads are not the
# first read at all but the re-send after each compaction. So a lead that reads one file inside a
# Crawler's worktree pays for that tree's CLAUDE.md (and any `.claude/rules/`) once now and again
# at every compaction for the rest of the session, for content it did not want. The tools that
# triggered a load there were Read and a Bash read (`sed -n`, `cat`) of a path under the tree;
# Grep and Glob never appear in those transcripts, so nothing here claims they do or do not.
#
# `git show <branch>:<path>` reads the same bytes without the load, and `git diff` reads the
# change. Advice, like every rule here: a lead with a reason to read the tree reads it.
WORKTREE_READ_TOOLS = ("Read", "Bash")
_READ_VERB = re.compile(r"(cat|sed|head|tail|less|more|nl|bat)\s")
TOLD_NAME = "reach-told.json"
TOLD_TTL = 7 * 24 * 3600


def _tree_of(worktree_root, path):
    """The worktree directory `path` lies in under `worktree_root`, or None. Both realpath'd."""
    base = os.path.realpath(worktree_root)
    full = os.path.realpath(path)
    rel = os.path.relpath(full, base)
    if rel == "." or rel.startswith(".." + os.sep) or rel == ".." or os.path.isabs(rel):
        return None
    return os.path.join(base, rel.split(os.sep)[0])


def _read_paths(tool, tool_input, cwd):
    """The files this call reads, absolute. Read's own path; a Bash read verb's file arguments."""
    if tool == "Read":
        fp = tool_input.get("file_path")
        return [fp if os.path.isabs(fp) else os.path.join(cwd, fp)] if isinstance(fp, str) \
            and fp else []
    if tool != "Bash":
        return []
    out = []
    for seg in _command_segments(tool_input.get("command")):
        if not _READ_VERB.match(seg + " "):
            continue
        for tok in seg.split()[1:]:
            if tok.startswith("-") or tok == '""':
                continue
            full = os.path.expanduser(tok)
            full = full if os.path.isabs(full) else os.path.join(cwd, full)
            # EXISTING FILES ONLY: `sed -n 12,40p f` has a script word, and a word that names no
            # file is not a read of one.
            if os.path.isfile(full):
                out.append(full)
    return out


def _carries_instructions(tree, path):
    """Is there a CLAUDE.md or a `.claude/rules/` on the way from `tree` down to `path`'s dir?

    Nothing is loaded otherwise, so a tree without either costs nothing to read and draws no
    advice. Each directory from the tree's root to the file's own is asked, because Claude Code
    loads a nested one as well as the root's.
    """
    d = os.path.dirname(os.path.realpath(path))
    while True:
        if (os.path.isfile(os.path.join(d, "CLAUDE.md"))
                or os.path.isdir(os.path.join(d, ".claude", "rules"))):
            return True
        if d == tree or len(d) <= len(tree):
            return False
        d = os.path.dirname(d)


def _reader_owns(tree, cwd):
    """True when the session standing at `cwd` is the Crawler that `tree` belongs to.

    The seat comes from where the session stands, the way whoami derives it (`roles.seat`): a
    Crawler is a session in a linked worktree, or in the scratch dir its record names. A seat that
    cannot be resolved answers False, so the advice is given: a missed notice costs a CLAUDE.md
    per compaction, a spare one costs a paragraph.
    """
    if not cwd or not os.path.isdir(cwd):
        return False
    try:
        from . import config, roles
        rcfg = config.load(start=cwd)
        seat, _why = roles.seat(rcfg)
        if seat != roles.CRAWLER:
            return False
        own = rcfg.tree
        if own == os.path.realpath(rcfg.root):
            name = (roles.crawler_entry(rcfg) or {}).get("crawler")
            own = os.path.join(rcfg.worktree_root, name) if name else None
        return bool(own) and os.path.realpath(own) == tree
    except (Exception, SystemExit):                             # noqa: BLE001
        return False


def _tree_branch(tree):
    """The branch checked out in `tree`, read from its git files; None when it cannot be read."""
    try:
        with open(os.path.join(tree, ".git")) as fh:
            gitdir = fh.read().strip()
        if not gitdir.startswith("gitdir:"):
            return None
        gitdir = gitdir[len("gitdir:"):].strip()
        gitdir = gitdir if os.path.isabs(gitdir) else os.path.join(tree, gitdir)
        with open(os.path.join(gitdir, "HEAD")) as fh:
            head = fh.read().strip()
    except OSError:
        return None
    return head[len("ref: refs/heads/"):] if head.startswith("ref: refs/heads/") else head or None


def _told_path(root):
    return os.path.join(root, ".showrunner", TOLD_NAME)


def _already_told(root, key):
    """Was this session told about this tree? An unreadable ledger means NOT told."""
    try:
        with open(_told_path(root)) as fh:
            data = json.load(fh)
        return key in (data.get("told") or {})
    except (OSError, ValueError, AttributeError):
        return False


def _record_told(root, key):
    """Remember it. Best-effort: bookkeeping never breaks advice. Pruned on write."""
    path = _told_path(root)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        told = data.get("told") if isinstance(data, dict) and isinstance(
            data.get("told"), dict) else {}
        import time
        now = int(time.time())
        told = {k: t for k, t in told.items()
                if isinstance(t, (int, float)) and now - t <= TOLD_TTL}
        told[key] = now
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"told": told}, fh)
        os.replace(tmp, path)
    except OSError:
        return


def worktree_read(root, call):
    """The tree and file this call reads in ANOTHER session's worktree that carries instructions.

    Returns {"tree", "path", "key"} or None. `call` is the hook payload: tool_name, tool_input,
    cwd, session_id. The worktree root is read from config, the way spawn places trees. Said once
    per tree per session: a session already told about this tree gets None.
    """
    tool = call.get("tool_name") or ""
    tool_input = call.get("tool_input") if isinstance(call.get("tool_input"), dict) else {}
    if tool not in WORKTREE_READ_TOOLS or not root:
        return None
    try:
        from . import config
        wt_root = config.load(start=root).worktree_root
    except (Exception, SystemExit):                             # noqa: BLE001
        return None
    if not wt_root:
        return None
    cwd = call.get("cwd") or os.getcwd()
    session = call.get("session_id") or ""
    for path in _read_paths(tool, tool_input, cwd):
        tree = _tree_of(wt_root, path)
        if not tree or not os.path.isdir(tree):
            continue
        if not _carries_instructions(tree, path):
            continue
        key = "%s\t%s" % (session, tree) if session else ""
        if key and _already_told(root, key):
            continue
        if _reader_owns(tree, cwd):
            continue
        return {"tree": tree, "path": os.path.realpath(path), "key": key}
    return None


def _worktree_read_requires(root, call):
    hit = worktree_read(root, call or {})
    if call is not None:
        call["_worktree_read"] = hit
    return hit is not None


_worktree_read_requires.takes_call = True


def _worktree_read_message(root, call):
    """The advice, naming the tree's real branch and the file relative to the tree. Short: it is
    itself injected on every hit, which is once per tree per session."""
    hit = (call or {}).get("_worktree_read")
    if not hit:
        return ""
    tree, path = hit["tree"], hit["path"]
    branch = _tree_branch(tree) or "<its branch>"
    rel = os.path.relpath(path, tree)
    if hit.get("key"):
        _record_told(root, hit["key"])
    return ("You are reading inside %s, another session's worktree. Its CLAUDE.md/rules load "
            "into your context now and again at every compaction. Cheaper: `git -C %s show "
            "%s:%s`, `git -C %s diff HEAD...%s`, or ask its Crawler in its room. Once per tree "
            "per session."
            % (os.path.basename(tree), root, branch, rel, root, branch))


RULES = [
    # THE ONE THE REPORT ASKED FOR. A lesson written into a memory file is remembered; a lesson
    # written into an artifact is enforced. This repo's whole posture is that instructions do not
    # survive a compaction and checks do — and a memory file is an instruction with better
    # spelling. It is still the right home for preferences and for facts about a person, so this
    # names the distinction rather than objecting to the write.
    ("memory-write-could-be-hardened",
     ("Write", "Edit", "NotebookEdit"),
     r"(^|/)(memory/|MEMORY\.md|CLAUDE\.md)",
     "",
     ".game_loop/bin/game_loop",
     "You are writing to a memory file. If what you are recording is a LESSON ABOUT HOW TO "
     "WORK — a mistake not to repeat, a check that should have run — a memory is the weakest "
     "form of it: it is remembered, not enforced, and this project's founding rule is that "
     "enforcement lives in tools and artifacts, never in instructions. `game_loop harden "
     "--learning .. --artifact <real path> --mechanism .. --rung <1..6>` binds it to something "
     "that fails loudly, and rung 6 IS 'write it down' — the last resort, not the first. "
     "Preferences, and facts about a person or a project, belong here and need no hardening."),

    # A WORKTREE BY HAND IS THE 42-DISPATCH FAILURE IN ITS OTHER SPELLING. The tree appears, the
    # branch appears, and none of the guarantees do. Inside the managed worktree root it is not
    # this notice's to handle: the worktree guard REFUSES it there (`lease.hand_worktree`), and
    # this advice is what a tree anywhere else still gets.
    ("worktree-by-hand",
     ("Bash",),
     r"git\s+(-C\s+\S+\s+)?worktree\s+add",
     "spawn",
     "",
     "You are creating a worktree by hand. `showrunner spawn <leaf> --actor <name>` creates the "
     "same tree AND the branch, the lease, the claim a reaper can reclaim, the scratch dir and "
     "the brief — none of which a bare `git worktree add` produces. A tree without a lease is "
     "not protected from a second session writing into it, and a leaf without a claim is "
     "invisible to `showrunner ready`."),

    # A HAND-ROLLED WORK LIST BESIDE A GRAPH THAT ALREADY HOLDS ONE. Two lists of the work is how
    # one of them silently stops being true, and the graph is the one the tool reads.
    ("todo-beside-a-graph",
     ("TodoWrite",),
     r".",
     "ready",
     "",
     "This repo carries a showrunner graph, which is already a work list — one that records "
     "dependencies, claims and liveness, and that `ready` and `plan` read. A private todo list "
     "beside it is a second copy that nothing reconciles: work you close there stays open in "
     "the graph, and work another session claims never appears in yours. `showrunner ready` "
     "lists what is unblocked AND unclaimed; `showrunner add <title>` puts new work where the "
     "rest of the campaign can see it."),

    # A BRANCH FOR PARALLEL WORK, WITHOUT THE REST OF IT.
    ("branch-for-parallel-work",
     ("Bash",),
     r"git\s+(-C\s+\S+\s+)?(checkout\s+-b|switch\s+-c)\s",
     "spawn",
     "",
     "If this branch is for a parallel Crawler, `showrunner spawn` makes the branch inside its "
     "own worktree with a lease and a claim, so two sessions cannot land on it at once. If it "
     "is just a branch for your own work, carry on — this is a notice, not a refusal."),

    # MERGING A CRAWLER'S BRANCH BY HAND, measured across this machine's transcripts: 227 calls in
    # 7 repos, mostly `git merge --no-ff showrunner/<leaf>` into a campaign branch, one by one.
    ("merge-a-crawler-branch",
     ("Bash",),
     r"git\s+(-C\s+\S+\s+)?merge\s+[^;&|\n]*\bshowrunner/\S",
     "integrate",
     "",
     "You are merging a Crawler's branch by hand. `showrunner integrate` merges closed leaves "
     "one at a time and re-runs the checks on each MERGED result, so two branches that each "
     "pass alone cannot land as a trunk that fails. `--base <branch>` targets a campaign "
     "branch, `--only <leaf>[,<leaf>]` takes just those leaves, and `--dry-run` shows the order "
     "first."),

    # A SLEEP LOOP AROUND A SHOWRUNNER VERB, waiting for a leaf to close: 25 calls in 2 repos.
    ("poll-loop-on-a-campaign",
     ("Bash",),
     r"(until|while)\s+(!\s*)?\S*showrunner\s+(list|show|status|reconcile|ready|waiting)\b",
     "waiting",
     "",
     "You are polling showrunner in a loop. `showrunner waiting --follow` is that loop: it "
     "blocks while Crawlers are working and exits the moment that changes (1 when no dispatched "
     "work is live, 3 when one is BLOCKED or STALLED). Run it as a background task and its exit "
     "wakes you, with no sleep interval to guess."),

    # CHECKING GITHUB BY HAND for new issues and PRs: 1,568 calls in 11 repos, mostly owner
    # agents asking "anything new?" on every turn. Silent where the waker is already configured.
    ("watching-github-by-hand",
     ("Bash",),
     r"gh\s+(-R\s+\S+\s+)?(issue|pr)\s+(-R\s+\S+\s+)?list\b",
     "waker",
     _no_waker_configured,
     "You are checking GitHub by hand for new issues or PRs. `showrunner waker` does it for "
     "you: add a `waker` section to .showrunner/config.local.json naming the repos and who to "
     "trust, and the registered Stop hook wakes this session on a new issue, PR, comment, "
     "review or merge. `showrunner waker --once` looks once and reports."),
    # READING ANOTHER SESSION'S WORKTREE pulls that tree's CLAUDE.md into this context and keeps
    # it there through every compaction (see `worktree_read`). The message is built per call,
    # because the cheap route names the tree's real branch and the file's path inside it.
    ("read-inside-a-worktree",
     WORKTREE_READ_TOOLS,
     r".",
     "",
     _worktree_read_requires,
     _worktree_read_message),
]


# OTHER TOOLS' RULES, read from the file each ships. game_loop's advice is game_loop's to word:
# a rule about its gates written here would be a second statement of its behaviour, free to
# disagree with the first. So a repo carrying `.game_loop/reach.json` gets those rules too:
#   {"rules": [{"name": "...", "tools": ["Bash"], "pattern": "...", "message": "..."}]}
# An entry that does not parse, or whose pattern does not compile, is skipped: advice that
# cannot be read costs advice and nothing else.
FOREIGN_RULE_FILES = ((os.path.join(".game_loop", "reach.json"), "game_loop"),)


def foreign_rules(root):
    """(name, tools, pattern, verb, requires, message) for every readable foreign rule."""
    out = []
    for rel, owner in FOREIGN_RULE_FILES:
        try:
            with open(os.path.join(root, rel)) as fh:
                data = json.load(fh)
        except (OSError, ValueError, TypeError):
            continue
        for r in (data.get("rules") if isinstance(data, dict) else None) or []:
            if not isinstance(r, dict):
                continue
            name, pattern, message = r.get("name"), r.get("pattern"), r.get("message")
            tools = r.get("tools") or ()
            if not (isinstance(name, str) and isinstance(pattern, str)
                    and isinstance(message, str) and isinstance(tools, (list, tuple))):
                continue
            try:
                re.compile(pattern)
            except re.error:
                continue
            out.append(("%s:%s" % (owner, name), tuple(tools), pattern, "", "", message))
    return out


_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?\n.*?^\1$", re.S | re.M)


def _strip_heredocs(command):
    """Drop heredoc BODIES before matching. A mention is not a use.

    Measured the hour this shipped: writing a test whose source contained `git worktree add`
    inside a heredoc made this fire on the act of writing the test. The body of a heredoc is
    text being handed to another program — a file being written, a message, a script — and text
    ABOUT a command is not somebody running it. `pipeline-status-gate.sh` documents the same
    distinction for the same reason, having first matched its own source.

    A false positive is cheap here because this only ever advises. It is not free: an advisory
    channel that fires on documents about git becomes one a reader skims, and it is depended on
    precisely for the turns where the reader is not paying close attention.
    """
    return _HEREDOC.sub("", command)


_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_SPLIT = re.compile(r"[;\n]|&&|\|\||\|")


def _command_segments(command):
    """The COMMANDS in a shell string — not every place a phrase appears in it.

    THE SECOND DOOR ON MENTION-VERSUS-USE, reported from a real hit rather than a probe. Matching
    named payload fields fixed the case where a rule fired on a heredoc BODY. It does not fix a
    phrase inside a quoted ARGUMENT of a genuine command:

        dart run tool/kb.dart add URL --body "a note mentioning git worktree add in prose"

    The field is `command`, correctly. The phrase is data being passed to another program, and
    nothing in the payload says otherwise except the substring. The reporter hit it writing a
    knowledge-base entry whose body quoted `git worktree add` as the example of what NOT to do —
    the advice firing on prose about the advice.

    Two cheap discriminators, both theirs: the phrase was inside quotes, and it was not at a
    COMMAND BOUNDARY. So quoted contents are emptied and the string is split on `;`, `&&`, `||`,
    `|` and newlines; a rule then has to match at the START of a segment. `git` as the third word
    of somebody else's command line is not somebody running git.

    WHAT THIS DELIBERATELY CANNOT SEE, named here rather than left to be discovered: a real
    command inside quotes — `bash -c "git worktree add x"` — is now a miss. That is the right
    trade for a channel whose entire value is being worth reading: a false positive teaches a
    reader to skim, and this gate is depended on precisely for the turns when they are not
    reading carefully. `lease.command_paths` makes the same call for the same reason, and
    neither executes anything to find out.
    """
    text = _QUOTED.sub('""', _strip_heredocs(command or ""))
    return [seg.strip() for seg in _SPLIT.split(text) if seg.strip()]


def _searchable(tool, tool_input):
    """The text a rule matches against — the fields an intent actually shows up in.

    NOT `json.dumps(payload)`. Dumping the whole object makes every rule match on any field that
    happens to contain the word, including the file CONTENT of a write — so a rule about writing
    to a memory file would fire on a commit message that merely mentions memory. Matching named
    fields keeps a rule about a path a rule about a path.
    """
    if not isinstance(tool_input, dict):
        return ""
    fields = ("command", "file_path", "notebook_path", "path")
    parts = [_strip_heredocs(str(tool_input.get(f) or "")) for f in fields]
    if tool == "TodoWrite":
        # The intent IS the call; there is no path or command to read.
        parts.append("todowrite")
    return "\n".join(p for p in parts if p)


def advise(tool, tool_input, root=None, call=None):
    """Every rule that fires, as a list of (name, message). Empty when none do.

    Returns a LIST rather than the first hit: two reaches in one command is an ordinary shape
    (`git checkout -b x && git worktree add ..`), and reporting one of them silently drops the
    other. The caller decides how many to render.

    `call` is the whole hook payload (cwd, session_id), for the rules that depend on where the
    session stands; without it they see a payload of just this tool and input.
    """
    text = _searchable(tool, tool_input)
    if not text:
        return []
    call = dict(call or {}, tool_name=tool, tool_input=tool_input)
    segments = _command_segments((tool_input or {}).get("command")
                                 if isinstance(tool_input, dict) else "")
    out = []

    def say(name, message):
        said = message(root, call) if callable(message) else message
        if said:
            out.append((name, said))

    for name, tools, pattern, _verb, requires, message in RULES + (foreign_rules(root)
                                                                    if root else []):
        if tools and tool not in tools:
            continue
        if isinstance(requires, str) and requires and not (
                root and os.path.exists(os.path.join(root, requires))):
            continue
        if callable(requires) and not re.search(pattern, text, re.I | re.M):
            continue
        if callable(requires) and not (root and (
                requires(root, call) if getattr(requires, "takes_call", False)
                else requires(root))):
            continue
        # A COMMAND RULE MUST MATCH AT A COMMAND BOUNDARY; a path rule matches its field
        # anywhere, because a path is not a sequence of commands and has no boundaries to
        # respect. Which one a rule is is decided by whether it fired on the command text.
        if segments and re.search(pattern, "\n".join(segments), re.I | re.M):
            if any(re.match(pattern, seg, re.I) for seg in segments):
                say(name, message)
            continue
        if re.search(pattern, text, re.I | re.M) and not segments:
            say(name, message)
    return out


# THE VERB, NOT THE SUBSTRING. A message names a verb as `showrunner spawn`, and render swaps in
# the full binary path so the line can be run as written. A blind replace also rewrote any
# interpolated value ending in "showrunner": the worktree-read advice names the main checkout,
# and `git -C /Users/me/dev/showrunner show ...` came out as `git -C /Users/me/dev//Users/me/dev/
# showrunner/.showrunner_self/bin/showrunner show ...`. So the word counts only where it STARTS
# a word: the start of the message, or after whitespace or a backtick. After `/`, `_`, `-` or
# any other character it is the tail of a path or a name, and stays as written.
_SR_VERB = re.compile(r"(?<![^\s`])showrunner ")


def _render_verb(message, sr):
    """`message` with each showrunner VERB named as the binary `sr`; untouched when sr is None."""
    return _SR_VERB.sub(lambda _m: "%s " % sr, message) if sr else message


def render(hits, sr=None):
    """The additionalContext string for a set of hits, or "" for none."""
    if not hits:
        return ""
    lines = []
    for _name, message in hits:
        lines.append("▸ " + _render_verb(message, sr))
    return ("showrunner: you reached for something this project has a mechanism for. Not a "
            "refusal — the call is proceeding.\n\n" + "\n\n".join(lines))


def hook_payload(stream):
    """The PreToolUse payload, or ({}, reason). Never raises — see the guards' posture."""
    try:
        raw = stream.read()
    except Exception as exc:                                    # noqa: BLE001
        return {}, "stdin could not be read (%s)" % exc
    if not (raw or "").strip():
        return {}, "the payload was empty"
    try:
        return json.loads(raw), None
    except ValueError as exc:
        return {}, "the payload was not JSON (%s)" % exc
