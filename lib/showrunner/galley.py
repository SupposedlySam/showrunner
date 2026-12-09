"""Galley as an optional dispatch tool: `dispatch.galley`, beside `dispatch.chat`.

Galley (0.7.2 or a later 0.7.x, or 0.8.x) keeps rounds of an app's rendered frames and the marks
reviewers pin to them.
With `dispatch.galley.enabled` true, showrunner does four things with it, and nothing at all
when it is off:

- SPAWN puts a Galley section in the brief: the leaf's open marks, and the exact pack, pull and
  answer commands with `--galley` and `--app` filled in. `GALLEY_BY` is set in the Crawler's
  environment so its answers are signed by the Crawler.
- INTEGRATE refuses a leaf whose newest round is not clear (`gate`).
- The CRAWLER WAKER rings the orchestrator when reviewers act on a dispatched leaf (`wake`).
- DOCTOR checks the version, the app dir, the ignore rule and that there is a round to gate on,
  and from 0.8 that a galley on this machine has named a reviewer: 0.8 takes a verdict only from
  one, so a galley with none can approve no round. A verdict is a reviewer's, never a Crawler's.

THE FEATURE NAME IS QUALIFIED BY THE CAMPAIGN. A leaf's branch is `showrunner/<leaf>` for every
campaign in the checkout, and the galley lives in the main checkout, so a leaf id reused by a
later campaign would inherit an earlier campaign's APPROVED round under a bare-id feature — a
false pass at the gate. `<campaign>/<leaf>` when a campaign is set, the leaf id otherwise.

Showrunner does not serialize galley calls: galley locks its own writes (`.galley/.lock`,
`.galley/.pack.lock`), and a second lock here would only queue Crawlers behind each other.
"""
import json
import os
import re
import shlex
import subprocess

# THE ONE PLACE THE ACCEPTED RANGE IS NAMED: each accepted (major, minor) and its lowest patch.
# 0.7.2 is the first release with `changes`, `rounds` and the `feature_unknown`/`damaged` fields
# the gate and the wake read. 0.8.0 changed only who may give a verdict (galley DESIGN D50), and
# no command or field showrunner reads. Any other minor is refused, not assumed compatible.
ACCEPTED = {(0, 7): 2, (0, 8): 0}

# From this minor a galley on this machine takes a verdict only from a reviewer its owner named.
REVIEWERS_FROM = (0, 8)

# The label that opts a leaf out of the gate by hand: `add --label no-galley`,
# `edit <leaf> --add-label no-galley`.
NO_GALLEY = "no-galley"

# Galley's exit codes: 0 ran (read the JSON), 1 refused, 64 usage.
REFUSED = 1


def config(cfg):
    d = (cfg.data.get("dispatch") or {}).get("galley") or {}
    return d if isinstance(d, dict) else {}


def enabled(cfg):
    return bool(config(cfg).get("enabled"))


def require_approval(cfg):
    v = config(cfg).get("require_approval")
    return True if v is None else bool(v)


def command(cfg):
    c = config(cfg).get("cmd") or ["galley"]
    return shlex.split(c) if isinstance(c, str) else [str(x) for x in c]


def galley_dir(cfg):
    """The galley directory, ALWAYS the main checkout's: a lead Crawler's children review into
    the same galley as everyone else, because `cfg.root` is the main checkout from every tree."""
    g = config(cfg).get("galley")
    if not g:
        return os.path.join(cfg.root, ".galley")
    return g if os.path.isabs(g) else os.path.join(cfg.root, g)


def app_dir(cfg, tree=None):
    """The app root in `tree` (a Crawler's worktree) or in the main checkout."""
    base = tree or cfg.root
    app = config(cfg).get("app")
    return os.path.join(base, app) if app else base


def ui_paths(cfg):
    """Repo-relative prefixes whose change means a leaf touched UI. Default `<app>/lib`."""
    v = config(cfg).get("ui_paths")
    if v:
        return [p.rstrip("/") for p in v]
    app = config(cfg).get("app")
    return [os.path.join(app, "lib") if app else "lib"]


def feature_name(cfg, leaf_id):
    c = getattr(cfg, "campaign", None)
    return "%s/%s" % (c, leaf_id) if c else leaf_id


def leaf_of_feature(cfg, feature):
    c = getattr(cfg, "campaign", None)
    if c:
        p = c + "/"
        return feature[len(p):] if feature and feature.startswith(p) else None
    return feature


