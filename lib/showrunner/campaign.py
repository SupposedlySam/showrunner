"""The campaign record: lifecycle, reconciliation on resume, and serial integration.

Issues #7 and #9 are the same missing thing — showrunner has no memory of a campaign
between the moment a Crawler finishes and the moment its work is part of the trunk, and
no way to notice that a Crawler stopped existing.

**Lifecycle (#7).** The two pieces of state a Crawler holds are reclaimed by completely
different mechanisms, and only one of them is safe. The resource lock already handles
death correctly: the holder is a live PID, and a lock whose holder is not alive is
reclaimable. The graph claim does not — a claim marks a leaf in progress with no liveness
attached at all. A Crawler that dies (killed, out of context, usage limit, crashed tmux)
leaves its leaf claimed forever, and `ready` means unblocked *and unclaimed*, so **the
work silently leaves the queue**: `ready` goes dry, the orchestrator concludes the
campaign is complete, and the leaf is neither done nor visible as undone. That is worse
than a crash, because the loop terminates reporting success.

So a claim gets the same liveness the lock has, and reclaim is **loud**: a leaf that was
claimed and abandoned is evidence about either the work or the harness, and a run that
quietly re-queues it three times has learned nothing. On reclaim the worktree is not
necessarily garbage — it may hold the only copy of real work — so it is reported, never
deleted. Same for the Crawler's scratch dir.

**Resume (#9).** A campaign outlives a session, but its state lives in three places that
know nothing about each other: the graph, the filesystem (worktrees and branches), and
the locks. Nothing reconciles them, so a resumed orchestrator cannot answer its first
question: *which of these branches is already merged, which is abandoned, and which is a
live Crawler I must not disturb?* The record here is reconstructible from the graph plus
git rather than being a second source of truth that can disagree.

**Integration (#9).** A branch is integrated only when the checks pass on the **merged
result**, not when they passed on the branch. Green on a branch is evidence about a trunk
that no longer exists by the time the second branch lands — two Crawlers adding a
subcommand to the same dispatch table touch different lines and still produce a broken
trunk. So: merge serially, re-run the owed checks after each merge, and stop on the first
failure rather than stacking branches onto a broken trunk.
"""

import contextlib
import difflib
import json
import os
import re
import time

from .util import (atomic_write_json, boot_token, die, eprint, file_lock, git, now,
                   pid_alive, pid_is_ours, rel, run, same_boot, short_session,
                   try_file_lock)
from . import events, galley, gates, locks, worktree

RECORD = "campaign.json"


# ------------------------------------------------------------------ record
def path_for(cfg):
    return os.path.join(cfg.state_dir, RECORD)


def load(cfg):
    p = path_for(cfg)
    if not os.path.exists(p):
        return {"crawlers": [], "integrated": [], "base": None}
    with open(p) as fh:
        return json.load(fh)


def save(cfg, data):
    return atomic_write_json(path_for(cfg), data)


@contextlib.contextmanager
def _exclusive(cfg):
    """Serialize a read-modify-write of the campaign record across orchestrators.

    Without this the record silently loses entries: ten concurrent spawns left **three**
    surviving Crawlers. That is not a cosmetic loss — a Crawler missing from the record is
    one `reconcile` cannot find, `reap` cannot reclaim and `integrate` will not merge. The
    work would sit finished on a branch nobody looks at, which is this project's signature
    failure (an outcome that looks like completion and is not) arriving through a new door.
    """
    with file_lock(path_for(cfg)):
        yield


def record_spawn(cfg, spawn_record, pid=None, session=None):
    with _exclusive(cfg):
        return _record_spawn_locked(cfg, spawn_record, pid, session)


def _record_spawn_locked(cfg, spawn_record, pid=None, session=None):
    data = load(cfg)
    entry = dict(spawn_record)
    entry.update({
        "pid": pid,
        "boot": boot_token(),
        "session": session,
        "state": "spawned",
        "worktree": rel(spawn_record["worktree"], cfg.root),
        "scratch": rel(spawn_record["scratch"], cfg.root),
    })
    entry.pop("shares", None)  # an audit for the brief, not durable state
    data["crawlers"] = [c for c in data.get("crawlers", []) if c.get("crawler") != entry["crawler"]]
    data["crawlers"].append(entry)
    save(cfg, data)
    events.emit(cfg, "crawler.spawned", {"crawler": entry["crawler"], "leaf": entry.get("leaf"),
                "branch": entry.get("branch"), "worktree": entry.get("worktree"),
                "session": entry.get("session"), "pid": entry.get("pid")})
    return entry


def set_state(cfg, crawler, state, **extra):
    with _exclusive(cfg):
        data = load(cfg)
        was = None
        for c in data.get("crawlers", []):
            if c.get("crawler") == crawler:
                was = c.get("state")
                c["state"] = state
                c.update(extra)
        save(cfg, data)
        # THE one chokepoint for a Crawler's lifecycle: spawned -> running -> finished/retired/
        # abandoned all pass through here, so a viewer sees every transition without this module
        # having to remember to announce each one at its call site.
        events.emit(cfg, "crawler.state", {"crawler": crawler, "state": state, "was": was,
                    "why": extra.get("finished_why")})
        return data


# ----------------------------------------------------------- reconciliation
def existing_branches(cfg):
    """Every local branch name, in ONE git call. None when git could not be asked (#76).

    `branch_exists` spawns a `rev-parse` per branch, and `reconcile` asks it three times per
    Crawler — 544 subprocesses of a 869-subprocess, 20-second `waiting` on a real campaign, with
    essentially all the wall time spent waiting on processes. One `for-each-ref` answers all 544
    in 0.035s against 10.2s, measured by the reporter.

    THE CONSEQUENCE WAS NOT SLOWNESS. game_loop runs `waiting` as its watchdog probe under a
    hardcoded 15s timeout and reads a timeout as "the probe did not run at all" — which it
    reports as a broken watchdog and then STOPS SCHEDULING RE-CHECKS. Six days with no verdict
    logged, three Crawlers dead without committing in that window, each found by a human going
    to look. The watchdog was configured, armed, pointed at the documented command, and mute.

    None, never an empty set, when git fails. Empty means "this repo has no branches", which is
    a real and different answer, and collapsing them would make every branch read as missing —
    turning a failed read into a confident report that every Crawler's work had vanished.
    """
    rc, out, _ = git(["for-each-ref", "--format=%(refname:short)", "refs/heads/"], cwd=cfg.root)
    if rc != 0:
        return None
    return {line.strip() for line in out.splitlines() if line.strip()}


def branch_exists(cfg, branch, known=None):
    """`known` is a set from `existing_branches`, so a caller asking many times pays ONE call.

    Threaded explicitly rather than cached in a module global: a cache would need a lifetime,
    and the only honest lifetime is "this pass", which is exactly what a parameter says without
    anything to invalidate. A stale cache here reports a branch that exists as gone, which is
    the reading that makes a Crawler's work look lost.
    """
    if known is not None:
        return branch in known
    rc, _, _ = git(["rev-parse", "--verify", "--quiet", "refs/heads/%s" % branch], cwd=cfg.root)
    return rc == 0


def commits_ahead(cfg, branch, base, known=None):
    """How many commits `branch` has that `base` does not."""
    if not branch_exists(cfg, branch, known):
        return 0
    rc, out, _ = git(["rev-list", "--count", "%s..%s" % (base, branch)], cwd=cfg.root)
    if rc != 0:
        return 0
    try:
        return int(out.strip())
    except ValueError:
        return 0


def base_branch(cfg, base=None):
    """The ref every "is this merged?" question is asked against.

    A RESOLVER RATHER THAN A DEFAULT ARGUMENT, because the default was already there and was
    already unreachable. `reconcile` declared `base="HEAD"`; an explicit `None` walks straight
    past a default, and `integrate` handed it exactly that. `integrate` has no `--base` default
    ON PURPOSE — alone among the ten verbs that take one — because it compares the base to the
    CHECKED-OUT BRANCH NAME and dies when the two differ, so `default="HEAD"` would make every
    ordinary run refuse. It resolved `base or current` internally and then passed the RAW `None`
    to the reclaim pass afterwards.

    WHAT THAT COST, which is why this is not merely a crash fix: the failure landed in
    `git merge-base --is-ancestor <branch> None` AFTER the merge had already been committed, so
    every default `integrate` merged the work and then died before reclaiming a single tree. The
    trees accumulated silently, and `brief.py` went on telling each Crawler its worktree is
    deleted once the work integrates — the promise the whole scratch-dir discipline rests on,
    unkeepable on the only path anybody runs.
    """
    if base:
        return base
    _rc, out, _err = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=trunk(cfg))
    # Detached HEAD abbreviates to "HEAD", which is the honest answer and the one the callers
    # already handled; an empty read means git could not be asked, and "HEAD" is still the
    # closest true statement about where we stand.
    return (out or "").strip() or "HEAD"


