"""The gates: proof-of-done, stop, no-new-failures, and integration provenance.

Lifted out of `prototype/br_gate.sh`, which welded both gates to one machine and one repo
(`$HOME/.cargo/bin`, `$HOME/development/drops/.beads/beads.db`) and parsed JSON with
`sed` and `grep`. The gates themselves were sound in shape and survive; three things
changed (issue #6).

**The DB path and toolchain are config**, not a `$HOME`-relative default.

**`close-gate` records its proof and checks freshness.** Existence is not relevance —
`[ -s "$proof" ]` passes for any non-empty file in the repo, including one with nothing to
do with the leaf; the prototype's own demo closes a throwaway issue by citing
`./device_lane.sh`. That limit cannot be closed by a string check, so the answer is the
honest one: record the proof in the close so a reviewer can judge it later, and refuse an
artifact that predates the claim — an artifact older than the work is evidence about
something else.

**The stop gate parses JSON as JSON.** The `sed`/`grep` version turned into a no-op that
reported success the moment br's field order or whitespace changed — the failure mode
where a gate stops gating and nothing says so.

And the criterion is **no *new* failures versus a recorded baseline**, never "all green".
A repo with pre-existing failures cannot satisfy "all green", so that version of the gate
gets switched off on contact with a real codebase.
"""

import json
import os
import re
import time

from .util import Refused, die, git, git_names, now, rel, resolve_from_caller, run

DEFAULT_FAILURE_PATTERN = (
    r"^(?:FAILED|FAIL|ERROR|E\s)\b.*|"
    r"^\s*(?:✗|×)\s+.*|"
    r"^.*\b(?:assertion failed|AssertionError|Traceback \(most recent call last\))\b.*$"
)


# --------------------------------------------------------------- close gate
PREMISE_VERDICTS = ("holds", "partial", "refuted", "unverifiable")
# The note a waived --matches check returns. `close` prints it loudly rather than dimmed.
MATCHES_WAIVED_NOTE = "MATCHES CHECK WAIVED"


