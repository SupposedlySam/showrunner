"""Roles as CONSUMER config: showrunner enforces the shape, never the meaning (#40).

The tempting design is a taxonomy — `lead`, `worker`, maybe `reviewer` — baked into the tool. This
repo has already recorded why that is wrong, in `dispatch.chat_path`: an earlier version hardcoded
a vendoring layout and "quietly pinned a public project to an internal tool. A consumer names their
own path or turns chat off; showrunner knows only that a CLI exists." Roles are that, and lane
rules are the precedent — showrunner routes by rules a consumer writes and has no opinion about
what `device` means.

**TWO ACQUISITION MODES ARE THE WHOLE MODEL**, and they replace lead/worker entirely, because that
distinction was never about names — it was about how the seat is obtained:

    claim    a session TAKES an open seat. Exclusive, first-come, with pid+boot liveness so a
             dead holder's seat is reclaimable. The only way a from-scratch session can get a
             role, because nothing existed before it to assign one.
    assign   written by whoever CREATED the session, before it existed, keyed to its worktree. A
             session holding an assignment cannot claim: its role was already decided.

Self-nomination is safe under `claim`, which is not obvious. The hazard was never "a session
believes it leads" — it is TWO sessions believing it with nobody told. Exclusivity, liveness and a
visible roster cover that without any provenance sniffing.

**WHY A CLAIM IS A LOCK AND NOT A NEW MECHANISM.** Exclusive, first-come, held by a live process,
reclaimable when that process is proved dead — that is `locks.Lock`, exactly, including the
UNREADABLE state that refuses to reclaim what it cannot prove dead. Re-implementing it here would
produce a second mutex that drifts from the first, and the failure mode of a drifted mutex is
silence. Claims live under the CAMPAIGN's state dir rather than the repo-wide lock root, because
two campaigns each legitimately want their own lead (#39) — while a physical device stays shared.

**WHERE DEFINITIONS LIVE, AND WHY NOT IN THE REPO.** Measured rather than assumed: a Write to
`.showrunner/config.json` is ALLOWED by the write guard, so roles defined there can be widened by
the very session they constrain — the same defect as a seat file a session can edit. A user-level
path outside every allow_write_root is denied and needs an explicit human authorization to change,
which is the right bar for a policy about what a session may do.

    ~/.config/showrunner/roles.json          authoritative
    .showrunner/config.json  "roles"         a project may ADD a role, never redefine one
    ...either file's "seat_roles"            {seat: role} — a project may map a seat the user
                                             left unmapped, never REMAP one, for the same reason

Note for other setups: `~/.claude` is an allow_write_root on a default install and is therefore
NOT such a path, even though it is denied in this checkout.

**WHAT IS CHECKED AND WHAT IS NOT.** Everything here is shape. `reports_to` must name a role that
exists and must not cycle; `may_create` must name roles that exist; there must be a root; something
must be claimable, or no from-scratch session could ever acquire anything. `notes` is consumer
prose and is announced as explicitly unchecked. Nothing here learns what a role MEANS.
"""

import json
import os

from . import locks
from .util import (agent_session_env, caller_session, in_pid_namespace, is_resolved, pid_alive,
                   ps_refusal, same_session,
                   session_pid, short_session, slug,
                   user_config_dir)

# PRECEDENCE HERE IS THE OPPOSITE OF `config.json`'s, AND THAT IS DELIBERATE. Both files live in
# `user_config_dir()` and both are overlaid by the project, so a reader standing at either one
# will assume the other works the same way. It does not:
#
#     roles.json   is PERMISSION.  The user level WINS (see `spec` and `seat_roles` below) —
#                                  project-wins would let a session widen the policy that
#                                  constrains it, which is privilege escalation.
#     config.json  is PREFERENCE.  The PROJECT wins (see config.load) — a repo is the better
#                                  authority on its own lanes, checks and resources.
#
# Stated in both files rather than in one, because a caveat filed where the reader does not
# stand is a caveat they never had.
USER_PATH = os.path.join(user_config_dir(), "roles.json")

FALLBACK = "unassigned"
ACQUIRE = ("claim", "assign")

# The shape of a role, and the whole vocabulary showrunner has for one.
FIELDS = ("acquire", "capacity", "reports_to", "may_create", "writes", "notes", "lead_for",
          "note_on_compact")

# THE SessionStart `source` THAT GETS THE COMPACT GREETING (#133). Claude Code runs SessionStart
# hooks again after a compaction with `source: "compact"`; startup, resume and clear begin a
# context with nothing in it from this session, so they get the full greeting. So does a source
# this does not know, or none: an unrecognized value fails OPEN to the longer greeting, because a
# session told too much pays bytes and a session told too little does the work by hand.
COMPACT_SOURCE = "compact"


def is_compact(source):
    """True only for the one source whose context still holds what startup already said."""
    return source == COMPACT_SOURCE

# `lead_for` entries. "*" is the default lead, for every repo no other role names; a path is a
# repo (every campaign in it); "<path>#<campaign>" is one campaign there, and "<path>#" is the
# repo-wide campaign. User level only, like every other field: a project config cannot scope a
# role, because scoping decides which role a session is told to claim.
LEAD_ANY = "*"

# The one seat whose assignment showrunner already records. Kept as config rather than code for
# the same reason the roles themselves are: a taxonomy in the tool is a taxonomy its consumers
# have to argue with.
SEAT_ROLES_KEY = "seat_roles"

# The porcelain contract's version, so a guard parsing it can refuse a shape it does not
# know rather than silently misread one. Bump it when a field changes meaning.
PORCELAIN_VERSION = 1


def _read(path):
    """(defs, problem). A missing file is not a problem; an unreadable one is."""
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return {}, "%s could not be read (%s)" % (path, exc)
    if not isinstance(data, dict):
        return {}, "%s is not a JSON object" % path
    roles = data.get("roles") if "roles" in data else data
    if not isinstance(roles, dict):
        return {}, "%s has no 'roles' object" % path
    return roles, None


def spec(cfg):
    """Role definitions, USER LEVEL ONLY. Returns (roles, problems).

    PERMISSION IS USER LEVEL AND A PROJECT CONTRIBUTES NOTHING. This used to read "a project may
    only ADD", on the reasoning that redefining a user-level role would let a session widen the
    policy that constrains it. The reasoning was right and the rule did not implement it: ADDING
    is granting. Measured in a throwaway repo, with the user-level file untouched (#84): put

        {"roles": {"selfmade": {"acquire": "claim", "writes": {"allow": ["**"]}}}}

    in `.showrunner/config.json`, run `showrunner role claim selfmade`, and the session holds a
    role granting `**`:

        CLAIMED selfmade#0        role: selfmade (claimed)   PUBLISHED may write: **

    `showrunner doctor` then reported it as `ok   4 role(s) defined, shape valid: campaign-lead,
    free, unassigned, worker` — the repo-defined role listed beside the operator's own, with no
    provenance. Two lines in a file the blocked session can write. The docstring's own
    sentence, "otherwise the policy a session runs under is editable by that session", described
    the hole it was standing next to.

    The identity element again: UNMAPPED and UNDEFINED were read as "the operator has no opinion",
    and no-opinion resolved as permission. An operator who has said nothing has not said yes.

    Nothing legitimate is lost. Neither this repo nor any doc defines a project-level role;
    `roles.json` is described everywhere as the user-level file that permission left the repo for.
    A project that wants a role says so at user level, which is exactly the posture that makes it
    an operator decision. Ignored entries are REPORTED, never silently dropped —
    `ignored_project_grants` carries them, and `whoami` and `doctor` print them.
    """
    problems = []
    roles, err = _read(USER_PATH)
    if err:
        problems.append(err)
    return dict(roles), problems


def ignored_project_grants(cfg):
    """Role definitions this project's config asked for and did NOT get. A list of messages.

    ITS OWN CHANNEL, DELIBERATELY. `spec`'s `problems` means "the definitions are unreadable" and
    `porcelain` turns enforcement OFF when it is non-empty — so routing this through it would let
    a stray project role DISABLE the role system, converting a self-grant into a total bypass and
    making the fix strictly worse than the bug.
    """
    project = (cfg.get("roles") or {}) if hasattr(cfg, "get") else {}
    if not isinstance(project, dict) or not project:
        return []
    return ["this project's config defines %d role(s) (%s) and NONE of them are in effect: "
            "permission is user level (~/.config/showrunner/roles.json). A repo-defined role "
            "would be one a session can grant itself by editing the repo it is standing in."
            % (len(project), ", ".join(sorted(str(n) for n in project)))]


def _read_seat_roles(path):
    """({seat: role}, problem). A missing file or a missing map is not a problem."""
    if not os.path.exists(path):
        return {}, None
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        return {}, "%s could not be read (%s)" % (path, exc)
    if not isinstance(data, dict):
        return {}, None
    m = data.get(SEAT_ROLES_KEY) or {}
    if not isinstance(m, dict):
        return {}, "%s has a %r that is not a JSON object, so no seat resolves through it" % (
            path, SEAT_ROLES_KEY)
    return dict((str(k), str(v)) for k, v in m.items()), None


def seat_roles(cfg):
    """Merged {seat: role}. Returns (map, problems).

    USER LEVEL ONLY, exactly as for the definitions. This used to let a project map a seat the
    user had left UNMAPPED, on the reasoning that only a REMAP could "hand itself any role in the
    catalog". First-mapping hands itself the same role by the same route; the exception was the
    whole hole. Measured (#84): a repo-level {"seat_roles": {"solo": "worker"}} resolved a
    deny-everything session to `worker` with `may write: **`, user file untouched.

    Project entries are REPORTED rather than dropped in silence, through `problems` — which
    `whoami` renders as SEAT MAPPING IGNORED and, unlike `spec`'s `problems`, does not switch
    enforcement off.
    """
    m, err = _read_seat_roles(USER_PATH)
    problems = [err] if err else []
    m = dict(m)
    project = (cfg.get(SEAT_ROLES_KEY) or {}) if hasattr(cfg, "get") else {}
    if isinstance(project, dict) and project:
        problems.append(
            "this project's config maps %d seat(s) (%s) and NONE of them are in effect: a seat "
            "mapping is permission, and permission is user level. Map it in "
            "~/.config/showrunner/roles.json if you mean it."
            % (len(project), ", ".join(sorted(str(k) for k in project))))
    return m, problems