def gc_base(cfg, explicit=None):
    """(base, how, caveat) for `gc`: which ref to judge against, why, and what a HELD row owes.

    THE CHECKOUT'S HEAD IS NOT WHERE WORK LANDS (#116). `gc` defaulted `--base` to HEAD, and the
    reported main checkout had a developer's feature branch out: 10 trees HELD as "not integrated
    anywhere", 3 of which `--base origin/main` reclaimed (7 GB). So the default is the remote's
    default branch, read from `origin/HEAD`, and HEAD only when that does not resolve.

    NEVER GUESSED SILENTLY. `how` is printed on every run, and `caveat` is non-empty whenever the
    base is not the remote's default branch: every HELD "not integrated" reason carries it, because
    "not in HEAD" read on a feature branch is a true sentence that answers the wrong question.
    """
    rc, out, _ = git(["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=cfg.root)
    ref = (out or "").strip()
    default = ref[len("refs/remotes/"):] if rc == 0 and ref.startswith("refs/remotes/") else None
    default_sha = _commit_of(cfg, default) if default else None
    if not default_sha:
        default = None
    if explicit:
        if default and _commit_of(cfg, explicit) == default_sha:
            return explicit, "--base, which is the remote's default branch (%s)" % default, ""
        return explicit, "--base", (
            "judged against %s, which is not the remote's default branch (%s)"
            % (explicit, default or "origin/HEAD does not resolve"))
    if default:
        return default, "origin/HEAD, the remote's default branch", ""
    current = base_branch(cfg)
    return "HEAD", ("HEAD (%s), because origin/HEAD does not resolve — set it with `git remote "
                    "set-head origin --auto`, or pass --base" % current), (
        "judged against HEAD (%s) because origin/HEAD does not resolve; that may not be where "
        "work lands — pass --base <branch>" % current)


def base_lag(cfg, base):
    """A note when the local branch of the same name holds commits `base` does not, else "".

    `integrate` merges into the LOCAL branch, so until it is pushed, `origin/main` lacks work that
    landed. That holds trees rather than deleting them, which is the safe direction, but the
    reason has to be on screen or the HELD list reads as unintegrated work.
    """
    if not base or "/" not in base or base.startswith("refs/"):
        return ""
    local = base.split("/", 1)[1]
    rc, out, _ = git(["rev-list", "--count", "%s..refs/heads/%s" % (base, local)], cwd=cfg.root)
    try:
        ahead = int((out or "").strip()) if rc == 0 else 0
    except ValueError:
        ahead = 0
    if not ahead:
        return ""
    return ("local %s is %d commit(s) ahead of %s: work integrated there and not yet pushed "
            "reads as not integrated — push, or pass --base %s" % (local, ahead, base, local))


def _commit_of(cfg, ref):
    rc, out, _ = git(["rev-parse", "--verify", "--quiet", "%s^{commit}" % ref], cwd=cfg.root)
    return (out or "").strip() if rc == 0 else None


def is_merged(cfg, branch, base, known=None):
    """True when `base` already contains every commit on `branch`."""
    if not branch_exists(cfg, branch, known):
        return None
    rc, _, _ = git(["merge-base", "--is-ancestor", branch, base], cwd=cfg.root)
    return rc == 0


def ancestry(cfg, pairs, resolved=None):
    """Is each `tip` an ancestor of (or equal to) its `base`? {(tip, base): bool}, in 3 git calls.

    WHY (#134): `reconcile` asked `is_merged` and `is_empty` one git call or two per recorded
    Crawler -- `merge-base --is-ancestor`, `cat-file -e`, `rev-list --count`. On this repo's own
    campaign that was 285 of 465 subprocesses and more than half the wall time of a warm pass.
    Both questions are "is this commit an ancestor of that one", so one walk answers all of them.

    THE SAME ANSWER AS `git merge-base --is-ancestor tip base`, by construction:
      1. `cat-file --batch-check` resolves every name as `<name>^{commit}`, the same DWIM and the
         same peel the per-record calls do. A name that does not resolve is left UNANSWERED.
      2. `merge-base --octopus` over the resolved bases gives M, a common ancestor of all of them.
      3. `rev-list --topo-order --parents` over every tip and base, `^M`, is W: every commit some
         of them reach that M does not. Children come before parents, so one pass carries "which
         bases reach this commit" down every parent edge inside W.
    Then: a tip outside W is reachable from M, so it is an ancestor of every base. A base outside
    W can only be M itself, so a tip inside W is not its ancestor. Otherwise the walk decides.

    A PAIR MISSING FROM THE MAP WAS NOT ANSWERED, and the caller asks it the per-record way.
    None means a git call failed: it answered nothing, so it marks nothing merged and nothing
    empty. Names holding whitespace never enter the batch (the protocol is one name per line).

    `resolved`, when a dict, receives {name: commit sha} for every name the first call resolved.
    """
    pairs = [(t, b) for t, b in pairs if t and b]
    names, seen = [], set()
    for t, b in pairs:
        for n in (t, b):
            if n not in seen and not any(c.isspace() for c in n) and "\0" not in n:
                seen.add(n)
                names.append(n)
    if not names:
        return {}
    rc, out, _ = git(["cat-file", "--batch-check=%(objectname) %(objecttype)"], cwd=cfg.root,
                     input="".join("%s^{commit}\n" % n for n in names))
    lines = (out or "").splitlines()
    if rc != 0 or len(lines) != len(names):
        return None
    sha = {}
    for n, line in zip(names, lines):
        parts = line.split(" ")
        if len(parts) == 2 and parts[1] == "commit" and _is_sha(parts[0]):
            sha[n] = parts[0]
    if resolved is not None:
        resolved.update(sha)
    pairs = [(t, b) for t, b in pairs if t in sha and b in sha]
    bases = sorted({sha[b] for _t, b in pairs})
    if not bases:
        return {}
    if len(bases) == 1:
        m = bases[0]
    else:
        rc, out, _ = git(["merge-base", "--octopus"] + bases, cwd=cfg.root)
        m = ((out or "").split() or [""])[0]
        if rc != 0 or not _is_sha(m):
            return None
    starts = sorted({sha[t] for t, _b in pairs} | set(bases))
    rc, out, _ = git(["rev-list", "--topo-order", "--parents", "--stdin"], cwd=cfg.root,
                     input="".join("%s\n" % x for x in starts) + "^%s\n" % m)
    if rc != 0:
        return None
    order, parents = [], {}
    for line in (out or "").splitlines():
        parts = line.split()
        if not parts or not all(_is_sha(x) for x in parts):
            return None
        order.append(parts[0])
        parents[parts[0]] = parts[1:]
    bit = {b: 1 << i for i, b in enumerate(bases)}
    reach = {}
    for c in order:
        r = reach.get(c, 0) | bit.get(c, 0)
        reach[c] = r
        for p in parents[c]:
            if p in parents:
                reach[p] = reach.get(p, 0) | r
    ans = {}
    for t, b in pairs:
        tip, base = sha[t], sha[b]
        if tip not in parents:
            ans[(t, b)] = True
        elif base not in parents:
            ans[(t, b)] = False
        else:
            ans[(t, b)] = bool(reach[tip] & bit[base])
    return ans


def head_in_no_ref(cfg, tree):
    """Is this tree's HEAD commit reachable from NO ref? True / False / None.

    THE ONE CASE THAT ACTUALLY LOSES COMMITTED WORK (#79). Refs live in the SHARED store, so
    removing a branch-backed worktree never removes its commits — which is what makes the whole
    reclaim lossless. A DETACHED tree is different: its HEAD is reachable only from
    `.git/worktrees/<name>/HEAD`, and once the tree is gone the commit is unreachable and dies at
    the next `git gc`.

    IT REACHES SHOWRUNNER'S OWN TREES, which I had assumed it could not. `spawn` always creates a
    branch, so I expected every recorded tree to be branch-backed and the case to be somebody
    else's problem. Measured instead: detach a recorded tree, commit in it, and `gc` reports it
    RECLAIMABLE — because `is_merged` asks about the recorded BRANCH, which is merged, and
    nothing looked at where the tree's HEAD actually was. `gc --apply` would have deleted it.

    None IS "CANNOT TELL" AND HOLDS THE TREE, per this module's rule that a failed read must
    never license a delete. The caller says so out loud rather than holding silently: if this
    query ever stops working, `gc` becomes a no-op again, and a no-op that explains itself is
    recoverable where a quiet one is the bug this file just finished fixing.
    """
    if not tree or not os.path.isdir(tree):
        return None
    rc, sha, _ = git(["rev-parse", "HEAD"], cwd=tree)
    sha = (sha or "").strip()
    if rc != 0 or not sha:
        return None
    # `for-each-ref --contains` answers with the refs that contain the commit; empty means none.
    # `branch --contains` was the obvious query and is the wrong one — in a detached tree it
    # prints a "(HEAD detached from ...)" pseudo-entry, so the orphan looks contained.
    rc, out, _ = git(["for-each-ref", "--contains", sha, "--count=1", "--format=%(refname)"],
                     cwd=tree)
    if rc != 0:
        return None
    return not (out or "").strip()


def _merge_base(cfg, base, branch, memo=None):
    """`git merge-base base branch` as (rc, out), asked once per pass when `memo` is a dict.

    `content_in_base` and `landed_as` both ask it for the same pair in one `reconcile` pass
    (#134). The argv is identical, so the second asking can only repeat the first answer.
    """
    key = (base, branch)
    if memo is not None and key in memo:
        return memo[key]
    rc, out, _ = git(["merge-base", base, branch], cwd=cfg.root)
    if memo is not None:
        memo[key] = (rc, out)
    return rc, out


def content_in_base(cfg, branch, base, known=None, mbs=None):
    """Does `base` already contain every byte this branch changed? True / False / None.

    THE SQUASH-MERGE HOLE (#79). `is_merged` asks about ANCESTRY, and a squash-merge deliberately
    creates a new commit with no parent link to the branch — so a branch whose every byte is
    already in main reads as unmerged, forever. Reported from a checkout where `gc` reclaimed 0
    of 48 trees, some five months old, ~24 GB. In any repo that squash-merges, the merge test
    could never pass and `gc` was a no-op that printed a false reason.

    MEASURED against showrunner's own implementation before building, because the report named
    `git cherry` (patch-id matching) and showrunner uses `merge-base --is-ancestor`. Different
    mechanism, identical outcome: squash the branch, main holds every byte, `--is-ancestor`
    still answers no. The conclusion held even though the cause did not.

    None IS "CANNOT TELL" AND MUST NEVER LICENSE A REMOVAL. Every git failure, and the
    no-files-changed case, answers None rather than True — a branch that changed nothing is
    `is_empty`'s question, and answering True here would let this stand in for it.
    """
    if not branch or not branch_exists(cfg, branch, known):
        return None
    rc, mb = _merge_base(cfg, base, branch, mbs)
    if rc != 0 or not (mb or "").strip():
        return None
    # THE NAMES AS THEY ARE (#137). Under git's default core.quotePath, `--name-only` prints
    # `été.txt` as `"\303\251t\303\251.txt"`; passed back as a pathspec that matches nothing,
    # and `diff --quiet` over nothing exits 0: unintegrated work read as already in the base.
    # `-z` rather than `-c core.quotePath=false`, because the latter still quotes a name holding
    # a newline, tab, `"` or `\`. A name that is not UTF-8 cannot be decoded: cannot tell.
    try:
        rc, out, _ = git(list(CIB_NAMES_ARGS) + [mb.strip(), branch], cwd=cfg.root)
    except (UnicodeDecodeError, OSError):
        return None
    if rc != 0:
        return None
    files = names_z(out)
    if not files:
        return None
    # ONLY THE PATHS THE BRANCH TOUCHED. Comparing the whole trees would answer False for every
    # branch the moment base moved on independently, which is most of them. Each one LITERAL, so
    # `a*b.txt` does not also match `axb.txt`, which main may have changed on its own.
    rc, _, _ = git(["diff", "--quiet", base, branch, "--"] + literal_pathspecs(files),
                   cwd=cfg.root)
    return rc == 0


def names_z(out):
    """The paths in a `-z` name list (`diff --name-only -z`, `ls-files -z`), each as it is."""
    return [f for f in (out or "").split("\0") if f]


def literal_pathspecs(paths):
    """`paths` as pathspecs that each match exactly that path: no glob, no magic, no prefix."""
    return [":(literal)" + p for p in paths]


# A listed path the batch below does not look up: one holding a newline (cat-file's protocol is
# one name per line), a glob or backslash character, a leading `"` or `:`, or edge whitespace.
# Each goes the per-record way, so the answer stays whatever that path gives, whatever that is.
_PATHSPEC_SPECIAL = set('*?[\\\n')
# Config under which `diff --quiet` can call two different entries equal: an external diff, a
# textconv or a driver command (diff from contents), or ignored submodules. Any of it sends the
# whole batch the per-record way.
_CIB_CONFIG_RE = re.compile(r"^diff\.(external|ignoresubmodules|.*\.(textconv|command))( |$)",
                            re.I)


def _literal(path):
    return (bool(path) and path[0] not in '":' and path == path.strip()
            and not (set(path) & _PATHSPEC_SPECIAL))


def content_in_base_batch(cfg, branches, base, shas, store, mbs=None):
    """content_in_base for many branches at once: {branch: True / False / None}.

    THE SECOND DIFF IS A LOOKUP (#134). `diff --quiet base branch -- <files>` asks whether each
    listed path names the same entry, object id and mode, on both sides; tree-to-tree, git
    compares exactly those, and an absent path equals an absent path. So one
    `cat-file --batch-check` over `base:path` and `tip:path` for every branch's paths answers
    every branch. The first diff, the `--name-only` list, depends only on (merge-base, tip) and
    the store's signature, so it is kept on disk beside landed_as's patch-ids.

    A BRANCH THIS DOES NOT ANSWER IS LEFT OUT, and the caller asks it the per-record way:
      - its tip or base was not resolved this pass;
      - a listed path is not literal (see `_literal`), so the pathspec would not mean the path;
      - two sides differ on a tree or a gitlink, where submodule ignore settings can apply;
      - the cat-file line for any of its paths does not parse;
      - the whole batch, when diff config could make different entries compare equal
        (`_CIB_CONFIG_RE`, or GIT_EXTERNAL_DIFF), or when cat-file itself fails.
    None is answered here exactly where the per-record path answers it: merge-base or the name
    list failed, or the branch changed no path.
    """
    base_sha = shas.get(base)
    conf = store.config()
    if (not _is_sha(base_sha) or conf is None or os.environ.get("GIT_EXTERNAL_DIFF")
            or any(_CIB_CONFIG_RE.match(line) for line in conf)):
        return {}
    ans, want = {}, {}
    for br in dict.fromkeys(branches):
        tip = shas.get(br)
        if not _is_sha(tip):
            continue
        rc, mb = _merge_base(cfg, base, br, mbs)
        mb = (mb or "").strip()
        if rc != 0 or not mb:
            ans[br] = None
            continue
        files = store.changed(mb, tip) if _is_sha(mb) else None
        if files is None:
            try:
                rc, out, _ = git(list(CIB_NAMES_ARGS) + [mb, tip], cwd=cfg.root)
            except (UnicodeDecodeError, OSError):
                continue
            if rc != 0:
                ans[br] = None
                continue
            files = names_z(out)
            if _is_sha(mb):
                store.put_changed(mb, tip, files)
        if not files:
            ans[br] = None
        elif all(_literal(f) for f in files):
            want[br] = (tip, files)
    if not want:
        return ans
    lines = []
    for tip, files in want.values():
        for f in files:
            lines += ["%s:%s" % (base_sha, f), "%s:%s" % (tip, f)]
    try:
        rc, out, _ = git(["cat-file", "--batch-check=%(objectname) %(objectmode) %(objecttype)"],
                         cwd=cfg.root, input="".join(x + "\n" for x in lines))
    except (UnicodeDecodeError, OSError):
        return ans
    got = (out or "").split("\n")
    if rc != 0 or len(got) < len(lines):
        return ans

    def entry(asked, line):
        if line == asked + " missing":
            return ("missing",)
        parts = line.split(" ")
        if (len(parts) == 3 and _is_sha(parts[0]) and len(parts[1]) == 6
                and parts[1].isdigit() and parts[2] in ("blob", "tree", "commit")):
            return tuple(parts)
        return None

    i = 0
    for br, (tip, files) in want.items():
        verdict = True
        for _ in files:
            a = entry(lines[i], got[i])
            b = entry(lines[i + 1], got[i + 1])
            i += 2
            if a is None or b is None:
                verdict = None
            elif verdict is not None and a != b:
                if "tree" in a + b or "commit" in a + b:
                    verdict = None
                elif verdict is True:
                    verdict = False
        if verdict is not None:
            ans[br] = verdict
    return ans


def _patch_id(cfg, patch):
    """`git patch-id --stable` over `patch`: [(patch_id, commit_or_zeros)], or None on failure."""
    rc, out, _ = run(["git", "patch-id", "--stable"], cwd=cfg.root, input=patch)
    if rc != 0:
        return None
    pairs = []
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
    return pairs


# ------------------------------------------------------------ landed_as's disk cache (#128)
# The exact git argv every cached patch-id comes from. They are written into the cache file's
# signature, so changing any of them invalidates every entry instead of serving ids that the new
# arguments would not have produced.
LANDED_DIFF_ARGS = ("diff", "--no-color", "--no-ext-diff")
LANDED_LOG_ARGS = ("log", "-p", "--no-color", "--no-ext-diff", "--format=commit %H")
LANDED_PATCH_ID_ARGS = ("patch-id", "--stable")
# content_in_base's first diff, cached in the same file: the paths a branch changed since its
# merge-base, a function of (merge-base, tip) and of the config the signature carries.
CIB_NAMES_ARGS = ("diff", "--name-only", "-z")
LANDED_CACHE_VERSION = 3
# HOW MANY BASES KEEP THEIR ENTRIES (#138). `gc` judges against origin/HEAD and every other pass
# against HEAD, so a store that kept only what the CURRENT pass used made the two evict each
# other whenever HEAD and origin/main differ: a gc after two warm reconciles re-read every
# `git log -p`, and the reconcile after it re-read them again. Each base named by a pass keeps
# exactly what ITS last pass used, for the LANDED_BASES_KEPT most recently named bases.
LANDED_BASES_KEPT = 4
# The config a cached answer depends on: diff.* (renames, rename limit, ignoreSubmodules, drivers),
# submodule.* (a gitlink's ignore setting decides whether it is listed), and core.quotePath (how
# a listed path is spelled).
LANDED_CONFIG_RE = r"^(diff\.|submodule\.|core\.quotepath$)"
_HEX = set("0123456789abcdef")


def _is_sha(v):
    return isinstance(v, str) and len(v) in (40, 64) and set(v) <= _HEX


class LandedStore:
    """landed_as's patch-ids, kept on disk across runs. One per `reconcile` pass.

    WHY: every `snapshot`, `status` and `reconcile` started with an empty map and re-read
    `git log -p merge-base..base` for every squash-merged leaf: 97 s in a 1.7k-commit repo, on
    every poll, with base unchanged.

    WHAT IS KEPT, all keyed by full SHAs, never by a ref name that can move:
      ranges  "<merge-base> <base>" -> {"ids": {patch-id: first sha with it}, "dups": bool}
      tips    "<merge-base> <branch tip>" -> the branch's one patch-id
      names   "<merge-base> <branch tip>" -> the paths `git diff --name-only` lists (content_in_base)
    plus the format version and a signature of everything the answers depend on (the git argv
    above, `git --version`, the config LANDED_CONFIG_RE matches, and the main checkout's
    .gitmodules). Either one differing makes the WHOLE file a miss.

    A WRONG ENTRY READS "LANDED" FOR WORK THAT NEVER LANDED, and that licenses removing a tree.
    So a file that is missing, unreadable, truncated, of another version or signature, or whose
    shape does not validate entry by entry is treated as ABSENT: everything recomputes, and the
    file is rewritten whole. Never a partial trust, never "no entries" (which would read False).
    A None ("cannot tell") is never stored, so a git call that failed is retried next run.

    BOUNDED PER BASE: `save` keeps, for each of the LANDED_BASES_KEPT bases most recently passed
    as `base`, the entries that base's LAST pass used (#138), and nothing else. A slot is the
    base as NAMED ("main", "origin/main"), not its SHA, so a base that moves replaces its own
    slot and drops the old SHA's entries at once. A range for a merge-base no live Crawler
    shares, a tip that moved, a base nobody names any more: all dropped at a later save.
    """

    def __init__(self, cfg, path=None):
        self.cfg = cfg
        self.path = path or os.path.join(cfg.scratch_root, "_cache", "landed.json")
        self.ranges = {}
        self.tips = {}
        self.names = {}
        self.used_ranges = set()
        self.used_tips = set()
        self.used_names = set()
        self.dirty = False
        self.base = None        # the base this pass is judged against, AS NAMED: its slot (#138)
        self.passes = []        # [{"base", "ranges", "tips", "names"}], most recent first
        self._sig = None
        self._conf = None
        self._loaded = False
        self._bases = {}

    def config(self):
        """The LANDED_CONFIG_RE config lines, read once per pass. None: cannot tell."""
        if self._conf is None:
            # rc 1 is "no such keys", a real answer; anything else is a read that did not happen.
            rc, conf, _ = git(["config", "--get-regexp", LANDED_CONFIG_RE], cwd=self.cfg.root)
            if rc not in (0, 1):
                return None
            self._conf = sorted((conf or "").splitlines())
        return self._conf

    def signature(self):
        """What every cached answer depends on besides the SHAs in its key. None: cannot tell."""
        if self._sig is None:
            rc, ver, _ = git(["--version"], cwd=self.cfg.root)
            if rc != 0:
                return None
            conf = self.config()
            if conf is None:
                return None
            import hashlib
            try:
                with open(os.path.join(self.cfg.root, ".gitmodules"), "rb") as fh:
                    mods = hashlib.sha256(fh.read()).hexdigest()
            except FileNotFoundError:
                mods = None
            except OSError:
                return None
            self._sig = json.dumps({"diff": LANDED_DIFF_ARGS, "log": LANDED_LOG_ARGS,
                                    "patch_id": LANDED_PATCH_ID_ARGS, "names": CIB_NAMES_ARGS,
                                    "git": ver.strip(), "config": conf, "gitmodules": mods},
                                   sort_keys=True)
        return self._sig

    def load(self):
        """Read the file once. Anything short of a fully valid file leaves the store EMPTY."""
        if self._loaded:
            return
        self._loaded = True
        sig = self.signature()
        try:
            with open(self.path, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, ValueError):
            return
        try:
            data = json.loads(text)
        except ValueError:
            return
        if not isinstance(data, dict) or data.get("version") != LANDED_CACHE_VERSION:
            return
        if sig is None or data.get("sig") != sig:
            return
        ranges, tips, names = data.get("ranges"), data.get("tips"), data.get("names")
        if (not isinstance(ranges, dict) or not isinstance(tips, dict)
                or not isinstance(names, dict)):
            return
        good_r, good_t, good_n = {}, {}, {}
        for k, v in ranges.items():
            parts = k.split(" ") if isinstance(k, str) else []
            if (len(parts) != 2 or not all(_is_sha(x) for x in parts) or not isinstance(v, dict)
                    or not isinstance(v.get("ids"), dict)
                    or not isinstance(v.get("dups"), bool)
                    or not all(_is_sha(p) and _is_sha(c) for p, c in v["ids"].items())):
                return
            good_r[(parts[0], parts[1])] = {"ids": dict(v["ids"]), "dups": v["dups"]}
        for k, v in tips.items():
            parts = k.split(" ") if isinstance(k, str) else []
            if len(parts) != 2 or not all(_is_sha(x) for x in parts) or not _is_sha(v):
                return
            good_t[(parts[0], parts[1])] = v
        for k, v in names.items():
            parts = k.split(" ") if isinstance(k, str) else []
            if (len(parts) != 2 or not all(_is_sha(x) for x in parts) or not isinstance(v, list)
                    or not all(isinstance(p, str) and p.strip() for p in v)):
                return
            good_n[(parts[0], parts[1])] = list(v)
        passes = data.get("passes")
        if not isinstance(passes, list):
            return
        good_p = []
        for p in passes:
            if (not isinstance(p, dict) or not isinstance(p.get("base"), str)
                    or any(not isinstance(p.get(k), list) for k in ("ranges", "tips", "names"))):
                return
            keys = {}
            for k in ("ranges", "tips", "names"):
                keys[k] = set()
                for key in p[k]:
                    parts = key.split(" ") if isinstance(key, str) else []
                    if len(parts) != 2 or not all(_is_sha(x) for x in parts):
                        return
                    keys[k].add((parts[0], parts[1]))
            good_p.append(dict(keys, base=p["base"]))
        self.ranges, self.tips, self.names = good_r, good_t, good_n
        self.passes = good_p[:LANDED_BASES_KEPT]

    def seed(self, shas):
        """Take {ref: commit sha} already resolved as `ref^{commit}` this pass (by `ancestry`)."""
        for ref, sha in shas.items():
            if _is_sha(sha):
                self._bases.setdefault(ref, sha)

    def resolve(self, ref):
        """`ref` as a full commit SHA, once per pass. None: git could not answer."""
        if ref not in self._bases:
            rc, out, _ = git(["rev-parse", "--verify", "--quiet", "%s^{commit}" % ref],
                             cwd=self.cfg.root)
            out = (out or "").strip()
            self._bases[ref] = out if rc == 0 and _is_sha(out) else None
        return self._bases[ref]

    def tip(self, mb, tip):
        self.load()
        v = self.tips.get((mb, tip))
        if v is not None:
            self.used_tips.add((mb, tip))
        return v

    def put_tip(self, mb, tip, pid):
        self.tips[(mb, tip)] = pid
        self.used_tips.add((mb, tip))
        self.dirty = True

    def changed(self, mb, tip):
        """content_in_base's `diff --name-only mb tip` list from disk, or None."""
        self.load()
        v = self.names.get((mb, tip))
        if v is not None:
            self.used_names.add((mb, tip))
        return v

    def put_changed(self, mb, tip, paths):
        self.load()     # a store never loaded is never saved, and a later load would drop this
        self.names[(mb, tip)] = list(paths)
        self.used_names.add((mb, tip))
        self.dirty = True

    def range(self, mb, base):
        self.load()
        v = self.ranges.get((mb, base))
        if v is not None:
            self.used_ranges.add((mb, base))
        return v

    def older(self, mb, base):
        """Cached ranges from the same merge-base to some OTHER base, most recently written first."""
        self.load()
        return [(b, v) for (m, b), v in reversed(list(self.ranges.items()))
                if m == mb and b != base]

    def put_range(self, mb, base, ids, dups):
        self.ranges.pop((mb, base), None)
        self.ranges[(mb, base)] = {"ids": ids, "dups": dups}
        self.used_ranges.add((mb, base))
        self.dirty = True

    def save(self):
        """Keep what each recent base's last pass used, write it whole, atomically. Never raises.

        This pass's slot is `self.base` as named; it replaces that base's previous slot, and only
        the LANDED_BASES_KEPT most recent slots survive. An entry is kept when some surviving slot
        used it. The file is rewritten only when what it would hold differs from what it holds.
        """
        if not self._loaded:
            return False
        sig = self.signature()
        if sig is None:
            return False
        mine = {"base": self.base or "", "ranges": set(self.used_ranges),
                "tips": set(self.used_tips), "names": set(self.used_names)}
        passes = [mine] + [p for p in self.passes if p["base"] != mine["base"]]
        passes = passes[:LANDED_BASES_KEPT]
        keep = {k: set().union(*(p[k] for p in passes)) for k in ("ranges", "tips", "names")}
        ranges = {k: v for k, v in self.ranges.items() if k in keep["ranges"]}
        tips = {k: v for k, v in self.tips.items() if k in keep["tips"]}
        names = {k: v for k, v in self.names.items() if k in keep["names"]}
        # A slot lists only keys the file still holds, so it never names an entry it cannot vouch for.
        passes = [{"base": p["base"], "ranges": p["ranges"] & set(ranges),
                   "tips": p["tips"] & set(tips), "names": p["names"] & set(names)}
                  for p in passes]

        def shape(ps):
            return [(p["base"], frozenset(p["ranges"]), frozenset(p["tips"]),
                     frozenset(p["names"])) for p in ps]
        if (not self.dirty and len(ranges) == len(self.ranges) and len(tips) == len(self.tips)
                and len(names) == len(self.names) and shape(passes) == shape(self.passes)):
            return False
        data = {"version": LANDED_CACHE_VERSION, "sig": sig,
                "ranges": {"%s %s" % k: v for k, v in ranges.items()},
                "tips": {"%s %s" % k: v for k, v in tips.items()},
                "names": {"%s %s" % k: v for k, v in names.items()},
                "passes": [{"base": p["base"],
                            "ranges": sorted("%s %s" % k for k in p["ranges"]),
                            "tips": sorted("%s %s" % k for k in p["tips"]),
                            "names": sorted("%s %s" % k for k in p["names"])} for p in passes]}
        try:
            atomic_write_json(self.path, data)
        except OSError:
            return False
        self.ranges, self.tips, self.names, self.dirty = ranges, tips, names, False
        self.passes = passes
        return True


def _range_ids(cfg, lo, hi):
    """{patch-id: first sha in `git log lo..hi` with it}, and whether any id repeated. None: failed."""
    rc, log, _ = git(list(LANDED_LOG_ARGS) + ["%s..%s" % (lo, hi)], cwd=cfg.root)
    if rc != 0:
        return None
    pairs = _patch_id(cfg, log)
    if pairs is None:
        return None
    ids, dups = {}, False
    for p, sha in pairs:
        if p in ids:
            dups = True
        ids.setdefault(p, sha)
    return ids, dups


def _stored_range(cfg, store, mb, base_sha):
    """The patch-id map for mb..base_sha, from disk, incrementally, or whole. None: failed.

    INCREMENTAL ONLY WHEN IT IS PROVABLY THE SAME ANSWER. An older base B for this merge-base
    extends to the new one only if B is an ancestor of it (otherwise base was rewritten and
    mb..B holds commits mb..new does not). And only when no patch-id occurs twice across the two
    ranges: with every id unique the map is a function of the SET of commits, so the union is
    exactly what the whole log gives; with a repeat, which sha is "first" depends on git's walk
    order over the whole range, so it is recomputed whole rather than guessed.
    """
    hit = store.range(mb, base_sha)
    if hit is not None:
        return hit["ids"]
    for old, entry in store.older(mb, base_sha):
        if entry["dups"]:
            continue
        rc, _, _ = git(["merge-base", "--is-ancestor", old, base_sha], cwd=cfg.root)
        if rc != 0:
            continue
        got = _range_ids(cfg, old, base_sha)
        if got is None:
            return None
        new, dups = got
        if dups or any(p in entry["ids"] for p in new):
            break
        ids = dict(entry["ids"])
        ids.update(new)
        store.put_range(mb, base_sha, ids, False)
        return ids
    got = _range_ids(cfg, mb, base_sha)
    if got is None:
        return None
    store.put_range(mb, base_sha, got[0], got[1])
    return got[0]


def landed_as(cfg, branch, base, known=None, cache=None, store=None, mbs=None):
    """Did this branch's WHOLE change land in `base` as one commit? {sha, subject} / False / None.

    THE GROUND `content_in_base` CANNOT SEE. That one compares base's CURRENT bytes with the
    branch's on the paths it touched, so a branch that was squash-merged and whose files main
    then edited again reads False, and `gc` held its tree forever. Here the question is about
    history instead of the present: the branch's diff from its merge-base has one patch-id, and
    a commit in `merge-base..base` with the same patch-id IS that change, landed as one commit
    (the shape a squash-merge leaves). Read-only and offline.

    A squash edited at merge time carries a different patch-id and reads False; so does a branch
    that never landed. That is the conservative direction: the tree is held.

    None IS "CANNOT TELL" AND MUST NEVER LICENSE A REMOVAL: the branch is missing, any git call
    failed, or the branch's diff is empty (patch-id prints nothing for an empty patch).

    `cache` is a dict owned by the caller's pass. The `git log -p merge-base..base` it reads is
    the expensive half, and every branch spawned off the same base shares a merge-base, so it is
    computed once per (merge-base, base) rather than once per branch.

    `store` is a LandedStore: the same patch-ids kept on disk across runs, keyed by full SHAs
    (#128). It changes how often git is asked, never what this returns.
    """
    if not branch or not branch_exists(cfg, branch, known):
        return None
    try:
        rc, mb = _merge_base(cfg, base, branch, mbs)
        mb = (mb or "").strip()
        if rc != 0 or not mb:
            return None
        tip = base_sha = None
        if store is not None:
            tip, base_sha = store.resolve(branch), store.resolve(base)
            if not tip or not base_sha:
                return None
        pid = store.tip(mb, tip) if store is not None else None
        if pid is None:
            rc, diff, _ = git(list(LANDED_DIFF_ARGS) + [mb, tip or branch], cwd=cfg.root)
            if rc != 0:
                return None
            mine = _patch_id(cfg, diff)
            if not mine:
                return None
            pid = mine[0][0]
            if store is not None:
                store.put_tip(mb, tip, pid)
        key = (mb, base)
        ids = cache.get(key) if cache is not None else None
        if ids is None:
            if store is not None:
                ids = _stored_range(cfg, store, mb, base_sha)
                if ids is None:
                    return None
            else:
                got = _range_ids(cfg, mb, base)
                if got is None:
                    return None
                ids = got[0]
            if cache is not None:
                cache[key] = ids
        sha = ids.get(pid)
        if not sha:
            return False
        rc, subject, _ = git(["log", "-1", "--format=%s", sha], cwd=cfg.root)
        if rc != 0:
            return None
        return {"sha": sha, "subject": subject.strip()}
    except (UnicodeDecodeError, OSError):
        # A patch that is not text in the locale's encoding is a read that did not happen.
        return None


def is_empty(cfg, branch, base_sha, known=None):
    """Did this branch ever receive a commit?

    A branch with no commits of its own is not merged work — it is an **empty** branch,
    and it is exactly the shape a Crawler that died before its first commit leaves behind.
    Git cannot tell the two apart after the fact (a fully-merged branch and an empty one
    both have the base as their merge-base), so the base commit is recorded at spawn and
    compared against directly. Getting this wrong reads as "MERGED — safe to clean up"
    over a tree holding the only copy of unstaged work, which is the failure this whole
    module exists to prevent.

    Returns None when the answer is unknowable (no recorded base), so callers can say
    "unknown" rather than guess.
    """
    if not base_sha or not branch_exists(cfg, branch, known):
        return None
    rc, _, _ = git(["cat-file", "-e", "%s^{commit}" % base_sha], cwd=cfg.root)
    if rc != 0:
        return None
    # (cfg, BRANCH, BASE) — `commits_ahead` takes the branch first, and handing it these two the
    # other way round put a SHA where a branch name goes. `branch_exists` then looked for
    # refs/heads/<sha>, missed, and returned 0, so this read True for every branch ever spawned.
    # It survived because the only assertion over it covered the genuinely-empty branch, which is
    # the case a constant True gets right.
    return commits_ahead(cfg, branch, base_sha, known) == 0


def lingering_crawlers(cfg):
    """Crawler processes still alive well after their leaf closed. Read-only. (#29)

    The DETECTION already existed and was reachable only through `reap` — a verb somebody has
    to decide to run. That is the whole defect: a lingering process is invisible by
    construction. `status` says closed, the campaign reads quiet, and nothing prompts anyone to
    look, so "remember to reap after every wave" is advice followed on the days you do not need
    it.

    What it cost, measured by the consumer who reported it: two sessions ran 3h47m and 4h56m
    past their own closes. A finished session does not idle — it keeps polling whatever it was
    told to poll — and that polling exhausted a shared rate limit. The resulting 429 landed on a
    turn-end gate, so the orchestrator could neither confirm nobody was waiting nor withdraw
    from the rooms to fix it. A finished agent nobody noticed took down the checking machinery
    for everyone still working.
    """
    from . import dispatch as _dispatch
    out = []
    for entry in load(cfg).get("crawlers", []):
        ling = _dispatch.lingering(entry)
        if ling:
            out.append({"crawler": entry.get("crawler"), "leaf": entry.get("leaf"),
                        "pid": entry.get("pid"), "why": ling})
    return out


def orphans_in(entry, wt, cwds):
    """Processes still running inside a DEAD Crawler's worktree (#101).

    When a Crawler's session ends, the test runners and build daemons it started can keep
    running in its tree — reported: two test runners alive 2h42m after their leaf closed, on a
    machine loaded enough to stall other agents, and no verb said so. The parent link is gone by
    then (they are reparented to init), so the tie is the working directory.

    `proven` is the bar for ACTING on one, and it is deliberately high: reparented to init (it
    lost its parent — a human's shell sitting in the tree still has its terminal) AND started
    no earlier than this Crawler was dispatched. Anything else is reported and left alone.
    """
    if not cwds or not wt:
        return []
    from .util import process_ppid_command, process_started
    wt = os.path.realpath(wt)
    me = {os.getpid(), os.getppid()}
    dispatched = entry.get("dispatched_at")
    out = []
    for pid, cwd in sorted(cwds.items()):
        if pid in me or not cwd:
            continue
        real = os.path.realpath(cwd)
        if real != wt and not real.startswith(wt + os.sep):
            continue
        ppid, command = process_ppid_command(pid)
        if command is None:
            continue                        # gone since the listing
        started = process_started(pid)
        out.append({
            "pid": pid, "ppid": ppid, "command": command[:160],
            "age": (now() - int(started)) if started else None,
            "proven": bool(ppid == 1 and started and dispatched
                           and started >= float(dispatched) - 5),
        })
    return out


def orphan_processes(cfg, cwds=None):
    """Every process running inside the worktree of a Crawler that is no longer alive."""
    entries = [e for e in load(cfg).get("crawlers", [])
               if e.get("worktree") and not live(e)
               and os.path.isdir(cfg.abspath(e.get("worktree")))]
    if not entries:
        return [], True
    if cwds is None:
        from .util import process_cwds
        cwds = process_cwds()
    if cwds is None:
        return [], False
    found = []
    for e in entries:
        for o in orphans_in(e, cfg.abspath(e["worktree"]), cwds):
            found.append(dict(o, crawler=e.get("crawler"), leaf=e.get("leaf"),
                              worktree=e.get("worktree")))
    return found, True


def live(entry):
    """A Crawler is live only if its PID responds AND it was recorded this boot."""
    # THE SHARED COMPARISON, not a third copy of the rule. This site was named in #68's blast
    # radius and I fixed the other two while closing it — leaving the drifting-seconds defect
    # live in one of the three places the reporter listed. A raw `!=` here reads a one-second
    # NTP adjustment as proof of death, and would have read every pre-upgrade record as a
    # different boot the moment the token format changed.
    if entry.get("boot") and same_boot(entry["boot"], boot_token()) is False:
        return False
    if not pid_alive(entry.get("pid")):
        return False
    # A RECYCLED PID IS NOT A LIVE CRAWLER (#88). This site only reports, so its posture is the
    # opposite of `lingering`'s: PROVABLY someone else's process is dead-to-us, while
    # cannot-tell falls back to the pid answering — the same split the boot check above makes
    # with `is False` against lingering's `is not True`.
    return pid_is_ours(entry) is not False


def latest_by_leaf(entries):
    """The LAST Crawler entry recorded for each leaf: only that one can hold the leaf now."""
    out = {}
    for e in entries:
        if e.get("leaf"):
            out[e["leaf"]] = e
    return out


def park_why(reason):
    """What a plain park says about itself: the reason it RECORDED, then that it is accounted for.

    A park is not always a usage limit — `spawn --launch` parks a leaf whose first turn failed,
    and a lead parks for whatever it is waiting on — so the text states the recorded reason
    rather than assuming one. With no reason recorded it names no cause at all.
    """
    reason = (reason or "").strip()
    return ("%s — accounted for, not dead, and its claim survives" % reason if reason else
            "no reason recorded — accounted for, not dead, and its claim survives")


# THE VERDICTS THAT ASK NOTHING OF THE LEAD, and so may be summarised when only harness drift is
# left to say about them. An allow-list, so a verdict added later prints by default: finished
# work awaiting `integrate`, a tree that is the only copy and every alarm stay on their own line.
DRIFT_FOLDABLE = ("MERGED — safe to clean up", "NOTHING TO INTEGRATE", "RETIRED", "GONE")

_HARNESS_FACT = {
    # (harness, alive) -> the sentence. Alive means a gate that can still refuse a commit.
    ("drifted", True): ("HARNESS DRIFTED (LIVE) — this Crawler's rules or its harness scripts "
                        "no longer match the project's; its commit gate owes something else, "
                        "and its process is still running"),
    ("drifted", False): ("harness drifted — its rules or harness scripts no longer match the "
                         "project's, but no live process means its gate refuses nobody; "
                         "re-provision on resume"),
    ("undetermined", True): "HARNESS UNDETERMINED — cannot tell whether its rules match",
    ("undetermined", False): ("harness undetermined — cannot tell whether its rules match; "
                              "check before resuming"),
}


def _with_harness_fact(f):
    """State the harness beside the verdict, never in its place; set `harness_note` and
    `drift_folded`.

    The drift LEADS only while the process is alive and the ladder said LIVE or BLOCKED: that is
    a gate still answering a different question than the lead's, which is louder than LIVE.
    Wherever the ladder said PARKED, PARKED leads -- the lead has already dealt with that
    Crawler -- and the fact follows, alive or not. With no process the fact always follows.

    `drift_folded` marks a finding the printed report may count instead of listing: drifted,
    nothing running, and a verdict from DRIFT_FOLDABLE with nothing else on it to read.
    """
    note = _HARNESS_FACT.get((f.get("harness"), bool(f.get("alive"))))
    f["harness_note"] = note
    # No `alive` test: the ladder gives a live Crawler LIVE, BLOCKED or PARKED, never a
    # foldable verdict, so the allow-list already excludes it.
    f["drift_folded"] = bool(
        f.get("harness") == "drifted"
        and f["verdict"].startswith(DRIFT_FOLDABLE)
        and not f.get("orphans") and not f.get("questions")
        and not f.get("uncommitted") and not f.get("uncommitted_unknown"))
    if not note:
        return f
    if f.get("alive") and f["verdict"].startswith(("LIVE", "BLOCKED")):
        f["verdict"] = "%s · %s" % (note, f["verdict"])
    else:
        f["verdict"] = "%s · %s" % (f["verdict"], note)
    return f


def is_dead_holder(entry, leaf_status, parked, park_lapsed):
    """A LAUNCHED Crawler whose leaf is still claimed and open, and whose process is gone.

    Launched means a recorded pid: a Crawler spawned without --launch never had a process to
    lose. A park that COUNTS is excluded — a deliberate pause, and the claim survives on purpose.
    A watcher park whose watcher is gone (`park_lapsed`, from `crawler_watch_lapsed`) does not
    count, so it accounts for nobody: an exited Crawler under it is a dead holder like any other.
    `park_lapsed` is required, so no caller can get the old "every park excludes" by omission.
    Finished and retired entries are excluded: their leaf closing is what ended them.
    """
    return bool(entry.get("pid") and leaf_status == "in_progress"
                and not (parked and not park_lapsed)
                and entry.get("state") not in ("finished", "retired") and not live(entry))


def dead_holders(cfg, leaves):
    """{leaf id: {crawler, pid, error, ended}} for the in_progress leaves whose Crawler is dead.

    `ended` is `dispatch.exit_result`: how its last run ended, by the CLI's own result line
    when the log has one (#125)."""
    from . import dispatch as _dispatch
    latest = latest_by_leaf(load(cfg).get("crawlers", []))
    out = {}
    for leaf in leaves:
        e = latest.get(leaf["id"])
        if e and is_dead_holder(e, leaf.get("status"), leaf.get("parked"),
                                crawler_watch_lapsed(leaf) if leaf.get("parked") else ""):
            out[leaf["id"]] = {"crawler": e.get("crawler"), "pid": e.get("pid"),
                               "error": _dispatch.log_error(cfg, e),
                               "ended": _dispatch.exit_result(cfg, e)}
    return out


def exit_key(entry):
    """ONE EXIT of one Crawler: its pid and that pid's start time. A resume records a new pair,
    so the next exit is a new one; the same exit seen by every poll and every waker is one."""
    return "exited|%s|%s|%s" % (entry.get("crawler"), entry.get("pid"), entry.get("pid_started"))


def _dead_holder(cfg, entry, f, latest):
    """A DEAD HOLDER (#125): the latest Crawler on its leaf, launched, its process gone, its
    leaf still in_progress and not under a park that counts, and NOT a stand-down — that one is reported as
    blocked. {error, ended, summary, remedy, key} or None. One log read, for dead holders only."""
    if (latest.get(entry.get("leaf")) is not entry or f.get("blocked")
            or not is_dead_holder(entry, f.get("leaf_status"), f.get("parked"),
                                  f.get("park_lapsed") or "")):
        return None
    from . import dispatch as _dispatch
    ended = _dispatch.exit_result(cfg, entry)
    return {"error": _dispatch.log_error(cfg, entry), "ended": ended,
            "summary": _dispatch.exit_summary(ended), "key": exit_key(entry),
            "remedy": _dispatch.resume_command(entry.get("leaf"))}


# HOW LONG A SIZE MAY TAKE TO MEASURE (#136). A size is decoration beside a count: doctor prints
# it next to "N worktree(s)", gc next to each tree it would remove. Neither verb exists to walk
# disk, and on a checkout of 150 monorepo trees (144 GB of build output) the unbounded walk WAS
# the verb: doctor never finished, was killed by a 300 s timeout, and had printed nothing.
# Over the budget the answer is None, which every caller already prints as `?`.
TREE_BYTES_BUDGET = 2.0          # seconds — doctor's one probe of the whole worktree root
RECLAIM_SIZE_BUDGET = 20.0       # seconds — gc's sizes, ALL trees together, one deadline
# The clock is a module attribute so a test can advance it instead of building a slow tree.
_clock = time.monotonic

# WHY a size is None, because `?` alone says "could not walk" and "stopped walking" in one glyph,
# and those are different facts: the first is a permissions problem, the second is a big tree.
SIZE_MISSING = "missing"
SIZE_UNREADABLE = "unreadable"
SIZE_OVER_BUDGET = "over_budget"


def measure_tree(path, deadline=None):
    """(bytes, why) for a tree: bytes is None exactly when why is not None. None is NOT zero.

    `deadline` is a value of `_clock()`; once it passes the walk stops and answers
    (None, SIZE_OVER_BUDGET) — never the partial total, which would read as the tree's size.
    It is checked before every FILE as well as every directory (#138): one directory of a
    hundred thousand build outputs is a single step of the walk, and overran the budget whole."""
    # `os.walk` DOES NOT RAISE ON A MISSING PATH — it yields nothing, so the naive version
    # returned 0 for a directory that was not there. That is this file's own identity-element
    # defect committed inside the function whose docstring warns about it: 0 reads as "nothing
    # to reclaim" and None reads as "could not measure", and the caller prints `?` for one and a
    # size for the other. Caught by the assertion written for exactly this, which failed first.
    if not os.path.isdir(path):
        return None, SIZE_MISSING
    failed = []
    total = 0
    for root, _dirs, files in os.walk(path, onerror=failed.append):
        if deadline is not None and _clock() > deadline:
            return None, SIZE_OVER_BUDGET
        for name in files:
            if deadline is not None and _clock() > deadline:
                return None, SIZE_OVER_BUDGET
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                # One unreadable FILE is not an unreadable tree; the walk carries on and the
                # total is a floor. A directory that could not be opened is different, and
                # `onerror` catches that below.
                continue
    return (None, SIZE_UNREADABLE) if failed else (total, None)


def tree_bytes(path, deadline=None):
    """Bytes under a tree, or None if it cannot be walked (or not within `deadline`)."""
    return measure_tree(path, deadline)[0]


def reclaimable(cfg, graph, base="HEAD", caveat="", online=False):
    """Worktrees that are provably redundant, and — separately — every one held back and why.

    NOTHING EVER REMOVED A TREE (#75). `spawn` makes one per leaf, `integrate` leaves it,
    `reap` handles claims and locks whose owners are DEAD, and there was no gc. One reported
    checkout carried 178 trees and 133 GB, of which one belonged to a live Crawler. The cost
    that actually hurt was not disk: an AV suite at ~64% CPU across four processes continuously
    rescanning a duplicated monorepo, plus Spotlight, on a machine reported as "running slow"
    while almost nothing was running.

    AND EVERY BRIEF PROMISED OTHERWISE. brief.py tells each Crawler "your tree is deleted once
    your work is integrated and everything inside it goes too" — the justification for the whole
    scratch-dir discipline, and it was not true. A false sentence in a brief is worse than a
    missing feature: it is the reason a Crawler puts its `--proof` somewhere else, so the rule
    survives on an argument that does not hold.

    THREE CONDITIONS, ALL REQUIRED, AND `unknown` IS NOT ONE OF THEM.
      merged  — the branch is in `base`, so every commit survives the tree's removal. This is
                what makes the removal lossless: `spawn` can recreate the tree from the branch.
      clean   — no uncommitted changes. `reconcile` answers clean/dirty/UNKNOWN, and unknown is
                a failed read, not an empty one. It must never license a delete: the identity
                element this repo keeps finding, with somebody's only copy of their work on the
                other side of it.
      not alive — a live session's tree is its workspace.

    Returns (reclaimable, held_back). BOTH, because a gc that lists only what it will remove
    invites the reading that everything else is gone already — and the held-back list is where
    a dirty tree carrying real work announces itself.

    `online` adds a fourth kind of integration evidence, a merged PR on GitHub (prproof.py). It is
    asked only about trees that nothing else would hold, so a dirty or live tree spends no call.
    """
    take, held = [], []
    # RESOLVED HERE, ONCE, and that one value is both judged against and printed. `reconcile`
    # resolves its own copy, so the decisions were right while every row below formatted the
    # caller's raw argument: `integrate` passes None, and reported "merged into None".
    base = base_branch(cfg, base)
    findings = reconcile(cfg, graph, base, live_status=False)
    _integrated_via_leaf(cfg, findings)
    if online:
        from . import prproof
        prproof.prove(cfg, [f for f in findings if _held_only_unintegrated(cfg, f)], base)
        # A PR-proved leaf is an anchor in its own right: an earlier leaf stacked under it, pushed
        # nowhere, is integrated through it exactly as through a merged leaf.
        _integrated_via_leaf(cfg, findings)
    for f in findings:
        if not f.get("worktree_exists"):
            continue
        row = {"crawler": f.get("crawler"), "leaf": f.get("leaf"),
               "branch": f.get("branch"), "worktree": f.get("worktree")}
        orphan = head_in_no_ref(cfg, cfg.abspath(f.get("worktree")))
        if f.get("alive"):
            row["why"] = "its session is ALIVE — this is somebody's workspace right now"
        elif f.get("orphans"):
            row["why"] = ("%d process(es) still running in it (pid %s) — removing a tree under a "
                          "running process is worse than either. `showrunner reap --apply` stops "
                          "the ones proven to be this Crawler's"
                          % (len(f["orphans"]), ", ".join(str(o["pid"]) for o in f["orphans"])))
        elif f.get("tree") == "unknown":
            row["why"] = ("git could not be read in it, so whether it holds uncommitted work is "
                          "UNKNOWN — which is not the same as clean, and the difference is "
                          "somebody's only copy")
        elif f.get("tree") == "dirty":
            row["why"] = ("%d uncommitted change(s) — SURFACED, never deleted"
                          % len(f.get("uncommitted") or []))
        elif orphan is not False:
            # BEFORE the merge question, because it outranks it: the branch being merged says
            # the BRANCH's commits are safe, and says nothing about a HEAD sitting somewhere
            # else. This is the only state in the list where removing the tree destroys
            # committed work rather than merely inconveniencing somebody.
            row["why"] = ("its HEAD is on no branch and no ref contains it, so this tree is the "
                          "only thing keeping that commit alive — removing it loses the work"
                          if orphan else
                          "whether any ref contains its HEAD could not be determined, and an "
                          "unreadable answer must not license a delete. If this persists, `gc` "
                          "is holding everything for a reason you can fix: check `git "
                          "for-each-ref --contains` works in that tree")
        elif not (f.get("merged") or f.get("content_in_base") or f.get("landed_as")
                  or f.get("integrated_via") or f.get("integrated_pr")):
            # THE WORDING WAS FALSE FOR EVERY BRANCH-BACKED TREE, and the reporter was right to
            # say so: refs live in the SHARED store, so removing a worktree never removes its
            # branch, and the tree is not "the only remaining copy" of anything committed. A
            # sentence asserted where it is provably untrue trains people to ignore it — and it
            # is the exact sentence that would have mattered on the one tree in their checkout
            # that really was irrecoverable, where it was never printed.
            row["why"] = ("its branch is not in %s and %s does not already carry the bytes it "
                          "changed, so the work is not integrated anywhere. The branch itself "
                          "survives removing the tree — refs are shared — but nothing has "
                          "picked this work up" % (base, base))
            if caveat:
                row["why"] += " — %s" % caveat
            if online:
                row["why"] += " — online: %s" % (f.get("pr_why") or "no PR was looked up")
            else:
                hint = _gone_hint(cfg, f.get("branch"))
                if hint:
                    row["why"] += " — %s" % hint
        else:
            # SAY WHICH ANSWER MADE IT REDUNDANT. A squash-merge is reclaimed on a different
            # fact from an ancestry merge, and an operator reading a deletion should be able to
            # tell them apart without re-deriving it.
            via, pr = f.get("integrated_via"), f.get("integrated_pr")
            row["why"] = ("merged into %s" % base if f.get("merged") else
                          "%s already carries every byte this branch changed (squash-merge)"
                          % base if f.get("content_in_base") else
                          _landed_line(f["landed_as"], base) if f.get("landed_as") else
                          _pr_line(pr, base) if pr else
                          "its tip is an ancestor of %s's branch %s, which is %s"
                          % (via["crawler"] or "?", via["branch"],
                             "merged into %s" % base if via.get("merged") else
                             _pr_line(via["pr"], base) if via.get("pr") else
                             _landed_line(via["landed_as"], base) if via.get("landed_as") else
                             "carried byte-for-byte by %s (squash-merge)" % base))
            take.append(row)
            continue
        held.append(row)
    # SIZED LAST, ONLY WHAT WILL BE REMOVED, UNDER ONE DEADLINE (#136). One unbounded walk per
    # tree made `gc` as slow as the doctor that hung on the same walk across 150 monorepo trees.
    # Only `take` is sized because only its sizes are read — the report totals what it would
    # free, and a held tree's row carries no size at all rather than a None that would claim a
    # measurement failed. The deadline is shared because the cost is the sum. Past it a tree
    # answers None, which the report prints as `?` and totals as "at least".
    deadline = _clock() + RECLAIM_SIZE_BUDGET
    for row in take:
        row["bytes"] = tree_bytes(cfg.abspath(row["worktree"]), deadline)
    return take, held


def _via_record(a):
    """What a finding integrated through `a` records about it: one builder for the walk and the
    per-finding fallback, so the two paths cannot drift apart on what they say (#138)."""
    return {"crawler": a.get("crawler"), "branch": a["branch"],
            "merged": bool(a.get("merged")),
            "landed_as": a.get("landed_as") or None,
            "pr": a.get("integrated_pr")}


def _integrated_via_leaf(cfg, findings):
    """Mark each unintegrated finding whose tip is an ancestor of an integrated leaf's branch.

    THE EARLY COMMITS OF A SQUASHED PR (#116). Two leaves each committed once on a PR branch, later
    leaves committed on top and rewrote the same lines, and the PR was squash-merged. The leaf
    holding the final tip read as a squash-merge and was reclaimed; the two early ones did not,
    because main never carries their intermediate bytes. Their work landed all the same: every
    commit on them is a commit on the integrated branch.

    LEAF TO LEAF, NO NETWORK. The other end must be a branch this pass already judged integrated
    on its OWN evidence (`merged`, `content_in_base` True, `landed_as` a commit, or a merged PR
    `gc --online` proved), never on this rule, so the judgment cannot chain off itself. A merged
    PR's head that no leaf holds is consulted only under `--online` (prproof.py); offline such a
    tree stays HELD.

    An ancestry query that fails answers nothing, and nothing is marked: a failed read never
    licenses a delete.

    ONE GIT CALL PER FINDING, NOT PER (finding, anchor) PAIR (#131). The pair loop asked
    `merge-base --is-ancestor` once per anchor until one said yes, which on a checkout with 197
    recorded Crawlers was 3,371 calls and 103 s of a 145 s `snapshot`. `for-each-ref --contains`
    names every local branch holding the finding's tip in one call; the anchor chosen is still the
    FIRST in `anchors` order that is in that set, so the answer is the pair loop's answer. The tip
    is resolved exactly as before (the bare name); anchors are matched by exact branch name under
    refs/heads/, never by prefix. An anchor deleted since `anchors` was built is simply not
    listed, which is what the pair loop's failed query also concluded.

    AND ONE ANCESTRY WALK FOR ALL OF THEM, NOT A QUERY PER FINDING (#138). Each `for-each-ref
    --contains` tests every local branch, so on a monorepo checkout one gc spent 8.4 s here.
    `ancestry` answers every (finding, anchor) pair with `merge-base --is-ancestor`'s own answer
    in three calls, and the first anchor in order that holds the tip still wins. A pair is never
    built from a finding and its own branch. A name that does not resolve is in no answered pair,
    so it is marked through nothing and vouches for nothing, which is what its failed
    `for-each-ref` concluded. Only when the walk itself fails is each finding asked the
    per-finding way above, so a failed walk marks nothing on its own.
    """
    anchors = [f for f in findings
               if f.get("branch") and f.get("branch_exists")
               and (f.get("merged") or f.get("content_in_base") is True or f.get("landed_as")
                    or f.get("integrated_pr"))]
    heads = "refs/heads/"
    todo = [f for f in findings
            if not (f.get("merged") or f.get("content_in_base") or f.get("landed_as")
                    or f.get("integrated_via") or f.get("integrated_pr")
                    or not f.get("branch_exists"))
            and any(a["branch"] != f.get("branch") for a in anchors)]
    if not todo:
        return
    walk = ancestry(cfg, [(f["branch"], heads + a["branch"]) for f in todo for a in anchors
                          if a["branch"] != f["branch"]])
    for f in todo:
        if walk is not None:
            for a in anchors:
                if walk.get((f["branch"], heads + a["branch"])):
                    f["integrated_via"] = _via_record(a)
                    break
            continue
        rc, out, _ = git(["for-each-ref", "--contains", f["branch"], "--format=%(refname)",
                          heads], cwd=cfg.root)
        if rc != 0:
            continue
        holding = {r[len(heads):] for r in (out or "").splitlines() if r.startswith(heads)}
        for a in anchors:
            if a["branch"] == f.get("branch"):
                continue
            if a["branch"] in holding:
                f["integrated_via"] = _via_record(a)
                break


def carry(cfg, leaf, into):
    """Record that `leaf`'s work was moved onto local branch `into` (#139). Returns the line to
    print; refuses (Refused) when it cannot be shown exactly. No network.

    THE TICKET-BRANCH SHAPE. A lead merges, cherry-picks or rebases several leaves onto one ticket
    branch and opens one PR from it; the leaves' own branches are never pushed. `gc --online` looks
    a leaf's PR up under the branch recorded here as well as its own (prproof.py), and still
    proves it only on that PR's merged head, by the same exact tests checked here.

    REFUSED, never recorded on a guess, when: no Crawler entry names the leaf with a branch; that
    branch or `into` is not a local branch; or the leaf's work is on `into` by neither exact test
    (its tip an ancestor, or every commit patch-id-equal).
    """
    from .util import Refused
    from . import prproof
    heads = "refs/heads/"
    with _exclusive(cfg):
        data = load(cfg)
        entry = latest_by_leaf(data.get("crawlers") or []).get(leaf)
        branch = (entry or {}).get("branch")
        if not branch:
            raise Refused("carry: leaf %s has no branch — no Crawler entry in this campaign's "
                          "record names it with one, so there is no work to carry" % leaf)
        leaf_ok = git(["rev-parse", "--verify", "--quiet", heads + branch + "^{commit}"],
                      cwd=cfg.root)[0] == 0
        if not leaf_ok:
            raise Refused("carry: leaf %s's branch %s does not exist locally, so whether its work "
                          "is on %s cannot be checked" % (leaf, branch, into))
        into_ok = (git(["check-ref-format", "--branch", into], cwd=cfg.root)[0] == 0
                   and git(["rev-parse", "--verify", "--quiet", heads + into + "^{commit}"],
                           cwd=cfg.root)[0] == 0)
        if not into_ok:
            raise Refused("carry: %s is not a local branch here. Name the branch the leaf was "
                          "moved onto as `git branch` lists it" % into)
        own = into == branch
        if own:
            raise Refused("carry: %s is leaf %s's own branch; carrying names the OTHER branch its "
                          "work was moved onto" % (into, leaf))
        how, why = prproof.carried(cfg, heads + branch, heads + into, into)
        if not how:
            raise Refused("carry: leaf %s's work is not on %s by either exact test — %s. Nothing "
                          "was recorded" % (leaf, into, why))
        for c in data.get("crawlers") or []:
            if c.get("leaf") == leaf and c.get("branch") == branch:
                c["carried_into"] = into
        save(cfg, data)
    return ("carried %s (branch %s) into %s — %s. `gc --online` now also asks for %s's PR"
            % (leaf, branch, into,
               "its tip is an ancestor of it" if how == "ancestor" else
               "every one of its commits has a patch-id-equal commit on it", into))


def _held_only_unintegrated(cfg, f):
    """Would `reclaimable` hold this finding for no reason but not being integrated?"""
    return (f.get("worktree_exists") and not f.get("alive") and not f.get("orphans")
            and f.get("tree") == "clean"
            and not (f.get("merged") or f.get("content_in_base") or f.get("landed_as")
                     or f.get("integrated_via"))
            and head_in_no_ref(cfg, cfg.abspath(f.get("worktree"))) is False)


def _landed_line(landed, base):
    return ('landed in %s as %s "%s" (same patch-id as the branch\'s whole change)'
            % (base, landed["sha"][:12], landed["subject"]))


def _pr_line(pr, base):
    how = ("every one of its commits has a patch-id-equal commit on that head"
           if pr.get("how") == "patch-id" else
           "its tip %s is an ancestor of that head" % pr["tip"][:12])
    if pr.get("via"):
        return ("carried via %s (PR #%s, squash-merged: head %s, merge %s in %s), and %s"
                % (pr["via"], pr["number"], pr["head"][:12], pr["merge"][:12], base, how))
    return ("squash-merged as PR #%s (head %s, merge %s in %s), and %s"
            % (pr["number"], pr["head"][:12], pr["merge"][:12], base, how))


def _gone_hint(cfg, branch):
    """The offline hint: the branch's upstream is pruned as gone, so it may be a squash-merged PR."""
    if not branch:
        return ""
    from . import prproof
    remote, ref, gone = prproof.upstream(cfg, branch)
    if not gone:
        return ""
    return ("its upstream %s/%s is gone, so it is possibly squash-merged; re-run with --online"
            % (remote, ref))


def remove_reclaimed(cfg, row):
    """Remove one tree `reclaimable` chose. Returns (removed, why_not).

    CLASSIFICATION AND REMOVAL HAVE TO MEAN THE SAME "CLEAN" (#113). `reclaimable` discounts
    spawn's own writes, so a tree whose only change is the provisioned hook registration is
    reclaimable — and git, asked to remove it without force, sees a modified file and refuses.
    Every tree #99 made reclaimable was one git would not remove, and the caller reported all of
    them as removed.

    So the status is read AGAIN here, immediately before the removal, with the same split: any
    line that is somebody's work holds the tree, however it was classified a moment ago. Only
    then is it forced, and only when what remains is provisioning — a tree git already calls
    clean is removed without force, so git's own check stays in play wherever it agrees.

    AND THE DIRECTORY IS LOOKED AT AFTERWARDS. "git exited 0" is a report; the tree being gone
    is the fact, and the byte total printed to the operator is a claim about the fact.
    """
    path = cfg.abspath(row.get("worktree"))
    entry = next((e for e in load(cfg).get("crawlers") or []
                  if e.get("crawler") == row.get("crawler")), {})
    lines = worktree.dirty(path)
    if lines is None:
        return False, ("its status could not be re-read just before removing it, and an "
                       "unreadable answer must not license a delete")
    work, prov = worktree.split_provisioning(cfg, path, lines, entry.get("provisioned_files"))
    if work:
        return False, ("%d change(s) appeared after it was classified (%s) — kept"
                       % (len(work), ", ".join(worktree.status_path(l) for l in work[:3])))
    ok, err = worktree.remove(cfg, row["crawler"], force=bool(prov))
    if not ok:
        return False, "git refused to remove it: %s" % (err or "no reason given")
    if os.path.lexists(path):
        return False, "git reported the tree removed and %s is still on disk" % path
    return True, ""


def _shallow_tail(cfg, graph, entry, f, wt, record=True):
    """Leaf status, parked and blocked — the fields BOTH modes need (#76).

    Extracted rather than copied into the shallow path. Two computations of "is this Crawler
    blocked" are two statements of one policy, free to disagree, and this one decides whether a
    watchdog rings — the failure would be a `waiting` that says one thing and a `reconcile`
    that says another about the same live session.

    The blocked question costs a `stop_gate` call, but only for a Crawler that is ALIVE or whose
    leaf is still open, so it is bounded by the live work rather than by how many Crawlers the
    campaign ever had. That is the distinction that makes the shallow mode worth having.
    """
    leaf = None
    try:
        leaf = graph.show(entry["leaf"]) if entry.get("leaf") else None
    except Exception:
        pass
    f["leaf_status"] = leaf.get("status") if leaf else "unknown"
    f["parked"] = bool(leaf.get("parked")) if leaf else False
    f["park_reason"] = (leaf.get("park_reason") or "") if leaf and f["parked"] else ""
    # A WATCHER PARK WHOSE WATCHER DIED IS JUDGED AS UNPARKED (#121), by the same function
    # `waiting` asks, so reconcile's verdict and `waiting`'s list cannot part over it.
    f["park_lapsed"] = crawler_watch_lapsed(leaf) if f["parked"] else ""

    # BLOCKED IS NOT WORKING (issue #24). Asked of a tree that is still alive, because a refused
    # turn-end matters exactly while the process is up: that is the state where every other
    # signal here reads healthy and the Crawler is doing nothing. And of a DEAD one whose leaf is
    # still open, for one answer only: a harness that stood down and let it stop.
    f["blocked"], f["blocked_detail"] = (None, "")
    f["stood_down"], f["released"] = (None, None)
    open_leaf = f["leaf_status"] == "in_progress"
    if f["worktree_exists"] and (f["alive"] or open_leaf):
        from . import harness as _h
        seen = {}
        blocked, detail = _h.stop_gate(cfg, wt, entry.get("session"), seen)
        if seen.get("stood_down"):
            # A STAND-DOWN ON A CLOSED LEAF IS A FINISHED CRAWLER, not one that gave up.
            if not open_leaf:
                blocked, detail = False, ""
            else:
                f["stood_down"] = seen["stood_down"]
                detail = ("stood down after %d refusals, leaf still open%s — %s"
                          % (seen["stood_down"], "" if f["alive"] else
                             ", and its process has exited", detail))
        elif not f["alive"]:
            blocked, detail = None, ""          # dead and not stood down: not this question
        f["blocked"], f["blocked_detail"] = blocked, detail
        if f["blocked"] is not None:
            _journal_block(cfg, f, entry, wt, seen, record)
    return f


def _refusal(seen):
    """What identifies ONE refusal: the harness rewrites `at` and counts every block."""
    return {"since": seen.get("since"), "blocks_total": seen.get("blocks_total"),
            "stood_down": seen.get("stood_down")}


def _journal_block(cfg, f, entry, wt, seen, record=True):
    """Journal the block, and the verdict on it, as TRANSITIONS — once each, by whoever sees it.

    reconcile computes `blocked` fresh on every call and a watchdog may call it every few seconds,
    so emitting the state would give a viewer one identical line per poll. Only a CHANGE is an
    event. This makes a read verb write, which is worth naming: an observation of a campaign is
    not a mutation of it, and what reconcile still never does is change a claim, a branch or a
    tree.

    THE JOURNAL SAYS WHAT `waiting` CONCLUDED, not only what the harness did. The harness's
    `blocked` stays true while a refused Crawler carries on working, so a journal that recorded
    only the harness said "blocked" for ten minutes over a session that was visibly busy, and
    anything reading the journal (a UI, the waker) showed it stuck. So the work-since-block
    verdict is decided HERE, in the one pass every verb shares, and a release is appended as
    `crawler.unblocked` with the evidence in `why` and `released_by: "evidence"`. It names the
    refusal it released, so the next poll, which still sees the harness say blocked, knows this
    refusal is answered and does not re-announce it. A NEW refusal (the harness rewrites `at` and
    counts it) is a new `crawler.blocked`, whatever came before.

    `record=False` decides the same verdict and journals nothing. A transition it saw is not
    lost: the latest event is unchanged, so the next recording pass sees the same change and
    emits it.
    """
    emit = events.emit if record else (lambda *_a, **_k: None)
    ident = _refusal(seen)
    f["refusal"] = ident
    prev = events.latest(cfg, ("crawler.blocked", "crawler.unblocked"), "crawler", f["crawler"])
    prev = prev or {}
    if not f["blocked"]:
        if prev.get("kind") == "crawler.blocked":
            emit(cfg, "crawler.unblocked", {"crawler": f["crawler"], "leaf": f["leaf"],
                                                   "why": None, "since": None})
        return
    same = (prev.get("refusal") or {k: prev.get(k) for k in ident}) == ident
    if prev.get("kind") == "crawler.unblocked" and prev.get("released_by") == "evidence" and same:
        f["released"] = prev.get("why") or "released by evidence"
        return
    if prev.get("kind") != "crawler.blocked" or not same:
        emit(cfg, "crawler.blocked", dict(
            {"crawler": f["crawler"], "leaf": f["leaf"], "why": f["blocked_detail"] or None},
            **ident))
    worked, why = work_since_block(cfg, f["crawler"], f.get("branch"), f.get("worktree") or "",
                                   f.get("scratch"), session=entry.get("session"),
                                   pid=entry.get("pid"))
    f["work_why"] = why
    if worked:
        f["released"] = why
        emit(cfg, "crawler.unblocked", {"crawler": f["crawler"], "leaf": f["leaf"],
                                               "why": why, "released_by": "evidence",
                                               "refusal": ident, "since": None})


def _is_tracked(cfg, path):
    """True/False/None — does git carry this file? None means git could not be asked.

    Never a bare False on failure: "git does not track this" and "I could not find out" lead to
    opposite readings of whether the evidence survives a clone.
    """
    rc, out, _ = git(["ls-files", "--error-unmatch", path], cwd=cfg.root)
    if rc == 0:
        return True
    rc2, _, _ = git(["rev-parse", "--git-dir"], cwd=cfg.root)
    return False if rc2 == 0 else None


def reconcile(cfg, graph, base="HEAD", deep=True, record=True, live_status=True):
    """Answer the first question a resumed orchestrator has to ask.

    Returns a list of per-Crawler findings. Nothing here mutates anything: reconciliation
    reports, and `reap` acts.

    `deep=False` SKIPS the per-tree git work — dirty, merged, empty, harness, model,
    session_health, scratch listing — and is what `waiting` uses (#76). Those are questions
    about history and drift; `waiting` asks only whether anything is alive, parked or blocked,
    and it paid for the rest on every Crawler a campaign has ever had. On a real campaign that
    was 869 subprocesses and 20 seconds, against a consumer's hardcoded 15s probe timeout — and
    a timeout there is read as "the probe did not run", which stops the watchdog re-checking
    entirely. Six days mute, three Crawlers dead without committing inside that window.

    THE SKIPPED KEYS ARE ABSENT, NOT None. A caller that reads `merged` off a shallow finding
    gets a KeyError, which is loud and immediate; None would be indistinguishable from "not
    merged" and would quietly invert the answer. This file spends most of its comments on
    exactly that class of mistake, so the shallow mode must not introduce one.

    `record=False` is for the verbs that promise to write nothing: the block transitions
    `_journal_block` appends to the event journal are skipped (see there).

    `live_status=False` skips `git status` in a tree whose holder is alive, and leaves that
    finding's `uncommitted`, `provisioning`, `uncommitted_unknown` and `tree` ABSENT. For callers
    that read those only on trees nobody holds: `gc`'s reclaim, `reap`, `snapshot`.
    """
    data = load(cfg)
    # ONE ref read for the whole pass (#76). Three branch questions per Crawler, each its own
    # `rev-parse`, was 544 of the 869 subprocesses that made `waiting` take 20s and silently
    # disarm a consumer's watchdog. None means git could not be asked, and every callee falls
    # back to asking per-branch rather than treating "could not look" as "no branches".
    base = base_branch(cfg, base)
    known = existing_branches(cfg)
    findings = []
    _cwds = [None]          # one process listing per call, and only if a dead tree needs it
    _landed = {}            # landed_as's patch-ids, per (merge-base, base), for this pass
    _store = LandedStore(cfg)   # ...and the same ids on disk, across passes (#128)
    _store.base = base          # ...each base keeping what its own last pass used (#138)
    _latest = latest_by_leaf(data.get("crawlers", []))
    # ONE ANCESTRY WALK FOR THE WHOLE PASS (#134): `merged` is "is the branch an ancestor of
    # base" and `empty` is "is it an ancestor of its recorded base_sha", and asking each per
    # Crawler was over half the subprocesses of a warm pass. A pair the walk did not answer --
    # or every pair, when a call in it failed -- is asked the per-record way below, so a failed
    # batch marks nothing.
    _anc, _mbs, _shas, _cib = {}, {}, {}, {}
    if deep:
        _pairs = []
        for entry in data.get("crawlers", []):
            br = entry.get("branch") or ""
            if br and branch_exists(cfg, br, known):
                _pairs.append((br, base))
                if entry.get("base_sha"):
                    _pairs.append((br, entry["base_sha"]))
        _anc = ancestry(cfg, _pairs, _shas) or {}
        _store.seed(_shas)
        # ...and content_in_base for every branch the walk called unmerged, in one cat-file
        # (#134). A branch it leaves out is asked the per-record way below.
        _cib = content_in_base_batch(
            cfg, [br for br, b in _pairs if b == base and _anc.get((br, b)) is False],
            base, _shas, _store, _mbs)
    for entry in data.get("crawlers", []):
        wt = cfg.abspath(entry.get("worktree"))
        scratch = cfg.abspath(entry.get("scratch"))
        f = {
            "crawler": entry.get("crawler"),
            "leaf": entry.get("leaf"),
            "branch": entry.get("branch"),
            "worktree": entry.get("worktree"),
            "scratch": entry.get("scratch"),
            "session": entry.get("session"),
            "pid": entry.get("pid"),
            "state": entry.get("state"),
            "alive": live(entry),
            "branch_exists": branch_exists(cfg, entry.get("branch") or "", known),
            "worktree_exists": bool(wt and os.path.isdir(wt)),
            # The branch `carry` recorded this leaf's work as moved onto (#139), or None.
            "carried_into": entry.get("carried_into"),
        }
        if not deep:
            # SHALLOW STOPS HERE. Everything below asks git about a tree or a branch's history,
            # which is what made `waiting` cost a subprocess fan-out proportional to every
            # Crawler the campaign ever had. The keys are left ABSENT on purpose — see the
            # docstring — so reading one is a KeyError rather than a quiet wrong answer.
            f["scratch_files"] = []
            f = _shallow_tail(cfg, graph, entry, f, wt, record)
            f["dead_holder"] = _dead_holder(cfg, entry, f, _latest)
            findings.append(f)
            continue
        f["scratch_files"] = []
        f["uncommitted"] = []
        _br = entry.get("branch") or ""
        f["merged"] = _anc.get((_br, base)) if f["branch_exists"] else None
        if f["merged"] is None:
            f["merged"] = is_merged(cfg, _br, base, known)
        # SEPARATE FACT, NOT FOLDED INTO `merged`. "its commits are ancestors of base" and "base
        # already has its bytes" are different statements, and an operator deciding whether to
        # delete a tree deserves to be told which one is true. Deep mode only: this is two more
        # git calls per Crawler, and the shallow path exists because that fan-out once put
        # `waiting` past a consumer's probe timeout.
        f["content_in_base"] = (True if f["merged"] else
                                _cib[_br] if f["merged"] is False and _br in _cib else
                                content_in_base(cfg, _br, base, known, _mbs))
        # THE FOURTH GROUND, asked only when the cheaper two did not answer: a branch squash-merged
        # and then edited again on base. `_landed` keeps the `git log -p` to one per merge-base,
        # and `_store` to none at all while base has not moved since the last pass.
        f["landed_as"] = (None if f["merged"] or f["content_in_base"] is True else
                          landed_as(cfg, _br, base, known, _landed, _store, _mbs))
        f["empty"] = (_anc.get((_br, entry.get("base_sha")))
                      if f["branch_exists"] and entry.get("base_sha") else None)
        if f["empty"] is None:
            f["empty"] = is_empty(cfg, _br, entry.get("base_sha"), known)
        # What was DISPATCHED against what actually RAN. Imported here rather than at module
        # scope because dispatch imports campaign — the comparison lives with reconciliation,
        # which is where every other "recorded vs real" question in this file is answered.
        from . import dispatch as _dispatch
        f["model"] = _dispatch.model_finding(cfg, entry) if entry.get("session") else None
        # Beside `alive`, never instead of it: a PID that exists and a session that is working
        # are two different facts, and reporting only the first calls an errored Crawler
        # healthy. Observed doing exactly that.
        f["session_health"] = _dispatch.session_health(cfg, entry)
        if f["worktree_exists"] and not live_status and f["alive"]:
            # A LIVE TREE'S STATUS IS NOT READ when the caller says it reads none (#134): the
            # verdict ladder answers LIVE above every clause that reads it, and `gc`, `reap` and
            # `snapshot` read it only for trees nobody holds. The keys are ABSENT, as in the
            # shallow mode, so a reader that does reach for one fails loudly instead of reading
            # "clean". `reconcile` itself prints every tree's count and passes the default.
            del f["uncommitted"]
        elif f["worktree_exists"] and deep:
            # `dirty` returns None when git itself failed, and `or []` turned that into "no
            # uncommitted work" — a positive claim about somebody's tree derived from a read
            # that did not happen, and the one that decides whether a dead Crawler's tree is
            # garbage. Guarded by `worktree_exists` today, which makes it unlikely rather than
            # unreachable: a tree can exist and still be unreadable by git.
            found = worktree.dirty(wt)
            # SPAWN'S OWN WRITES ARE NOT WORK (#99): discounted only while they still match what
            # spawn wrote, so a Crawler's later edit to the same file counts again.
            work, prov = worktree.split_provisioning(cfg, wt, found or [],
                                                     entry.get("provisioned_files"))
            f["uncommitted"] = [] if found is None else work
            f["provisioning"] = [] if found is None else prov
            f["uncommitted_unknown"] = found is None
        f["orphans"] = []
        if f["worktree_exists"] and deep and not f["alive"]:
            if _cwds[0] is None:
                from .util import process_cwds
                _cwds[0] = process_cwds() or {}
            f["orphans"] = orphans_in(entry, wt, _cwds[0])
        # THE TREE IS EVIDENCE, AND UNKNOWN IS NOT CLEAN. Read once here because the verdict
        # ladder below asks it three times, and because "clean" is the only answer that licenses
        # the words "safe to clean up". A failed read must not collapse into it: `reap` already
        # refuses to print "no uncommitted work found" over a git that errored, and a verdict
        # derived from the same read owes the same restraint.
        if "uncommitted" in f:
            f["tree"] = ("unknown" if f.get("uncommitted_unknown")
                         else "dirty" if f["uncommitted"] else "clean")
        if scratch and os.path.isdir(scratch):
            f["scratch_files"] = [x for x in sorted(os.listdir(scratch)) if x != "README.txt"]
        f["questions"] = recorded_questions(scratch)

        if f["worktree_exists"]:
            from . import harness
            f["harness"], f["harness_detail"], f["harness_mis_certified"] = \
                harness.check_tree(cfg, wt)
        else:
            f["harness"], f["harness_detail"], f["harness_mis_certified"] = None, "", False

        f = _shallow_tail(cfg, graph, entry, f, wt, record)
        # A DEAD HOLDER, beside the verdict rather than in place of it: the ladder below already
        # says ABANDONED for this case and `reap` keys on that. What it did not say is WHY it
        # died, nor that `resume` is the remedy — and when the tree was also harness-drifted it
        # said "harmless", which is the line that let two first-turn deaths sit for hours.
        f["dead_holder"] = _dead_holder(cfg, entry, f, _latest)
        # WHAT THE CRAWLER IS DOING IS THE VERDICT; ITS HARNESS IS A SECOND FACT. The ladder
        # below answers the first question only, and `_with_harness_fact` states the second
        # beside it once it has answered. A harness rung that REPLACED the verdict hid a parked
        # Crawler behind "idle" drift, called an exited one "still working", and folded a
        # never-committed tree into the summary line that `reap` and the reader both skip.
        if f["blocked"] and f["parked"] and not f["park_lapsed"]:
            # A PARKED LEAF IS ACCOUNTED FOR, refused or not: that is what `park` is for, and
            # `waiting` lists this Crawler as parked. Ranked above BLOCKED so the two verbs say
            # the same thing about it; the refusal is still named, and whether anything is
            # still running to receive a message.
            f["verdict"] = "PARKED — %s; its Crawler %s and its process %s" % (
                (f.get("park_reason") or "").strip() or "no reason recorded",
                "stood down after %d refusals" % f["stood_down"] if f.get("stood_down")
                else "was refused at a turn-end",
                "is still running" if f["alive"] else "has exited")
        elif f["blocked"] and not f["alive"]:
            # Only a stand-down on an open leaf is blocked with no process: nothing is left to
            # read a message, so the remedy is to start it again or end the leaf.
            f["verdict"] = ("BLOCKED — stood down after %s refusals and its process has exited, "
                            "so a message reaches nobody; `showrunner resume %s` or close the leaf"
                            % (f.get("stood_down") or "repeated", f.get("leaf")))
        elif f["blocked"]:
            # Ranked ABOVE live, because it is live — and that is the whole problem. Nothing
            # else in this report can tell it apart from a Crawler mid-thought.
            f["verdict"] = ("BLOCKED — alive but refused at a turn-end and nothing here can "
                            "prompt it; send it a message or it stays inert")
        elif f["alive"]:
            # Parked and still running: LIVE leads, because it protects the tree, and the park
            # is named, because `waiting` lists this Crawler as parked and the two verbs must
            # agree on every one of them.
            f["verdict"] = "LIVE — do not disturb" + (
                "; its leaf is parked — %s" % ((f.get("park_reason") or "").strip()
                                               or "no reason recorded")
                if f["parked"] and not f["park_lapsed"] else "")
        elif f["parked"] and not f["park_lapsed"]:
            f["verdict"] = "PARKED — %s" % park_why(f.get("park_reason"))
        elif f["parked"]:
            # A watcher park whose watcher is gone no longer counts -- `waiting` drops it from
            # the parked list -- so this report must not call it parked either.
            f["verdict"] = "PARK LAPSED — %s" % f["park_lapsed"]
        elif f["empty"] and f["leaf_status"] not in ("closed", "refuted"):
            # Contained in base only because it never contributed anything.
            f["verdict"] = "ABANDONED — the branch never received a commit"
        elif f["empty"] and f["tree"] != "clean":
            # CLOSING A LEAF IS A CLAIM; THE BRANCH IS THE FACT (issue: reconcile-never-committed).
            #
            # The clause above deliberately excuses a closed leaf from the abandoned verdict, and
            # that exclusion used to hand it straight to `merged` — which answers True here for
            # the wrong reason. `is_merged` asks whether base contains every commit on the branch,
            # and a branch with NO commits satisfies that vacuously. So a Crawler that was refused
            # by its commit gate, closed its leaf anyway and exited with its work staged and
            # uncommitted was reported as "MERGED — safe to clean up" over the only copy of it.
            # Observed; the near-miss was caught by a human's standing rule about never deleting a
            # dirty worktree, not by this report. The uncommitted-changes line was printed, but
            # subordinate to a headline contradicting it, and a guard that depends on the reader
            # distrusting its own headline is not a guard.
            #
            # "No unique commits" and "merged" are different states with OPPOSITE remedies, and
            # this is the only one where the cheap action is irreversible — so it outranks
            # `merged`, and it never says safe. The leaf's status is what the Crawler asserted;
            # the branch is what actually happened, and the branch wins.
            #
            # The `in_progress` path above is untouched on purpose: that one is already correct
            # (it says "never received a commit", which is true), it is what `reap` keys on, and
            # a fix that made the common path noisier would be paid on every wave.
            f["verdict"] = (
                "NEVER COMMITTED — leaf %s, but the branch has no commits, so the %s in %s "
                "%s the only copy; commit from that tree or it is lost"
                % (f["leaf_status"],
                   "tree could NOT BE READ" if f["tree"] == "unknown"
                   else "%d uncommitted change(s)" % len(f["uncommitted"]),
                   f["worktree"],
                   "may be" if f["tree"] == "unknown" else "are"))
        elif f["empty"]:
            # THE AMBIGUOUS CORNER, decided rather than inherited: closed, nothing committed, and
            # the tree is clean. This is the shape of a legitimately REFUTED premise — a leaf that
            # correctly declined to build something produces no commit and leaves no tree — so it
            # is not an alarm and does not get one. But it is not `merged` either: nothing was
            # ever merged, and saying so is a false factual claim in the one report a reader uses
            # to decide what to delete. It says what is true of both halves instead — there is
            # nothing at risk, and there is nothing waiting to be integrated.
            f["verdict"] = ("NOTHING TO INTEGRATE — leaf %s and the branch never received a "
                            "commit; the tree is clean, so nothing is at risk here" % f["leaf_status"])
        elif f["merged"] and f["tree"] != "clean":
            # Merged is a fact about COMMITS, and "safe to clean up" is a claim about the whole
            # tree. They come apart exactly here: every commit on this branch really is in base,
            # and the worktree still holds changes that are not in anything. Deleting it on the
            # strength of the first fact destroys work the first fact says nothing about.
            f["verdict"] = (
                "MERGED, BUT THE TREE IS NOT CLEAN — its commits are in the base and %s; "
                "resolve that before deleting anything"
                % ("%s could NOT BE READ, so whether more is there is UNKNOWN" % f["worktree"]
                   if f["tree"] == "unknown"
                   else "%d uncommitted change(s) in %s are in nothing"
                        % (len(f["uncommitted"]), f["worktree"])))
        elif f["merged"]:
            f["verdict"] = "MERGED — safe to clean up"
        elif f["leaf_status"] in ("closed", "refuted") and f["branch_exists"]:
            f["verdict"] = "DONE BUT NOT INTEGRATED — awaiting `showrunner integrate`"
        elif not f["branch_exists"] and not f["worktree_exists"]:
            f["verdict"] = "GONE — nothing on disk"
        elif f["leaf_status"] in ("closed", "refuted"):
            # DONE IS NOT ABANDONED. The clause below says "the work is not integrated", which
            # is simply false once the leaf closed — the close gate demanded a real artifact to
            # get here, and a refuted premise is a successful outcome. Observed: a Crawler that
            # finished, closed its leaf and was cleanly retired came back labelled ABANDONED,
            # and `reap` then set its state to match. Under fan-out every completed Crawler
            # would report that way, which trains a reader to skim past abandonment notices —
            # the one report that must never become routine.
            f["verdict"] = "RETIRED — leaf %s and the Crawler is no longer running" % f["leaf_status"]
        else:
            f["verdict"] = "ABANDONED — owner is not alive and the work is not integrated"
        _with_harness_fact(f)
        findings.append(f)
    # SAVED UNDER `record=False` TOO. That flag keeps the campaign record unwritten; this file
    # is derived local state under scratch, not a record, and `snapshot` -- a `record=False`
    # verb -- is the poller it exists for. A save that fails is silent and changes no answer.
    _store.save()
    return findings



def finish(cfg, leaf_id, why="leaf closed", outcome=None, reason=None):
    """Mark every Crawler on this leaf finished, and close its room. Called when a leaf closes.

    The SAFE half of spin-down, and it runs immediately because nothing here can damage work:
    the room is a convenience and the leaf is already closed. The process is deliberately NOT
    touched — a Crawler closes its own leaf from inside its own session, so at this instant it
    is mid-call, and killing it would truncate the very work it just certified. `reap` handles
    a process that is still alive well after this, which is a different and later question.
    """
    from . import dispatch as _dispatch
    done = []
    for entry in load(cfg).get("crawlers", []):
        if entry.get("leaf") != leaf_id or entry.get("state") in ("finished", "retired"):
            continue
        # BEFORE THE ROOM CLOSES: the closure itself wakes nobody, so this is how the
        # orchestrator learns the leaf finished at all.
        told, told_detail = ((_dispatch.announce_finished(cfg, entry, outcome, reason))
                             if outcome else (False, "no outcome to announce"))
        state, detail = _dispatch.close_channel(cfg, entry)
        # ONLY AN OBSERVED CLOSURE IS RECORDED. UNKNOWN leaves channel_closed False so the room
        # is retried, rather than writing down a closure nobody watched happen — a rate-limited
        # close that records success leaves a room open with the record saying otherwise, and
        # nothing ever looks again.
        set_state(cfg, entry["crawler"], "finished", finished_at=now(), finished_why=why,
                  channel_closed=(state == _dispatch.CLOSE_DONE), announced=told)
        done.append({"crawler": entry["crawler"], "channel": detail,
                     "announced": told, "announce_detail": told_detail,
                     "channel_closed": state == _dispatch.CLOSE_DONE,
                     "channel_state": state})
    return done


# -------------------------------------------------------------------- reap
def _terminate(pid):
    """SIGTERM `pid` and watch briefly for the exit: (stopped, error). THE one signal site.

    Never SIGKILL: a process that ignores a term is a finding, not something to escalate against
    silently. Two callers, each of which has PROVED the pid is the one it means before reaching
    here: a lingering Crawler (`dispatch.lingering` refuses across a boot and checks the recorded
    start time), and an orphan in a dead Crawler's tree (#101) — observed alive in THIS boot's
    process table moments earlier, reparented to init, and started after that Crawler's dispatch.
    """
    import signal as _sig
    try:
        os.kill(pid, _sig.SIGTERM)
    except OSError as exc:
        return False, str(exc)
    for _ in range(20):
        if not pid_alive(pid):
            return True, None
        time.sleep(0.1)
    return not pid_alive(pid), None


def recorded_questions(scratch):
    """The questions a Crawler wrote down because it had no room to ask them. [] when none.

    The brief tells a Crawler with no room to put each question it would have posted in
    QUESTIONS.md, decide it, and keep working. Without a reader that file is a channel nobody
    hears, so `reconcile` quotes it.
    """
    if not scratch:
        return []
    try:
        with open(os.path.join(scratch, "QUESTIONS.md"), errors="ignore") as fh:
            return [line.rstrip() for line in fh if line.strip()]
    except OSError:
        return []


def reap(cfg, graph, base="HEAD", apply=False):
    """Reclaim claims and locks whose owners are dead. Loud, and never destructive.

    `apply=False` reports what it would do — the default, because reclaiming is a
    statement about somebody else's work.
    """
    actions, warnings = [], []

    # 1. Graph claims with no live owner.
    try:
        stale = graph.stale_claims()
    except Exception as exc:
        stale = []
        warnings.append(str(exc))
    for leaf, why in stale:
        actions.append({
            "kind": "claim",
            "leaf": leaf["id"],
            "actor": leaf.get("actor"),
            "why": why,
            "action": "release back to ready",
        })
        if apply:
            graph.release(leaf["id"], "reaped: %s" % why)

    # 1b. Claims whose owner is ALIVE and has stopped producing (#69). SURFACED, NEVER
    #     RELEASED -- the one verdict here that reap deliberately walks past, even with
    #     --apply. A stalled Crawler still owns its process, and that process still holds the
    #     only copy of whatever it has not committed: in the filing incident the worktree held
    #     four uncommitted files and an already-green 6473-test suite, and releasing the claim
    #     would have destroyed both. The correct recovery is to unstick the agent and leave the
    #     claim where it is, which is what this line tells the reader to do.
    #
    #     Note this is the OPPOSITE failure to the one above. A stale claim is reported because
    #     its owner cannot be running; a stalled claim is reported because its owner IS running
    #     and that is exactly what makes it invisible. Neither check can see the other's case.
    try:
        stalled = graph.stalled_claims()
    except Exception as exc:                                            # noqa: BLE001
        stalled = []
        warnings.append(str(exc))
    for leaf, why in stalled:
        actions.append({
            "kind": "stalled",
            "leaf": leaf["id"],
            "actor": leaf.get("actor"),
            "why": why,
            "action": "SURFACED, not released — and --apply will not touch it either. Its "
                      "process is alive and may hold uncommitted work, so prompt %s to see "
                      "whether it is wedged; reclaim only after its tree is safe."
                      % (leaf.get("actor") or "its owner"),
        })

    # 2. Locks whose holder is dead. The lock already reclaims lazily on the next
    #    acquire; reaping makes the abandonment *visible* instead of silently absorbed.
    # CONFIGURED RESOURCES **AND** WORKTREE LEASES. This iterated `ls.names()`, which is the
    # configured resources only — and a lease is named `worktree:<tree>`, which is not one and
    # never will be. So the reaper, whose stated job two lines up is to make abandonment
    # VISIBLE rather than silently absorbed, could not see the locks a dead Crawler is most
    # likely to leave behind: it holds a lease for its whole life. A lease outliving its session
    # self-heals on the next `worktree enter` (it goes STALE and is reclaimed), which is exactly
    # the "silently absorbed" this loop exists to end, one lock namespace over.
    ls = locks.LockSet(cfg)
    # EVERY SLOT, AND THE MACHINE ROOT TOO: a pool's slots 2..N and this repo's machine-scoped
    # slots (`suite`) are left behind by a dead Crawler exactly as a single lock is.
    for lock in ls.every_lock():
        name = lock.name
        state, holder = lock.state()
        if state == locks.STALE:
            actions.append({
                "kind": "lock",
                "resource": name,
                "why": "holder pid %s (%s) is not alive" % (holder.get("pid"), holder.get("who")),
                "action": "release",
            })
            if apply:
                # ONLY WHILE IT IS STILL THE DEAD HOLDER READ ABOVE. An acquirer may reclaim and
                # take the lock between that read and this line; a forced release would remove
                # the live holder's lock. A lost race is said as such, with no event.
                # ONE LOCK THAT WILL NOT DELETE does not stop the reap either: it is reported as
                # not released, with no event, and the actions after it still run.
                try:
                    verdict, taker = lock.remove_if_stale(holder)
                except locks.Unwritable as exc:
                    actions[-1]["action"] = "NOT released — %s" % exc
                    continue
                if verdict != "removed":
                    actions[-1]["action"] = lock.left_alone(verdict, taker)
                    continue
                # RECLAIM IS NOT RELEASE. A holder letting go and a reaper taking a resource
                # off a dead one are different facts, and only the second says something went
                # wrong. Collapsing them into one event would hand a viewer a lock that looks
                # tidily handed back by an agent that never came home.
                events.emit(cfg, "lock.reclaimed", {"resource": name,
                                                    "dead_pid": holder.get("pid"),
                                                    "was_held_by": holder.get("who")})
        elif state == locks.UNREADABLE:
            # Surfaced and never released, even with --apply. This is the one lock state
            # nobody can adjudicate from here: an unreadable pid may belong to a process
            # still holding the resource, and `--apply` meaning "reclaim whatever looks
            # broken" is how a mutex becomes a suggestion.
            actions.append({
                "kind": "lock",
                "resource": name,
                "why": "holder pid is UNREADABLE (%r) — cannot be proved dead"
                       % ((holder.get("pid") or "")[:40]),
                "action": "SURFACED, not released — check whether %s is still running, then "
                          "`showrunner lock release %s --force`"
                          % (holder.get("who") or "the holder", name),
            })

    # 2b. Processes that outlived their work. A Crawler whose leaf is FINISHED has, by
    #     definition, nothing left to lose — but the instant of closing is the instant it is
    #     busiest, so only a process still alive well after the grace window counts. Sent
    #     SIGTERM, never SIGKILL: a Crawler that ignores a term is a finding, not something
    #     to escalate against silently. Left stacking, these are what fills a machine under
    #     repeated fan-out.
    from . import dispatch as _dispatch
    for entry in load(cfg).get("crawlers", []):
        ling = _dispatch.lingering(entry)
        if not ling:
            continue
        actions.append({
            "kind": "process",
            "crawler": entry.get("crawler"),
            "leaf": entry.get("leaf"),
            "why": "finished %ds ago and pid %s is still alive"
                   % (ling["seconds_since_finished"], ling["pid"]),
            "action": "SIGTERM" if apply else "would SIGTERM",
        })
        if apply:
            stopped, err = _terminate(ling["pid"])
            if err:
                warnings.append("could not terminate pid %s: %s" % (ling["pid"], err))
                continue
            # PROVE IT ACTED. `os.kill` returning without error means the SIGNAL WAS
            # DELIVERED, not that the process stopped — two different facts, and recording
            # "retired" off the first is the effector reporting a result it never observed.
            # A process is free to ignore SIGTERM, and this module's own comment says one
            # that does is a FINDING rather than something to escalate against. So: watch
            # for the exit, briefly, and say which of the two actually happened — `_terminate`
            # does the watching.
            if not stopped:
                # State stays `finished`, so `lingering` reports it again next run rather
                # than a record that claims a retirement nobody witnessed.
                set_state(cfg, entry["crawler"], "finished",
                          terminate_sent_at=now())
                warnings.append(
                    "pid %s was sent SIGTERM and is still alive — it is ignoring the signal. "
                    "NOT escalating to SIGKILL: a Crawler that declines to stop is something "
                    "to look at, not something to kill quietly." % ling["pid"])
            else:
                set_state(cfg, entry["crawler"], "retired", retired_at=now())

    # 2b'. Processes a DEAD Crawler started, still running in its tree (#101). SIGTERM only the
    #      ones PROVEN to be its own — reparented to init and started after it was dispatched;
    #      a process merely sitting in the tree (a human's shell, an editor) is reported and
    #      never signalled, because "in the tree" is not "the Crawler's".
    orphans, looked = orphan_processes(cfg)
    if not looked:
        warnings.append("the process table could not be listed, so processes left running in "
                        "dead Crawlers' trees were NOT checked — not the same as none")
    # ONE LINE PER DETACHED TREE (#108). A `flutter run` and its dart children are one thing to
    # stop, and listing each child as its own unprovable process buried the root that mattered.
    in_tree = {o["pid"] for o in orphans}
    kids = {}
    for o in orphans:
        if o["ppid"] in in_tree:
            kids.setdefault(o["ppid"], []).append(o["pid"])
    for o in orphans:
        if not o["proven"]:
            if o["ppid"] in in_tree:
                continue                    # folded into its parent's line
            tree_pids = [o["pid"]] + sorted(kids.get(o["pid"], []))
            # SAY WHICH TEST FAILED, and how to stop it. "Cannot be proved" alone left a device
            # run and a hung upload sitting for an hour: the operator was told what reap would
            # not do and not what they could.
            failed = ("its parent %s is not init — something still owns it" % o["ppid"]
                      if o["ppid"] != 1 else
                      "it started before this Crawler was last dispatched — another session, "
                      "or the lead, may have started it")
            actions.append({
                "kind": "orphan", "crawler": o["crawler"], "leaf": o["leaf"],
                "why": "pid %s is running in %s (%s)%s, but cannot be proved this Crawler's: %s"
                       % (o["pid"], o["worktree"], o["command"][:60],
                          " with %d child process(es)" % (len(tree_pids) - 1)
                          if len(tree_pids) > 1 else "", failed),
                "action": "SURFACED, not signalled — if it is a leftover, stop it: kill %s"
                          % " ".join(str(p) for p in tree_pids)})
            continue
        actions.append({
            "kind": "orphan", "crawler": o["crawler"], "leaf": o["leaf"],
            "why": "pid %s (%s) outlived its Crawler in %s for %ss"
                   % (o["pid"], o["command"][:60], o["worktree"], o["age"]),
            "action": "SIGTERM" if apply else "would SIGTERM"})
        if apply:
            stopped, err = _terminate(o["pid"])
            if err:
                warnings.append("could not terminate pid %s: %s" % (o["pid"], err))
                continue
            if not stopped:
                warnings.append("pid %s was sent SIGTERM and is still alive — NOT escalating to "
                                "SIGKILL" % o["pid"])

    # 2c. Rooms belonging to Crawlers that are done. A channel per Crawler is right while it
    #     works and a leak once it stops; closing on `close` covers the normal path, and this
    #     covers the Crawler that died without ever closing its leaf.
    for entry in load(cfg).get("crawlers", []):
        if entry.get("channel_indeterminate") and not entry.get("channel_closed"):
            # NOT AUTO-RETRIED (#61). Code 4 means nobody can say what landed, and `open` is two
            # writes — a throttle between them leaves a room half-created, so blindly closing
            # again is how a topic and briefing get silently discarded. Reported every run so it
            # cannot be forgotten, and left for a human, which is the difference between this
            # and UNKNOWN.
            actions.append({
                "kind": "room",
                "crawler": entry.get("crawler"),
                "why": "a previous close came back INDETERMINATE — what landed is unknown",
                "action": "NEEDS A HUMAN: inspect %s before closing it again. Retrying blind "
                          "can discard a half-written room's topic and briefing."
                          % entry["channel"],
            })
            continue
        if entry.get("channel") and not entry.get("channel_closed") and not live(entry):
            # THE ACTION LINE IS WRITTEN AFTER THE ATTEMPT, not before it. It used to say
            # "close <room>" unconditionally, printed BELOW the warning about the failure — so
            # the confident-sounding line was the second one a reader saw, and a close that did
            # not happen printed a line that reads exactly like one that did.
            act = {
                "kind": "room",
                "crawler": entry.get("crawler"),
                "why": "owner not alive and its room is still open",
                "action": "would close %s" % entry["channel"],
            }
            actions.append(act)
            if apply:
                state, detail = _dispatch.close_channel(cfg, entry)
                set_state(cfg, entry["crawler"], entry.get("state") or "abandoned",
                          channel_closed=(state == _dispatch.CLOSE_DONE),
                          channel_indeterminate=(state == _dispatch.CLOSE_INDETERMINATE))
                if state != _dispatch.CLOSE_DONE:
                    # UNKNOWN and FAILED both warn, and the detail says which. They differ in
                    # what a reader should DO — retry versus investigate — so they must not
                    # arrive as the same sentence.
                    warnings.append({
                        _dispatch.CLOSE_UNKNOWN: "could not tell: ",
                        _dispatch.CLOSE_INDETERMINATE: "INDETERMINATE, not retried: ",
                    }.get(state, "") + detail)
                act["action"] = {
                    _dispatch.CLOSE_DONE: "closed %s" % entry["channel"],
                    _dispatch.CLOSE_UNKNOWN: "COULD NOT TELL whether %s closed — it is still "
                                             "recorded as open, and the next reap tries again"
                                             % entry["channel"],
                    _dispatch.CLOSE_INDETERMINATE:
                        "INDETERMINATE for %s — not retried automatically, because what landed "
                        "is unknown and a blind retry can discard a half-written room"
                        % entry["channel"],
                }.get(state, "FAILED to close %s — see the warning above" % entry["channel"])

    # 3. Worktrees and scratch dirs of dead Crawlers. Reported, never deleted: they may
    #    hold the only copy of real work.
    for f in reconcile(cfg, graph, base, live_status=False):
        # NEVER COMMITTED BELONGS IN THIS BLOCK, whatever the leaf says. The filter used to key
        # on ABANDONED alone, which reads as "whose owner is gone" — but the property this block
        # is about is "this tree may hold the only copy of real work", and a leaf closed over an
        # uncommitted tree has exactly that property while claiming the opposite. Before the
        # verdict existed such a Crawler reported MERGED and was skipped here too, so the tree
        # holding the work appeared in no line `reap` printed.
        never = f["verdict"].startswith("NEVER COMMITTED")
        if f["verdict"].startswith("ABANDONED") or never:
            detail = []
            if f.get("uncommitted_unknown"):
                # READ BACK WHERE IT MATTERS, not written and forgotten: this line is the one
                # that tells a human whether a tree about to be cleaned up holds the only copy
                # of real work, and "(no uncommitted work found)" over a failed git read is the
                # confident-and-wrong version of that sentence.
                detail.append("COULD NOT READ %s — git failed, so whether it holds uncommitted "
                              "work is UNKNOWN, not none" % f["worktree"])
            elif f["uncommitted"]:
                detail.append("%d uncommitted change(s) in %s" % (len(f["uncommitted"]), f["worktree"]))
            if f["scratch_files"]:
                detail.append("%d file(s) in scratch %s" % (len(f["scratch_files"]), f["scratch"]))
            actions.append({
                "kind": "crawler",
                "crawler": f["crawler"],
                "leaf": f["leaf"],
                "why": ("leaf %s, but the branch never received a commit" % f["leaf_status"])
                       if never else "owner not alive, work not integrated",
                "action": "SURFACED, not deleted" + (": " + "; ".join(detail) if detail else
                                                     " (no uncommitted work found)"),
            })
            if apply:
                # NOT relabelled `abandoned` when the leaf closed: the Crawler did stop, and
                # overwriting its own recorded state with a word that contradicts its leaf is how
                # the next reader loses the one fact that matters here — that a close was claimed
                # over work that never landed.
                if not never:
                    set_state(cfg, f["crawler"], "abandoned", reaped_ts=now())
    return actions, warnings


def _children_since(pid, since):
    """Processes `pid` started AFTER `since`: (list of "name (pid)", readable).

    Only children started after the block count. A session keeps long-lived children from the
    start — MCP servers, a language server — and counting those would make every Crawler look
    busy forever; a test run or build started after the refusal is new, and is the work.
    """
    from .util import process_started
    if not pid:
        return [], False
    kids = _child_pids(pid)
    if kids is None:
        return [], False
    found = []
    for line in kids:
        started = process_started(int(line))
        if started is not None and started > since:
            rc2, name, _ = run(["ps", "-o", "comm=", "-p", line])
            if rc2 != 0 or not (name or "").strip():
                name = _kernel_name(line)
            found.append("%s (pid %s)" % (os.path.basename((name or "?").strip()) or "?", line))
    return found, True


def _child_pids(pid):
    """The children of `pid` as digit strings, or None when they cannot be read.

    `pgrep -P` first: exit 0 is its list, exit 1 is "no children". Any other exit means it could
    not look — Codex's macOS sandbox gives 3, "Cannot get process list" — and then the kernel's
    own list answers (`util.child_pids`), which is None where it cannot either."""
    from .util import child_pids
    rc, out, _ = run(["pgrep", "-P", str(pid)])
    if rc == 0:
        return [x for x in (out or "").split() if x.isdigit()]
    if rc == 1:
        return []
    kids = child_pids(pid)
    return None if kids is None else [str(k) for k in kids]


def _kernel_name(pid):
    """A process's program name where `ps` cannot say: argv0 as `ps -o comm=` prints it, else
    the kernel's short name, else None."""
    from .util import READ, _procargs, proc_info
    argv = _procargs(pid)
    if argv:
        return argv[0]
    state, row = proc_info(pid)
    return row[1] if state == READ else None


def _parent_of(pid):
    """The parent pid of `pid` as a digit string, or "" when it cannot be read: `ps`, then the
    kernel."""
    from .util import READ, proc_info
    rc, out, _ = run(["ps", "-o", "ppid=", "-p", str(pid)])
    out = (out or "").strip()
    if rc == 0 and out.isdigit():
        return out
    state, row = proc_info(pid)
    return str(row[0]) if state == READ else ""


def _command_of(pid):
    """The command line of `pid` as `ps -o command=` prints it, or "" when it cannot be read:
    `ps`, then the kernel's argv in the same escaping (`util._argv_text`), so a match on the text
    finds the same thing either way."""
    from .util import _argv_text, _procargs
    rc, out, _ = run(["ps", "-o", "command=", "-p", str(pid)])
    if rc == 0 and (out or "").strip():
        return out
    return _argv_text(_procargs(pid)) or ""


# Claude Code's Bash tool runs every command as `<shell> -c 'source <snapshot> ... && eval
# '<command>' ...'`, backgrounded or not, as a direct child of the session.
_BASH_TOOL_EVAL = re.compile(r"\beval '((?:[^']|'\\'')*)'")


def jobs_before(pid, until):
    """The session's OWN jobs still running at a refusal: list of (command, pid). Never raises.

    `_children_since` inverted: there, a child started after the block is evidence the session
    is working; here, at the refusal itself, a child started before it is the job the session
    ended its turn to wait on. Twice in one day a Crawler sent its mutant sweep to the
    background, ended its turn "until the monitor tells me", and was refused four times before
    the gate stood down — the wake it was waiting for is a background-task notification, the
    delivery path anthropics/claude-code#109944 shows dropping.

    ONLY Bash-tool shells count, recognised by the `eval '...'` wrapper: an MCP server or a
    language server is a long-lived child too and is not the Crawler's job, and neither is this
    hook or a sibling turn-end hook running beside it. What this misses: a job started some
    other way, and every job if the harness changes its wrapper — both return [], which leaves
    the refusal as it was.

    [] ALSO MEANS "COULD NOT READ": neither `pgrep` nor the kernel listed the children. The one
    caller, `cmd_stop_gate`, uses the list only for the refusal's wording, so that costs the
    hint and leaves today's refusal. Where `ps` and `pgrep` are refused (Codex's macOS sandbox),
    the children, this hook's own ancestry and each command line are read from the kernel.
    """
    from .util import process_started
    if not pid:
        return []
    kids = _child_pids(pid)
    if not kids:
        return []
    mine, cur = set(), os.getpid()
    for _ in range(64):                      # our own ancestry is the hook, never a job
        mine.add(str(cur))
        ppid = _parent_of(cur)
        if not ppid.isdigit() or ppid in ("0", "1", str(pid)):
            break
        cur = int(ppid)
    found = []
    for line in kids:
        if line in mine:
            continue
        started = process_started(int(line))
        if started is None or started > until:
            continue
        m = _BASH_TOOL_EVAL.search(_command_of(line))
        if m:
            command = " ".join(m.group(1).replace("'\\''", "'").split())
            found.append((command[:77] + "..." if len(command) > 80 else command, int(line)))
    return found


def work_since_block(cfg, crawler, branch, worktree, scratch=None, session=None, pid=None):
    """Has this Crawler worked SINCE showrunner recorded it blocked? (issue #54)

    `harness.stop_gate` says outright that `blocked` alone is a fact about the past: it reports
    that a turn-end was refused and when, and cannot report that nothing has happened since.
    The gate consumed `blocked` as a present-tense fact anyway. This supplies the corroborating
    signal that docstring names, from the one place a Crawler's activity is attributable -- its
    OWN worktree, which is the same jurisdiction argument the lease already rests on.

    The failure that produced this: the chat bus went down, a Crawler went inert because its
    only reporting channel was gone, and the gate then refused the ORCHESTRATOR's turn-end and
    offered two remedies -- message it (needs the dead bus) or reap it (releases the claim and
    surfaces a tree holding live uncommitted work). After an out-of-band wake it kept refusing
    while the Crawler was demonstrably working. A gate whose only remedies are "use the broken
    thing" or "destroy the work" is one a later orchestrator learns to route around.

    Returns (bool, why). ONLY EVER RELEASES. Every unknown -- no recorded block, an unreadable
    tree, a missing branch, a clock that disagrees -- returns False, which is today's behaviour
    exactly. This must never become the one place in showrunner where a failure to read
    something makes a gate stricter.
    """
    ev = events.latest(cfg, ("crawler.blocked",), "crawler", crawler)
    since = (ev or {}).get("ts")
    if not isinstance(since, int):
        return False, ""                    # never recorded blocked here: not our call to make
    # THE REFUSAL, NOT THE NOTICING. `ts` is when a reconcile first saw the block, which can
    # trail the refusal itself: a Crawler refused, then kept working, wrote its transcript and
    # started a test run in that gap — all "before the block" by `ts`, so it stayed listed as
    # inert. The harness's own time is used only when it is EARLIER, so this still only releases.
    refused = ev.get("since")
    if isinstance(refused, int) and refused < since:
        since = refused

    if branch:
        rc, out, _ = run(["git", "log", "-1", "--format=%ct", branch], cwd=cfg.root)
        if rc == 0 and (out or "").strip().isdigit() and int(out.strip()) > since:
            return True, "committed on %s after the block was recorded" % branch

    tree = worktree if os.path.isabs(worktree or "") else os.path.join(cfg.root, worktree or "")
    readable = []
    # THE SESSION ITSELF, asked first (#98). A Crawler running a long test suite, a build or an
    # analysis changes no tracked file for many minutes, and the tree-based evidence below read
    # that as inert — pointing the lead at a reap that would have discarded an hour of work. A
    # transcript written after the block means the session did not stop.
    #
    # THE SESSION'S OWN ENTRIES, NOT THE FILE'S MTIME. The host writes the refusal's own feedback
    # into the transcript within a second of it, so "the file moved" released every refused
    # Crawler, the inert ones included. `acted_after_refusal` counts only a reply, a tool call or
    # a tool result after the refusal's feedback frame, and names what it excludes.
    transcript_quiet = False
    if session and os.path.isdir(tree):
        from .util import acted_after_refusal, transcript_activity
        act = transcript_activity(tree, session)
        if act.get("mtime") is not None:
            acted = False if act["mtime"] <= since else acted_after_refusal(act["path"], since)
            if acted is not None:
                readable.append("transcript")
                transcript_quiet = not acted
            if acted:
                return True, ("its session transcript shows it acting (a reply, a tool call or a "
                              "tool result) after the refusal — it kept working past the refused "
                              "turn-end")
    kids, kids_readable = _children_since(pid, since)
    if kids_readable:
        readable.append("processes")
    if kids:
        return True, ("it started %s after the block was recorded — a test run or a build "
                      "changes no tracked file while it runs" % ", ".join(kids[:3]))
    if not os.path.isdir(tree):
        return False, _undetermined(readable)
    # TRACKED files only. An untracked build artefact, a log the harness writes, or an editor
    # swapfile would all report "work" without anybody having done any -- and this signal
    # releases a gate, so a false positive here is the expensive direction.
    rc, out, _ = run(["git", "ls-files", "-z"], cwd=tree)
    if rc != 0:
        return False, _undetermined(readable)
    newest = 0
    for rel in (out or "").split("\0"):
        if not rel:
            continue
        try:
            newest = max(newest, int(os.path.getmtime(os.path.join(tree, rel))))
        except OSError:
            continue                        # a file that vanished mid-scan is not evidence
    if newest > since:
        return True, "a tracked file in its worktree changed after the block was recorded"

    # AND ITS SCRATCH DIR, which for some Crawlers is the ONLY place the work lands. Reported by
    # a consumer running a play-test leaf: briefed explicitly not to touch lib/, test/ or
    # server/, its whole deliverable a findings document, a transcript and ten screenshots under
    # its own scratch dir. It produced all of that and the gate fired TWICE saying "ALIVE AND
    # DOING NOTHING" — accurately about the tree, and wrongly about the Crawler.
    #
    # THE COST IS NOT THE FALSE ALARM. The gate's advice ladder points at PARK and REAP for this
    # shape, and `reap` "surfaces the tree" — but for a leaf whose only output is untracked
    # scratch, the tree is not where the work is. An orchestrator that trusted the gate would
    # have released a claim on a Crawler mid-report. The reporter checked the process and the
    # scratch mtimes by hand instead, which is the check this now does for them.
    #
    # NO NEW CONVENTION: the scratch dir is already per-leaf and is already where this tool puts
    # a Crawler's artifacts. UNTRACKED IS THE POINT here, which is why this walks the directory
    # rather than asking git — the opposite of the tree check above, and for the opposite reason:
    # there, an untracked file is harness noise that must not release a gate; here, untracked
    # files are the deliverable.
    #
    # A SCRATCH WRITE IS NOT ATTRIBUTED TO ITS WRITER, so it is only evidence when the session's
    # own transcript cannot be read. A session that writes a report writes its transcript with
    # every tool call, so a report-writing Crawler is already released above. A readable
    # transcript that has NOT moved since the block therefore means the scratch writes came from
    # something else, and the only candidate left is a job started before the refusal (an e2e
    # run sent to the background seconds before the turn ended, appending its log for minutes).
    # Children started after the block were already counted above. What this gives up: where the
    # transcript cannot be read, a pre-block job writing scratch still releases, as before.
    scratch_dir = scratch if os.path.isabs(scratch or "") else (
        os.path.join(cfg.root, scratch) if scratch else "")
    if scratch_dir and os.path.isdir(scratch_dir):
        for dirpath, _dirs, files in os.walk(scratch_dir):
            for name in files:
                try:
                    if int(os.path.getmtime(os.path.join(dirpath, name))) > since:
                        if transcript_quiet:
                            return False, ("its scratch dir was written after the block, but "
                                           "its session transcript has not moved since, so the "
                                           "writer is a job it started BEFORE the refusal — "
                                           "not the session working")
                        return True, ("wrote to its scratch dir after the block was recorded — "
                                      "for a leaf whose deliverable is a report rather than "
                                      "code, that is where the work is")
                except OSError:
                    continue        # vanished mid-scan; not evidence either way
    return False, ""


def _undetermined(readable):
    """The `why` when NONE of the evidence could be read: "could not determine", never "nothing"."""
    if readable:
        return ""
    return ("COULD NOT DETERMINE whether it has worked since the block — its transcript, its "
            "processes and its tree could not be read, which is not the same as doing nothing")


def watcher_alive(watch, claim_pid=None):
    """(counts, why) for the watcher a lead recorded when it parked its own leaf (#114).

    A LEAD WAITING ON AN EXTERNAL EVENT has no Crawler, so nothing in the crawler records says
    it is waiting. What can say so is the process it waits ON — a `git ls-remote` loop, a CI
    poller — recorded at park time with its start time, so the answer stays a fact the record
    holds rather than a declaration the lead makes.

    THE POSTURE IS THE INVERSE OF `util.host_gone`. That one answers "proved gone" and treats
    unreadable as alive, because a waker that cannot tell must keep working. Here a wrong "alive"
    silences the watchdog, so only a pid that answers AND started when the record says counts;
    a start time that cannot be read is not counted, and says so.

    The lead's own claim pid is refused: the session asking is always alive while it asks, so
    it would make every parked lead claim "waiting" for as long as the lead exists.
    """
    from .util import PROCESS_START_SLACK, process_started
    if not watch or not watch.get("pid"):
        return False, ("parked with no watcher recorded, so nothing the record holds says it is "
                       "waiting — re-park it with --watcher-pid <the process that will wake you>")
    pid = int(watch["pid"])
    if claim_pid and pid == int(claim_pid):
        return False, ("its watcher pid %d is the leaf's own claim pid, which is alive for as "
                       "long as the session is and so proves nothing" % pid)
    if not pid_alive(pid):
        return False, "its watcher pid %d is not running" % pid
    started, recorded = process_started(pid), watch.get("started")
    if started is None or recorded is None:
        return False, ("its watcher pid %d answers, but its start time could not be read, so it "
                       "cannot be told apart from a recycled pid" % pid)
    if abs(started - float(recorded)) > PROCESS_START_SLACK:
        return False, ("its watcher pid %d is now held by a different process (started %s, the "
                       "record says %s) — the watcher is gone and the pid was recycled"
                       % (pid, int(started), int(float(recorded))))
    return True, "watcher pid %d is alive and is the process recorded at park time" % pid


def park_watch(leaf):
    """The watcher a parked leaf recorded, or None — a row with no column, or a mangled one,
    reads as "no watcher", which is what it was before the column existed."""
    try:
        watch = json.loads((leaf or {}).get("park_watch") or "null")
    except (TypeError, ValueError):
        return None
    return watch if isinstance(watch, dict) and watch.get("pid") else None


def crawler_watch_lapsed(leaf):
    """The reason a Crawler's watcher park no longer counts, or "" while it does (#121).

    A CRAWLER WAITING ON ITS OWN BACKGROUND WAITER has stopped on purpose, and every signal
    `work_since_block` reads is quiet: the waiter started before the turn-end, so it is not a
    child "started after the block". Recording the waiter's pid at park time makes the wait a
    fact the record holds, judged exactly as a lead's watcher is (#114).

    "" for a Crawler park with NO watcher: that one keeps its meaning — a usage-limit pause that
    counts as parked unconditionally — and only a park that NAMED a process is held to it.
    """
    watch = park_watch(leaf)
    if not watch:
        return ""
    counts, why = watcher_alive(watch, (leaf or {}).get("claim_pid"))
    return "" if counts else ("parked on its own waiter, but %s — it is waiting on nothing; "
                              "unpark it and carry on, or re-park on a live waiter" % why)


def crawler_leaf_ids(cfg):
    """The leaf ids some Crawler record names. A record that cannot be read names none, so every
    park reads as one that counts: the answer from before a lapse could be told at all."""
    try:
        return {c.get("leaf") for c in load(cfg).get("crawlers") or []}
    except Exception:                                           # noqa: BLE001
        return set()


def park_lapsed(leaf, crawler_leaves):
    """Why a parked leaf's park no longer counts, or "" while it does or there is none.

    ONE RULE FOR EVERY SURFACE THAT PRINTS A PARK. A Crawler's watcher park lapses when its
    watcher dies (`crawler_watch_lapsed`); a lead's own park, which no Crawler record names, is
    judged by `waiting` against its watcher and deadline, a different question, and is never
    called lapsed here. `crawler_leaves` is `crawler_leaf_ids(cfg)`, read once by the caller.
    """
    leaf = leaf or {}
    if not leaf.get("parked") or leaf.get("id") not in crawler_leaves:
        return ""
    return crawler_watch_lapsed(leaf)


# THE FORMS game_loop's `authorize --expires` TAKES, plus epoch seconds, because drops' deadline
# file holds an epoch. A bare number below EPOCH_FLOOR is refused for the reason authorize refuses
# one: "2" read as minutes lapses during the call, read as days it silences a week, and nothing
# downstream can tell which was meant. An epoch is unambiguous because no duration is that large.
_UNTIL_DUR = re.compile(r"^\s*(\d+)\s*([mhdw])\s*$", re.I)
_UNTIL_DATE = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})\s*$")
_UNTIL_FULL = re.compile(r"^\s*(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)\s*$")
_UNTIL_EPOCH = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")
_UNTIL_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
EPOCH_FLOOR = 1000000000        # 2001-09-09: anything smaller is a bare number, not an instant