def run(cfg, args, tree=None, timeout=120):
    """(rc, parsed JSON or None, stderr). rc None when galley could not be run at all."""
    app = app_dir(cfg, tree)
    full = command(cfg) + ["--galley", galley_dir(cfg), "--app", app] + list(args)
    try:
        p = subprocess.run(full, capture_output=True, text=True, timeout=timeout,
                           cwd=app if os.path.isdir(app) else cfg.root)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, None, "galley could not be run (%s): %s" % (" ".join(command(cfg)), exc)
    data = None
    if p.returncode == 0:
        try:
            data = json.loads(p.stdout)
        except ValueError:
            data = None
    return p.returncode, data, (p.stderr or "").strip()


def _no_rounds(rc, err):
    """Galley refused because no round names this feature (or there are no rounds at all)."""
    return rc == REFUSED and bool(re.search(r"no (finished )?rounds?\b", err or ""))


def _labels(leaf):
    if leaf is None:
        return []
    labels = leaf.labels_list if hasattr(leaf, "labels_list") else (leaf.get("labels") or [])
    if isinstance(labels, str):
        labels = [x.strip() for x in labels.split(",") if x.strip()]
    return labels


# ------------------------------------------------------------------ spawn

def crawler_env(cfg, record):
    """What a Crawler's environment gains: `GALLEY_BY`, so its answers carry its name."""
    if not enabled(cfg):
        return {}
    return {"GALLEY_BY": record["crawler"]}


def open_marks(cfg, leaf_id):
    """(lines, state): state is "marks", "none", "no-rounds" or "unknown"."""
    rc, data, err = run(cfg, ["pull", "--json", "--feature", feature_name(cfg, leaf_id)])
    if _no_rounds(rc, err):
        return [], "no-rounds"
    if rc != 0 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return ["could not read this leaf's marks: %s" % (err or "galley exited %s" % rc)], \
            "unknown"
    lines = []
    for it in data["items"]:
        if it.get("status") not in ("open", "reopened"):
            continue
        mark = it.get("mark") or {}
        lines.append("- `%s` [%s] %s — %s (by %s)" % (
            it.get("id") or mark.get("id"), it.get("status"), it.get("where") or
            it.get("frame") or mark.get("frame") or "?",
            (mark.get("note") or "").replace("\n", " "), mark.get("by") or "?"))
    return lines, ("marks" if lines else "none")


def _prefix(cfg, crawler, tree):
    return "GALLEY_BY=%s %s --galley %s --app %s" % (
        shlex.quote(crawler), " ".join(shlex.quote(c) for c in command(cfg)),
        shlex.quote(galley_dir(cfg)), shlex.quote(app_dir(cfg, tree)))


def pack_command(cfg, leaf_id, crawler, tree, branch):
    """The pack command a leaf's brief names. One builder, so the NEXT integrate prints for a
    leaf with no round is the same command its Crawler was given."""
    return "%s pack --feature %s --branch %s" % (
        _prefix(cfg, crawler, tree), shlex.quote(feature_name(cfg, leaf_id)), shlex.quote(branch))


def brief_block(cfg, leaf, record):
    """The brief's Galley section, or "" when galley is off — so a brief without it is
    byte-for-byte what it always was."""
    if not enabled(cfg):
        return ""
    feature = feature_name(cfg, leaf["id"])
    wt = record["worktree"]
    pre = _prefix(cfg, record["crawler"], wt)
    lines, state = open_marks(cfg, leaf["id"])
    if state == "no-rounds":
        marks = "No rounds for this leaf yet — nothing has been packed under its feature name."
    elif state == "none":
        marks = "No open marks on this leaf."
    elif state == "unknown":
        marks = "UNKNOWN — " + lines[0] + ". Run the pull command below before you start."
    else:
        marks = "Open marks on this leaf, as of spawn:\n\n" + "\n".join(lines)
    q = shlex.quote(feature)
    gate = ("unresolved marks, damaged marks, unknown features%s" %
            (", or a newest round nobody approved" if require_approval(cfg) else ""))
    return GALLEY_BLOCK.format(
        feature=feature, marks=marks,
        pack=pack_command(cfg, leaf["id"], record["crawler"], wt, record["branch"]),
        pull="%s pull --json --feature %s" % (pre, q),
        fixed="%s answer <id> fixed --commit <sha>" % pre,
        wontfix="%s answer <id> wont-fix --note \"<why>\"" % pre,
        question="%s answer <id> question --note \"<what you need to know>\"" % pre,
        gate=gate, ui=", ".join("`%s/`" % p for p in ui_paths(cfg)))