def validate(roles):
    """Shape findings, as (level, message). Never raises; never judges meaning."""
    out = []
    if not roles:
        return [("ok", "no roles defined — every session resolves to %r, which grants nothing "
                       "and creates nothing" % FALLBACK)]

    for name, d in sorted(roles.items()):
        if not isinstance(d, dict):
            out.append(("error", "role %r is not an object" % name))
            continue
        acq = d.get("acquire")
        if acq not in ACQUIRE:
            out.append(("error", "role %r has acquire=%r; it must be one of %s — that pair IS the "
                                 "model, and a role with neither cannot be obtained at all"
                        % (name, acq, " or ".join(ACQUIRE))))
        cap = d.get("capacity", 1)
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
            out.append(("error", "role %r has capacity=%r; it must be a positive integer"
                        % (name, cap)))
        rt = d.get("reports_to")
        if rt is not None and rt not in roles:
            out.append(("error", "role %r reports_to %r, which is not a defined role — the "
                                 "escalation path would dead-end at a name nobody holds"
                        % (name, rt)))
        for target in d.get("may_create") or []:
            if target not in roles:
                out.append(("error", "role %r may_create %r, which is not a defined role"
                            % (name, target)))
        lf = d.get("lead_for")
        if lf is not None:
            if not isinstance(lf, list) or not all(isinstance(x, str) and x for x in lf):
                out.append(("error", "role %r has lead_for=%r; it must be a list of non-empty "
                                     "strings: \"*\", a repo path, or \"<repo path>#<campaign>\""
                            % (name, lf)))
            elif lf and acq != "claim":
                out.append(("error", "role %r has lead_for but acquire=%r — a lead role is the one "
                                     "a session is told to CLAIM, so it must be acquire=claim"
                            % (name, acq)))
        noc = d.get("note_on_compact")
        if noc is not None and not isinstance(noc, bool):
            out.append(("error", "role %r has note_on_compact=%r; it must be true or false — "
                                 "anything else is read as true, so the note is re-printed"
                        % (name, noc)))
        for key in d:
            if key not in FIELDS:
                out.append(("warn", "role %r carries %r, which showrunner does not check or act "
                                    "on. Only %s mean anything here."
                            % (name, key, ", ".join(FIELDS))))

    defaults = sorted(n for n, d in roles.items()
                      if isinstance(d, dict) and isinstance(d.get("lead_for"), list)
                      and LEAD_ANY in d["lead_for"])
    if len(defaults) > 1:
        out.append(("error", "%d roles carry lead_for \"*\" (%s); exactly one role may be the "
                             "default lead, or every repo nobody named has two"
                    % (len(defaults), ", ".join(defaults))))

    roots = [n for n, d in roles.items() if isinstance(d, dict) and not d.get("reports_to")]
    if not roots:
        out.append(("error", "no ROOT role — every role reports to another, so the escalation "
                             "path has no end and `reports_to` cannot answer 'who do I tell'"))

    claimable = [n for n, d in roles.items()
                 if isinstance(d, dict) and d.get("acquire") == "claim"]
    if not claimable:
        out.append(("error", "nothing is claimable — every role must be ASSIGNED, so a session "
                             "started from scratch could never acquire one. Something has to be "
                             "obtainable by a session that nobody created for a purpose"))

    if FALLBACK in roles and (roles[FALLBACK] or {}).get("may_create"):
        out.append(("error", "the fallback role %r may_create — an unresolved session would be "
                             "able to dispatch, which makes the fallback a way AROUND the policy "
                             "rather than the absence of one" % FALLBACK))

    # Cycles: reports_to is an org edge, and an org that reports to itself has no top.
    for start in sorted(roles):
        seen, cur = [], start
        while cur and cur in roles and isinstance(roles[cur], dict):
            if cur in seen:
                out.append(("error", "reports_to CYCLE: %s — escalation would loop forever"
                            % " -> ".join(seen[seen.index(cur):] + [cur])))
                break
            seen.append(cur)
            cur = roles[cur].get("reports_to")

    if not [f for f in out if f[0] == "error"]:
        out.append(("ok", "%d role(s) defined, shape valid: %s"
                    % (len(roles), ", ".join(sorted(roles)))))
    return out


def _claims_root(cfg):
    """Where role claims live: the CAMPAIGN's state, not the repo-wide lock root.

    Two campaigns in one checkout each legitimately want their own lead (#39), while a physical
    device stays shared — so these are the one kind of lock that follows the campaign.
    """
    return os.path.join(cfg.state_dir, "roles")


def roster(cfg):
    """Every held role claim, with the state of its holder. Read-only."""
    root = _claims_root(cfg)
    out = []
    if not os.path.isdir(root):
        return out
    for d in sorted(os.listdir(root)):
        if not d.endswith(".lock"):
            continue
        name = d[:-len(".lock")]
        state, holder = locks.Lock(root, name).state()
        out.append({"role": name, "state": state, "holder": holder or {}})
    return out


# ------------------------------------------------------------------- the lead role
# WHICH ROLE LEADS HERE is a fact about the OPERATOR's roles and THIS repo, so it is answered from
# the user-level file and the repo's identity, never from anything a session in the repo can edit.
# Six owners in one survey each had to be told by hand which role to claim; the banner told the
# rest to edit a seat mapping they did not need.
def repo_keys(cfg):
    """The paths that name THIS repo, realpath'd. Survives a worktree: both derive from the common
    git dir (`cfg.root` is the main checkout from every linked tree), never from the cwd."""
    root = os.path.realpath(cfg.root)
    return {root, os.path.realpath(os.path.join(root, ".git"))}


def _lead_match(entry, keys, campaign):
    """How specifically one `lead_for` entry names this repo and campaign: 3 for this campaign,
    2 for this repo, 1 for "*", 0 for elsewhere."""
    if entry == LEAD_ANY:
        return 1
    path, sep, want = entry.partition("#")
    if os.path.realpath(os.path.expanduser(path)) not in keys:
        return 0
    if not sep:
        return 2
    return 3 if want == (campaign or "") else 0


def _lead_rank(cfg, d):
    lf = d.get("lead_for") if isinstance(d, dict) else None
    if not isinstance(lf, list):
        return 0
    keys = repo_keys(cfg)
    return max([_lead_match(e, keys, cfg.campaign) for e in lf if isinstance(e, str)] or [0])


_LEAD_WHY = {3: "lead role for this campaign", 2: "lead role for this repo",
             1: "the default lead role (lead_for \"*\")"}


def lead_role(cfg, defs):
    """(role, why) — the role that leads this repo/campaign, or (None, why). Never raises.

    The most specific `lead_for` wins: this campaign, then this repo, then "*". Two roles tied at
    the top are reported rather than picked between silently; the first by name is returned so a
    banner still has a command to print.
    """
    try:
        ranked = sorted((-_lead_rank(cfg, d), n) for n, d in (defs or {}).items()
                        if n != FALLBACK and _lead_rank(cfg, d))
    except Exception as exc:                                    # noqa: BLE001
        return None, "lead_for could not be evaluated (%s)" % exc
    if not ranked:
        return None, "no role's lead_for names this repo, and no role carries lead_for \"*\""
    best, name = ranked[0]
    why = _LEAD_WHY[-best]
    tied = [n for r, n in ranked if r == best and n != name]
    if tied:
        why += " — TIED with %s at the same specificity; fix lead_for" % ", ".join(tied)
    return name, why


def applies_here(cfg, d):
    """Does a role apply in this repo/campaign? A role with no lead_for applies everywhere; one
    with lead_for applies only where an entry names this repo/campaign (or "*")."""
    lf = d.get("lead_for") if isinstance(d, dict) else None
    if not lf:
        return True
    return bool(_lead_rank(cfg, d))


def _holders_of(cfg, role, claims=None):
    """Roster entries whose lock is a seat of `role`."""
    key = slug(role or "", 40)
    return [e for e in (claims if claims is not None else roster(cfg))
            if (e.get("role") or "").rsplit("#", 1)[0] == key]


def applicable(cfg, session=None, defs=None):
    """THE ROSTER AS A READER WANTS IT: every role that applies here, held or not. Returns
    (rows, hidden). Read-only.

    `roster` lists lock directories, so a role nobody had claimed yet did not exist on it, and a
    session reading it could not tell an open lead seat from a role that is not defined. Each row
    carries the role's capacity and its scope, whether it is the lead role here, and every holder
    with who/session/pid/state and whether it is THIS session. `hidden` names roles that are
    scoped by lead_for to other repos or campaigns, so leaving them out is said, not silent.
    """
    if defs is None:
        defs, _problems = spec(cfg)
    claims = roster(cfg)
    lead, lead_why = lead_role(cfg, defs)
    rows, hidden, seen = [], [], set()
    for name in sorted(defs):
        d = defs.get(name) or {}
        if not isinstance(d, dict):
            continue
        held = _holders_of(cfg, name, claims)
        if not applies_here(cfg, d) and not held:
            hidden.append(name)
            continue
        seen.update(e.get("role") for e in held)
        rows.append(_row(cfg, session, name, d, held, lead, lead_why))
    # A CLAIM FOR A ROLE NO LONGER DEFINED is still a lock somebody holds; listed, never dropped.
    for e in claims:
        if e.get("role") not in seen:
            name = (e.get("holder") or {}).get("role") or e.get("role", "").rsplit("#", 1)[0]
            rows.append(_row(cfg, session, name, {}, [e], lead, lead_why, undefined=True))
    return rows, hidden


