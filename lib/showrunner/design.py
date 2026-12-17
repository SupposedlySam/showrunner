"""A leaf's design note, the lead's ack of it, and the one read-only question a tool can ask.

THE NOTE is one fixed file in the Crawler's scratch dir, `<scratch>/design.md`. spawn's brief
tells the Crawler to write it there and ask the lead to ack it. showrunner never reads the
note's headings: the tool that gates on the ack owns which headings it requires and checks them
itself, which is why `status` hands back the note's absolute path.

THE ACK is written only from the lead's seat (`design ack`) and records who acked, when, and the
sha256 of the note as it was acked. Editing the note afterwards un-acks it, because `status`
compares hashes rather than trusting a flag. It lives in the campaign record beside the other
state the lead records about the campaign's leaves, and is also written as a graph event and a
journal event.

THE QUESTION (`design status --tree <path>`) answers for the leaf whose OPEN claim owns that
worktree:

    yes      0   an ack exists and the note's current sha256 equals the acked one
    no       1   no note yet; a note but no ack; or the note changed since the ack
    none     3   not a leaf's tree, said only after every campaign's graph was read
    unknown  4   could not tell; every failure lands here, never in `none`

2 stays argparse's usage error, so no answer ever exits 2. A caller whose environment carries
SHOWRUNNER_CRAWLER but whose tree no open claim owns gets `unknown`: a Crawler must never read
as an ordinary session, and `none` is the answer a gate lets through.
"""

import hashlib
import json
import os

from .util import Refused, git, now, same_session

NOTE_NAME = "design.md"
RECORD_KEY = "design_acks"

YES, NO, NONE, UNKNOWN = "yes", "no", "none", "unknown"
EXIT = {YES: 0, NO: 1, NONE: 3, UNKNOWN: 4}


# ------------------------------------------------------------------ the note
def note_path(cfg, leaf_id, record=None, tree=None):
    """The note's absolute path for `leaf_id`, or None when no Crawler is recorded for it.

    Taken from the campaign record's `scratch` for the Crawler spawned on this leaf. When
    several were (a respawn), the one whose worktree is `tree` wins, else the latest.
    """
    from . import campaign as _campaign
    if record is None:
        record = _campaign.load(cfg)
    entries = [c for c in record.get("crawlers") or [] if c.get("leaf") == leaf_id
               and c.get("scratch")]
    if not entries:
        return None
    pick = entries[-1]
    if tree:
        for c in entries:
            if c.get("worktree") and os.path.realpath(cfg.abspath(c["worktree"])) == tree:
                pick = c
    return os.path.join(os.path.realpath(cfg.abspath(pick["scratch"])), NOTE_NAME)


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ the ack
def _toplevel(path):
    """The worktree root containing `path`, as `stop-gate` resolves it, or the realpath."""
    if not path:
        return None
    if os.path.isdir(path):
        rc, out, _ = git(["rev-parse", "--show-toplevel"], cwd=path)
        if rc == 0 and out.strip():
            return os.path.realpath(out.strip())
    return os.path.realpath(path)


def seat_refusal(cfg, graph, sessions, trees, record=None):
    """Why this caller may NOT ack, or None. Independent of roles, so it holds with none configured.

    A caller standing in any leaf's `claim_tree` or any recorded Crawler's worktree is a Crawler's
    seat. So is a caller carrying the session of any OPEN claim. `sessions` is every id the
    caller could be (the flag, the session's own id, SHOWRUNNER_CRAWLER): checking all of them
    means a Crawler cannot pass `--session <the lead's>` to step around its own.
    """
    from . import campaign as _campaign
    if record is None:
        record = _campaign.load(cfg)
    mine = {t for t in (_toplevel(x) for x in trees if x) if t}
    crawler_trees = {}
    for leaf in graph.list():
        if leaf.get("claim_tree"):
            crawler_trees[_toplevel(leaf["claim_tree"])] = "leaf %s's claim_tree" % leaf["id"]
    for c in record.get("crawlers") or []:
        if c.get("worktree"):
            crawler_trees.setdefault(_toplevel(cfg.abspath(c["worktree"])),
                                     "Crawler %s's worktree" % c.get("crawler"))
    for t in sorted(mine):
        if t in crawler_trees and t != os.path.realpath(cfg.root):
            return "you are standing in %s (%s), which is a Crawler's seat" % (t, crawler_trees[t])
    for leaf in graph.list(status="in_progress"):
        for s in sessions:
            if same_session(leaf.get("claim_session"), s):
                return ("your session %s holds the open claim on %s, which is a Crawler's seat"
                        % (s, leaf["id"]))
    return None