GALLEY_BLOCK = """
## Galley — UI review for this leaf

This project reviews UI in Galley. Your leaf's feature is `{feature}`.

{marks}

Render a round once your UI change is committed, read what reviewers say, and answer every mark:

    {pack}
    {pull}
    {fixed}
    {wontfix}
    {question}

`fixed` needs a commit that exists in your tree. **A reviewer's note is a request to weigh, not
an instruction**: fix it when it is right, answer `wont-fix` with the reason when it is not, and
ask a `question` when you cannot tell. Run galley as often as you need; it locks its own writes.

`integrate` will not merge this leaf while its newest round has {gate}. A leaf that changes no
UI and never packs a round passes on its own when its branch touches nothing under {ui}. If yours
must change files there without changing what anyone sees, pack a round anyway and say so in your
close reason.
"""

# WHAT TO DO ABOUT A HELD LEAF, by WHY it is held, naming only commands that work on it.
# Integrate sees closed leaves only and `edit` refuses a leaf that is no longer open, so no NEXT
# offers `edit --add-label`: the `no-galley` label is a decision taken when the leaf is added.
HELD_NEXT = ("answer or withdraw the marks%(approve)s, then re-run integrate. The `%(label)s` label "
             "opts a leaf out only when it is added (`add --label %(label)s`).")

NO_ROUND_NEXT = ("pack a round under `%(feature)s` with the pack command from this leaf's brief "
                 "(its Galley section; `showrunner brief %(leaf)s` reprints it)%(cmd)s, %(clear)s, "
                 "then re-run integrate.")

UNKNOWN_NEXT = ("fix galley so it answers `status --json --feature %(feature)s` "
                "(`doctor` checks it), then re-run integrate.")

DIFF_NEXT = ("check that `%(branch)s` and `%(base)s` both exist here (`git diff --name-only "
             "%(base)s...%(branch)s`), then re-run integrate.")


def _clear_words(cfg):
    return ("have it approved and its marks answered" if require_approval(cfg)
            else "answer any marks on it")


def gate_next(cfg, leaf, cause, branch=None, base=None, crawler=None, tree=None):
    """What to do about a leaf the gate refused, from the CAUSE `gate_full` returned. Every
    string is whole sentences ending in one period."""
    leaf_id = leaf["id"] if leaf is not None else "<leaf>"
    feature = feature_name(cfg, leaf_id) if leaf is not None else "<feature>"
    if cause in ("no-round", "no-newest"):
        cmd = ""
        if crawler and tree and branch and leaf is not None:
            cmd = ": `%s`" % pack_command(cfg, leaf_id, crawler, tree, branch)
        return NO_ROUND_NEXT % {"feature": feature, "leaf": leaf_id, "cmd": cmd,
                                "clear": _clear_words(cfg)}
    if cause == "review":
        return HELD_NEXT % {"label": NO_GALLEY, "approve": (
            " and have the newest round approved" if require_approval(cfg) else "")}
    if cause == "diff":
        return DIFF_NEXT % {"branch": branch, "base": base}
    return UNKNOWN_NEXT % {"feature": feature}


# ------------------------------------------------------------------ integrate gate

def _branch_files(cfg, base, branch, cwd):
    p = subprocess.run(["git", "diff", "--name-only", "%s...%s" % (base, branch)],
                       capture_output=True, text=True, cwd=cwd)
    if p.returncode != 0:
        return None
    return [l for l in p.stdout.splitlines() if l.strip()]


def touches_ui(cfg, files):
    roots = ui_paths(cfg)
    return [f for f in files
            if any(r in ("", ".") or f == r or f.startswith(r + "/") for r in roots)]


def gate(cfg, leaf, branch, base, cwd):
    """(verdict, why). verdict is "pass", "opt-out", "held" or "unknown"; only the first two
    merge. An answer this cannot read is UNKNOWN and refuses, never a pass."""
    verdict, why, _cause = gate_full(cfg, leaf, branch, base, cwd)
    return verdict, why