def _row(cfg, session, name, d, held, lead, lead_why, undefined=False):
    holders = []
    for e in held:
        h = e.get("holder") or {}
        holders.append({"seat": e.get("role"), "state": e.get("state"), "who": h.get("who"),
                        "session": h.get("session") or None, "pid": h.get("pid"),
                        "you": bool(session) and same_session(h.get("session"), session)})
    return {"role": name, "acquire": d.get("acquire"), "capacity": d.get("capacity", 1),
            "capacity_scope": "per campaign", "campaign": cfg.campaign,
            "lead": name == lead, "lead_why": lead_why if name == lead else None,
            "undefined": undefined, "holders": holders,
            "held_by_you": any(x["you"] and x["state"] == locks.HELD for x in holders)}


def held_role(cfg, session, defs=None):
    """The role THIS session holds here, as `campaign show --json` reports it, or None. Read-only.

        {"name", "source": "claim"|"assigned", "slot": n|None, "who": str|None, "lead": bool}

    A CLAIM is decided from `applicable`, the rows `role roster` prints "held by you" from, so the
    JSON and the roster cannot disagree about it; one per session per campaign. A recorded Crawler
    holds no claim -- `role claim` refuses it -- because its role is ASSIGNED by the record, so it
    is reported as `_resolved` gives it in the campaign that Crawler leads, with no slot or who.
    Reporting null there beside `you_lead` would recreate the misread this field exists to stop.
    `lead` is the roster's LEAD test, in the campaign the role is reported for.

    No session id means nothing can be matched: None, and `bound_known` is false beside it.
    """
    if not session:
        return None
    if defs is None:
        defs, _problems = spec(cfg)
    rows, _hidden = applicable(cfg, session, defs)
    for r in rows:
        if not r["held_by_you"]:
            continue
        for h in r["holders"]:
            if h["you"] and h["state"] == locks.HELD:
                seat = (h["seat"] or "").rsplit("#", 1)
                slot = int(seat[1]) if len(seat) == 2 and seat[1].isdigit() else 0
                return {"name": r["role"], "source": "claim", "slot": slot, "who": h["who"],
                        "lead": r["lead"]}
    where = lead_config(cfg) or cfg
    role, how = _resolved(where, session, defs)
    if not role or role == FALLBACK or how.startswith("claimed"):
        return None
    return {"name": role, "source": "assigned", "slot": None, "who": None,
            "lead": role == lead_role(where, defs)[0]}


def render_applicable(cfg, rows, hidden):
    """Lines for `role roster` without --json."""
    where = cfg.campaign or "the repo-wide campaign"
    out = ["roles that apply in %s of %s (defined in %s):"
           % (("campaign %s" % cfg.campaign) if cfg.campaign else where,
              os.path.basename(os.path.realpath(cfg.root)), USER_PATH)]
    if not rows:
        out.append("  none — no role is defined that applies here.")
    for r in rows:
        tags = []
        if r["lead"]:
            tags.append("LEAD — %s" % r["lead_why"])
        if r["held_by_you"]:
            tags.append("held by you")
        if r["undefined"]:
            tags.append("NOT DEFINED in roles.json any more")
        out.append("  %s  [%s, %s %s]%s" % (r["role"], r["acquire"] or "?", r["capacity"],
                                            r["capacity_scope"],
                                            ("  " + "; ".join(tags)) if tags else ""))
        live = [h for h in r["holders"] if h["state"] == locks.HELD]
        if not r["holders"]:
            out.append("      open — nobody holds it in %s" % where)
        for h in r["holders"]:
            out.append("      %s %s: %s (session %s, pid %s)%s"
                       % (h["seat"], h["state"], h["who"] or "?",
                          short_session(h["session"]) or "?", h["pid"] or "?",
                          " — you" if h["you"] else ""))
        if r["holders"] and not live:
            out.append("      no live holder — the seat is claimable")
    if hidden:
        out.append("  %d role(s) not listed: their lead_for names other repos or campaigns (%s)."
                   % (len(hidden), ", ".join(hidden)))
    return out


def shadowed_seat(cfg, session):
    """Is a CONFIG-derived campaign hiding a seat this session actually holds? (campaign, role) or None.

    THE COST OF FIXING #82, reported by the same consumer while testing that fix and worth as much
    as the original. `config.local.json` is per-CHECKOUT, and hooks have no environment, so in a
    checkout where several agents work different campaigns whichever one writes the default
    decides campaign resolution for EVERY session's hooks — not only its own. An agent holding a
    seat in another campaign keeps it in its own terminal and loses it in every guard, mid-work,
    with no event.

    Measured before this was written: claim `campaign-lead` in the default campaign, add
    `{"campaign": "some-other"}` to config, and the hook path answers `unassigned` while the
    operator's shell still answers `campaign-lead`. Correct by the precedence rule; the rule is
    not the problem, who pays is.

    ONLY WHEN THE CAMPAIGN CAME FROM CONFIG. An explicit argument or an environment variable
    belongs to THIS process — a dispatched Crawler is in its campaign because somebody put it
    there, and pointing that out every turn would be noise. A config default is the only one that
    can be somebody else's decision, and it is also the only one this can be cheap about: env-
    driven sessions skip the scan entirely.

    REPORTED, NEVER OVERRIDDEN. Resolving to the seat instead would make a config default mean
    something different depending on who reads it, which is worse than the fault it fixes. This
    hands the operator the two facts and the remedy.
    """
    if getattr(cfg, "campaign_source", None) != "config" or not session:
        return None
    root = os.path.join(cfg.root, ".showrunner", "campaigns")
    others = [None]
    try:
        others += sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d)))
    except OSError:
        pass
    for other in others:
        if other == cfg.campaign:
            continue
        try:
            # "" not None: None means "unspecified" and would re-read the very config default
            # this function exists to look past.
            # NOT `config.load`, which costs two git subprocesses per campaign directory. The root
            # and the caller's tree are already on `cfg`, and with thousands of directories the
            # per-campaign load made `whoami` outlast the SessionStart hook's timeout.
            probe = cfg.for_campaign(other or "")
        except Exception:                                           # noqa: BLE001
            continue
        for entry in roster(probe):
            holder = entry.get("holder") or {}
            if not same_session(holder.get("session"), session):
                continue
            # HELD, not merely recorded. A stale seat in another campaign is not being taken
            # from anybody, and warning about one would fire forever on abandoned state.
            if entry.get("state") != locks.HELD:
                continue
            return (other, entry.get("role"))
    return None


def _seat_lock(cfg, role, seat):
    return locks.Lock(_claims_root(cfg), "%s#%d" % (slug(role, 40), seat))


def claim(cfg, role, session, pid=None, who=None, seat=0, quiet_stale=False):
    """Take an open seat. Returns (ok, holder). Exclusivity and liveness come from locks.Lock.

    THE PID IS DISCOVERED, NOT HANDED OVER, when the caller does not supply one — because a
    claim keyed to a process that exits when the call returns is DEAD ON ARRIVAL. It reports
    success, and the very next read of the roster says STALE, so `whoami` announces the fallback
    while the claimer was told `claimed: True`. Reported from a real seating attempt, recovered
    only by walking the ancestry by hand to find the long-lived session — which is exactly what
    `util.session_pid` already does, with a `basis` that separates "proved it" from "could not
    tell". This is the same hazard `lock acquire` warns about in its own output; the roles path
    shared the mechanism and not the mitigation.

    A pid that cannot be resolved is REFUSED rather than recorded, following `lease`: a claim
    with no liveness is not a weaker claim, it is a lock nothing can ever reclaim. `pid_basis`
    travels with the holder so a reader sees which fact the liveness rests on.
    """
    lock = _seat_lock(cfg, role, seat)
    # RELABEL IN PLACE. The holder asking again for the seat it holds is not a second claim; it
    # is a new name for the same one. Before this the only way to change `who` was to release
    # and re-claim, which opens a window in which anybody may take the seat.
    state, h = lock.state()
    if state == locks.HELD and session and same_session((h or {}).get("session"), session):
        changed = bool(who) and who != (h or {}).get("who")
        if changed:
            lock.relabel(who)
        out = dict(lock.holder() or {})
        out.update({"relabeled": changed, "already_held": True})
        return True, out
    # ONE ROLE PER SESSION PER CAMPAIGN. Two roles in one campaign is one agent answering to
    # two capacities at once, and nothing downstream can say which it is acting as: `_resolved`
    # returns whichever claim it reads first. The same role in ANOTHER campaign is a different
    # claims root and is allowed.
    if session:
        for entry in roster(cfg):
            eh = entry.get("holder") or {}
            if (entry.get("role") != lock.name and entry.get("state") == locks.HELD
                    and same_session(eh.get("session"), session)):
                return False, {"role": role, "refused": "one-role",
                               "why": "this session already holds %s in %s — one role per "
                                      "session per campaign. Release it first (`showrunner role "
                                      "release %s`), or claim %s in another campaign."
                                      % (entry.get("role"),
                                         ("campaign %s" % cfg.campaign) if cfg.campaign
                                         else "the repo-wide campaign",
                                         eh.get("role") or entry.get("role", "").rsplit("#", 1)[0],
                                         role)}
    basis = "supplied"
    if pid is None:
        pid, basis = session_pid()
        if pid is None and agent_session_env():
            # Nothing at all to record, under an agent: the refusal says why, because the way
            # out differs when `ps` itself was refused (a sandbox) from when the walk found none.
            return False, {"pid_basis": basis, "role": role, "refused": "unresolved-agent",
                           "fallback_pid": None, "pid_namespace": in_pid_namespace(),
                           "ps_error": ps_refusal(),
                           "why": "no session process was found above this command, so the "
                                  "claim would have no liveness at all; it was NOT taken"}
        if pid is None:
            return False, {"pid_basis": basis, "role": role,
                           "why": "no session process could be resolved, so this claim would "
                                  "have no liveness at all and was NOT taken"}
        if not is_resolved(basis) and agent_session_env():
            # DEAD ON ARRIVAL, REFUSED. A harness named this session, so an agent ran this
            # command, and an agent's command runs in a shell that exits with it: the fallback
            # pid is that shell, and the seat would read STALE on the next call. A person's own
            # terminal (only `SHOWRUNNER_SESSION`, or nothing) keeps the fallback, because there
            # the parent is the long-lived interactive shell.
            return False, {"pid_basis": basis, "role": role, "refused": "unresolved-agent",
                           "fallback_pid": pid, "pid_namespace": in_pid_namespace(),
                           "ps_error": ps_refusal(),
                           "why": "no agent session process was found above this command, so "
                                  "the only pid to record is this command's own shell, which "
                                  "exits with it; the claim was NOT taken"}
    ok = lock.acquire(pid, who or session or "?", session=session,
                      extra={"role": role, "seat": str(seat), "pid_basis": basis},
                      quiet_stale=quiet_stale)
    return ok, lock.holder()