def parse_until(spec, max_sec, at=None):
    """A `park --until` value as epoch seconds. Raises ValueError, with the remedy, on anything
    it will not record: nonsense, a bare small number, a deadline already past, or one further
    out than `max_sec`.

    THE DEADLINE IS SELF-DECLARED, unlike a watcher, which is why it is bounded: an unbounded one
    is a way to silence the watchdog for as long as the lead likes. A date with no time means
    the end of that day, as it does for authorize.
    """
    import datetime
    at = time.time() if at is None else at
    raw = str(spec).strip()
    m = _UNTIL_DUR.match(raw)
    if m:
        until = at + int(m.group(1)) * _UNTIL_SECONDS[m.group(2).lower()]
    elif _UNTIL_DATE.match(raw) or _UNTIL_FULL.match(raw):
        d = _UNTIL_DATE.match(raw)
        text = (d.group(1) + "T23:59:59") if d else raw.replace(" ", "T")
        try:
            until = datetime.datetime.fromisoformat(text).timestamp()
        except ValueError:
            raise ValueError("--until %r is not a real date" % raw)
    elif _UNTIL_EPOCH.match(raw) and float(raw) >= EPOCH_FLOOR:
        until = float(raw)
    else:
        raise ValueError(
            "--until %r is neither a duration, a date nor epoch seconds.\n"
            "  duration : 30m  2h  7d  1w   (m is MINUTES)\n"
            "  date     : 2026-09-30   or   2026-09-30T17:00\n"
            "  epoch    : seconds, as `date +%%s` prints them\n"
            "A bare small number is refused on purpose: read as minutes it lapses during this "
            "call, read as days it silences the watchdog for a week, and nothing downstream can "
            "tell which you meant." % raw)
    if until <= at:
        raise ValueError("--until %r is already past, so the park would never count" % raw)
    if until - at > max_sec:
        raise ValueError(
            "--until %r is %ds out, past the %ds maximum (config park.until_max_sec). A "
            "self-declared deadline is bounded so a park cannot silence the watchdog "
            "indefinitely — park until the next slot, and re-park after it fires"
            % (raw, int(until - at), int(max_sec)))
    return int(until)