def close_gate(cfg, graph, leaf_id, proof, reason, refuted=False, evidence=None,
               stale_proof_reason=None, premise=None, premise_read=None, unreachable=False,
               matches_waived=None):
    """Refuse to close unless a real, non-empty artifact is named. Returns (leaf, notes).

    `refuted` is a **first-class successful outcome**, not a failure: a run that correctly
    declines to build something has produced real value, and if the only shapes available
    are done/failed the incentive is to build something (issue #12). It still costs a
    citation — the file checked against — because "the premise does not hold" is itself an
    assertion about external reality.

    The **premise verdict is a required field**, not an optional aside (issue #12). Of 14
    issues in one real run, three had premises that did not survive contact with the
    codebase, and two of those three were volunteered rather than asked for. A Crawler
    that quietly implements a fix for a bug that is not there is indistinguishable from
    one that did the work — same commit, same green tests, same satisfied proof gate —
    because the gate checks that work *happened*, not that it was *needed*. Making the
    verdict a required argument is the difference between a check and a hope.
    """
    leaf = graph.show(leaf_id)

    # UNREACHABLE IS ORTHOGONAL TO THE PREMISE, not another value of it (#55). The case that
    # produced this had a premise that was true in every word -- a colour matrix genuinely
    # malformed, measured before briefing -- attached to a preset an allowlist two directories
    # away had dropped five months earlier. Premise HOLDS; nothing reaches the code. Folding
    # that into `refuted` would say the analysis was wrong when it was right, and folding it
    # into `holds` alone leaves "done" as the only close available -- which is the one a Crawler
    # will pick, producing a real commit with real tests for work that changes nothing a user
    # can see. Both existing outcomes are wrong, so this is a third.
    if refuted and not premise:
        premise = "refuted"
    if unreachable and not premise:
        premise = "holds"
    if premise not in PREMISE_VERDICTS:
        raise Refused(
            "REFUSED to close %s: --premise is required and must be one of %s."
            % (leaf_id, "/".join(PREMISE_VERDICTS)),
            hint="Did the issue's premise survive contact with the code? Say so, and cite the "
                 "file you checked it against:\n"
                 "  --premise holds --premise-read <path you verified against>\n"
                 "A fix for a bug that is not there looks exactly like a fix for one that is.")
    if unreachable and not evidence:
        raise Refused(
            "REFUSED to close %s: --unreachable must name the file that shows nothing reaches "
            "this code." % leaf_id,
            hint="The allowlist that omits the value, the caller that supplies the parameter "
                 "gating it, or the enumeration you walked. 'Nothing calls this' is a claim "
                 "about files this leaf never pointed you at, which is why it costs a citation.")
    if not premise_read and not ((refuted or unreachable) and evidence):
        raise Refused(
            "REFUSED to close %s: --premise-read must name the real file you checked the "
            "premise against." % leaf_id,
            hint="An unsourced premise verdict is the same wish as an unsourced 'done'.")
    if premise_read:
        pr, pr_root = resolve_from_caller(cfg, premise_read)
        if not os.path.exists(pr):
            raise Refused("REFUSED to close %s: --premise-read names a path that does not "
                          "exist: %s%s" % (leaf_id, premise_read, _looked_in(pr_root)))
    # Unreachable costs a citation for the same reason refuted does: "nothing calls this" is an
    # assertion about code the Crawler was NOT pointed at, and it is the claim most likely to be
    # made from a quick look. The artifact is the allowlist, the caller, or the enumeration that
    # shows the gap.
    artifact = evidence if (refuted or unreachable) else proof
    label = "--evidence" if (refuted or unreachable) else "--proof"

    if not artifact:
        raise Refused(
            "REFUSED to close %s: %s must name a real, non-empty artifact." % (leaf_id, label),
            hint="Name the test / golden / commit / file that proves it. 'Done' in prose is a wish."
            if not refuted else
            "Name the file you checked the premise against. A refutation is an assertion too.")

    path, art_root = resolve_from_caller(cfg, artifact)
    if not os.path.exists(path):
        raise Refused("REFUSED to close %s: %s names a path that does not exist: %s%s"
                      % (leaf_id, label, artifact, _looked_in(art_root)))
    if os.path.isfile(path) and os.path.getsize(path) == 0:
        raise Refused("REFUSED to close %s: %s names an empty file: %s" % (leaf_id, label, artifact))

    notes = []
    # Freshness applies to a PROOF and only to a proof. A proof is an artifact the work
    # produced, so one older than the claim is evidence about something else. Evidence for a
    # REFUTATION is the opposite kind of thing: it is the pre-existing source you read to
    # discover the premise does not hold, and it is *supposed* to predate the work. Demanding
    # it be newer would make the honest outcome the hard one to record — which is exactly
    # backwards, since "premise refuted" is the outcome this design wants to be cheap.
    claim_ts = 0 if refuted else (leaf.get("claim_ts") or 0)
    if claim_ts:
        try:
            mtime = int(os.path.getmtime(path))
        except OSError:
            mtime = 0
        if mtime and mtime < claim_ts:
            if not stale_proof_reason:
                raise Refused(
                    "REFUSED to close %s: %s (%s) has not changed since before the leaf was "
                    "claimed (artifact %s, claim %s). An artifact older than the work is "
                    "evidence about something else. Read from %s."
                    % (leaf_id, label, artifact, _ts(mtime), _ts(claim_ts), path),
                    hint="If a pre-existing artifact genuinely is the proof (e.g. a test that "
                         "already covered this and now passes for a new reason), say why:\n"
                         "  --stale-proof-reason \"<why this older file proves this work>\"\n"
                         "It is recorded in the close, not waved through.")
            notes.append("proof predates the claim; accepted with reason: %s" % stale_proof_reason)

    matched = _matches_gate(cfg, leaf, leaf_id, refuted or unreachable, matches_waived, notes)

    outcome = "refuted" if refuted else ("unreachable" if unreachable else "closed")
    full_reason = reason or ("premise refuted" if refuted else "done")
    full_reason += " [premise: %s%s]" % (premise, "" if not premise_read else " vs %s" % premise_read)
    if stale_proof_reason:
        full_reason += " [stale-proof accepted: %s]" % stale_proof_reason
    if matched:
        full_reason += " [%s]" % matched
    if premise in ("partial", "refuted"):
        notes.append(
            "premise recorded as %r — this is a first-class outcome, not a failure. A run that "
            "correctly declines to build something has produced real value." % premise)

    graph.close(leaf_id, outcome, rel(path, cfg.root), full_reason)

    if unreachable:
        notes.append(
            "CLOSED UNREACHABLE: the premise held and nothing reaches the code. This is neither "
            "done nor refuted, and recording it as either loses the finding — 'done' claims a "
            "user-visible change that does not exist, 'refuted' says the analysis was wrong "
            "when it was right. What is now known is that the code is dead, which is worth more "
            "than the fix would have been.")

    # INV6: say what the guard does not catch, in the guard itself.
    notes.append(
        "NOT CHECKED: that this artifact is *about* this leaf. Existence and freshness are "
        "checkable; relevance is not. The proof is recorded on the close so a reviewer can "
        "judge it later — that is the boundary, stated rather than papered over.")
    return graph.show(leaf_id), notes