def release(cfg, role, pid=None, seat=0, force=False):
    """Give a seat back. Returns (ok, holder-before).

    The counterpart `claim` never had, which is why a seat could only be given up by outliving
    it or by deleting a file. The pid is discovered the same way `claim` discovers it, because
    `locks.Lock.release` checks the releaser against the recorded holder and the process calling
    a CLI verb is never the process that was recorded.
    """
    lock = _seat_lock(cfg, role, seat)
    before = lock.holder()
    if pid is None:
        pid = session_pid()[0] or os.getpid()
        # THE SEAT'S OWN SESSION MAY GIVE IT UP. Where the walk cannot reach the recorded pid
        # (a sandbox that refuses `ps`, or a claim made with `--pid`), the session id is what
        # identifies the holder, as it does for a re-seat. An empty id matches nothing.
        mine = caller_session()
        if (before and not force and str(before.get("pid")) != str(pid) and mine
                and same_session(before.get("session"), mine)):
            pid = before.get("pid")
    return lock.release(pid=pid, force=force), before


# ------------------------------------------------------------------- the seat
# THE SEAT IS DERIVED, NEVER DECLARED (#36). A consumer's prototype kept it in a one-word file
# containing `lead` or `worker`, with two PreToolUse guards gated on `^lead`. The file said
# `worker`, written mid-run, so both guards exited 0 for the remaining 16 hours — a one-word file
# was a global off switch and nothing announced its value. There is no state a session can write
# to become something else here, which is the entire point.
CRAWLER, ORCHESTRATOR, SOLO, UNKNOWN = "crawler", "orchestrator", "solo", "unknown"


def crawler_leaf(cfg):
    """The leaf the campaign record names for THIS worktree, or None. Never raises.

    Its own function because the distinction it draws is load-bearing for policy and not only for
    the announcement: a worktree `spawn` placed is a record showrunner wrote BEFORE the session
    existed, and a worktree somebody added by hand is not. Only the former may resolve to a
    working role -- otherwise `git worktree add` is a way to grant yourself one.
    """
    return crawler_leaf_detail(cfg)[0]


def crawler_entry(cfg):
    """The campaign record's entry for THIS worktree (or the scratch dir it names), or None."""
    from . import campaign as _campaign
    tree = getattr(cfg, "tree", None)
    if not tree:
        return None
    if tree == os.path.realpath(cfg.root):
        return scratch_owner(cfg)
    try:
        crawlers = _campaign.load(cfg).get("crawlers") or []
    except Exception:                                           # noqa: BLE001
        return None
    here = os.path.basename(tree)
    for c in crawlers:
        if c.get("crawler") == here:
            return c
    return None


# The verbs a Crawler runs AS A LEAD resolve to the campaign it leads; everything about its own
# leaf (close, park, show, brief, its hooks) stays in the campaign that dispatched it.
LEAD_VERBS = ("add", "spawn", "ready", "status", "reconcile", "integrate", "plan", "dep",
              "list", "edit", "carry", "resume", "role claim", "role release", "role roster",
              "design ack", "design unack")


def sub_campaign_name(parent, leaf):
    """The campaign a Crawler on `leaf` leads: named from its own leaf, under its parent's."""
    return "%s/%s" % (parent or "repo-wide", leaf)


def lead_config(cfg):
    """The config for the campaign THIS Crawler leads, or None when it is not a recorded Crawler.

    DERIVED, NEVER DECLARED. Nothing a Crawler sets decides this: its tree is named by its
    parent's record, so its sub-campaign is `<parent>/<leaf>` and its trunk is its own worktree.
    The campaign it stands in comes from its session binding, which `spawn --launch` writes.
    An explicit campaign, or SHOWRUNNER_CAMPAIGN, is an OVERRIDE and derives nothing: a launched
    Crawler does not inherit that variable (`dispatch.crawler_env` drops it), so in a Crawler it
    is set only on purpose, to read the parent campaign from inside the Crawler.
    """
    if getattr(cfg, "lead_of", None) or \
            getattr(cfg, "campaign_source", None) in ("explicit", "environment"):
        return None
    entry = crawler_entry(cfg)
    if not entry or not entry.get("leaf"):
        return None
    from . import config as _config
    name = sub_campaign_name(cfg.campaign, entry["leaf"])
    sub = _config.load(getattr(cfg, "here", None) or cfg.tree, campaign=name)
    raw = entry.get("worktree") or ""
    trunk = raw if os.path.isabs(raw) else os.path.join(cfg.root, raw)
    sub.trunk = os.path.realpath(trunk) if raw else cfg.tree
    sub.lead_of = {"parent": cfg.campaign, "leaf": entry["leaf"], "parent_cfg": cfg,
                   "crawler": entry.get("crawler"), "branch": entry.get("branch")}
    return sub


def scratch_owner(cfg):
    """The campaign record's entry for the Crawler whose scratch dir THIS config stands in.

    #104: a Crawler's scratch dir is in the main checkout, so a write there resolved to the
    `orchestrator` seat and its fallback — `spawn` printed the path as the Crawler's and the
    Crawler could not write it. The record names each Crawler's scratch dir exactly as it names
    its worktree, so the same rule applies to both: only a directory the record NAMES resolves.
    """
    from . import campaign as _campaign
    here = getattr(cfg, "here", None)
    if not here:
        return None
    try:
        crawlers = _campaign.load(cfg).get("crawlers") or []
    except Exception:                                           # noqa: BLE001
        return None
    for c in crawlers:
        if not c.get("scratch"):
            continue
        sp = os.path.realpath(cfg.abspath(c["scratch"]))
        if here == sp or here.startswith(sp + os.sep):
            return c
    return None


def crawler_leaf_detail(cfg):
    """(leaf, why). The leaf the campaign record names for THIS worktree, and how it knows.

    THREE OUTCOMES WORE ONE FACE, and the middle one cost a reporter four dispatches (#85):
    a record naming this tree, a record that does not, and a record that could not be read or
    was looked for in a DIFFERENT CAMPAIGN all returned the same bare `None`. The announcement
    built on it then said "no campaign record names it, so it was not placed by spawn" — which
    reads as a fact about the record and was a fact about which record was opened. The record
    named the tree the whole time; the session was resolving another campaign.

    `why` always names the campaign that was searched, because the failure this exists to expose
    is precisely "looked in the wrong one" and no message that omits the campaign can say it.
    """
    from . import campaign as _campaign

    tree = getattr(cfg, "tree", None)
    if not tree:
        return None, "no worktree path is known for this session"
    owner = scratch_owner(cfg) if tree == os.path.realpath(cfg.root) else None
    if owner:
        return owner.get("leaf"), ("the campaign record for %s names this scratch dir for %s"
                                   % (cfg.campaign or "(repo-wide)", owner.get("crawler")))
    here = os.path.basename(tree)
    where = cfg.campaign or "(repo-wide)"
    try:
        crawlers = _campaign.load(cfg).get("crawlers") or []
    except Exception as exc:                                    # noqa: BLE001
        # COULD NOT READ IS NOT EMPTY. Kept distinct from the no-match case below rather than
        # folded into it, for the reason the rest of this repo keeps repeating: an unreadable
        # record and a record that says nothing produce the same silence and need opposite
        # responses — repair one, accept the other.
        return None, ("the campaign record for %s could not be read (%s), which is not the "
                      "same as it not naming this tree" % (where, exc))
    for c in crawlers:
        if c.get("crawler") == here:
            return c.get("leaf"), "the campaign record for %s names its leaf" % where
    if not crawlers:
        return None, ("campaign %s records no Crawlers at all — if this tree was placed by "
                      "`spawn`, this session is resolving a DIFFERENT campaign than the one "
                      "that placed it (see `showrunner campaign show`)" % where)
    return None, ("campaign %s records %d Crawler(s) and none is %s, so this tree was not "
                  "placed by spawn into it" % (where, len(crawlers), here))


def crawler_scratch(cfg, session=None):
    """This Crawler's scratch directory as an ABSOLUTE path, or None. Never raises.

    ASKED FROM ANYWHERE, ANSWERED BY SESSION (#89). A guard decides a write by resolving the
    TREE the target path is in and asking from there — reasonable, and it means a write into the
    Crawler's own scratch dir is judged from the MAIN checkout, where this used to answer None
    because the main checkout is not a Crawler's tree. The record names each Crawler's session
    as well as its tree, so when the tree does not identify one, the session does. Matched with
    `same_session`, so an absent id never matches an absent id. This PUBLISHES a path and grants
    nothing — whether to allow the write stays the guard's decision.

    WHY A GUARD NEEDS THIS FROM US (#86). The scratch dir is deliberately OUTSIDE the worktree:
    `gc` reports the scratch of dead Crawlers precisely because it "may hold the only copy of
    real work", so it has to outlive the tree it belonged to. A boundary guard that refuses
    writes outside the worktree is therefore correct AND will refuse the one directory `spawn`
    tells the Crawler to use.

    A consumer's guard solved that by allowlisting the documented default scratch root, and
    campaign scoping then moved the real path to .showrunner/campaigns/<campaign>/scratch/<crawler>. Two Crawlers hit the
    mismatch in one session and each invented a different workaround, so the evidence a leaf was
    meant to leave behind landed somewhere unpredictable.

    The fix is not to move the directory, which would break the outlive-the-tree property, and
    not to widen the guard, which is the consumer's file and cannot be fixed from here. It is to
    STATE the path, so a guard can ask instead of guessing. Exposed through `whoami --porcelain`
    for the same reason the resolved role is: a hook that has to recompute what this tool
    already knows will eventually compute something else.
    """
    from . import campaign as _campaign

    tree = getattr(cfg, "tree", None)
    here = os.path.basename(tree) if tree else None
    try:
        crawlers = _campaign.load(cfg).get("crawlers") or []
    except Exception:                                           # noqa: BLE001
        return None

    def _abs(c):
        raw = c.get("scratch")
        if not raw:
            return None
        return raw if os.path.isabs(raw) else os.path.join(cfg.root, raw)

    for c in crawlers:
        if here and c.get("crawler") == here:
            return _abs(c)
    for c in crawlers:
        if same_session(c.get("session"), session):
            return _abs(c)
    return None


