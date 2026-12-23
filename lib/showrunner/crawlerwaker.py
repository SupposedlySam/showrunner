"""Wake an idle orchestrator when one of its Crawlers needs it — and only then.

An orchestrator learned that a Crawler was refused at its turn-end only while something was
polling for it: `waiting --follow`, a hand-rolled watcher, or game_loop's waiting probe under a
bound mandate. A background poll dies every time the host restarts the session, and SRCode
restarts it on every launch. So this is the shape the GitHub waker already has: a Stop hook with
`asyncRewake`, started by the harness after every turn, which exits 2 with a message to wake the
idle session and 0 otherwise. Registered for every checkout; in a linked worktree (a Crawler) it
exits 0 at once.

WHAT RINGS, decided by `waiting`'s own classification so the two never disagree:

* a Crawler `waiting` lists as BLOCKED — refused at a turn-end with no work since — once it has
  stayed that way for the QUIET WINDOW (`crawler_waker.quiet_sec`, default 180): no work since
  the refusal and no transcript write for that long. Measured on a consumer: 19 of 19 refusals
  went on to close their leaf by themselves, 28 s to 19 min later, every one acting within
  seconds. A refusal is the gate working; ringing on it wakes the lead for nothing.
* a Crawler whose harness STOOD DOWN after repeated refusals and let it stop with its leaf open —
  after the same window, or AT ONCE if its process has exited, since nothing is left to carry on.
* a Crawler `waiting` lists as STALLED (a live session whose transcript froze).
* a Crawler `waiting` lists as EXITED: launched, its process gone (pid plus start time, as
  `campaign.live` judges it), its leaf still in_progress and not parked, and no stand-down. A
  dead process cannot post its own message, so the waker posts one in the Crawler's room, as
  the Crawler: the leaf, how the run ended (`dispatch.exit_result`: the last result line's
  `terminal_reason` and `result`, else the log's last error line, else "no result line"), and
  the `showrunner resume <leaf>` to run — called retryable for an `api_error`. With chat on that
  message is the wake, as a close's is; with no room, or a post that fails, it rings instead.
  Once per exit (`campaign.exit_key`: pid and its start time), not per poll and not per waker,
  and at once — an exit is not a pause the Crawler can recover from. Judged when a Crawler's
  process ends under the waker, and at a waker's first look at a `running` entry already dead.

* a Crawler that CLOSED its leaf (any outcome) whose branch is not yet integrated: that is when
  the lead has work — review it, integrate it. Judged from the journal's `leaf.closed` line, read
  only when the journal grew, so a working Crawler adds nothing per poll. Held back while the
  close is still settling (the Crawler entry not yet `finished`, for up to CLOSE_SETTLE_SEC), and
  skipped when the close was ANNOUNCED in the Crawler's room: with chat on, that message is the
  wake, and a second ring for it would be noise.

WHAT DOES NOT: a close journalled before this waker started (the lead's turn was running, and the
waker it replaced was watching); a close of a leaf no Crawler entry names (the lead's own); one
already integrated; a block or stall that was already outstanding when the turn ended — the lead's
turn-end saw it (the inert-Crawler gate refuses that turn-end over it); a released block; the
same block twice, however many wakers are alive. A Crawler released and then refused again is a
NEW refusal (the harness rewrites `at` and counts it), so it rings.

COST WHILE IDLE. Each poll reads the campaign record, stats each Crawler's transcript and the
journal's size. `waiting` itself — a harness call per live Crawler — runs only when a Crawler's
transcript has gone quiet for the window, when one's process ends, or when the journal has a new
block to judge; a working Crawler writes its transcript constantly and costs one stat.

ONE RING PER BLOCK. Every turn-end starts a waker; the newest owns the watch and an older one
exits at its next poll, and a ring is recorded under a lock before it is sent — in `rings`, with
its time and text, because exit 2 ends this waker and only a turn end starts the next. A ring the
host never turns into a turn is reported at the next SessionStart by `lostring`, and covered
by the GitHub waker while the session idles (`cover`).

ITS HOST is checked as the GitHub waker checks its own (`waker`, A WAKER SERVES ONE HOST): at
start, at every poll, and under the lock before it rings or covers. Gone, it exits 0, records
nothing as rung, and logs `host-gone`.

CAMPAIGNS THIS SESSION DISPATCHED INTO. The hook judges the campaign its own checkout resolves,
and a session that changes directory into another repo and runs `spawn --launch` there
dispatches into a campaign no hook of its own reads. So `spawn --launch` records the dispatching session on the Crawler entry
(`dispatcher`) and in a per-user index keyed by that session id (`record_dispatch`), and this
waker watches every campaign the index names for its session beside its own. Read once at
start: a spawn happens in a turn, and that turn's end starts a fresh waker. A foreign campaign's
blocks and stalls are not `seen` at start, because no turn-end gate of this session judged them;
`rung` still keeps each to one ring.

ONE RING PER EVENT ACROSS REPOS. What has been rung is recorded in the WATCHED campaign's state
(`rung`), under its lock, so two sessions — or this session's waker and one native to that
checkout — never ring the same block or close twice. The ring itself (`rings`, `last_fired`, the
owner) stays in this session's own state, because that is where `lostring` and `doctor` look.

CROSS-COVER keeps this waker alive with nothing to judge. With no Crawler alive and none pending
it used to exit, so a dropped GitHub ring had nobody to cover it. While a GitHub waker is
configured it now IDLES instead: per poll it reads its owner file and stats the GitHub waker's
state, and it does not read the campaign. It rings once for that waker's dropped ring.
"""
import json
import os
import time