def _matches_gate(cfg, leaf, leaf_id, not_done, waived, notes):
    """The `--matches` check (see matches.py). Returns the text recorded on the close, or "".

    A leaf with no --matches is untouched, and so is a refuted or unreachable close: neither
    claims code was written, so there is no diff to share anything. A waiver skips the diff and
    is recorded instead; an unreadable diff REFUSES, because "could not look" is not "shared".
    `--leave-children` does not waive it: the check reads the branch as it stands, without
    whatever the children have not merged into it.
    """
    values = leaf.matches_list
    if not values:
        if waived:
            raise Refused("REFUSED to close %s: --matches-waived waives nothing — the leaf was "
                          "not added with --matches." % leaf_id,
                          hint="Drop --matches-waived. A waiver recorded on a leaf with nothing "
                               "to waive reads later as a check that was skipped.")
        return ""
    if not_done:
        return ""
    if waived:
        notes.append("%s for %s: %s" % (MATCHES_WAIVED_NOTE, ", ".join(values), waived))
        return "matches waived: %s" % waived
    from . import matches
    base, branch, cwd = matches.leaf_range(cfg, leaf_id)
    result = matches.check(values, base, branch, cwd)
    if result is None:
        raise Refused("REFUSED to close %s: the leaf has --matches (%s) and its diff %s...%s "
                      "could not be read, so whether it shares code is unknown."
                      % (leaf_id, ", ".join(values), base, branch), hint=matches.HINT)
    if result["failed"]:
        raise Refused(matches.refusal(leaf_id, result), hint=matches.HINT)
    shared = ", ".join("%s (%s: %s)" % (v, k, t) for v, (k, t) in result["passed"].items())
    notes.append("--matches: the diff shares code with %s. Text-level and approximate: this "
                 "found contact, it did not judge the design." % shared)
    return "matches: %s" % shared


def _looked_in(root):
    """The tree a relative path was resolved against, or nothing for an absolute one.

    Said in the refusal because the failure it replaces was undiagnosable from the outside: the
    gate named a path the caller recognised and a verdict about a file it had never seen.
    """
    return "" if not root else " (resolved against %s — pass an absolute path to override)" % root


def _ts(epoch):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