def seat(cfg):
    """Where this session STANDS. Returns (seat, evidence). Never raises.

    Derived from two facts THE CONFIG already carries: the tree it was loaded from against the
    main checkout it resolved to, and whether this repo carries a campaign. UNKNOWN is a real
    answer and is announced as one — an announcer that cannot tell and says nothing is
    indistinguishable from a healthy one, which is exactly how the reported failure went
    unnoticed for a whole run.

    ANSWERED FROM `cfg`, NEVER FROM THE AMBIENT PROCESS. This ran two `git rev-parse` calls
    against `os.getcwd()` while taking a config it used only for the campaign record, so it
    answered about wherever the process happened to stand rather than about the repo it was
    handed. Every caller inside a linked worktree got CRAWLER for a config built elsewhere, the
    `seat_roles` mapping never fired, and five assertions failed in every worktree and nowhere
    else — a defect that presents as "the suite is flaky in worktrees" and is really a function
    disagreeing with its own argument.

    `cfg.root` is NOT the fix and must not be substituted for `cfg.tree`: it resolves through
    `--git-common-dir` and so is the main checkout from every worktree, which would make every
    seat an ORCHESTRATOR. It is one HALF of the comparison; `cfg.tree` is the other.
    """
    from . import campaign as _campaign

    tree = getattr(cfg, "tree", None)
    if not tree:
        return UNKNOWN, ("this config does not record which working tree it was loaded from, so "
                         "neither seat can be derived — said rather than guessed from the "
                         "process's own directory, which is a fact about the caller and not "
                         "about this repo")
    main = os.path.realpath(cfg.root)

    if tree != main:
        leaf, why = crawler_leaf_detail(cfg)
        return CRAWLER, ("standing in a linked worktree (%s); %s%s"
                         % (os.path.basename(tree), why,
                            " %s" % leaf if leaf else ""))

    owner = scratch_owner(cfg)
    if owner:
        return CRAWLER, ("standing in %s's scratch dir, which the campaign record names for it "
                         "(leaf %s)" % (owner.get("crawler"), owner.get("leaf")))
    try:
        crawlers = _campaign.load(cfg).get("crawlers") or []
    except Exception:                                           # noqa: BLE001
        return UNKNOWN, "the campaign record could not be read, so this cannot tell an "\
                        "orchestrator from a solo session"
    if crawlers:
        return ORCHESTRATOR, ("standing in the main checkout of a repo that carries a campaign "
                              "(%d recorded Crawler(s))" % len(crawlers))
    return SOLO, ("standing in the main checkout, and no campaign has been started here — this "
                  "is said rather than left to look like an idle orchestrator")


def enforced_lines(role_def, write_guard=False):
    """The ENFORCED block, GENERATED from the role's own fields (#40).

    Announcement prose in one place and enforcement in another is two independent statements of
    one policy, free to disagree — and a session told something no guard enforces has been given
    a rule that is not one. So every line here is derived from a field a guard actually reads.
    `notes` is deliberately NOT included: it is consumer prose and is announced separately as
    unchecked.

    AND THE LABEL HAD TO SPLIT, because that promise was not true of every line (#77). This
    block printed `ENFORCED` over `may NOT write: **` — and showrunner ships NO write guard.
    `writes` appears in exactly three places here: the field list, this printer, and the
    porcelain a CONSUMER'S hook reads. So the strongest thing showrunner can honestly say about
    it is that it published the policy; whether anything enforces it is a fact about the
    consumer's registration, which showrunner does not perform and cannot see.

    A reporter lost half an hour to that: the seat said ENFORCED on both lines, they worked
    normally, and the write guard turned out to be registered for Write|Edit|NotebookEdit and
    not Bash — so every heredoc, `sed -i`, `tee` and redirection went through. Announcing
    enforcement you do not perform is worse than announcing nothing, because it is the sentence
    that stops somebody checking.

    Returns (label, text) pairs. `ENFORCED` means a showrunner guard refuses it; `PUBLISHED`
    means showrunner states it and something of yours has to act on it.

    `write_guard` is whether showrunner's OWN write guard is registered on Bash and an edit tool
    (#95) — then `writes` is enforced here and says so. Never assumed: a guard nobody registered
    enforces nothing, and the label is a claim about registration, not about the code existing.
    """
    wlabel = "ENFORCED" if write_guard else "PUBLISHED"
    d = role_def or {}
    out = []
    may = d.get("may_create") or []
    out.append(("ENFORCED", "may dispatch: %s"
                % (", ".join(may) if may else
                   "NOTHING — `spawn --launch` and `dispatch guard` both refuse from this seat")))
    w = d.get("writes")
    # This printed `writes: {'deny': ['**']}` — a Python repr in the block whose entire job is to
    # be the readable, generated statement of what a guard enforces. Rendered per shape rather
    # than assumed: the suite's fixture is a LIST of allowed globs, and a consumer may reasonably
    # hand a mapping. Anything else is printed as-is rather than crashed on, because a renderer
    # that raises takes the whole announcement down and silence is the one unacceptable outcome.
    if isinstance(w, (list, tuple)) and w:
        out.append((wlabel, "may write: %s" % ", ".join(str(x) for x in w)))
    elif isinstance(w, dict):
        if w.get("deny"):
            out.append((wlabel, "may NOT write: %s"
                        % ", ".join(str(x) for x in w["deny"])))
        if w.get("allow") and not w.get("deny"):
            out.append((wlabel, "may write: %s"
                        % ", ".join(str(x) for x in w["allow"])))
    elif w:
        out.append((wlabel, "writes: %s" % w))
    if d.get("reports_to"):
        out.append(("ENFORCED", "reports to: %s" % d["reports_to"]))
    if d.get("acquire"):
        out.append(("ENFORCED", "acquired by: %s" % d["acquire"]))
    return out


# A MANIFEST, NOT A POINTER (#36). Telling a session where to read is the same bet that just
# lost: the reported run had showrunner installed, wired, and a campaign with 38 leaves done, and
# the orchestrator still hand-rolled `git worktree add` 42 times. The load-bearing lines are
# carried HERE, at every session boundary, because that is the only place they are certain to be
# read. It is paid for at every start and every compaction, which is the price of it working.
def verb_inventory():
    """Every top-level verb, DERIVED FROM THE PARSER that defines them.

    A compacted agent that cannot remember what the tool does reaches for what it already
    knows — `git worktree add`, a raw `claude -p`, a hand-rolled todo list — and the tool it
    was told to use in hour one is unused by hour six. Reported exactly that way: an agent
    several compactions deep "wasn't even using it". Naming three verbs, as the seat manifest
    does, answers "how do I dispatch" and not "what else is there".

    NEVER A HAND-WRITTEN LIST. A second enumeration of the verbs is a list that goes stale the
    first time somebody adds one, and a stale inventory is worse than none: it teaches that the
    missing verb does not exist. argparse already holds the only authoritative copy.

    Returns [] rather than raising. whoami's one forbidden outcome is silence, so a failure
    here must cost the inventory line and nothing else.
    """
    try:
        import argparse as _argparse

        from .cli import build_parser
        for action in build_parser()._actions:
            if isinstance(action, _argparse._SubParsersAction):
                return sorted(action.choices)
    except Exception:                                           # noqa: BLE001
        pass
    return []


# WHICH INDEX EACH SEAT READS. A seat missing here could not be derived, and gets every verb.
_SEAT_INDEX = {CRAWLER: "worker", ORCHESTRATOR: "lead", SOLO: "lead"}


def tools_index(seat, sr="showrunner"):
    """The `guide --index` lines for `seat`. Returns lines, never raises.

    whoami prints this only for a seat with no short list (`SEAT_NEXT_VERBS`), and after a crash.

    A seat that could not be resolved gets the unfiltered index and is told why, rather than a
    guess at which half it needs. A failure costs the index and says so; whoami's one forbidden
    outcome is silence.
    """
    try:
        from .cli import guide_index
        role = _SEAT_INDEX.get(seat)
        lines = guide_index(role, sr)
    except Exception as exc:                                    # noqa: BLE001
        return ["showrunner: NO TOOLS INDEX — `guide --index` failed (%s: %s). `%s guide` "
                "lists every verb." % (type(exc).__name__, exc, sr)]
    if not role:
        lines.insert(0, "The seat was not resolved, so this is every verb rather than the ones "
                        "for your seat.")
    return lines


# THE FEW VERBS EACH SEAT REACHES FOR FIRST, which is what the greeting prints. The greeting is
# printed at SessionStart and after every compaction, so it is cached into every request of every
# wired session; the full index cost most of it and `guide` already carries it. Names only: each
# line's purpose is read off the parser, the same text `guide` prints, so the two cannot disagree
# about what a verb is for. Every name must be a verb in that seat's index (`_SEAT_INDEX`), which
# the suite checks. A seat missing here gets the full index from `tools_index`.
#
# A Crawler's: `show` reads its leaf, `check` compares the suite against the base, `lock run` is
# how its brief says to consume a serialized resource, `park` and `close` end a claim.
SEAT_NEXT_VERBS = {
    ORCHESTRATOR: ("status", "ready", "add", "spawn", "show", "integrate", "close"),
    SOLO: ("status", "ready", "add", "spawn", "show", "integrate", "close"),
    CRAWLER: ("show", "check", "lock run", "park", "close"),
}