def lead_park_counts(watch, claim_pid=None, at=None):
    """(counts, why) for a lead's own park: its recorded watcher, its deadline, or both (#115).

    BOTH MUST HOLD when both were given. `watcher_alive` refuses to count anything it cannot
    prove, because a wrong "alive" silences the watchdog; a deadline letting a dead watcher
    count would undo exactly that, and is the case where the watcher dying is the news. The
    deadline in turn bounds a watcher that hangs alive forever.

    A DEADLINE-ONLY PARK COSTS NO PROCESS CALL: it is a comparison against the clock, so
    `waiting` stays inside the probe's budget (#76).
    """
    watch = watch or {}
    until = watch.get("until")
    if until is None:
        return watcher_alive(watch, claim_pid)
    at = time.time() if at is None else at
    if at >= float(until):
        return False, ("its deadline %s lapsed %ds ago — the slot it waited on should have fired "
                       "by now; if it did not, the timer is the thing to look at"
                       % (_stamp(until), int(at - float(until))))
    left = "deadline %s, %ds left" % (_stamp(until), int(float(until) - at))
    if not watch.get("pid"):
        return True, left
    counts, why = watcher_alive(watch, claim_pid)
    return counts, ("%s; %s" % (why, left)) if counts else why


def _stamp(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(epoch)))