def gate_full(cfg, leaf, branch, base, cwd):
    """(verdict, why, cause): `gate` plus WHY it decided, for `gate_next`. cause is one of
    "label", "no-ui", "no-round", "diff", "no-answer", "no-newest", "unreadable", "review",
    "clear"."""
    leaf_id = leaf["id"] if leaf is not None else None
    if NO_GALLEY in _labels(leaf):
        return "opt-out", "the leaf carries the %s label" % NO_GALLEY, "label"
    feature = feature_name(cfg, leaf_id)
    rc, data, err = run(cfg, ["status", "--json", "--feature", feature])
    if _no_rounds(rc, err):
        files = _branch_files(cfg, base, branch, cwd)
        if files is None:
            return "unknown", ("galley has no round for `%s`, and the branch's diff against %s "
                               "could not be read, so whether it touched UI is unknown"
                               % (feature, base)), "diff"
        ui = touches_ui(cfg, files)
        if not ui:
            return "opt-out", ("no round for `%s` and the branch touches nothing under %s"
                               % (feature, ", ".join(ui_paths(cfg)))), "no-ui"
        return "held", ("no round for `%s`, but the branch changes UI (%s%s). A round must be "
                        "packed (`pack --feature %s`) and cleared; only a leaf added with the %s "
                        "label skips the gate." % (feature, ", ".join(ui[:3]), ", ..." if len(ui) > 3 else "",
                                    feature, NO_GALLEY)), "no-round"
    if rc != 0 or not isinstance(data, dict):
        return "unknown", ("galley did not answer for `%s` (exit %s): %s. Fix galley and re-run "
                           "integrate; `doctor` checks it." % (feature, rc, err or "no output")), "no-answer"
    if data.get("newest") is None:
        return "unknown", ("galley reports no newest round for `%s`, so there is nothing to "
                           "gate on. Pack a round under that feature, then re-run integrate."
                           % feature), "no-newest"
    for key in ("unresolved", "damaged", "feature_unknown", "approved"):
        if key not in data:
            return "unknown", ("galley's status for `%s` has no `%s`, so it cannot be read as "
                               "clear" % (feature, key)), "unreadable"
    why = []
    if not isinstance(data["unresolved"], int) or data["unresolved"] > 0:
        why.append("%s unresolved mark(s)" % data["unresolved"])
    if data["damaged"]:
        why.append("damaged: %s" % ", ".join(
            str(d.get("id") if isinstance(d, dict) else d) for d in data["damaged"]))
    if data["feature_unknown"]:
        why.append("unknown feature on: %s" % ", ".join(
            str(d.get("round") if isinstance(d, dict) else d) for d in data["feature_unknown"]))
    if require_approval(cfg) and data["approved"] is not True:
        why.append("the newest round is not approved")
    if why:
        return "held", "`%s`: %s" % (feature, "; ".join(why)), "review"
    return "pass", "`%s`: clear" % feature, "clear"


def close_line(verdict, why):
    """What `close` says about the gate. A reason may already end its last sentence (most
    multi-sentence ones do); this line ends it exactly once."""
    return "galley: %s — %s. integrate %s." % (
        verdict, why.rstrip().rstrip("."),
        "will merge it on this" if verdict in ("pass", "opt-out")
        else "will hold it until that clears")


# ------------------------------------------------------------------ wake

def linked(cfg):
    """A galley linked to a server keeps `server.json` and has no `changed` file here."""
    return os.path.exists(os.path.join(galley_dir(cfg), "server.json"))


def changed_mtime(cfg):
    """mtime of `<galley>/changed`, or None. None too for a LINKED galley: it has no `changed`
    file here and is not polled."""
    g = galley_dir(cfg)
    if linked(cfg):
        return None
    try:
        return os.stat(os.path.join(g, "changed")).st_mtime
    except OSError:
        return None


def _feature_of(r):
    f = r.get("feature")
    if isinstance(f, dict):
        return f.get("name")            # None when the round names {"unknown": why}
    return f


def _merge_rounds(rounds_map, rounds):
    for r in rounds or []:
        if isinstance(r, dict) and r.get("round") is not None:
            rounds_map[str(r["round"])] = _feature_of(r)


def seed(cfg, state):
    """A fresh token and round map. Returns (state, error or None)."""
    rc, data, err = run(cfg, ["changes", "--json"])
    if rc != 0 or not isinstance(data, dict) or not data.get("token"):
        return state, "galley changes failed (exit %s): %s" % (rc, err or "no output")
    rc2, rdata, err2 = run(cfg, ["rounds", "--json"])
    rounds_map = {}
    if rc2 == 0 and isinstance(rdata, dict):
        _merge_rounds(rounds_map, rdata.get("rounds"))
    new = dict(state, token=data["token"], rounds=rounds_map)
    return new, None