QUIET_SEC = 180
POLL_SEC = 20
BUDGET_SEC = 604740
RINGS_KEEP = 50
STATE = "crawler-waker-state.json"
OWNER = "crawler-waker-owner"
CLOSE_SETTLE_SEC = 60           # a close whose `finish` has not run yet is judged after this
INDEX_DIR = "dispatched"        # under util.user_config_dir(): session -> campaigns it spawned in
INDEX_TTL = 30 * 24 * 3600      # an entry outlives a session, not a month (as session bindings)
INDEX_KEEP = 50


def spec(cfg):
    w = (cfg.get("crawler_waker") if hasattr(cfg, "get") else None) or {}

    def num(key, default):
        try:
            v = int(w.get(key, default))
            return v if v >= 0 else default
        except (TypeError, ValueError):
            return default
    return {"quiet_sec": num("quiet_sec", QUIET_SEC), "poll_sec": max(1, num("poll_sec", POLL_SEC)),
            "budget_sec": num("budget_sec", BUDGET_SEC),
            "enabled": w.get("enabled", True) is not False}


def in_linked_worktree(cfg):
    tree = getattr(cfg, "tree", None)
    return bool(tree) and os.path.realpath(tree) != os.path.realpath(cfg.root)


def _path(cfg, name):
    return os.path.join(cfg.state_dir, name)


def load_state(cfg):
    try:
        with open(_path(cfg, STATE)) as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(cfg, state):
    from .util import atomic_write_json
    try:
        os.makedirs(cfg.state_dir, exist_ok=True)
        atomic_write_json(_path(cfg, STATE), state)
    except OSError:
        pass


def _owner(cfg, token=None):
    p = _path(cfg, OWNER)
    try:
        if token is not None:
            os.makedirs(cfg.state_dir, exist_ok=True)
            with open(p, "w") as fh:
                fh.write(token)
            return token
        with open(p) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


# ------------------------------------------------------------------ the dispatch index
def index_path(session):
    from .util import slug, user_config_dir
    return os.path.join(user_config_dir(), INDEX_DIR, slug(session, 80) + ".json")