# ---------------------------------------------------------------- stop gate
def stop_gate(cfg, graph, leaf_id=None, tree=None, jobs=None):
    """Refuse a turn-end while THIS CALLER's claimed LEAF is open. Returns (ok, message).

    `jobs` is the caller's own jobs still running, as (command, pid) — `campaign.jobs_before`,
    gathered by `cmd_stop_gate`. With any, the refusal's remedy names them and says to wait in
    the foreground: a Crawler that ended its turn to wait on its own sweep was told to "finish
    it through the close gate", which it already meant to, and ended its turn again. It also
    names the 10-minute cap on one foreground call and says to wait in repeated foreground
    waits: a sweep outlasts one call, and a rule that says only "foreground" cannot be followed
    for it.

    Epics are containers — expected to sit in progress while their children are worked —
    so they are excluded. Parked leaves are excluded too: a Crawler parked at a usage
    limit is not abandoned work, it is accounted-for work, and blocking on it would make
    the expected pause look like a fault.

    **SCOPED TO THE CALLER, and it was not.** This asked "is ANY leaf open in this campaign",
    and `spawn` writes it into EVERY Crawler's turn-end triggers — so each Crawler was gated on
    all of its siblings. With N dispatched, N-1 are structurally guaranteed to be refused at
    least once, and a headless Crawler has no next turn in which to act on a refusal, so it
    stops there. Three went inert that way in one afternoon. The refusal then advised the
    Crawler to "finish it through the close gate, or release it" about leaves in two other
    worktrees it cannot reach — advice that, if followed, has one Crawler closing another's work.

    The unscoped answer was wrong for BOTH parties, which is why scoping is the whole fix rather
    than an exemption for Crawlers. For an orchestrator, other agents' leaves being open is not
    a reason to refuse a turn-end at all — it is the definition of waiting on dispatched work,
    and `showrunner waiting` is the verb that reports it. For a Crawler it is somebody else's
    work. One rule covers both: block on what this caller holds.

    IDENTITY, most precise first. `leaf_id` is exact and `spawn` bakes it into the trigger
    command it writes into each worktree. Otherwise the caller's TREE decides: a claim records
    `claim_tree` at spawn, so leaves claimed for a Crawler carry its worktree and leaves an
    orchestrator claimed for itself carry the main checkout. A caller whose tree holds no open
    leaf passes — which is exactly the case that used to fail, since a Crawler that has already
    closed its own leaf still saw every sibling's.

    A claim with NO recorded tree cannot be attributed to anyone. Those are reported and do not
    block: silently blocking every caller on an unattributable leaf is the bug above, and
    silently ignoring it would hide the only evidence that a claim was made outside `spawn`.
    """
    # Symmetrical with `claim`, which records the claiming process's cwd when given no tree.
    # "Where am I standing" has to mean the same thing on both sides of this comparison, or the
    # gate silently matches nothing and reports a clean pass.
    tree = tree or os.getcwd()

    def top(path):
        """The WORKTREE root containing `path` — not the path itself.

        A raw path comparison makes the gate depend on which subdirectory each side happened
        to be in: an agent that claimed from `lib/` and ends its turn from the repo root holds
        the leaf and is told it does not. `git rev-parse --show-toplevel` is per-worktree, so a
        Crawler's worktree and the main checkout still resolve to different roots — which is
        the distinction this whole scoping rests on.
        """
        if not path:
            return None
        rc, out, _ = git(["rev-parse", "--show-toplevel"], cwd=path)
        if rc == 0 and out.strip():
            return os.path.realpath(out.strip())
        return os.path.realpath(path)

    def same_tree(a, b):
        if not a or not b:
            return False
        return top(a) == top(b)

    open_leaves = [x for x in graph.list(status="in_progress") if not x.is_epic]
    # A CRAWLER PARKED ON ITS OWN WAITER (#121) is excused only while that waiter lives, so a
    # turn-end after it exits is refused like any open claim, naming the dead watcher. A park
    # with no watcher, and a lead's own park, are excused as before.
    lapsed = {}
    if any(x.get("parked") and x.get("park_watch") for x in open_leaves):
        from . import campaign
        try:
            crawler_leaves = {c.get("leaf") for c in campaign.load(cfg).get("crawlers") or []}
        except Exception:                                       # noqa: BLE001
            crawler_leaves = set()
        for x in open_leaves:
            if x.get("parked") and x["id"] in crawler_leaves:
                why = campaign.crawler_watch_lapsed(x)
                if why:
                    lapsed[x["id"]] = why
    parked = [x for x in open_leaves if x.get("parked") and x["id"] not in lapsed]
    claimed = [x for x in open_leaves if not x.get("parked") or x["id"] in lapsed]

    if leaf_id:
        # THE TREE IS CHECKED ON THIS PATH TOO. It was not, so `--tree` was inert whenever
        # `--leaf` was passed and a wholly fictitious tree still made a leaf "yours" — reported
        # by a consumer whose Crawler had been REAPED and its leaf reassigned to a live sibling.
        #
        # `spawn` bakes the leaf name into the Crawler's trigger permanently, so a superseded
        # agent goes on being told it owns a leaf somebody else now holds — and the remedy text
        # offers "finish it through the close gate, or release it". Both clobber the holder:
        # close marks another agent's in-flight work done on the wrong agent's evidence, and
        # release drops a live claim back to ready and invites a third dispatch onto it.
        #
        # So the gate applied its pressure toward the destructive action, at the one agent least
        # entitled to take it. Their Crawler declined both and let the gate stand down; an agent
        # under a mandate to finish is exactly who would have accepted.
        named = [x for x in claimed if x["id"] == leaf_id]
        if tree:
            mine = [x for x in named if same_tree(x.get("claim_tree"), tree)]
            reassigned = [x for x in named if x not in mine]
        else:
            # No tree to compare against: the id is all there is, which is the pre-existing
            # behaviour and stays. A caller that supplies nothing cannot be told its tree is
            # wrong, and refusing here would break every trigger that omits --tree.
            mine, reassigned = named, []
        theirs = [x for x in claimed if x["id"] != leaf_id] + reassigned
        unattributable = []
        basis = "leaf %s, named by the trigger this caller runs" % leaf_id
        if reassigned:
            basis += (" — but it is claimed from %s, not from your tree, so it has been "
                      "REASSIGNED and is NOT yours to close or release"
                      % (reassigned[0].get("claim_tree") or "an unrecorded tree"))
    else:
        mine = [x for x in claimed if same_tree(x.get("claim_tree"), tree)]
        unattributable = [x for x in claimed if not x.get("claim_tree")]
        theirs = [x for x in claimed if x not in mine and x not in unattributable]
        basis = "claims recorded against %s" % (tree or "(no tree given)")

    lines = []
    if parked:
        lines.append("parked (not blocking): " +
                     ", ".join("%s [%s]" % (x["id"], x.get("park_reason") or "?") for x in parked))
    if theirs:
        lines.append("open but NOT yours (%d): %s" % (
            len(theirs), ", ".join("%s [%s]" % (x["id"], x.get("actor") or "?") for x in theirs)))
    if unattributable:
        lines.append("open with no recorded tree, so nobody can be gated on them (%s) — these "
                     "were claimed outside `spawn`" % ", ".join(x["id"] for x in unattributable))

    if mine:
        detail = "\n".join("  - %s (%s) — %s%s" % (x["id"], x.get("actor") or "?", x.get("title", ""),
                                                   "\n    %s (`showrunner unpark %s`)"
                                                   % (lapsed[x["id"]], x["id"])
                                                   if x["id"] in lapsed else "")
                           for x in mine)
        if jobs:
            named = ", ".join("%s (pid %s)" % (c, p) for c, p in jobs)
            remedy = ("Your %s %s still running. Wait for it in the foreground, then read its "
                      "result and close. One foreground call is capped at 10 minutes, so for a "
                      "longer job use repeated foreground waits of under 10 minutes each (an "
                      "until-loop on its exit or its output). Ending the turn while it runs is a "
                      "refusal each time." % (named, "is" if len(jobs) == 1 else "are"))
        else:
            remedy = ("Either finish it through the close gate, or release it, or explicitly "
                      "checkpoint and hand back.")
        msg = ("STOP REFUSED: YOUR claimed-but-open leaf work is still in progress:\n%s\n"
               "  %s\n  Scope: %s" % (detail, remedy, basis))
        if lines:
            msg += "\n  " + "\n  ".join(lines)
        return False, msg
    # THE CAVEAT IS A FIXED STRING AND IT PRINTS EVERY TIME. Everything above it interpolates —
    # scope, counts, ids — and the sentence saying what the pass does NOT mean does not, because
    # an assembled caveat can assemble to nothing and an empty caveat reads as a gate with
    # nothing to add, on the run where it had the most.
    #
    # It was previously carried only by the "open but NOT yours" line, which appears only when a
    # sibling happens to hold something. So on a quiet campaign the pass said "stop OK" with no
    # statement of its reach at all — and the reach IS the point, since #27: this answers about
    # ONE caller, and a reader who takes it for "the campaign is finished" has been told that by
    # its silence rather than its words.
    msg = "stop OK: no claimed-open leaf work of YOURS (%s)" % basis
    if lines:
        msg += "\n  " + "\n  ".join(lines)
    msg += ("\n  SCOPED TO YOU. This says nothing about whether the campaign is finished, or "
            "whether a sibling still holds work — `showrunner status` answers that.")
    return True, msg