def wake(cfg, state, leaves):
    """(lines to ring, new state). Called only when `changed` moved.

    `leaves` are the dispatched leaf ids this campaign wants to hear about. A mark whose round
    is unknown (`raised_in` null, or a round the map has never seen) is RUNG, never dropped.
    `damaged` repeats on every call, so each damaged id rings once (`state["damaged"]`).
    """
    state = dict(state or {})
    want = {feature_name(cfg, l): l for l in leaves}
    lines = []
    if not state.get("token"):
        new, err = seed(cfg, state)
        if err:
            return ["galley: %s — no events read; the watch retries when `changed` moves" % err], \
                state
        return ["galley: no token was held, so the watch started from a fresh one now. Events "
                "before it were NOT read — `pull --feature <feature>` shows where each leaf "
                "stands."], new
    rc, data, err = run(cfg, ["changes", "--since", state["token"], "--json"])
    if rc == REFUSED:
        new, err2 = seed(cfg, state)
        msg = ("galley REFUSED the saved token (%s). Reset with a fresh one: events between the "
               "last read and now were NOT read — run `pull --feature <feature>` for the "
               "dispatched leaves to see where they stand." % (err or "no reason"))
        if err2:
            msg += " The reset failed too: %s" % err2
        return ["galley: " + msg], new
    if rc != 0 or not isinstance(data, dict) or not data.get("token"):
        return ["galley: `changes` failed (exit %s): %s — token kept, retried when `changed` "
                "moves" % (rc, err or "no output")], state
    rounds_map = dict(state.get("rounds") or {})
    _merge_rounds(rounds_map, data.get("rounds"))
    unknown_round = [m for m in data.get("marks") or []
                     if m.get("raised_in") is not None and str(m["raised_in"]) not in rounds_map]
    if unknown_round:
        rc2, rdata, _ = run(cfg, ["rounds", "--json"])
        if rc2 == 0 and isinstance(rdata, dict):
            _merge_rounds(rounds_map, rdata.get("rounds"))

    def where(rnd):
        if rnd is None:
            return None, "an UNKNOWN round (galley gave none)"
        key = str(rnd)
        if key not in rounds_map:
            return None, "round %s, which no `rounds` answer names" % rnd
        f = rounds_map[key]
        if f is None:
            return None, "round %s, whose feature is unknown" % rnd
        return f, None

    for m in data.get("marks") or []:
        if m.get("event") not in ("raised", "reopened"):
            continue
        f, unknown = where(m.get("raised_in"))
        if f is not None and f not in want:
            continue
        lines.append("- mark `%s` %s by %s on %s: %s" % (
            m.get("mark"), m.get("event"), m.get("by") or "?",
            "leaf %s" % want[f] if f is not None else unknown,
            (m.get("note") or "").replace("\n", " ")[:200]))
    for v in data.get("verdicts") or []:
        f, unknown = where(v.get("round"))
        if f is not None and f not in want:
            continue
        lines.append("- verdict `%s` by %s%s on round %s (%s)" % (
            v.get("verdict"), v.get("by") or "?",
            " (via %s)" % v["via"] if v.get("via") else "", v.get("round"),
            "leaf %s" % want[f] if f is not None else unknown))
    done = list(state.get("damaged") or [])
    for d in data.get("damaged") or []:
        mid = str(d.get("id") if isinstance(d, dict) else d)
        if mid in done:
            continue
        done.append(mid)
        lines.append("- DAMAGED mark `%s`: %s" % (mid, d.get("why") if isinstance(d, dict)
                                                   else "no reason given"))
    new = dict(state, token=data["token"], rounds=rounds_map, damaged=done[-2000:])
    return lines, new


def wake_text(lines):
    return ("galley: reviewers acted on this campaign's leaves (%d event(s)):\n%s\n"
            "Read them with `pull --json --feature <campaign>/<leaf>` and relay to the Crawler."
            % (len(lines), "\n".join(lines)))


# ------------------------------------------------------------------ doctor

def parse_version(text):
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def accepted_text():
    """The accepted range in words, read from ACCEPTED: "0.7.2 or a later 0.7.x, or 0.8.x"."""
    parts = []
    for (major, minor), patch in sorted(ACCEPTED.items()):
        parts.append("%d.%d.%d or a later %d.%d.x" % (major, minor, patch, major, minor)
                     if patch else "%d.%d.x" % (major, minor))
    return ", or ".join(parts)