def next_steps(seat, sr="showrunner"):
    """The greeting's short verb list for `seat`, then where the rest is. Returns lines, never raises.

    A seat with no short list (one that could not be resolved) gets `tools_index`, which is every
    verb and says why. A listed name the parser does not have is printed as missing rather than
    dropped, because a list that quietly shrinks reads as a tool with fewer verbs.
    """
    verbs = SEAT_NEXT_VERBS.get(seat)
    role = _SEAT_INDEX.get(seat)
    if not verbs or not role:
        return tools_index(seat, sr)
    try:
        from .cli import _index_purpose, build_parser, guide_entries
        purposes = {e["verb"]: e["purpose"] for e in guide_entries(build_parser())
                    if not e["hook"] and role in e["roles"]}
    except Exception as exc:                                    # noqa: BLE001
        return ["showrunner: NO TOOLS LIST — the guide could not be read (%s: %s). `%s guide` "
                "lists every verb." % (type(exc).__name__, exc, sr)]
    width = max(len(v) for v in verbs)
    out = ["showrunner tools — the ones this seat reaches for first:"]
    for verb in verbs:
        if verb in purposes:
            out.append("  %-*s  %s" % (width, verb, _index_purpose(purposes[verb])))
        else:
            out.append("  %-*s  NOT A VERB IN THIS BUILD's %s index" % (width, verb, role))
    out.append("everything else: `%s guide --index --role %s`, one line per verb; "
               "`guide <verb>` says when to use one, with an example" % (sr, role))
    return out


def note_bytes(notes):
    """The UTF-8 size of a role note as configured: a string as is, a list joined by newlines."""
    if notes is None:
        return 0
    text = notes if isinstance(notes, str) else "\n".join(str(n) for n in notes)
    return len(text.encode("utf-8"))


def campaign_state(cfg):
    """WHAT THE CAMPAIGN IS DOING, counted from the graph rather than named.

    "Which campaign am I on" is not answered by a name. A name is a label an agent can hold
    and still not know whether there is work, whether it is blocked, or whether it is finished
    — and the reported failure was an agent that had lost the campaign entirely across
    compactions. The counts ARE the identity: 12 ready and 3 running is a different situation
    from 0 ready and 41 closed, and an agent that knows which one it is in cannot mistake a
    finished campaign for an idle one.

    Derived every call. A cached summary is a second copy of the graph, free to disagree with
    it, and disagreement here reads as authority because it arrives in the same breath as the
    seat.

    Returns None when the graph cannot be read, and the caller SAYS so — "cannot tell" and
    "nothing to do" are the two answers this repo keeps collapsing.
    """
    try:
        from . import graph as _graph

        g = _graph.open_graph(cfg, readonly=True)
        rows = g.list()
        ready = len(g.ready())
    except Exception:                                           # noqa: BLE001
        return None
    counts = {}
    for row in rows:
        key = (row.get("status") or "?")
        counts[key] = counts.get(key, 0) + 1
    return {"total": len(rows), "ready": ready, "by_status": counts}


_SEAT_MANIFEST = {
    ORCHESTRATOR: [
        "You dispatch through the tool, never around it:",
        "    {sr} spawn <leaf> --actor <name> --launch",
        "A raw `claude -p` gets no worktree, no lease, no claim a reaper can reclaim, no",
        "leaf-scoped stop gate and no room. That path was taken 42 times in one real run and",
        "every guarantee was absent for all 42.",
        "`{sr} ready` is the only discovery surface; `{sr} plan` says what may run together.",
    ],
    CRAWLER: [
        "You work ONE leaf, in THIS tree, and close through the gate:",
        "    {sr} close <leaf> --proof <path> --premise holds|partial|refuted|unverifiable",
        "Verify the premise against the real source FIRST — a refuted premise is a successful",
        "outcome, not a failure. Your report is read by an orchestrator that cannot cheaply",
        "check it, so a confident wrong sentence costs more than a wrong commit.",
    ],
    SOLO: [
        "No campaign has been started in this checkout. Nothing here is orchestrating anything,",
        "and that is stated rather than left to look like an idle orchestrator.",
        "    {sr} add <title>     then     {sr} spawn <leaf> --launch",
    ],
    UNKNOWN: [
        "THE SEAT COULD NOT BE DERIVED, so nothing below is known to apply to you. This is not",
        "a quiet pass: an announcer that cannot tell and says nothing is indistinguishable from",
        "a healthy one, which is how a broken one went unnoticed for a whole run.",
        "    {sr} doctor",
    ],
}


# THE SAME MANIFEST, AFTER A COMPACTION (#133). The session acted on the long form at startup; what
# it loses in a compaction is the instruction, not the argument for it. So each keeps its commands
# and says its reason in one line. A seat missing here (UNKNOWN) gets the startup form: it is a
# failure state, and that is said in full every time.
_SEAT_MANIFEST_COMPACT = {
    ORCHESTRATOR: [
        "You dispatch through the tool, never around it:",
        "    {sr} spawn <leaf> --actor <name> --launch",
        "A raw `claude -p` gets no worktree, lease, claim, leaf stop gate or room.",
        "`{sr} ready` is the only discovery surface; `{sr} plan` says what may run together.",
    ],
    CRAWLER: [
        "You work ONE leaf, in THIS tree, and close through the gate:",
        "    {sr} close <leaf> --proof <path> --premise holds|partial|refuted|unverifiable",
        "Verify the premise against the real source first; refuted is a successful outcome.",
    ],
    SOLO: [
        "No campaign has been started in this checkout.",
        "    {sr} add <title>     then     {sr} spawn <leaf> --launch",
    ],
}


def reseat_after_reload(cfg, session):
    """A seat whose SESSION still matches but whose PID is gone: rebind it. Returns a note or "".

    THE PROBLEM, reported by an operator. Reloading a VS Code window loses the seat every time.
    Nothing is broken — a seat's liveness is a pid discovered by walking the ancestry, the
    reload restarts the extension host under a NEW pid, the old one is dead, so `locks` correctly
    reports STALE and the resolver skips it. Correct, and useless: the same logical session comes
    back, cannot see its own seat, and has to re-claim by hand every time.

    THE DISCRIMINATOR IS THE SESSION ID, and it works because the two facts age differently —
    measured on this machine: the Claude session id is unchanged across a window reload while the
    pid is not. So "same session, dead pid" is exactly a reload, and it is safe to rebind: the
    only party that could hold that seat is the session asking for it.

    THREE ANSWERS, NOT TWO, and the third is why this cannot be a blind swap:

      old pid DEAD      rebind, and SAY a reload happened — the caller may owe setup it did
                        before, and a silent re-seat is indistinguishable from never losing it.
      old pid ALIVE     REFUSE. Two live processes carrying one session id is what
                        `claude --resume` produces, and taking the seat from one of them is
                        acting on the reading this repo never permits — that a resource whose
                        owner is demonstrably running can be reassigned. Reported, never taken.
      session EMPTY     refuse, on either side. A seat claimed without a session id records "",
                        and matching "" to "" would let any session with no id inherit any
                        unidentified seat. The absent value must not be a key.

    Best-effort and never raises: this runs inside the announcement path, whose one forbidden
    outcome is silence.
    """
    if not session:
        return ""
    try:
        for entry in roster(cfg):
            holder = entry.get("holder") or {}
            if not same_session(holder.get("session"), session):
                continue
            recorded = str(holder.get("pid") or "")
            mine, basis = session_pid()
            if not mine or not is_resolved(basis) or recorded == str(mine):
                return ""
            if pid_alive(recorded):
                # NOT REBOUND, and the message must not imply you were denied the ROLE — you
                # were not. `resolved_role` matches on the session id, so both processes
                # resolve to this seat; what does not happen is the recorded pid moving. The
                # first wording said "the seat was NOT taken" and the very next line announced
                # the role, which is two true statements arranged to read as a contradiction.
                return ("NOTE: seat %s records pid %s, which is STILL ALIVE, and you are a "
                        "different process under the same session id — which is what "
                        "`claude --resume` produces. You BOTH resolve to this role, because the "
                        "session is the unit of identity here. The recorded pid was left alone: "
                        "a seat whose holder is demonstrably running is not reassignable, and a "
                        "reload is the case this rebinds for. If two live processes acting as "
                        "%s is not what you want, release it from one of them."
                        % (entry.get("role"), recorded, holder.get("role") or entry.get("role")))
            role = holder.get("role") or entry.get("role")
            # QUIET: the stale holder is this same session, and the line below says so. The
            # generic "reclaiming stale lock" note read as an alarm about somebody else.
            try:
                ok, _ = claim(cfg, role, session, who=holder.get("who"),
                              seat=int(holder.get("seat") or 0), quiet_stale=True)
            except locks.Unwritable as exc:
                return ("seat %s could not be re-taken after a reload: %s" % (role, exc))
            if ok:
                return ("RE-SEATED after a reload: %s was held by pid %s, which is gone, and "
                        "this session's id is the same — so the seat came back to you rather "
                        "than needing a re-claim. If you did setup when you first took it, do "
                        "it again: the process changed even though the session did not."
                        % (role, recorded))
            return ("seat %s could not be re-taken after a reload (its pid %s is gone). "
                    "Claim it by hand." % (role, recorded))
    except Exception:                                           # noqa: BLE001
        return ""
    return ""