def waiting(cfg, graph, base="HEAD", record=True):
    """Is this orchestrator legitimately waiting on work it dispatched? (game_loop#32)

    An idle-watchdog whose only signal is transcript growth cannot see a subagent: an
    orchestrator that has fanned out and is waiting looks exactly like one that has stalled.
    Ringing it back to work is wrong, and at the ring cap it pages a human for a run that is
    healthy.

    The fix is not a better heuristic — it is a **recomputable fact**, the same rule this
    boundary follows everywhere else. Liveness here is a live PID or an explicit park, both
    of which the campaign record already carries, and neither of which an agent can assert
    into existence.

    Returns (is_waiting, detail). Deliberately conservative in the *opposite* direction to
    most of showrunner: when in doubt it reports NOT waiting, because a false "waiting"
    silences a watchdog that exists to catch a genuinely wedged run.

    `record=False` computes the same verdict and appends nothing to `waiting.jsonl`: the journal
    is the record of verdicts the watchdog acted on, and a host or a viewer asking out of
    curiosity would inflate it. `detail["journal"]` then says "not recorded".
    """
    live, parked, blocked, stalled, exited = [], [], [], [], []
    leads, unwatched = [], []
    crawler_leaves = set()
    # STALLED IS NOT WAITING (#101). `stalled_claims` already knows a live session whose
    # transcript has frozen — `status` prints it in red — but this put every alive Crawler in
    # `live`, so `waiting` exited 0 for exactly the case the stall detector exists for, and the
    # watchdog that reads this stayed quiet. A graph that cannot answer leaves it empty: the
    # verdict below is then today's, never a stricter one.
    try:
        _stalls = {leaf["id"]: (leaf, why) for leaf, why in graph.stalled_claims()}
    except Exception:                                           # noqa: BLE001
        _stalls = {}
    # SHALLOW (#76). `waiting` reads alive, parked, blocked and the ids; it never touches
    # merged, empty, uncommitted, tree, harness, model or session_health. It was paying for all
    # of them on every Crawler the campaign had ever recorded, which is what put it past the 15s
    # probe timeout a consumer runs it under — and a timeout there reads as "the probe did not
    # run at all", which stops the watchdog scheduling any further re-check.
    for f in reconcile(cfg, graph, base, deep=False, record=record):
        crawler_leaves.add(f.get("leaf"))
        worked, why_worked = (False, "")
        if f["blocked"] and "released" in f:
            # DECIDED ONCE, IN RECONCILE, which journalled it: the journal and this verdict are
            # the same computation, so a reader of either cannot see the other disagree.
            worked = bool(f["released"])
            why_worked = f["released"] or f.get("work_why") or ""
        elif f["blocked"]:
            worked, why_worked = work_since_block(cfg, f["crawler"], f.get("branch"),
                                                  f.get("worktree") or "", f.get("scratch"),
                                                  session=f.get("session"), pid=f.get("pid"))
        # A WATCHER PARK COUNTS ONLY WHILE ITS WATCHER LIVES (#121). Once it does not, the park
        # is ignored and the Crawler is judged as an unparked one, with the dead watcher named.
        watch, lapsed = None, ""
        if f["parked"]:
            try:
                _pl = graph.show(f["leaf"]) if f.get("leaf") else None
            except Exception:                                   # noqa: BLE001
                _pl = None
            watch, lapsed = park_watch(_pl), crawler_watch_lapsed(_pl)
        if lapsed:
            why_worked = lapsed + (" — " + why_worked if why_worked else "")
        if f["parked"] and not lapsed:
            # PARKED IS CHECKED FIRST, and that ordering is the whole bug (#62). It used to sit
            # after `blocked`, so a Crawler that was parked AND refused at a turn-end never
            # reached this branch — it was reported as blocked, and the inert-Crawler gate
            # refused turn-ends over work somebody had already accounted for. llms.txt claimed
            # "a parked leaf ... does not block `stop-gate`", which was true of that gate and
            # read as a general property of parking. It was not one.
            #
            # An accounted-for Crawler is not an abandoned one; that distinction is the entire
            # reason `park` exists. But it is still REPORTED, and says when it is also inert, so
            # the owner learns their run is stalled — the gate's purpose was never the refusal,
            # it was the noticing.
            # A STAND-DOWN UNDER A PARK says so, and whether the process is still there: the
            # lead who parked it is the one who resumes it or closes the leaf.
            _sd = (("; its Crawler stood down after %d refusals and its process %s — accounted "
                    "for, so it blocks nobody; resume it or close the leaf when you are ready"
                    % (f["stood_down"], "is still running" if f.get("alive") else "has exited"))
                   if f["blocked"] and f.get("stood_down") else "")
            parked.append({"crawler": f["crawler"], "leaf": f["leaf"],
                           "watcher_pid": (watch or {}).get("pid"),
                           "stood_down": f.get("stood_down"), "alive": f.get("alive"),
                           "why": ("parked on its own waiter: watcher pid %d is alive and is "
                                   "the process recorded at park time%s" % (watch["pid"], _sd))
                           if watch else
                           ("parked — %s%s" % ((f.get("park_reason") or "").strip()
                                                or "no reason recorded", _sd))
                           if _sd else
                           ("parked, AND refused at a turn-end — accounted for, so it "
                            "blocks nobody, but it is doing nothing and only its owner "
                            "can restart it")
                           if f["blocked"] else
                           "parked — %s" % park_why(f.get("park_reason"))})
        elif (f["blocked"] and not worked) or (lapsed and f["alive"] and not worked):
            # The second half: a Crawler whose watcher park passed its OWN gate has no refusal
            # recorded, so without it a dead waiter would leave it reading "live" forever.
            # NOT WAITING. This orchestrator is not waiting on work it cannot hurry — it is
            # sitting next to a session that stopped and can only be restarted from outside.
            # Counting it as legitimate waiting is a false "waiting", which silences the
            # watchdog on the one run that needs it, and this verb exists to prevent exactly
            # that. Reported separately rather than dropped: the Crawler is real, it is alive,
            # and somebody has to go and prompt it.
            # WHOSE LEAF IT IS, carried in the report. The gate that consumes this fires in
            # whichever session is nearest, which in a multi-campaign checkout is routinely not
            # the owner — so it told a stranger to message a Crawler they never briefed and
            # offered them a reap that would have destroyed work they had no context on. The
            # blocked session does not need the controls; it needs to know whose leaf this is
            # and who to tell. `show` already holds both, so nothing new is computed.
            _who = {}
            try:
                _leaf = graph.show(f["leaf"]) if f.get("leaf") else None
                if _leaf:
                    _who = {"actor": _leaf.get("actor"),
                            "claim_session": short_session(_leaf.get("claim_session"))}
            except Exception:                                   # noqa: BLE001
                _who = {}
            # THE REFUSAL'S IDENTITY AND THE STAND-DOWN ride along, so a consumer that has to
            # tell "a block I already saw" from "a new one" (the crawler waker) reads it here
            # rather than re-deriving it from a second source.
            blocked.append(dict({"crawler": f["crawler"], "leaf": f["leaf"],
                                 "why": " — ".join(x for x in (f["blocked_detail"],
                                                                why_worked) if x),
                                 "alive": f.get("alive"),
                                 "stood_down": f.get("stood_down"),
                                 "refused_at": (f.get("refusal") or {}).get("since"),
                                 "watcher": watch if lapsed else None}, **_who))
        elif f["blocked"] and worked and f["alive"]:
            # Blocked report, and the TREE disagrees. It is working without a phone line --
            # which is legitimate waiting, and the case that produced this issue.
            live.append({"crawler": f["crawler"], "leaf": f["leaf"], "branch": f["branch"],
                         "was_blocked": True, "evidence": why_worked})
        elif f["alive"] and f.get("leaf") in _stalls:
            _leaf, _why = _stalls[f["leaf"]]
            from .util import transcript_activity, transcript_last_action
            _act = transcript_activity(_leaf.get("claim_tree"), _leaf.get("claim_session"))
            _last = transcript_last_action(_act.get("path")) if _act.get("path") else None
            stalled.append({"crawler": f["crawler"], "leaf": f["leaf"],
                            "idle": _act.get("idle"),
                            "why": _why + ("; last action: %s" % _last if _last else "")})
        elif f["alive"]:
            live.append({"crawler": f["crawler"], "leaf": f["leaf"], "branch": f["branch"]})
        elif f.get("dead_holder"):
            # EXITED WITHOUT CLOSING (#125): not waiting — nothing is left to wait on — and not
            # blocked, since no harness refused it. Listed so the waker, which reads only this
            # classification, can tell the lead; the verdict above does not change.
            # A LAPSED WATCHER PARK lands here too: it accounts for nobody, so the dead watcher
            # is named beside how the Crawler ended, and carried as the blocked entry carries it.
            _d = f["dead_holder"]
            exited.append({"crawler": f["crawler"], "leaf": f["leaf"], "pid": f.get("pid"),
                           "key": _d["key"], "ended": _d["ended"],
                           "why": _d["summary"] + ("; " + lapsed if lapsed else ""),
                           "watcher": watch if lapsed else None,
                           "remedy": _d["remedy"]})

    # A LEAF THE LEAD CLAIMED AND PARKED ITSELF (#114): no Crawler record names it, so the loop
    # above never saw it. It counts only while the watcher it recorded is alive and the deadline
    # it recorded (#115) is ahead; one with neither, a dead watcher or a lapsed deadline, is reported with the reason and counts for nothing, so the
    # lead learns why the watchdog still rings. One graph read and a `ps` per such leaf, so
    # this stays inside the probe's budget (#76).
    try:
        _claimed = [l for l in graph.list(status="in_progress")
                    if l.get("parked") and l["id"] not in crawler_leaves]
    except Exception:                                           # noqa: BLE001
        _claimed = []
    _at = time.time()
    for leaf in _claimed:
        try:
            watch = json.loads(leaf.get("park_watch") or "null")
        except ValueError:
            watch = None
        counts, why = lead_park_counts(watch, leaf.get("claim_pid"), at=_at)
        until = (watch or {}).get("until")
        entry = {"leaf": leaf["id"], "actor": leaf.get("actor"),
                 "reason": leaf.get("park_reason"),
                 "watcher_pid": (watch or {}).get("pid"), "why": why,
                 "until": until,
                 "seconds_left": None if until is None else max(0, int(float(until) - _at))}
        (leads if counts else unwatched).append(entry)

    detail = {
        "waiting": bool(live or parked or leads),
        "live_crawlers": live,
        "parked_crawlers": parked,
        "blocked_crawlers": blocked,
        "stalled_crawlers": stalled,
        "exited_crawlers": exited,
        "parked_leads": leads,
        "unwatched_leads": unwatched,
        "basis": "a live owning PID recorded at spawn, an explicit park, or a lead's park "
                 "backed by a live watcher process it recorded and/or a bounded deadline not yet "
                 "passed — never a guess "
                 "about activity. A Crawler refused at a turn-end is counted in neither: it "
                 "is alive and doing nothing, and calling that waiting silences the watchdog "
                 "on the run that needs it most",
    }
    # Log every verdict. Whether this ever silences a watchdog, and for how long, has to be
    # a FACT rather than a hunch — otherwise the first time someone argues the ring cap is
    # too aggressive there is no evidence either way. It is also the evidence a consumer
    # needs before adopting this at all: a gate wants a logged, observed failure behind it,
    # and this is where that record accumulates.
    if not record:
        detail["journal"] = "not recorded"
        return detail["waiting"], detail
    try:
        path = os.path.join(cfg.state_dir, "waiting.jsonl")
        os.makedirs(cfg.state_dir, exist_ok=True)
        with open(path, "a") as fh:
            fh.write(json.dumps({
                "ts": now(),
                "waiting": detail["waiting"],
                "live": len(live),
                "parked": len(parked),
                "blocked": len(blocked),
                "stalled": len(stalled),
                "exited": len(exited),
                "parked_leads": len(leads),
                "unwatched_leads": len(unwatched),
                "leaves": [c["leaf"] for c in live + parked + leads],
                "blocked_leaves": [c["leaf"] for c in blocked],
            }, sort_keys=True) + "\n")
        detail["journal"] = "written"
    except OSError as e:
        # SILENT BECAUSE THE READER CANNOT ACT IS STILL SILENT. This runs from a probe under a
        # watchdog, which can do nothing about a read-only state dir -- so swallowing was right
        # for that reader and wrong for everybody. The comment above calls this record "the
        # evidence a consumer needs before adopting this at all", and a write that stops
        # silently makes "the gate never fired" and "the journal could not be written" the same
        # reading, with the second one arguing FOR adoption.
        #
        # So it goes on the channel that reaches somebody who CAN act: the porcelain a human or
        # a doctor reads, rather than a stderr line the probe discards.
        detail["journal"] = "FAILED: %s" % e
    return detail["waiting"], detail