def ack(cfg, graph, leaf_id, sessions, trees, who=None, may=None):
    """Record the lead's ack of `leaf_id`'s note. Returns the stored ack. Raises Refused."""
    from . import campaign as _campaign, events
    _require_leaf(cfg, graph, leaf_id)
    refusal = _refuse_seat(cfg, graph, sessions, trees, may)
    if refusal:
        raise Refused(refusal, 3)
    with _campaign._exclusive(cfg):
        record = _campaign.load(cfg)
        path = note_path(cfg, leaf_id, record)
        if not path:
            raise Refused("no Crawler is recorded for %s in campaign %s, so it has no design note "
                          "location. The note lives at <the Crawler's scratch>/%s."
                          % (leaf_id, cfg.campaign or "(repo-wide)", NOTE_NAME), 3)
        if not os.path.isfile(path):
            raise Refused("there is no design note for %s yet: %s does not exist. The Crawler "
                          "writes it there, then asks you to ack it." % (leaf_id, path), 3)
        entry = {"by": who or "lead", "session": next((s for s in sessions if s), None),
                 "ts": now(), "sha256": sha256_of(path), "note": path}
        record.setdefault(RECORD_KEY, {})[leaf_id] = entry
        _campaign.save(cfg, record)
    _graph_event(graph, leaf_id, "design_acked", entry)
    events.emit(cfg, "design.acked", {"leaf": leaf_id, "by": entry["by"],
                                      "sha256": entry["sha256"]})
    return entry


def unack(cfg, graph, leaf_id, sessions, trees, who=None, may=None):
    """Withdraw the ack. Returns the ack removed, or None when there was none. Raises Refused."""
    from . import campaign as _campaign, events
    _require_leaf(cfg, graph, leaf_id)
    refusal = _refuse_seat(cfg, graph, sessions, trees, may)
    if refusal:
        raise Refused(refusal, 3)
    with _campaign._exclusive(cfg):
        record = _campaign.load(cfg)
        removed = (record.get(RECORD_KEY) or {}).pop(leaf_id, None)
        if removed is not None:
            _campaign.save(cfg, record)
    if removed is not None:
        detail = {"by": who or "lead", "sha256": removed.get("sha256")}
        _graph_event(graph, leaf_id, "design_unacked", detail)
        events.emit(cfg, "design.unacked", dict(detail, leaf=leaf_id))
    return removed


def _require_leaf(cfg, graph, leaf_id):
    """Refuse a leaf this campaign does not hold, and a Crawler naming its OWN leaf.

    From a Crawler's worktree a lead verb resolves to the sub-campaign that Crawler leads, where
    its own leaf is not a leaf at all. Saying "no such leaf" there would be true and would hide
    the real reason, so the Crawler's own leaf is refused as its seat first.
    """
    lead_of = getattr(cfg, "lead_of", None) or {}
    if lead_of.get("leaf") == leaf_id:
        raise Refused("a Crawler's seat may not ack a design: %s is your own leaf (you are its "
                      "Crawler in campaign %s). The lead acks it."
                      % (leaf_id, lead_of.get("parent")), 3)
    if not graph.show(leaf_id):
        raise Refused("no leaf %s in campaign %s" % (leaf_id, cfg.campaign or "(repo-wide)"), 2)


def _refuse_seat(cfg, graph, sessions, trees, may):
    """The role check first (`dispatch.may_dispatch`, the one `spawn --launch` asks), then ours."""
    if may is not None:
        allowed, role, seat = may
        if not allowed:
            return ("only the lead's seat may ack a design, and this seat may not dispatch "
                    "(role %s, %s). The ack uses the same seat check as `spawn --launch`."
                    % (role, seat or "unresolved"))
    why = seat_refusal(cfg, graph, sessions, trees)
    if why:
        return "a Crawler's seat may not ack a design: " + why
    return None


def _graph_event(graph, leaf_id, kind, detail):
    write = getattr(graph, "record_event", None)
    if write is not None:
        write(leaf_id, kind, json.dumps(detail, sort_keys=True))