def resolution(cfg, session=None):
    """Everything a guard needs in order to enforce, as DATA. Returns a dict.

    THE ANNOUNCEMENT AND THE POLICY COME FROM HERE, both of them. `whoami` renders this and
    `whoami --porcelain` prints it, so the prose cannot drift from the answer a guard acts on.

    That is not hypothetical tidiness. `whoami` emitted prose and nothing else, so a hook author
    who needed the resolved role had no way to ask for it and reimplemented the resolver. A
    consumer's write guard carried such a copy; when a seat learned to resolve through
    `seat_roles` the copy did not, so the announcement said one role while the guard enforced the
    deny-everything fallback, and a session was correctly unable to edit the file it had been
    dispatched to edit. Two statements of one policy, free to disagree — which is the failure
    `enforced_lines` exists to prevent INSIDE the announcement, arriving from outside it.

    `enforced` is the field to branch on, and it is false whenever showrunner is enforcing
    nothing — no definitions, or definitions it could not read. A guard must not read a null
    `role` as "no restriction"; that is the fail-open reading, and `problems` says which it is.
    """
    where, evidence = seat(cfg)
    defs, problems = spec(cfg)
    role, how = (None, None)
    if defs and not problems:
        role, how = _resolved(cfg, session, defs)
    d = (defs.get(role) or {}) if role else {}
    return {
        "version": PORCELAIN_VERSION,
        "seat": where,
        "evidence": evidence,
        "campaign": cfg.campaign,
        "role": role,
        "how": how,
        "enforced": bool(role),
        "policy": {"writes": d.get("writes"), "may_create": d.get("may_create") or [],
                   "reports_to": d.get("reports_to"), "acquire": d.get("acquire")},
        "notes": d.get("notes"),
        # False only when the role says so: the note is the project's rules, and a compaction is
        # exactly when the session lost them, so the default re-prints it (#133).
        "note_on_compact": d.get("note_on_compact") is not False,
        "problems": list(problems),
        "ignored_seat_mappings": seat_roles(cfg)[1],
        "ignored_project_grants": ignored_project_grants(cfg),
        # THE ONE PATH OUTSIDE THE WORKTREE A CRAWLER IS SUPPOSED TO WRITE (#86). Null for any
        # session that is not a Crawler placed by spawn, which is the honest answer rather than
        # a default a guard would then allowlist for everybody.
        "scratch": crawler_scratch(cfg, session),
    }


def whoami(cfg, session=None, source=None):
    """What this session is, what it may do, and what it may not. Returns a list of lines.

    Printed at SessionStart, whose `compact` source is where the last one was lost:
    every compaction refreshed the harness that owned those seams and eroded the tool that did
    not. A rule that survives only until the next compaction is a rule for the first hour.

    TWO SHAPES (#133). `source` is SessionStart's: on `compact` (`is_compact`) the greeting keeps
    every line a compacted session needs to keep working through the tool — seat, campaign and
    its counts, the gates, the short verb list, the role note — and says the prose it already
    acted on at startup in one line each. Every other source, unknown or absent included, gets
    the startup greeting. A role with `note_on_compact: false` gets a one-line pointer to
    `whoami --note` in place of its note after a compaction.
    """
    from .brief import sr_bin

    compact = is_compact(source)

    sr = sr_bin(cfg)
    # BEFORE RESOLVING, because a reload's whole symptom is that resolution answers `fallback`
    # while the seat is sitting there with a dead pid. Doing it here means the seat is back
    # before the announcement describes it, so the session is not told it is unassigned and then
    # separately told it was re-seated.
    #
    # THE ANNOUNCEMENT IS THE RIGHT CHANNEL and not a convenience: SessionStart, on startup,
    # resume and compact alike, is the moment a reloaded session is guaranteed to read, which is
    # the same argument that put `whoami` there. A re-seat that only `doctor` mentioned would be a notice
    # in a channel nobody reads on the turn it matters — the #71 shape.
    reseat = reseat_after_reload(cfg, session)
    r = resolution(cfg, session)
    where = r["seat"]

    out = ["showrunner: you are the %s here." % where.upper(), "  %s." % r["evidence"]]
    if reseat:
        out.append("  %s" % reseat)

    # THE PIN THE HOOKS RUN, SAID HERE RATHER THAN ONLY IN `doctor`. The self-vendored pin goes
    # stale silently, and it cost something twice in one day: a consumer's `reach` gate went
    # quiet for every call because the pin predated the verb, and after a reload this very
    # announcement printed wording replaced in #77 because the pin was sixteen commits behind.
    # `doctor` reported both, accurately, to nobody — it is read only by somebody who runs it,
    # and the moment that matters is the moment a session starts trusting its guards.
    #
    # Same argument as the re-seat line above, and the #71 shape it names: a notice in a channel
    # nobody reads on the turn it matters is not a notice. Only the NOT-ok states print, because
    # a line on every healthy session is how the one that matters gets skimmed.
    try:
        from . import pin as _pin
        _state = _pin.self_pin_state(cfg, sr)
    except Exception:                                               # noqa: BLE001
        # A stale-pin notice must never be the thing that breaks the announcement it rides on.
        _state = None
    if _state and _state[0] != "ok":
        out.append("  %s" % _state[1])

    # A CONFIG DEFAULT CAN TAKE A SEAT SOMEBODY IS HOLDING. `config.local.json` is per-CHECKOUT
    # and hooks carry no environment, so in a checkout where several agents work different
    # campaigns, whichever one writes the default decides resolution for EVERY session's hooks.
    # The holder keeps the seat in their own terminal and loses it in every guard, mid-work, with
    # no event — and the fault is visible only from the hooks, which is where nobody looks.
    #
    # SAID HERE for the same reason the re-seat and the stale pin are: this is the one message a
    # session and a guard both read. Reported, never overridden — resolving to the seat instead
    # would make one config default mean different things to different readers.
    try:
        _shadow = shadowed_seat(cfg, session)
    except Exception:                                               # noqa: BLE001
        _shadow = None
    if _shadow:
        _other, _role = _shadow
        out.append("  NOTE: this checkout's config names campaign %r, and you hold %s in %s — so "
                   "every hook resolves %r and reports you as the fallback while your own "
                   "terminal still shows the seat. The config default is per-CHECKOUT and shared "
                   "with every session here. Either `export SHOWRUNNER_CAMPAIGN=%s` for this "
                   "session (empty names the repo-wide campaign, and is not the same as leaving "
                   "it unset), or change `campaign` in .showrunner/config.local.json."
                   % (cfg.campaign, _role, _other or "the repo-wide default campaign",
                      cfg.campaign, _other or ""))
    if r["campaign"]:
        out.append("  campaign: %s" % r["campaign"])
    # A CRAWLER STANDS IN TWO CAMPAIGNS and has to be told which verb answers in which: its own
    # leaf is in the one that dispatched it, and whatever it dispatches goes into the one it
    # leads. Derived from the record, so it is said only for a tree the record names.
    if where == CRAWLER:
        _entry = crawler_entry(cfg)
        if _entry and _entry.get("leaf"):
            out.append("  your leaf: %s in %s (close, park, show and your hooks answer there)"
                       % (_entry["leaf"], cfg.campaign or "the repo-wide campaign"))
            out.append("  you lead: %s (%s answer there; your children branch from your branch "
                       "and integrate into it)"
                       % (sub_campaign_name(cfg.campaign, _entry["leaf"]),
                          ", ".join(LEAD_VERBS)))

    # WHAT THE CAMPAIGN IS DOING, before the seat manifest. The reported failure is an agent
    # several compactions deep that had lost which campaign it was on and stopped using the
    # tool at all. The seat lines answer "how do I dispatch"; they never answered "is there
    # anything to dispatch", and an agent that cannot tell a finished campaign from an idle one
    # has no reason to consult the tool again.
    state = campaign_state(cfg)
    if state is None:
        out.append("  campaign work: THE GRAPH COULD NOT BE READ, so this cannot tell you "
                   "whether there is work — which is not the same as there being none.")
    elif state["total"]:
        parts = ", ".join("%d %s" % (n, k)
                          for k, n in sorted(state["by_status"].items(), key=lambda kv: -kv[1]))
        out.append("  campaign work: %d leaf/leaves — %s; %d READY to dispatch now."
                   % (state["total"], parts, state["ready"]))
        if not state["ready"] and compact:
            out.append("  Nothing is ready: `%s status` says whether it is finished or claimed."
                       % sr)
        elif not state["ready"]:
            out.append("  Nothing is ready: either the graph is finished or every ready leaf is "
                       "claimed. `%s ready` and `%s status` say which." % (sr, sr))

    manifest = (_SEAT_MANIFEST_COMPACT if compact else _SEAT_MANIFEST).get(where)
    if manifest is None:
        manifest = _SEAT_MANIFEST.get(where, [])
    for line in manifest:
        out.append("  " + line.replace("{sr}", sr))

    # THE TOOL, so a compacted agent reaches for it instead of for what it already knows: the
    # few verbs this seat uses most, read off the parser, and where every other verb is. The
    # full index is one `guide` away and was most of this greeting's size, on every request.
    out.extend("  " + line for line in next_steps(where, sr))

    if r["problems"]:
        out.append("  ROLE DEFINITIONS UNREADABLE: %s" % r["problems"][0])
        out.append("  Nothing below is enforced, and that is said rather than left blank.")
    elif r["enforced"]:
        out.append("  role: %s (%s)" % (r["role"], r["how"]))
        # A MAPPING THAT WAS DROPPED is announced next to the role it did not produce. Silently
        # falling back is how a session ends up told it is `unassigned` while a file it cannot
        # see says otherwise, with nothing connecting the two.
        for msg in r["ignored_seat_mappings"]:
            out.append("  SEAT MAPPING IGNORED: %s" % msg)
        if r["role"] == FALLBACK:
            out.extend(_fallback_remedy(cfg, session, where, sr))
        from .lease import write_guard_enforces
        _wg = write_guard_enforces(cfg)
        for label, line in enforced_lines(r["policy"], write_guard=_wg):
            out.append("    %-9s %s" % (label, line))
        _published = any(label == "PUBLISHED"
                         for label, _ in enforced_lines(r["policy"], write_guard=_wg))
        if _published and compact:
            out.append("    PUBLISHED means stated, not enforced: a hook of yours must cover Bash "
                       "too (`showrunner doctor` checks).")
        elif _published:
            # SAID EVERY TIME, beside the line it qualifies. showrunner has no write guard: it
            # publishes `writes` and a hook of YOURS enforces it. The reporter's was registered
            # for Write|Edit|NotebookEdit and not Bash, so every heredoc, `sed -i`, `tee` and
            # `>` redirection went through while this block said ENFORCED.
            out.append("    PUBLISHED means showrunner STATES it and does not enforce it — a "
                       "hook of yours must,")
            out.append("    and it must cover Bash or a heredoc walks straight past it. "
                       "`showrunner doctor` checks.")
            out.append("    showrunner's own write guard does both: `showrunner worktree "
                       "register --write-guard` wires it (opt-in), and this line then reads "
                       "ENFORCED.")
        if r["notes"] and compact and not r["note_on_compact"]:
            # THE ROLE OPTED OUT of the re-print. Where the note is and how to read it, in its
            # place: a note the session cannot find again is a rule it no longer has.
            out.append("    note: %d bytes, not re-printed after a compaction (note_on_compact is "
                       "false in %s) — `%s whoami --note` prints it."
                       % (note_bytes(r["notes"]), USER_PATH, sr))
        elif r["notes"]:
            # `%s` on a list prints a Python repr on one line, so a multi-line note arrives as an
            # unreadable wall — and an announcement nobody can read is one that did not happen.
            # A string stays one line; a list becomes lines.
            out.append("    note")
            for line in ([r["notes"]] if isinstance(r["notes"], str) else r["notes"]):
                out.append("      " + str(line))
            out.append("    ...which is prose your project wrote. Nothing checks it.")
            # WHAT THE NOTE COSTS. Its text is the operator's call and is printed as written;
            # its size is said so they can see it is paid on every request of every session.
            if compact:
                _when = "re-printed after each compaction"
            elif r["note_on_compact"]:
                _when = ("printed at every start and compaction; `\"note_on_compact\": false` "
                         "replaces it with a pointer after a compaction")
            else:
                _when = ("printed at start; after a compaction a pointer to `whoami --note` "
                         "replaces it")
            out.append("    (the note is %d bytes, from %s, and is %s)"
                       % (note_bytes(r["notes"]), USER_PATH, _when))
    else:
        out.append("  no roles are defined, so no dispatch policy is enforced for any seat.")

    # OUTSIDE THE BRANCHES ON PURPOSE. A project whose role definitions were refused must hear it
    # in every state of the user-level file, and the state where it matters most is the one where
    # that file is EMPTY: before this change the project's roles were the only ones such a repo
    # had, so the refusal takes a working role system down to none. A silent drop there looks
    # exactly like "roles were never configured".
    for msg in r["ignored_project_grants"]:
        out.append("  PROJECT ROLES IGNORED: %s" % msg)
    return out