# ------------------------------------------------------------- integration
def integrate(cfg, graph, base=None, only=None, dry_run=False, accepts=None):
    """Merge Crawler branches serially, re-running the owed checks after each merge.

    Stops on the first failure. Returns (results, ok).

    Exclusive across orchestrators. Integration mutates the ONE main checkout — it merges,
    runs checks, and on failure rewinds with `git reset --hard`. Two of these interleaved
    would rewind each other's work, and the second one's `reset` would discard a merge the
    first had already validated. This is the same "one consumer at a time" rule the device
    lane exists for, applied to the checkout itself; it refuses rather than queueing,
    because a silent multi-minute wait is indistinguishable from a hang.
    """
    cfg.require_valid()
    with try_file_lock(os.path.join(cfg.state_dir, "integrate")) as got:
        if not got:
            die("another integration is already running in this checkout. Integration merges, "
                "runs checks, and rewinds on failure — two at once would rewind each other's "
                "work. Wait for it to finish.", code=2)
        return _integrate_locked(cfg, graph, base, only, dry_run, accepts)


def _resolve_only(entries, only):
    """The `--only` values as campaign ids; refuses any that names no entry.

    A comma-joined value is SPLIT rather than refused: `--only a,b` is how the flag was
    actually typed when this went wrong, and every leaf id `add` mints is a slug, which has no
    comma in it. A value that matches an entry verbatim is kept whole, so an id that does carry
    a comma still works. Whitespace around each id is dropped for the same reason.

    An unmatched value REFUSES (exit 2) instead of filtering to nothing: the empty result used
    to print "no closed Crawler branch is unmerged" and exit 0, a false fact reported as a
    success, for what was a typo.
    """
    if not only:
        return only
    known = set()
    for e in entries:
        known.update(v for v in (e.get("crawler"), e.get("leaf")) if v)
    wanted = []
    for value in only:
        parts = [value] if value in known else value.split(",")
        wanted.extend(p.strip() for p in parts if p.strip())
    unmatched = [w for w in wanted if w not in known]
    if unmatched:
        leaves = sorted({e.get("leaf") for e in entries if e.get("leaf")})
        lines = []
        for w in unmatched:
            near = difflib.get_close_matches(w, leaves, n=3, cutoff=0.5)
            lines.append("  %s — nearest: %s" % (w, ", ".join(near) if near else "none close"))
        die("--only names %d value(s) that match no Crawler or leaf in this campaign, so "
            "nothing was integrated:\n%s\nKnown leaf ids: %s"
            % (len(unmatched), "\n".join(lines),
               ", ".join(leaves[:20]) + (" …" if len(leaves) > 20 else "") if leaves
               else "none — this campaign records no Crawler"), code=2)
    return wanted