def dispatched_into(session, now_ts=None):
    """[{"root", "campaign", "ts"}] — the campaigns `session` dispatched a Crawler into. [] when
    there is no session, no index, or it cannot be read (a waker that cannot read it watches its
    own campaign, as it did before the index existed)."""
    if not session:
        return []
    try:
        with open(index_path(session)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    t = time.time() if now_ts is None else now_ts
    return [e for e in (data.get("campaigns") if isinstance(data, dict) else None) or []
            if isinstance(e, dict) and e.get("root") and t - float(e.get("ts") or 0) <= INDEX_TTL]


def record_dispatch(session, root, campaign):
    """Note that `session` dispatched into (root, campaign). Locked read-modify-write, pruned on
    write. Returns the path written, or raises OSError for the caller to report."""
    from .util import atomic_write_json, file_lock
    p = index_path(session)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    root = os.path.realpath(root)
    with file_lock(p):
        t = time.time()
        keep = [e for e in dispatched_into(session, t)
                if (os.path.realpath(e["root"]), e.get("campaign") or "") != (root, campaign or "")]
        keep.append({"root": root, "campaign": campaign or "", "ts": int(t)})
        atomic_write_json(p, {"session": session, "campaigns": keep[-INDEX_KEEP:]})
    return p


def targets(cfg, session):
    """The configs this waker watches: its own, then each campaign its session dispatched into
    that is not the same campaign of the same checkout. A target whose config cannot be loaded is
    skipped, and named in the second value."""
    from . import config as _config
    out, skipped = [cfg], []
    own = (os.path.realpath(cfg.root), cfg.campaign or "")
    seen_keys = {own}
    for e in dispatched_into(session):
        key = (os.path.realpath(e["root"]), e.get("campaign") or "")
        if key in seen_keys:
            continue
        seen_keys.add(key)
        try:
            t = _config.load(start=key[0], campaign=key[1])
        except (Exception, SystemExit) as exc:                  # noqa: BLE001
            skipped.append("%s (%s): %s" % (key[0], key[1] or "repo-wide", exc))
            continue
        t.tree = os.path.realpath(t.root)       # watched as its main checkout, never a Crawler
        out.append(t)
    return out, skipped


def dispatcher(project_dir=None, session=None):
    """{"session", "root", "tree"} for the session running `spawn`: its id and the checkout its
    hooks run in (CLAUDE_PROJECT_DIR, which Claude Code exports to the session's Bash). None in
    a field means nothing named it."""
    from .util import caller_session, caller_tree, main_checkout
    project_dir = project_dir if project_dir is not None else os.environ.get("CLAUDE_PROJECT_DIR")
    root = tree = None
    if project_dir and os.path.isdir(project_dir):
        root = main_checkout(project_dir)
        tree = caller_tree(project_dir)
    return {"session": session if session is not None else (caller_session() or None),
            "root": os.path.realpath(root) if root else None,
            "tree": os.path.realpath(tree) if tree else None}


def wake_path(cfg, channel, who):
    """(True, what wakes the lead) or (False, why nothing will) — for a Crawler about to start in
    `cfg`'s campaign, dispatched by `who` (see `dispatcher`).

    READ, NOT PROVED. A room that opened carries the close message; a waker counts when its
    registration is in the dispatcher's project settings, it is enabled there, the dispatcher is
    not standing in a linked worktree (where it exits at once), and it can find this campaign —
    its own checkout's, or one the index names for a known session. Whether the harness fires
    the hook, and whether anybody is attached to that session, is not checked here."""
    from . import config as _config
    from .lease import _registration
    if channel:
        return True, "the Crawler's room %s: its close is announced there" % channel
    root = who.get("root")
    if not root:
        return False, ("no CLAUDE_PROJECT_DIR names the checkout your session's hooks run in, so "
                       "no Crawler waker can be said to watch this campaign")
    if who.get("tree") and who["tree"] != root:
        return False, ("your session's hooks run in a linked worktree (%s), where the Crawler "
                       "waker exits at once: a Crawler leading its own children hears them only "
                       "through a room or a waiter" % who["tree"])
    reg, _ = _registration([os.path.join(root, ".claude", n)
                            for n in ("settings.json", "settings.local.json")],
                           "Stop", "crawler-waker")
    if reg is None:
        return False, ("no settings file in %s/.claude could be read, so no Crawler waker "
                       "registration was found" % root)
    if not reg:
        return False, "no Crawler waker is registered in %s/.claude" % root
    try:
        rcfg = _config.load(start=root)
    except (Exception, SystemExit):                             # noqa: BLE001
        rcfg = None
    if rcfg is not None and not spec(rcfg)["enabled"]:
        return False, "the Crawler waker is disabled in %s (`crawler_waker.enabled`)" % root
    same = (os.path.realpath(cfg.root) == root and rcfg is not None
            and (rcfg.campaign or "") == (cfg.campaign or ""))
    if not same and not who.get("session"):
        return False, ("the Crawler waker in %s watches its own campaign, and with no session id "
                       "it cannot be told about this one" % root)
    return True, ("the Crawler waker registered in %s (the registration was read; that the "
                  "harness fires it was not checked)" % root)


def block_key(crawler, refused_at, stood_down):
    """One refusal of one Crawler. The journal's `crawler.blocked` and `waiting` carry both."""
    return "%s|%s|%s" % (crawler, refused_at, stood_down or "")


def outstanding(cfg, upto_seq=None):
    """Keys of the blocks the journal holds as still outstanding (latest transition = blocked)."""
    from . import events
    evs, _bad, _unreadable = events.read(cfg)
    latest = {}
    for ev in evs:
        if upto_seq is not None and (ev.get("seq") or 0) > upto_seq:
            break
        if ev.get("kind") in ("crawler.blocked", "crawler.unblocked") and ev.get("crawler"):
            latest[ev["crawler"]] = ev
    return {block_key(c, ev.get("since"), ev.get("stood_down"))
            for c, ev in latest.items() if ev.get("kind") == "crawler.blocked"}


def _journal_seq(cfg):
    from . import events
    return events._next_seq(cfg) - 1


def _transcript_mtime(cfg, entry):
    from .util import transcript_path
    p = transcript_path(cfg.abspath(entry.get("worktree")), entry.get("session"))
    try:
        return int(os.path.getmtime(p)) if p else None
    except OSError:
        return None


def _crawlers(cfg):
    from . import campaign
    try:
        return campaign.load(cfg).get("crawlers") or []
    except Exception:                                           # noqa: BLE001
        return []


def _where(cfg, foreign):
    """The prefix a printed command needs to run against `cfg` from the lead's own checkout."""
    if not foreign:
        return ""
    import shlex
    return "cd %s && SHOWRUNNER_CAMPAIGN=%s " % (shlex.quote(cfg.root),
                                                 shlex.quote(cfg.campaign or ""))


def wake_text(item, quiet_sec, cfg=None, foreign=False):
    leaf = item.get("leaf") or "?"
    where = _where(cfg, foreign) if cfg is not None else ""
    sr = "showrunner"
    if cfg is not None and foreign:
        try:
            from .brief import sr_bin
            sr = sr_bin(cfg)
        except Exception:                                       # noqa: BLE001
            pass
    camp = (" in %s (campaign %s)" % (cfg.root, cfg.campaign or "repo-wide")) if foreign else ""
    if item["kind"] == "closed":
        reason = item.get("reason") or ""
        what = "integrate it: `%s%s integrate --only %s`" % (where, sr, leaf) \
            if item.get("outcome") == "closed" else \
            "read why: `%s%s show %s` — a %s close has nothing to merge" % (
                where, sr, leaf, item.get("outcome"))
        return ("A Crawler finished (the Crawler waker rang).\n\n  Crawler %s CLOSED leaf %s%s "
                "(%s)%s\n\nReview it, then %s." % (
                    item.get("crawler"), leaf, camp, item.get("outcome"),
                    (": " + reason) if reason else "", what))
    if item["kind"] == "exited":
        return ("A Crawler exited without closing (the Crawler waker rang).\n\n  Crawler %s "
                "(leaf %s)%s EXITED WITHOUT CLOSING: %s.\n\n%s `%s%s resume %s`; look first: "
                "`%s%s show %s`." % (
                    item.get("crawler"), leaf, camp, item.get("why") or "no result line",
                    "It is retryable. Resume it:" if (item.get("ended") or {}).get("retryable")
                    else "Read its session.log, then resume it:", where, sr, leaf, where, sr,
                    leaf))
    if item["kind"] == "stalled":
        head = "Crawler %s (leaf %s) is STALLED: %s." % (item["crawler"], leaf, item["why"])
    elif item.get("stood_down") and item.get("alive") is False:
        # NOTHING IS LEFT TO MESSAGE: the remedy is to start it again or end the leaf.
        return ("A Crawler needs you (the Crawler waker rang).\n\n  Crawler %s (leaf %s)%s: %s\n\n"
                "Its process has exited, so a message reaches nobody: `%s%s resume %s`, or close "
                "the leaf. Look first: `%s%s show %s`." % (item["crawler"], leaf, camp,
                                                         item["why"], where, sr, leaf, where,
                                                         sr, leaf))
    elif item.get("stood_down"):
        head = ("Crawler %s (leaf %s): stood down after %s refusals, leaf still open. %s"
                % (item["crawler"], leaf, item["stood_down"], item["why"]))
    else:
        head = ("Crawler %s (leaf %s) is BLOCKED: %s. It has done no work since the refusal "
                "and stayed that way past the %ds quiet window (`crawler_waker.quiet_sec`), so it "
                "is not carrying on by itself." % (item["crawler"], leaf, item["why"], quiet_sec))
    return ("A Crawler needs you (the Crawler waker rang).\n\n  %s%s\n\nLook: `%s%s status`, "
            "`%s%s show %s`. It needs a message, not time." % (head, camp, where, sr, where, sr,
                                                              leaf))


def close_key(leaf, seq):
    return "closed|%s|%s" % (leaf, seq)


def _integrated(data, entry):
    if entry.get("state") == "integrated":
        return True
    return any(i.get("crawler") == entry.get("crawler") for i in data.get("integrated") or []
               if isinstance(i, dict))


def _close_reason(cfg, leaf):
    """The first line of the leaf's close reason, or "" when the graph cannot say."""
    try:
        from .graph import open_graph
        r = (open_graph(cfg, readonly=True).show(leaf) or {}).get("close_reason") or ""
    except (Exception, SystemExit):                             # noqa: BLE001
        return ""
    return (r.strip().splitlines() or [""])[0][:300]


def judge_closes(cfg, closes, data, rung, now_ts):
    """(closes to ring, the soonest time a settling close becomes due or None).

    `closes` are journal `leaf.closed` lines newer than the waker's start. A close rings when a
    Crawler entry names its leaf, that Crawler's branch is not integrated, its room did not
    announce it, and it has not been rung. A close whose entry is not `finished` yet is still
    settling (`finish` runs right after the journal line, and is what records the announcement);
    it is judged once finished, or after CLOSE_SETTLE_SEC whatever the entry says."""
    ring, due = [], None
    for ev in closes:
        leaf = ev.get("leaf")
        key = close_key(leaf, ev.get("seq"))
        if not leaf or key in rung:
            continue
        entries = [e for e in data.get("crawlers") or [] if e.get("leaf") == leaf]
        if not entries:
            continue                    # the lead's own leaf: it closed it, it knows
        entry = entries[-1]
        if _integrated(data, entry):
            continue
        settled_at = float(ev.get("ts") or now_ts) + CLOSE_SETTLE_SEC
        if entry.get("state") not in ("finished", "retired") and now_ts < settled_at:
            due = settled_at if due is None else min(due, settled_at)
            continue
        if entry.get("announced") is True:
            continue                    # the room carried it: that message is the wake
        ring.append({"kind": "closed", "key": key, "crawler": entry.get("crawler"),
                     "leaf": leaf, "outcome": ev.get("outcome") or "closed"})
    return ring, due


def judge(cfg, sp, detail, seen, rung, now_ts, mtimes):
    """(items to ring, the soonest time a pending block becomes due or None)."""
    ring, due = [], None
    for b in detail.get("blocked_crawlers") or []:
        key = block_key(b["crawler"], b.get("refused_at"), b.get("stood_down"))
        if b.get("refused_at") is None and b.get("watcher"):
            # A DEAD WATCHER WITH NO REFUSAL (#121) has no refusal time to tell one lapse from
            # the next, so the watcher's own identity does: a Crawler that re-parks on a new
            # waiter and loses that one too is a new block, not one already rung.
            key += "|watcher %s@%s" % (b["watcher"].get("pid"), b["watcher"].get("started"))
        if key in seen or key in rung:
            continue
        if b.get("stood_down") and b.get("alive") is False:
            ring.append(dict(b, kind="blocked", key=key))
            continue
        quiet_from = max(x for x in (b.get("refused_at"), mtimes.get(b["crawler"]), 0)
                         if x is not None)
        at = quiet_from + sp["quiet_sec"]
        if now_ts >= at:
            ring.append(dict(b, kind="blocked", key=key))
        else:
            due = at if due is None else min(due, at)
    for s in detail.get("stalled_crawlers") or []:
        key = "stalled|%s|%s" % (s["crawler"], mtimes.get(s["crawler"]))
        if key in seen or key in rung:
            continue
        ring.append(dict(s, kind="stalled", key=key))
    for x in detail.get("exited_crawlers") or []:
        # NEVER `seen` AT START: no turn-end gate judges an exit, so one that happened during the
        # lead's turn is still news. `rung` alone keeps it to one.
        if x.get("key") and x["key"] not in rung:
            ring.append(dict(x, kind="exited"))
    return ring, due


def _exit_candidate(entry, alive):
    """A `running` Crawler whose process is gone: the only entries `waiting` can list as exited.
    Asked so a waker's FIRST look judges an exit that happened before it started."""
    return bool(entry.get("pid")) and entry.get("state") == "running" and not alive


def _announce(cfg, data, ring):
    """Post each exited item in its Crawler's room. The items the room did NOT carry are left to
    ring; the room message is the wake for the rest."""
    from . import dispatch
    entries = {e.get("crawler"): e for e in data.get("crawlers") or []}
    left = []
    for i in ring:
        if i["kind"] == "exited" and entries.get(i.get("crawler")):
            ok, detail = dispatch.announce_exited(cfg, entries[i["crawler"]], i.get("ended") or {})
            i["announced"] = detail
            if ok:
                continue
        left.append(i)
    return left


def _ask(cfg):
    from . import campaign
    from .graph import open_graph
    return campaign.waiting(cfg, open_graph(cfg))[1]


def _cover(cfg, start, transcript, alive=None):
    """This waker's watch over the GitHub waker's rings, or None when there is none to watch."""
    from . import cover, waker
    if cover.window(cfg) is None or waker.spec(cfg) is None:
        return None
    return cover.Cover(cfg, "github-waker", "crawler-waker", start, transcript, alive=alive)


def _ring_cover(cfg, now_ts, text, host=None, started=None):
    """Record a cover ring as this waker's own, so a cover the host drops too is reported by
    `lostring` at SessionStart. Then it is rung."""
    from .util import file_lock
    from .waker import ring_host
    with file_lock(_path(cfg, STATE)):
        state = load_state(cfg)
        state["rings"] = ((state.get("rings") or []) + [dict({
            "at": int(now_ts), "at_f": round(now_ts, 3), "text": text,
            "events": ["cover"]}, **ring_host(host, started))])[-RINGS_KEEP:]
        _save_state(cfg, state)     # not `last_fired`: doctor reads that as a Crawler's ring
    return text


def _journal_size(cfg):
    try:
        return os.path.getsize(os.path.join(cfg.state_dir, "events.jsonl"))
    except OSError:
        return None


def _record(cfg):
    from . import campaign
    try:
        return campaign.load(cfg)
    except Exception:                                           # noqa: BLE001
        return {"crawlers": [], "integrated": []}


class _Watch(object):
    """One campaign this waker judges, and what it has learned about it since it started."""

    def __init__(self, cfg, foreign, start):
        from .graph import STALL_IDLE_SECONDS
        self.cfg, self.foreign = cfg, foreign
        self.base_seq = _journal_seq(cfg)
        # TAKEN AT START, not at the first poll: a close or block journalled between the two is
        # a change this waker must see, and a baseline taken after it would hide it.
        self.journal_size = _journal_size(cfg)
        self.seen = set()
        if not foreign:
            # SEEN AT THE TURN-END: every block the journal holds outstanding now, and every
            # stall that was already a stall. The lead's own turn-end ran the inert-Crawler gate
            # over them. A FOREIGN campaign's were judged by no gate of this session.
            self.seen = outstanding(cfg, self.base_seq)
            for e in _crawlers(cfg):
                m = _transcript_mtime(cfg, e)
                if m is not None and m <= start - STALL_IDLE_SECONDS:
                    self.seen.add("stalled|%s|%s" % (e.get("crawler"), m))
        self.asked = {}             # crawler -> (transcript mtime, alive) when last judged
        self.due = None
        self.closes = []            # `leaf.closed` lines journalled since start
        self.close_due = None
        # GALLEY: the `changed` mtime last read. Seeded from state, so a waker started after one
        # that already read this mtime makes no galley call until it moves again.
        self.galley_mtime = (load_state(cfg).get("galley") or {}).get("mtime")

        self._galley_live = None

    def galley_live(self):
        """Is there a dispatched, not-yet-integrated leaf whose galley events this waker owes?
        Answered ONCE per waker: leaves are dispatched in the lead's turns, and each turn-end
        starts a fresh waker, so re-reading the record every poll would buy nothing."""
        from . import galley
        if self._galley_live is None:
            if not galley.enabled(self.cfg) or galley.linked(self.cfg):
                self._galley_live = False
                return False
            data = _record(self.cfg)
            self._galley_live = bool(
                any(not _integrated(data, e) for e in data.get("crawlers") or []
                        if e.get("leaf")))
        return self._galley_live

    def galley_seed(self):
        """Take a token at the START when none is held, so the first batch after a Crawler's
        first round is read from here rather than lost to a token taken after it."""
        from . import galley
        if not self.galley_live():
            return
        path = _path(self.cfg, STATE)
        held = load_state(self.cfg).get("galley") or {}
        if held.get("token"):
            return
        new, err = galley.seed(self.cfg, held)
        if err:
            return                      # wake() seeds again on the first change, and says so
        new["mtime"] = galley.changed_mtime(self.cfg)
        with _locked([path]):
            state = load_state(self.cfg)
            if (state.get("galley") or {}).get("token"):
                return
            state["galley"] = new
            _save_state(self.cfg, state)
        self.galley_mtime = new["mtime"]

    def text(self, items, quiet_sec):
        for i in items:
            if i["kind"] == "closed" and "reason" not in i:
                i["reason"] = _close_reason(self.cfg, i["leaf"])
        return "\n\n".join(wake_text(i, quiet_sec, self.cfg, self.foreign) for i in items)


def _locked(paths):
    """Hold every lock in `paths`, in a fixed order, so two wakers locking the same pair from
    opposite ends never deadlock."""
    import contextlib
    from .util import file_lock
    stack = contextlib.ExitStack()
    for p in sorted(set(paths)):
        stack.enter_context(file_lock(p))
    return stack


def run(cfg, once=False, sleep=time.sleep, now=time.time, ask=None, transcript=None,
        host=None, session=None):
    """(exit code, text). 2 with a wake; 0 quiet; `once` reports what it would ring now.
    `transcript` is the session's, from the hook's stdin: cover reads it (see `cover`). `host`
    is the claude process this waker serves, checked as the GitHub waker checks it (`waker`).
    `session` is that session's id: with one, the campaigns it dispatched into are watched too
    (`dispatched_into`); without one, only this checkout's."""
    from .util import host_gone as gone
    from .waker import host_gone, ring_host
    ask = ask or _ask
    sp = spec(cfg)
    if in_linked_worktree(cfg):
        return 0, "crawler-waker: a linked worktree — the orchestrator's checkout watches"
    if not sp["enabled"]:
        return 0, "crawler-waker: disabled (`crawler_waker.enabled` is false)"
    from .util import host_record
    start = now()
    if not once:
        host = host or host_record()
        if gone(host):
            return host_gone(cfg, host, "crawler-waker", "at start", now())
    cfgs, _skipped = targets(cfg, session) if session else ([cfg], [])
    watches = [_Watch(c, i > 0, start) for i, c in enumerate(cfgs)]
    if not once:
        for w in watches:
            w.galley_seed()
    token = None if once else "%d:%r" % (os.getpid(), start)
    if token:
        _owner(cfg, token)
    owner = (_path(cfg, OWNER), token)
    deadline = start + sp["budget_sec"]
    watch = None if once else _cover(cfg, start, transcript, alive=lambda: not gone(host))
    idle = False
    first = True
    would, counts = [], [0, 0]
    while True:
        if not once and not first:
            sleep(sp["poll_sec"])
            if _owner(cfg) not in (None, token):
                return 0, ""
            if gone(host):
                return host_gone(cfg, host, "crawler-waker", "at a poll", now(), owner)
            text = watch.check(now()) if watch else None
            if watch and watch.host_gone:
                return host_gone(cfg, host, "crawler-waker", "before a cover ring", now(), owner)
            if text:
                return 2, _ring_cover(cfg, now(), text, host, start)
        first = False
        t = now()
        if idle:
            if t >= deadline:
                return 0, ""
            continue
        for w in watches:
            out = _poll(cfg, w, sp, t, once, ask, host, start, owner, would, counts)
            if out is not None:
                return out
            out = _poll_galley(cfg, w, t, once, host, start, owner, would)
            if out is not None:
                return out
        if once:
            if would:
                return 0, "would ring now:\n\n" + "\n\n".join(would)
            return 0, ("nothing to ring: %d blocked, %d stalled, all already seen or inside the "
                       "%ds quiet window" % (counts[0], counts[1], sp["quiet_sec"]))
        if t >= deadline:
            return 0, ""
        if all(w.due is None and w.close_due is None for w in watches) and not any(
                st[1] for w in watches for st in w.asked.values()) and not any(
                w.galley_live() for w in watches):
            # NOTHING LEFT TO BLOCK OR CLOSE: no Crawler is alive and none is pending. A spawn
            # happens in one of the lead's turns, and that turn's end starts a fresh waker. So
            # there is nothing to judge, but while a GitHub waker runs this one stays to COVER
            # its rings: it IDLES, a stat per poll and no campaign read, until replaced or out of
            # budget. With no GitHub waker there is nothing to cover, and it exits as it always
            # has.
            if watch is None:
                return 0, ""
            idle = True


def _poll(cfg, w, sp, t, once, ask, host, start, owner, would, counts):
    """Judge one watched campaign. A (code, text) to return from `run`, or None to go on."""
    from . import campaign
    from .util import host_gone as gone
    from .waker import host_gone, ring_host
    data = _record(w.cfg)
    entries = [e for e in data.get("crawlers") or [] if e.get("crawler")]
    mtimes, need = {}, once or (w.due is not None and t >= w.due)
    rung_now = None
    for e in entries:
        c = e["crawler"]
        m = _transcript_mtime(w.cfg, e)
        mtimes[c] = m
        alive = campaign.live(e)
        state = (m, alive)
        prev = w.asked.get(c)
        if alive and m is not None and t - m >= sp["quiet_sec"] and prev != state:
            need = True
        elif prev is not None and prev[1] and not alive:
            need = True                     # its process ended since the last look
        elif prev is None and _exit_candidate(e, alive):
            # DEAD BEFORE THIS WAKER STARTED, and not yet told (#125): one state read per dead
            # `running` entry at the first look, and a `waiting` call only for an untold exit.
            if rung_now is None:
                rung_now = set(load_state(w.cfg).get("rung") or [])
            if campaign.exit_key(e) not in rung_now:
                need = True
        w.asked.setdefault(c, state)
    size = _journal_size(w.cfg)
    judge_close = w.close_due is not None and t >= w.close_due
    if not once and size != w.journal_size:
        # ONE READ for both kinds, and only when the journal grew: a Crawler at work does not
        # write the journal, so this costs nothing per poll while one is working.
        from . import events
        new = [ev for ev in events.read(w.cfg, since_seq=w.base_seq)[0]
               if (ev.get("seq") or 0) > w.base_seq]
        if any(ev.get("kind") == "crawler.blocked" for ev in new):
            need = True
        known = {ev.get("seq") for ev in w.closes}
        fresh = [ev for ev in new if ev.get("kind") == "leaf.closed" and ev.get("seq") not in known]
        if fresh:
            w.closes += fresh
            judge_close = True
    w.journal_size = size
    if not (need or judge_close):
        return None
    detail = ask(w.cfg) if need else None
    if need:
        for e in entries:
            w.asked[e["crawler"]] = (mtimes.get(e["crawler"]), campaign.live(e))
    tpath, hpath = _path(w.cfg, STATE), _path(cfg, STATE)
    with _locked([tpath, hpath]):
        tstate = load_state(w.cfg)
        rung = set(tstate.get("rung") or [])
        ring = []
        if need:
            ring, w.due = judge(w.cfg, sp, detail, w.seen, rung, t, mtimes)
        if judge_close:
            cring, w.close_due = judge_closes(w.cfg, w.closes, data, rung, t)
            ring += cring
        if once:
            if ring:
                would.append(w.text(ring, sp["quiet_sec"]))
            if detail is not None:
                counts[0] += len(detail.get("blocked_crawlers") or [])
                counts[1] += len(detail.get("stalled_crawlers") or [])
            return None
        if not ring:
            return None
        if gone(host):
            ring = None                 # nobody to hear it: record nothing as rung
        else:
            # OLDEST DROPPED FIRST: insertion order, so the cap forgets the longest-rung keys.
            tstate["rung"] = list(dict.fromkeys(list(tstate.get("rung") or [])
                                                + [i["key"] for i in ring]))[-2000:]
            # AN EXIT IS TOLD IN ITS ROOM, under this lock so two wakers never both post it. What
            # the room carried is rung (recorded above) and is not rung a second time here.
            ring = _announce(w.cfg, data, ring)
            if not ring:
                _save_state(w.cfg, tstate)
                return None
            text = w.text(ring, sp["quiet_sec"])
            hstate = tstate if tpath == hpath else load_state(cfg)
            hstate["last_fired"] = int(t)
            hstate["last_crawlers"] = [i["crawler"] for i in ring]
            hstate["rings"] = ((hstate.get("rings") or []) + [dict({
                "at": int(t), "at_f": round(t, 3), "text": text,
                "events": [i["key"] for i in ring]}, **ring_host(host, start))])[-RINGS_KEEP:]
            _save_state(w.cfg, tstate)      # recorded FIRST: a wake re-sent is noise
            if hpath != tpath:
                _save_state(cfg, hstate)
            return 2, text
    return host_gone(cfg, host, "crawler-waker", "before ringing", t, owner)


def _poll_galley(cfg, w, t, once, host, start, owner, would):
    """Ring once per batch of galley events on this campaign's dispatched leaves.

    A STAT PER POLL while nothing changed: galley rewrites `<galley>/changed` on every change,
    and only when its mtime moves is `changes --since <token>` called. Galley runs OUTSIDE the
    state lock; the token is then swapped only if no other waker advanced it meanwhile.
    """
    from . import galley
    from .util import host_gone as gone
    from .waker import host_gone, ring_host
    if not w.galley_live():
        return None
    m = galley.changed_mtime(w.cfg)
    if m is None or m == w.galley_mtime:
        return None
    data = _record(w.cfg)
    leaves = sorted({e["leaf"] for e in data.get("crawlers") or [] if e.get("leaf")})
    before = load_state(w.cfg).get("galley") or {}
    lines, after = galley.wake(w.cfg, before, leaves)
    w.galley_mtime = m
    if once:
        if lines:
            would.append(galley.wake_text(lines))
        return None
    after = dict(after, mtime=m)
    tpath, hpath = _path(w.cfg, STATE), _path(cfg, STATE)
    with _locked([tpath, hpath]):
        tstate = load_state(w.cfg)
        if (tstate.get("galley") or {}).get("token") != before.get("token"):
            return None                 # another waker read this batch first
        if lines and gone(host):
            return host_gone(cfg, host, "crawler-waker", "before ringing", t, owner)
        tstate["galley"] = after
        if not lines:
            _save_state(w.cfg, tstate)
            return None
        text = galley.wake_text(lines)
        hstate = tstate if tpath == hpath else load_state(cfg)
        hstate["rings"] = ((hstate.get("rings") or []) + [dict({
            "at": int(t), "at_f": round(t, 3), "text": text,
            "events": ["galley"]}, **ring_host(host, start))])[-RINGS_KEEP:]
        _save_state(w.cfg, tstate)
        if hpath != tpath:
            _save_state(cfg, hstate)
        return 2, text