# ------------------------------------------------------- checks / baseline
def _checks(cfg):
    out = []
    for i, entry in enumerate(cfg.get("checks") or []):
        if isinstance(entry, str):
            entry = {"cmd": entry}
        out.append({
            "name": entry.get("name") or "check-%d" % (i + 1),
            "cmd": entry.get("cmd"),
            "failure_pattern": entry.get("failure_pattern") or DEFAULT_FAILURE_PATTERN,
        })
    return [c for c in out if c["cmd"]]


def _signatures(text, pattern):
    try:
        rx = re.compile(pattern, re.MULTILINE)
    except re.error as exc:
        die("invalid failure_pattern %r: %s" % (pattern, exc), code=2)
    sigs = set()
    for line in text.splitlines():
        if rx.match(line.strip()) or rx.match(line):
            sigs.add(re.sub(r"\s+", " ", line.strip())[:200])
    return sigs


def run_checks(cfg, cwd=None):
    """Run every configured check. Returns a result dict (JSON-serializable)."""
    results = []
    for chk in _checks(cfg):
        rc, out, err = run(chk["cmd"], cwd=cwd or cfg.root, timeout=3600)
        blob = out + "\n" + err
        sigs = _signatures(blob, chk["failure_pattern"])
        # SCANNED HERE, WHERE THE OUTPUT IS. Keeping the raw text on the result so a later pass
        # could scan it would put a full suite run into every baseline.json; keeping only the
        # HITS answers the same question at a fixed size.
        void_hits = _void_hits(cfg, blob)
        results.append({
            "void": void_hits,
            "name": chk["name"],
            "cmd": chk["cmd"],
            "rc": rc,
            "failures": sorted(sigs),
            # A check that failed while producing no recognisable failure lines can only be
            # compared at exit-code granularity. Say so; do not let reduced resolution read
            # as a clean comparison.
            "resolution": "signatures" if sigs else ("exit-code-only" if rc != 0 else "clean"),
        })
    return {"ts": now(), "checks": results}