def trunk(cfg):
    """The checkout whose branch this campaign integrates into (see config.Config.trunk)."""
    return getattr(cfg, "trunk", None) or cfg.root


def open_children(sub, graph=None):
    """[(leaf, why)] — work in a campaign a Crawler leads that has not reached its branch yet.

    A child is OPEN when its leaf is still in progress (live, or claimed and not closed), or
    when its Crawler's branch holds commits the trunk's branch does not (closed but not
    integrated). Either way, closing the leading Crawler now would hand its parent a branch
    that lacks work its children did — and the parent never looks inside the sub-campaign.
    """
    from . import graph as _graph
    out = []
    try:
        g = graph or _graph.open_graph(sub, readonly=True)
        rows = {r.get("id"): r for r in g.list()}
    except Exception:                                           # noqa: BLE001
        rows = {}
    for r in rows.values():
        if (r.get("status") or "") == "in_progress":
            out.append((r.get("id"), "in progress"))
    base = base_branch(sub)
    known = existing_branches(sub)
    for c in load(sub).get("crawlers") or []:
        leaf, branch = c.get("leaf"), c.get("branch")
        if not branch or any(leaf == x for x, _ in out):
            continue
        merged = is_merged(sub, branch, base, known)
        if merged is False:
            out.append((leaf, "branch %s is not integrated into %s" % (branch, base)))
    return out