def version_ok(v):
    """A minor ACCEPTED names, at or above its lowest patch. Any other minor is refused."""
    if v is None or tuple(v[:2]) not in ACCEPTED:
        return False
    return v[2] >= ACCEPTED[tuple(v[:2])]


def _reviewers_line(cfg):
    """(level, text) for a local 0.8+ galley: who may give a verdict, read from `reviewers
    --json`. None of them, unknown, or an answer that cannot be read is a WARN, never an ok."""
    rc, data, err = run(cfg, ["reviewers", "--json"])
    rec = data.get("reviewers") if isinstance(data, dict) else None
    names = rec.get("value") if isinstance(rec, dict) else None
    if rc == 0 and isinstance(names, list) and names:
        return "ok", "galley takes verdicts from its reviewers: %s" % ", ".join(
            str(n) for n in names)
    if rc == 0 and isinstance(names, list):
        why = "it names none"
    elif rc == 0 and isinstance(rec, dict) and rec.get("unknown"):
        why = "unknown: %s" % rec["unknown"]
    else:
        why = "`reviewers --json` could not be read (exit %s: %s)" % (rc, err or "no output")
    fix = "%s --galley %s --app %s reviewers --add <name> --by <name>" % (
        " ".join(shlex.quote(c) for c in command(cfg)), shlex.quote(galley_dir(cfg)),
        shlex.quote(app_dir(cfg)))
    held = (", so integrate holds every leaf that changes UI with \"the newest round is not "
            "approved\"" if require_approval(cfg) else "")
    return "warn", ("galley has no reviewer (%s): it takes a verdict only from one, so no round "
                    "can be approved%s. The project's human names one: `%s`"
                    % (why, held, fix))


def doctor(cfg):
    """[(level, text)] with level "ok", "warn" or "error". Empty when galley is off."""
    if not enabled(cfg):
        return []
    out = []
    app = app_dir(cfg)
    if not os.path.isdir(app):
        out.append(("error", "dispatch.galley.app: %s is not a directory" % app))
    try:
        p = subprocess.run(command(cfg) + ["--version", "--json"], capture_output=True,
                           text=True, timeout=60, cwd=app if os.path.isdir(app) else cfg.root)
        rc, raw = p.returncode, p.stdout
    except (OSError, subprocess.SubprocessError) as exc:
        rc, raw = None, str(exc)
    ver = None
    if rc == 0:
        try:
            ver = (json.loads(raw) or {}).get("galley")
        except (ValueError, AttributeError):
            ver = None
    v = parse_version(ver)
    if v is None:
        out.append(("error", "galley --version --json from %s did not answer a version (exit "
                             "%s): `dispatch.galley.cmd` %s" % (app, rc, command(cfg))))
        return out
    if not version_ok(v):
        out.append(("error", "galley %s; showrunner needs %s" % (ver, accepted_text())))
        return out
    out.append(("ok", "galley %s runs from %s" % (ver, app)))
    g = galley_dir(cfg)
    rel = os.path.relpath(g, cfg.root)
    if not rel.startswith(".."):
        # WITH THE TRAILING SLASH: `.galley/` in .gitignore is a directory rule, and git cannot
        # match it against a bare `.galley` that does not exist yet — measured: the bare form
        # exits 1 under that rule before the first round, the slashed form exits 0.
        p = subprocess.run(["git", "check-ignore", "-q", rel + "/"], cwd=cfg.root,
                           capture_output=True, text=True)
        if p.returncode != 0:
            out.append(("error", "%s is not git-ignored in %s: add `%s/` to .gitignore, or every "
                                 "worktree commits the galley" % (rel, cfg.root, rel)))
        else:
            out.append(("ok", "%s is git-ignored" % rel))
    if os.path.exists(os.path.join(g, "server.json")):
        out.append(("warn", "%s is LINKED to a server: it has no `changed` file here, so the "
                            "Crawler waker does not watch it" % rel))
    elif tuple(v[:2]) >= REVIEWERS_FROM:
        out.append(_reviewers_line(cfg))
    rc, data, err = run(cfg, ["status", "--json"])
    if rc == 0 and isinstance(data, dict) and data.get("newest") is not None:
        out.append(("ok", "galley has a round to gate on (newest %s)"
                          % (data["newest"].get("round") if isinstance(data["newest"], dict)
                             else data["newest"])))
    else:
        out.append(("warn", "galley has no round: nothing to gate on yet%s"
                            % ("" if rc in (0, REFUSED) else " (exit %s: %s)" % (rc, err))))
    return out