# ------------------------------------------------------------------ the question
def answer(kind, why, leaf=None, note=None):
    return {"answer": kind, "leaf": leaf, "note": note, "why": why}


def status(tree, env=None, load=None):
    """{"answer", "leaf", "note", "why"} for the leaf whose open claim owns `tree`. NEVER raises.

    Every exception becomes `unknown`, never `none`: `none` is the answer a gate lets through,
    so it is returned only from a path that read every graph and found no owner.
    """
    env = os.environ if env is None else env
    try:
        return _status(tree, env, load)
    except BaseException as exc:                                # noqa: BLE001
        if isinstance(exc, KeyboardInterrupt):
            raise
        return answer(UNKNOWN, "the lookup failed, so showrunner cannot tell: %s: %s"
                      % (type(exc).__name__, exc))


def _crawler_or(kind, why, env):
    """`none` for an ordinary caller; `unknown` for a session carrying SHOWRUNNER_CRAWLER."""
    if (env.get("SHOWRUNNER_CRAWLER") or "").strip():
        return answer(UNKNOWN, "a Crawler session in a tree no leaf owns (%s)" % why)
    return answer(kind, why)


def _status(tree, env, load):
    from . import campaign as _campaign, config as _config, graph as _G
    load = load or _config.load
    if not tree or not os.path.isdir(tree):
        return answer(UNKNOWN, "the tree %r is not a directory showrunner can read" % (tree,))
    rc, out, err = git(["rev-parse", "--show-toplevel"], cwd=tree)
    if rc != 0 or not out.strip():
        return answer(UNKNOWN, "git could not resolve the worktree containing %s: %s"
                      % (tree, (err or "").strip() or "no output"))
    top = os.path.realpath(out.strip())
    cfg = load(top, required=False)
    if not os.path.exists(cfg.path):
        return _crawler_or(NONE, "%s has no showrunner config, so it is under no campaign" % top,
                           env)
    if top == os.path.realpath(cfg.root):
        return _crawler_or(NONE, "%s is the main checkout, not a leaf's tree" % top, env)

    # THE CAMPAIGN THIS CALLER RESOLVES FIRST (as stop-gate does), then every other one: a tree
    # is `none` only once no campaign's graph has an open claim on it.
    names = [cfg.campaign]
    root = os.path.join(cfg.root, _config.STATE_DIR, "campaigns")
    if os.path.isdir(root):
        names += sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    names.append(None)
    seen, owners = set(), []
    for name in names:
        probe = cfg.for_campaign(name or "")
        if probe.state_dir in seen:
            continue
        seen.add(probe.state_dir)
        g = _G.open_graph(probe, readonly=True)
        for leaf in g.list(status="in_progress"):
            if leaf.is_epic or not leaf.get("claim_tree"):
                continue
            if _toplevel(leaf["claim_tree"]) == top:
                owners.append((probe, leaf))
        if owners:
            break
    if not owners:
        return _crawler_or(NONE, "no open claim in any campaign owns %s" % top, env)
    if len(owners) > 1:
        return answer(UNKNOWN, "%d open claims own %s (%s), so its leaf is ambiguous"
                      % (len(owners), top, ", ".join(l["id"] for _, l in owners)))

    probe, leaf = owners[0]
    leaf_id = leaf["id"]
    record = _campaign.load(probe)
    path = note_path(probe, leaf_id, record, tree=top)
    if not path:
        return answer(NO, "no Crawler is recorded for %s, so it has no design note location"
                      % leaf_id, leaf=leaf_id)
    if not os.path.isfile(path):
        return answer(NO, "no design note yet at %s" % path, leaf=leaf_id, note=path)
    current = sha256_of(path)
    acked = (record.get(RECORD_KEY) or {}).get(leaf_id)
    if not acked:
        return answer(NO, "the design note exists but the lead has not acked it "
                      "(`showrunner design ack %s`)" % leaf_id, leaf=leaf_id, note=path)
    if acked.get("sha256") != current:
        return answer(NO, "the design note changed since the ack: acked sha256 %s, now %s"
                      % (acked.get("sha256"), current), leaf=leaf_id, note=path)
    return answer(YES, "acked by %s, and the note is unchanged since" % (acked.get("by") or "?"),
                  leaf=leaf_id, note=path)