def record_baseline(cfg, cwd=None):
    data = run_checks(cfg, cwd)
    os.makedirs(os.path.dirname(cfg.baseline_path), exist_ok=True)
    with open(cfg.baseline_path, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    return data


def load_baseline(cfg):
    if not os.path.exists(cfg.baseline_path):
        return None
    with open(cfg.baseline_path) as fh:
        return json.load(fh)


def _void_hits(cfg, blob):
    """Which unreachable-world signatures appear in this output, and how often.

    A BAD REGEX IS REPORTED, NEVER SKIPPED IN SILENCE: a consumer's pattern that will not compile
    means that check was not screened at all, and a validity gate that quietly screened nothing
    is worse than none — it turns "not looked" into "looked and found nothing".
    """
    out = []
    for p in (cfg.get("void_patterns") or VOID_PATTERNS):
        try:
            n = len(re.findall(p, blob, re.I))
        except re.error as exc:
            out.append("UNSCREENED: void_patterns entry %r is not a valid regex (%s)" % (p, exc))
            continue
        if n:
            out.append("%d x %s" % (n, p))
    return out


# SIGNATURES OF A RUN THAT COULD NOT REACH THE WORLD (#41). Narrow and conservative on purpose:
# each one can only mean the harness could not get out, never that the code is wrong. Anything
# ambiguous belongs in a consumer's own list rather than here, because a false VOID hides a real
# regression — which is the opposite failure and the worse one.
VOID_PATTERNS = (
    r"hostname could not be found",
    r"getaddrinfo (?:ENOTFOUND|EAI_AGAIN)",
    r"Temporary failure in name resolution",
    r"Name or service not known",
    r"could not resolve host",
    r"Connection refused",
    r"No route to host",
    r"Network is unreachable",
)


PLACEHOLDER_MARK = "configure me"
# Commands that CANNOT FAIL. A check whose command always exits 0 is not an unconfigured slot,
# it is a PASSING GATE: `integrate` re-runs these on every merged result and reports success,
# and `baseline` records "0 failure lines, clean" against them, so the no-new-failures criterion
# is measuring a command with no failure mode. Reported by a consumer who clean-installed and
# got exactly that. Kept narrow on purpose -- the shipped scaffold's own marker plus the two
# shell no-ops -- because a broad guess about somebody's real test command would refuse work
# that is fine, and this refuses at the gate.
_CANNOT_FAIL = ("true", ":")


def unconfigured_checks(cfg):
    """Check names whose command cannot fail, so a pass through them means nothing."""
    out = []
    for c in (cfg.get("checks") or []):
        cmd = (c.get("cmd") or "").strip()
        if PLACEHOLDER_MARK in cmd or cmd in _CANNOT_FAIL:
            out.append(c.get("name") or cmd or "<unnamed>")
    return out


def validity(cfg, current):
    """Could this run measure anything at all? Returns (valid, report).

    A RUN THAT COULD NOT REACH THE WORLD DID NOT MEASURE ANYTHING, and its failure count carries
    no information. That is strictly worse than a degraded comparison, because a degraded
    comparison is still ABOUT THE CODE — and this module already refuses to let reduced
    resolution read as a clean one. This takes that one step further: no resolution must not read
    as reduced.

    Reported from a real run: 156 minutes, 21 passed and 43 failed, several tool calls spent on
    duration-dependent state, CDN throttling and a suspected licensing defect. The cause was a
    router dying mid-run, and the evidence was already in the output — 20 x "hostname could not
    be found", which is DNS and can only mean the network was gone.

    VALIDITY IS A PRECONDITION, NOT A FINDING, so this runs AHEAD of the comparison and answers
    one question only: could the harness reach the world. What it deliberately cannot see, said
    here because a gate that overstates its reach buys false confidence — a partial outage that
    resolved mid-run, a backend that was up and serving wrong data, a device that degraded
    without producing a network error. A VALID verdict means "no evidence the world was
    unreachable", never "the environment was sound".

    Patterns are configurable because the signatures are per-stack; the defaults are the ones
    that can only mean one thing.
    """
    report, void = [], False
    for chk in current.get("checks", []):
        hits = chk.get("void") or []
        if hits:
            void = True
            report.append("%s: THE RUN COULD NOT REACH THE WORLD — %s" % (chk["name"],
                                                                          "; ".join(hits)))
    if void:
        report.append("This is NOT a degraded comparison and NOT a set of failures: nothing was "
                      "measured, so the counts above carry no information about the code. "
                      "Re-run once the environment is back.")
        report.append("What this does NOT establish: that the environment was otherwise sound. "
                      "A partial outage that resolved mid-run, a backend serving wrong data, or "
                      "a device degrading without a network error all read as VALID here.")
    return (not void), report


def compare_to_baseline(cfg, current, baseline):
    """Return (ok, report). The criterion is NO NEW FAILURES, never 'all green'."""
    if baseline is None:
        return None, ["no baseline recorded — run `showrunner baseline` on a known-good tree "
                      "first. Without one, 'no new failures' has nothing to be new *against*, "
                      "and 'all green' is a criterion a real codebase cannot satisfy."]
    base = {c["name"]: c for c in baseline.get("checks", [])}
    report, ok = [], True
    for cur in current.get("checks", []):
        b = base.get(cur["name"])
        if not b:
            report.append("%s: NEW CHECK (no baseline entry) — treating any failure as new" % cur["name"])
            if cur["rc"] != 0:
                ok = False
                report.append("  rc=%s with %d failure line(s)" % (cur["rc"], len(cur["failures"])))
            continue
        new = sorted(set(cur["failures"]) - set(b["failures"]))
        fixed = sorted(set(b["failures"]) - set(cur["failures"]))
        if new:
            ok = False
            report.append("%s: %d NEW failure(s):" % (cur["name"], len(new)))
            report += ["    %s" % s for s in new[:20]]
        elif cur["rc"] != 0 and b["rc"] == 0:
            ok = False
            report.append("%s: rc %s (baseline 0) with no parseable failure lines — comparison "
                          "degraded to exit-code granularity, treating as a new failure."
                          % (cur["name"], cur["rc"]))
        else:
            report.append("%s: no new failures (rc %s, baseline rc %s)" % (cur["name"], cur["rc"], b["rc"]))
        if fixed:
            report.append("  (%d baseline failure(s) no longer reproduce)" % len(fixed))
        if cur["resolution"] == "exit-code-only":
            report.append("  NOTE: %s produced no recognisable failure lines; set "
                          "\"failure_pattern\" for this check or the comparison stays coarse."
                          % cur["name"])
    return ok, report


# --------------------------------------- integration commit provenance (#14)
DECLARATION = "integration-commit.json"


def crawler_touched(cfg, branch, base):
    """Files a Crawler's branch actually changed, versus the merge base."""
    rc, out, _ = git(["merge-base", base, branch], cwd=cfg.root)
    if rc != 0:
        die("cannot find a merge base between %s and %s" % (base, branch), code=2)
    mb = out.strip()
    rc, out = git_names(["diff", "--name-only", "-z", "%s..%s" % (mb, branch)], cwd=cfg.root)
    if rc != 0:
        die("cannot diff %s..%s" % (mb, branch), code=2)
    return set(out)


def staged_files(cfg):
    rc, out = git_names(["diff", "--cached", "--name-only", "-z"], cwd=cfg.root)
    return set(out) if rc == 0 else set()


def declare_integration(cfg, entries, base="HEAD"):
    """Declare an integration commit to the harness underneath. Issue #14.

    A provenance check that compares a commit's staged files against the set *this
    session* edited fires on every integration commit an orchestrator makes, and it is
    correct by its own definition: the integrating session never edits those files —
    Crawlers wrote them, in worktrees, and `git merge` brought them in.

    Silence is the wrong fix. A warning that fires every time is one people learn to
    scroll past, and the moment it becomes background noise it stops working for the case
    it was built for. The honest version for an orchestrator is a **different question**:
    *does the staged set match the union of what the merged Crawlers edited?* That is
    answerable, strictly more useful, and it catches the real orchestration failure — a
    file appearing in an integration commit that no Crawler ever touched.

    `entries` is a list of {"crawler", "branch"}.
    """
    union, per_crawler = set(), {}
    for e in entries:
        touched = crawler_touched(cfg, e["branch"], base)
        per_crawler[e.get("crawler") or e["branch"]] = sorted(touched)
        union |= touched

    staged = staged_files(cfg)
    unexplained = sorted(staged - union)
    missing = sorted(union - staged)

    decl = {
        "kind": "integration",
        "ts": now(),
        "base": base,
        "crawlers": per_crawler,
        "expected_files": sorted(union),
        "staged_files": sorted(staged),
        "unexplained": unexplained,
        "not_staged": missing,
        "ok": not unexplained,
    }
    path = os.path.join(cfg.state_dir, DECLARATION)
    os.makedirs(cfg.state_dir, exist_ok=True)
    with open(path, "w") as fh:
        json.dump(decl, fh, indent=2, sort_keys=True)
    decl["path"] = path
    return decl


def trailer(decl):
    """A commit trailer so the provenance is in git, not only in a sidecar file."""
    names = ", ".join(sorted(decl.get("crawlers") or {}))
    return "Showrunner-Integration: %s" % (names or "none")


def attribution(cfg, entries, harness_bin=None):
    """The harness command that declares this commit's provenance, plus when NOT to run it.

    Two rules, both found by running the verb rather than reading it, and both cheap to get
    wrong in a way that wastes a single-use declaration:

    1. **A clean merge never invokes the gate.** The commit gate matches `git commit …`; a
       clean `git merge` auto-commits without one. So declare only on the path where you
       commit yourself — a conflict resolution, or a `--no-commit` merge you finish by hand.
       Declaring for a clean merge burns the declaration on a commit that was never going to
       be checked, and the *next* commit — the one that needed it — goes bare.
    2. **Declare after the branch has its commit.** Attribution is recomputed from
       `merge-base HEAD <ref>..<ref>`, so declaring before the branch's work is committed
       resolves to zero files: a correct answer, and a useless one.
    """
    refs = [e["branch"] for e in entries if e.get("branch")]
    if not refs:
        return None
    binary = harness_bin or _harness_bin(cfg)
    if not binary:
        return None
    cmd = "%s attribute %s --reason %s" % (
        binary,
        " ".join("--merge %s" % r for r in refs),
        '"integration commit: work produced by %s"' % ", ".join(
            sorted({e.get("crawler") or e["branch"] for e in entries})))
    return {
        "command": cmd,
        "refs": refs,
        "when": "ONLY if you are running `git commit` yourself (a conflict resolution, or a "
                "--no-commit merge). A clean `git merge` auto-commits and never invokes the "
                "gate, so a declaration spent there is wasted and the next commit goes bare.",
        "order": "Run it AFTER the branch has its commit — attribution is recomputed from the "
                 "ref, so declaring early resolves to zero files.",
    }


def _harness_bin(cfg):
    from . import harness
    for d in harness.spec(cfg)["dirs"]:
        b = harness.bin_for(cfg.root, d)
        if os.access(b, os.X_OK):
            return os.path.join(".", os.path.relpath(b, cfg.root))
    return None