CONFLICT_NEXT = (
    "The merge was aborted and nothing landed. A conflict in FEATURE code goes back to a Crawler: "
    "dispatch one (`showrunner add` a leaf to rebase %(branch)s onto the integration branch and "
    "resolve it, then `showrunner spawn <that leaf> --launch`) rather than hand-editing it here "
    "— the integrator verifies and merges; Crawlers write code. Re-run integrate once that "
    "branch is closed. (Leaf in conflict: %(leaf)s.) A conflict confined to docs or tooling your "
    "role may write can be resolved in place.")


def _integrate_locked(cfg, graph, base=None, only=None, dry_run=False, accepts=None):
    # IN THE TRUNK, NOT ALWAYS THE MAIN CHECKOUT. For a campaign a Crawler leads, the trunk is
    # that Crawler's worktree: its children merge into its branch, and main receives them only
    # when the parent integrates the Crawler as one leaf. Every HEAD- and working-tree-relative
    # git call below runs there; ref-only calls are the same from any tree of the repo.
    rc, out, _ = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=trunk(cfg))
    current = out.strip()
    base = base_branch(cfg, base)

    if current != base:
        die("integrate must run on the integration branch (%s); you are on %s" % (base, current),
            code=2)

    # Only TRACKED modifications matter here: integration rewinds a failed merge with
    # `git reset --hard`, which would destroy those. Untracked files survive it, and
    # refusing over them would block every real repo that keeps local scratch around.
    dirty_now = worktree.dirty(trunk(cfg), tracked_only=True)
    if dirty_now:
        die("the integration checkout has %d uncommitted change(s) to tracked files. "
            "Integration rewinds a failed merge with `git reset --hard`, which would destroy "
            "them. Commit or stash first." % len(dirty_now), code=2)

    baseline = gates.load_baseline(cfg)
    data = load(cfg)
    only = _resolve_only(data.get("crawlers", []), only)
    # WHY A NAMED ENTRY WAS NOT MERGED. Unfiltered, a skip is the normal state of most of the
    # campaign and listing it would bury the merges; asked for by name, silence read as
    # "no closed Crawler branch is unmerged" — a claim about the whole campaign from a run that
    # looked at one entry.
    skipped = []

    def skip(entry, reason):
        if only:
            skipped.append({"crawler": entry.get("crawler"), "branch": entry.get("branch") or "-",
                            "status": "skipped", "detail": reason})

    candidates = []
    for entry in data.get("crawlers", []):
        if only and entry.get("crawler") not in only and entry.get("leaf") not in only:
            continue
        branch = entry.get("branch")
        if not branch:
            skip(entry, "the campaign records no branch for this Crawler")
            continue
        if not branch_exists(cfg, branch):
            skip(entry, "branch %s does not exist in this checkout" % branch)
            continue
        if is_merged(cfg, branch, base):
            skip(entry, "already merged into %s" % base)
            continue
        leaf_status = "unknown"
        _leaf = None
        try:
            _leaf = graph.show(entry["leaf"])
            leaf_status = _leaf["status"]
        except Exception:
            pass
        if leaf_status not in ("closed", "refuted"):
            skip(entry, "leaf %s is %s, not closed or refuted" % (entry.get("leaf"), leaf_status))
            continue
        from .collide import never_integrated
        if _leaf is not None and never_integrated(_leaf):
            entry = dict(entry, _never=True)
        if _leaf is not None:
            entry = dict(entry, _leaf=_leaf)
        # Do not merge work certified by a gate that was answering a different question.
        wt = cfg.abspath(entry.get("worktree"))
        if wt and os.path.isdir(wt):
            from . import harness
            status, detail, mis_certified = harness.check_tree(cfg, wt)
            # COMPARED AGAINST THE PERMISSIVE ANSWER, NOT THE RESTRICTIVE ONE. This listed
            # the verdicts that BLOCK, so anything else merged — including a verdict the
            # harness adds later, and including None, which meant both "no harness here"
            # (legitimate) and "the harness answered something we do not recognise" until
            # those were split. game_loop shipped a new verdict mid-session; the only reason
            # it was safe is that it reused an exit code already mapped.
            #
            # Inverted: merging requires an exact confident match, so every value added on
            # either side of this boundary from now on fails CLOSED by construction. `None`
            # is in the allow-set deliberately and narrowly — a repo with no harness
            # configured is a supported shape, and refusing it would break every consumer
            # that never had one.
            if status not in (None, "clean", "notes-drifted"):
                entry = dict(entry)
                entry["_harness_block"] = status
                entry["_harness_detail"] = detail
                if mis_certified:
                    # The gate that is refusing this branch today is the one that would have
                    # WAVED IT THROUGH before game_loop #66. Said here rather than only in the
                    # doctor, because this is the moment somebody is deciding about this branch.
                    entry["_harness_detail"] += (
                        "\nA harness before game_loop #66 reported this tree as clean, exit 0. "
                        "If this branch was ever integrated, check what that merge certified.")
        candidates.append(entry)

    # Deterministic order: oldest spawn first. Order has to be *owned* by something.
    candidates.sort(key=lambda e: (e.get("created_ts") or 0, e.get("crawler") or ""))

    # THE COPY-PHRASE SCAN (copyphrases.py), for every candidate BEFORE any merge: an
    # `--accepts` that names a phrase no candidate hit is refused here, while the trunk is still
    # untouched — a waiver for nothing is a typo or a stale reason, never a no-op.
    from . import copyphrases
    try:
        phrases = copyphrases.compiled(copyphrases.extra_from(cfg))
        accepts = copyphrases.parse_accepts(accepts)
    except ValueError as e:
        die(str(e), code=2)
    scans = {}
    for entry in candidates:
        if not entry.get("_never"):
            scans[entry["crawler"]] = copyphrases.leaf_hits(
                entry.get("_leaf"), entry["branch"], base, trunk(cfg), phrases)
    all_hits = [h for hits, _err in scans.values() for h in hits]
    blind = [(p, r) for p, r in accepts
             if not any(copyphrases.accepted_by(h, p) for h in all_hits)]
    if blind:
        hit_names = sorted({h["phrase"] for h in all_hits})
        die("--accepts names %d phrase(s) that hit in no branch this run would merge, so "
            "nothing was integrated:\n%s\nPhrases that did hit: %s\nA waiver must answer a "
            "phrase the scan found; a waiver written blind is refused."
            % (len(blind), "\n".join("  %r" % p for p, _ in blind),
               ", ".join(repr(x) for x in hit_names) if hit_names else "none"), code=2)

    # Not journalled: nothing was attempted, and `record` is for the ways an attempt finishes.
    results = list(skipped)

    def record(outcome):
        """Append an outcome AND journal it. One path on purpose.

        integrate has five ways to finish — refused for a drifted harness, would-merge,
        conflict, checks-failed-on-the-merged-result, integrated — and each was an
        independent `results.append`. Emitting beside each one means a sixth arrives without
        an event and a viewer silently stops seeing the riskiest verb finish. Routing every
        outcome through here makes forgetting impossible rather than unlikely, which is the
        difference between a rail and a habit.
        """
        results.append(outcome)
        events.emit(cfg, "integrate.%s" % outcome["status"],
                    {"crawler": outcome.get("crawler"), "branch": outcome.get("branch"),
                     "base": base, "dry_run": bool(dry_run),
                     # The report can be long and is already on disk for the case that matters;
                     # a journal line is a summary, not a document.
                     "detail": (outcome.get("detail") or "")[:200] or None,
                     "merged_proof": outcome.get("merged_proof")})

    refused_never = False
    galley_held = False
    copy_held = False
    for entry in candidates:
        branch = entry["branch"]
        if entry.get("_never"):
            # REFUSED, NOT MERGED (#107): the leaf says its branch is never integrated — an
            # evaluation arm kept for comparison. Reported rather than silently skipped, and a
            # failure only when it was asked for by name.
            record({"crawler": entry["crawler"], "branch": branch, "status": "never-integrated",
                    "report": ["%s carries the no-integrate label: its branch is kept for "
                               "comparison and never merged. `showrunner edit %s --integrate` "
                               "removes the label if that has changed."
                               % (entry.get("leaf"), entry.get("leaf"))]})
            if only and (entry.get("crawler") in only or entry.get("leaf") in only):
                refused_never = True
            continue
        if entry.get("_harness_block"):
            record({
                "crawler": entry["crawler"], "branch": branch,
                "status": "harness-%s" % entry["_harness_block"],
                "report": [entry.get("_harness_detail") or "",
                           "Refusing to merge: this Crawler's tree no longer carries the "
                           "project's rules, so whatever its commit gate certified was a "
                           "different question. Restore its harness, or re-run the checks on "
                           "the merged result yourself and say so."]})
            return results, False
        hits, scan_err = scans.get(entry["crawler"], ([], None))
        if scan_err:
            # NOT A PHRASE, SO NO --accepts CLEARS IT: "could not look" is not "clean".
            record({"crawler": entry["crawler"], "branch": branch, "status": "could-not-scan",
                    "report": ["HELD: %s. Nothing in --accepts clears this; fix what git "
                               "could not read and re-run integrate." % scan_err]})
            copy_held = True
            continue
        open_hits = [h for h in hits
                     if not any(copyphrases.accepted_by(h, p) for p, _ in accepts)]
        if open_hits:
            record({"crawler": entry["crawler"], "branch": branch, "status": "copy-phrase",
                    "report": ["HELD: the handback says something was copied. Each phrase must "
                               "be fixed or accepted with a reason before this branch merges:"]
                    + ["%r in %s: %s" % (h["phrase"], h["where"], h["sentence"])
                       for h in open_hits],
                    "next": "Have a Crawler share the code instead of copying it, or re-run "
                            "with --accepts \"<phrase>: <why the copy is right>\" for each "
                            "phrase. A phrase list is a weak net: a clean scan does not mean "
                            "nothing was copied."})
            copy_held = True
            continue
        waived = [(p, r) for p, r in accepts
                  if any(copyphrases.accepted_by(h, p) for h in hits)]
        if waived:
            entry = dict(entry, _accepted=waived)
        if galley.enabled(cfg):
            # THE GALLEY GATE, before the merge and under --dry-run too. Only "pass" and
            # "opt-out" merge: a held leaf and an UNKNOWN answer both refuse. The other branches
            # go on — a held leaf is waiting on a reviewer, not broken, and its merge was never
            # attempted, so nothing later stacks on it.
            verdict, why, cause = galley.gate_full(cfg, entry.get("_leaf"), branch, base,
                                                   trunk(cfg))
            if verdict not in ("pass", "opt-out"):
                # NEXT FOLLOWS THE CAUSE: a leaf with no round has no marks to answer, and an
                # unknown is galley's to fix. The pack command is the one the brief gave.
                wt = cfg.abspath(entry.get("worktree")) if entry.get("worktree") else None
                record({"crawler": entry["crawler"], "branch": branch,
                        "status": "galley-%s" % verdict,
                        "report": [why],
                        "next": galley.gate_next(
                            cfg, entry.get("_leaf"), cause, branch=branch, base=base,
                            crawler=entry.get("crawler"),
                            tree=wt if wt and os.path.isdir(wt) else None)})
                galley_held = True
                continue
            entry = dict(entry, _galley_note="galley %s — %s" % (verdict, why))
        rc, before, _ = git(["rev-parse", "HEAD"], cwd=trunk(cfg))
        before = before.strip()
        if dry_run:
            record({"crawler": entry["crawler"], "branch": branch, "status": "would-merge",
                    "note": entry.get("_galley_note"),
                    "accepted_copy": _accepted_rows(entry)})
            continue

        rc, out, err = git(["merge", "--no-ff", "--no-edit", branch], cwd=trunk(cfg))
        if rc != 0:
            git(["merge", "--abort"], cwd=trunk(cfg))
            record({"crawler": entry["crawler"], "branch": branch, "status": "conflict",
                            "detail": (err or out).strip()[:2000],
                            # WHO RESOLVES IT. A lead's role may be slim — it verifies and
                            # integrates, and Crawlers write feature code — so a conflict in
                            # feature code is not the integrator's to hand-edit.
                            "next": CONFLICT_NEXT % {"branch": branch,
                                                     "leaf": entry.get("leaf") or "?"}})
            return results, False

        current_checks = gates.run_checks(cfg, cwd=trunk(cfg))
        ok, report = gates.compare_to_baseline(cfg, current_checks, baseline)
        if ok is False:
            git(["reset", "--hard", before], cwd=trunk(cfg))
            record({"crawler": entry["crawler"], "branch": branch,
                            "status": "checks-failed-on-merged-result", "report": report})
            return results, False

        # A branch-local proof cannot transfer: the harness scopes a proved fix to the
        # SESSION that proved it, deliberately, so a Crawler's proof can never satisfy the
        # integrator's handback. That is the right shape — branch-green is not trunk-green —
        # and it means the integrating session owes a proof against the MERGED artifact.
        # Write that artifact out so there is a real file to cite rather than a claim.
        proof_path = os.path.join(cfg.state_dir, "merged-proof-%s.txt" % branch.replace("/", "-"))
        try:
            os.makedirs(cfg.state_dir, exist_ok=True)
            with open(proof_path, "w") as fh:
                fh.write("merged %s into %s at %s\n\n" % (branch, base, now()))
                for c in current_checks.get("checks", []):
                    fh.write("check %s: rc=%s (%d failure line(s))\n"
                             % (c["name"], c["rc"], len(c["failures"])))
                fh.write("\n" + "\n".join(report) + "\n")
        except OSError:
            proof_path = None

        record({
            "crawler": entry["crawler"], "branch": branch, "status": "integrated",
            "merged_proof": proof_path,
            "report": report,
            "note": "; ".join(n for n in (
                None if ok else "no baseline — merged without a no-new-failures comparison",
                entry.get("_galley_note")) if n) or None,
            "accepted_copy": _accepted_rows(entry),
            "matches": _matches_state(entry.get("_leaf")),
        })
        if entry.get("_accepted") and entry.get("leaf"):
            write = getattr(graph, "record_event", None)
            if write is not None:
                write(entry["leaf"], "copy-accepted",
                      json.dumps(_accepted_rows(entry), sort_keys=True))
        set_state(cfg, entry["crawler"], "integrated", integrated_ts=now())
        data = load(cfg)
        # THE RECORD MUST NAME ITS EVIDENCE. This was {crawler, branch, ts} — the durable half
        # of an integration, the thing a reviewer reads months later to answer "was this leaf
        # actually proved, or did a Crawler assert it was?" — and it carried no reference to the
        # artifact that answers it. The path was known right here and dropped.
        #
        # RECONSTRUCTING IT IS NOT OBVIOUS, which is what makes the omission expensive rather
        # than untidy. The filename derives from the BRANCH, not the crawler, and is truncated;
        # a consumer measuring the correspondence got two plausible wrong numbers before a right
        # one. A convention the reader has to rediscover is not a link.
        #
        # AND IT SAYS WHETHER THE EVIDENCE WILL TRAVEL. A consumer may not carry these, and then
        # on another machine the record is present and the proof is not — while the record still
        # reads as a completed, proved leaf. That is the silent direction, and it is the whole
        # reason for the field. `proof_tracked` is False when git does not carry it, None when
        # git could not be asked, because "not tracked" and "could not look" are different
        # answers.
        #
        # THIS COMMENT USED TO SAY "reasonably, they are large and local", which was the
        # reporter's own gloss and which they then MEASURED and retracted: 69 proofs totalled
        # 15 KB, the largest was 247 bytes, and one ordinary source file in the same repo was
        # three times the whole set. "Large" had come from the count, never from the bytes. They
        # dropped their ignore rule and tracked all 69.
        #
        # Kept as a correction rather than deleted, because the field is right for a reason the
        # wrong gloss obscured: showrunner cannot know what a consumer will carry, so the record
        # has to be honest about absence. Where a consumer measures and finds it costs nothing,
        # PRESENT beats honest-about-absent — this is the floor, not the ceiling.
        data.setdefault("integrated", []).append(
            {"crawler": entry["crawler"], "branch": branch, "ts": now(),
             "merged_proof": rel(proof_path, cfg.root) if proof_path else None,
             "proof_tracked": _is_tracked(cfg, proof_path) if proof_path else None,
             "accepted_copy": _accepted_rows(entry)})
        save(cfg, data)
    return results, not (refused_never or galley_held or copy_held)


def _accepted_rows(entry):
    """The copy phrases an `--accepts` waived for this entry, as [{phrase, reason}], or None."""
    return [{"phrase": p, "reason": r} for p, r in entry.get("_accepted") or ()] or None


def _matches_state(leaf):
    """"passed", "waived" or None: what `close` recorded for a leaf's `--matches` check.

    Read from the tag close writes into the close reason, so it says what was recorded at
    close, not a fresh check of the merged result."""
    if not leaf or not leaf.get("matches"):
        return None
    reason = leaf.get("close_reason") or ""
    if "[matches waived: " in reason:
        return "waived"
    if "[matches: " in reason:
        return "passed"
    return None