def _claimable_here(cfg, session, defs):
    """Roles a session here could claim right now: acquire=claim, applying here, with a free seat."""
    claims = roster(cfg)
    out = []
    for name in sorted(defs):
        d = defs.get(name) or {}
        if name == FALLBACK or not isinstance(d, dict) or d.get("acquire") != "claim":
            continue
        if not applies_here(cfg, d):
            continue
        live = [e for e in _holders_of(cfg, name, claims) if e.get("state") == locks.HELD
                and not same_session((e.get("holder") or {}).get("session"), session)]
        cap = d.get("capacity", 1) if isinstance(d.get("capacity", 1), int) else 1
        if len(live) < cap:
            out.append(name)
    return out


def _fallback_remedy(cfg, session, where, sr):
    """What a session holding no role is told, by seat. Lines, never raises.

    THE BANNER USED TO SAY ONE THING EVERYWHERE: have the operator map a seat in roles.json. For
    an owner standing in the main checkout with a claimable lead role that was false — the
    remedy was one `role claim` away — and six owners in one survey were sent to edit a file
    they did not need. So the seat decides: the orchestrator seat gets the exact claim command,
    a SOLO session is told that holding nothing is fine until there is parallel work, and the
    seat mapping is offered only where no claimable role applies.
    """
    try:
        defs, _problems = spec(cfg)
        lead, lead_why = lead_role(cfg, defs)
        claimable = _claimable_here(cfg, session, defs)
    except Exception:                                           # noqa: BLE001
        lead, lead_why, claimable = None, "", []
    pick = lead if lead in claimable else (claimable[0] if len(claimable) == 1 else None)
    out = ["    You hold no role until you claim or are assigned one."]
    if where == SOLO:
        out.append("    That is fine here until there is parallel work: the first `%s add "
                   "<title>` starts a campaign, and a lead claims its role when it dispatches."
                   % sr)
        if pick:
            out.append("    When you lead it:  %s role claim %s --who <your name>%s"
                       % (sr, pick, ("   (%s)" % lead_why) if pick == lead else ""))
        return out
    if pick and where in (ORCHESTRATOR, CRAWLER, SOLO):
        out.append("    CLAIM IT:  %s role claim %s --who <your name>%s"
                   % (sr, pick, ("   — %s" % lead_why) if pick == lead else ""))
        out.append("    (`--who` labels the seat for the roster; it is independent of "
                   "`spawn --actor`, which names a Crawler's worktree.)")
        return out
    if claimable:
        out.append("    Claimable here: %s — `%s role claim <role> --who <your name>`. "
                   "`%s role roster` shows which is the lead and who holds what."
                   % (", ".join(claimable), sr, sr))
        return out
    # NO CLAIMABLE ROLE APPLIES — only then is the seat mapping the way out (#84).
    out.append("    No claimable role applies here, so TO GET A SEAT the OPERATOR maps one in "
               "~/.config/showrunner/roles.json — not this repo:")
    out.append('      {"seat_roles": {"%s": "<one of your roles>"}}' % where)
    out.append("    A session cannot grant itself this, and that is the point of the file being "
               "outside the repo.")
    return out


def _resolved(cfg, session, defs):
    """(role, how) — a held claim, else a seat the campaign record vouches for, else the fallback.

    `assign` never had a writer (#40), so every Crawler resolved to the fallback and ran under the
    fallback's policy INSIDE the worktree spawn had just made for it. With a deny-everything
    fallback that is not a safe default, it is a broken tool: an audit leaf finished only by
    routing its evidence around the guard with shell redirection, and a leaf that had to edit code
    would have been stopped outright. A guard whose reward for holding is a workaround teaches
    every later session to route around it.

    The campaign record IS the assignment. `spawn` writes the tree's leaf into it before the
    session exists, keyed to its worktree — which is what `assign` was specified to mean. So the
    seat is not a second source of truth being invented here; it is the one showrunner already
    kept, finally read.

    Deliberately NOT symmetric: a seat resolves only through a mapping the user wrote, and
    mapping `orchestrator` is left to them precisely because standing in the main checkout is a
    location, not a record. Authority by location is what put a `lead` in every session that
    happened to be in the right directory.
    """
    for entry in roster(cfg):
        holder = entry.get("holder") or {}
        if entry.get("state") == locks.HELD and same_session(holder.get("session"), session):
            return holder.get("role") or entry["role"], "claimed"

    # THE CAMPAIGN A CRAWLER LEADS carries the role it was given in its parent. Its sub-campaign
    # has no record naming its tree (the parent's does), so without this every verb it runs
    # there would resolve the fallback — and a Crawler that could claim a role there could grant
    # itself one its parent never gave it. The assignment is decided once, by the parent.
    lead_of = getattr(cfg, "lead_of", None)
    if lead_of and lead_of.get("parent_cfg") is not None:
        role, how = _resolved(lead_of["parent_cfg"], session, defs)
        return role, "%s; carried into %s, the campaign you lead" % (how, cfg.campaign)

    # ASSIGNED BY THE RECORD. `spawn --role` writes the role into the Crawler's record entry, and
    # the dispatcher's `may_create` had to name it — that is what `assign` was specified to mean.
    entry = crawler_entry(cfg)
    if entry and entry.get("role") in defs:
        return entry["role"], ("assigned by the campaign record, which spawned this worktree's "
                               "leaf %s as %s" % (entry.get("leaf"), entry["role"]))

    mapped, _problems = seat_roles(cfg)
    if mapped:
        where, _why = seat(cfg)
        role = mapped.get(where)
        # A SEAT SOMEBODY ELSE IS SITTING IN IS NOT YOURS TO BE MAPPED INTO (#64). The mapping
        # answers "what does a session in this position do"; it cannot answer "is that position
        # already occupied", and a role at capacity is occupied. Without this, a second session
        # standing in the same main checkout was told it was the campaign-lead of a campaign
        # another live process was leading, and told what it might dispatch there.
        #
        # That is the failure the docstring above already names — authority by LOCATION, which
        # put a lead in every session that happened to be in the right directory. The mapping
        # was meant to be the user's deliberate answer to it and instead reintroduced it,
        # because nothing checked the holder.
        #
        # Capacity is respected rather than assumed to be 1: a role with room left can still be
        # mapped into, since there is a seat for this session to take. Only a FULL role is
        # refused, and the refusal names who holds it — "held by pid N, not you" is both true
        # and more useful than a bare fallback.
        held_elsewhere = [e for e in roster(cfg)
                          if e.get("state") == locks.HELD
                          and (e.get("role") or "").rsplit("#", 1)[0] == slug(role or "", 40)
                          and not same_session((e.get("holder") or {}).get("session"),
                                               session)]
        cap = int(((defs.get(role) or {}).get("capacity") or 1)) if role in defs else 1
        if role in defs and len(held_elsewhere) >= cap:
            h = (held_elsewhere[0].get("holder") or {})
            return FALLBACK, ("%s maps to this seat, but every %s seat is HELD by somebody else "
                              "(pid %s, session %s) — so this session is the fallback, not the "
                              "lead. `showrunner role roster` names the holders."
                              % (where, role, h.get("pid") or "?",
                                 short_session(h.get("session")) or "?"))
        if role in defs:
            if where != CRAWLER:
                return role, "mapped from the %s seat" % where
            leaf = crawler_leaf(cfg)
            if leaf:
                return role, ("assigned by the campaign record, which names this worktree's "
                              "leaf %s" % leaf)
    return FALLBACK, "fallback — no role until you claim or are assigned one"
