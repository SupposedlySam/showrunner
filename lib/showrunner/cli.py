"""showrunner CLI.

Every subcommand that can refuse does so with exit code 2 — the Claude Code PreToolUse
"deny the tool call" code — so `lock guard` and `stop-gate` work unchanged as hooks.
"""

import argparse
import ast
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

from . import (__version__, brief, campaign, collide, config, design, dispatch, events,
               galley, gates, reach, graph as G, harness, lanes, lease, locks, pin, provider,
               roles, wake, worktree)
from .util import (CODEX_APP_SERVER_BASIS, HARNESS_SESSION_VARS, Refused, caller_session, die,
                   eprint, git, is_resolved, now, same_session,
                   package_root,
                   session_pid as util_session_pid,
                   rel, resolve_from_caller, run, short_session, slug, stamp)

BOLD, DIM, RED, GRN, YEL, OFF = "\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[33m", "\033[0m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    BOLD = DIM = RED = GRN = YEL = OFF = ""


def _cfg(args, required=True, guard=False, lead=False):
    """`guard=True` lets the resolver fall back to the checkout this code runs from (#74).

    ONLY the guards. A guard is asked about a tool call happening right now and has to answer;
    every other verb is asked a question it may refuse, and refusing beats answering about
    whichever repo the binary happens to live in. Making that anchor global made `ready` from a
    scratch directory quietly report on showrunner's own checkout, which the suite catches.

    `lead=True` marks a verb a Crawler runs AS A LEAD (roles.LEAD_VERBS): from a worktree the
    campaign record names, it resolves to the sub-campaign that Crawler leads, so its children
    land in their own graph and record and never in its parent's. Never for a guard — a hook
    judges the Crawler's own leaf, which lives in the parent.
    """
    cfg = config.load(required=required,
                      fallback=package_root() if guard else None)
    if lead and not guard:
        sub = roles.lead_config(cfg)
        if sub is not None:
            return sub
    return cfg


def _graph(cfg, readonly=False):
    return G.open_graph(cfg, readonly=readonly)


# ------------------------------------------------------------------- init
EXAMPLE = {
    "project_name": None,
    "graph": {"backend": "auto", "db": ".showrunner/graph.db", "br_db": None},
    "lock_root": None,
    "resources": [
        {"name": "device", "match": ["\\bdeploy\\b", "\\bflutter(-tizen)? run\\b"],
         "note": "the physical device / deploy target — one consumer at a time"}
    ],
    "lanes": [
        {"name": "device-work", "lane": "serialized", "resource": "device",
         "match": {"labels": ["device", "deploy"], "title": "deploy|device|on-device"}},
        {"name": "pure-logic", "lane": "headless",
         "match": {"labels": ["backend", "test", "docs", "analysis"]}}
    ],
    "default_lane": "serialized",
    "worktree_root": ".worktrees",
    "scratch_root": ".showrunner/scratch",
    "inject": [
        {"path": ".env", "mode": "symlink", "optional": True}
    ],
    "checks": [
        {"name": "tests", "cmd": "echo 'configure me: your test command'"}
    ],
    "collision": {
        "extra_globs": [],
        "always_serialize": ["test/**", "tests/**"]
    },
    "shared_state": [],
    "harness": {
        "provision": "auto",
        "require": True,
        "installer": None,
        "_note": "The per-agent harness is auto-detected. showrunner ASKS it which files are "
                 "rules and whether a worktree matches its parent — it keeps no list of its "
                 "own. Track the harness dir in git (simplest: it then crosses into every "
                 "worktree by itself), or set \"installer\" to the path of its install script "
                 "so each worktree is provisioned with the PARENT's rules. Never let a worktree "
                 "get freshly-seeded rules: an installer seeds user-owned files only when "
                 "absent, so a blank verify.yaml means a commit gate that owes nothing and "
                 "reports success."
    }
}


def cmd_init(args):
    cfg = config.load(required=False)
    if os.path.exists(cfg.path) and not args.force:
        die("%s already exists (use --force to overwrite)" % rel(cfg.path, cfg.root), code=2)
    data = dict(EXAMPLE)
    data["project_name"] = os.path.basename(cfg.root)
    cfg.data = data
    path = config.write(cfg)
    os.makedirs(cfg.state_dir, exist_ok=True)
    gi = os.path.join(cfg.state_dir, ".gitignore")
    if not os.path.exists(gi):
        with open(gi, "w") as fh:
            # THE LIST IS NOT WRITTEN HERE ANY MORE. It was, and it drifted twice: bin/ and
            # lib/ ARE THE TOOL, not this project (CI-01 measured a fresh install staging 31
            # paths on the consumer's next `git add -A`), and that was fixed in install.sh
            # while this copy went on writing the old list. Then config.local.json arrived in
            # install.sh and never here, so an `init`-created repo left the machine-specific
            # overlay neither tracked nor ignored — reopening the leak the overlay exists to
            # prevent. Adding the missing entries to a second hand list is the bug, not the
            # fix, so the policy now has exactly one home: config.STATE_IGNORE_SECTIONS, which
            # a test compares install.sh against in both directions.
            fh.write(config.state_ignore_text())
    worktree.ensure_root(cfg)
    # PLACE THE BINARY EVERY BRIEF WILL NAME. install.sh copies it and then calls init, so this
    # was only ever missing for someone who ran init directly — and what they got was a repo
    # that reported ready while every brief it produced named a path that did not exist. The
    # remedy `showrunner init` has to leave the person unstuck, not merely exit 0.
    # AND THE LIBRARY BESIDE IT. The binary is a launcher that resolves `lib/showrunner` next to
    # itself and refuses without it, so copying it alone produced a file that existed, was
    # executable, and died on every invocation — the second time this exact shape has shipped
    # here. `install.sh` always copied both; `init` copied one and reported success, which is
    # how "placed the path every brief names" became true and useless in the same sentence.
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    src = os.path.join(here, "bin", "showrunner")
    src_lib = os.path.join(here, "lib", "showrunner")
    dst = os.path.join(cfg.state_dir, "bin", "showrunner")
    dst_lib = os.path.join(cfg.state_dir, "lib", "showrunner")
    if os.access(src, os.R_OK) and os.path.isdir(src_lib) and not os.access(dst, os.X_OK) \
            and os.path.realpath(src) != os.path.realpath(dst):
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.makedirs(os.path.dirname(dst_lib), exist_ok=True)
        if os.path.isdir(dst_lib):
            shutil.rmtree(dst_lib)
        shutil.copytree(src_lib, dst_lib)
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755)
        print("placed %s and its library (the path every Crawler brief names)"
              % rel(dst, cfg.root))
    # AND THE GUARD'S SHIM, for the same reason and with the same history. `doctor` reports a
    # missing shim as an error, so an `init` that placed everything except it would hand the
    # person a repo that reports a fault they did not cause and cannot fix by reading the
    # message. install.sh copies it too; both real entry points place it or neither should.
    shim_src = os.path.join(here, lease.GUARD_SHIM)
    shim_dst = os.path.join(cfg.root, lease.GUARD_SHIM)
    if os.access(shim_src, os.R_OK) and not os.path.exists(shim_dst) \
            and os.path.realpath(shim_src) != os.path.realpath(shim_dst):
        os.makedirs(os.path.dirname(shim_dst), exist_ok=True)
        shutil.copy2(shim_src, shim_dst)
        os.chmod(shim_dst, 0o755)
        print("placed %s — COMMIT IT: `git worktree add` copies tracked files only, so an "
              "uncommitted shim is absent in every worktree" % lease.GUARD_SHIM)

    # --local HERE TOO, because `init` runs FIRST. Registering `--local` afterwards still left
    # one showrunner hook in the tracked settings.json — measured, in a reproduction of the
    # arrangement a consumer reported — so the verb that cleans up cannot undo the verb that
    # ran before it. A repo keeping showrunner out of its history has to be able to say so at
    # the point it is initialised.
    changed, note = lease.register_guard(cfg, bool(getattr(args, "local", False)))
    if note:
        print(note if changed else "  ⚠ %s" % note)

    print("wrote %s" % rel(path, cfg.root))
    print("wrote %s" % rel(gi, cfg.root))
    print("created %s (gitignored — Crawler worktrees live INSIDE the repo, see issue #4)"
          % rel(cfg.worktree_root, cfg.root))
    print("\nNext: edit the config (resources, lanes, checks, inject), then `showrunner doctor`.")
    return 0


def _flatten_leaves(data, prefix=""):
    """Dotted-path -> value for every LEAF in `data`. A non-empty dict recurses; anything
    else — a scalar, a list, or an empty dict — is a leaf, because an empty value is still a
    value (see config.deep_merge). Flattening at leaf granularity, not top-level-key
    granularity, is what keeps a dict like `dispatch` — set in two layers with disjoint
    sub-keys — from being misreported as shadowed when it is actually a merge."""
    out = {}
    for k, v in (data or {}).items():
        path = "%s.%s" % (prefix, k) if prefix else k
        if isinstance(v, dict) and v:
            out.update(_flatten_leaves(v, path))
        else:
            out[path] = v
    return out


def _config_layers(cfg):
    """(layer, path, flattened leaves) for each config FILE present, lowest first: user,
    project, local — the order `config.load` merges them in."""
    layers = []
    if cfg.user_path:
        layers.append(("user", cfg.user_path, config.read_config_file(cfg.user_path) or {}))
    if os.path.exists(cfg.path):
        layers.append(("project", cfg.path, config.read_config_file(cfg.path) or {}))
    local_path = os.path.join(cfg.root, config.STATE_DIR, config.CONFIG_LOCAL_NAME)
    if os.path.exists(local_path):
        layers.append(("local", local_path, config.read_config_file(local_path) or {}))
    return [(name, path, _flatten_leaves(data)) for name, path, data in layers]


def _config_source(cfg, key, layers=None):
    """(layer, path) of the file whose value for dotted `key` survived the merge, or
    ("default", None) when no file sets it. A layer that sets a PARENT of `key` to a non-dict
    replaced the whole subtree (see `deep_merge`), so it is the source too, though it names no
    value for `key` itself."""
    found = ("default", None)
    parts = key.split(".")
    parents = {".".join(parts[:i]) for i in range(1, len(parts))}
    for name, path, flat in (_config_layers(cfg) if layers is None else layers):
        if key in flat or any(p in flat and flat[p] != {} for p in parents):
            found = (name, path)
    return found


def _config_layer_shadows(cfg):
    """Per-leaf-key provenance across the user/project/local layers.

    Returns (key, shadowed_layer, shadowed_path, winning_layer, winning_path) for every leaf
    whose value is set in more than one of those three FILES — DEFAULTS is the tool's own
    answer, not a file, and is not reported here. This re-reads the layer files directly
    rather than threading provenance through `Config`/`deep_merge`: that channel would have to
    be carried by every consumer of a config object for the benefit of this one report.
    """
    flattened = _config_layers(cfg)
    keys = set()
    for _, _, flat in flattened:
        keys.update(flat)

    shadows = []
    for key in sorted(keys):
        setters = [(name, path) for name, path, flat in flattened if key in flat]
        if len(setters) < 2:
            continue
        winning_name, winning_path = setters[-1]
        for shadowed_name, shadowed_path in setters[:-1]:
            shadows.append((key, shadowed_name, shadowed_path, winning_name, winning_path))
    return shadows


# ----------------------------------------------------------------- doctor
def _check_appendable(path):
    """Raise OSError if `path` could not be opened for append. Creates nothing.

    A missing file is judged by the nearest directory that exists, because that is where an
    append would have to create it and everything between."""
    probe = path
    while not os.path.lexists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if probe == path:
        if os.path.isdir(path):
            raise IsADirectoryError(21, "Is a directory", path)
        if not os.access(path, os.W_OK):
            raise PermissionError(13, "Permission denied", path)
    elif not os.path.isdir(probe):
        raise NotADirectoryError(20, "Not a directory", probe)
    elif not os.access(probe, os.W_OK | os.X_OK):
        raise PermissionError(13, "Permission denied", probe)


def _stop_hook_stamps(stamps, expected):
    """The heartbeat stamps doctor compares: registered Stop hooks that have stamped. A session
    start (`github-waker-start`) or a hook no longer registered stamps the same file and is not
    a turn end, so it never sets the newest."""
    return {n: stamps[n] for n in expected if stamps.get(n)}


def _stop_hook_ok_line(name, ago, siblings):
    """The ok line for a Stop hook that stamped. `siblings` is how many registered Stop hooks
    have stamped, this one included; below two there is nothing to be in step WITH."""
    if siblings < 2:
        return ("Stop hook `%s` stamped an invocation %s ago — evidence it RAN, not that it is "
                "registered. There is no other Stop hook that has stamped to compare it with."
                % (name, ago))
    return ("Stop hook `%s` stamped an invocation %s ago, in step with the others — evidence "
            "it RAN, not that it is registered." % (name, ago))


def cmd_doctor(args):
    # LINE BUFFERED, so a slow or killed doctor still shows every section it got through (#136).
    # Into a pipe stdout is block-buffered: one reported doctor hung in a size probe, was killed
    # by a 300 s timeout, and had printed NOTHING — the sections it finished looked exactly like
    # sections it never reached. `reconfigure` is absent when a caller swapped stdout for a plain
    # stream, and that stream is the caller's to flush.
    _reconfigure = getattr(sys.stdout, "reconfigure", None)
    if _reconfigure is not None:
        _reconfigure(line_buffering=True)
    cfg = _cfg(args, required=False)
    # THE CODE AND THE PROJECT ARE TWO DIFFERENT THINGS, and under a central install they are
    # in two different places. Printing only the repo invited the reading that the tool came
    # from it, which is exactly wrong for every centrally-wired consumer.
    print("%s%s%s" % (BOLD, pin.describe(), OFF))
    print("repo: %s" % cfg.root)
    print("config: %s%s" % (rel(cfg.path, cfg.root),
                            "" if os.path.exists(cfg.path) else "  (MISSING — run `showrunner init`)"))
    # A FILE OUTSIDE THIS REPO IS AFFECTING THIS REPO, so say so unprompted. Every check below
    # runs against the MERGED config, and a merged dict cannot be asked where a value came
    # from; without this line a setting nobody can find in `.showrunner/` reads as the tool
    # inventing it. Printed in both directions on purpose — "none" is the state of every repo
    # that will never have one, and it is what makes the other line mean something.
    print("user config: %s" % (("%s  (merged BENEATH this repo's — the project wins)"
                                % cfg.user_path) if cfg.user_path
                               else "none (%s)" % config.USER_PATH))
    # WHICH VALUE WON, PER KEY — "user config: <path>" above says a file is in play, not
    # whether anything it set actually survived the merge. A shadowed USER-level value is the
    # quiet failure this exists for, so it is marked `warn`, not buried among `note`s.
    for key, shadowed_name, shadowed_path, winning_name, winning_path in _config_layer_shadows(cfg):
        winning_display = winning_path if winning_name == "user" else rel(winning_path, cfg.root)
        shadowed_display = shadowed_path if shadowed_name == "user" else rel(shadowed_path, cfg.root)
        if shadowed_name == "user":
            print("  %s %s: %s wins, shadowing the user-level value in %s"
                  % (YEL + "warn " + OFF, key, winning_display, shadowed_display))
        else:
            print("  %s %s: %s wins, shadowing the %s value in %s"
                  % (DIM + "note " + OFF, key, winning_display, shadowed_name, shadowed_display))
    findings = cfg.validate()
    bad = 0
    if not os.path.exists(cfg.path):
        # EXIT 2, not a decorated header line. doctor validated the DEFAULTS and reported every
        # check passing, in a repo nobody had configured — a true answer to a question the
        # person asking had not asked. The remedy was printed and the exit code said go, so
        # anything gating on this verb (a CI step, an agent reading `$?`) read an uninitialised
        # repo as a healthy one. Running pre-init is still supported and still prints the whole
        # report; what it no longer does is call that success.
        findings = [("error", "no config at %s — every check below ran against DEFAULTS, not "
                              "against anything you chose. Run `showrunner init`."
                              % rel(cfg.path, cfg.root))] + list(findings)
    for level, msg in findings:
        mark = {"error": RED + "ERROR" + OFF, "warn": YEL + "warn " + OFF, "ok": GRN + "ok   " + OFF}[level]
        print("  %s %s" % (mark, msg))
        bad += level == "error"

    backend = "?"
    try:
        g = _graph(cfg, readonly=True)
        backend = g.name
        print("  %s graph backend: %s (%s)" % (GRN + "ok   " + OFF, backend,
                                               cfg.graph_db if backend == "vendored" else cfg.br_db or "br"))
    except Refused as exc:
        print("  %s graph backend: %s" % (RED + "ERROR" + OFF, exc))
        bad += 1

    if backend == "br":
        # Honesty about the boundary: this adapter has not been exercised against a real
        # br install on this machine, and saying so is cheaper than a surprise mid-run.
        print("  %s the br adapter parses `br --json` output strictly and REFUSES on an "
              "unrecognised shape rather than reporting an empty graph. If br changes its "
              "output you will get a loud error, not a silent no-op." % (YEL + "note " + OFF))

    # ROUTING, READ BACK. Every lane decision has been appended to routing.jsonl since that
    # module was written, and nothing ever opened it — so "NO RULE MATCHED: an unmatched leaf is
    # a missing rule, not a neutral outcome" printed once at spawn and then accumulated where
    # nobody looks. A repo whose leaves keep defaulting has a configuration gap that is invisible
    # exactly because the default is safe: unclassified work SERIALIZES, so it is slow rather
    # than broken, and slow has no error message.
    missed, seen = lanes.unmatched(cfg)
    if seen is None:
        print("  %s no routing decisions recorded yet — nothing has been routed here, so this "
              "says nothing about whether your lane rules are right"
              % (YEL + "note " + OFF))
    elif missed:
        print("  %s %d of the last %d routing decision(s) MATCHED NO RULE and defaulted. An "
              "unmatched leaf is a missing lane rule, not a neutral outcome — the default "
              "serializes, so the cost is a campaign that is quietly slower than it should be."
              % (YEL + "warn " + OFF, missed, seen))
    else:
        print("  %s all %d recorded routing decision(s) matched a lane rule"
              % (GRN + "ok   " + OFF, seen))

    # WHERE THE HARNESS COMES FROM (#41). An installer inside somebody's working tree provisions
    # every Crawler from whatever is uncommitted there at that moment — a per-machine, per-minute
    # artifact deciding what the whole party is guarded by, and nothing else would say so.
    prov = harness.installer_provenance(cfg)
    if prov:
        level, msg = prov
        print("  %s %s" % ({"error": RED + "ERROR" + OFF, "warn": YEL + "warn " + OFF,
                            "ok": GRN + "ok   " + OFF}[level], msg))
        bad += level == "error"

    # ROLES, SHAPE ONLY (#40). showrunner never learns what a role MEANS — it checks that the
    # org can be resolved: escalation ends somewhere, nothing dangles, something is obtainable by
    # a session nobody created for a purpose. `notes` is consumer prose and says so.
    role_defs, role_problems = roles.spec(cfg)
    for msg in role_problems:
        print("  %s %s" % (YEL + "warn " + OFF, msg))
    # A SEAT MAPPED AT A ROLE NOBODY DEFINED resolves to the fallback, which is indistinguishable
    # from having written no mapping at all. One typo would otherwise buy back the whole bug this
    # map exists to fix, and buy it back silently.
    seat_map, seat_problems = roles.seat_roles(cfg)
    for msg in seat_problems:
        print("  %s %s" % (YEL + "warn " + OFF, msg))
    # WHERE PERMISSION CAME FROM, printed every run rather than only when something is wrong.
    # `doctor` used to report a repo-defined role as `ok   4 role(s) defined, shape valid`,
    # listing it beside the operator's own — shape was the only question it asked, and shape is
    # not the interesting one when the file is inside the repo the session can edit (#84).
    for msg in roles.ignored_project_grants(cfg):
        print("  %s %s" % (YEL + "warn " + OFF, msg))
    print("  %s role definitions and seat mappings are read from %s ONLY — this project's "
          "config can neither add one nor widen one" % (GRN + "ok   " + OFF, roles.USER_PATH))
    for where, role in sorted(seat_map.items()):
        if role_defs and role not in role_defs:
            print("  %s seat_roles maps the %s seat to %r, which no role defines — that seat "
                  "resolves to %s and nothing else would have said so"
                  % (RED + "ERROR" + OFF, where, role, roles.FALLBACK))
            bad += 1
    for level, msg in roles.validate(role_defs):
        mark = {"error": RED + "ERROR" + OFF, "warn": YEL + "warn " + OFF,
                "ok": GRN + "ok   " + OFF}[level]
        print("  %s %s" % (mark, msg))
        bad += level == "error"
    held = [r for r in roles.roster(cfg) if r["state"] == locks.HELD]
    if held:
        print("  %s %d role seat(s) held: %s" % (GRN + "ok   " + OFF, len(held),
              ", ".join("%s by %s" % (r["role"], (r["holder"].get("who") or "?")) for r in held)))

    ls = locks.LockSet(cfg)
    if ls.names():
        print("  %s resources: %s" % (GRN + "ok   " + OFF, ", ".join(ls.names())))
        for name in ls.names():
            for lock in ls.slot_locks(name):
                state, h = lock.state()
                if state != locks.FREE:
                    print("        %s: %s (pid %s, %s)" % (lock.name, state, h.get("pid"),
                                                          h.get("who")))
    else:
        print("  %s no resources configured — nothing is serialized, so `default_lane: "
              "serialized` has no lock to take." % (YEL + "warn " + OFF))
    # A COUNT AN OUTSIDE POLICY SETS is shown with where it came from; a fallback is a warn,
    # because it means the policy is down or wrote something showrunner will not use.
    for name in ls.all_names():
        spec = ls.spec(name)
        if spec and spec.get("capacity_from"):
            pool = ls.pool(name)
            fell = pool.capacity_source.startswith("fallback")
            print("  %s resource %s: capacity %d (%s)"
                  % ((YEL + "warn " + OFF) if fell else (GRN + "ok   " + OFF), name,
                     pool.capacity, pool.capacity_source))

    for line in harness.report(cfg):
        print("  %s %s" % (GRN + "ok   " + OFF, line))
    # A GRANT TO EVERY CRAWLER is stated where the install is inspected, so it is never invisible.
    _standing, _standing_problem = harness.crawler_standing_allowance(cfg)
    if _standing_problem:
        print("  %s %s; every `spawn` refuses until it is fixed or removed"
              % (RED + "ERROR" + OFF, _standing_problem))
        bad += 1
    elif _standing:
        print("  %s dispatch.%s: spawn seeds every Crawler tree's gh_standing_writes with %s, "
              "so each one can do that on this repo with no authorize. It does not cover "
              "posting in a room: game_loop cannot hold that to one room."
              % (GRN + "ok   " + OFF, harness.STANDING_KEY, json.dumps(_standing, sort_keys=True)))
    gap = worktree.harness_gap(cfg)
    if gap and not harness.spec(cfg)["dirs"]:
        print("  %s %s" % (YEL + "warn " + OFF, gap))

    # THE UPGRADE WINDOW. Between upgrading the harness and committing it, the orchestrator runs
    # scripts a Crawler cannot have: `git worktree add` copies TRACKED files, so a new worktree
    # gets HEAD's payload, not the working tree's. Spawn already refuses — correctly, and loudly
    # — but it refuses one Crawler at a time, in the middle of a fan-out, which is the worst
    # moment to discover a condition that has been true since the upgrade. It is knowable now.
    if os.path.isdir(os.path.join(cfg.root, ".game_loop")):
        rc, out, _ = run(["git", "diff", "HEAD", "--name-only", "--", ".game_loop/bin/"],
                         cwd=cfg.root)
        pending = [x for x in (out or "").split() if x]
        if rc == 0 and pending:
            print("  %s the harness payload is upgraded but NOT COMMITTED (%s). A worktree gets "
                  "HEAD's copy, so every spawn will refuse until this is committed — commit "
                  "first, then fan out." % (YEL + "warn " + OFF, ", ".join(pending[:3])))

    # IS THIS COPY BEHIND WHAT IT CAME FROM? `doctor` already warned that a copied install is
    # unattributable — a claim about PROVENANCE, which fires identically whether the copy is
    # current or twenty commits stale. A consumer hit a bug that had been fixed upstream three
    # commits earlier and spent an evening rediscovering it, because a closed issue and a live
    # one look the same from inside a vendored tree.
    _st = pin.staleness()
    if _st:
        _lvl, _msg = _st
        print("  %s %s" % ({"ok": GRN + "ok   " + OFF, "warn": YEL + "warn " + OFF}[_lvl], _msg))

    # THE LOCK ROOT'S READABILITY. `on_disk` answers [] for a root it cannot list, which is the
    # same answer as a machine holding no locks — and `reap` reads it to find what a dead
    # Crawler left behind, so an unreadable root turns every stale lock into "nothing to do".
    _lsx = locks.LockSet(cfg)
    _lsx.on_disk()
    if getattr(_lsx, "on_disk_error", None):
        print("  %s the lock root CANNOT BE LISTED (%s): %s. `reap` reads it to find locks a "
              "dead Crawler left, so every stale lock currently reads as nothing to do."
              % (RED + "ERROR" + OFF, rel(_lsx.root, cfg.root), _lsx.on_disk_error))
        bad += 1

    # THE WAITING JOURNAL'S WRITABILITY, checked here because this is the only surface a human
    # runs on purpose. `waiting` reports a failed journal write in its porcelain, which is the
    # right channel for the probe that could not act on it — and a channel with no proactive
    # consumer is a file somebody has to remember to open. This is the consumer.
    #
    # It matters because that journal is the evidence a consumer needs before adopting the
    # watchdog at all: a write that stops silently makes "the gate never fired" and "the record
    # could not be written" the same reading, and the second one argues FOR adoption.
    #
    # ASKED WITHOUT WRITING. This used to create the state dir and the journal to prove they
    # could be appended to, so the first `doctor` in a campaign left a file behind. A host runs
    # doctor on repos it promises not to change; whether the append WOULD succeed is answered
    # from the permissions of what already exists.
    _wj = os.path.join(cfg.state_dir, "waiting.jsonl")
    try:
        _check_appendable(_wj)
        # AND WHEN IT LAST ANSWERED. Registration and FIRING are two claims, and everything
        # above reports the first. The Stop trigger reaches `waiting --porcelain` on every
        # turn-end it examines, and that appends a line here — so this file's newest timestamp
        # is the only evidence in the repo that the wiring does anything, as opposed to being
        # correctly wired to something that never runs.
        _n, _last = 0, None
        try:
            with open(_wj) as _fh:
                for _ln in _fh:
                    if _ln.strip():
                        _n += 1
                        _last = _ln
        except OSError:
            _last = None
        if _last:
            try:
                _age = int(now()) - int(json.loads(_last).get("ts") or 0)
                _ago = ("%dm" % (_age // 60)) if _age < 7200 else ("%dh" % (_age // 3600))
            except (ValueError, TypeError):
                _ago = "?"
            print("  %s the waiting journal has %d entr(ies), newest %s ago (%s) — evidence the "
                  "wiring RUNS, not just that it is registered. It cannot tell a Stop trigger "
                  "firing from somebody running `waiting` by hand."
                  % (GRN + "ok   " + OFF, _n, _ago, rel(_wj, cfg.root)))
            # FRESHNESS AS A RELATION, NOT A DURATION. "Is this too old" needs a tolerance
            # somebody invents about an event showrunner does not schedule — the same defect as
            # printing a clock time for a trigger. The answerable question is whether the probe
            # has answered SINCE the thing that would have changed its answer, and the campaign
            # journal already timestamps exactly those things. With no such event, this says it
            # cannot tell rather than picking a default.
            try:
                _last_ts = int(json.loads(_last).get("ts") or 0)
            except (ValueError, TypeError):
                _last_ts = 0
            _ev_ts, _ev_kind = 0, None
            try:
                with open(events.path_for(cfg)) as _efh:
                    for _el in _efh:
                        if not _el.strip():
                            continue
                        try:
                            _e = json.loads(_el)
                        except ValueError:
                            continue
                        if int(_e.get("ts") or 0) >= _ev_ts:
                            _ev_ts, _ev_kind = int(_e.get("ts") or 0), _e.get("kind")
            except OSError:
                pass
            if not _ev_ts:
                print("       (no campaign event to compare against, so freshness is UNKNOWN "
                      "rather than assumed — nothing has happened that would change the answer)")
            elif _last_ts < _ev_ts:
                print("  %s the journal's newest entry PREDATES the last campaign event (%s). "
                      "The wiring has not answered since something changed, which is what makes "
                      "an old entry wrong — not its age."
                      % (YEL + "warn " + OFF, _ev_kind))
        else:
            print("  %s the waiting journal is writable but EMPTY (%s) — nothing has answered "
                  "yet. Registered and never fired looks exactly like registered and content, "
                  "and this is the only place the difference shows."
                  % (YEL + "warn " + OFF, rel(_wj, cfg.root)))
    except OSError as _e:
        print("  %s the waiting journal CANNOT BE WRITTEN (%s): %s. `waiting` keeps answering; "
              "what stops is the record of what it answered, and an empty journal reads as a "
              "watchdog that never fired." % (RED + "ERROR" + OFF, rel(_wj, cfg.root), _e))
        bad += 1

    # DO THE HOOKS PARSE? The one failure that blocks its own repair (reported by a consumer).
    # These are PreToolUse hooks: bash failing to PARSE one refuses Bash, Edit and Write alike,
    # so no tool can fix the file doing the refusing. Measured here the hard way — an unclosed
    # `if` in worktree-guard.sh ended with a human running `git checkout` by hand. Every
    # fail-open path in those scripts is downstream of parsing and none of them get to run.
    #
    # AND IT TRAVELS FURTHEST. These hooks run inside Crawler worktrees, so an unparseable one
    # arrives everywhere the campaign reaches.
    #
    # IN THE TOOL RATHER THAN IN A RULE FILE, which is the reporter's argument and the better
    # half of it: a check shipped as text in each consumer's verify.yaml is a check you cannot
    # fix for anybody — theirs had a quoting bug that made it unable to pass, and an upgrade did
    # not rewrite it because it was their copy. A check inside `doctor` upgrades. They also
    # could not patch their own copy: that file is project policy and their write guard refused,
    # correctly.
    _hookdir = os.path.join(cfg.root, ".showrunner", "hooks")
    _bad, _seen = [], 0
    for _name in sorted(os.listdir(_hookdir)) if os.path.isdir(_hookdir) else []:
        _hp = os.path.join(_hookdir, _name)
        if not os.path.isfile(_hp):
            continue
        try:
            with open(_hp) as _fh:
                _first = _fh.readline()
        except OSError as _exc:
            _bad.append((_name, "could not be read (%s)" % _exc))
            continue
        _seen += 1
        # THE SHEBANG DECIDES THE PARSER, not the extension: a hook without a suffix would
        # otherwise be guessed at, and guessing wrong reports a healthy file as broken.
        if _name.endswith(".py") or "python" in _first:
            try:
                with open(_hp) as _fh:
                    ast.parse(_fh.read())
            except (SyntaxError, ValueError) as _exc:
                _bad.append((_name, str(_exc)))
        else:
            _pr = subprocess.run(["bash", "-n", _hp], capture_output=True, text=True)
            if _pr.returncode != 0:
                # THE LAST LINE, AS A STRING. `splitlines()[-1:]` is a LIST, and `%s` on it
                # printed a Python repr into the one message whose job is to be actionable —
                # the same repr-not-rendering defect `enforced_lines` had, in the reporter it
                # would be read from.
                _lines = (_pr.stderr or "").strip().splitlines()
                _bad.append((_name, _lines[-1].strip() if _lines else "bash -n exited non-zero"))
    if _bad:
        # `bad` IS THE VARIABLE THIS FUNCTION RETURNS ON — `return 2 if bad else 0`. My first
        # version assigned `rc = 2` here, which is a local nothing reads: doctor has no `rc`.
        # It printed the ERROR and exited 0, so the check reported a lockout-class failure and
        # told the caller everything was fine. Caught by asserting on the exit code rather than
        # on the text, which is the only reason it did not ship that way.
        bad = True
        for _name, _why in _bad:
            print("  %s hook %s DOES NOT PARSE: %s" % (RED + "ERROR" + OFF, _name, _why))
        print("        A PreToolUse hook that cannot parse refuses Bash, Edit AND Write, so "
              "nothing can repair the file doing the refusing. Fix it from outside the session "
              "(`git checkout` it, or edit it in another editor), then `bash -n` it.")
    elif _seen:
        print("  %s all %d hook file(s) under .showrunner/hooks parse — the one failure that "
              "blocks its own repair" % (GRN + "ok   " + OFF, _seen))

    # THE SAME HOOK IN BOTH SETTINGS LAYERS FIRES TWICE. Registration is idempotent within the
    # file it writes and cannot see the other layer, so `init` (tracked) followed by
    # `worktree register --local` (untracked) leaves every guard running twice per tool call.
    # The installer says so once, at install time; this says it on every run, which is the half
    # that survives somebody installing months ago.
    # A CONFIG DEFAULT SHADOWING A LIVE SEAT (#82 follow-up). doctor is where somebody has
    # stopped to look, which is the second half of the pair: the announcement catches it at the
    # moment it bites, this catches it at the moment somebody is asking what is wrong.
    try:
        # `caller_session()`, the imported name — NOT `util.caller_session()`. `util` is not
        # imported here, so that spelling raised NameError into the except below and disabled
        # this check for every session that does not set SHOWRUNNER_SESSION. It looked correct
        # in its own test because the test set that variable and `or` short-circuits before
        # reaching the broken half: a swallowed exception hiding a dead check, which is the
        # shape this file spends its comments on.
        _sh = roles.shadowed_seat(cfg, caller_session())
    except Exception:                                            # noqa: BLE001
        _sh = None
    if _sh:
        print("  %s this checkout's config names campaign %r, and this session holds %s in %s. "
              "Every hook here resolves the config one and reports the fallback, while a "
              "terminal with SHOWRUNNER_CAMPAIGN set still shows the seat. The default is "
              "per-CHECKOUT and shared with every session in it."
              % (YEL + "warn " + OFF, cfg.campaign, _sh[1],
                 _sh[0] or "the repo-wide default campaign"))

    _dbl = lease.double_registered(cfg.root)
    if _dbl:
        print("  %s %d showrunner hook(s) are registered in BOTH .claude/settings.json and "
              ".claude/settings.local.json, so each fires TWICE per matching call: %s. Remove "
              "one copy — the tracked file is the team's, the local one is yours, and which to "
              "keep is that decision and not this tool's."
              % (YEL + "warn " + OFF, len(_dbl), ", ".join(_dbl)))

    # A `writes` POLICY WITH NOTHING ON BASH TO ENFORCE IT (#77). showrunner publishes `writes`
    # and does not enforce it — no write guard ships here — so the only thing it can honestly
    # check is whether a reader exists at all. The reported install had one registered for
    # Write|Edit|NotebookEdit and NOT Bash, while `whoami` said ENFORCED, so every heredoc,
    # `sed -i`, `tee`, `cp` and `>` redirection went through unrefused for half an hour.
    #
    # THIS IS THE WORST GAP TO HAVE, because of where agents are pushed: an operating
    # instruction to "make file changes with sed, heredocs, or short scripts rather than the
    # Write tool" routes the default authoring path around a Write-only matcher. The agent
    # following its instructions is unguarded and the one ignoring them is caught.
    #
    # It CANNOT say which hook enforces `writes` — attribution would be a guess about somebody
    # else's tool. It says whether ANY PreToolUse hook sees Bash, which is checkable and is the
    # question that was answered wrongly.
    try:
        _pol = roles.resolution(cfg, os.environ.get("SHOWRUNNER_SESSION") or "")
        _declares_writes = bool((_pol.get("policy") or {}).get("writes"))
    except Exception:                                            # noqa: BLE001
        _declares_writes = False
    if _declares_writes:
        _bash_seen, _read_any = False, False
        for _sf in lease.settings_candidates(cfg.root):
            try:
                with open(_sf) as _fh:
                    _data = json.load(_fh)
            except (OSError, ValueError):
                continue
            _read_any = True
            for _entry in (_data.get("hooks") or {}).get("PreToolUse", []) or []:
                if "Bash" in (_entry.get("matcher") or ""):
                    _bash_seen = True
        if lease.write_guard_enforces(cfg):
            print("  %s a role declares `writes`, and showrunner's own write guard is registered "
                  "on the edit tools and Bash, so it is ENFORCED — heredocs and redirections "
                  "included" % (GRN + "ok   " + OFF))
        elif not _read_any:
            print("  %s a role here declares `writes`, and no settings file could be read, so "
                  "whether anything enforces it is UNKNOWN — not none"
                  % (YEL + "warn " + OFF))
        elif not _bash_seen:
            print("  %s a role here declares `writes` and NO PreToolUse hook matches Bash. "
                  "Nothing enforces it: `showrunner worktree register --write-guard` wires "
                  "showrunner's own write guard, which covers the edit tools AND Bash — map a "
                  "role for every seat first, or the fallback refuses every write. A hook registered only for "
                  "Write|Edit|NotebookEdit is walked past by every heredoc, `sed -i`, `tee` and "
                  "`>` redirection."
                  % (RED + "ERROR" + OFF))
        else:
            print("  %s a role declares `writes`, and a PreToolUse hook does match Bash — but it "
                  "is not showrunner's write guard, so showrunner cannot tell WHICH hook enforces "
                  "it, only that a reader exists. `showrunner worktree register --write-guard` "
                  "wires its own"
                  % (GRN + "ok   " + OFF))

    # HOW MANY WORKTREES EXIST, because 178 is not a number anybody discovers on purpose (#75).
    # The reported checkout had 178 trees and 133 GB with ONE live Crawler, and what hurt was
    # not disk: an AV suite rescanning a duplicated monorepo at ~64% CPU, on a machine reported
    # as "running slow" while almost nothing was running. A count beside the campaign would have
    # caught it weeks earlier, which is the operator's own reading of it.
    try:
        _trees = [d for d in os.listdir(cfg.worktree_root)
                  if os.path.isdir(os.path.join(cfg.worktree_root, d))]
    except OSError:
        _trees = None
    if _trees is None:
        print("  %s the worktree root (%s) could not be listed, so how many trees exist is "
              "UNKNOWN — not none" % (YEL + "warn " + OFF, rel(cfg.worktree_root, cfg.root)))
    elif _trees:
        # BOUNDED (#136): the size is decoration beside the count, and an unbounded walk of 150
        # monorepo trees was the whole verb — doctor never finished. Over the budget it prints
        # `?` and SAYS WHY, because `?` alone would read as "could not be read".
        _bytes, _why = campaign.measure_tree(
            cfg.worktree_root, campaign._clock() + campaign.TREE_BYTES_BUDGET)
        _size = (" (%s)" % _human(_bytes) if _why is None else
                 " (? — size not measured: walking it took over the %gs budget)"
                 % campaign.TREE_BYTES_BUDGET if _why == campaign.SIZE_OVER_BUDGET else
                 " (? — size unknown: part of the tree could not be read)")
        print("  %s %d worktree(s) under %s%s. `showrunner gc` reports which are merged AND "
              "clean, and removes them with --apply; the branch and its commits survive."
              % (GRN + "ok   " + OFF if len(_trees) < 12 else YEL + "warn " + OFF,
                 len(_trees), rel(cfg.worktree_root, cfg.root), _size))
        # THE FIX BESIDE THE WARNING (#105). `gc` above only touches campaign trees that are
        # merged and clean; most of a busy checkout is neither. Counted only when the warning
        # fires, because classifying asks git about every tree.
        if len(_trees) >= 12:
            try:
                from . import idle as _idle
                _found, _kept, _unreg = _idle.classify(
                    cfg, _graph(cfg, readonly=True), 86400,
                    deadline=_idle._monotonic() + _idle.DOCTOR_CLASSIFY_BUDGET)
            except Exception:                                   # noqa: BLE001
                _found, _kept = None, None
            # BOUNDED (#136): asking git about every tree took ~0.2 s a tree on a small repo and
            # seconds on a monorepo. Past the budget the rest are unexamined, the count is a floor,
            # and the line says so — a bare count would read as the whole answer.
            _skipped = sum(1 for r in (_kept or []) if r.get("why") == _idle.NOT_EXAMINED)
            if _found or _skipped:
                print("        %s%d of them have been idle over 24h, campaign or not — "
                      "`showrunner gc --idle 24h` lists them; --apply archives and removes%s"
                      % ("at least " if _skipped else "", len(_found or []),
                         "" if not _skipped else
                         " (%d not examined: classifying stopped at its %gs budget, and `gc "
                         "--idle` examines every one)" % (_skipped, _idle.DOCTOR_CLASSIFY_BUDGET)))

    # TREES ALREADY SPAWNED WITH A GATE OFF (#106). `spawn` refuses a new tree whose registered
    # hook files are missing; the trees made before that check, or before a project added a
    # guard, are the ones nobody is looking at.
    try:
        from . import idle as _idle2
        _reg = _idle2.registered(cfg) or []
    except Exception:                                           # noqa: BLE001
        _reg = []
    _gapped = []
    for _t in _reg:
        if os.path.realpath(_t["path"]) == os.path.realpath(cfg.root) or \
                not os.path.isdir(_t["path"]):
            continue
        _g = worktree.hook_gaps(cfg, _t["path"])
        if _g:
            _gapped.append((_t["path"], _g))
    if _gapped:
        print("  %s %d existing worktree(s) lack a file a registered hook runs — those gates are "
              "silently OFF in them:" % (RED + "ERROR" + OFF, len(_gapped)))
        for _path, _g in _gapped[:5]:
            # Every gate that is off, not the first: a tree missing two guards shows two.
            for _line in _g[:3]:
                print("        %s: %s" % (rel(_path, cfg.root), _line))

    # THE PROJECT'S OWN BINARY IN EACH TREE. spawn, fork and resume link the main checkout's
    # `.showrunner/bin/*` in; a tree made before that, or by hand, has none — and a verify line
    # naming `.showrunner/bin/showrunner` fails there, or a script that falls back runs UNLOCKED.
    _bin_gapped = []
    for _t in _reg:
        if os.path.realpath(_t["path"]) == os.path.realpath(cfg.root) or \
                not os.path.isdir(_t["path"]):
            continue
        _b = worktree.bin_gap(cfg, _t["path"])
        if _b:
            _bin_gapped.append((_t["path"], _b))
    if _bin_gapped:
        print("  %s %d worktree(s) do not run the main checkout's .showrunner/bin — "
              "spawn, fork and `showrunner resume <leaf>` link it:"
              % (YEL + "warn " + OFF, len(_bin_gapped)))
        for _path, _b in _bin_gapped[:5]:
            for _line in _b[:3]:
                print("        %s: %s" % (rel(_path, cfg.root), _line))
    elif os.path.isdir(os.path.join(cfg.root, worktree.SHOWRUNNER_BIN)) and \
            any(os.path.realpath(_t["path"]) != os.path.realpath(cfg.root) for _t in _reg):
        print("  %s every worktree's .showrunner/bin is the main checkout's"
              % (GRN + "ok   " + OFF))

    # HOW MANY CALLS WENT UNCHECKED, because until now nothing downstream ever asked. A guard
    # that fails open says so — correctly — as hook output beside a SUCCESSFUL tool result, and
    # an agent concentrating on something else skims it. The reporter said exactly that about
    # their own reading, and they were the person who had just filed the guard issue.
    #
    # That satisfies "a degraded guard must fail loud" in letter only: the guard is quiet in the
    # sense that matters, which is whether the behaviour of the thing being warned changes. A
    # louder wording would treat a delivery problem as a copywriting problem. A COUNT read by
    # somebody who has stopped to look is a different fact from a banner skimmed mid-task.
    _fo = os.path.join(cfg.state_dir, "fail-open.jsonl")
    try:
        with open(_fo) as _fh:
            _rows = [json.loads(l) for l in _fh if l.strip()]
    except OSError:
        _rows = []
    except ValueError:
        _rows = None
    if _rows is None:
        print("  %s the fail-open ledger (%s) cannot be parsed, so how many calls went "
              "unchecked is UNKNOWN — which is not the same as none."
              % (YEL + "warn " + OFF, rel(_fo, cfg.root)))
    elif _rows:
        _last = max(int(r.get("ts") or 0) for r in _rows)
        _age = int(now()) - _last
        _ago = ("%dm" % (_age // 60)) if _age < 7200 else ("%dh" % (_age // 3600))
        print("  %s %d tool call(s) were ALLOWED WITHOUT BEING CHECKED, most recently %s ago. "
              "Each printed a notice beside a successful result, which is the channel an agent "
              "mid-task skims. Read them: %s — then fix what degraded and delete the file."
              % (YEL + "warn " + OFF, len(_rows), _ago, rel(_fo, cfg.root)))
        for _line in _fail_open_groups(_rows, int(now())):
            print("        " + _line)
    else:
        print("  %s no guard has failed open here — the ledger is empty, which is a different "
              "answer from it being unreadable" % (GRN + "ok   " + OFF))

    # WHICH STOP HOOKS ACTUALLY RAN, compared against EACH OTHER. Registration is a fact about
    # a file, a clean parse is a fact about source, and "has fired" is a fact about the past.
    # None of them is a fact about the last turn, which is the only thing a Stop gate is for.
    #
    # Prompted next door by a report of a Stop gate unrun for eight hours behind four green
    # checks — parses, registered, can write, doctor says fired. THE REPORT WAS RETRACTED: the
    # session had been idle, zero completed turn-ends in the window, so the old stamp was what
    # a healthy gate produces. What survives is the part that was never in dispute — those four
    # checks are facts about a FILE and about the PAST, and none is a fact about this turn.
    #
    # THE RELATION IS BETWEEN THE HOOKS, not against a tolerance somebody invents. The NEWEST
    # stamp across the REGISTERED Stop hooks is a proxy for the last turn-end that reached
    # anything; a hook whose own newest stamp sits far behind that was registered and not
    # reached. That question is answerable without knowing when turns happen, which showrunner
    # does not schedule. Other names in the file never set the newest: `github-waker-start` is
    # stamped at session start, which is not a turn end, and a hook no longer registered is
    # nobody's sibling. With only one registered hook stamped there is nothing to compare, and
    # the line says so instead of calling it in step.
    #
    # ONE RESOLVER FOR READER AND WRITER: `lostring.heartbeat_path`, which is the path the
    # shims stamp — `$SHOWRUNNER_HEARTBEAT`, else the repo root's `.showrunner/`, never the
    # campaign's state_dir. Reading it here a second way let the two disagree whenever the
    # variable is set.
    from . import lostring as _ls
    _hb = _ls.heartbeat_path(cfg)
    _stamps = {}
    try:
        with open(_hb) as _fh:
            for _l in _fh:
                try:
                    _r = json.loads(_l)
                except ValueError:
                    continue
                _k, _t = _r.get("hook"), int(_r.get("ts") or 0)
                if _k and _t > _stamps.get(_k, 0):
                    _stamps[_k] = _t
    except OSError:
        pass

    # DERIVED FROM THE REGISTRATION, never listed here — a list in this file goes stale the day
    # a hook is added, which is the failure it would be pretending to catch.
    _expected = set()
    for _sf in ("settings.json", "settings.local.json"):
        try:
            with open(os.path.join(cfg.root, ".claude", _sf)) as _fh:
                _sd = json.load(_fh)
        except (OSError, ValueError):
            continue
        for _grp in (_sd.get("hooks") or {}).get("Stop", []):
            for _h in _grp.get("hooks", []):
                _c = _h.get("command") or ""
                if ".showrunner/hooks/" in _c:
                    _expected.add(os.path.splitext(os.path.basename(_c.strip('"')))[0])

    if not _expected:
        print("  %s no Stop hook of showrunner's own is registered, so there is nothing here to "
              "have run or not run." % (GRN + "ok   " + OFF))
    else:
        _ran = _stop_hook_stamps(_stamps, _expected)
        _newest = max(_ran.values()) if _ran else 0
        for _name in sorted(_expected):
            _t = _stamps.get(_name, 0)
            if not _t:
                # CANNOT TELL, said out loud. A hook that records no stamp and a hook never
                # reached both produce no line, and this is not able to separate them.
                print("  %s Stop hook `%s` has NEVER stamped an invocation. That is either a "
                      "hook that does not record one or a hook nothing has reached — this "
                      "cannot tell which, and both look like a healthy quiet gate everywhere "
                      "else." % (YEL + "warn " + OFF, _name))
                continue
            _behind = _newest - _t
            _age = int(now()) - _t
            _ago = ("%dm" % (_age // 60)) if _age < 7200 else ("%dh" % (_age // 3600))
            if _behind >= 900:
                print("  %s Stop hook `%s` last ran %s ago, %dm BEHIND the newest Stop hook "
                      "invocation. Turn-ends have reached other hooks and not this one — a "
                      "gate that is not reached is indistinguishable from a gate with nothing "
                      "to say. This does not establish WHY; an earlier blocking hook in the "
                      "Stop array is one candidate."
                      % (YEL + "warn " + OFF, _name, _ago, _behind // 60))
            else:
                print("  %s %s" % (GRN + "ok   " + OFF,
                                   _stop_hook_ok_line(_name, _ago, len(_ran))))

    # THE WORKTREE GUARD'S WIRING. Not "does the verb work" — the suite answers that — but
    # "would it ever run". The guard fails OPEN by design, so nothing at runtime can be loud
    # about its own absence without blocking the repair it needs; this is where that loudness
    # lives instead. An unregistered guard is an ERROR because it is indistinguishable, from
    # every other angle, from a guard that ran and was content.
    for level, msg in lease.guard_health(cfg):
        mark = {"error": RED + "ERROR" + OFF, "warn": YEL + "warn " + OFF,
                "ok": GRN + "ok   " + OFF}[level]
        print("  %s %s" % (mark, msg))
        bad += level == "error"

    # THE CRAWLER WAKER: registered, and when it last rang. Without it an idle orchestrator hears
    # about a stuck Crawler only while something polls, and a background poll dies with every
    # session restart.
    from . import crawlerwaker as _cw
    _cw_reg, _ = lease._registration(
        [os.path.join(cfg.root, ".claude", n) for n in ("settings.json", "settings.local.json")],
        "Stop", "crawler-waker")
    _cw_last = _cw.load_state(cfg).get("last_fired")
    _cw_when = ("last rang %s ago, for %s" % (
        ("%dm" % ((int(now()) - _cw_last) // 60)) if int(now()) - _cw_last < 7200 else
        ("%dh" % ((int(now()) - _cw_last) // 3600)),
        ", ".join(_cw.load_state(cfg).get("last_crawlers") or []) or "?")
        if isinstance(_cw_last, int) else "has never rung here")
    if _cw_reg:
        print("  %s the Crawler waker is registered (Stop, asyncRewake) and %s; it rings once a "
              "blocked Crawler has stayed blocked for %ds (`crawler_waker.quiet_sec`)"
              % (GRN + "ok   " + OFF, _cw_when, _cw.spec(cfg)["quiet_sec"]))
    else:
        print("  %s the Crawler waker is NOT registered, so an idle orchestrator learns a Crawler "
              "is stuck only while something polls for it (it %s). Wire it: `showrunner worktree "
              "register`" % (YEL + "warn " + OFF, _cw_when))

    # THE GITHUB WAKER'S DECISIONS: where a miss is read instead of guessed, and the one config
    # gap that makes every own-writing verdict impossible.
    from . import waker as _gw
    _gw_sp = _gw.spec(cfg)
    # WHAT IT WATCHES, after the merge, with the layer each value came from — the same dict
    # `waker --show --json` prints, so a host reads this instead of re-merging the layers.
    _gw_wt = _waker_watch(cfg)
    _gw_lines = _gw.watch_lines(_gw_wt, lambda p: _shown_config_path(cfg, p))
    if _gw_sp is None:
        print("  %s the GitHub waker is %s" % (DIM + "note " + OFF, _gw_lines[0]))
    else:
        print("  %s the GitHub waker's effective watch (user, then project, then local; the "
              "last layer to set a value wins):" % (GRN + "ok   " + OFF))
        for _l in _gw_lines:
            print("          %s" % _l)
    for _i in _gw_wt["ignored"]:
        print("  %s %s has an entry the waker IGNORES (%s): %s"
              % (YEL + "warn " + OFF, _i["key"], _i["why"],
                 json.dumps(_i["value"], ensure_ascii=False)))
    if _gw_sp is not None:
        _gw_path = _gw.decisions_path(cfg)
        try:
            with open(_gw_path) as _fh:
                _gw_rows = _fh.read().splitlines()
        except OSError:
            _gw_rows = None
        # NO LOG IS NOT NO LOOK. Only a JUDGED event is logged (and every event, as seen, at a
        # seed), so a waker that has looked for days at a quiet repo leaves no file at all. The
        # state's `looked_at` is the record of a look; say which of the two this is.
        _gw_looked = (_gw.load_state(cfg) or {}).get("looked_at")
        if _gw_rows is not None:
            _gw_note = "%d line(s), the last %d kept" % (len(_gw_rows), _gw.DECISIONS_KEEP)
        elif isinstance(_gw_looked, (int, float)):
            _age = max(0, int(now()) - int(_gw_looked))
            _gw_note = ("not written yet, though the last look on record was %s ago: only a "
                        "JUDGED event is logged, so no new event has arrived since logging began "
                        "here (a log write that failed would read the same)"
                        % (("%dm" % (_age // 60)) if _age < 7200 else ("%dh" % (_age // 3600))))
        else:
            _gw_note = "not written yet: no look has been recorded"
        print("  %s the GitHub waker logs every decision (rang/own/seen/older-than-window, with "
              "the reason) to %s — %s" % (
                  GRN + "ok   " + OFF, os.path.relpath(_gw_path, cfg.root), _gw_note))
        if not " ".join((_gw_sp.get("signature") or "").split()):
            print("  %s `waker.signature` is not set, so the waker cannot tell this agent's own "
                  "writing from anybody else's and rings for all of it. Set a signature no "
                  "other agent on the account uses." % (YEL + "warn " + OFF))

    # THE RECIPROCAL HALF: showrunner's config names paths into a NEIGHBOUR's tree, and only
    # this repo can see whether they still resolve. A neighbour who moves or uninstalls their
    # tool cannot fail our suite — they do not know we point at them — so the failure would
    # otherwise surface one Crawler at a time, as a soft warning, mid-fan-out. Configured-and-
    # missing and never-configured are different states and used to print the same thing.
    chat_cfg = (dispatch.dispatch_config(cfg).get("chat") or {})
    if chat_cfg.get("enabled"):
        for key in ("cli", "installer"):
            path = dispatch.chat_path(cfg, key)
            if not path:
                print("  %s chat is enabled but dispatch.chat.%s is unset — Crawlers will spawn "
                      "unreachable" % (YEL + "warn " + OFF, key))
            elif not os.path.exists(path):
                print("  %s dispatch.chat.%s points at %s, which does not exist. A neighbour "
                      "moving their checkout cannot fail our suite, so this is the only place "
                      "it shows." % (RED + "ERROR" + OFF, key, path))
                bad += 1
            else:
                print("  %s chat %s resolves: %s" % (GRN + "ok   " + OFF, key, path))
        # RESOLVING IS NOT BEING THE RIGHT ONE. A path into another project's old vendored
        # copy exists and passed the check above, while the project's own hooks ran a
        # different llm_chat. Compared with what the project itself runs, not with a layout.
        _cm_err, _cm_warn = dispatch.chat_mismatch(cfg)
        for msg in _cm_err:
            print("  %s %s" % (RED + "ERROR" + OFF, msg))
            bad += 1
        for msg in _cm_warn:
            print("  %s %s" % (YEL + "warn " + OFF, msg))
        if not _cm_err and not _cm_warn and dispatch.chat_path(cfg, "cli") \
                and os.path.exists(dispatch.chat_path(cfg, "cli")):
            print("  %s dispatch.chat.cli is the llm_chat this project's own hooks run"
                  % (GRN + "ok   " + OFF))

    # GALLEY, only when it is on. The version, the app dir, the ignore rule and a round to gate
    # on: each is a way `spawn`'s brief or `integrate`'s gate would fail later, one leaf at a time.
    for level, msg in galley.doctor(cfg):
        print("  %s %s" % ({"ok": GRN + "ok   ", "warn": YEL + "warn ",
                            "error": RED + "ERROR"}[level] + OFF, msg))
        if level == "error":
            bad += 1

    # THE LAUNCH BINARY, resolved rather than assumed. `doctor` refuses configurations that
    # degrade silently, and an unresolvable `claude` is one: EVERY `spawn --launch` fails, the
    # whole parallel lane is unavailable, and the first sign is a failed spawn that has already
    # created a worktree, a branch, a scratch dir and a CLAIM.
    #
    # Reported by a consumer whose only `claude` lives inside the editor extension — not on
    # PATH, no standalone install, no package-manager formula. Nothing here caught it.
    _cb = dispatch.claude_bin(cfg)
    _cb_resolved = _cb if os.path.sep in _cb else shutil.which(_cb)
    if _cb_resolved and os.path.sep in _cb and not os.access(_cb_resolved, os.X_OK):
        print("  %s dispatch.claude_bin points at %s, which is not executable. Every "
              "`spawn --launch` will fail AFTER creating a worktree, a branch and a claim."
              % (RED + "ERROR" + OFF, _cb))
        bad += 1
    elif not _cb_resolved:
        print("  %s dispatch.claude_bin %r does not resolve — not on PATH and not an absolute "
              "path. `spawn --launch` cannot start anything; `spawn` without it still prepares "
              "the room. Set `dispatch.claude_bin` in .showrunner/config.local.json to the "
              "absolute path (an editor-bundled binary is the common case, and its directory "
              "carries a version that changes on update)."
              % (RED + "ERROR" + OFF, _cb))
        bad += 1
    else:
        print("  %s dispatch.claude_bin resolves: %s" % (GRN + "ok   " + OFF, _cb_resolved))
        # THE VERSION, SHOWN NOT JUDGED. A binary too old for the configured model resolves
        # fine and then dies on every Crawler's first API call. Which versions serve which model
        # is the CLI's to say, and it does, in its own error; this only makes a stale binary
        # visible before a fan-out finds it.
        try:
            _v = subprocess.run([_cb_resolved, "--version"], capture_output=True, text=True,
                                timeout=15)
            _vt = ((_v.stdout or "").strip() or (_v.stderr or "").strip()).splitlines()
            if _v.returncode == 0 and _vt:
                print("  %s dispatch.claude_bin --version: %s" % (GRN + "ok   " + OFF, _vt[0][:120]))
            else:
                print("  %s dispatch.claude_bin --version exited %d: %s"
                      % (YEL + "warn " + OFF, _v.returncode, (_vt or ["(no output)"])[0][:120]))
        except (OSError, subprocess.SubprocessError) as exc:
            print("  %s dispatch.claude_bin --version could not run: %s"
                  % (YEL + "warn " + OFF, exc))

    # THE CODEX CHECKS, only when the config names Codex: the same ones `spawn --launch` runs,
    # so a missing sign-in or a model Codex does not list shows before a spawn finds it.
    bad += _doctor_codex(cfg)

    # #22 — knowable from the config with nothing running, so it is worth saying here rather
    # than one Crawler at a time in the middle of a fan-out.
    for path, dirname in harness.inject_conflicts(cfg):
        print("  %s inject %r is INSIDE the harness directory %s. Injecting it creates that "
              "directory before the harness is provisioned, after which provisioning leaves it "
              "alone and the harness cannot answer `worktree --porcelain` — so every spawn "
              "aborts blaming the harness's embedding contract for a config conflict.\n"
              "        The harness owns what crosses into a worktree: set harness.installer, or "
              "track %s in git."
              % (RED + "ERROR" + OFF, path, dirname, dirname))
        bad += 1

    # THE WATCHDOG THAT CANNOT SEE A SUBAGENT (issue #23). `showrunner waiting` was built for
    # exactly one consumer and nothing connects them, so the default state of a two-layer
    # install is: the guard exists, the answer exists, and they are not talking. The failure is
    # silent in the direction that trains people to ignore alarms — an orchestrator that has
    # correctly dispatched a full wave gets rung, then pages the human, and the operator raises
    # the idle threshold until the genuinely wedged run is invisible too.
    for dirname in harness.spec(cfg)["dirs"]:
        state, detail = harness.waiting_probe(cfg, dirname)
        if state is None:
            continue
        if state == "armed":
            print("  %s %s's idle watchdog is wired to an answer about dispatched work: %s"
                  % (GRN + "ok   " + OFF, dirname, detail))
        elif state == "failing":
            print("  %s %s's waiting probe is CONFIGURED AND FAILING (%s). 'could not answer' "
                  "rings and reports failing, so this reads as a broken watchdog rather than "
                  "as the config error it is — check the path is absolute and executable."
                  % (RED + "ERROR" + OFF, dirname, detail or "no command"))
            bad += 1
        else:
            print("  %s %s's idle watchdog has NO waiting probe, so a fanned-out orchestrator "
                  "waiting on Crawlers it cannot hurry looks identical to one that fell asleep "
                  "— it gets rung, and at the ring cap it pages a human for a healthy run.\n"
                  "        A human arms this once per install, deliberately: a verb showrunner "
                  "could call would be callable by the sessions being watched, and a probe of "
                  "`true` is the watchdog switched off by the thing it watches.\n"
                  "        Set %s to:\n            %s\n"
                  "        The hook, not `showrunner waiting` directly: it maps the verb's exit 3 "
                  "(BLOCKED or STALLED) to 'not waiting' with the reason on stderr, which the watchdog "
                  "logs; a bare 3 reads as a probe that could not answer."
                  % (YEL + "warn " + OFF, dirname, detail or "the harness's waiting-probe key",
                     os.path.join(cfg.root, ".showrunner", "hooks", "waiting-probe.sh")))

    # THE BINARY EVERY BRIEF NAMES. A Crawler's proof-of-done, its close, its stop-gate trigger
    # all route through one absolute path, and this repo spent a week naming one that did not
    # exist — `install.sh` places it and a development checkout never runs its own installer.
    # Absolute and canonical and dead reads exactly like absolute and correct.
    sr = brief.sr_bin(cfg)
    if os.access(sr, os.X_OK):
        print("  %s the binary every brief names resolves: %s" % (GRN + "ok   " + OFF, rel(sr, cfg.root)))
        # WHICH COPY, AND HOW OLD. A self-vendored pin is what lets this repo edit the tool its
        # own guards run — but a pin nobody refreshes guards with rules from whenever it was
        # taken, and that is invisible: the guard answers normally, it just answers an older
        # question. Same "configured but inert" class as a hook that is registered and dead.
        if os.path.realpath(sr).startswith(os.path.realpath(
                os.path.join(cfg.root, ".showrunner_self")) + os.sep):
            # THE REMEDY MUST NAME A BINARY THAT CAN ACTUALLY RE-PIN, and the resolved one
            # cannot: `self --pin` extracts from the checkout the RUNNING code lives in, and the
            # pinned copy is not a checkout — it refuses, correctly. Printing `sr` here named the
            # pin re-pinning itself, which is a remedy that exits 2. `lease.REMEDIES` says this
            # project has shipped a dead remedy twice; this would have been the fourth.
            repin = os.path.join(cfg.root, "bin", "showrunner")
            repin = rel(repin, cfg.root) if os.access(repin, os.X_OK) else (
                "<from a showrunner checkout> bin/showrunner")
            # ASKED OF THE ONE OWNER, not computed again here. This block and the session
            # announcement answer the same question, and two copies of one rule is how they drift —
            # the failure this file spends most of its comments removing.
            state = pin.self_pin_state(cfg, sr)
            if state is None:
                pass
            elif state[0] == "ok":
                print("  %s   ...%s" % (GRN + "ok   " + OFF, state[1]))
            else:
                print("  %s   ...%s" % (YEL + "warn " + OFF, state[1]))
    else:
        print("  %s %s does not exist or is not executable, and every Crawler brief tells its "
              "agent to run it. Run install.sh, or work from a checkout that carries "
              "bin/showrunner." % (RED + "ERROR" + OFF, sr))
        bad += 1

    if gates.load_baseline(cfg) is None:
        print("  %s no baseline recorded — `showrunner baseline` on a known-good tree, or "
              "integration cannot tell a new failure from a pre-existing one." % (YEL + "warn " + OFF))
    return 2 if bad else 0


# ----------------------------------------------------------------- status
def crawler_funding(entry):
    """A Crawler's funding as `status --json` and `show` print it. A record from before funding
    was recorded inherited its launcher's environment, so it reads `inherited`."""
    return {"funding": entry.get("funding") or dispatch.FUNDING_INHERITED,
            "funding_changed_at": entry.get("funding_changed_at"),
            "funding_env_file": entry.get("funding_env_file")}


def _in_progress_rows(cfg, in_prog):
    """The `in_progress` rows `status --json` and `snapshot` print. `parked` is the raw column;
    `park_lapsed` is why that park no longer counts (`campaign.park_lapsed`), or "" while it
    does or there is none, so a reader of `parked` alone sees what it always saw."""
    crawler_leaves = campaign.crawler_leaf_ids(cfg)
    return [{"id": x["id"], "actor": x.get("actor"), "parked": bool(x.get("parked")),
             "park_lapsed": campaign.park_lapsed(x, crawler_leaves)} for x in in_prog]


def _status_json(cfg, ready, in_prog):
    crawlers = []
    for c in campaign.load(cfg).get("crawlers") or []:
        row = {k: c.get(k) for k in ("crawler", "leaf", "state", "session", "pid", "worktree")}
        row["live"] = bool(c.get("pid")) and campaign.live(c)
        row.update(crawler_funding(c))
        crawlers.append(row)
    print(json.dumps({"ready": [x["id"] for x in ready],
                      "in_progress": _in_progress_rows(cfg, in_prog),
                      "crawlers": crawlers}, indent=2, sort_keys=True))
    return 0


def cmd_status(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg, readonly=True)
    ready = g.ready()
    in_prog = [x for x in g.list(status=G.IN_PROGRESS) if not x.is_epic]
    if getattr(args, "json", False):
        return _status_json(cfg, ready, in_prog)
    print("%s%s%s — graph %s" % (BOLD, cfg.project_name, OFF, g.name))
    print("  ready: %d   in progress: %d   done: %d   refuted: %d"
          % (len(ready), len(in_prog), len(g.list(status=G.CLOSED)), len(g.list(status=G.REFUTED))))
    for leaf in ready[:20]:
        d = lanes.route(cfg, leaf)
        print("  %sready%s  %-16s %-9s %s" % (GRN, OFF, leaf["id"], d["lane"], leaf.get("title", "")[:70]))
    # A DEAD HOLDER IS NOT A CLAIM (dead-crawler-detect). A Crawler that died on its first turn
    # left its leaf reading `claimed` here forever, beside a generic stale-claim count whose
    # remedy is `reap` — which releases the claim, when the tree and the recorded session are
    # what `resume` needs. Only a LAUNCHED Crawler (a recorded pid) can be called dead; a claim
    # nobody dispatched is a different question.
    dead = campaign.dead_holders(cfg, in_prog)
    crawler_leaves = campaign.crawler_leaf_ids(cfg)
    for leaf in in_prog:
        d = dead.get(leaf["id"])
        # EXITED BEFORE PARKED: only a park that does not count (a dead watcher) can have a dead
        # holder, and that park accounts for nobody. A LAPSED park on a Crawler that is still
        # running is not a park either, so it is not tagged as one; the row still carries the
        # park, so the line under it says it lapsed and why.
        lapsed = "" if d else campaign.park_lapsed(leaf, crawler_leaves)
        tag = ("exited" if d else "lapsed" if lapsed
               else "parked" if leaf.get("parked") else "claimed")
        print("  %s%s%s %-16s %-9s %s" % (RED if d or lapsed else YEL, tag, OFF, leaf["id"],
                                          leaf.get("actor") or "?", leaf.get("title", "")[:70]))
        if lapsed:
            print("        park lapsed: %s" % lapsed)
        if d:
            # EXITED WITHOUT CLOSING (#125), with how: the CLI's own result line when the log
            # has one, else its last error line, else "no result line".
            print("        exited without closing: its Crawler %s (pid %s) is not running; "
                  "ended: %s — %s" % (d["crawler"], d.get("pid"),
                                        dispatch.exit_summary(d.get("ended") or {}),
                                        dispatch.resume_command(leaf["id"])))
    ls = locks.LockSet(cfg)
    for name in ls.names():
        for lock in ls.slot_locks(name):
            state, h = lock.state()
            if state != locks.FREE:
                print("  lock %-10s %s by pid %s (%s)%s"
                      % (lock.name, state, h.get("pid"), h.get("who"),
                         " — " + locks.STALE_NOTE if state == locks.STALE else ""))
    try:
        stale = g.stale_claims()
    except Refused:
        stale = []
    stale = [x for x in stale if x[0]["id"] not in dead]
    if stale:
        print("  %s%d stale claim(s)%s — run `showrunner reap`" % (RED, len(stale), OFF))
    # #69 — THE THIRD VERDICT, next to the other two and pointedly NOT offering reap. Every
    # signal status had was about a process, and a session parked at a prompt is indis-
    # tinguishable from one mid-computation by any of them: one Crawler produced nothing for
    # 55 minutes while `ps`, `%CPU` and `heartbeat_ts` all read healthy, and a human caught it
    # by asking why goldens were taking 74 minutes. The remedy printed here is to PROMPT the
    # session, never to reclaim it — a stalled Crawler's process is the only thing holding its
    # uncommitted work, so the reap this line does not suggest is the destructive one.
    try:
        stalled = g.stalled_claims()
    except Refused:
        stalled = []
    for leaf, why in stalled:
        print("  %sstalled%s %-16s %-9s %s" % (RED, OFF, leaf["id"],
                                               leaf.get("actor") or "?", why))
    if stalled:
        eprint("  A stalled Crawler is ALIVE, so do NOT reap it — its process may hold the "
               "only copy of uncommitted work. Prompt the session; reclaim only if its tree "
               "turns out to be safe.")
    # #29 — SURFACED WHERE SOMEBODY IS ALREADY LOOKING. The detection existed and was reachable
    # only through `reap`, a verb somebody has to decide to run — and a lingering process is
    # invisible by construction, so nothing prompts that decision. Two of them polled for four
    # hours past their own closes and exhausted a shared rate limit, taking down a turn-end gate
    # for every other agent.
    ling = campaign.lingering_crawlers(cfg)
    if ling:
        print("  %s%d crawler process(es) outlived their leaf%s — run `showrunner reap`"
              % (RED, len(ling), OFF))
        for item in ling[:5]:
            print("        %s (leaf %s, pid %s) — %s"
                  % (item["crawler"], item["leaf"], item["pid"], item["why"]))
        eprint("  A finished session does not idle: it keeps polling whatever it was told to "
               "poll, and that is a SHARED cost — the run that notices is usually not the run "
               "that pays.")
    from . import bodyfile as _bf
    for _leaf in (g.ready() if hasattr(g, "ready") else []):
        _d = _bf.drift(cfg, _leaf)
        if _d:
            print("  %sbody file drifted%s %s — %s (%s). `showrunner edit %s --body-file %s`"
                  % (YEL, OFF, _leaf["id"], _d["path"], _d["summary"], _leaf["id"], _d["path"]))
    _orphans, _looked = campaign.orphan_processes(cfg)
    if _orphans:
        print("  %s%d process(es) still running in dead Crawlers' trees%s — `showrunner reap` "
              "lists them, `reap --apply` stops the ones proven to be the Crawler's:"
              % (YEL, len(_orphans), OFF))
        for o in _orphans[:5]:
            print("        pid %s in %s, %ss — %s" % (o["pid"], o["worktree"], o["age"],
                                                     o["command"][:70]))
    _gc_nudge(cfg)
    return 0


GC_NUDGE_AT = 10


def _gc_nudge(cfg):
    """Say when worktrees pile up (#99), from a COUNT, so `status` stays cheap.

    Which trees are reclaimable is a git question per tree — `gc` asks it. This only counts the
    directories, which is one listing, and names the verb that answers the expensive half. Trees
    pile up silently because nothing in a normal run looks at the worktree root; the reported
    campaign reached 54 and a host that crawled before anyone counted.
    """
    try:
        at = int((cfg.get("gc_nudge_at") if hasattr(cfg, "get") else None) or GC_NUDGE_AT)
        n = len([d for d in os.listdir(cfg.worktree_root)
                 if os.path.isdir(os.path.join(cfg.worktree_root, d))])
    except (OSError, TypeError, ValueError):
        return
    if n >= at:
        print("  %s%d worktrees on disk%s — `showrunner gc` lists which are merged and clean, and "
              "`showrunner gc --apply` removes those. Showrunner's own provisioning is not "
              "counted as uncommitted work." % (YEL, n, OFF))


# ------------------------------------------------------------------ graph
def cmd_add(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    body = args.body or ""
    if args.body_file:
        with open(args.body_file) as fh:
            body = fh.read()
    from .collide import NO_INTEGRATE
    leaf_id = g.add(args.title, body=body, kind=args.kind, leaf_id=args.id,
                    labels=(args.label or []) + ([NO_INTEGRATE] if args.no_integrate else []),
                    paths=_path_args(args.path), matches=_path_args(args.matches))
    for parent in args.after or []:
        g.dep(leaf_id, parent)
    if args.body_file and args.body_file != "-" and os.path.isfile(args.body_file):
        from . import bodyfile
        bodyfile.record(cfg, leaf_id, args.body_file, body)
    events.emit(cfg, "leaf.added", {"leaf": leaf_id, "title": args.title, "leaf_kind": args.kind,
                "labels": args.label or [], "after": args.after or []})
    # AT ADD TIME, not only at `plan`. `plan` already refuses to be neutral about an unmatched
    # leaf, and that is the only reason a consumer caught a pure-software leaf queued against a
    # device lane. But `plan` may never run before `spawn`, and `add` is where the human still
    # has the context to fix it -- a label typo discovered at plan time is a leaf you have
    # already reasoned about twice.
    _leaf = g.show(leaf_id)
    eprint(_lane_line(lanes.route(cfg, _leaf), leaf_id, bool(_leaf.paths_list)))
    _cited_prs(cfg, body)
    print(leaf_id)
    return 0


def _lane_line(d, leaf_id, has_paths):
    """The one line `add` prints about where the leaf routed: lane, resource, and why.

    EVERY ADD, matched or not. Only the unmatched case used to speak, so a leaf a serialized rule
    caught queued for the resource with nothing said, and the first a human heard of it was a
    wave that would not start. On stderr, so stdout stays the bare leaf id a caller captures.

    No "pure logic" path is known here, and none must be: routing by path is
    a config rule with a `paths` match, so a serialized leaf that HAS paths is told that, and
    nothing here guesses at what its files are.
    """
    lane, res = d.get("lane"), d.get("resource")
    queue = (", which owns resource %r — this leaf will queue for it" % res) if res else ""
    if d.get("matched"):
        line = "lane: %s → %s%s (%s)." % (leaf_id, lane, queue, d.get("why"))
    else:
        line = ("note: %s matches no lane rule, so it defaults to %s%s. An unmatched leaf is a "
                "missing rule, not a neutral outcome. Fix it in place with "
                "`showrunner edit %s --label <label>` — no need to close and re-create."
                % (leaf_id, lane, queue, leaf_id))
    if lane == lanes.SERIALIZED and has_paths:
        line += (" To route it by its paths instead, add a \"paths\" match to a headless rule in "
                 "`lanes` (.showrunner/config.json).")
    return line


def _cited_prs(cfg, body):
    """Name the merged PRs of every issue `body` cites, on stderr: `add` prints the leaf id on
    stdout for a caller to capture. Prints, never refuses — see citedprs (#124)."""
    from . import citedprs
    for line in citedprs.report(cfg, body):
        eprint("%scited %s%s" % (YEL, line, OFF))


def cmd_dep(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    if getattr(args, "remove", False):
        # A WRONG EDGE HAD NO WAY BACK. `edit` exists because "the body IS the brief, so a wrong
        # one dispatches a wrong task, and before this verb there was no way back" — every clause
        # of that applies to an edge, which does something worse than mis-describe work: it HIDES
        # it. `ready` means unblocked, so a false parent keeps a leaf out of the discovery surface
        # entirely. The only routes left were editing the graph database by hand or closing a leaf
        # that is not done, which spends the proof-of-done gate on a decision nobody made.
        if not g.undep(args.child, args.parent):
            # NOT AN ERROR, AND NOT A SHRUG. The end state the caller asked for is the end state
            # they have. But reporting "removed" would tell them their graph changed when it did
            # not, and somebody who mistyped an id would walk away believing a leaf was freed.
            print("no such dependency: %s was not blocked by %s — nothing removed"
                  % (args.child, args.parent))
            return 0
        print("%s is no longer blocked by %s" % (args.child, args.parent))
        return 0
    g.dep(args.child, args.parent)
    print("%s is blocked by %s" % (args.child, args.parent))
    return 0


def _campaign_show_doc(cfg, session, started):
    """`campaign show --json`: the same facts the text prints, as data a consumer cannot misparse.

    A consumer that parsed the text had to tell a name apart from "none started", "the repo-wide
    one" and "<name> — none started", and broke on any rewording. Worse, it rebuilt the
    orchestrator identity itself, which is wrong wherever `dispatch.chat.identity` or
    `chat.channel_prefix` is set — so the identity here is the one `spawn` joins rooms under.

    `bound` KEEPS "" APART FROM None: "" is a deliberate binding to the repo-wide campaign, None
    is no binding. `bound_known` is false when there is no session id to look a binding up by,
    so None there means "could not look", never "not bound".

    `you_lead` is the sub-campaign a recorded Crawler leads at the next tier -- NOT this session's
    lead role, which is `role` (`lead: true`). Read as the same thing, `you_lead: null` beside a
    roster saying "LEAD ... held by you" looked like a contradiction.
    """
    bound = None
    if session:
        entry = config.read_session_bindings(cfg.root).get(session)
        if isinstance(entry, dict) and "campaign" in entry:
            bound = entry["campaign"]
    sub = roles.lead_config(cfg)
    name = cfg.campaign or None
    return {
        "campaign": name,
        "default": name is None,
        "started": bool(started),
        "named_by": cfg.campaign_source or None,
        "you_lead": sub.campaign if sub is not None else None,
        "role": roles.held_role(cfg, session),
        "session": session or None,
        "bound": bound,
        "bound_known": bool(session),
        "orchestrator_identity": dispatch.orchestrator_identity(cfg),
    }


def cmd_campaign(args):
    """Bind THIS session to a campaign, so its hooks resolve it. See config._campaign_from_session.

    THE CASE THIS EXISTS FOR: many agents running showrunner in ONE monorepo on one machine, each
    with its own campaign and its own Crawlers. Every other way of naming a campaign fails that:
    `config.local.json` is per-CHECKOUT, so whoever writes it decides for everybody's hooks and
    takes seats from live holders; SHOWRUNNER_CAMPAIGN is per-session but can only be set BEFORE
    a session starts, so an agent already running cannot choose one at all.
    """
    cfg = _cfg(args)
    session = getattr(args, "session", None) or caller_session()
    verb = getattr(args, "campcmd", None) or "show"

    if verb == "show":
        _state = roles.campaign_state(cfg)
        _started = bool(_state and _state["total"]) or bool(campaign.load(cfg).get("crawlers"))
        if getattr(args, "json", False):
            print(json.dumps(_campaign_show_doc(cfg, session, _started), indent=2,
                             sort_keys=True))
            return 0
        if cfg.campaign:
            print("campaign: %s%s" % (cfg.campaign, "" if _started else
                                      " — none started (no leaves, no Crawlers yet)"))
        else:
            print("campaign: %s" % ("the repo-wide one" if _started else
                                    "none started — no leaves and no Crawlers in this checkout; "
                                    "the first `%s add <title>` starts one" % brief.sr_bin(cfg)))
        print("named by: %s" % (cfg.campaign_source or "nothing — this is the default"))
        _sub = roles.lead_config(cfg)
        if _sub is not None:
            print("you lead: %s (add, spawn, ready, status, reconcile and integrate resolve "
                  "there; they integrate into your branch)" % _sub.campaign)
        if session:
            bound = config.read_session_bindings(cfg.root).get(session)
            # "" IS A BINDING — the repo-wide campaign, chosen deliberately. `or "not bound"`
            # collapsed it into the absence of one, so `show` reported "not bound" one line under
            # "named by: session" and contradicted itself. The store keeps the distinction and
            # the resolver honours it; only this line threw it away, which is the falsy-coercion
            # this whole feature exists to avoid, in the code that reports on it.
            if not isinstance(bound, dict) or "campaign" not in bound:
                print("this session: not bound")
            elif bound["campaign"] == "":
                print("this session: bound to the repo-wide campaign")
            else:
                print("this session: %s" % bound["campaign"])
        else:
            # A SESSION ID IS NOT ALWAYS THERE, and saying so beats printing "not bound" — which
            # would read as a fact about the binding rather than about the lookup.
            print("this session: CANNOT TELL — no session id in the environment, so which "
                  "binding applies cannot be determined")
        return 0

    if not session:
        eprint("no session id — nothing identifies which agent to bind. showrunner reads "
               "SHOWRUNNER_SESSION, CLAUDE_CODE_SESSION_ID or CLAUDE_SESSION_ID, or pass "
               "--session explicitly.")
        return 2

    if verb == "clear":
        config.bind_session(cfg.root, session, None)
        print("unbound this session; it now resolves the checkout default, or the repo-wide "
              "campaign if there is none")
        return 0

    name = getattr(args, "name", None)
    if getattr(args, "repo_wide", False):
        name = ""
    if name is None:
        eprint("`campaign use` needs a name, or --repo-wide (equivalently a literal \"\") to "
               "bind the repo-wide campaign")
        return 2
    config.bind_session(cfg.root, session, name)
    print("bound this session to %s"
          % ("the repo-wide campaign" if name == "" else "campaign %r" % name))
    # SAY WHETHER IT WILL ACTUALLY TAKE EFFECT. A binding is BELOW the environment, so a session
    # launched with SHOWRUNNER_CAMPAIGN set keeps that campaign — and reporting "bound" while
    # every command goes on resolving something else is the claim-about-a-thing-that-did-not-
    # happen this project spends its time removing.
    after = config.load(cfg.root)
    # ASKED OF THE SOURCE, not of the value. The question is "did this binding take effect", and
    # comparing the resolved campaign to the name answers it wrongly for the repo-wide one:
    # binding "" resolves to None, `None != ""`, and the NOTE fired on a binding that was working
    # — telling an agent that the thing protecting it was not in effect. `campaign_source` says
    # which layer answered, which is the fact the sentence is actually about.
    if after.campaign_source != "session":
        print("  NOTE: this session still resolves %r, named by the %s, which outranks a "
              "binding. The binding applies once that no longer names one."
              % (after.campaign, after.campaign_source))
    return 0


def cmd_list(args):
    cfg = _cfg(args, lead=True)
    leaves = _graph(cfg, readonly=True).list(status=args.status)
    if args.json:
        print(json.dumps(leaves, indent=2, sort_keys=True))
        return 0
    for leaf in leaves:
        print("%-16s %-12s %-8s %s" % (leaf["id"], leaf["status"], leaf["kind"], leaf.get("title", "")))
    return 0


def cmd_show(args):
    """The leaf, plus WHAT ITS TREE WAS ACTUALLY CUT FROM if one was spawned (#73).

    `spawn` has recorded `base`/`base_sha` since #33 and nothing ever showed them back. They
    were load-bearing but invisible: `campaign.is_empty` and `lease.base_sha_of` both read the
    recorded sha, so the fact existed and no operator surface answered "where is this tree
    cut from" — the one question a Crawler on a wrong tree needs asked about it. The Crawler
    that caught the reported case ran `git merge-base --is-ancestor` by hand.

    UNDER ITS OWN KEY, not merged into the leaf. The leaf is a graph record and consumers
    round-trip it; `crawler_base` is a different fact from a different store, and flattening
    them would let a stale campaign entry read as graph state.
    """
    cfg = _cfg(args)
    leaf = _graph(cfg, readonly=True).show(args.id)
    entry = next((c for c in (campaign.load(cfg).get("crawlers") or [])
                  if c.get("leaf") == args.id), None)
    if entry:
        leaf = dict(leaf)
        leaf["crawler_base"] = {"asked_for": entry.get("base"),
                                "sha": entry.get("base_sha"),
                                "branch": entry.get("branch"),
                                "crawler": entry.get("crawler")}
        leaf["crawler_funding"] = crawler_funding(entry)
    print(json.dumps(leaf, indent=2, sort_keys=True))
    return 0


def cmd_ready(args):
    cfg = _cfg(args, lead=True)
    ready = _graph(cfg, readonly=True).ready()
    if args.json:
        print(json.dumps(ready, indent=2, sort_keys=True))
        return 0
    for leaf in ready:
        print("%-16s %s" % (leaf["id"], leaf.get("title", "")))
    return 0


def cmd_claim(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    if args.next:
        leaf = g.claim_next(args.actor, pid=args.pid, tree=args.tree, session=args.session,
                            prefer=[args.id] if args.id else None)
        if not leaf:
            print("no ready leaf available — either the graph is dry or siblings hold them all")
            return 1
    else:
        if not args.id:
            die("name a leaf, or use --next to take whichever one is free", code=64)
        leaf = g.claim(args.id, args.actor, pid=args.pid, tree=args.tree, session=args.session)
    events.emit(cfg, "leaf.claimed", {"leaf": leaf["id"], "actor": leaf.get("actor"),
                "claim_pid": leaf.get("claim_pid"), "tree": leaf.get("claim_tree"),
                "how": "next" if args.next else "named"})
    print("claimed %s as %s (pid %s)" % (leaf["id"], leaf.get("actor"), leaf.get("claim_pid")))
    return 0


def cmd_release(args):
    cfg = _cfg(args)
    _graph(cfg).release(args.id, args.reason or "released")
    events.emit(cfg, "leaf.released", {"leaf": args.id, "reason": args.reason or "released"})
    print("released %s back to ready" % args.id)
    return 0


def cmd_park(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    # A LEAD'S OWN CLAIM (#114) is a parked leaf no Crawler record names. `waiting` counts it
    # only while the watcher recorded here is alive, so the watcher is checked now, while the
    # caller can still fix it, rather than discovered dead by the probe.
    #
    # A CRAWLER WAITING ON ITS OWN BACKGROUND WAITER (#121) records it the same way: both stop
    # gates then excuse the leaf only while that pid lives. `--until` stays refused for a
    # Crawler: its wake is a process it started, and a self-declared deadline with no process
    # behind it would silence the inert-Crawler alert while nothing is running at all.
    lead = args.id not in {c.get("leaf") for c in campaign.load(cfg).get("crawlers", [])}
    watch = None
    if args.until and not lead:
        die("%s is a Crawler's leaf, and --until is for a leaf the lead claimed itself — a "
            "Crawler waits on a process it started, so name it with --watcher-pid <its pid>"
            % args.id, code=2)
    if args.watcher_pid:
        from .util import process_started, session_pid
        pid = args.watcher_pid
        if pid in (g.show(args.id).get("claim_pid"), session_pid()[0]):
            die("watcher pid %d is the session holding this leaf, which is alive for as long as "
                "it asks and so proves nothing — name the background watcher's pid" % pid, code=2)
        # `ps` answering for the pid is the liveness check: a pid nothing holds has no start time.
        started = process_started(pid)
        if started is None:
            die("watcher pid %d is not running, or its start time could not be read so a "
                "recycled pid could not be told apart from it — not recorded. Record the process "
                "that will wake you while it is alive" % pid, code=2)
        watch = {"pid": pid, "started": started}
    # A SCHEDULED SLOT (#115) has no process between firings, so the lead declares when it
    # expects to be woken. Bounded by config, so the declaration cannot silence the watchdog for
    # longer than one slot plus slack; with --watcher-pid as well, both must hold.
    if args.until:
        max_sec = int(((cfg.get("park") if hasattr(cfg, "get") else None) or {})
                      .get("until_max_sec") or config.DEFAULTS["park"]["until_max_sec"])
        try:
            until = campaign.parse_until(args.until, max_sec)
        except ValueError as e:
            die(str(e), code=2)
        watch = dict(watch or {}, until=until)
    g.park(args.id, args.reason, watch=watch)
    events.emit(cfg, "leaf.parked", {"leaf": args.id, "reason": args.reason,
                                     "watcher_pid": args.watcher_pid,
                                     "until": (watch or {}).get("until")})
    if watch and watch.get("until"):
        print("parked %s — `waiting` counts it until %s%s, and stops counting once that passes."
              % (args.id, campaign._stamp(watch["until"]),
                 " and only while watcher pid %d is alive" % watch["pid"] if watch.get("pid") else ""))
    elif watch and not lead:
        print("parked %s — both stop gates count it as waiting while watcher pid %d is alive. "
              "Once it exits the Crawler is inert again: unpark when it wakes you."
              % (args.id, watch["pid"]))
    elif watch:
        print("parked %s — `waiting` counts it while watcher pid %d is alive, and stops the "
              "moment it exits." % (args.id, watch["pid"]))
    elif lead:
        print("parked %s — the claim survives, but it will NOT count as waiting: no Crawler "
              "owns this leaf and no watcher was recorded, so `waiting` still says not waiting "
              "and the watchdog keeps ringing. Re-park with --watcher-pid <pid> to name the "
              "process that will wake you, or --until <when> for a scheduled slot." % args.id)
    else:
        print("parked %s — the claim survives; a parked Crawler is accounted for, not dead." % args.id)
    return 0


def cmd_unpark(args):
    cfg = _cfg(args)
    res = _graph(cfg).unpark(args.id)
    events.emit(cfg, "leaf.unparked", {"leaf": args.id, "claim_pid": res["pid"],
                                       "how": res["how"]})
    print("unparked %s — %s" % (args.id, res["detail"]))
    return 0


def cmd_close(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    _close_order_check(cfg, args)
    leaf, notes = gates.close_gate(
        cfg, g, args.id, args.proof, args.reason, refuted=args.refuted,
        evidence=args.evidence, stale_proof_reason=args.stale_proof_reason,
        premise=args.premise, premise_read=args.premise_read,
        unreachable=args.unreachable, matches_waived=args.matches_waived)
    _outcome = ("refuted" if args.refuted else
                ("unreachable" if args.unreachable else "closed"))
    events.emit(cfg, "leaf.closed", {"leaf": leaf["id"], "outcome": _outcome,
                "proof": leaf.get("proof"), "premise": args.premise, "actor": leaf.get("actor")})
    print("%s %s (%s)" % ("REFUTED" if args.refuted else "closed", leaf["id"], leaf.get("proof")))
    # Spin the Crawler down as soon as its leaf closes: mark it finished and close its room.
    # The process is left alone here on purpose — it is mid-call at this exact moment, having
    # just run this very command. `reap` takes it if it is still alive after the grace window.
    _closed = g.show(leaf["id"]) or leaf
    for done in campaign.finish(cfg, leaf["id"], outcome=_outcome,
                                reason=_closed.get("close_reason") or args.reason):
        print("  %sspun down %s — %s%s" % (DIM, done["crawler"], done["channel"], OFF))
        if done.get("announce_detail") != "no room":
            # SAID WHEN IT FAILED: an orchestrator that was not told is idle until somebody asks.
            print("  %s%s%s" % (DIM if done["announced"] else YEL,
                                ("announced in the room — " if done["announced"] else
                                 "NOT announced, so the orchestrator was not woken — ")
                                + done["announce_detail"], OFF))
    for n in notes:
        if n.startswith(gates.MATCHES_WAIVED_NOTE):
            # LOUD, like the other overrides: a waived check is a decision somebody should see.
            eprint("%s%s%s" % (YEL, n, OFF))
            continue
        print("  %s%s%s" % (DIM, n, OFF))
    if galley.enabled(cfg):
        # SAID, NOT ENFORCED. Close is the Crawler's verdict on its own work; approval is a
        # reviewer's, and often arrives after the Crawler's last round. `integrate` owns the
        # galley gate, so a leaf closed before approval waits there instead of being refused here.
        try:
            from . import matches as _matches
            _base, _branch, _cwd = _matches.leaf_range(cfg, leaf["id"])
            verdict, why = galley.gate(cfg, _closed, _branch, _base, _cwd)
        except Exception as exc:                                    # noqa: BLE001
            verdict, why = "unknown", "could not be read: %s" % exc
        print("  %s%s%s" % (DIM if verdict in ("pass", "opt-out") else YEL,
                             galley.close_line(verdict, why), OFF))
    return 0


def _close_order_check(cfg, args):
    """A Crawler that LEADS may not close while its own children are unintegrated or live.

    The parent integrates this Crawler's branch as ONE leaf and never reads the campaign it
    led, so a close now would ship a branch missing its children's work and nobody upstream
    could see that it was. Refused, with the list; `--leave-children` closes anyway and says so
    loudly, for a lead that has decided the children's work is abandoned.
    """
    sub = roles.lead_config(cfg)
    if sub is None:
        return
    try:
        pending = campaign.open_children(sub)
    except Exception as exc:                                        # noqa: BLE001
        eprint("%sWARNING: could not read the campaign you lead (%s): %s — closing without "
               "knowing whether your children's work reached your branch.%s"
               % (YEL, sub.campaign, exc, OFF))
        return
    if not pending:
        return
    lines = "\n".join("    %s — %s" % (leaf, why) for leaf, why in pending)
    if getattr(args, "leave_children", False):
        eprint("%sWARNING: closing while %d child leaf/leaves in %s have not reached your "
               "branch:\n%s\n  Your parent integrates your branch WITHOUT them.%s"
               % (YEL, len(pending), sub.campaign, lines, OFF))
        return
    die("you lead %s, and %d child leaf/leaves there have not reached your branch:\n%s\n"
        "Your parent integrates your branch as one leaf and never looks inside the campaign you "
        "lead, so closing now ships it without them. Integrate them first (`%s integrate`), or "
        "pass --leave-children to close anyway." % (sub.campaign, len(pending), lines,
                                                     brief.sr_bin(cfg)), code=3)


def cmd_stop_gate(args):
    cfg = _cfg(args)
    # WHOSE turn-end is this? --leaf is exact and spawn bakes it into each Crawler's trigger.
    # Falling back to the tree: GAME_LOOP_REPO is set by the harness that invokes this trigger
    # and names the tree it is running in, which beats cwd because a trigger's working directory
    # belongs to whoever runs it. cwd last, for a hand-wired setup with no harness.
    tree = args.tree or os.environ.get("GAME_LOOP_REPO") or os.getcwd()
    ok, msg = gates.stop_gate(cfg, _graph(cfg), leaf_id=args.leaf, tree=tree)
    if not ok:
        # The session's own jobs, read only for a refusal's wording: the decision never rests
        # on them, so a failed read costs the hint and nothing else.
        pid, basis = util_session_pid()
        jobs = campaign.jobs_before(pid, time.time()) if is_resolved(basis) else []
        if jobs:
            ok, msg = gates.stop_gate(cfg, _graph(cfg), leaf_id=args.leaf, tree=tree, jobs=jobs)
    (print if ok else eprint)(msg)
    return 0 if ok else 2


# ----------------------------------------------------------------- design
def _design_caller(args, cfg):
    """(sessions, trees, may) for an ack: every id the caller could be, where it stands, and
    the `spawn --launch` seat check's answer."""
    me = getattr(args, "session", None) or caller_session()
    sessions = [x for x in (getattr(args, "session", None), caller_session(),
                            os.environ.get("SHOWRUNNER_CRAWLER")) if x]
    trees = [getattr(cfg, "tree", None), os.getcwd()]
    _reseat_before_dispatch(cfg, me)
    ok_, role, seat, _ = dispatch.may_dispatch(cfg, me)
    return sessions, trees, (ok_, role, seat)


def cmd_design_ack(args):
    cfg = _cfg(args, lead=True)
    sessions, trees, may = _design_caller(args, cfg)
    entry = design.ack(cfg, _graph(cfg), args.leaf, sessions, trees, who=args.who, may=may)
    print("acked the design note for %s" % args.leaf)
    print("  note    %s" % entry["note"])
    print("  sha256  %s" % entry["sha256"])
    print("  by      %s" % entry["by"])
    print("Editing the note withdraws this ack: `design status` compares the hash, not a flag.")
    return 0


def cmd_design_unack(args):
    cfg = _cfg(args, lead=True)
    sessions, trees, may = _design_caller(args, cfg)
    removed = design.unack(cfg, _graph(cfg), args.leaf, sessions, trees, who=args.who, may=may)
    print("withdrew the design ack for %s" % args.leaf if removed is not None
          else "%s had no design ack; nothing changed" % args.leaf)
    return 0


def cmd_design_status(args):
    """Read-only, never raises: every failure is `unknown` (exit 4), never `none` (exit 3)."""
    tree = args.tree or os.environ.get("GAME_LOOP_REPO") or os.getcwd()
    out = design.status(tree)
    try:
        if args.json:
            print(json.dumps(out, sort_keys=True))
        else:
            print("%s — %s" % (out["answer"], out["why"]))
            if out.get("leaf"):
                print("  leaf  %s" % out["leaf"])
            if out.get("note"):
                print("  note  %s" % out["note"])
    except BrokenPipeError:
        pass
    return design.EXIT.get(out.get("answer"), design.EXIT[design.UNKNOWN])


# ------------------------------------------------------------------- lock
def cmd_lock_status(args):
    cfg = _cfg(args)
    ls = locks.LockSet(cfg)
    names = [args.resource] if args.resource else ls.all_names()
    for name in names:
        pool = ls.pool(name)
        # A POOL OR A MACHINE-WIDE RESOURCE SAYS SO, then one line per slot. A capacity-1 repo
        # resource prints exactly the one line it always has.
        # THE COUNT SAYS WHERE IT CAME FROM: configured, default, from <file>, or the fallback.
        indent = ""
        if pool.capacity > 1 or pool.scope != locks.REPO or pool.capacity_from:
            print("%-14s capacity %d%s, %s (%s)"
                  % (name, pool.capacity,
                     " (%s)" % pool.capacity_source,
                     "machine-wide" if pool.scope == locks.MACHINE else "this repo", pool.root))
            indent = "  "
        for lock, state, h in pool.states():
            if state == locks.FREE:
                print("%s%-14s FREE" % (indent, lock.name))
            else:
                print("%s%-14s %s by pid %s (%s)%s since %s%s"
                      % (indent, lock.name, state, h.get("pid"), h.get("who"),
                         " in %s" % h["repo"] if h.get("repo") else "", h.get("ts"),
                         " — " + locks.STALE_NOTE if state == locks.STALE else ""))
    return 0


def _rebind_claim_to_this_session(cfg, tree, verdict):
    """Point the leaf claimed for THIS worktree at the process now working in it.

    Best-effort and silent on failure: `enter` is a SessionStart hook whose one job is to not
    break a session's startup, and a claim that stays unprovable is surfaced by `stale_claims`
    rather than released. Doing nothing here is the old behaviour, which is safe; raising is not.

    Only for a tree the CAMPAIGN RECORD names, so `git worktree add` cannot rebind somebody
    else's claim by entering a directory — the same rule `seat_roles` follows for exactly the
    same reason.
    """
    if verdict not in ("acquired", "own") or not tree:
        return
    try:
        entry = next((c for c in (campaign.load(cfg).get("crawlers") or [])
                      if os.path.realpath(cfg.abspath(c.get("worktree") or "")) ==
                      os.path.realpath(tree)), None)
        if not entry or not entry.get("leaf"):
            return
        pid, basis = util_session_pid()
        if not is_resolved(basis):
            return
        g = _graph(cfg)
        leaf = g.show(entry["leaf"])
        if (leaf or {}).get("status") != "in_progress":
            return
        if leaf.get("claim_pid") == pid:
            return
        g.rebind_claim(entry["leaf"], pid)
    except Exception:                                            # noqa: BLE001
        return


def cmd_worktree_enter(args):
    """SessionStart hook shape. ALWAYS exits 0 — see below.

    Exit 0 unconditionally, including on a detected hijack, and that is not timidity. A
    SessionStart hook cannot deny a session; a non-zero exit here would abort the session's
    startup over a condition this leaf explicitly does not yet enforce, which is a gate built
    before its failure was observed. The teeth are WL-05, on PreToolUse, where a refusal
    actually maps onto the event.
    """
    cfg = _cfg(args)
    session = args.session or caller_session()
    verdict, detail = lease.enter(cfg, session, path=args.path, who=args.holder)
    tree = detail.get("tree")
    h = detail.get("holder") or {}

    if verdict == "not-a-worktree":
        return 0
    # THE SESSION HAS ARRIVED, so point the leaf's claim at it. `spawn` takes the claim before
    # any session exists — it has to — so until the real process is known the claim names
    # nothing that can be proved alive. `--launch` rebinds the moment it has a pid; the path
    # that prepares a tree for you to start yourself had no such moment until this one. Entering
    # the tree IS that moment, and it is the same remedy at the same instant of knowing.
    _rebind_claim_to_this_session(cfg, tree, verdict)

    if verdict == "own":
        print("showrunner: you already hold worktree %s" % tree)
        return 0
    if verdict == "acquired":
        print("showrunner: worktree %s is yours (liveness basis: %s)"
              % (tree, h.get("pid_basis") or "?"))
    elif verdict == "reclaimed":
        prev = detail.get("previous") or {}
        print("showrunner: worktree %s was held by a session that is NOT alive (pid %s, "
              "session %s) — reclaimed.\n  Its work may still be in the tree. Nothing here "
              "deleted anything." % (tree, prev.get("pid"), (prev.get("session") or "?")[:8]))
    elif verdict == "unreadable":
        # THE REMEDIES COME FROM `lease.REMEDIES`, and this line is why that constant exists.
        # It used to hand-roll its own and print `worktree takeover`, which is a command this
        # repo has never had — in the one branch reserved for the state only a human can
        # resolve. REMEDIES says so in as many words ("NOT BUILT YET (WL-06)… a remedy naming a
        # command that does not exist is worse than no remedy, and this project has shipped
        # that twice"), and then a second copy of the rule shipped it a third time.
        print("showrunner: worktree %s holds an UNREADABLE pid (%r). It cannot be proved dead, "
              "so it will not be reclaimed — a partial write by a LIVE holder looks exactly "
              "like this.\n  Find out whether %s is still running. Meanwhile:\n"
              % (tree, (h.get("pid") or "")[:40], h.get("who") or "the holder"))
        print(lease.REMEDIES.format(sr=brief.sr_bin(cfg), tree=tree))
        return 0
    elif verdict == "unwritable":
        print("showrunner: worktree %s could NOT be leased, and this tree is unprotected.\n  %s"
              % (tree, detail.get("why", "")))
        return 0
    elif verdict == "no-liveness":
        print("showrunner: no session process could be resolved, so a lease here would have no "
              "liveness at all and was NOT taken (%s).\n  This tree is unprotected; that is "
              "said out loud rather than left to look like success." % h.get("why", ""))
        return 0
    elif verdict == "hijack":
        print(lease.OPTIONS.format(
            who=h.get("who") or "?", session=short_session(h.get("session")),
            pid=h.get("pid"), since=stamp(h.get("ts")),
            basis=h.get("pid_basis") or "unrecorded",
            caveat=lease.app_server_caveat(cfg, tree, h),
            sr=brief.sr_bin(cfg), tree=tree))

    # THE GUARD'S OWN ABSENCE, said where the reader is standing. The guard fails OPEN, so it
    # cannot announce that it is missing — it is not running. `doctor` reports it, but a
    # Crawler entering a tree never runs `doctor`, and a caveat filed where the reader does not
    # stand is a caveat they never had. One line, only when something is actually wrong.
    # EVERY non-ok finding, not only the errors. An untracked shim is a WARNING in `doctor` —
    # correctly, since the main checkout is still guarded — but from inside a WORKTREE it is
    # total absence, and this is the one reader standing in a worktree.
    inert = [m for level, m in lease.guard_health(cfg) if level != "ok"]
    if inert:
        print("\n  %sThe write guard for this tree is NOT ACTIVE:%s" % (YEL, OFF))
        for msg in inert:
            print("    - %s" % msg.split("\n")[0])
        print("    Your writes here are not checked against the lease. Nothing below denies.")

    # WHAT A WORKTREE DOES NOT ISOLATE, printed from the audit rather than restated here.
    # Restating it is how the two copies drift, and worktree.audit_shared is the one that gets
    # maintained because spawn already depends on it.
    shares = worktree.audit_shared(cfg)
    if shares and verdict in ("acquired", "reclaimed", "hijack"):
        print("\n  A lease covers this TREE. Still shared with every sibling:")
        for item in shares:
            print("    - %s" % item["what"])
    return 0


def cmd_worktree_fork(args):
    """Your own tree, from the same commit the held one started at. Exit 2 on refusal."""
    cfg = _cfg(args)
    session = args.session or caller_session()
    try:
        path, d = lease.fork(cfg, getattr(args, "from"), session, base=args.base, name=args.name)
    except Refused as exc:
        die(str(exc), code=2)
    print("forked %s -> %s" % (d["from"], d["tree"]))
    # Resolved, and described as what it IS rather than as what it usually is. This said
    # "the commit X started at, not HEAD" unconditionally, which is false the moment somebody
    # passes --base HEAD — the line then argued with itself in the same breath.
    print("  base    %s  (%s)" % (
        d["base"][:12],
        "explicit --base" if args.base else "the commit %s started at" % d["from"]))
    print("  path    %s" % rel(path, cfg.root))
    # REPORTED FROM THE ACQUIRE, not asserted. This printed "held by you" whatever happened,
    # including when the acquire had failed — the fresh tree the reader was just moved to was
    # UNGUARDED and they had been told the opposite, on the recovery path, by the remedy the
    # refusal recommends first.
    if d.get("leased"):
        print("  lease   held by you")
    else:
        # THE REASON IS READ BACK, not restated. `fork` records the failed acquire's holder in
        # `lease_holder`, whose `why` already says what went wrong — and this branch used to
        # hardcode "no session process could be resolved", which is only ONE of the reasons
        # `acquire` can fail. A field written and never read is a detector reporting to nobody,
        # and a duplicate of its content beside it is how the two start disagreeing: the day
        # acquire fails for a different reason, the record is right and the line is wrong.
        why = (d.get("lease_holder") or {}).get("why") or "the acquire returned no reason"
        print("  %slease   NOT TAKEN — this tree is UNGUARDED%s" % (YEL, OFF))
        print("          The fork itself worked and the tree is yours to use; what failed is "
              "the lease,\n          so nothing will refuse a second session that walks into "
              "it.\n          Reason: %s (session %r)." % (why, session or ""))
    for line in d.get("injected") or []:
        print("  inject  %s" % line)
    for line in d.get("provisioned") or []:
        print("  provision %s" % line)
    for line in d.get("warnings") or []:
        print("  note    %s" % line)
    return 0


class _LazyVersion(argparse.Action):
    """`--version`, resolved only when ASKED.

    argparse's built-in version action takes a finished string, which would mean resolving
    provenance while BUILDING the parser — on every invocation. `worktree guard` runs from a
    PreToolUse hook on every Write, Edit and Bash in the repo, so that would put a `git
    rev-parse` subprocess in front of every tool call in every session, to answer a question
    nobody asked. Lazy here is not a micro-optimisation; it is the difference between a version
    string and a tax.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        # `--json` may come AFTER `--version` on the line, and this action fires the moment
        # argparse reaches `--version` — so the flag is read from the argv being parsed.
        if "--json" in getattr(parser, "_sr_argv", ()):
            print(json.dumps(pin.as_json(), sort_keys=True))
        else:
            print(pin.describe())
        parser.exit()


def cmd_self(args):
    """`showrunner self` — pin the tool's own code at a git ref, for a central install.

    A repo wired with `install.sh --central` runs whatever is pinned at the central path on its
    next call, so re-pinning that path IS the upgrade. showrunner keeps no list of the repos
    wired to it; `showrunner --version` inside one says what it runs.
    """
    # NO CONFIG IS LOADED HERE, and its absence is the fix rather than an oversight. Both halves
    # of this verb are about a DIRECTORY and a checkout of showrunner's own code; neither is
    # about the consumer project you happen to be standing in. Passing that project's config to
    # `pin` is what made `self --pin` archive from the wrong repository.
    if args.stamp_install:
        return _stamp_install(args)
    if not args.pin:
        # THE READ SIDE, reachable on its own. A stamp that can only be written by the command
        # that writes it is one nobody checks between upgrades.
        if not args.dest:
            die("self: --dest names the pinned checkout to report on, or pass --pin <ref> "
                "--dest <path> to create one.", code=64)
        found = pin.read_pin(os.path.abspath(os.path.expanduser(args.dest)))
        if not found:
            print("no pinned checkout at %s (no %s)" % (args.dest, pin.PINNED_FILE))
            return 1
        if found.get("unreadable"):
            # A PIN THAT IS THERE AND CANNOT BE READ, reported as that. It used to reach the
            # branch above and print "no pinned checkout", which is a different fact and the
            # one that sends a reader looking for a directory that is sitting right there.
            print("%s%s exists at %s and CANNOT BE READ (%s) — this is a pin whose commit is "
                  "unknown, not the absence of one. Re-pin it.%s"
                  % (RED, pin.PINNED_FILE, args.dest, found["unreadable"], OFF))
            return 2
        print("pinned  %s (%s)" % (found["sha"][:12], found.get("ref")))
        print("  at    %s" % _stamp_or(found.get("at")))
        if not found.get("consistent"):
            # Only reachable if something edited the directory after the pin, which is the one
            # thing this module admits it cannot otherwise see. Loud, not reconciled.
            print("  %sVERSION (%s) and %s (%s) DISAGREE — this directory was modified after "
                  "it was pinned, so neither names what is actually here.%s"
                  % (RED, found.get("version"), pin.PINNED_FILE, found["sha"][:12], OFF))
            return 2
        return 0

    if not args.dest:
        die("self --pin: --dest is required. The only consumer of a pin today is a machine-wide "
            "central install, which is somewhere you name; there is no default that would be "
            "right for it.", code=64)
    d = pin.pin(args.pin, args.dest)
    print("pinned %s (%s) → %s" % (d["ref"], d["sha"][:12], d["dest"]))
    print("  from  %s — the checkout this code is running out of, never the project you are "
          "standing in" % d["source"])
    print("  stamped %s and %s, so 'what is central running' answers with a commit rather than "
          "with whoever last copied a working tree" % (pin.VERSION_FILE, pin.PINNED_FILE))
    if d.get("replaced"):
        print("  UPDATED IN PLACE from %s — every repo wired to this path with `install.sh "
              "--central` runs %s on its next call. showrunner keeps no list of those repos; "
              "`showrunner --version` inside one names the commit it runs."
              % (d["replaced"][:12], d["sha"][:12]))
    else:
        print("  FIRST PIN at this path. A repo already wired to it with `install.sh --central` "
              "runs this on its next call; to wire one: ./install.sh --central <repo>")
    return 0


def _stamp_install(args):
    """`self --stamp-install DIR`: what install.sh runs after copying this code into DIR.

    The SOURCE is where this code lives (`pin.code_root`), never the cwd — install.sh runs it
    as `$SRC/bin/showrunner`, so that is the tree that was copied.
    """
    declared = args.source_commit or os.environ.get("SHOWRUNNER_SOURCE_COMMIT") or None
    if declared and not pin._looks_like_sha(declared):
        die("self --stamp-install: --source-commit %r is not a commit hash (7-64 hex "
            "characters). A ref name would be recorded as if it were a commit." % declared,
            code=64)
    dest = os.path.abspath(os.path.expanduser(args.stamp_install))
    if not os.path.isdir(dest):
        die("self --stamp-install: %s is not a directory" % dest, code=64)
    if args.source_git:
        # `install.sh --ref`: the copy came from an export of `declared`, and the clone at
        # --source-git is asked to resolve it, so the commit is recorded as verified.
        if not declared:
            die("self --stamp-install: --source-git needs --source-commit, the commit that "
                "was exported", code=64)
        stamp = pin.ref_install_stamp(os.path.expanduser(args.source_git), declared)
        if stamp is None:
            die("self --stamp-install: %s does not resolve %s to a commit, so nothing verifies "
                "it" % (args.source_git, declared), code=64)
    else:
        stamp = pin.install_stamp(pin.code_root(), declared)
    pin.write_install_stamp(dest, stamp)
    if stamp is None:
        print("unknown — %s has no .git and no --source-commit was given, so NO commit names "
              "this copy (stamp removed)" % pin.code_root())
    elif stamp["kind"] == "declared":
        print("declared %s — recorded as named, NOT verified (no .git in %s)"
              % (stamp["sha"][:12], stamp["path"]))
    else:
        print("copied from %s (%s) · %s" % (stamp["sha"][:12],
              "DIRTY — the copy is not that commit, it is based on it" if stamp["dirty"]
              else "clean" if stamp["dirty"] is False else "dirtiness unknown",
              stamp.get("origin") or stamp["path"]))
        if stamp.get("declared_mismatch"):
            print("  %s--source-commit %s DISAGREES with the checkout's HEAD; git's answer is "
                  "the one recorded.%s" % (YEL, stamp["declared_mismatch"], OFF))
    return 0


def _stamp_or(ts):
    return stamp(ts) if ts else "?"


# THE SENTENCE THE SHIMS ALSO SAY, so the two entrypoints can be compared BY THEIR WORDS.
#
# Fixing #56 cost a detector. That divergence — the shim carrying the CLAUDE_PROJECT_DIR
# fallback while the CLI did not — was caught because the message text was the tell: the
# pre-fix sentence in the CLI output was visible evidence the fallback had not reached it,
# before any assertion existed to compare the two.
#
# Afterwards they differed by DEFAULT. The shim named both anchors it tried; the CLI wrapped
# everything as `it raised <Refused>`. Behaviour agreed, so nothing was broken — and a future
# divergence would have produced two different messages that looked exactly like today's two
# different messages. A behavioural assertion catches what it was written to compare; the text
# was what caught the case nobody had thought to compare yet.
NO_REPO_FAIL_OPEN = ("neither the working directory nor CLAUDE_PROJECT_DIR resolves to a git "
                     "repository, so this call was ALLOWED WITHOUT BEING CHECKED")


def _fail_open_groups(rows, at):
    """doctor's fail-open lines BY CAUSE (#111): one per (guard, cause), most frequent first, each
    with its count, when it last happened, and that row's evidence.

    Rows from before causes were recorded say only which guard failed; they are grouped as
    "cause not recorded" rather than guessed at, since the shim had three causes it did not
    distinguish.
    """
    groups = {}
    for r in rows:
        guard = r.get("guard") or (str(r.get("notice") or "").split(" guard failed open")[0]
                                   if " guard failed open" in str(r.get("notice") or "")
                                   else "unknown")
        cause = r.get("cause") or "cause not recorded"
        groups.setdefault((guard.lower(), cause), []).append(r)
    out = []
    for (guard, cause), rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        last = max(rs, key=lambda r: int(r.get("ts") or 0))
        age = at - int(last.get("ts") or 0)
        ago = ("%dm" % (age // 60)) if age < 7200 else ("%dh" % (age // 3600))
        evidence = []
        if last.get("candidate"):
            evidence.append("%s exited %s" % (last["candidate"], last.get("rc") or "?"))
        for key in ("stderr", "detail"):
            if last.get(key):
                evidence.append(repr(str(last[key])[:120]))
        if last.get("cwd") or last.get("project_dir"):
            evidence.append("cwd %s, CLAUDE_PROJECT_DIR %s" % (last.get("cwd") or "?",
                                                               last.get("project_dir") or "unset"))
        out.append("%-9s %-20s %5d, last %s ago%s" % (guard, cause, len(rs), ago,
                                                     (": " + "; ".join(evidence)) if evidence
                                                     else ""))
    return out


def _fail_open_cause(exc):
    """(cause, detail) for a guard that raised: the no-repo case, or the exception itself."""
    if "not inside a git repository" in str(exc):
        return "no-repo", ""
    return "raised", "%s: %s" % (type(exc).__name__, exc)


def _fail_open_text(which, exc, consequence):
    """One fail-open sentence for both CLI guards, matching the shims for the case that happens.

    ANY OTHER EXCEPTION KEEPS ITS TYPE AND MESSAGE. An unexpected failure is different
    information, and flattening it would trade one lost detector for another.
    """
    head = "⚠ THE %s GUARD DID NOT RUN — " % which
    if "not inside a git repository" in str(exc):
        return "%s%s. %s Check: `showrunner doctor`" % (head, NO_REPO_FAIL_OPEN, consequence)
    return ("%sit raised %s: %s. This tool call was ALLOWED WITHOUT BEING CHECKED. %s "
            "Repair it, do not work around it: `showrunner doctor`."
            % (head, type(exc).__name__, exc, consequence))


def _registered_hooks(write_guard=False):
    """(register function, description) for every hook `worktree register` wires.

    THE WRITE GUARD IS OPT-IN, NEVER BY DEFAULT. Every other hook here advises, or guards
    something that cannot lock a repo; this one REFUSES writes, and on a seat no role maps the
    fallback may write nothing. Wired by default it arrived through `install.sh` on a plain
    upgrade and made a consumer's whole repo read-only from a tracked settings file — measured by
    that consumer while the announcement said the opposite. A refusing guard has to arrive by a
    decision, so it takes a flag.
    """
    hooks = [(lease.register_guard, "worktree guard"),
             (lease.register_stop_trigger, "inert-Crawler stop trigger"),
             (lease.register_whoami, "seat announcement (SessionStart)"),
             (lease.register_dispatch_guard, "dispatch guard (PreToolUse on Bash)"),
             (lease.register_reach, "reach gate (PreToolUse; advice, never refuses)"),
             (lease.register_wake_gate, "wake gate (PreToolUse on Bash; advice, never refuses)"),
             (lease.register_waker, "GitHub waker (Stop, asyncRewake; inert until `waker` is "
                                    "configured)"),
             (lease.register_waker_session_start, "GitHub waker on SessionStart (asyncRewake; "
                                                  "watches a resumed session before its first "
                                                  "turn ends)"),
             (lease.register_crawler_waker, "Crawler waker (Stop, asyncRewake; wakes the idle "
                                            "orchestrator when a Crawler needs it)")]
    if write_guard:
        hooks.append((lease.register_write_guard,
                      "write guard (PreToolUse on the edit tools and Bash; refuses writes the "
                      "role may not make)"))
    return hooks


def cmd_worktree_register(args):
    """Put the guard's PreToolUse entry in .claude/settings.json. Idempotent.

    A VERB RATHER THAN A PARAGRAPH, and the reason is a bug this repo shipped and then found
    within the hour: `init` registered the guard, and `init` only runs when there is no config
    — so every ALREADY-INSTALLED consumer got the shim file on upgrade and no registration, and
    would have been handed a `doctor` error for a gap the installer created. That is exactly the
    "fires once per repo, leaving the population that has the hole" shape `install.sh` already
    carries a comment about for the ignore rules.

    So the installer calls this on EVERY run, and `doctor`'s remedy can name a command that
    exists instead of printing JSON to paste by hand.
    """
    cfg = _cfg(args)
    # --local WRITES THE UNTRACKED LAYER, for a repo that keeps showrunner out of its history.
    # `doctor` endorses that arrangement and its remedy used to name the tracked file, which
    # would have committed five showrunner hooks into a file shared with other developers.
    local = bool(getattr(args, "local", False))
    settings = rel(lease.settings_target(cfg.root, local), cfg.root)
    # EVERY HOOK SHOWRUNNER OWNS, from one verb. They are registered together because they are
    # installed together and a reader has no way to know how many there are — and one existing
    # but unregistered is precisely the state this verb was built to end.
    #
    # (This said "BOTH OF SHOWRUNNER'S HOOKS" over a list of four, which is the ungated count in
    # prose this repo keeps correcting. No number now: the list is the claim.)
    #
    # `reach` JOINED THE LIST AFTER A CONSUMER MEASURED ITS ABSENCE. It shipped wired by hand,
    # on the reasoning that advice should be opt-in — and a consumer then hand-rolled a worktree
    # wrapper, a dispatch script and a layer guard in one session, with zero references to it in
    # either settings layer, before piping a payload in by hand and getting the sentence they
    # had needed hours earlier. A verb whose job is to say "the tool already does this" is
    # useless to anyone who does not already know it exists.
    rc = 0
    for register_fn, what in _registered_hooks(getattr(args, "write_guard", False)):
        register = (lambda c, f=register_fn: f(c, local))
        changed, note = register(cfg)
        if changed:
            print(note)
        elif note:
            eprint(note)
            rc = 2
        else:
            print("the %s is already registered in %s" % (what, settings))
    return rc


HOOK_STDIN_WAIT = 3


def _hook_payload():
    """The PreToolUse JSON on stdin. Returns (payload, problem).

    Never raises and never blocks: `problem` carries what went wrong so the CALLER can decide,
    and the caller's only safe decision is to allow. A guard that dies reading its own input
    exits non-zero, and a non-zero PreToolUse blocks every write including the one that would
    repair it.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}, "no stdin (not running as a hook)"
        # AN OPEN PIPE THAT NEVER CLOSES BLOCKS `read()` FOREVER, and "never blocks" above was
        # false until this wait. `write-guard --command` inherited such a stdin from a release
        # tool's suite run and sat there for seven days, so the release never finished. A hook
        # is handed its payload at once; waiting a bounded time for it to become readable keeps
        # every real hook working and turns a silent hang into "no payload".
        import select
        try:
            ready, _, _ = select.select([sys.stdin], [], [], HOOK_STDIN_WAIT)
        except (OSError, ValueError, TypeError):
            ready = [sys.stdin]         # not selectable (e.g. a test's StringIO): just read it
        if not ready:
            return {}, "stdin was open but delivered nothing within %ss" % HOOK_STDIN_WAIT
        raw = sys.stdin.read()
    except (OSError, ValueError) as exc:
        return {}, "stdin could not be read (%s)" % exc
    if not (raw or "").strip():
        return {}, "empty stdin"
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return {}, "stdin was not JSON (%s)" % exc
    return (payload, None) if isinstance(payload, dict) else ({}, "stdin JSON was not an object")


def _allow_loudly(notice, guard=None, cause=None, detail=None):
    """Exit 0, and SAY the guard did not run — the posture, and never the silent half of it.

    Allowing without a word is indistinguishable from a guard that ran and was content, which
    is how a rail goes quiet exactly where it is blind. The structured form is used rather than
    a bare print because `additionalContext` is what actually reaches the agent on an allow —
    this is the shape `.game_loop/bin/guard-writes.sh` uses for the same purpose, in this repo,
    on every tool call, which makes it the mechanism with observed evidence behind it.
    """
    _record_fail_open(notice, guard=guard, cause=cause, detail=detail)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                             "additionalContext": notice}}))
    return 0


def _record_fail_open(notice, guard=None, cause=None, detail=None):
    """Append the fail-open to a durable ledger, so something downstream can ASK.

    THE NOTICE IS TECHNICALLY EMITTED AND RELIABLY UNREAD. It arrives as hook output beside a
    successful tool result, and an agent concentrating on something else skims it — the
    reporter said so about their own reading, and they were the person who had just filed the
    guard issue. Nothing downstream ever asked whether it was consumed, which makes the failure
    silent by construction and satisfies "fail loud" in letter only.

    A louder wording would treat a delivery problem as a copywriting problem. A COUNT is a
    different fact from a banner: N unchecked calls in a session is not something a reader can
    skim past in the same way, and `doctor` is read by somebody who has stopped to look rather
    than by somebody mid-task.

    Best-effort by construction: a ledger that cannot be written must never turn a fail-open
    into a hard failure, which would block the write that repairs the guard.
    """
    try:
        root = _fail_open_root()
        if not root:
            return
        # WHY, NOT ONLY WHICH (#111): the cause and its detail are what make doctor's "fix what
        # degraded" actionable after the fact, alongside where the call came from.
        row = {"ts": now(), "notice": notice[:300], "guard": guard or "unknown",
               "cause": cause or "unknown", "detail": (detail or "")[:200],
               "cwd": os.getcwd(), "project_dir": os.environ.get("CLAUDE_PROJECT_DIR", "")}
        with open(os.path.join(root, ".showrunner", "fail-open.jsonl"), "a") as fh:
            fh.write(json.dumps(row) + "\n")
    except Exception:                                            # noqa: BLE001
        pass


def _fail_open_root():
    """Find a `.showrunner` WITHOUT loading config, because config is why we are here.

    The first version keyed the ledger off `config.load().state_dir` — which is unavailable in
    precisely the case that makes a guard fail open. It would have recorded the fail-opens that
    least needed recording and dropped every one caused by an unreadable config: a ledger whose
    coverage is the complement of its purpose. Found by asking what `_cfg` raising means for
    the line that runs afterward, and confirmed by running it from a no-repo directory.

    The anchors are the shims' anchors, in the shims' order — two entrypoints for one guard is
    this repo's standing hazard, and a ledger they disagree about is the same defect wearing a
    different hat.
    """
    seen = set()
    for anchor in (os.environ.get("CLAUDE_PROJECT_DIR"), os.getcwd(),
                   os.path.dirname(os.path.dirname(os.path.dirname(
                       os.path.abspath(__file__))))):
        if not anchor or anchor in seen:
            continue
        seen.add(anchor)
        here = os.path.abspath(anchor)
        while True:
            if os.path.isdir(os.path.join(here, ".showrunner")):
                return here
            parent = os.path.dirname(here)
            if parent == here:
                break
            here = parent
    return None


def cmd_whoami(args):
    """SessionStart (compaction included): say what this session IS, and what it may not do (#36).

    THE OUTPUT IS THE ENTIRE MECHANISM. A SessionStart hook cannot block, so there is nothing
    else this can do — which means silence is the one unacceptable outcome. It prints on every
    path, including the ones where it could not work out the answer, because an announcer that
    cannot tell and says nothing is indistinguishable from a healthy one.

    ON BOTH SEAMS, and the second is the one that matters. A consumer had showrunner installed,
    wired, and a campaign with 38 leaves done, and its orchestrator still hand-rolled worktree
    isolation 42 times — because nothing fired at a session boundary, so every compaction
    refreshed the harness that owned those seams and eroded the tool that did not.
    """
    session = args.session or caller_session()
    try:
        cfg = _cfg(args, required=False)
        # ONE RESOLVER, TWO RENDERINGS. The porcelain is not a second answer computed a second
        # way — `roles.whoami` renders the same dict this prints, so a guard reading the JSON and
        # a human reading the prose cannot be told different things.
        if getattr(args, "porcelain", False):
            print(json.dumps(roles.resolution(cfg, session), indent=2, sort_keys=True))
            return 0
        if getattr(args, "note", False):
            return _whoami_note(cfg, session)
        lines = roles.whoami(cfg, session, source=getattr(args, "source", None))
    except Exception as exc:                                    # noqa: BLE001 — see docstring
        if getattr(args, "porcelain", False):
            # A PARSER MUST NOT READ A CRASH AS A PERMISSIVE ANSWER. The prose path prints and
            # exits 0 because a SessionStart hook cannot block; a guard consuming this has to be
            # able to fail closed, so this reports the failure in-band AND exits non-zero.
            print(json.dumps({"version": roles.PORCELAIN_VERSION, "enforced": False,
                              "role": None, "problems": ["%s: %s" % (type(exc).__name__, exc)]},
                             indent=2, sort_keys=True))
            return 1
        print("showrunner: COULD NOT SAY WHAT THIS SESSION IS — %s: %s. That is printed rather "
              "than swallowed: an announcer that fails quietly is indistinguishable from one "
              "that had nothing to say." % (type(exc).__name__, exc))
        # The index needs no config, so the failure above does not cost it.
        for line in roles.tools_index(roles.UNKNOWN):
            print(line)
        return 0
    for line in lines:
        print(line)
    return 0


def _whoami_note(cfg, session):
    """`whoami --note`: this seat's role note as written, and where it came from (#133).

    The pointer the compact greeting prints in place of a note with `note_on_compact: false`
    names this, so it has to print the same text the startup greeting does, and say so when
    there is none rather than print nothing.
    """
    r = roles.resolution(cfg, session)
    if r["problems"]:
        print("showrunner: no role note can be read — ROLE DEFINITIONS UNREADABLE: %s"
              % r["problems"][0])
        return 1
    if not r["notes"]:
        print("showrunner: role %s has no note in %s." % (r["role"] or "(none)", roles.USER_PATH))
        return 0
    print("showrunner: the note for role %s, from %s:" % (r["role"], roles.USER_PATH))
    for line in ([r["notes"]] if isinstance(r["notes"], str) else r["notes"]):
        print("  " + str(line))
    return 0


# ------------------------------------------------------- role seats (claim/release/roster)
# BOTH ACQUISITION MODES WERE UNREACHABLE FROM THE CLI. `assign` had no reader until a seat could
# resolve through `seat_roles`; `claim` had no writer at all — `roles.claim` existed as a library
# function nothing called, and the `claim` verb claims a LEAF. So on a stock install every
# session resolved to the fallback whatever its roles said, and the only way to seat anything was
# to import the library and call it from Python.
def cmd_role_claim(args):
    cfg = _cfg(args, lead=True)
    defs, problems = roles.spec(cfg)
    for msg in problems:
        eprint("note: %s" % msg)
    if not defs:
        die("no roles are defined, so there is no seat to claim. Define them at %s"
            % roles.USER_PATH, code=2)
    if args.role not in defs:
        die("no role named %r is defined (known: %s)" % (args.role, ", ".join(sorted(defs))),
            code=2)
    acquire = (defs[args.role] or {}).get("acquire")
    if acquire and acquire != "claim":
        # A ROLE THAT SAYS `assign` MUST NOT BE CLAIMABLE. Its whole meaning is that whoever
        # created the session decided; letting a session take it here would be self-nomination
        # into a seat the model says it cannot nominate itself for.
        die("role %r declares acquire=%r, so it cannot be claimed — it is assigned by whoever "
            "creates the session, through `seat_roles`" % (args.role, acquire), code=2)
    if not roles.applies_here(cfg, defs[args.role]):
        die("role %r is scoped by lead_for to %s, not to this repo/campaign — claiming it here "
            "would make it the lead of something the operator did not name. `%s role roster` "
            "lists the roles that apply here."
            % (args.role, ", ".join(defs[args.role].get("lead_for") or []), brief.sr_bin(cfg)),
            code=2)

    # A CRAWLER'S ROLE WAS DECIDED BY WHOEVER DISPATCHED IT. A recorded Crawler claiming here
    # would either take its PARENT's lead seat out from under the session that dispatched it,
    # or, in the campaign it leads, grant itself a role its parent never gave it. Its role in
    # the campaign it leads is the one it carries from the parent (see `roles._resolved`).
    lead_of = getattr(cfg, "lead_of", None)
    entry = roles.crawler_entry(lead_of["parent_cfg"] if lead_of else cfg)
    if entry:
        die("this session is a Crawler (leaf %s in %s), so its role is ASSIGNED and it may not "
            "claim one — not its parent's lead, and not a role in the campaign it leads%s. Its "
            "role there is the one it was dispatched with; `%s whoami` names it."
            % (entry.get("leaf"),
               ("campaign %s" % lead_of["parent"]) if lead_of and lead_of.get("parent")
               else ("campaign %s" % cfg.campaign) if (cfg.campaign and not lead_of)
               else "the repo-wide campaign",
               (" (%s)" % cfg.campaign) if lead_of else "", brief.sr_bin(cfg)), code=2)

    session = args.session or caller_session()
    ok, holder = roles.claim(cfg, args.role, session, pid=args.pid, who=args.who, seat=args.seat)
    if not ok and holder.get("refused") == "one-role":
        eprint("REFUSED: %s" % holder.get("why"))
        return 1
    if ok and holder.get("already_held"):
        if holder.get("relabeled"):
            print("RELABELED %s#%d: now held as %r (same session, same seat, same pid %s — no "
                  "release, so nobody could take it in between)"
                  % (args.role, args.seat, holder.get("who"), holder.get("pid")))
        else:
            print("ALREADY HELD %s#%d by this session as %r — nothing changed"
                  % (args.role, args.seat, holder.get("who")))
        return 0
    if not ok and holder.get("refused") == "unresolved-agent":
        eprint(_unresolved_agent_refusal(cfg, args, holder))
        return 1
    if not ok and holder.get("pid_basis") == "unresolved":
        print("showrunner: %s.\n  Nothing was claimed; that is said out loud rather than left to "
              "look like success." % holder.get("why"))
        return 1
    if not ok:
        eprint("BLOCKED: seat %s#%d is held by pid %s (%s)"
               % (args.role, args.seat, holder.get("pid"), holder.get("who")))
        return 1
    print("CLAIMED %s#%d (pid %s — liveness basis: %s)"
          % (args.role, args.seat, holder.get("pid"), holder.get("pid_basis") or "?"))
    if not is_resolved(holder.get("pid_basis")):
        # DEAD ON ARRIVAL IS THE WORST OUTCOME, so it is named at the moment of claiming rather
        # than discovered later as a fallback role. `lock acquire` prints the same warning for
        # the same reason; this path shared its mechanism and not its mitigation.
        eprint("NOTE: liveness rests on %r, not on a resolved session process. If that pid exits, "
               "this seat reads STALE and `whoami` will announce the fallback again — check with "
               "`%s role roster`." % (holder.get("pid_basis") or "?", brief.sr_bin(cfg)))
    elif (holder.get("pid_basis") == CODEX_APP_SERVER_BASIS
          and not same_session(os.environ.get("SRCODE_AGENT_SESSION"), session)):
        # A SHARED APP-SERVER OUTLIVES THE THREAD. The seat is still this session's alone (it is
        # keyed by session id), but its liveness is the app's: when this thread closes the seat
        # keeps reading HELD until the app exits. Under SRCode, which names the session it runs,
        # SRCode ends the thread with the process, so the note is not printed there.
        eprint("NOTE: pid %s is a Codex app-server, which hosts many threads. It proves only that "
               "the Codex app is running, not that this thread is open, so this seat stays HELD "
               "after the thread closes, until the app exits. Give it up when you are done: "
               "`%s role release %s%s`."
               % (holder.get("pid"), brief.sr_bin(cfg), args.role,
                  (" --seat %d" % args.seat) if args.seat else ""))
    return 0


def _unresolved_agent_refusal(cfg, args, holder):
    """The words for a `role claim` refused as dead on arrival: what happened, and the way out
    that works where the reader stands. Inside a PID namespace `--pid` is no way out: `ps` and
    the liveness check there see only the namespace."""
    sr = brief.sr_bin(cfg)
    head = ("REFUSED: %s. An agent harness names this session (%s), so this command runs in a "
            "shell that exits with it; a seat keyed to that shell would read STALE on your next "
            "command." % (holder.get("why"), ", ".join(
                v for v in HARNESS_SESSION_VARS if os.environ.get(v))))
    pid_way = ("Find the session's long-lived process and pass it: walk up from this shell with\n"
               "    ps -o pid=,ppid=,comm=,args= -p $PPID\n"
               "  repeating with each ppid until the row is your agent's own process (claude, "
               "codex, or the program that runs your session), then\n"
               "    %s role claim %s --pid <that pid>" % (sr, args.role))
    sandbox_way = ("this command cannot see the session's process, because it runs inside a "
                   "sandbox with its own PID namespace (Codex on Linux runs commands under bwrap "
                   "with --unshare-pid). A seat cannot be held or read from inside it: every "
                   "pid outside reads as gone. Run `%s role claim %s` outside the sandbox."
                   % (sr, args.role))
    if holder.get("ps_error"):
        text = ("%s\n  Nothing was claimed. `ps` could not run here (%s), and no session "
                "process was found above this command. A sandbox that refuses `ps` is the usual "
                "cause (Codex's macOS seatbelt sandbox does). Run `%s role claim %s` outside the "
                "sandbox." % (head, holder.get("ps_error"), sr, args.role))
        if os.environ.get("CODEX_SANDBOX") == "seatbelt":
            # Measured under Codex's seatbelt: a command's own parent is the codex process,
            # and the liveness check reads it as alive from inside the sandbox.
            text += ("\n  Or, from inside it, typed directly in the command (not in a nested "
                     "shell, whose parent would be that shell):\n    %s role claim %s --pid $PPID"
                     % (sr, args.role))
        return text
    ns = holder.get("pid_namespace")
    if ns:
        return "%s\n  Nothing was claimed. %s" % (head, sandbox_way[0].upper() + sandbox_way[1:])
    if ns is False:
        return "%s\n  Nothing was claimed. %s" % (head, pid_way)
    return ("%s\n  Nothing was claimed. Whether this command runs in its own PID namespace could "
            "not be read, so both cases:\n  - If it does not: %s\n  - If it does: %s"
            % (head, pid_way, sandbox_way))


def cmd_role_release(args):
    cfg = _cfg(args, lead=True)
    ok, before = roles.release(cfg, args.role, pid=args.pid, seat=args.seat, force=args.force)
    if not ok:
        eprint("nothing to release: seat %s#%d is not held" % (args.role, args.seat))
        return 1
    print("RELEASED %s#%d (was pid %s — %s)"
          % (args.role, args.seat, before.get("pid"), before.get("who")))
    return 0


def cmd_role_roster(args):
    """Every seat and the state of its holder — the read that made a dead claim diagnosable.

    A claim keyed to a process that had already exited reported success and then read STALE, and
    the only way to SEE that was to call `roles.roster` from Python. A state nothing surfaces is
    a state nobody debugs.
    """
    cfg = _cfg(args, lead=True)
    entries = roles.roster(cfg)
    session = getattr(args, "session", None) or caller_session()
    if getattr(args, "all", False):
        # THE APPLICABLE ROSTER AS DATA: every role that applies here, held or not. A separate
        # flag because `--json` alone is the claims list, a shape guards already parse.
        rows, hidden = roles.applicable(cfg, session)
        print(json.dumps({"campaign": cfg.campaign, "roles": rows, "hidden": hidden},
                         indent=2, sort_keys=True, default=str))
        return 0
    if args.json:
        print(json.dumps(entries, indent=2, sort_keys=True))
        return 0
    rows, hidden = roles.applicable(cfg, session)
    lead_of = getattr(cfg, "lead_of", None)
    if lead_of:
        print("you lead %s (your own leaf %s is in %s)"
              % (cfg.campaign, lead_of.get("leaf"),
                 lead_of.get("parent") or "the repo-wide campaign"))
        role, how = roles._resolved(cfg, session, roles.spec(cfg)[0])
        print("your role here: %s (%s)" % (role, how))
    for line in roles.render_applicable(cfg, rows, hidden):
        print(line)
    if not entries:
        print("no role seats have been claimed in this campaign.")
        return 0
    stale = [e["role"] for e in entries if e["state"] == locks.STALE]
    if stale:
        eprint("NOTE: %d seat(s) read STALE — the holder is proved dead, so `_resolved` skips "
               "them and those sessions announce the fallback: %s" % (len(stale), ", ".join(stale)))
    return 0


def cmd_waker(args):
    """Stop hook (asyncRewake): wake the idle session when configured GitHub activity arrives.

    `--probe` answers 0 and does nothing: the shim asks it first, because a pinned copy older
    than this verb exits 2 on the unknown verb — and 2 from an asyncRewake hook
    IS a wake, carrying argparse's usage text. Every failure inside is quiet (exit 0): a waker
    must never be the thing that breaks a turn.
    """
    if args.probe:
        return 0
    if args.session_start:
        return _waker_session_start(args)
    if args.show:
        return _waker_show(args)
    if args.json:
        eprint("waker: --json goes with --show")
        return 1
    from . import waker
    try:
        cfg = _cfg(args, required=False)
        code, text = waker.run(cfg, once=args.once,
                               transcript=None if args.once else _hook_transcript())
    except Exception as exc:                                    # noqa: BLE001
        if args.once:
            eprint("waker: %s" % exc)
            return 1
        return 0
    if code == 2:
        eprint(text)
        return 2
    if text and (args.once or code == 1):
        (eprint if code else print)(text)
    return code


def _shown_config_path(cfg, path):
    """A config file as doctor names it: the user file absolute, a repo file repo-relative."""
    return path if path == cfg.user_path else rel(path, cfg.root)


def _waker_watch(cfg):
    """`waker.watch` with each value's layer read from the config files themselves."""
    from . import waker
    layers = _config_layers(cfg)
    return waker.watch(cfg, lambda key: _config_source(cfg, key, layers))


def _waker_show(args):
    """`waker --show`: the effective watch, read-only. Never looks at GitHub, never rings."""
    from . import waker
    cfg = _cfg(args, required=False)
    wt = _waker_watch(cfg)
    if args.json:
        print(json.dumps(wt, indent=2, ensure_ascii=False))
        return 0
    for line in waker.watch_lines(wt, lambda p: _shown_config_path(cfg, p)):
        print(line)
    return 0


_HOOK_PAYLOAD = {}


def _hook_transcript(wait=0.5):
    """The session's transcript path, which the host hands a hook as JSON on stdin, or None.

    Cover reads it to tell a ring a turn followed from a dropped one before that turn ends (see
    `cover`). Bounded by `wait`, and None on any failure: a terminal, an empty or open pipe, or
    stdin that is not JSON all mean the heartbeat is the only guard, never a waker that hangs.
    The payload's `session_id` is kept in `_HOOK_PAYLOAD` for the Crawler waker."""
    import select
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        fd, buf, until = sys.stdin.fileno(), b"", time.time() + wait
        while True:
            left = until - time.time()
            if left <= 0 or not select.select([fd], [], [], left)[0]:
                break
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buf += chunk
        payload = json.loads(buf.decode("utf-8", "replace") or "{}")
        if isinstance(payload.get("session_id"), str):
            _HOOK_PAYLOAD["session_id"] = payload["session_id"]
        path = payload.get("transcript_path")
        return path if isinstance(path, str) and path else None
    except Exception:                                           # noqa: BLE001
        return None


def _waker_session_start(args):
    """SessionStart: report wakes that never became a turn, then one catch-up look. Exits 0 on
    every path — `whoami.sh` appends this to the seat announcement, which must never break."""
    from . import lostring
    try:
        cfg = _cfg(args, required=False)
        # The session's transcript, which `whoami.sh` reads off SessionStart's stdin: an env
        # var and not a flag, so a pinned binary older than it ignores it instead of exiting 2.
        lines = lostring.session_start(
            cfg, transcript=os.environ.get("SHOWRUNNER_TRANSCRIPT") or None)
    except Exception as exc:                                    # noqa: BLE001
        lines = ["showrunner: the lost-wake check FAILED (%s: %s), so a GitHub or Crawler wake "
                 "that rang while no turn followed would not be reported here."
                 % (type(exc).__name__, exc)]
    for line in lines:
        print(line)
    return 0


def cmd_crawler_waker(args):
    """Stop hook (asyncRewake): wake the idle orchestrator when one of its Crawlers needs it.

    `--probe` answers 0 and does nothing, for the same reason `waker --probe` does: a pinned copy
    older than this verb exits 2 on it, and 2 from an asyncRewake hook IS a wake carrying usage
    text. Every failure inside the loop is quiet (exit 0): a waker must never break a turn.
    """
    if args.probe:
        return 0
    from . import crawlerwaker
    try:
        cfg = _cfg(args, required=False)
        transcript = None if args.once else _hook_transcript()
        # WHOSE campaigns: the payload's session id, else the session's environment. It selects
        # the campaigns this session dispatched into beyond its own checkout.
        code, text = crawlerwaker.run(cfg, once=args.once, transcript=transcript,
                                      session=_HOOK_PAYLOAD.get("session_id") or caller_session())
    except Exception as exc:                                    # noqa: BLE001
        if args.once:
            eprint("crawler-waker: %s" % exc)
            return 1
        return 0
    if code == 2:
        eprint(text)
        return 2
    if text and args.once:
        print(text)
    return code


def cmd_write_guard(args):
    """PreToolUse: refuse a write the session's ROLE may not make — edit tools and Bash (#95).

    EXIT 3 REFUSES, NOT 2, and the shim translates. Claude Code blocks on 2, and argparse also
    exits 2 on an unknown verb — so a pinned copy of showrunner older than this verb would read
    as a refusal of every tool call. A distinct code keeps "refused" and "could not answer"
    apart; the shim maps 3 to 2 and treats anything else as a binary that cannot answer.

    Every failure path allows, loudly, for the reason `worktree guard` gives: this runs before
    every edit and Bash call, and a bug that refused would lock the repo against its own repair.
    """
    from . import writeguard
    payload, problem = ({}, None) if (args.command is not None or args.path) else _hook_payload()
    if problem and not (args.command or args.path):
        return _allow_loudly(
            "⚠ THE WRITE GUARD DID NOT RUN — it could not read its PreToolUse payload (%s), so "
            "this call was ALLOWED WITHOUT BEING CHECKED against this session's role." % problem,
            guard="write", cause="bad-payload", detail=problem)
    try:
        # FROM THE SESSION'S OWN DIRECTORY (#104). The shim `cd`s to the repo root before calling
        # this, so config loaded from the process directory made every session the main
        # checkout's seat — a Crawler resolved as `orchestrator` and got the fallback's policy.
        _where = payload.get("cwd")
        cfg = (config.load(start=_where, required=True, fallback=package_root())
               if _where and os.path.isdir(_where) else _cfg(args, guard=True))
        session = (args.session or payload.get("session_id")
                   or os.environ.get("SHOWRUNNER_SESSION") or "")
        tool = args.tool or payload.get("tool_name") or ""
        tool_input = payload.get("tool_input") or {}
        if args.command is not None:
            tool, tool_input = "Bash", {"command": args.command}
        if args.path:
            tool, tool_input = (args.tool or "Write"), {"file_path": args.path}
        allowed, message = writeguard.verdict(cfg, session, tool, tool_input,
                                              cwd=payload.get("cwd") or os.getcwd())
    except Exception as exc:                                    # noqa: BLE001 — see docstring
        return _allow_loudly(_fail_open_text(
            "WRITE", exc, "This session's role is NOT being enforced on writes right now."),
            "write", *_fail_open_cause(exc))
    if allowed:
        return _allow_loudly(message, guard="write", cause="degraded") if message else 0
    try:
        events.emit(cfg, "write.denied", {"session": session, "tool": tool})
    except Exception:                                           # noqa: BLE001
        eprint("showrunner: (the denial below could not be journalled)")
    eprint(message)
    return 3


def cmd_wake_gate(args):
    """PreToolUse on Bash: say, AT THE MOMENT long work starts, that nothing can wake you to a goal.

    A DELIVERY DEFECT, NOT A DOCUMENTATION ONE. The SessionStart banner has always printed
    `MANDATE: none (Stop gate inert)` and `game_loop doorbell` has always explained the remedy in
    full. Agents still started unattended runs unarmed, and a human bound the mandate for them by
    hand every time -- "I have to tell them manually, none of them know". The human was not better
    informed than the banner; they spoke at a different MOMENT. Session-start text is read once,
    before the agent knows whether the work ahead is long.

    So this says one thing, once, when it applies, and otherwise says nothing at all. It never
    denies: every path exits 0. The failure it guards against is an unattended run that has to be
    re-derived after a wake, and blocking a Bash call is a wildly disproportionate response to
    that -- and would, as with every other PreToolUse rule here, risk locking the repo against
    its own repair.
    """
    payload, problem = ({}, None) if args.command is not None else _hook_payload()
    if problem:
        # SILENT ON A BROKEN PAYLOAD, which is the opposite of `dispatch guard`'s loud allow, and
        # the difference is what the guard PROTECTS. That one is the only thing standing between a
        # session and an unguarded dispatch, so an unchecked call must announce itself. This one
        # is advice about a wake path; announcing that it could not read its input would put a
        # paragraph in front of every Bash call the moment stdin changed shape, which is how the
        # notice that matters stops being read.
        return 0
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = args.command if args.command is not None else (tool_input.get("command") or "")
    # THE FLAG HAD NO READER, and this is the shape this repo keeps finding: `--background` was
    # declared on the parser and the value was taken only from the payload, so the flag existed,
    # parsed, and decided nothing. Caught by exercising it rather than by reading the code.
    background = bool(tool_input.get("run_in_background")) or bool(
        getattr(args, "background", False))

    is_long, why = wake.long_work(command, background=background)
    if not is_long:
        return 0
    try:
        cfg = _cfg(args, guard=True)
        root = cfg.root
    except Exception:                                           # noqa: BLE001
        return 0                    # no repo resolved; nothing to advise about
    session = (args.session or payload.get("session_id")
               or os.environ.get("SHOWRUNNER_SESSION") or caller_session() or "")
    if wake.already_told(root, session):
        return 0

    state, detail = wake.armed(root)
    lines = wake.notice_lines(state, detail, why)
    if not lines:
        return 0
    wake.record_told(root, session)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "additionalContext": "\n".join(lines)}}))
    return 0


def cmd_dispatch_guard(args):
    """PreToolUse on Bash: refuse a raw `claude -p` from a session whose role may not create (#37).

    ON BASH, WHICH IS THE MECHANISM ACTUALLY USED. A consumer's prototype registered this on
    `Agent` and guarded the in-process subagent tool while every real dispatch went out through
    Bash — 42 consecutive times, reporting nothing. A guard matched on the wrong tool is
    indistinguishable from a world with nothing to guard, which is why the matcher is part of
    the fix and not a detail of it.

    Same fail-open posture as `worktree guard`, for the same reason: this runs before every Bash
    call in the repo, so a bug here that exited non-zero would lock the repo against its own
    repair. Every unknown allows AND SAYS the call went unchecked.
    """
    # THE PAYLOAD IS ONLY READ WHEN THERE IS ONE TO READ. `_hook_payload` blocks on stdin, so
    # calling it unconditionally made `--command` — the flag that exists to test the rule
    # WITHOUT constructing a hook event — hang forever waiting for a payload nobody was going to
    # send. Found by running it.
    payload, problem = ({}, None) if args.command is not None else _hook_payload()
    if problem:
        return _allow_loudly(
            "⚠ THE DISPATCH GUARD DID NOT RUN — it could not read its PreToolUse payload (%s), "
            "so this tool call was ALLOWED WITHOUT BEING CHECKED. A raw `claude -p` would skip "
            "the worktree, the lease, the claim and the room." % problem,
            guard="dispatch", cause="bad-payload", detail=problem)
    try:
        cfg = _cfg(args, guard=True)
        session = (args.session or payload.get("session_id")
                   or os.environ.get("SHOWRUNNER_SESSION") or "")
        tool = payload.get("tool_name") or ""
        tool_input = payload.get("tool_input") or {}
        if args.command is not None:
            tool, tool_input = "Bash", {"command": args.command}
        allow, message, detail = dispatch.dispatch_guard(cfg, session, tool=tool,
                                                         tool_input=tool_input)
    except Exception as exc:                                    # noqa: BLE001 — see docstring
        return _allow_loudly(_fail_open_text(
            "DISPATCH", exc,
            "A raw `claude -p` would skip the worktree, the lease, the claim and the room."),
            "dispatch", *_fail_open_cause(exc))

    if allow:
        if message:
            return _allow_loudly(message, guard="dispatch", cause="degraded",
                                 detail=detail.get("why"))
        print(message or "allow: %s" % (detail.get("why") or "not a dispatch"))
        return 0
    eprint(message)
    return 2


def _human(n):
    """Bytes, or '?' — never 0 for a size that could not be measured."""
    if n is None:
        return "?"
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return "%.0f%s" % (n, unit)
        n /= 1024.0
    return "%.0fG" % n


def _report_reclaim(take, held, applied, failed=()):
    """What was (or would be) reclaimed, and everything held back WITH ITS REASON."""
    total = sum(r["bytes"] or 0 for r in take)
    unknown_size = any(r["bytes"] is None for r in take)
    for r in held:
        eprint("  %sHELD%s %-22s %s" % (YEL, OFF, r["crawler"] or "?", r["why"]))
    for r in take:
        # THE EVIDENCE IS PRINTED, not only computed: a tree reclaimed on a PR GitHub reported is a
        # different claim from one merged by ancestry, and the operator reads this line, not the row.
        print("  %s %-22s %s (%s)%s" % ("removed" if applied else "would remove",
                                        r["crawler"] or "?", r["worktree"], _human(r["bytes"]),
                                        " — %s" % r["why"] if r.get("why") else ""))
    if take:
        print("  %s %d tree(s), %s%s" % ("reclaimed" if applied else "would reclaim",
                                         len(take), _human(total),
                                         " (at least — one tree could not be measured)"
                                         if unknown_size else ""))
    elif failed:
        print("  reclaimed nothing: %d tree(s) could not be removed and are still on disk"
              % len(failed))
    elif not held:
        print("  no worktrees to reclaim, and none held back — nothing was found to look at")


def _remove_reclaimed(cfg, take):
    """Remove each tree in `take`; returns (removed, failed). Only what is GONE is removed (#113)."""
    removed, failed = [], []
    for r in take:
        try:
            gone, why = campaign.remove_reclaimed(cfg, r)
        except SystemExit:
            raise
        except Exception as exc:                                # noqa: BLE001
            gone, why = False, "%s: %s" % (type(exc).__name__, exc)
        if gone:
            removed.append(r)
        else:
            failed.append(r)
            eprint("  %sFAILED%s %-22s %s — the tree is still at %s"
                   % (RED, OFF, r["crawler"] or "?", why, r["worktree"]))
    return removed, failed


def cmd_gc(args):
    """Remove worktrees whose branch is merged and whose tree is clean (#75).

    DRY RUN BY DEFAULT, like `reap`, because this deletes directories. `--apply` performs it.

    The branch and every commit on it survive: that is what makes a merged, clean tree
    redundant rather than valuable, and `spawn` can recreate it. A tree that is dirty, or whose
    state could not be read, or whose branch is not merged, is REPORTED and kept — the same
    discrimination `reap` already makes, applied to the trees of leaves that succeeded.
    """
    cfg = _cfg(args)
    if getattr(args, "idle", None):
        return _gc_idle(cfg, args)
    base, how, caveat = campaign.gc_base(cfg, args.base)
    take, held = campaign.reclaimable(cfg, _graph(cfg), base=base, caveat=caveat,
                                      online=bool(getattr(args, "online", False)))
    print("%sWorktree reclaim%s%s" % (BOLD, OFF, "" if args.apply else " (dry run — use --apply)"))
    # SAY WHICH BASE, EVERY RUN (#116): a HELD list judged against the wrong ref reads exactly like
    # unintegrated work, and the operator cannot tell the two apart from the rows.
    print("  base: %s — %s" % (base, how))
    lag = campaign.base_lag(cfg, base)
    if lag:
        eprint("  %snote%s %s" % (YEL, OFF, lag))
    if args.apply:
        removed, failed = _remove_reclaimed(cfg, take)
        _report_reclaim(removed, held, True, failed)
        # NON-ZERO, because a script that reclaims disk and reads the exit code would otherwise
        # be told the space is free.
        return 1 if failed else 0
    _report_reclaim(take, held, False)
    return 0


def _gc_idle(cfg, args):
    """`gc --idle <duration>`: every registered worktree that nobody has used lately (#105).

    Archive first, then remove — the branch is never touched — so the idle bar can be aggressive.
    Dry run by default, like every verb here that deletes.
    """
    from . import idle
    seconds = idle.parse_duration(args.idle)
    if not seconds:
        die("--idle wants a duration like 90m, 24h, 2d or 1w — got %r" % args.idle, code=64)
    found, kept, unregistered = idle.classify(cfg, _graph(cfg), seconds, keep=args.keep or [])
    if found is None:
        die("git could not list this repo's worktrees, so nothing was classified", code=2)
    print("%sIdle worktrees (no use for %s)%s%s"
          % (BOLD, args.idle, OFF, "" if args.apply else " — dry run, use --apply"))
    failed = 0
    for row in found:
        if not args.apply:
            print("  would archive + remove  %s  (%s)" % (rel(row["path"], cfg.root), row["why"]))
            continue
        record, why = idle.reclaim(cfg, row)
        if record is None:
            failed += 1
            eprint("  %sKEPT%s %s — %s" % (RED, OFF, rel(row["path"], cfg.root), why))
        else:
            print("  archived + removed  %s -> %s%s"
                  % (rel(row["path"], cfg.root), rel(record["archive"], cfg.root),
                     " (HEAD pinned at %s)" % record["pinned"] if record["pinned"] else ""))
            if record.get("lift_failed"):
                eprint("    %sWARN%s its llm_chat room restriction was not lifted (%s); a tree "
                       "made at that path again inherits it" % (YEL, OFF, record["lift_failed"]))
    for row in kept:
        print("  %skept%s  %s — %s" % (DIM, OFF, rel(row["path"], cfg.root), row["why"]))
    for path in unregistered:
        print("  %sunregistered%s  %s — a directory under the worktree root that git does not "
              "know as a worktree; showrunner never removes it" % (YEL, OFF, rel(path, cfg.root)))
    print("%d idle, %d kept, %d unregistered%s"
          % (len(found), len(kept), len(unregistered),
             ". Restore one: `SHOWRUNNER_HAND_WORKTREE=1 git worktree add <path> <branch>` (the "
             "worktree guard refuses a hand-made tree in the root without it), then `git apply` "
             "its .patch and untar its .untracked.tgz from the archive" if found else ""))
    return 2 if failed else 0


def cmd_reach(args):
    """PreToolUse: name the mechanism for what this call reached for. NEVER refuses.

    Always exits 0. This fires on Write, Edit and Bash — the same breadth as the write guard —
    so a bug here that exited non-zero would lock the repo against its own repair (INV5), and
    unlike the lease guard it protects nothing by blocking. Its entire product is context.

    SILENT WHEN NOTHING MATCHES, and that is the one place silence is right: this speaks only
    when it has a specific verb for a specific intent. A notice on every call is an alarm that
    is always on, which is the failure #71 was about — and the reader would learn to skim
    exactly the channel this depends on.
    """
    payload, problem = reach.hook_payload(sys.stdin)
    if problem:
        # NOT a fail-open notice. A guard that could not check has to say so because something
        # went unprotected; this one protects nothing, so an unreadable payload costs advice and
        # announcing it would spend the reader's attention to report that nothing happened.
        return 0
    tool = payload.get("tool_name") or ""
    tool_input = payload.get("tool_input") or {}
    try:
        cfg = _cfg(args, required=False, guard=True)
        root, sr = cfg.root, brief.sr_bin(cfg)
    except Exception:                                           # noqa: BLE001
        root, sr = None, None
    hits = reach.advise(tool, tool_input, root, call=payload)
    text = reach.render(hits, sr)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "additionalContext": text}}))
    return 0


def cmd_worktree_guard(args):
    """PreToolUse: refuse a write into a tree another LIVE session holds. Exit 2 denies.

    THE TEETH. `worktree enter` detects a hijack and prints; this is the half that refuses,
    and it is deliberately the last thing built — WL-03 produced two real `lease.hijack`
    events in the journal first, because no gate is built without a logged, observed failure.

    **Exit 2 rather than the structured `permissionDecision: "deny"` form.** Both are valid
    hook contracts; this one keeps ONE convention inside showrunner, beside `lock guard` which
    already exits 2, rather than having two of our own guards answer the same event in two
    shapes. The structured form is still used for the fail-open notice, where it is the only
    thing that reaches the agent.

    **Every failure path here allows.** Unreadable payload, missing config, an exception from
    anywhere below — all exit 0 with a notice. This verb runs before every Write, Edit and
    Bash in the repo, so a bug in it that exited non-zero would lock the repo against its own
    repair (INV5). `doctor` carries the loudness that this cannot.
    """
    payload, problem = _hook_payload()
    if problem and not (args.session or args.path or args.command):
        return _allow_loudly(
            "⚠ THE WORKTREE GUARD DID NOT RUN — it could not read its PreToolUse payload (%s), "
            "so this tool call was ALLOWED WITHOUT BEING CHECKED. A worktree held by another "
            "live session is NOT protected right now. Check `showrunner doctor`." % problem,
            guard="worktree", cause="bad-payload", detail=problem)

    try:
        cfg = _cfg(args, guard=True)
        session = (args.session or payload.get("session_id")
                   or os.environ.get("SHOWRUNNER_SESSION") or "")
        tool = args.tool or payload.get("tool_name") or ""
        tool_input = payload.get("tool_input") or {}
        if args.command is not None:
            tool, tool_input = "Bash", {"command": args.command}
        if args.path:
            tool_input = dict(tool_input, file_path=args.path)
        cwd = payload.get("cwd") or os.getcwd()
        allow, message, detail = lease.guard(cfg, session, tool=tool, tool_input=tool_input,
                                             cwd=cwd)
    except Exception as exc:                                    # noqa: BLE001 — see docstring
        return _allow_loudly(_fail_open_text(
            "WORKTREE", exc,
            "A worktree held by another live session is NOT protected right now."),
            "worktree", *_fail_open_cause(exc))

    if allow:
        if detail.get("degraded"):
            return _allow_loudly(message, guard="worktree", cause="degraded",
                                 detail=str(detail.get("degraded")))
        if detail.get("notice"):
            # The guard ran and has something to tell the agent — an unchecked `git worktree
            # add`, a foreign tree the command names. Not a fail-open, so it is not ledgered,
            # but it is said where the agent reads.
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                     "additionalContext": detail["notice"]}}))
            return 0
        # LOG-ONLY: "allow: <trees> held by nobody else" tells the agent nothing it can act on,
        # so it stays plain stdout, which is the transcript and not the model's context.
        print(message)
        return 0

    # LOGGED. The refusal is the event a later reader needs — that the gate fired at all, and
    # against whom. A denial visible only in one session's scrollback is not an observation.
    try:
        events.emit(cfg, "lease.denied", {
            "tree": detail.get("tree"), "intruder_session": session, "tool": tool,
            "holder_session": (detail.get("holder") or {}).get("session"),
            "holder_pid": (detail.get("holder") or {}).get("pid"),
            "holder": (detail.get("holder") or {}).get("who"),
            "hand_worktree": detail.get("hand_worktree")})
    except Exception:                                           # noqa: BLE001
        # A journal that will not accept a line must not turn a correct refusal into a crash,
        # and must not turn it into an allow either. The denial stands; the record is what is
        # lost, and the message below is still on the channel the agent reads.
        eprint("showrunner: (the denial below could not be journalled)")
    eprint(message)
    return 2


def cmd_lease_status(args):
    """What holds each worktree. Read-only, and it prints the BASIS of every liveness claim.

    A lease's pid is discovered by walking a hook's ancestry rather than handed over (WL-01),
    and that walk can land on a weaker fact. Printing the state without the basis would show
    HELD in the same shape whether the process was identified or merely guessed at, which is
    the reader forming a belief the data does not support.
    """
    cfg = _cfg(args)
    rows = lease.status(cfg, args.tree)
    if not rows:
        print("no worktree leases (nothing has entered a managed worktree, or none exist)")
        return 0
    for r in rows:
        h = r["holder"] or {}
        if r["state"] == locks.FREE:
            print("%-28s FREE" % r["tree"])
            continue
        basis = r.get("pid_basis") or "?"
        print("%-28s %s by pid %s (%s) session %s since %s"
              % (r["tree"], r["state"], h.get("pid"), h.get("who") or "?",
                 (h.get("session") or "?")[:8], h.get("ts")))
        print("%-28s   liveness basis: %s%s"
              % ("", basis,
                 "  ← the session process was NOT identified; this pid is its parent, so a "
                 "dead session may still read as HELD" if basis == "ppid-fallback" else ""))
        if r.get("caveat"):
            print(r["caveat"].rstrip("\n"))
        if not r["exists"]:
            print("%-28s   NOTE: %s no longer exists on disk, but the lease does — a lease "
                  "outliving its tree is stale state, not a holder" % ("", r["path"]))
    return 0


def cmd_lock_acquire(args):
    cfg = _cfg(args)
    pool = locks.LockSet(cfg).pool(args.resource)
    lock = pool.acquire(os.getpid(), args.holder, session=_lock_session(args), wait=args.wait,
                        announce=eprint)
    if not lock:
        events.emit(cfg, "lock.refused", dict({"resource": args.resource, "who": args.holder,
                                               "path": "acquire"}, **_refused_fields(pool)))
        eprint("BLOCKED: %s" % pool.blocked())
        return 2
    events.emit(cfg, "lock.acquired", {"resource": args.resource, "who": args.holder,
                                       "lock_pid": os.getpid(), "path": "acquire"})
    print("ACQUIRED %s (pid %s — %s)" % (lock.name, os.getpid(), args.holder))
    eprint("NOTE: the holder recorded is THIS shell, which exits immediately. `lock run` is the "
           "authoritative path — there the holder is the consumer process itself.")
    return 0


def cmd_lock_release(args):
    cfg = _cfg(args)
    # `existing`, not `lock`: this is the remedy the UNREADABLE refusal prints, and the locks a
    # human most needs to clear — `worktree:<tree>` leases — are not configured resources.
    lock = locks.LockSet(cfg).existing(args.resource, pid=args.pid or os.getpid())
    if lock.release(pid=args.pid or os.getpid(), force=args.force):
        events.emit(cfg, "lock.released", {"resource": args.resource, "forced": bool(args.force),
                                           "path": "release"})
        print("released %s" % args.resource)
        return 0
    print("%s was not held" % args.resource)
    return 0


def _lock_session(args):
    """The session a lock is taken or checked as: `--session`, else a launched Crawler's marker.

    The writers and the reader default from the SAME variable, or a Crawler's own lock carries
    `""` and `lock guard` blocks the holder from the work it took the lock for.
    """
    return args.session or os.environ.get("SHOWRUNNER_CRAWLER")


def cmd_lock_guard(args):
    cfg = _cfg(args)
    command = " ".join(args.command)
    allow, msg = locks.LockSet(cfg).guard(command, session=_lock_session(args))
    if allow:
        print(msg)
        return 0
    eprint(msg)
    return 2


def _refused_fields(pool):
    """The `lock.refused` fields naming who holds the pool: EVERY holder, plus the first.

    `held_by`/`held_pid` stay (the first holder) for readers written against one holder;
    `holders` lists each one and `capacity` says how many slots there were.
    """
    hs = pool.holders()
    first = hs[0] if hs else {}
    return {"held_by": first.get("who"), "held_pid": first.get("pid"),
            "holders": [{"who": h.get("who"), "pid": h.get("pid"), "repo": h.get("repo")}
                        for h in hs],
            "capacity": pool.capacity}


def _waited_field(wait):
    """`--wait` with no value is no deadline, which JSON cannot spell as a number."""
    return None if wait == float("inf") else wait


def cmd_lock_run(args):
    cfg = _cfg(args)
    pool = locks.LockSet(cfg).pool(args.resource)
    cmd = args.command
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        die("nothing to run — usage: `showrunner lock run <resource> --holder <who> -- <cmd...>`",
            code=64)
    # THE WAIT IS SAID, on stderr: one line when it starts, one when the holders change, one on
    # acquiring. A verify step sitting silent behind another repo's suite reads as a hang.
    lock = pool.acquire(os.getpid(), args.holder, session=_lock_session(args), wait=args.wait,
                        announce=eprint)
    if not lock:
        events.emit(cfg, "lock.refused", dict({"resource": args.resource, "who": args.holder,
                                               "path": "run", "waited": _waited_field(args.wait)},
                                              **_refused_fields(pool)))
        eprint("BLOCKED: %s.%s" % (pool.blocked(),
                                   " One consumer at a time." if pool.capacity == 1
                                   and not pool.capacity_from else ""))
        return 2
    events.emit(cfg, "lock.acquired", {"resource": args.resource, "who": args.holder,
                                       "lock_pid": os.getpid(), "path": "run",
                                       "slot": lock.name})
    rc = None
    try:
        import subprocess
        # THE CALLER'S DIRECTORY, NOT THE MAIN CHECKOUT (#100). This ran every command at
        # `cfg.root`, so `lock run ... -- ./cli/tool` from a Crawler's worktree ran the MAIN
        # checkout's tool against main's code, wrote build output into the tree other sessions
        # were using, and said nothing. The lock is about the RESOURCE; where the command runs
        # is the caller's business, exactly as for every other wrapper.
        rc = subprocess.call(cmd, cwd=os.getcwd())
        return rc
    finally:
        # A RELEASE THAT FAILED IS SAID AND NOT RAISED: raising here would replace the command's
        # own exit code with the lock's, and no `lock.released` is emitted for a lock still held.
        try:
            lock.release(pid=os.getpid(), force=True)
        except locks.Unwritable as exc:
            eprint("showrunner: %s" % exc)
        else:
            # In the FINALLY, so a consumer killed mid-command still reports the release that
            # actually happened. A view that shows a resource held by a process that died is the
            # stale-lock confusion this whole module exists to prevent, one layer out.
            events.emit(cfg, "lock.released", {"resource": args.resource, "who": args.holder,
                                               "path": "run", "exit": rc})


# ------------------------------------------------------------- route/plan
def cmd_route(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    leaves = [g.show(i) for i in args.id] if args.id else g.ready()
    decisions = [lanes.route(cfg, leaf) for leaf in leaves]
    path = lanes.log(cfg, decisions)
    for d in decisions:
        colour = "" if d["matched"] else YEL
        print("%s%s%s" % (colour, d.line(), OFF))
    print("%slogged to %s%s" % (DIM, rel(path, cfg.root), OFF))
    unmatched = [d for d in decisions if not d["matched"]]
    if unmatched:
        print("%s%d leaf/leaves matched no lane rule and defaulted. That is a missing rule, not a "
              "neutral outcome.%s" % (YEL, len(unmatched), OFF))
    return 0


def cmd_plan(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg, readonly=True)
    ready = g.ready()
    if not ready:
        print("no ready work — `showrunner ready` is dry")
        return 0
    decisions = {leaf["id"]: lanes.route(cfg, leaf) for leaf in ready}
    headless = [l for l in ready if decisions[l["id"]]["lane"] == lanes.HEADLESS]
    serialized = [l for l in ready if decisions[l["id"]]["lane"] != lanes.HEADLESS]

    # Boilerplate paths are counted over every brief in the graph, not only the ready ones: a
    # house line is in all of them, and a file two leaves really share is not (#119).
    population = [l for l in g.list() if not l.is_epic]
    waves, estimates, notes = collide.plan_waves(cfg, headless, population=population)
    print("%sheadless lane%s — %d ready leaf/leaves in %d wave(s)" % (BOLD, OFF, len(headless), len(waves)))
    for i, wave in enumerate(waves, 1):
        print("  wave %d: %s" % (i, ", ".join(wave)))
        for leaf_id in wave:
            est = estimates[leaf_id]
            print("    %s%-16s %s%s" % (DIM, leaf_id, est["basis"], OFF))
    for note in notes:
        print("  %s%s%s" % (YEL, note, OFF))

    if serialized:
        print("%sserialized lane%s — %d leaf/leaves, one at a time:" % (BOLD, OFF, len(serialized)))
        for leaf in serialized:
            d = decisions[leaf["id"]]
            print("  %-16s resource=%-10s %s" % (leaf["id"], d.get("resource") or "?", d["why"]))

    # WHAT IS ALREADY RUNNING (#71). The waves above are computed from `ready`, which is
    # unblocked AND UNCLAIMED — so a Crawler working right now is absent from the INPUT and its
    # files are never considered occupied. That is the correct answer to "how would I group this
    # work if nothing were running", and it is a legitimate question BEFORE a campaign starts,
    # so the grouping is left exactly as it was. What was missing is the other question, the one
    # an orchestrator mid-campaign is actually asking, and it is appended rather than folded in.
    #
    # Nothing is printed when nothing is live, so `plan` on a quiet campaign is unchanged.
    live, caveat = collide.live_claims(g)
    conflicts = {}
    if live:
        files = collide.tracked_files(cfg.root)
        for leaf in headless:
            found = collide.live_conflicts(cfg, leaf, live, files, population=population)
            if found:
                conflicts[leaf["id"]] = found
    if live:
        print("%sLIVE CLAIMS%s — %d claimed leaf/leaves are being worked NOW, and the waves "
              "above do not account for them:" % (BOLD, OFF, len(live)))
        crawler_leaves = campaign.crawler_leaf_ids(cfg)
        for leaf in live:
            print("  %s%-16s claimed by %s%s%s"
                  % (DIM, leaf["id"], leaf.get("actor") or "?",
                     " (PARK LAPSED)" if campaign.park_lapsed(leaf, crawler_leaves)
                     else " (PARKED)" if leaf.get("parked") else "", OFF))
        if caveat:
            eprint("  %s%s%s" % (YEL, caveat, OFF))
    for leaf_id, found in sorted(conflicts.items()):
        for c in found:
            if c["blocks"]:
                print("  %sCOLLIDES%s %s  <->  %s (live)" % (RED, OFF, leaf_id, c["leaf"]))
            else:
                print("  %s%s only%s %s <-> %s (live)"
                      % (DIM, "shared surface" if c["shared"] else "prose-word overlap", OFF,
                         leaf_id, c["leaf"]))
                for f in c.get("loose", [])[:4]:
                    print("      %sboth briefs use a word this file mentions, not blocking: "
                          "%s%s" % (DIM, f, OFF))
            for f in c["files"][:8]:
                print("      both estimate %s" % f)
            if c["blind"]:
                print("      one of the two has NO estimable blast radius — treated as "
                      "colliding with everything")
                for who, why in sorted(c["blind_reasons"].items()):
                    for line in why[:6]:
                        print("        %s: %s" % (who, line))
            for f in c["shared"][:8]:
                print("      %sshared surface, owed to serialised integration, not blocking: "
                      "%s%s" % (DIM, f, OFF))
    if conflicts:
        eprint("%sThis is an ESTIMATE from declared paths and grepped symbols, not a "
               "measurement.%s `overlap` measures, and it cannot see a live Crawler that has "
               "not committed yet — a branch existing is not enough, it counts branches with "
               "commits. `spawn` refuses these unless you name the live leaf with "
               "--despite-live." % (YEL, OFF))

    if args.json:
        print(json.dumps({
            "waves": waves,
            "serialized": [l["id"] for l in serialized],
            "estimates": {k: {"paths": sorted(v["paths"]), "shared": sorted(v["shared"]),
                              "basis": v["basis"]} for k, v in estimates.items()},
            "notes": notes,
            # Additive: a reader that never looks at these gets exactly the plan it got before.
            "live": [l["id"] for l in live],
            "live_caveat": caveat,
            "live_conflicts": conflicts,
            "estimated": True,
        }, indent=2, sort_keys=True))
    return 0


# ------------------------------------------------------------------ spawn
def _print_base(report):
    """The one input that silently decides whether a spawn is correct (#33).

    `spawn` cuts from the PRIMARY checkout's HEAD, and that default is invisible and
    context-dependent: the identical command is right or wrong depending on where an unrelated
    checkout happens to be pointing. Everything else about a dispatch was printed — lane, model,
    the full argv — except this. One line would have caught the reported failure, because `main`
    was obviously wrong to the operator the moment they saw it.
    """
    origin = ("spawn.default_base" if report.get("configured") else
              "explicit --base" if report.get("explicit") else "primary checkout HEAD")
    print("  base     %s @ %s (%s)" % (report.get("branch") or "?",
                                       (report.get("sha") or "?")[:12], origin))
    if report.get("behind"):
        eprint("  %sbase is %d commit(s) behind %s%s (as last fetched — `git fetch` may make it "
               "more)" % (YEL, report["behind"], report["upstream"], OFF))
    for dep, dep_branch in report.get("missing") or []:
        eprint("  %sBASE IS MISSING A DEPENDENCY: %s (%s) is NOT an ancestor of this base.%s"
               % (RED, dep, dep_branch, OFF))
        eprint("    The Crawler will come up without that work in its history. A brief that "
               "branches on\n    whether a prerequisite landed will then take the smaller path, "
               "correctly, and report a\n    complete honest outcome that is half the item — "
               "with every gate green.")
        eprint("    Pass --base %s (or a ref that contains it) if this leaf builds on it."
               % dep_branch)
    for why in report.get("unknown") or []:
        eprint("  %sBASE NOT CHECKED against one dependency: %s%s" % (YEL, why, OFF))
        eprint("    Not 'nothing is missing' — this could not look. Confirm the base yourself.")
    if report.get("present") and not (report.get("missing") or report.get("unknown")):
        print("  base dep %s in history" % ", ".join(
            d for d, _ in report["present"]))


def _live_collision_check(cfg, g, leaf, despite, rehearsing=False):
    """Refuse to open a room inside files a LIVE Crawler is already in (#71).

    SPAWN IS THE PLACE THIS HAS TO LIVE. `plan` reports the same finding one screen earlier,
    and an orchestrator that reads `plan` carefully was never the failure mode — the failure
    mode is one that does not read it, or reads it and has forgotten by the third wave. This
    is the one verb that cannot be skipped by a careless caller, because it is what actually
    creates the tree.

    THE OVERRIDE NAMES WHAT IT OVERRIDES. `--despite-live <leaf-id>`, repeatable, and it must
    cover every colliding leaf or the refusal stands. A bare `--force` is answered reflexively
    within a week and teaches every later session that the guard is a speed bump; naming the
    live Crawler you are choosing to collide with costs a read of the refusal, which is the
    read the guard exists to force. Naming a leaf that is not colliding is refused too — an
    override copied from a previous command is not a decision.

    Shared surfaces do not block, for the reason `plan_waves` gives: `always_serialize` names
    the file every change touches, so blocking on it would serialise the campaign behind
    whichever Crawler is running and the guard would look like the reason the run is slow.
    """
    live, caveat = collide.live_claims(g)
    if not live:
        return []
    population = [l for l in g.list() if not l.is_epic]
    found = collide.live_conflicts(cfg, leaf, live, population=population)
    blocking = [c for c in found if c["blocks"]]
    for c in found:
        if not c["blocks"] and c["shared"]:
            eprint("  %sshared surface with live %s (owed to serialised integration, not "
                   "blocking): %s%s" % (DIM, c["leaf"], ", ".join(c["shared"][:6]), OFF))
        if not c["blocks"] and c.get("loose"):
            eprint("  %sprose-only overlap with live %s (files that merely mention a word both "
                   "briefs use — not blocking): %s%s"
                   % (DIM, c["leaf"], ", ".join(c["loose"][:6]), OFF))
    if not blocking:
        return found
    named = set(despite)
    unmatched = named - {c["leaf"] for c in blocking}
    uncovered = [c for c in blocking if c["leaf"] not in named]
    lines = []
    for c in blocking:
        who = c.get("actor") or "?"
        lines.append("  %s (live, claimed by %s%s)%s"
                     % (c["leaf"], who, ", PARK LAPSED" if c.get("park_lapsed")
                        else ", PARKED" if c["parked"] else "",
                        " — NO estimable blast radius on one side, so it is treated as "
                        "colliding with everything" if c["blind"] else ""))
        for f in c["files"][:8]:
            lines.append("      both estimate %s" % f)
        for who, why in sorted(c["blind_reasons"].items()):
            for line in why[:6]:
                lines.append("      %s is blind: %s" % (who, line))
    detail = "\n".join(lines)
    if unmatched:
        die("--despite-live named %s, which is not colliding with %s right now.\n"
            "An override copied from an earlier command is not a decision. Colliding live "
            "leaves are:\n%s"
            % (", ".join(sorted(unmatched)), leaf["id"],
               detail or "  (none)"), code=2)
    if uncovered:
        cmd = " ".join("--despite-live %s" % c["leaf"] for c in uncovered)
        msg = ("%s overlaps work a LIVE Crawler is doing right now:\n%s\n"
               "%s"
               "This is an ESTIMATE from declared paths and grepped symbols, not a "
               "measurement — `overlap` measures, and it CANNOT see this: a Crawler with no "
               "commits has no in-flight branch by that definition, even when its branch "
               "exists.\n"
               "Wait for it to close, or accept the collision deliberately by naming it:\n"
               "    showrunner spawn %s %s"
               % (leaf["id"], detail,
                  ("  %s\n" % caveat) if caveat else "",
                  leaf["id"], cmd))
        if rehearsing:
            # The rehearsal must show what the real spawn would refuse, and still create
            # nothing. Refusing here would make --dry-run unable to preview its own refusal.
            eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
            return found
        die(msg, code=3)
    print("%sACCEPTED A LIVE COLLISION on purpose (--despite-live %s):%s\n%s"
          % (YEL, ", ".join(sorted(named)), OFF, detail))
    return found


def _trunk_branch(cfg):
    """The branch checked out in this campaign's trunk (a leading Crawler's own branch)."""
    trunk = getattr(cfg, "trunk", None) or cfg.root
    rc, out, err = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=trunk)
    name = (out or "").strip()
    if rc != 0 or not name or name == "HEAD":
        die("the campaign you lead integrates into %s, which has no branch checked out (%s) — a "
            "child has nothing to branch from. Check out your leaf's branch there, or pass "
            "--base." % (trunk, (err or out or "detached HEAD").strip()), code=2)
    return name


def _assigned_role_check(cfg, role, session):
    """`spawn --role R`: R must be defined, assignable, and named by the dispatcher's may_create.

    THE RECORD IS THE ASSIGNMENT, so writing a role into it is granting that role to whoever
    sits in the tree. That is only the dispatcher's to give when its own role says it may create
    that role — which is what `may_create` names. Checked whether or not `--launch` is passed,
    because the record outlives this call and the session that later sits in the tree resolves
    the role from it either way.
    """
    if not role:
        return
    defs, problems = roles.spec(cfg)
    if problems or not defs:
        die("--role %s needs role definitions, and %s" % (
            role, ("they could not be read: %s" % problems[0]) if problems
            else "none are defined at %s" % roles.USER_PATH), code=2)
    d = defs.get(role)
    if not isinstance(d, dict):
        die("--role %s: no such role (known: %s)" % (role, ", ".join(sorted(defs))), code=2)
    if d.get("acquire") != "assign":
        die("--role %s: that role is acquire=%r, so a session CLAIMS it; only an acquire=assign "
            "role is given by the dispatcher" % (role, d.get("acquire")), code=2)
    mine, how = dispatch.resolved_role(cfg, session, defs)
    may = (defs.get(mine) or {}).get("may_create") or []
    if role not in may:
        die("--role %s: your role %s (%s) may_create %s, which does not name %s — a dispatcher "
            "assigns only what its own role may create"
            % (role, mine, how, ", ".join(may) if may else "nothing", role), code=3)


def _implicit_base_check(cfg, leaf, report, rehearsing=False):
    """REFUSE an IMPLICIT base when the checkout is not standing on the default branch (#73).

    The dependency check below fires on a MEASUREMENT — a declared `dep` edge whose branch is
    not an ancestor. The reported failure does not require one: four Crawlers were dispatched
    with the base named in the BRIEF\'s prose, which showrunner cannot read and must not
    pretend to. If those leaves carried no dep edge, every check in this file stays silent and
    the trees are still wrong.

    THE RULE IS THE REPORTER\'S OWN: defaulting to the primary checkout\'s HEAD "is defensible
    for a leaf off `main`; it is wrong the moment a campaign has more than one branch in
    flight." So the default stands where it is defensible and is refused where it is not, and
    the fix for a Crawler that genuinely should cut from the current branch is to SAY so.

    `--base HEAD` is the confirmation, not a bypass flag. It is the same commit the default
    would have used; what differs is that somebody typed it. That is the whole cost, and it is
    paid once per spawn rather than once per campaign, because the checkout can move between
    two spawns in the same run — which is exactly how #33 happened.

    CANNOT-TELL DOES NOT REFUSE. `default_branch` answers None for a repo with no origin/HEAD
    and no main or master, and a detached HEAD has no branch name to compare. Both warn and
    allow: blocking every spawn in an unusual repo would be a guard that is wrong by default,
    and the one thing worse than a silent wrong base is a tool nobody can run.
    """
    if report.get("explicit"):
        return
    # ON THE DEFAULT BRANCH AND BEHIND IT (#103) — the commoner wrong base. Reported: local
    # `main` 176 commits behind `origin/main`, three Crawlers built on it, one fix deleted state
    # a newer commit relied on and had to be redone. The spawn printed the base and nothing else.
    if report.get("behind"):
        msg = ("%s would be cut from the primary checkout's HEAD, which is %d commit(s) behind %s "
               "(as last fetched).\n"
               "  base %s @ %s\n"
               "You did not name a base, so this is wherever the checkout happens to be — and a "
               "working checkout is routinely stale. The Crawler builds on old code, and its fix "
               "can conflict with, or undo, work that has already landed.\n"
               "Cut from the upstream:\n"
               "    showrunner spawn %s --base %s\n"
               "or confirm the stale checkout is what you mean:\n"
               "    showrunner spawn %s --base HEAD\n"
               "A project can make the upstream the default with `spawn.default_base` in config."
               % (leaf["id"], report["behind"], report["upstream"], report.get("branch") or "?",
                  (report.get("sha") or "?")[:12], leaf["id"], report["upstream"], leaf["id"]))
        if rehearsing:
            eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
            return
        die(msg, code=3)
    default = worktree.default_branch(cfg)
    rc, head, _ = git(["symbolic-ref", "--short", "--quiet", "HEAD"], cwd=cfg.root)
    head = head.strip() if rc == 0 else ""
    if not default or not head:
        eprint("  %sBASE NOT CHECKED against the default branch: %s. Confirm it yourself.%s"
               % (YEL, "this repo has no origin/HEAD, main or master" if not default
                  else "the checkout is on a detached HEAD", OFF))
        return
    if head == default:
        return
    msg = ("%s would be cut from the primary checkout\'s HEAD, and this checkout is on %s, "
           "not %s.\n"
           "  base %s @ %s\n"
           "You did not name a base, so this is wherever the checkout happens to be pointing — "
           "which is right for a leaf off %s and wrong the moment a campaign has more than one "
           "branch in flight. The Crawler comes up on a tree whose files are all present and "
           "all older, finds the problem it was sent to fix is not there, and can close as "
           "PREMISE REFUTED with evidence that is true of the tree it was given.\n"
           "Name the base:\n"
           "    showrunner spawn %s --base <ref>\n"
           "or confirm the current checkout is what you mean:\n"
           "    showrunner spawn %s --base HEAD"
           % (leaf["id"], head, default, report.get("branch") or "?",
              (report.get("sha") or "?")[:12], default, leaf["id"], leaf["id"]))
    if rehearsing:
        eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
        return
    die(msg, code=3)


def _base_dependency_check(leaf, report, despite, rehearsing=False):
    """REFUSE a base that definitely lacks work this leaf declares it needs (#73).

    #33 built the detection and printed it. #73 is the same failure again — four Crawlers, one
    run, every tree cut from an unrelated branch the primary checkout happened to be on — which
    is the evidence that a printed line was not enough. It printed AFTER the worktree, the
    branch, the brief and the claim existed, and with `--launch`, after the Crawler was already
    running. One Crawler caught it by hand and held; the rest had no reason to look.

    WHY THIS IS WORTH A REFUSAL AND MOST THINGS ARE NOT. The wrong tree is silent and plausible:
    the worktree exists, the branch exists, the code compiles, and every file the brief names is
    present, just older. A Crawler that does not think to run `git log -1` finds the function it
    was sent to fix, finds it does not have the problem described, and reports PREMISE REFUTED
    with real evidence — `grep` returning zero matches, every word of it true of the tree it was
    given and false of the tree under review. That is the most expensive wrong answer this tool
    can produce, because refuted is a legitimate close and reads as a successful run.

    ONLY ON `missing`, never on `unknown`. Missing is a measurement: the dependency has a branch
    and it is not an ancestor of this base. Unknown means the graph could not be read — a
    backend that cannot list dependencies, or a dependency never spawned — and refusing there
    would block work on the strength of not having looked. It stays a warning, which is the same
    split `_print_base` already makes.

    THE OVERRIDE NAMES WHAT IT OVERRIDES, exactly as `--despite-live` does and for the reason
    given there: a bare `--force` is answered reflexively and teaches the next session that the
    guard is a speed bump. Naming a dependency that is NOT missing is refused too, because an
    override copied from an earlier command is not a decision.
    """
    missing = report.get("missing") or []
    named = set(despite or [])
    unmatched = named - {d for d, _ in missing}
    if unmatched:
        die("--despite-base named %s, which is not missing from this base.\n"
            "An override copied from an earlier command is not a decision. Missing here: %s"
            % (", ".join(sorted(unmatched)),
               ", ".join(d for d, _ in missing) or "(nothing)"), code=2)
    uncovered = [(d, b) for d, b in missing if d not in named]
    if not uncovered:
        if named:
            print("%sACCEPTED A BASE MISSING A DEPENDENCY on purpose (--despite-base %s)%s"
                  % (YEL, ", ".join(sorted(named)), OFF))
        return
    detail = "\n".join("  %s (%s) is NOT an ancestor of %s @ %s"
                       % (d, b, report.get("branch") or "?", (report.get("sha") or "?")[:12])
                       for d, b in uncovered)
    origin = ("the base you named" if report.get("explicit")
              else "the PRIMARY CHECKOUT'S HEAD, which is where an unrelated checkout happens "
                   "to be pointing — you did not name a base")
    msg = ("%s would be cut from a base that is missing work it depends on:\n%s\n"
           "  That base is %s.\n"
           "The Crawler comes up without that work in history, finds the prerequisite absent, "
           "and can correctly report a complete honest outcome that is half the item — with "
           "every gate green.\n"
           "Cut from a ref that contains it:\n"
           "    showrunner spawn %s --base %s\n"
           "or accept it deliberately by naming what you are overriding:\n"
           "    showrunner spawn %s %s"
           % (leaf["id"], detail, origin, leaf["id"], uncovered[0][1], leaf["id"],
              " ".join("--despite-base %s" % d for d, _ in uncovered)))
    if rehearsing:
        # The rehearsal must preview the refusal and still create nothing, for the reason
        # `_live_collision_check` gives: a dry run that shows a clean dispatch and then a real
        # spawn that refuses is worse than no rehearsal.
        eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
        return
    die(msg, code=3)


def _stale_body_check(cfg, leaf, despite, rehearsing=False):
    """REFUSE a spawn whose body FILE has moved on since it was stored (#102).

    The brief is built from the body the graph holds, which is the file as it was at `add` or the
    last `edit`. A lead appending hand-offs to that file afterwards had them silently never reach
    five Crawlers. `--despite-stale-body` proceeds on the stored body, deliberately.
    """
    from . import bodyfile
    d = bodyfile.drift(cfg, leaf)
    if not d:
        return
    if despite:
        print("%sSPAWNING FROM THE STORED BODY on purpose (--despite-stale-body): %s has %s%s"
              % (YEL, d["path"], d["summary"], OFF))
        return
    msg = ("%s's brief would be built from its STORED body, but the file it came from has "
           "changed since:\n  %s — %s\n"
           "Anything added to that file since is not in the graph, so the Crawler would never see "
           "it.\n"
           "Store the current file:\n"
           "    showrunner edit %s --body-file %s\n"
           "or spawn from the stored body deliberately:\n"
           "    showrunner spawn %s --despite-stale-body"
           % (leaf["id"], d["path"], d["summary"], leaf["id"], d["path"], leaf["id"]))
    if rehearsing:
        eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
        return
    die(msg, code=3)


def _base_drift_check(leaf, drift, despite, rehearsing=False):
    """REFUSE a base on which the leaf's declared paths still exist but the default branch has
    DELETED them (#92). Named override: `--despite-deleted <path>`, for every such path.

    Worth a refusal for the reason `_base_dependency_check` gives: the wrong tree is silent and
    plausible. The file is there, the Crawler changes it, the tests go green, and the work is
    for code that no longer exists — discovered only at merge. A MODIFIED path is not refused;
    a conflict is likely, not certain, and it is printed.
    """
    deleted = drift.get("deleted") or []
    named = set(despite or [])
    unmatched = named - {p for p, _ in deleted}
    if unmatched:
        die("--despite-deleted named %s, which was not deleted on %s since this base.\n"
            "An override copied from an earlier command is not a decision. Deleted here: %s"
            % (", ".join(sorted(unmatched)), drift.get("ref") or "the default branch",
               ", ".join(p for p, _ in deleted) or "(nothing)"), code=2)
    uncovered = [(p, c) for p, c in deleted if p not in named]
    if not uncovered:
        if named:
            print("%sACCEPTED PATHS DELETED ON %s on purpose (--despite-deleted %s)%s"
                  % (YEL, drift.get("ref"), ", ".join(sorted(named)), OFF))
        return
    msg = ("%s declares path(s) that %s has DELETED since this base (merge-base %s):\n%s\n"
           "The Crawler's tree still has them, so it can change them, test them green and close "
           "— for code that no longer exists on %s. Read the commit: a refactor MOVED the code "
           "(re-point the leaf with `showrunner edit`), a removal may make the leaf obsolete.\n"
           "(%s as this checkout last fetched it — not fetched here.)\n"
           "Cut from a newer base:\n"
           "    showrunner spawn %s --base %s\n"
           "or accept it deliberately by naming each path:\n"
           "    showrunner spawn %s %s"
           % (leaf["id"], drift.get("ref"), (drift.get("merge_base") or "?")[:12],
              "\n".join("  %s — %s" % (p, c) for p, c in uncovered), drift.get("ref"),
              drift.get("ref"), leaf["id"], drift.get("ref"), leaf["id"],
              " ".join("--despite-deleted %s" % p for p, _ in uncovered)))
    if rehearsing:
        eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
        return
    die(msg, code=3)


def _live_claim_check(leaf):
    """REFUSE, before anything is created, a spawn whose leaf is held by a live process (#93).

    The claim used to be taken AFTER the worktree, so a second spawn of a leaf whose Crawler was
    already running stopped at "worktree path already exists" — a refusal whose way-out is to
    remove the tree. Asked first, the answer is the true one: somebody has this leaf, and here is
    who and where. Boot-scoped like `claim`'s own check, so a reused pid after a reboot does not
    hold a leaf.
    """
    if leaf.get("status") != "in_progress" or not leaf.get("claim_pid"):
        return
    from .util import boot_token, pid_alive, same_boot
    if leaf.get("claim_boot") and same_boot(leaf["claim_boot"], boot_token()) is False:
        return
    if not pid_alive(leaf.get("claim_pid")):
        return
    die("%s is already claimed by %s (pid %s, alive), working in %s.\n"
        "Nothing was created. If that is a Crawler, it is running in that tree: do NOT remove "
        "the tree or its branch. `showrunner status` shows it."
        % (leaf["id"], leaf.get("actor") or "?", leaf.get("claim_pid"),
           leaf.get("claim_tree") or "?"), code=3)


def _child_session_check(cfg, child, caller, rehearsing=False):
    """Refuse a pinned Crawler session id that already belongs to somebody (#109).

    A session id IS an identity here: seats, campaign bindings, claims and room membership all
    resolve per session. A child launched under its caller's id, or under any held seat's, is a
    second process wearing that identity, and every guard then judges it as the wrong agent.
    """
    if not child:
        return
    from .util import same_session
    owner = None
    if same_session(child, caller):
        owner = "the calling session"
    else:
        for entry in roles.roster(cfg):
            holder = entry.get("holder") or {}
            if entry.get("state") == locks.HELD and same_session(holder.get("session"), child):
                owner = "the session holding the %s seat" % entry.get("role")
                break
    if not owner:
        return
    msg = ("--child-session %s is %s. A Crawler launched under it resolves that session's seat "
           "and campaign, so every guard judges it as the wrong agent.\n"
           "Omit --child-session and spawn mints a fresh id; `--session` names the caller only."
           % (short_session(child), owner))
    if rehearsing:
        eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
        return
    die(msg, code=2)


def _where_set(cfg, key):
    """Which file a dispatch config key came from, for a refusal to name."""
    layer, path = _config_source(cfg, "lanes" if key.startswith("lanes[") else key)
    return "%s config %s" % (layer, path) if path else "showrunner's defaults"


def _codex_checks(cfg, leaf_id, actor, branch, decision, steps):
    """(facts, passed, refusal): the Codex preflight for this leaf. `refusal` is the first
    failing check's message, or the launch refusal when every check passed."""
    crawler = worktree.crawler_name(leaf_id, actor)
    model, key = dispatch.model_source(cfg, decision)
    prov = provider.for_name(provider.CODEX)
    facts = {}
    try:
        prov.preflight(cfg, model, model_key=key, crawler=crawler,
                       branch=branch or worktree.branch_for(leaf_id),
                       worktree=worktree.worktree_path(cfg, crawler),
                       where=lambda k: _where_set(cfg, k), steps=steps, facts=facts)
    except Refused as exc:
        return facts, False, str(exc)
    return facts, True, prov.launch_refusal()


def _provider_step(cfg, args, leaf, decision, base_seen):
    """The provider this spawn's Crawler runs on, checked before anything is made.

    Returns None to carry on, or the exit code of a dry run that ended here. Claude runs no
    process and prints nothing, so a Claude spawn is what it was. A provider value showrunner
    does not know is refused, never read as Claude. A Codex `--launch` runs every Codex check and
    is refused either way, at the first failing check or by the launch refusal; without
    `--launch` nothing starts, so no check runs and one line says so.
    """
    launching = bool(getattr(args, "launch", False))
    rehearsing = bool(getattr(args, "dry_run", False))
    nothing = "\nNothing was created: no worktree, branch, scratch, session binding or claim."
    try:
        name, pkey = dispatch.provider_source(cfg, decision)
    except Refused as exc:
        if not rehearsing:
            die(str(exc) + nothing, code=3)
        print("%sDispatch (dry run — NOTHING created: no worktree, branch, scratch, brief or "
              "claim)%s" % (BOLD, OFF))
        eprint("%sWOULD REFUSE: %s%s" % (RED, exc, OFF))
        return 0
    if name == provider.CLAUDE:
        return None
    if not launching:
        eprint("%snote%s     provider codex (%s): no Codex check ran and nothing here starts "
               "Codex; this prepares the room only." % (YEL, OFF, pkey))
        return None
    steps = []
    facts, passed, refusal = _codex_checks(cfg, leaf["id"], args.actor, args.branch, decision,
                                           steps)
    model, mkey = dispatch.model_source(cfg, decision)
    auth = facts.get("auth") or provider.person_auth_path()
    if rehearsing:
        print("%sDispatch (dry run — NOTHING created: no worktree, branch, scratch, brief or "
              "claim)%s" % (BOLD, OFF))
        print("  lane     %s" % decision["lane"])
        _print_base(base_seen)
    print("  provider codex (%s)" % pkey)
    print("  model    %s" % ("%s (%s)" % (model, mkey) if model else "(none set)"))
    funding = facts.get("funding")
    if funding is None:
        funding = "kind not read: a check before the sign-in check refused"
    print("  funding  codex auth.json %s (%s)" % (auth, funding))
    for verdict, text in steps:
        print("  check    %s%s%s %s" % (GRN if verdict == "ok" else YEL, verdict, OFF, text))
    if rehearsing:
        eprint("%sWOULD REFUSE: %s%s%s" % (RED, refusal, "" if passed else nothing, OFF))
        return 0
    die(refusal + ("" if passed else nothing), code=3)


def _doctor_codex(cfg):
    """The Codex checks, when the config names Codex anywhere; nothing otherwise.

    Returns the number of failures. Each source of a Codex Crawler's model is checked: the
    dispatch level and every lane rule that sets a provider, with a stand-in Crawler name in
    the current campaign, so a typo or a missing sign-in shows before a spawn finds it.
    """
    dcfg = dispatch.dispatch_config(cfg)
    sources = []
    if "provider" in dcfg:
        sources.append(("dispatch", {}))
    for rule in cfg.data.get("lanes") or []:
        if isinstance(rule, dict) and "provider" in rule and rule.get("name"):
            sources.append(("lane rule %s" % rule["name"],
                            {"rule": rule["name"], "lane": rule.get("lane")}))
    bad = 0
    for label, decision in sources:
        try:
            name = dispatch.resolve_provider(cfg, decision)
        except Refused as exc:
            print("  %s provider (%s): %s" % (RED + "ERROR" + OFF, label, exc))
            bad += 1
            continue
        if name != provider.CODEX:
            continue
        steps = []
        _, passed, refusal = _codex_checks(cfg, "doctor-probe", None, None, decision, steps)
        for verdict, text in steps:
            print("  %s codex (%s): %s" % ((GRN + "ok   " if verdict == "ok" else YEL + "note ")
                                           + OFF, label, text))
        if not passed:
            print("  %s codex (%s): %s" % (RED + "ERROR" + OFF, label, refusal))
            bad += 1
        else:
            print("  %s codex (%s): %s" % (YEL + "note " + OFF, label, refusal))
    return bad


def cmd_spawn(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    leaf = g.show(args.id)
    if not args.no_claim:
        _live_claim_check(leaf)
    decision = lanes.route(cfg, leaf)
    lanes.log(cfg, [decision])

    if not decision["matched"]:
        eprint("%sNOTE: %s%s" % (YEL, decision["why"], OFF))
    # BEFORE anything is created and in the rehearsal too: the cost this saves is a Crawler
    # dispatched on work that already landed, and that is decided here (#124).
    _cited_prs(cfg, leaf.get("body") or "")

    # A REHEARSAL THAT BUILDS THE ROOM POISONS THE RUN IT REHEARSED. `--dry-run` documented
    # itself as "see the command and start nothing", and started no SESSION while still
    # creating the worktree, the branch, the scratch dir and the claim — so the honest first
    # move (rehearse, read the argv, then launch) left the room already built and the real
    # spawn refused it. The preview now previews.
    if getattr(args, "dry_run", False) and not getattr(args, "launch", False):
        die("--dry-run applies to --launch; it shows the command a launch WOULD run.\n"
            "Without --launch there is nothing to rehearse.", code=64)

    # AFTER the argument check and BEFORE anything is created, in both the real path and the
    # rehearsal. A dry run must be able to preview the refusal it would hit — a rehearsal that
    # shows a clean dispatch and then a real spawn that refuses is worse than no rehearsal.
    _live_collision_check(cfg, g, leaf, getattr(args, "despite_live", None) or [],
                          rehearsing=bool(getattr(args, "dry_run", False)))
    # COMPUTED ONCE, HERE, so the refusal and the rehearsal read the SAME report. It used to be
    # computed twice — once inside the dry-run branch and once after it — which is two callers
    # of one check, free to drift apart, and the drift would be invisible because both look
    # right in isolation.
    # A CONFIGURED DEFAULT IS A DECISION (#103): `spawn.default_base` (e.g. "origin/main") is the
    # project naming its base once, so it counts as explicit — the implicit-base refusals exist
    # for the base nobody chose.
    _configured = (cfg.get("spawn") or {}).get("default_base") if hasattr(cfg, "get") else None
    _trunk = getattr(cfg, "trunk", None) or cfg.root
    if getattr(cfg, "lead_of", None) and args.base is None:
        # A CRAWLER'S CHILD BRANCHES FROM THAT CRAWLER'S BRANCH. Not from the main checkout's
        # HEAD and not from `spawn.default_base`: the campaign it is being dispatched into
        # integrates into the Crawler's branch, so that is the only base its work can merge
        # back onto. A decision derived from the record, so it counts as explicit.
        _configured = _trunk_branch(cfg)
    _base = args.base or _configured or "HEAD"
    base_seen = worktree.base_report(cfg, g, leaf, _base,
                                     explicit=args.base is not None or bool(_configured))
    base_seen["configured"] = args.base is None and bool(_configured)
    # MAY THIS SEAT DISPATCH AT ALL (#77)? Asked at the SANCTIONED path, not only at the raw one.
    # `dispatch guard` watches `claude -p` — which `whoami` tells you not to use — while
    # `spawn --launch`, which it tells you to use two lines earlier, never asked. A seat
    # announcing "may dispatch: NOTHING" launched two Crawlers, and the operator found out half
    # an hour later when an unrelated Write was refused. A restriction enforced only on the
    # discouraged path restricts nothing.
    #
    # ONLY WHEN IT ACTUALLY DISPATCHES. Without `--launch`, spawn prepares a room and starts no
    # session, and `may_create` names what a role may START. Refusing the preparation too would
    # be a wider rule than the field says, invented here rather than declared by the operator.
    if getattr(args, "launch", False):
        # DISCOVERED, like every other session lookup here. This one was missed when the
        # rest were converted — it reads `SHOWRUNNER_SESSION` only, so the refusal it
        # prints said `session ?` for a session that is perfectly identifiable. A seat
        # check that cannot name the session it is refusing is harder to act on, and the
        # inconsistency is the kind that survives because four call sites looked right.
        _me = args.session or caller_session()
        _reseat_before_dispatch(cfg, _me)
        _ok, _role, _seat, _ = dispatch.may_dispatch(cfg, _me)
        if not _ok:
            msg = ("%s would START a session, and this seat may not.\n"
                   "  role     %s (%s)\n"
                   "  session  %s\n"
                   "A seat announcing `may dispatch: NOTHING` was refusing only a raw "
                   "`claude -p`, so the path this tool tells you to use went unchecked.\n"
                   "Take a seat that may dispatch:\n"
                   "    showrunner role claim <role> --who <you>\n"
                   "or give this role a `may_create` naming what it may start. Roles are yours "
                   "to define — showrunner checks the shape, never the meaning.\n"
                   "`showrunner spawn %s` without --launch prepares the room and starts nothing."
                   % (leaf["id"], _role, _seat or "unresolved",
                      short_session(_me) if _me else "?", leaf["id"]))
            if getattr(args, "dry_run", False):
                eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
            else:
                die(msg, code=3)

    _assigned_role_check(cfg, getattr(args, "role", None), args.session or caller_session())

    _child_session_check(cfg, getattr(args, "child_session", None),
                         args.session or caller_session(),
                         rehearsing=bool(getattr(args, "dry_run", False)))
    _implicit_base_check(cfg, leaf, base_seen,
                         rehearsing=bool(getattr(args, "dry_run", False)))
    _base_dependency_check(leaf, base_seen, getattr(args, "despite_base", None) or [],
                           rehearsing=bool(getattr(args, "dry_run", False)))
    _stale_body_check(cfg, leaf, getattr(args, "despite_stale_body", False),
                      rehearsing=bool(getattr(args, "dry_run", False)))
    drift = worktree.drift_report(cfg, leaf, base_seen.get("sha"))
    _base_drift_check(leaf, drift, getattr(args, "despite_deleted", None) or [],
                      rehearsing=bool(getattr(args, "dry_run", False)))
    # THE CHAT TOOL THE CRAWLER WILL BE TOLD TO USE must be the one the project runs. Only a
    # launch provisions chat, so only a launch can be wrong here; refused before the tree, the
    # branch and the claim exist, and rehearsed by --dry-run.
    _chat_unknown = []
    if getattr(args, "launch", False):
        _cm_err, _chat_unknown = dispatch.chat_mismatch(cfg)
        if _cm_err:
            msg = "\n".join(_cm_err) + ("\nNothing was created: no worktree, branch, scratch "
                                        "or claim.")
            if getattr(args, "dry_run", False):
                eprint("%sWOULD REFUSE: %s%s" % (RED, msg, OFF))
            else:
                die(msg, code=3)
    _ended = _provider_step(cfg, args, leaf, decision, base_seen)
    if _ended is not None:
        return _ended
    if getattr(args, "dry_run", False):
        for msg in _chat_unknown:
            print("  %snote%s     %s" % (YEL, OFF, msg))
        session = getattr(args, "child_session", None) or dispatch.new_session_id()
        model = dispatch.resolve_model(cfg, decision)
        cmd = dispatch.build_command(cfg, {"crawler": worktree.crawler_name(leaf["id"], args.actor)},
                                     model, session, "<brief>")
        print("%sDispatch (dry run — NOTHING created: no worktree, branch, scratch, brief or "
              "claim)%s" % (BOLD, OFF))
        print("  lane     %s" % decision["lane"])
        # IN THE REHEARSAL TOO, and this is the half that matters: the dry run existed to show
        # the operator what a launch would do, and it showed everything except the input that
        # decides correctness.
        _print_base(base_seen)
        print("  model    %s" % (model or "(inherited)"))
        print("  command  %s" % " ".join(cmd))
        return 0

    record = worktree.spawn(cfg, leaf, actor=args.actor, base=_base,
                            branch=args.branch, sparse=getattr(args, "sparse", None),
                            drift=drift)
    if getattr(args, "role", None):
        # THE RECORD IS THE ASSIGNMENT: written before the session exists, keyed to its tree.
        record["role"] = args.role
    # THE ROOM IS OPENED HERE, BEFORE THE BRIEF, and that ordering is the whole fix. The
    # channel still has to be named before the brief is written — a room the agent is never
    # told about is one it never joins, indistinguishable from one that was never opened — but
    # naming was all this used to do. `channel_for` returns a name whenever chat is enabled,
    # provisioning ran later inside `launch`, and the brief was authored from the name: four
    # Crawlers in one campaign read "the orchestrator opened a channel for you" out of a spawn
    # whose own report said `chat not wired: channel not opened`.
    #
    # THE BRIEF IS AUTHORED ONCE, which is why provisioning moved rather than the rendering.
    # `brief.write` puts this text on disk at BRIEF.md and `dispatch.launch` hands the SAME
    # string to the process as its prompt, so letting `launch` patch the block in afterwards
    # would mean two writers of one file and a window in which the version a Crawler can read
    # is the lying one — a window a failed launch leaves behind permanently, since a parked
    # leaf keeps its worktree. Opening first costs a reorder; there is nothing to patch.
    # Generated here, before the claim, so the claim, the campaign record and the process all
    # name one session. Reading it back from a launched process would leave a window in which
    # the claim names nothing and a live agent cannot be reaped.
    #
    # AND NOW BEFORE THE ROOM, TOO (#78). llm_chat keys room membership to the SESSION, so
    # joining the Crawler to its own room on its behalf is only possible once we know which
    # session it will be. This used to be generated after the brief was written, which put the
    # one fact the join needs on the wrong side of the join — the reason the asymmetry could
    # not simply have been fixed in place.
    # THE CHILD'S OWN ID, NEVER `--session` (#109). `--session` names the CALLER, for the
    # may-dispatch check above, and reading it here too launched a Crawler as the orchestrator's
    # session: it resolved the orchestrator's seat, the write guard refused its edits, and the
    # claim, campaign record and room membership all named the wrong session.
    session = getattr(args, "child_session", None)
    if getattr(args, "launch", False) and not session:
        session = dispatch.new_session_id()

    # BIND THE CHILD TO THIS CAMPAIGN, BEFORE IT STARTS (#85). Campaign membership resolves PER
    # SESSION, and `spawn` minted a session for the Crawler without ever writing one — so the
    # child resolved the repo-wide campaign, whose record names none of these worktrees, and
    # `crawler_leaf` found no entry for its own tree. The result was a Crawler that resolved the
    # deny-everything fallback and could not write a single file in the worktree spawn had just
    # made for it. Measured by the reporter: 0 commits, every write denied, dead at 3 minutes;
    # with the binding supplied by hand, 6 writes and a closed leaf.
    #
    # THE EVIDENCE LINE WAS THE EXPENSIVE PART, not the denial. The child said "no campaign
    # record names it, so it was not placed by spawn" — which reads as a fact about the record
    # and was a fact about WHICH record was read. It cost the reporter four dispatches.
    #
    # Placed here for the reason the module docstring gives for the session id itself: recorded
    # BEFORE the process exists. A binding written afterwards leaves a window in which the child
    # is running and resolving the wrong campaign, which is precisely the failure being fixed.
    # `""` is the repo-wide campaign rather than "no campaign", so an orchestrator standing in
    # the repo-wide seat hands its child that same seat instead of unbinding it.
    if session and getattr(args, "launch", False):
        try:
            config.bind_session(cfg.root, session, cfg.campaign or "")
        except Exception as exc:                                    # noqa: BLE001
            # NOT FATAL, AND NOT SILENT. The tree, branch, claim and brief already exist by now;
            # aborting here would strand them. But an unbound child is the exact defect above,
            # so this must never pass for success — it names the one command that repairs it.
            eprint("WARNING: could not bind the Crawler's session to campaign %r (%s).\n"
                   "  It will resolve the repo-wide campaign, find no record naming its "
                   "worktree, and be denied every write.\n"
                   "  Repair before it does any work:  `showrunner campaign use %s "
                   "--session %s`"
                   % (cfg.campaign or "(repo-wide)", exc, cfg.campaign or "--repo-wide",
                      session))

    chat = (dispatch.open_channel(cfg, record, session=session)
            if getattr(args, "launch", False) else None)
    text = brief.build(cfg, leaf, record, decision,
                       orchestrator_findings=args.finding or None,
                       chat=chat)
    brief_path = brief.write(cfg, record, text)

    # WHO DISPATCHED IT, recorded on the entry and in the per-user index the dispatching
    # session's Crawler waker reads (crawlerwaker.record_dispatch): a session whose hooks run in
    # another checkout otherwise never hears this Crawler block or close.
    _who = None
    if getattr(args, "launch", False):
        from . import crawlerwaker as _cw
        _who = _cw.dispatcher(session=args.session or caller_session() or None)
        record["dispatcher"] = _who
        if _who["session"] and not getattr(args, "dry_run", False):
            try:
                _cw.record_dispatch(_who["session"], cfg.root, cfg.campaign)
            except OSError as exc:
                eprint("%sWARNING: could not record this dispatch for your Crawler waker (%s); "
                       "it will not watch this campaign unless it is its own.%s"
                       % (YEL, exc, OFF))

    entry = campaign.record_spawn(cfg, record, pid=args.pid, session=session)

    if not args.no_claim:
        g.claim(leaf["id"], args.actor, pid=args.pid, tree=record["worktree"], session=session)

    print("%sCrawler %s%s" % (BOLD, record["crawler"], OFF))
    print("  leaf     %s — %s" % (leaf["id"], leaf.get("title", "")))
    print("  lane     %s%s" % (decision["lane"],
                               " (resource %s)" % decision["resource"] if decision.get("resource") else ""))
    print("  worktree %s" % rel(record["worktree"], cfg.root))
    sp = record.get("sparse")
    if sp:
        print("  cone     %s  (from %s)" % (" ".join(sp["dirs"]), sp["source"]))
        for miss in sp.get("misses") or []:
            # SAID AT SPAWN, the one moment it is cheap: a declared path outside the cone is a
            # file this Crawler is guaranteed not to find (#90).
            print("  %sWARN%s     leaf path %s is OUTSIDE the cone — the Crawler will not see it. "
                  "Add its top-level directory with --sparse." % (YEL, OFF, miss))
    else:
        print("  cone     full checkout (no --sparse, no sparse_by_label match)")
    print("  branch   %s" % record["branch"])
    _print_base(base_seen)
    for p, c in drift.get("deleted") or []:
        print("  %sWARN%s     leaf path %s was DELETED on %s since the base (%s)"
              % (YEL, OFF, p, drift.get("ref"), c))
    for p, c in drift.get("modified") or []:
        print("  note     leaf path %s changed on %s since the base (%s) — expect a conflict"
              % (p, drift.get("ref"), c))
    if drift.get("unknown"):
        print("  note     leaf paths not compared with the default branch: %s" % drift["unknown"])
    print("  scratch  %s" % rel(record["scratch"], cfg.root))
    for line in record["injected"]:
        print("  inject   %s" % line)
    for line in record.get("provisioned") or []:
        print("  harness  %s" % line)
    print("  brief    %s" % rel(brief_path, cfg.root))
    print("\n%sShares with siblings (a worktree isolates tracked files and nothing else):%s" % (BOLD, OFF))
    for item in record["shares"]:
        print("  - %s" % item["what"])
    if record.get("harness_gap"):
        eprint("\n%sHARNESS GAP: %s%s" % (YEL, record["harness_gap"], OFF))

    if getattr(args, "launch", False) or getattr(args, "dry_run", False):
        if record.get("harness_gap") and not args.dry_run:
            die("refusing to start a session in a tree with a harness gap: %s\n"
                "A Crawler without its own rails cannot gate its own commits, and under fan-out "
                "nobody is watching it." % record["harness_gap"], code=2)
        # A FAILED LAUNCH USED TO LEAVE THE CAMPAIGN MUTATED AND THE LEAF INVISIBLE. The
        # ordering is right — record first, then start — but nothing compensated when the start
        # failed. The leaf stayed `in_progress`, claimed by the invoking shell's pid, which is
        # dead seconds later: out of `ready`, so invisible to the only discovery surface, and
        # reachable only by a hand-written cleanup.
        #
        # PARK, DO NOT ROLL BACK. Reported with the reason: the tool's own advice was `reap`,
        # and on a real campaign `reap` proposed releasing the leaf AND closing a dozen chat
        # rooms belonging to another agent's Crawlers, because rooms with dead owners are swept
        # in the same pass. Following the printed remedy would have been destructive well
        # outside the failure. A park survives the reaper, keeps the worktree (which may hold
        # the only copy of real work — this repo surfaces, never deletes), and carries the
        # launch error as its reason so the next reader sees WHY rather than a bare stall.
        try:
            out = dispatch.launch(cfg, record, decision, text, session,
                                  dry_run=bool(getattr(args, "dry_run", False)),
                                  chat=chat)
        except Refused as exc:
            if not args.no_claim:
                try:
                    g.park(leaf["id"], "launch failed: %s" % exc)
                    eprint("%sPARKED %s%s — the claim survives `reap` and the leaf stays "
                           "visible. Its worktree is intact and is NOT removed: it may hold "
                           "work. `showrunner unpark %s` when the launch problem is fixed."
                           % (YEL, leaf["id"], OFF, leaf["id"]))
                except Exception as park_exc:  # noqa: BLE001
                    eprint("%sCOULD NOT PARK %s after the failed launch: %s%s\n"
                           "  The leaf is in_progress with a claim on a pid that is already "
                           "gone. `showrunner release %s` is the targeted fix; do NOT reach "
                           "for `reap`, which sweeps every dead owner in the campaign."
                           % (RED, leaf["id"], park_exc, OFF, leaf["id"]))
            raise
        # THE CLAIM'S LIVENESS MUST NAME THE SESSION, NOT THE SHELL. The claim is taken before
        # the process exists, so until now it recorded whichever shell ran `spawn` — which is
        # gone seconds later, making `reap --apply` release a leaf whose Crawler is still
        # working. Rebind it the moment the real pid is known.
        if out.get("launched") and out.get("pid") and not args.no_claim:
            g.rebind_claim(leaf["id"], out["pid"])
        print("\n%sDispatch%s" % (BOLD, OFF))
        print("  model    %s" % (out["model"] or "(inherited — no lane model declared)"))
        print("  session  %s" % out["session"])
        if out.get("channel"):
            print("  chat     %s" % out["channel"])
        elif out.get("chat"):
            eprint("  %schat     not wired: %s%s" % (YEL, out["chat"], OFF))
        for msg in _chat_unknown:
            print("  %snote%s     %s" % (YEL, OFF, msg))
        # NAMED EITHER WAY (#123): a restriction that failed degrades the dispatch rather than
        # refusing it, so this line is the only place the difference is visible.
        _r = out.get("restricted")
        if _r and _r.get("applied"):
            print("  rooms    the tree may write only in %s (llm_chat restrict)"
                  % ", ".join(_r["rooms"]))
        elif _r:
            eprint("  %srooms    NOT restricted to %s: %s%s"
                   % (YEL, ", ".join(_r["rooms"]), _r.get("detail"), OFF))
        if _who is not None:
            _wakes, _why = _cw.wake_path(cfg, out.get("channel"), _who)
            if _wakes:
                print("  wakes    %s" % _why)
            else:
                # LOUD AND ONCE: a Crawler that closes cleanly with no room and no waker is
                # found idle only when the lead happens to look, because nothing tells it.
                eprint("%sNOTHING WILL WAKE YOU when %s closes or blocks: %s.\n  Run this, in "
                       "the background of your session:  cd %s && %s%s waiting --follow%s"
                       % (RED, record["crawler"], _why, shlex.quote(cfg.root),
                          "SHOWRUNNER_CAMPAIGN=%s " % shlex.quote(cfg.campaign)
                          if cfg.campaign else "",
                          brief.sr_bin(cfg), OFF))
        if out["launched"]:
            print("  pid      %s" % out["pid"])
            print("  log      %s" % out["log"])
            return _first_turn_verdict(g, leaf, out, park=not args.no_claim)
        else:
            print("  command  %s" % " ".join(out["cmd"][:2] + ["<brief>"] + out["cmd"][3:]))
            print("  (dry run — nothing started)")
    return 0


def _reseat_before_dispatch(cfg, session):
    """Re-seat this session's seat if its recorded pid died, BEFORE the seat check reads it.

    THE LAPSE, reproduced in the suite: a lead claims its seat, its process is restarted under
    the SAME session id (a window reload, or a host relaunching `claude -p --resume`), and the
    next `spawn --launch` is refused as `unassigned (fallback)`. `roles.reseat_after_reload`
    already rebinds exactly that case, but only `whoami` called it, and only the SessionStart
    hook of the session's OWN checkout runs `whoami`. A seat claimed in another repo's campaign
    was never re-seated by anything. The check that reads the seat now repairs it first, under
    the same rules: a live recorded pid is never displaced, an empty session matches nothing."""
    note = roles.reseat_after_reload(cfg, session)
    if note:
        eprint(note)


def _first_turn_verdict(g, leaf, out, park=True):
    """Print what the new session's first seconds showed, and park the leaf if it died on an
    error. Returns the exit code for spawn/resume.

    THE CHECKLIST PASSED ON A DEAD SESSION. Model, pid and rooms all print before the process
    has made a single API call, so a claude CLI too old for the model exited on its first turn
    with every line of spawn's output looking right. Parked with the CLI's own line as the
    reason, so `status` shows why and the claim survives `reap`.
    """
    first = out.get("first_turn") or {}
    outcome = first.get("outcome")
    if outcome == "producing":
        print("  first    producing output after %ss" % first.get("waited"))
    elif outcome == "pending":
        print("  first    no output yet after %ss — still running; a slow start is not a "
              "failure" % first.get("waited"))
    elif outcome == "exited" and not first.get("error"):
        eprint("  %sfirst    the session exited (code %s) after %ss with no error line in its "
               "log — read %s%s" % (YEL, first.get("rc"), first.get("waited"), out.get("log"), OFF))
    if outcome != "exited" or not first.get("error"):
        return 0
    eprint("%sFIRST TURN FAILED%s — the session exited (code %s) on:\n    %s"
           % (RED, OFF, first.get("rc"), first["error"]))
    if park and leaf.get("id"):
        try:
            g.park(leaf["id"], "first turn failed: %s" % first["error"])
            # `resume` ends the park itself when it launches, so it is the whole remedy.
            eprint("%sPARKED %s%s — fix what the line above names, then `showrunner resume %s`. "
                   "The worktree is kept." % (YEL, leaf["id"], OFF, leaf["id"]))
        except Exception as exc:  # noqa: BLE001
            eprint("%sCOULD NOT PARK %s: %s%s" % (RED, leaf["id"], exc, OFF))
    return 2


def _resume_target(args, cfg, g, verb):
    """(leaf, entry) for `resume` and `relaunch`, after the seat check both must pass."""
    crawlers = campaign.load(cfg).get("crawlers", [])
    # THE CRAWLER'S NAME IS ACCEPTED TOO (#108). Every watcher message names the Crawler, so the
    # natural copy-paste was refused as "no such leaf". A leaf id is looked up first; a name that
    # is no leaf resolves through the campaign record to the leaf that Crawler was spawned for.
    named = [c for c in crawlers if c.get("crawler") == args.id and c.get("leaf")]
    if named and args.id not in {lf.get("id") for lf in g.list()}:
        leaf = g.show(named[-1]["leaf"])
    else:
        leaf = g.show(args.id)
    entries = [c for c in crawlers if c.get("leaf") == leaf["id"]]
    if not entries:
        die("no Crawler was ever spawned for %s in this campaign, so there is no session or "
            "tree to %s. `showrunner spawn %s --launch` starts one."
            % (leaf["id"], verb, leaf["id"]), code=2)
    # THE SAME SEAT CHECK AS `spawn --launch`: resuming starts a session, and a restriction
    # enforced on one sanctioned path and not the other restricts nothing.
    _me = args.session or caller_session()
    _reseat_before_dispatch(cfg, _me)
    _ok, _role, _seat, _ = dispatch.may_dispatch(cfg, _me)
    if not _ok and not args.dry_run:
        die("%s %s would START a session, and this seat may not (role %s)."
            % ("resuming" if verb == "resume" else "relaunching", leaf["id"], _role), code=3)
    return leaf, entries[-1]


def _default_resume_prompt(cfg, leaf, entry):
    return ("Continue your leaf %s from where you stopped. Your brief is %s; your uncommitted "
            "work is still in this worktree — read `git status` before doing anything else."
            % (leaf["id"], os.path.join(cfg.abspath(entry["scratch"]), "BRIEF.md")))


def _resume_report(cfg, g, leaf, entry, out, title):
    """Print what `resume` or `relaunch` did, release the Crawler's own stale locks, rebind the
    claim and give the first-turn verdict. Returns the exit code."""
    print("%s%s %s%s%s" % (BOLD, title, entry["crawler"], OFF,
                           " (dry run — nothing started)" if not out["launched"] else ""))
    print("  leaf     %s — %s (%s)" % (leaf["id"], leaf.get("title", ""), leaf.get("status")))
    print("  worktree %s" % rel(out["worktree"], cfg.root))
    for _line in out.get("provisioned") or []:
        print("  provision %s" % _line)
    print("  session  %s" % out["session"])
    print("  model    %s" % (out["model"] or "(inherited)"))
    print("  funding  %s" % (out.get("funding") or dispatch.FUNDING_INHERITED))
    if "stopped" in out:
        print("  stopped  %s" % ("yes — its live process was sent SIGTERM" if out["stopped"]
                                 else "no — it was not running"))
        print("  in flight %s" % (out.get("in_flight") or {
            "none": "none — every tool call had returned"}.get(out.get("in_flight_state"),
                                                              "unknown — transcript unreadable")))
    # ITS OWN DEAD LOCKS, released and named (#108). A Crawler that exited holding a lock left it
    # STALE; the next acquire would reclaim it, but the lead cannot tell that from `status` and
    # cleared it by hand. Matched on the holder or session it recorded, and PROVED DEAD only.
    stale = locks.LockSet(cfg).stale_held_by([entry.get("crawler"), leaf["id"],
                                              entry.get("session")])
    for lock, h in stale:
        if not out["launched"]:
            print("  lock     would release %s (STALE, held by %s, pid %s)"
                  % (lock.name, h.get("who"), h.get("pid")))
            continue
        # The Crawler is already launched: a lock that cannot be removed is reported, and the
        # resume still finishes. Removed ONLY while it is still the dead holder read above: the
        # lines printed since then are a window in which an acquirer can reclaim and take it.
        try:
            verdict, taker = lock.remove_if_stale(h)
        except locks.Unwritable as exc:
            print("  lock     NOT released %s — %s" % (lock.name, exc))
            continue
        if verdict != "removed":
            print("  lock     %s %s" % (lock.name, lock.left_alone(verdict, taker)))
            continue
        events.emit(cfg, "lock.released", {"resource": lock.name, "forced": True,
                                           "path": "resume", "held_by": h.get("who")})
        print("  lock     released %s (STALE, held by %s, pid %s)"
              % (lock.name, h.get("who"), h.get("pid")))
    if not out["launched"]:
        if leaf.get("parked"):
            print('  park     would clear "%s"%s' % (leaf.get("park_reason") or "",
                                                     G.park_watch_text(leaf.get("park_watch"))))
        print("  command  %s" % " ".join(out["cmd"][:2] + ["<prompt>"] + out["cmd"][3:]))
        return 0
    # NOT GATED ON A RECORDED PID: a claim `spawn` took for a Crawler whose session never
    # entered its tree records none, and the launched process is exactly what it lacks.
    # THE PARK ENDS HERE, in the same write: the resumed Crawler has the turn, and a park left
    # behind made it read as parked — stopped — to every surface. Before the first-turn verdict,
    # so a failed first turn's NEW park is the one that survives.
    if leaf.get("status") == "in_progress":
        cleared = g.resume_claim(leaf["id"], out["pid"])
        if cleared:
            events.emit(cfg, "leaf.unparked", {"leaf": leaf["id"], "claim_pid": out["pid"],
                                               "how": "resumed"})
            print('  unparked cleared the park "%s"%s — the resumed Crawler has the turn'
                  % (cleared["reason"], G.park_watch_text(cleared["watch"])))
    print("  pid      %s" % out["pid"])
    print("  log      %s" % out["log"])
    return _first_turn_verdict(g, leaf, out, park=leaf.get("status") == "in_progress")


def cmd_resume(args):
    """Restart a stopped Crawler's recorded session in its existing worktree (#97)."""
    if getattr(args, "launch", False):
        eprint("note: resume starts the Crawler by default, so --launch is not needed; "
               "it changes nothing here.")
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    leaf, entry = _resume_target(args, cfg, g, "resume")
    prompt = args.prompt or _default_resume_prompt(cfg, leaf, entry)
    out = dispatch.resume(cfg, entry, lanes.route(cfg, leaf), prompt,
                          dry_run=bool(args.dry_run))
    return _resume_report(cfg, g, leaf, entry, out, "Resume")


def cmd_relaunch(args):
    """Stop a live Crawler and resume its session on another funding (plan or API key)."""
    if args.funding == dispatch.FUNDING_KEY and not args.env_file:
        die("--funding key needs --env-file <path>, a file holding ANTHROPIC_API_KEY=<key> "
            "that only you can read (chmod 600)", code=2)
    if args.funding == dispatch.FUNDING_PLAN and args.env_file:
        die("--env-file goes with --funding key; plan funding reads no file", code=2)
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    leaf, entry = _resume_target(args, cfg, g, "relaunch")
    prompt = args.prompt or _default_resume_prompt(cfg, leaf, entry)
    out = dispatch.relaunch(cfg, entry, lanes.route(cfg, leaf), args.funding, args.env_file,
                            prompt=prompt, dry_run=bool(args.dry_run))
    return _resume_report(cfg, g, leaf, entry, out, "Relaunch")


def _path_args(values):
    """Every path a repeatable --path named, each value also split on commas.

    BOTH FORMS, ONE MEANING, for `add` and `edit` alike. `edit` took a single comma-separated
    value, so `edit --path a --path b` kept only b (argparse keeps the last): the leaf was
    silently re-scoped, and the layer guard then denied the Crawler every write its brief asked
    for. Paths are stored comma-joined and globs are fnmatch, which has no `{a,b}`, so a comma
    is never part of a pattern.
    """
    return [p.strip() for v in (values or []) for p in v.split(",") if p.strip()]


def cmd_edit(args):
    cfg = _cfg(args, lead=True)
    g = _graph(cfg)
    body = args.body
    if args.body_file:
        with open(args.body_file) as fh:
            body = fh.read()
    leaf = g.edit(args.id, title=args.title, body=body,
                  paths=(_path_args(args.path) or None),
                  matches=(_path_args(args.matches) or None),
                  labels=(args.label.split(",") if args.label else None),
                  add_labels=(args.add_label or []) + (
                      ["no-integrate"] if getattr(args, "no_integrate", False) else []),
                  remove_labels=(args.remove_label or []) + (
                      ["no-integrate"] if getattr(args, "integrate", False) else []))
    from . import bodyfile
    if args.body_file and args.body_file != "-" and os.path.isfile(args.body_file):
        bodyfile.record(cfg, leaf["id"], args.body_file, body)
    elif args.body is not None:
        bodyfile.forget(cfg, leaf["id"])        # the body is inline now, not from a file
    print("edited %s" % leaf["id"])
    print("  title %s" % leaf.get("title"))
    print("  body  %d chars" % len(leaf.get("body") or ""))
    print("  labels %s" % (", ".join(leaf.labels_list) or "(none)"))
    # Labels pick the LANE, so say what this leaf now matches rather than leaving the caller to
    # run `plan` to find out. An unmatched leaf falls to the default lane, which may own an
    # exclusive resource it never needed.
    _d = lanes.route(cfg, leaf)
    print("  lane   %s — %s" % (_d.get("lane"), _d.get("why")))
    if not _d.get("matched"):
        eprint("note: no lane rule matches this leaf, so it defaults to %s%s. An unmatched leaf "
               "is a missing rule, not a neutral outcome — and if that lane owns a resource, the "
               "leaf now queues for it."
               % (_d.get("lane"), (" (resource %s)" % _d.get("resource"))
                  if _d.get("resource") else ""))
    return 0


def cmd_carry(args):
    """`showrunner carry <leaf> --into <branch>`: record the branch a leaf's work was moved onto
    (#139), so `gc --online` looks for that branch's PR too. No network; refuses unless exact."""
    cfg = _cfg(args, lead=True)
    print(campaign.carry(cfg, args.id, args.into))
    return 0


def cmd_brief(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    leaf = g.show(args.id)
    data = campaign.load(cfg)
    entry = next((c for c in data.get("crawlers", []) if c.get("leaf") == leaf["id"]), None)
    if not entry:
        die("no Crawler spawned for %s yet — run `showrunner spawn %s`" % (leaf["id"], leaf["id"]),
            code=2)
    entry = dict(entry)
    entry["worktree"] = cfg.abspath(entry["worktree"])
    entry["scratch"] = cfg.abspath(entry["scratch"])
    entry["shares"] = worktree.audit_shared(cfg)
    print(brief.build(cfg, leaf, entry, lanes.route(cfg, leaf),
                      orchestrator_findings=args.finding or None))
    return 0


# --------------------------------------------------- lifecycle / integrate
def cmd_reap(args):
    cfg = _cfg(args)
    g = _graph(cfg)
    actions, warnings = campaign.reap(cfg, g, base=args.base, apply=args.apply)
    for w in warnings:
        print("%swarn%s %s" % (YEL, OFF, w))
    if not actions:
        print("nothing to reap — every claim and lock has a live owner")
        return 0
    for a in actions:
        target = a.get("leaf") or a.get("resource") or a.get("crawler")
        print("%s%-8s%s %-24s %s" % (RED, a["kind"], OFF, target, a["why"]))
        print("         → %s" % a["action"])
    if not args.apply:
        print("\n%sdry run — re-run with --apply to reclaim.%s" % (DIM, OFF))
        print("Reclaim is deliberately loud: a leaf that was claimed and abandoned is evidence "
              "about the work or the harness, and a run that quietly re-queues it three times "
              "has learned nothing.")
    return 0


def _print_follow_up(cfg):
    """How fresh this report is, and whether anything will look again.

    A crawler report says what is true at the instant it runs, and nothing on it distinguished
    a reading taken thirty seconds ago from one taken yesterday — nor told the reader whether
    walking away was safe. Both belong at the TOP, before the verdicts, because they say how
    much the verdicts below are worth.
    """
    f = harness.follow_up(cfg)
    print("%-14s %s" % ("checked", stamp(now())))
    if f["last"]:
        verdict = "" if f["waiting"] is None else (
            " · it found this orchestrator %s" % ("WAITING on dispatched work"
                                                  if f["waiting"] else "not waiting"))
        print("%-14s %s%s" % ("last re-check", stamp(f["last"]), verdict))
    if f["scheduled"]:
        # NO TIME, ON PURPOSE. The harness's watchdog fires on IDLE, and its porcelain answer
        # carries no interval — so a "next follow-up at HH:MM" here would be a number this
        # layer invented about an event it does not schedule. Naming the trigger is the true
        # statement; naming a time would be the convincing wrong one.
        print("%-14s when this orchestrator next goes idle, via %s's watchdog (it does not "
              "publish an interval, so this is a trigger, not a time)"
              % ("next re-check", f["harness"]))
    else:
        print("%s%-14s NONE SCHEDULED — %s%s" % (YEL, "next re-check", f["why"], OFF))


def cmd_reconcile(args):
    cfg = _cfg(args, lead=True)
    findings = campaign.reconcile(cfg, _graph(cfg), base=args.base)
    if args.json:
        print(json.dumps(findings, indent=2, sort_keys=True))
        return 0
    _print_follow_up(cfg)
    if not findings:
        print("no Crawlers on record")
        return 0
    # IDLE DRIFT IS SUMMARISED, NOT ENUMERATED (#66). Measured in one real campaign: 48 trees
    # carrying a harness, 42 drifted, ZERO live. Forty-two identical lines is how the one that
    # matters gets scrolled past — and the reader who learns to skim this block skims it on the
    # night a LIVE tree drifts.
    #
    # The line stays present as a count, because dropping it entirely would make "no idle drift"
    # and "idle drift not reported" the same output, which is the collapse this repo spends its
    # time removing.
    #
    # ONLY WHAT `reconcile` MARKED FOLDABLE: drifted, nothing running, and a verdict that asks
    # nothing of the lead. A parked Crawler, a tree that is the only copy and finished work
    # awaiting `integrate` keep their own lines whatever their harness says.
    idle_drift = [f for f in findings if f.get("drift_folded")]
    if idle_drift:
        findings = [f for f in findings if f not in idle_drift]
        print("%s%d idle tree(s) are harness-drifted%s — no live holder, so no gate of theirs can "
              "refuse anybody. Harmless until resumed; re-provision then. (%s)"
              % (DIM, len(idle_drift), OFF,
                 ", ".join(sorted(f["crawler"] for f in idle_drift)[:4])
                 + (" …" if len(idle_drift) > 4 else "")))

    for f in findings:
        # `MERGED — ` WITH ITS DASH, not the bare prefix. "MERGED, BUT THE TREE IS NOT CLEAN"
        # also starts with MERGED, and colouring it green would restore in the terminal exactly
        # the reassurance the sentence was written to withdraw.
        colour = RED if f["verdict"].startswith(("ABANDONED", "NEVER COMMITTED")) else (
            GRN if f["verdict"].startswith(("MERGED — ", "LIVE")) else YEL)
        print("%s%-28s%s %s" % (colour, f["crawler"], OFF, f["verdict"]))
        print("    leaf %s (%s) · branch %s%s" % (
            f["leaf"], f["leaf_status"], f["branch"], "" if f["branch_exists"] else " [gone]"))
        for o in f.get("orphans") or []:
            print("    %sprocess still running in this dead Crawler's tree%s: pid %s, %ss, %s%s"
                  % (YEL, OFF, o["pid"], o["age"], o["command"][:70],
                     "" if o["proven"] else " (not provably its own — reap will not signal it)"))
        if f.get("uncommitted_unknown"):
            print("    %sCOULD NOT READ %s — git failed there, so whether it holds uncommitted "
                  "work is UNKNOWN%s" % (YEL, f["worktree"], OFF))
        elif f["uncommitted"]:
            print("    %d uncommitted change(s) in %s — inspect before deleting anything"
                  % (len(f["uncommitted"]), f["worktree"]))
        if f["scratch_files"]:
            print("    scratch holds %d file(s): %s" % (len(f["scratch_files"]),
                                                        ", ".join(f["scratch_files"][:5])))
        if f.get("questions"):
            # Written because it had no room to ask, so this is the only place they surface.
            print("    %sQUESTIONS it decided alone%s (no room to ask) — %s/QUESTIONS.md:"
                  % (YEL, OFF, f.get("scratch")))
            for _q in f["questions"][:8]:
                print("      %s" % _q[:160])
            if len(f["questions"]) > 8:
                print("      … %d more line(s) in the file" % (len(f["questions"]) - 8))
        # THE SECOND FACT, BESIDE LIVENESS — and until now nothing printed it. `reconcile` has
        # computed `session_health` since #69 and NO caller read it: not this printer, not
        # `waiting`, not `status`. A detector built because "a live PID is not a working agent"
        # was rendering its verdict to nobody, directly beneath a green `LIVE — do not disturb`.
        #
        # ERRORED AND QUIET ARE THE WHOLE POINT, so they are the ones that print. `producing` is
        # left silent deliberately: a line on every healthy Crawler is how the one that matters
        # gets scrolled past, which is the same argument the idle-drift summary above makes.
        _h = f.get("session_health") or {}
        _dead = f.get("dead_holder")
        if _dead:
            # DEAD, SAID AS DEAD. The verdict above names what is at risk; this names why the
            # Crawler stopped and what restarts it, in the words of its own log.
            print("    %sEXITED WITHOUT CLOSING%s — leaf %s is still claimed and its Crawler's "
                  "process (pid %s) has exited. Ended: %s. %s%s restarts its session in this tree."
                  % (RED, OFF, f["leaf"], f.get("pid"), _dead.get("summary") or "no result line",
                     "Its harness is drifted too; re-provision, then " if f.get("harness") ==
                     "drifted" else "", _dead["remedy"]))
        elif _h.get("verdict") == "errored" and f.get("alive"):
            print("    %sSITTING ON AN ERROR%s — its log carries %s. The pid is alive and the "
                  "work is not moving; read %s" % (RED, OFF, ", ".join(_h.get("errors") or []),
                                                   _h.get("log")))
        elif _h.get("verdict") == "errored":
            print("    %sEXITED ON AN ERROR%s — its log carries %s, and its process is gone; read "
                  "%s" % (YEL, OFF, ", ".join(_h.get("errors") or []), _h.get("log")))
        elif _h.get("verdict") == "quiet":
            print("    %sPRODUCED NOTHING%s — %s is empty. A dispatched session that has written "
                  "no output is not the same as one working quietly, and `LIVE` above is only "
                  "about the pid." % (YEL, OFF, _h.get("log")))
        if f.get("harness_mis_certified"):
            # Retrospective and unrecoverable elsewhere: the harness verb is stateless, so once
            # a branch is merged nothing can be asked about the tree it was merged from.
            eprint("    %sMIS-CERTIFIED: a harness before game_loop #66 called this tree clean, "
                   "exit 0. Check whether this branch was ever integrated.%s" % (YEL, OFF))
    return 0


def cmd_amend(args):
    """Correct the verdict on a leaf that is already closed.

    A correction is an assertion, so it owes evidence exactly as the close did — an amended
    verdict with nothing behind it is the same wish as an unsourced 'done', and this verb exists
    precisely because the FIRST verdict was confident and wrong.
    """
    cfg = _cfg(args)
    g = _graph(cfg)
    # SAME JOIN, SAME DEFECT as the close gate had: a session standing in a worktree supplies
    # this path, so resolving it against the main checkout reads a different file of the same name.
    path, ev_root = resolve_from_caller(cfg, args.evidence)
    if not os.path.exists(path):
        die("--evidence names a path that does not exist: %s%s"
            % (args.evidence, "" if not ev_root else " (resolved against %s)" % ev_root), code=2)
    if os.path.isfile(path) and os.path.getsize(path) == 0:
        die("--evidence names an empty file: %s" % args.evidence, code=2)
    before = g.show(args.id)
    leaf = g.amend(args.id, args.premise, args.reason, rel(path, cfg.root))
    events.emit(cfg, "leaf.amended", {"leaf": args.id, "premise": args.premise,
                                      "was_outcome": before.get("outcome"),
                                      "outcome": leaf.get("outcome"),
                                      "evidence": rel(path, cfg.root)})
    print("amended %s — premise is now %r (outcome %s)"
          % (args.id, args.premise, leaf.get("outcome")))
    print("  the original close and its proof are kept; the correction is appended beneath them")
    if args.premise in ("holds", "partial"):
        eprint("\nNOTE: this corrected the RECORD and queued nothing. A verdict moving off "
               "`refuted` means real work was missed — give it its own leaf with `showrunner "
               "add`, or it exists only in this reason string.")
    return 0


def cmd_overlap(args):
    """What in-flight branches have actually changed in common (#30)."""
    cfg = _cfg(args)
    branches = args.branches
    if not branches:
        # Default to every branch the campaign knows and has not integrated: the question is
        # almost always "what is in flight right now", and making somebody type them is how a
        # check gets skipped on the day it matters.
        data = campaign.load(cfg)
        branches = [c["branch"] for c in data.get("crawlers", [])
                    if c.get("branch") and campaign.branch_exists(cfg, c["branch"])
                    and not campaign.is_merged(cfg, c["branch"], args.base)]
    if len(branches) < 2:
        print("nothing to compare — %d in-flight branch(es). This is a real answer, not an "
              "empty one: with fewer than two branches there is no cross-branch overlap to "
              "have." % len(branches))
        return 0
    result = collide.overlap(cfg, branches, base=args.base)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    if result["unresolvable"]:
        eprint("%sCOULD NOT RESOLVE%s: %s — no merge-base against %s. These were NOT compared, "
               "which is different from having no overlap."
               % (RED, OFF, ", ".join(result["unresolvable"]), result["base"]))
    if not result["overlaps"]:
        print("no overlap across %d branch(es) against %s"
              % (len(result["branches"]), result["base"]))
        return 0
    for ov in result["overlaps"]:
        print("%sOVERLAP%s  %s  <->  %s" % (YEL, OFF, ov["a"], ov["b"]))
        for f in ov["files"][:20]:
            print("    both edit %s" % f)
        for f in ov["add_add"]:
            print("    %sADD/ADD%s  %s  — both CREATE it; git cannot merge this"
                  % (RED, OFF, f))
    eprint("\nFound before dispatch this is a one-line brief change (\"extend that file, do "
           "not create it\"). Found at merge time it is a hand-reconciliation.")
    return 2 if any(o["add_add"] for o in result["overlaps"]) else 0


def cmd_snapshot(args):
    """The world as it is, in one call. JSON on stdout.

    A viewer attaching to a campaign needs the current state before the stream means anything —
    an event saying `leaf.closed` is not a picture, it is a delta against one. Today that picture
    costs four calls (`status`, `reconcile --json`, `waiting --porcelain`, `plan --json`), each
    of which opens the graph and re-reads the record separately, so a fan-out landing between
    them hands the viewer a composite of two different instants that never existed.

    WHAT THIS DOES NOT PROMISE. It is not a transaction. Nothing here freezes the graph, and a
    Crawler can close a leaf while this is being assembled — so the parts can still disagree by
    milliseconds. What it removes is the four-round-trip window and the reader's belief that
    they were looking at one moment. The `cursor` is the honest join: it names the last event
    this snapshot could have seen, so a viewer can `watch --since` that and know exactly which
    events are already reflected here rather than guessing an overlap.
    """
    cfg = _cfg(args)
    g = _graph(cfg, readonly=True)
    ready = g.ready()
    in_prog = [x for x in g.list(status=G.IN_PROGRESS) if not x.is_epic]
    findings = campaign.reconcile(cfg, g, base=args.base, record=False, live_status=False)
    # THE SAME OFFLINE RULE `gc` USES, so a leaf whose work landed through a later leaf's branch
    # reads as integrated here too. Ancestry reads only: one `merge-base --is-ancestor` per pair
    # of (finding not yet integrated, finding integrated on its own evidence). A merged PR no
    # leaf holds is `gc --online`'s question and costs a network call, so `integrated_pr` is
    # always null in a snapshot.
    campaign._integrated_via_leaf(cfg, findings)
    # NOT RECORDED: a viewer's picture is not a verdict the watchdog acted on.
    is_waiting, waiting_detail = campaign.waiting(cfg, g, base=args.base, record=False)
    _, _, unreadable = events.read(cfg, limit=1)
    backlog, _, _ = events.read(cfg)
    seq = backlog[-1]["seq"] if backlog else 0

    ls = locks.LockSet(cfg)
    resources = []
    for name in ls.names():
        for lock in ls.slot_locks(name):
            state, h = lock.state()
            resources.append({"resource": lock.name, "state": state,
                              "holder": (h or {}).get("who"), "pid": (h or {}).get("pid")})

    snap = {
        "project": cfg.project_name,
        "instance": events.instance_id(cfg),
        "cursor": events.cursor(cfg, seq),
        "at": now(),
        # A journal this cannot read is NOT an idle campaign, and a snapshot that omitted the
        # distinction would be the exact failure `watch` refuses over.
        "journal_unreadable": unreadable,
        # HOW FRESH THIS IS, AND WHETHER ANYTHING WILL LOOK AGAIN. `at` above says when the
        # snapshot was taken; a viewer also needs to know whether walking away is safe, and
        # nothing here answered that. Carries no interval on purpose — see harness.follow_up.
        "follow_up": harness.follow_up(cfg),
        "ready": [{"id": x["id"], "title": x.get("title", ""),
                   "lane": lanes.route(cfg, x)["lane"]} for x in ready],
        "in_progress": _in_progress_rows(cfg, in_prog),
        # MERGE STATE, so a viewer can tell work that landed from work waiting on review without
        # calling `reconcile`, which records. Leaves close and their PRs merge on GitHub with
        # nobody running `integrate`, so the verdict alone calls long-merged work unintegrated.
        # null is "could not tell" and never "no": `merged` is null when the branch is gone,
        # `content_in_base` (squash-merge detection) is null when git could not answer or the
        # branch changed nothing, `landed_as` (the branch's whole change landed as one commit,
        # matched by patch-id) is null when a cheaper ground already answered or git could not,
        # and `integrated_via` is null when no integrated leaf's branch carries this one's tip.
        "crawlers": [{"crawler": f["crawler"], "leaf": f["leaf"], "branch": f["branch"],
                      "verdict": f["verdict"], "alive": f["alive"], "blocked": f["blocked"],
                      "harness": f["harness"],
                      "merged": f.get("merged"),
                      "content_in_base": f.get("content_in_base"),
                      "landed_as": f.get("landed_as"),
                      "branch_exists": f.get("branch_exists"),
                      "integrated_via": f.get("integrated_via"),
                      "integrated_pr": f.get("integrated_pr"),
                      "leaf_status": f.get("leaf_status"),
                      } for f in findings],
        "resources": resources,
        # Same finding, machine-readable. A viewer showing a quiet campaign over two sessions
        # still polling is the exact picture #29 describes.
        "lingering": campaign.lingering_crawlers(cfg),
        "waiting": {"waiting": is_waiting,
                    "live": len(waiting_detail["live_crawlers"]),
                    "parked": len(waiting_detail["parked_crawlers"]),
                    "parked_leads": len(waiting_detail.get("parked_leads") or []),
                    "blocked": len(waiting_detail.get("blocked_crawlers") or [])},
    }
    print(json.dumps(snap, indent=2, sort_keys=True, default=str))
    return 0


def cmd_watch(args):
    """Replay the event journal, then follow it. One JSON object per line, on stdout.

    THE READ SIDE OF THE BOUNDARY. A viewer must never tail `.showrunner/events.jsonl` itself:
    that file's name, location and rotation are showrunner's private business, and a consumer
    that reaches past this verb is the coupling `harness.py` deleted a hardcoded rule list to
    stop having. It asks; showrunner answers.

    REPLAY FIRST, ALWAYS. A viewer that attaches to a running campaign and sees nothing until
    the next transition cannot tell a quiet orchestrator from a broken pipe — and the quiet one
    is normal, since orchestration is bursty by nature. `--since <seq>` is how a reconnecting
    viewer asks for only what it missed, which is the same question with a different starting
    point rather than a different mode.

    EVERY FRAME CARRIES ITS OWN TYPE, including the ones that are not events: `ready` marks the
    end of replay, `heartbeat` proves the stream is alive during a quiet stretch, and `bye`
    marks a clean end. A stream that simply stops is indistinguishable from one that died, so
    the absence of `bye` is the signal — never end-of-file.
    """
    cfg = _cfg(args)
    # A CURSOR NAMES ITS INSTANCE; a bare integer does not. Several showrunners in several places
    # is the shape this whole surface exists for, and `seq` counts within one journal — so a
    # viewer holding two streams could resume one from the other's position, with both values
    # integers, the comparison succeeding, and no symptom anywhere.
    since, err = events.parse_cursor(cfg, args.since)
    if err:
        die(err, code=2)
    backlog, bad, unreadable = events.read(cfg, since_seq=since, limit=args.limit)
    if unreadable:
        # NOT an empty replay. "I cannot see this campaign" and "this campaign has done nothing"
        # are different answers, and only one of them is safe to render as an idle dashboard.
        die("the event journal exists and could not be read (%s). Refusing to stream a clean "
            "empty replay over it: a viewer cannot tell that from a campaign that has done "
            "nothing, and would show an orchestrator mid-fan-out as idle."
            % events.path_for(cfg), code=2)
    for ev in backlog:
        print(json.dumps(ev, sort_keys=True), flush=True)
    seq = backlog[-1]["seq"] if backlog else (since or 0)
    # A torn or corrupt line is REPORTED rather than skipped: a viewer that silently drops them
    # shows a campaign with holes in it and calls that the truth.
    print(json.dumps({"type": "ready", "replayed": len(backlog), "unparseable": bad,
                      "seq": seq, "cursor": events.cursor(cfg, seq),
                      "instance": events.instance_id(cfg),
                      "project": cfg.project_name}, sort_keys=True), flush=True)
    if not args.follow:
        return 0

    import time
    last_beat = 0.0
    try:
        while True:
            fresh, bad, unreadable = events.read(cfg, since_seq=seq)
            for ev in fresh:
                print(json.dumps(ev, sort_keys=True), flush=True)
                seq = max(seq, ev.get("seq", seq))
            nowt = time.time()
            if nowt - last_beat >= args.heartbeat:
                last_beat = nowt
                # The journal is SPARSE by design — it records decisions, and an orchestrator can
                # spend twenty minutes integrating without making one. A view built on the journal
                # alone freezes exactly when the work is hardest, which is when somebody is most
                # likely to be watching it. The heartbeat carries the cheap live counters so the
                # picture keeps moving without inventing events that did not happen.
                # `unreadable` rides every heartbeat rather than only the attach: a journal
                # can become unreadable long after a viewer connected, and the stream would
                # otherwise go quiet in exactly the way a finished campaign does.
                print(json.dumps({"type": "heartbeat", "ts": int(nowt), "seq": seq,
                                  "cursor": events.cursor(cfg, seq),
                                  "dropped": events.dropped(),
                                  "unreadable": unreadable,
                                  "unparseable": bad}, sort_keys=True), flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print(json.dumps({"type": "bye", "seq": seq, "reason": "interrupted"}, sort_keys=True),
              flush=True)
        return 0


def cmd_waiting(args):
    cfg = _cfg(args)
    is_waiting, detail = campaign.waiting(cfg, _graph(cfg, readonly=True), base=args.base,
                                           record=not getattr(args, "no_record", False))
    # --follow BLOCKS WHILE THE ANSWER IS "waiting", then answers exactly as a single call would.
    # An orchestrator with nothing left but its Crawlers runs it in the background: the harness
    # re-invokes the session when it exits, whether the Crawler closed, died, or stopped working.
    # That does not depend on the chat wake landing, nor on a watchdog that checks once per
    # turn-end and then goes quiet for as long as the answer is "waiting".
    while (getattr(args, "follow", False) and is_waiting
           and not (detail.get("blocked_crawlers") or detail.get("stalled_crawlers"))):
        time.sleep(max(5, args.interval))
        is_waiting, detail = campaign.waiting(cfg, _graph(cfg, readonly=True), base=args.base,
                                           record=not getattr(args, "no_record", False))
    if args.porcelain:
        # The porcelain branch returns through the same three-code path below, so a structured
        # consumer and a prose one cannot disagree about the verdict.
        print(json.dumps(detail, indent=2, sort_keys=True))
    else:
        if is_waiting:
            print("WAITING on %d live and %d parked Crawler(s) and %d watched lead park(s):"
                  % (len(detail["live_crawlers"]), len(detail["parked_crawlers"]),
                     len(detail.get("parked_leads") or [])))
            for c in detail["live_crawlers"]:
                print("  live   %s (%s)" % (c["crawler"], c["leaf"]))
            for c in detail["parked_crawlers"]:
                print("  parked %s (%s) — %s" % (c["crawler"], c["leaf"], c["why"]))
            for c in detail.get("parked_leads") or []:
                print("  lead   %s (%s) — %s" % (c["leaf"], c["reason"], c["why"]))
        else:
            print("not waiting — no dispatched work has a live owner or an explicit park, and no "
                  "lead park has a live watcher")
        # PRINTED ON BOTH BRANCHES: a lead park that does not count is why the watchdog still
        # rings, and the lead who parked it believes it is waiting.
        for c in detail.get("unwatched_leads") or []:
            print("UNWATCHED %s (%s) — does not count as waiting: %s"
                  % (c["leaf"], c["reason"], c["why"]))
        # PRINTED ON BOTH BRANCHES, because a blocked Crawler is the reason this can say NOT
        # waiting while Crawlers are alive, and a verdict whose cause is invisible is one the
        # reader argues with. These are the sessions somebody has to go and prompt.
        for c in detail.get("blocked_crawlers") or []:
            # ON STDOUT AS WELL AS STDERR, because this line is the FINDING and the finding must
            # not depend on which stream a caller happened to capture. It stays on stderr too:
            # a human reading a terminal sees it in the same place as before, and the colour is
            # only worth carrying there.
            # AN EXITED ONE IS NOT CALLED ALIVE: only a stand-down is blocked with no process,
            # and a message to it reaches nobody.
            tail = ("Stood down and its process has exited; a message reaches nobody — %s or "
                    "close the leaf." % dispatch.resume_command(c["leaf"])
                    if c.get("alive") is False else
                    "Alive and doing nothing; it needs a message, not time.")
            print("BLOCKED %s (%s) — %s. %s" % (c["crawler"], c["leaf"], c["why"], tail))
            eprint("  %sBLOCKED%s %s (%s) — %s. %s" % (YEL, OFF, c["crawler"], c["leaf"],
                                                        c["why"], tail))

    # THREE STATES, NOT TWO (#35). This returned 0 for waiting and 1 for everything else, so a
    # blocked Crawler — counted as neither waiting nor parked — produced the SAME code as an
    # ordinary quiet campaign. A consumer writing `waiting || exit 0`, which is the natural way
    # to mean "if it cannot tell, do not act", then allowed in exactly the case it was built for.
    # That happened: a real stop gate, written against this verb, never fired once.
    #
    # 3 is chosen so the wrong reading becomes LOUD rather than staying quiet: a caller that
    # treats non-zero as "no" now gets a different number for the case it must not miss, and one
    # that only knew 0/1 sees an unexpected code instead of a false negative.
    for c in detail.get("stalled_crawlers") or []:
        msg = ("STALLED %s (%s) — %s. Alive with a frozen transcript; prompt it, and do NOT "
               "reap it — its process may hold the only copy of the work." % (
                   c["crawler"], c["leaf"], c["why"]))
        if not args.porcelain:
            print(msg)
        eprint("  %s%s%s" % (RED, msg, OFF))
    if detail.get("blocked_crawlers") or detail.get("stalled_crawlers"):
        return 3
    return 0 if is_waiting else 1


def cmd_baseline(args):
    cfg = _cfg(args)
    if not (cfg.get("checks") or []):
        die("no checks configured — a baseline of nothing proves nothing", code=2)
    stub = gates.unconfigured_checks(cfg)
    if stub:
        die("check(s) %s cannot fail, so a baseline of them proves nothing — the same refusal "
            "as no checks at all, and for the same reason. `init` ships a placeholder command; "
            "until it is replaced, `integrate` re-runs it after every merge and reports passing "
            "while measuring nothing. Point it at your real test command in .showrunner/"
            "config.json." % ", ".join(stub), code=2)
    data = gates.record_baseline(cfg)
    print("recorded baseline at %s" % rel(cfg.baseline_path, cfg.root))
    for c in data["checks"]:
        print("  %-16s rc=%-3s %d failure line(s) [%s]" % (c["name"], c["rc"], len(c["failures"]),
                                                           c["resolution"]))
    print("%sThe criterion from here is NO NEW FAILURES versus this, never 'all green' — a repo "
          "with pre-existing failures cannot satisfy 'all green', so that gate gets switched off "
          "on contact with a real codebase.%s" % (DIM, OFF))
    return 0


def cmd_check(args):
    cfg = _cfg(args)
    current = gates.run_checks(cfg)

    # VALIDITY IS A PRECONDITION, NOT A FINDING (#41). A run that could not reach the world did
    # not measure anything, so its failure count carries no information — and comparing it would
    # produce a confident, detailed verdict about code that was never exercised. Exit 3, its own
    # code, because folding it into 2 ("new failures") is exactly the substitution this gate
    # exists to refuse: the same number for "your code broke" and "nothing was measured".
    valid, void_report = gates.validity(cfg, current)
    if not valid:
        for line in void_report:
            eprint(line)
        eprint("VOID — nothing was compared. Exit 3, distinct from 2 (new failures) so a caller "
               "that treats non-zero as 'the code is bad' gets a code it did not map rather than "
               "a wrong answer it will believe.")
        return 3

    ok, report = gates.compare_to_baseline(cfg, current, gates.load_baseline(cfg))
    for line in report:
        print(line)
    if ok is None:
        return 1
    return 0 if ok else 2


def cmd_integrate(args):
    cfg = _cfg(args, lead=True)
    accepts = list(getattr(args, "accepts", None) or [])
    if getattr(args, "accepts_file", None):
        from . import copyphrases
        try:
            accepts += copyphrases.read_accepts_file(args.accepts_file)
        except OSError as e:
            die("--accepts-file %s could not be read: %s" % (args.accepts_file, e), code=2)
    results, ok = campaign.integrate(cfg, _graph(cfg), base=args.base, only=args.only or None,
                                     dry_run=args.dry_run, accepts=accepts)
    if not results:
        # Only reachable unfiltered: under --only an unmatched value refuses and every matched
        # entry comes back as a row, so this whole-campaign sentence is never said about a filter.
        print("nothing to integrate — no closed Crawler branch is unmerged")
        return 0
    for r in results:
        colour = (GRN if r["status"] in ("integrated", "would-merge") else
                  YEL if r["status"] == "skipped" else RED)
        print("%s%-12s%s %s (%s)" % (colour, r["status"], OFF, r["branch"], r["crawler"]))
        for line in r.get("report") or []:
            print("    %s" % line)
        if r.get("detail"):
            print("    %s" % r["detail"].replace("\n", "\n    "))
        if r.get("next"):
            print("    NEXT: %s" % r["next"])
        if r.get("note"):
            print("    %s%s%s" % (YEL, r["note"], OFF))
        for a in r.get("accepted_copy") or ():
            # LOUD, like close's other overrides: a waiver is a decision somebody will read back.
            print("    %sCOPY PHRASE ACCEPTED: %r — %s%s" % (RED, a["phrase"], a["reason"], OFF))
    matched = [(r["crawler"], r["matches"]) for r in results
               if r["status"] == "integrated" and r.get("matches")]
    if matched:
        print("--matches at close: %s" % ", ".join("%s %s" % m for m in matched))
    if not ok:
        held = [r for r in results if r["status"].startswith("galley-")]
        if held:
            eprint("\nHELD BY GALLEY: %d branch(es) were not merged because their newest round "
                   "is not clear or could not be read. The others were judged on their own."
                   % len(held))
        copy = [r for r in results if r["status"] in ("copy-phrase", "could-not-scan")]
        if copy:
            eprint("\nHELD FOR A COPY PHRASE: %d branch(es) were not merged because a handback "
                   "or commit message says something was copied, or could not be read. The "
                   "others were judged on their own." % len(copy))
        # A never-integrated row is reported above with its own reason; it stops nothing.
        others = [r for r in results if r["status"] not in (
            "integrated", "would-merge", "skipped", "never-integrated", "copy-phrase",
            "could-not-scan")
            and not r["status"].startswith("galley-")]
        if others or not (held or copy):
            eprint("\nSTOPPED on the first failure rather than stacking branches onto a broken "
                   "trunk. A branch is integrated only when the checks pass on the MERGED result.")
        return 2
    integrated = [r for r in results if r["status"] == "integrated"]

    # THE TREE GOES WHEN THE WORK LANDS (#75), which is the moment it becomes provably
    # redundant: the branch is merged, so every commit survives, and `spawn` can recreate the
    # tree from it. Nothing removed one before — one reported checkout carried 178 trees and
    # 133 GB, of which ONE belonged to a live Crawler, and the cost that hurt was an AV suite
    # rescanning a duplicated monorepo at ~64% CPU on a machine reported as "running slow".
    #
    # AND EVERY BRIEF ALREADY PROMISED IT. brief.py tells each Crawler its tree is deleted once
    # the work integrates — the justification for the whole scratch-dir discipline. Leaving the
    # trees made that sentence false, so the rule survived on an argument that did not hold.
    #
    # Dirty, unknown and unmerged trees are held back and REPORTED, never removed; `reclaimable`
    # owns that discrimination. `--keep-trees` skips this entirely.
    if integrated and not getattr(args, "keep_trees", False):
        take, held = campaign.reclaimable(cfg, _graph(cfg), base=args.base)
        if take or held:
            print("\n%sWorktrees%s" % (BOLD, OFF))
            removed, failed = _remove_reclaimed(cfg, take)
            _report_reclaim(removed, held, True, failed)

    if integrated:
        print("%sThese merges auto-committed, so no provenance declaration was needed: the "
              "harness's commit gate matches `git commit`, which a clean merge never runs. "
              "Declare only when you commit a resolution yourself.%s" % (DIM, OFF))
        proofs = [r["merged_proof"] for r in integrated if r.get("merged_proof")]
        if proofs:
            print("\n%sChecks on the MERGED result, written out so they can be cited:%s" % (BOLD, OFF))
            # SAY WHETHER THE EVIDENCE WILL TRAVEL. The integration record now names the
            # artifact, which closes the "which file proves this leaf" question for anyone
            # standing where the files are. It does not make the file survive a clone: consumers
            # gitignore these — reasonably, they are large and local — and then the record
            # arrives on another machine reading as a completed, proved leaf with nothing behind
            # it. Silent in the direction that matters, so it is said at the moment it is true.
            for p_ in proofs:
                tracked = campaign._is_tracked(cfg, p_)
                mark = ("" if tracked else
                        "   — LOCAL ONLY: git does not carry this, so the record will outlive it "
                        "on any other machine" if tracked is False else
                        "   — cannot tell whether git carries this")
                print("  %s%s" % (rel(p_, cfg.root), mark))
            print("%sA fix proved on a branch does NOT transfer: the harness scopes a proved fix "
                  "to the session that proved it, so a Crawler's proof cannot satisfy your "
                  "handback — by design. Branch-green is not trunk-green. If a leaf claimed a "
                  "fix, exercise that fix's own consumer against the merged trunk and prove it "
                  "here.%s" % (DIM, OFF))
    return 0


def cmd_integration_commit(args):
    cfg = _cfg(args)
    data = campaign.load(cfg)
    entries = []
    for name in args.crawler or []:
        entry = next((c for c in data.get("crawlers", [])
                      if c.get("crawler") == name or c.get("leaf") == name), None)
        if not entry:
            die("no Crawler on record named %r" % name, code=2)
        entries.append({"crawler": entry["crawler"], "branch": entry["branch"]})
    for br in args.branch or []:
        entries.append({"crawler": br, "branch": br})
    if not entries:
        die("name at least one --crawler or --branch whose work this commit lands", code=2)

    decl = gates.declare_integration(cfg, entries, base=args.base)
    print("declared %s" % rel(decl["path"], cfg.root))
    print("  crawlers: %s" % ", ".join(sorted(decl["crawlers"])))
    print("  expected %d file(s) from the merged Crawlers; %d staged"
          % (len(decl["expected_files"]), len(decl["staged_files"])))
    if decl["unexplained"]:
        eprint("%sUNEXPLAINED: %d staged file(s) no named Crawler ever touched:%s"
               % (RED, len(decl["unexplained"]), OFF))
        for p in decl["unexplained"][:20]:
            eprint("  %s" % p)
        eprint("This is the real orchestration failure the single-agent provenance check cannot "
               "see: not 'you didn't edit these' (you never do), but 'nobody did'.")
        return 2
    print("  %sok — every staged file is accounted for by a named Crawler%s" % (GRN, OFF))
    print("  trailer: %s" % gates.trailer(decl))

    att = gates.attribution(cfg, entries)
    if att:
        print("\n%sDeclare it to the harness so its provenance check asks the better question:%s"
              % (BOLD, OFF))
        print("  %s" % att["command"])
        print("  %sWHEN: %s%s" % (DIM, att["when"], OFF))
        print("  %sORDER: %s%s" % (DIM, att["order"], OFF))
    return 0


# ------------------------------------------------------------------ guide
# ONE STATEMENT PER VERB, AND IT IS THE PARSER. `purpose` is the `help=` given to `add_parser` and
# `flags` are the arguments that parser declares, so neither can drift from what the CLI accepts.
# Only `when` and `example` have no home in argparse, so they sit on the line after each
# `add_parser` call, where a verb added without them is visible in review and fails the suite.
GUIDE_SCHEMA = 1

# THE INDEX IS WHAT A SESSION IS HANDED AT EVERY START AND COMPACTION, so it is the guide cut to
# one line per verb and to the verbs the reader at that moment can use. The audience is the SEAT,
# not a role name: role names are whatever an operator wrote in roles.json, while every session
# resolves to a seat. A Crawler reads the worker index; an orchestrator or a solo session, which
# runs everything itself, reads the lead index. ONE RULE for a verb with no natural owner: the
# lead index lists every verb a person runs, and the worker index lists only verbs marked
# `worker=True` where they are declared. A verb registered as a hook and never typed is marked
# `hook=True` and listed in neither.
GUIDE_INDEX_ROLES = ("worker", "lead")
# The ceiling the suite holds every index under, in characters because no tokenizer ships here.
# English prose with code runs about four characters a token, so this is roughly 1.2k tokens.
GUIDE_INDEX_CEILING = 4800


def _guide(parser, when, example, hook=False, worker=False):
    """Attach the guide fields argparse has no slot for. Returns the parser.

    `hook` marks a verb that only a hook runs; `worker` puts a verb in the worker index.
    """
    parser._sr_guide = {"when": when, "example": example, "hook": hook, "worker": worker}
    return parser


def _verb_nodes(parser):
    """Every verb a caller can run, as (name, purpose, subparser), in declaration order.

    A verb that only groups others (`lock`, `role`, ...) is not listed itself; its sub-verbs are,
    as "lock run" and so on, because those are the commands that do something.
    """
    out = []

    def walk(node, path):
        subs = getattr(node, "_subparsers", None)
        for action in (subs._group_actions if subs else []):
            helps = {c.dest: c.help for c in getattr(action, "_choices_actions", [])}
            for name, sub in getattr(action, "choices", {}).items():
                here = "%s %s" % (path, name) if path else name
                if getattr(sub, "_subparsers", None):
                    walk(sub, here)
                else:
                    out.append((here, helps.get(name), sub))

    walk(parser, "")
    return out


def _guide_flags(node):
    """The arguments one verb declares, positionals included as `<name>`."""
    flags = []
    for a in node._actions:
        if isinstance(a, argparse._HelpAction):
            continue
        if a.option_strings:
            flag = ", ".join(a.option_strings)
        else:
            flag = "<%s>" % (a.metavar or a.dest)
        default = a.default
        if default is argparse.SUPPRESS:
            default = None
        elif not isinstance(default, (str, int, float, bool, list, type(None))):
            default = str(default)
        flags.append({"flag": flag, "help": a.help, "default": default})
    return flags


def guide_entries(parser):
    """The guide, one entry per verb, read off the parser it describes."""
    entries = []
    for verb, purpose, node in _verb_nodes(parser):
        extra = getattr(node, "_sr_guide", None) or {}
        hook = bool(extra.get("hook"))
        roles_ = [] if hook else (["worker", "lead"] if extra.get("worker") else ["lead"])
        entries.append({"verb": verb, "purpose": purpose, "when": extra.get("when"),
                        "example": extra.get("example"), "hook": hook, "roles": roles_,
                        "flags": _guide_flags(node)})
    return entries


def _index_purpose(purpose):
    """The purpose up to its first clause break: the line names the verb, the guide explains it."""
    text = purpose or ""
    cut = len(text)
    for mark, keep in ((". ", 0), ("; ", 0), (" — ", 0), ("? ", 1)):
        at = text.find(mark)
        if at != -1:
            cut = min(cut, at + keep)
    return text[:cut]


def guide_index(role=None, sr="showrunner"):
    """The tools index for `role` (None: every verb a person runs), as a list of lines.

    Reads the parser and nothing else, so it needs no config and cannot fail on a broken project.
    """
    parser = build_parser()
    entries = [e for e in guide_entries(parser) if not e["hook"]]
    if role:
        entries = [e for e in entries if role in e["roles"]]
    who = {"worker": "the worker index, for a Crawler",
           "lead": "the lead index, for an orchestrator or solo session",
           None: "every verb a person runs"}[role]
    out = ["showrunner tools — %s (`%s guide <verb>` says when to use one, with an example):"
           % (who, sr)]
    width = max(len(e["verb"]) for e in entries)
    for e in entries:
        out.append("  %-*s  %s" % (width, e["verb"], _index_purpose(e["purpose"])))
    return out


def cmd_guide(args):
    """`showrunner guide` — which verb fits, when to use it, and an example of each.

    NO CONFIG IS LOADED and nothing is written: the guide describes the CLI, not a project, so it
    answers the same in a repo with no `.showrunner/` and outside any repo at all.
    """
    want = " ".join(args.verb or [])
    if args.index:
        if want or args.json:
            die("guide: --index lists every verb in one line each; it takes no verb and no "
                "--json. `showrunner guide --json` has the same entries as data.", code=64)
        for line in guide_index(args.role):
            print(line)
        return 0
    parser, _ = parse(["guide"])
    entries = guide_entries(parser)
    if args.role:
        entries = [e for e in entries if args.role in e["roles"]]
    if want:
        entries = [e for e in entries if e["verb"] == want or e["verb"].startswith(want + " ")]
        if not entries:
            die("guide: no verb %r. `showrunner guide` lists every verb." % want, code=64)
    if args.json:
        # `index: true` says this build has `guide --index` and that its `whoami` hands the
        # session the tools (its seat's short list and a pointer here), so a host that prints its
        # own copy for older builds can stop without parsing text.
        print(json.dumps({"schema": GUIDE_SCHEMA, "version": pin.as_json().get("sha"),
                          "index": True, "verbs": entries}, indent=2))
        return 0
    for e in entries:
        print("%s%s%s — %s" % (BOLD, e["verb"], OFF, e["purpose"]))
        print("    when: %s" % e["when"])
        print("    e.g.  %s" % e["example"])
        if want:
            for f in e["flags"]:
                print(("    %-24s %s" % (f["flag"], f["help"] or "")).rstrip())
    if not want:
        print("\n%s`showrunner guide <verb>` for one entry with its flags; `showrunner <verb> "
              "--help` for the full help; --json for the same as data.%s" % (DIM, OFF))
    return 0


# ------------------------------------------------------------------ parser
def build_parser():
    p = argparse.ArgumentParser(prog="showrunner", description=__doc__)
    p.add_argument("--version", action=_LazyVersion, nargs=0,
                   help="show the version AND what commit names this code; add --json for "
                        "one machine-readable object")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("init", help="write .showrunner/config.json and the worktree root")
    _guide(s, "Run in a repo with no .showrunner/ yet, to write the config and worktree root "
              "every other verb reads.",
              "showrunner init")
    s.add_argument("--force", action="store_true")
    s.add_argument("--local", action="store_true",
                   help="register hooks in .claude/settings.local.json (UNTRACKED) rather than "
                        "settings.json — for a repo that keeps showrunner out of its history")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("doctor", help="validate config; refuses configurations that degrade silently")
    _guide(s, "Run after installing or changing config, or when a verb refuses, to learn whether "
              "this install would degrade silently and what fixes it.",
              "showrunner doctor")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("status", help="the campaign at a glance")
    _guide(s, "Run to see the campaign at a glance, its leaves by state with their claims and "
              "Crawlers, before deciding what to do next.",
              "showrunner status", worker=True)
    s.add_argument("--json", action="store_true",
                   help='print {"ready", "in_progress", "crawlers"}; each Crawler carries its '
                        'state, session, pid, live and funding fields')
    s.set_defaults(func=cmd_status)

    # graph
    s = sub.add_parser("add", help="add a leaf")
    _guide(s, "Use while decomposing work into the leaf graph, a leaf per unit a Crawler can "
              "finish and prove on its own, with --matches naming code it must share rather than "
              "copy.",
              "showrunner add 'Fix the login redirect' --id login-redirect --path 'lib/auth/**'")
    s.add_argument("title")
    s.add_argument("--id")
    s.add_argument("--body")
    s.add_argument("--body-file")
    s.add_argument("--kind", default="task", choices=["task", "epic"])
    s.add_argument("--label", action="append")
    s.add_argument("--path", action="append",
                   help="a path glob this leaf touches; repeat the flag or separate with commas")
    s.add_argument("--matches", action="append",
                   help="a symbol or path this leaf must SHARE CODE with (not copy); repeat the "
                        "flag or separate with commas. The brief states it and close checks it "
                        "against the diff, text-level and approximate")
    s.add_argument("--after", action="append", help="leaf id that must close first")
    s.add_argument("--no-integrate", action="store_true",
                   help="this leaf's branch is NEVER integrated (an A/B evaluation arm): live "
                        "overlap checks pass any pair that includes it, and `integrate` refuses it")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("dep", help="declare that CHILD is blocked by PARENT")
    _guide(s, "Use when a leaf cannot start until another closes, so ready stops offering it; "
              "--remove takes back an edge added on a wrong reason.",
              "showrunner dep login-tests login-redirect")
    s.add_argument("child")
    s.add_argument("parent")
    s.add_argument("--remove", action="store_true",
                   help="remove the edge instead of adding it. An edge added on a reason that "
                        "does not survive scrutiny had no way back: `edit` takes title, body, "
                        "paths and labels but not dependencies, and a wrong parent HIDES the "
                        "leaf, because `ready` means unblocked.")
    s.set_defaults(func=cmd_dep)

    s = sub.add_parser("list", help="list leaves")
    _guide(s, "Use to list leaves, optionally by status, when you need more than the ready set.",
              "showrunner list --status open --json")
    s.add_argument("--status")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("edit", help="correct a leaf's title, body or paths (the body IS the brief)")
    _guide(s, "Use to correct an open leaf's title, body, paths or labels before it is spawned, "
              "because the body becomes the Crawler's brief.",
              "showrunner edit login-redirect --add-label backend")
    s.add_argument("id")
    s.add_argument("--title")
    s.add_argument("--body")
    s.add_argument("--body-file")
    s.add_argument("--path", action="append",
                   help="REPLACE the leaf's paths; repeat the flag or separate with commas")
    s.add_argument("--matches", action="append",
                   help="REPLACE the leaf's --matches values; repeat the flag or separate with "
                        "commas")
    s.add_argument("--label", help="REPLACE the label set (comma-separated). Labels pick the "
                                   "lane, so a typo queues the leaf against the default lane's "
                                   "resource")
    s.add_argument("--add-label", action="append", help="add one label, keeping the rest")
    s.add_argument("--remove-label", action="append",
                   help="remove one label; REFUSES if the leaf does not carry it")
    _ni = s.add_mutually_exclusive_group()
    _ni.add_argument("--no-integrate", action="store_true",
                     help="mark this leaf's branch as never integrated (an A/B evaluation arm)")
    _ni.add_argument("--integrate", action="store_true",
                     help="clear --no-integrate: the branch is integrated after all")
    s.set_defaults(func=cmd_edit)

    s = sub.add_parser("carry", help="record the branch a leaf's work was merged, cherry-picked or "
                                     "rebased onto, so `gc --online` finds that branch's PR")
    _guide(s, "Use after moving a leaf's commits onto a differently named ticket branch whose PR "
              "will land instead of the leaf's own branch; refused unless the work is on it exactly.",
              "showrunner carry login-redirect --into ticket-412")
    s.add_argument("id", help="the leaf whose work was moved")
    s.add_argument("--into", required=True, metavar="BRANCH",
                   help="the local branch now carrying it: its tip an ancestor of BRANCH, or every "
                        "commit patch-id-equal to one on BRANCH")
    s.set_defaults(func=cmd_carry)

    s = sub.add_parser("show", help="show one leaf")
    _guide(s, "Use to read a leaf in full, including the base its worktree was actually cut from "
              "once it has been spawned.",
              "showrunner show login-redirect", worker=True)
    s.add_argument("id")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("ready", help="unblocked, unclaimed work — the only discovery entrypoint")
    _guide(s, "Use to discover work: it lists only leaves that are unblocked and unclaimed, and "
              "nothing else is meant to be read for that.",
              "showrunner ready --json")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_ready)

    s = sub.add_parser("claim", help="claim a leaf (records owner liveness)")
    _guide(s, "Use to take a leaf before working it, so its owner's liveness is recorded; --next "
              "atomically takes whichever ready leaf is free.",
              "showrunner claim --next")
    s.add_argument("id", nargs="?")
    s.add_argument("--next", action="store_true",
                   help="atomically take ANY ready leaf; exit 1 when none is free. Safe for "
                        "several orchestrators at once — losing a race means a sibling got "
                        "there first, which is the system working")
    s.add_argument("--actor", default="crawler")
    s.add_argument("--pid", type=int)
    s.add_argument("--tree")
    s.add_argument("--session")
    s.set_defaults(func=cmd_claim)

    s = sub.add_parser("release", help="release a claim back to ready")
    _guide(s, "Use to hand a claimed leaf back to ready when you are giving up on it, saying "
              "why.",
              "showrunner release login-redirect --reason 'blocked on credentials'", worker=True)
    s.add_argument("id")
    s.add_argument("--reason")
    s.set_defaults(func=cmd_release)

    s = sub.add_parser("park", help="pause a claim (usage limit) — it survives the reaper")
    _guide(s, "Use to pause a claim you will come back to, such as at a usage limit, so the "
              "reaper does not take it back.",
              "showrunner park login-redirect --reason 'usage limit; resuming after the reset'",
              worker=True)
    s.add_argument("id")
    s.add_argument("--reason", required=True)
    s.add_argument("--watcher-pid", type=int,
                   help="the background process this leaf waits on: a lead's `git ls-remote` "
                        "loop, or a Crawler's own waiter. The park counts as waiting only while "
                        "that pid is alive and is the same process (pid + start time)")
    s.add_argument("--until", metavar="WHEN",
                   help="for a leaf the lead claimed itself, waiting on a scheduled slot: count "
                        "the park only until WHEN (30m / 2h / 7d / 2026-09-30[T17:00] / epoch "
                        "seconds). Bounded by config park.until_max_sec; a bare small number is "
                        "refused. With --watcher-pid, both must hold")
    s.set_defaults(func=cmd_park)

    s = sub.add_parser("unpark", help="resume a parked claim under a new owner")
    _guide(s, "Use when resuming a parked leaf, to put its claim under the new owner.",
              "showrunner unpark login-redirect")
    s.add_argument("id")
    s.set_defaults(func=cmd_unpark)

    s = sub.add_parser("close", help="the proof-of-done gate")
    _guide(s, "Use to finish a leaf through the proof-of-done gate, naming an artifact newer "
              "than the claim and the premise verdict, or closing it refuted or unreachable with "
              "evidence; a leaf added with --matches must also share code with each value, or "
              "say why in --matches-waived.",
              "showrunner close login-redirect --proof test/run.py --premise holds "
              "--premise-read lib/auth/redirect.py --reason 'the redirect keeps the query "
              "string'", worker=True)
    s.add_argument("--leave-children", action="store_true",
                   help="close although children in the campaign you lead have not reached "
                        "your branch (refused without this; loud with it)")
    s.add_argument("id")
    s.add_argument("--proof")
    s.add_argument("--reason")
    s.add_argument("--refuted", action="store_true", help="the premise did not hold (a SUCCESS)")
    s.add_argument("--unreachable", action="store_true",
                   help="the premise HELD and nothing reaches the code — a third outcome, not a "
                        "kind of refuted. Needs --evidence naming the allowlist, caller or "
                        "enumeration that shows the gap")
    s.add_argument("--evidence", help="the file that refutes the premise")
    s.add_argument("--premise", choices=list(gates.PREMISE_VERDICTS))
    s.add_argument("--premise-read", help="the real file you checked the premise against")
    s.add_argument("--stale-proof-reason", help="why an artifact older than the claim is the proof")
    s.add_argument("--matches-waived",
                   help="close although the leaf's shared-code check (set at add) found "
                        "nothing: how the code is shared, or why it must not be. Recorded "
                        "on the close and printed")
    s.set_defaults(func=cmd_close)

    s = sub.add_parser("stop-gate", help="refuse a turn-end while YOUR claimed leaf is open")
    _guide(s, "Wire as a Stop hook so a session cannot end its turn while the leaf it claimed is "
              "still open.",
              "showrunner stop-gate --leaf login-redirect", hook=True)
    s.add_argument("--leaf", help="the leaf this caller holds; exact, and what spawn bakes in")
    s.add_argument("--tree", help="the caller's tree, matched against claim_tree "
                                  "(default: $GAME_LOOP_REPO, then cwd)")
    s.set_defaults(func=cmd_stop_gate)

    s = sub.add_parser("design", help="a leaf's design note: the lead's ack, and the read-only "
                                      "question a tool asks before a Crawler's product writes")
    dsub = s.add_subparsers(dest="designcmd", required=True)
    d = dsub.add_parser("ack", help="record the lead's ack of a leaf's design note (lead's seat "
                                    "only; records who, when and the note's sha256)")
    _guide(d, "Use from the lead's seat once you have read a Crawler's design note and agree "
              "with it; editing the note afterwards withdraws the ack.",
           "showrunner design ack login-redirect --who lead")
    d.add_argument("leaf")
    d.add_argument("--who", help="who is acking, recorded on the ack (default: lead)")
    d.add_argument("--session", help="the calling session, for the seat check")
    d.set_defaults(func=cmd_design_ack)
    d = dsub.add_parser("unack", help="withdraw the lead's ack of a leaf's design note "
                                      "(lead's seat only)")
    _guide(d, "Use from the lead's seat to withdraw an ack you gave, so the Crawler's gated "
              "writes stop until you ack again.",
           "showrunner design unack login-redirect")
    d.add_argument("leaf")
    d.add_argument("--who", help="who is withdrawing it, recorded on the event")
    d.add_argument("--session", help="the calling session, for the seat check")
    d.set_defaults(func=cmd_design_unack)
    d = dsub.add_parser("status", help="read-only: is the design acked for the leaf owning this "
                                       "tree? yes 0, no 1, none 3, unknown 4")
    _guide(d, "Ask before a Crawler's write under product paths: yes means acked and unchanged; "
              "a gate refuses on no and unknown and lets none through.",
           "showrunner design status --tree . --json", worker=True)
    d.add_argument("--tree", help="the tree to answer for (default: $GAME_LOOP_REPO, then cwd)")
    d.add_argument("--json", action="store_true",
                   help='print {"answer", "leaf", "note", "why"}; the JSON is the contract')
    d.set_defaults(func=cmd_design_status)

    # locks
    s = sub.add_parser("lease", help="worktree leases — one session per tree")
    esub = s.add_subparsers(dest="leasecmd")
    t = esub.add_parser("status", help="what holds each worktree, and on what evidence")
    _guide(t, "Use when a tree looks taken, to see which session holds each worktree and the "
              "evidence behind each liveness claim.",
              "showrunner lease status", worker=True)
    t.add_argument("tree", nargs="?")
    t.set_defaults(func=cmd_lease_status)

    s = sub.add_parser("worktree", help="the tree a session is standing in")
    wsub = s.add_subparsers(dest="worktreecmd")
    t = wsub.add_parser("enter", help="SessionStart: take this tree's lease, or report who holds it")
    _guide(t, "Wire as a SessionStart hook so a session takes its tree's lease or learns who "
              "holds it; it never blocks startup.",
              "showrunner worktree enter", hook=True)
    t.add_argument("--session", help="the Claude Code session id (hooks supply it on stdin)")
    t.add_argument("--path", help="the tree to consider; defaults to the cwd")
    t.add_argument("--holder", help="a name for the holder; defaults to 'interactive'")
    t.set_defaults(func=cmd_worktree_enter)

    t = wsub.add_parser("fork", help="your own tree, off the same base as a held one")
    _guide(t, "Use when another live session holds the tree you are in, to get your own tree cut "
              "from the same base instead of sharing.",
              "showrunner worktree fork --from .worktrees/crawler-login-redirect --name my-fork",
              worker=True)
    t.add_argument("--from", required=True, help="the held worktree to fork from")
    t.add_argument("--session", help="the Claude Code session id")
    t.add_argument("--base", help="override the base commit; refuses rather than guess one")
    t.add_argument("--name", help="a name for the new tree")
    t.set_defaults(func=cmd_worktree_fork)

    t = wsub.add_parser("guard", help="PreToolUse: deny a write into a tree another live "
                                      "session holds. Exit 2 denies")
    _guide(t, "Wire as a PreToolUse hook so a write into a tree another live session holds is "
              "denied.",
              "showrunner worktree guard --path lib/app.py --tool Write", hook=True)
    t.add_argument("--session", help="override the session id the payload carries")
    t.add_argument("--path", help="the path being written; defaults to the payload's")
    t.add_argument("--tool", help="the tool name; defaults to the payload's")
    t.add_argument("--command", help="a Bash command to judge, instead of reading stdin")
    t.set_defaults(func=cmd_worktree_guard)

    t = wsub.add_parser("register", help="register the hooks this tool owns in "
                                         ".claude/settings.json "
                                         "(idempotent). --local writes settings.local.json "
                                         "instead, for a repo that keeps showrunner untracked")
    _guide(t, "Run in a repo to install the hooks showrunner owns into Claude Code settings; add "
              "--write-guard only when roles should be enforced.",
              "showrunner worktree register --local")
    t.add_argument("--write-guard", action="store_true",
                   help="ALSO wire the write guard, which REFUSES writes the session's role may "
                        "not make (edit tools and Bash). Never wired by default: on a seat no "
                        "role maps, the fallback may write nothing")
    t.add_argument("--local", action="store_true",
                   help="write .claude/settings.local.json (UNTRACKED) rather than "
                        "settings.json — the arrangement for a repo that keeps showrunner out "
                        "of its history, which doctor endorses and whose remedy used to write "
                        "the tracked file")
    t.set_defaults(func=cmd_worktree_register)

    s = sub.add_parser("self", help="pin showrunner's own code at a git ref, for a central "
                                    "install. exit 1 no pin there, 2 the pin cannot be trusted",
                       description=(
                           "EXIT CODES ARE THE ANSWER, and they are semantic:\n"
                           "  0  a pin is there and names the commit it holds\n"
                           "  1  NO pin at that path — the absence of one\n"
                           "  2  a pin IS there and cannot be trusted: its stamp is unreadable, "
                           "or VERSION\n     and the stamp DISAGREE, meaning the directory was "
                           "modified after pinning\n"
                           "\n"
                           "1 and 2 are different findings and must not be collapsed. 1 says "
                           "nothing is\ninstalled. 2 says something IS installed and no commit "
                           "describes it — which is the\nworse case, because the code is running "
                           "and its provenance is a guess.\n"
                           "\n"
                           "`self --dest X || install` is WRONG: it treats an untrustworthy pin "
                           "the same as a\nmissing one, and reinstalls over the evidence."),
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    _guide(s, "Use for a central install, to pin showrunner's own code at a git ref, or to "
              "report what the pin at a path holds.",
              "showrunner self --pin main --dest ~/.local/share/showrunner")
    s.add_argument("--pin", help="the git ref to extract: a commit, tag or branch")
    s.add_argument("--dest", help="where the pinned checkout lands, or which one to report on")
    s.add_argument("--stamp-install", metavar="DIR",
                   help="record which commit THIS code is in DIR/%s — what install.sh runs "
                        "after a copy. Git resolves it when this code is a checkout" % pin.INSTALL_STAMP_FILE)
    s.add_argument("--source-commit", metavar="SHA",
                   help="with --stamp-install, for a tree with no .git: the commit it was cut "
                        "from, recorded as DECLARED, not verified (env: SHOWRUNNER_SOURCE_COMMIT)")
    s.add_argument("--source-git", metavar="CLONE",
                   help="with --stamp-install and --source-commit: the git clone the copy was "
                        "exported from (install.sh --ref). Git resolves the commit there, so "
                        "it is recorded as verified")
    s.set_defaults(func=cmd_self)

    s = sub.add_parser("lock", help="single-consumer resource locks")
    lsub = s.add_subparsers(dest="lockcmd")

    t = lsub.add_parser("status", help="each resource: FREE, HELD or STALE, and by whom")
    _guide(t, "Use to see whether each resource (configured, and the built-in machine-wide "
              "`suite`) is free, held, or held by a process that has died, slot by slot.",
              "showrunner lock status device", worker=True)
    t.add_argument("resource", nargs="?")
    t.set_defaults(func=cmd_lock_status)

    t = lsub.add_parser("acquire", help="take a resource by hand; the holder is this shell")
    _guide(t, "Use only to take a resource by hand; the holder recorded is this shell, which "
              "exits at once, so prefer lock run.",
              "showrunner lock acquire device --holder manual")
    t.add_argument("resource")
    t.add_argument("--holder", default="manual")
    t.add_argument("--session")
    t.add_argument("--wait", type=float, nargs="?", const=float("inf"), default=0,
                   help="seconds to wait for a free slot; with no value, wait with no deadline")
    t.set_defaults(func=cmd_lock_acquire)

    t = lsub.add_parser("release", help="give a resource back; --force if its holder is gone")
    _guide(t, "Use to free a resource you hold, or with --force a resource whose holder is gone.",
              "showrunner lock release device")
    t.add_argument("resource")
    t.add_argument("--pid", type=int)
    t.add_argument("--force", action="store_true")
    t.set_defaults(func=cmd_lock_release)

    t = lsub.add_parser("guard", help="PreToolUse shape: exit 2 blocks the tool call")
    _guide(t, "Wire as a PreToolUse hook so a command that needs a held resource is blocked.",
              "showrunner lock guard -- ./deploy.sh", hook=True)
    t.add_argument("--session")
    t.add_argument("command", nargs=argparse.REMAINDER)
    t.set_defaults(func=cmd_lock_guard)

    t = lsub.add_parser("run", help="authoritative: acquire, exec, release — holder is the consumer")
    _guide(t, "Use for any command that needs a resource held while it runs, such as a heavy "
              "test suite in a verify.yaml line wrapped in the built-in machine-wide `suite` "
              "lock: it acquires, runs and releases with the command recorded as holder, and "
              "bare --wait waits with no deadline and says who it is waiting for.",
              "showrunner lock run suite --wait -- flutter test",
              worker=True)
    t.add_argument("resource")
    t.add_argument("--holder", default="run")
    t.add_argument("--session")
    t.add_argument("--wait", type=float, nargs="?", const=float("inf"), default=0,
                   help="seconds to wait for a free slot; with no value, wait with no deadline")
    # nargs="*" AND NOT REMAINDER, and the `--` is split off before argparse ever sees it — see
    # `_split_trailing_command`. REMAINDER takes everything after the first positional, so
    # `lock run device --holder crawler-a -- ./deploy.sh` — the form documented in the README,
    # for the one hard rule this project exists to enforce — put `--holder` into the COMMAND,
    # left holder at its DEFAULT, and then tried to execute `--holder` as a program.
    #
    # "*" alone does not fix that, and the comment that stood here said it did. Argparse assigns
    # positionals in a single pass, so once an optional intervenes the trailing words cannot
    # reach `command` and fall out as unrecognized arguments — the same documented form, exiting
    # 2 with a top-level usage dump instead. Measured, both ways round:
    #
    #     "*"        device --holder X -- echo hi  -> holder='X'   command=[]  EXTRA=['--','echo','hi']
    #     REMAINDER  device --holder X -- echo hi  -> holder='run' command=['--holder','X','--',...]
    #
    # THE LIMIT WAS LIFTED, and what replaced it is narrower than the limit was. The bare form
    # `lock run device --holder X echo hi` now RUNS, because `_split_trailing_command` finds where
    # the command starts and cuts there — argparse still sees exactly one shape, the one above.
    #
    # What is REFUSED is now an option-like token argparse does not recognise, and the distinction
    # sits there rather than at "no `--`" because that is where the actual hazard is. Measured on
    # `parse_known_args`, the mechanism the old limit named and rejected:
    #
    #     device --holder X echo hi   -> holder='X'   cmd=[]  EXTRA=['echo','hi']
    #     device --hodler X echo hi   -> holder='run' cmd=[]  EXTRA=['--hodler','X','echo','hi']
    #
    # The second line IS the defect this argument already produced once: a typo becomes a lock
    # recorded against the DEFAULT holder, silently. So unrecognized option-like tokens are never
    # swallowed — they are left in the argv and argparse rejects them, loudly, as it always did.
    # Trailing POSITIONAL words are what the bare form was ever asking for, and those are separable
    # from flags; a word after the command's program name is the command's, a stray flag is not.
    t.add_argument("command", nargs="*")
    t.set_defaults(func=cmd_lock_run)

    # routing / planning
    s = sub.add_parser("route", help="show the lane each leaf routes to, and the rule that decided")
    _guide(s, "Use before dispatch to see the lane each leaf routes to and the rule that "
              "decided, so a leaf no rule matched is caught.",
              "showrunner route login-redirect")
    s.add_argument("id", nargs="*")
    s.set_defaults(func=cmd_route)

    s = sub.add_parser("plan", help="group ready work into non-overlapping waves before fan-out")
    _guide(s, "Use before fan-out to group ready work into waves whose predicted file sets do "
              "not overlap.",
              "showrunner plan")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_plan)

    # crawlers
    s = sub.add_parser("spawn", help="create a Crawler's worktree, scratch, injection and brief")
    _guide(s, "Use to dispatch a leaf: it creates the Crawler's worktree, scratch, injection and "
              "brief, and with --launch starts a real session there.",
              "showrunner spawn login-redirect --launch --dry-run")
    s.add_argument("id")
    s.add_argument("--actor", default="crawler")
    # DEFAULT None, NOT "HEAD". `--base HEAD` is a confirmation that the checkout is what the
    # operator means, and with a "HEAD" default it was byte-identical to not passing anything —
    # so the guard asking for a decision could not see one being made.
    s.add_argument("--base", help="the ref to cut from; defaults to the primary checkout's HEAD, "
                                  "which is refused off the default branch unless named")
    s.add_argument("--branch")
    s.add_argument("--pid", type=int)
    s.add_argument("--session", help="the calling session, for the may-dispatch check")
    s.add_argument("--role", default=None,
                   help="ASSIGN this acquire=assign role to the Crawler, written into the "
                        "campaign record; your own role's may_create must name it")
    s.add_argument("--child-session",
                   help="pin the Crawler's session id; by default a launch mints a new one. "
                        "Refused when it is the caller's or a held seat's session")
    s.add_argument("--no-claim", action="store_true")
    s.add_argument("--launch", action="store_true",
                   help="start a REAL Claude Code session in the worktree, with its own hooks")
    s.add_argument("--dry-run", action="store_true",
                   help="with --launch: show what would start, and start nothing")
    s.add_argument("--finding", action="append",
                   help="something you already checked; the Crawler is asked to confirm or refute it")
    s.add_argument("--despite-base", action="append", metavar="LEAF",
                   help="accept a base missing this dependency, naming which one (#73)")
    s.add_argument("--despite-stale-body", action="store_true",
                   help="spawn from the body stored in the graph even though the file that "
                        "body came from has changed since")
    s.add_argument("--despite-deleted", action="append", metavar="PATH",
                   help="accept a base on which this declared leaf path still exists though the "
                        "default branch has deleted it. Repeatable; must name every such path")
    s.add_argument("--sparse", nargs="+", metavar="DIR", default=None,
                   help="sparse-checkout cone for this Crawler's tree: only these top-level "
                        "directories are written (plus root files, .claude and every directory "
                        "a registered hook points into). Overrides sparse_by_label in config")
    s.add_argument("--despite-live", action="append", metavar="LEAF",
                   help="accept a collision with a NAMED live leaf. Repeatable, and it must "
                        "name every colliding leaf — an override that does not say what it is "
                        "overriding is answered reflexively")
    s.set_defaults(func=cmd_spawn)

    s = sub.add_parser("brief", help="print a Crawler's brief")
    _guide(s, "Use to reread the brief a spawned Crawler was given, optionally with findings you "
              "want it to confirm or refute.",
              "showrunner brief login-redirect --finding 'the redirect drops the query string'",
              worker=True)
    s.add_argument("id")
    s.add_argument("--finding", action="append")
    s.set_defaults(func=cmd_brief)

    s = sub.add_parser("reap", help="reclaim claims and locks whose owners are dead")
    _guide(s, "Use when claims or locks may belong to dead owners; it shows what it would "
              "reclaim and changes nothing without --apply.",
              "showrunner reap --apply")
    s.add_argument("--apply", action="store_true")
    s.add_argument("--base", default="HEAD")
    s.set_defaults(func=cmd_reap)

    s = sub.add_parser("reconcile", help="on resume: which branch is merged, abandoned, or live")
    _guide(s, "Run on resume to learn, for each recorded Crawler, whether its branch is merged, "
              "abandoned or still live.",
              "showrunner reconcile --json")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_reconcile)

    s = sub.add_parser("amend", help="correct the VERDICT on a leaf that is already closed — "
                                     "the inverse of `edit`, which refuses a closed leaf")
    _guide(s, "Use to correct the premise verdict of a leaf that is already closed, naming the "
              "file behind the correction.",
              "showrunner amend login-redirect --premise refuted --reason 'the caller never "
              "sends that flag' --evidence lib/auth/client.py")
    s.add_argument("id")
    s.add_argument("--premise", required=True,
                   help="the corrected verdict: holds|partial|refuted|unverifiable")
    s.add_argument("--reason", required=True, help="what changed your conclusion")
    s.add_argument("--evidence", required=True,
                   help="the real file behind the correction — a correction is an assertion too")
    s.set_defaults(func=cmd_amend)

    s = sub.add_parser("overlap", help="what in-flight branches have ACTUALLY changed in common "
                                       "— measured from diffs, where `plan` estimates")
    _guide(s, "Use before integrating to see which files in-flight branches have actually "
              "changed in common, measured from their diffs.",
              "showrunner overlap --json")
    s.add_argument("branches", nargs="*")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_overlap)

    s = sub.add_parser("snapshot", help="the whole campaign in ONE call and one instant — what "
                                        "a viewer needs before a stream of deltas means anything")
    _guide(s, "Use from a viewer that needs the whole campaign as a single JSON object at a "
              "single instant, before it follows a stream.",
              "showrunner snapshot")
    s.add_argument("--base", default="HEAD")
    s.set_defaults(func=cmd_snapshot)

    s = sub.add_parser("watch", help="stream this campaign's events as JSON lines: replay, then "
                                     "follow. The read side of the observability boundary — a "
                                     "viewer asks this rather than tailing showrunner's files")
    _guide(s, "Use from a viewer to replay this campaign's events as JSON lines and, with "
              "--follow, keep streaming them.",
              "showrunner watch --follow")
    s.add_argument("--follow", "-f", action="store_true", help="keep streaming after the replay")
    s.add_argument("--since", help="resume from a cursor (as handed back in `ready`) or a bare seq. A cursor from a DIFFERENT showrunner is refused, not silently used")
    s.add_argument("--limit", type=int, help="cap the replay to the last N events")
    s.add_argument("--interval", type=float, default=0.5, help="poll seconds while following")
    s.add_argument("--heartbeat", type=float, default=5.0,
                   help="seconds between heartbeat frames; the journal is sparse and a view "
                        "built on it alone freezes during long quiet work")
    s.set_defaults(func=cmd_watch)

    s = sub.add_parser("whoami",
                       help="what this session IS — the seat is DERIVED from where it stands, "
                            "never declared, so there is no file a session can write to become "
                            "something else. Register on SessionStart, which also fires on compaction")
    _guide(s, "Run at session start and after compaction to learn which seat this session holds "
              "and what it may not do; build hooks on --porcelain.",
              "showrunner whoami --porcelain", worker=True)
    s.add_argument("--session")
    s.add_argument("--porcelain", action="store_true",
                   help="the SAME resolution as data: seat, role, how, and the writes/"
                        "may_create/reports_to a guard has to enforce. Build a hook against "
                        "this instead of keeping a copy of the resolver — a copy is a second "
                        "statement of one policy and it will disagree. Branch on `enforced`; "
                        "exits non-zero if it could not resolve, so a parser can fail closed")
    s.add_argument("--source",
                   help="SessionStart's `source`, which whoami.sh passes. `compact` prints the "
                        "compact greeting: the same seat, campaign, gates, verbs and role note, "
                        "with the startup prose in one line each. Any other value, or none, "
                        "prints the startup greeting")
    s.add_argument("--note", action="store_true",
                   help="print this seat's role note as written, and the file it came from — "
                        "what a compact greeting points at when the role sets "
                        "note_on_compact: false")
    s.set_defaults(func=cmd_whoami)

    s = sub.add_parser("campaign", help="bind THIS session to a campaign, so its hooks resolve "
                                        "it — many agents, one monorepo, no shared file")
    csub = s.add_subparsers(dest="campcmd")
    t = csub.add_parser("use", help="bind this session to a campaign. `--repo-wide` (or a "
                                    "literal \"\") binds the unnamed repo-wide one, which is "
                                    "otherwise reachable only from the environment — and the "
                                    "environment is what an already-running agent cannot change")
    _guide(t, "Use when several agents share a repo, to bind this session to its own campaign so "
              "its hooks resolve that campaign.",
              "showrunner campaign use harness-followup")
    t.add_argument("name", nargs="?")
    t.add_argument("--repo-wide", action="store_true",
                   help="bind the repo-wide campaign rather than a named one. NOT the same as "
                        "`clear`, which unbinds and then falls back to the CHECKOUT default")
    t.add_argument("--session", help="bind a session other than this one")
    t = csub.add_parser("show", help="what this session resolves, and what named it")
    _guide(t, "Use to see which campaign this session resolves and what named it.",
              "showrunner campaign show", worker=True)
    t.add_argument("--session")
    t.add_argument("--json", action="store_true",
                   help="one JSON object: campaign, default, started, named_by, you_lead, "
                        "session, bound, bound_known, orchestrator_identity — parse this, "
                        "never the text")
    t = csub.add_parser("clear", help="unbind this session")
    _guide(t, "Use to unbind this session, which then falls back to the checkout's default "
              "campaign.",
              "showrunner campaign clear")
    t.add_argument("--session")
    s.set_defaults(func=cmd_campaign)

    s = sub.add_parser("role", help="role SEATS — claim one, give it back, or see who holds what. "
                                    "`claim` claims a LEAF; this claims a role")
    rsub = s.add_subparsers(dest="rolecmd")

    t = rsub.add_parser("claim", help="take an open seat (only a role declaring acquire=claim)")
    _guide(t, "Use to take an open role seat whose role is acquired by claiming; this claims a "
              "role, where claim claims a leaf.",
              "showrunner role claim reviewer")
    t.add_argument("role")
    t.add_argument("--seat", type=int, default=0)
    t.add_argument("--who")
    t.add_argument("--session")
    t.add_argument("--pid", type=int,
                   help="override the discovered session pid. The default DISCOVERS the "
                        "long-lived session process, because a seat keyed to a process that "
                        "exits when this call returns reports success and reads STALE forever "
                        "after")
    t.set_defaults(func=cmd_role_claim)

    t = rsub.add_parser("release", help="give a seat back")
    _guide(t, "Use to give a role seat back when you stop holding it.",
              "showrunner role release reviewer")
    t.add_argument("role")
    t.add_argument("--seat", type=int, default=0)
    t.add_argument("--pid", type=int)
    t.add_argument("--force", action="store_true")
    t.set_defaults(func=cmd_role_release)

    t = rsub.add_parser("roster", help="every role that applies here, held or not: capacity, "
                                       "the lead role, each holder (who, session, pid, state) "
                                       "and which is you — STALE is where a dead claim shows")
    _guide(t, "Use to see which roles apply in this repo/campaign, which one is the lead, who "
              "holds each, and whether that holder is still alive.",
              "showrunner role roster")
    t.add_argument("--json", action="store_true",
                   help="the claims only, as a list (the shape guards parse)")
    t.add_argument("--all", action="store_true",
                   help="every applicable role, held or not, as JSON")
    t.add_argument("--session", default=None,
                   help="whose seats are 'yours' (default: this session)")
    t.set_defaults(func=cmd_role_roster)

    s = sub.add_parser("dispatch",
                       help="the dispatch seam. `dispatch guard` is a PreToolUse hook ON BASH "
                            "that refuses a raw `claude -p` from a session whose role may not "
                            "create one — the cheap path that skips the worktree, the lease, "
                            "the claim and the room")
    dsub = s.add_subparsers(dest="dispatchcmd", required=True)
    d = dsub.add_parser("guard", help="PreToolUse (Bash): refuse a raw headless dispatch. Exit 2 "
                                      "denies; every unknown allows and says it went unchecked")
    _guide(d, "Wire as a PreToolUse hook on Bash so a session whose role may not dispatch cannot "
              "start a raw headless claude session.",
              "showrunner dispatch guard --command 'claude -p hello'", hook=True)
    d.add_argument("--session")
    d.add_argument("--command", default=None,
                   help="check this command instead of reading a hook payload — for testing the "
                        "rule without constructing a PreToolUse event")
    d.set_defaults(func=cmd_dispatch_guard)

    s = sub.add_parser("resume",
                       help="restart a stopped Crawler's RECORDED session in its EXISTING worktree, "
                            "keeping its uncommitted work. Refuses when the tree is gone or a "
                            "live process still owns the session")
    _guide(s, "Use when a Crawler stopped with work in its tree, to restart its recorded session "
              "there and keep the uncommitted work.",
              "showrunner resume login-redirect --dry-run")
    s.add_argument("id")
    s.add_argument("--prompt", help="what to tell it; defaults to 'continue, read git status'")
    s.add_argument("--session", help="the calling session, for the may-dispatch check")
    s.add_argument("--dry-run", action="store_true", help="show the command and start nothing")
    s.add_argument("--launch", action="store_true",
                   help="accepted for symmetry with `spawn --launch`; resume starts the Crawler "
                        "by default, so this changes nothing")
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("relaunch",
                       help="stop a Crawler's live process and resume its SAME session in its "
                            "tree on another funding: --funding plan, or --funding key with an "
                            "--env-file. Later resumes keep that funding")
    _guide(s, "Use when the host moves a Crawler between the subscription plan and an API key "
              "(the plan's limit hit, or it reset); the claim, tree and room are kept.",
              "showrunner relaunch login-redirect --funding key --env-file ~/.config/srcode/key.env")
    s.add_argument("id")
    s.add_argument("--funding", required=True, choices=["plan", "key"],
                   help="plan: strip ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN and "
                        "SRCODE_KEY_SESSION. key: set ANTHROPIC_API_KEY from --env-file and "
                        "SRCODE_KEY_SESSION to the Crawler's own session id")
    s.add_argument("--env-file",
                   help="key funding only: NAME=value lines, ANTHROPIC_API_KEY only, mode 600. "
                        "Read at every launch; only its path is recorded")
    s.add_argument("--prompt", help="appended to the relaunch notice; defaults to 'continue, "
                                    "read git status'")
    s.add_argument("--session", help="the calling session, for the may-dispatch check")
    s.add_argument("--dry-run", action="store_true",
                   help="check the env-file and show the command; signal and start nothing")
    s.set_defaults(func=cmd_relaunch)

    s = sub.add_parser("waker",
                       help="Stop hook (asyncRewake): poll the GitHub repos in `waker` config while "
                            "idle and WAKE the session on new issues, PRs, comments, reviews and "
                            "merge/close changes. One GraphQL query per poll. Inert unconfigured")
    _guide(s, "Wire as a Stop hook so an idle session wakes on new activity in the GitHub repos "
              "the waker config names.",
              "showrunner waker --show", hook=True)
    s.description = ("exit codes:\n"
                     "  0  nothing new, nothing configured, or a linked worktree\n"
                     "  1  --once could not look at GitHub (NOT the same as nothing new)\n"
                     "  2  WAKE: activity arrived; the text on stderr is the wake message")
    s.formatter_class = argparse.RawDescriptionHelpFormatter
    s.add_argument("--once", action="store_true", help="look once and report, instead of waiting")
    s.add_argument("--probe", action="store_true", help="exit 0: this binary knows the verb")
    s.add_argument("--session-start", action="store_true",
                   help="SessionStart: report any ring (GitHub or Crawler waker) no turn end "
                        "followed, once, then look at GitHub once with a short timeout")
    s.add_argument("--show", action="store_true",
                   help="print the effective watch after the config layers merge, and which "
                        "layer each value came from; never looks at GitHub")
    s.add_argument("--json", action="store_true",
                   help="with --show: the same as JSON (schema %s)" % "showrunner.waker-watch/1")
    s.set_defaults(func=cmd_waker)

    s = sub.add_parser("crawler-waker",
                       help="Stop hook (asyncRewake): WAKE the idle orchestrator when one of its "
                            "Crawlers stays blocked past the quiet window, stands down with its "
                            "leaf open, or stalls. Silent in a linked worktree")
    _guide(s, "Wire as a Stop hook on the orchestrator so it wakes when a Crawler stays blocked, "
              "stands down with its leaf open, or stalls.",
              "showrunner crawler-waker --once", hook=True)
    s.description = ("exit codes:\n"
                     "  0  nothing to ring, a linked worktree, or --once (which prints what it "
                     "would ring)\n"
                     "  1  --once could not answer\n"
                     "  2  WAKE: a Crawler needs the orchestrator; the text on stderr says which")
    s.formatter_class = argparse.RawDescriptionHelpFormatter
    s.add_argument("--once", action="store_true", help="judge once and report, instead of waiting")
    s.add_argument("--probe", action="store_true", help="exit 0: this binary knows the verb")
    s.set_defaults(func=cmd_crawler_waker)

    s = sub.add_parser("write-guard",
                       help="PreToolUse (Write|Edit|MultiEdit|NotebookEdit|Bash): refuse a write "
                            "the session's resolved role may not make, including through a "
                            "heredoc, sed -i, tee or a redirection. Exit 3 refuses (the shim "
                            "turns it into the 2 Claude Code blocks on)")
    _guide(s, "Wire as a PreToolUse hook to refuse writes the session's role may not make, "
              "through edit tools or through Bash.",
              "showrunner write-guard --path lib/app.py --tool Write", hook=True)
    s.add_argument("--session")
    s.add_argument("--command", default=None,
                   help="judge this Bash command instead of reading a hook payload")
    s.add_argument("--path", default=None, help="judge a write to this path instead")
    s.add_argument("--tool", default=None, help="the tool name, with --path (default Write)")
    s.set_defaults(func=cmd_write_guard)

    s = sub.add_parser("wake-gate",
                       help="PreToolUse (Bash): when a session starts LONG work with no mandate "
                            "bound, say so once — a wake that lands on an unarmed run returns an "
                            "agent to a prompt with a hole where the goal goes. Never denies; "
                            "silent when a mandate is bound, when game_loop is absent, and for "
                            "ordinary commands")
    _guide(s, "Wire as a PreToolUse hook on Bash so a session starting long work with no mandate "
              "bound is told so.",
              "showrunner wake-gate --command 'python3 test/run.py'", hook=True)
    s.add_argument("--session")
    s.add_argument("--command", default=None,
                   help="check this command instead of reading a hook payload — for testing the "
                        "rule without constructing a PreToolUse event")
    s.add_argument("--background", action="store_true",
                   help="treat the command as backgrounded, as the harness would report it")
    s.set_defaults(func=cmd_wake_gate)

    s = sub.add_parser("waiting",
                       help="is this orchestrator legitimately waiting? exit 0 waiting, 1 not "
                            "waiting, 3 a Crawler is BLOCKED (alive and inert — needs a message, "
                            "not time). Build against --porcelain: three exit codes and two "
                            "streams are easy to combine wrongly, and every wrong way is quiet",
                       description=(
                           "EXIT CODES ARE THE ANSWER, and they are semantic:\n"
                           "  0  waiting on live dispatched work\n"
                           "  1  NOT waiting — nothing outstanding\n"
                           "  3  a Crawler is BLOCKED: alive and inert, needs a message not time\n"
                           "\n"
                           "3 is separate from 1 because it used to share it, and the case this "
                           "verb exists for\nproduced the same number as an ordinary quiet "
                           "campaign — a real stop gate written\nagainst it never fired once.\n"
                           "\n"
                           "BLOCKED prints on BOTH streams; the ordinary verdict is stdout only.\n"
                           "`waiting || exit 0` is WRONG and fails quiet: it collapses every "
                           "non-zero code,\nso the blocked case reads as 'nothing to wait for'. "
                           "Build on --porcelain."),
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    _guide(s, "Use from an orchestrator or its watchdog to ask whether it is waiting on live "
              "work or a Crawler is blocked; build on --porcelain.",
              "showrunner waiting --porcelain --no-record")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--porcelain", action="store_true",
                   help="JSON on stdout — THE CONTRACT. The prose form splits its verdict across "
                        "stdout and its BLOCKED finding across both streams; build on this one")
    s.add_argument("--no-record", action="store_true",
                   help="answer without appending the verdict to waiting.jsonl, which records "
                        "the verdicts a watchdog acted on. Use it from anything that asks out of "
                        "curiosity -- a host, a viewer, a person -- so the record stays the "
                        "watchdog's")
    s.add_argument("--follow", action="store_true",
                   help="block while waiting, then answer as one call would: exits when no "
                        "dispatched work is live, or a Crawler is BLOCKED or STALLED. Run it in "
                        "the background, and the harness wakes you when it exits")
    s.add_argument("--interval", type=int, default=60,
                   help="with --follow: seconds between looks (minimum 5)")
    s.set_defaults(func=cmd_waiting)

    s = sub.add_parser("gc", help="remove worktrees whose branch is merged and whose tree is "
                                  "clean; dry-run by default")
    _guide(s, "Use to remove worktrees whose branch has landed and whose tree is clean; it only "
              "reports until --apply.",
              "showrunner gc --apply")
    s.add_argument("--base", help="the ref to judge integration against; defaults to the "
                                   "remote's default branch (origin/HEAD), else HEAD, and says which")
    s.add_argument("--apply", action="store_true", help="actually remove them")
    s.add_argument("--online", action="store_true",
                   help="also ask GitHub (via gh) whether a held tree's branch, its `carry` "
                        "branch or a local branch carrying it was a merged PR: reclaimed only when "
                        "the PR merged, its merge commit is in the base, and the tip is an "
                        "ancestor of its head or every commit is patch-id-equal to one on it; "
                        "without this gc makes no network call")
    s.add_argument("--idle", metavar="DURATION",
                   help="instead: EVERY registered worktree unused for this long (90m, 24h, 2d), "
                        "campaign or not — archived (patch, untracked files, pinned HEAD) before "
                        "removal; the branch is kept")
    s.add_argument("--keep", action="append", metavar="TREE",
                   help="with --idle: keep this tree whatever its idleness (path or name)")
    s.set_defaults(func=cmd_gc)

    s = sub.add_parser("reach", help="PreToolUse: name the mechanism for what a call reached "
                                     "for; advice only, never refuses")
    _guide(s, "Wire as a PreToolUse hook so a call reaching for something showrunner has a verb "
              "for is told that verb; it never refuses.",
              "showrunner reach", hook=True)
    s.set_defaults(func=cmd_reach)

    s = sub.add_parser("baseline", help="record the current check results as the comparison point")
    _guide(s, "Run once checks are configured, to record the current results as the point check "
              "and integrate compare against.",
              "showrunner baseline")
    s.set_defaults(func=cmd_baseline)

    s = sub.add_parser("check", help="run checks and compare: NO NEW FAILURES, not 'all green'. "
                                     "exit 0 clean, 1 no baseline, 2 NEW failures, 3 VOID",
                       description=(
                           "EXIT CODES ARE THE ANSWER, and they are semantic:\n"
                           "  0  no NEW failures against the baseline\n"
                           "  1  no baseline recorded — nothing to compare, so nothing measured\n"
                           "  2  NEW failures\n"
                           "  3  VOID: the run could not reach the world, so it measured nothing\n"
                           "\n"
                           "3 is separate from 2 deliberately. A run that could not reach the "
                           "world did not\nmeasure anything, and its failure count carries no "
                           "information — which is strictly\nWORSE than a degraded comparison, "
                           "because a degraded comparison is still about the\ncode. A caller "
                           "treating non-zero as 'the code is bad' gets a code it did not map\n"
                           "rather than a wrong answer it will believe.\n"
                           "\n"
                           "`check || <fail>` is WRONG: it collapses 1 and 3 — nothing measured — "
                           "into 2,\nwhich says the code is broken. VALID means 'no evidence the "
                           "world was unreachable',\nnever 'the environment was sound'."),
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    _guide(s, "Use to run the configured checks and learn whether anything newly fails against "
              "the baseline, reading the exit code as the answer.",
              "showrunner check", worker=True)
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("integrate", help="merge Crawler branches serially, checks after each")
    _guide(s, "Use after Crawlers close, to merge their branches serially with the checks run on "
              "each merged result, holding any branch whose handback or commit messages say "
              "something was copied until --accepts answers each phrase.",
              "showrunner integrate --accepts 'card-local: the badge is specific to this card'")
    s.add_argument("--base")
    s.add_argument("--only", action="append",
                   help="integrate only these Crawler or leaf ids; repeat it, or comma-join them")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--keep-trees", action="store_true",
                   help="do not reclaim merged, clean worktrees after integrating")
    s.add_argument("--accepts", action="append", metavar="'PHRASE: REASON'",
                   help="accept a copy phrase the scan found in a handback or commit message, "
                        "with the reason the copy is right; repeatable. It must name a phrase "
                        "that hit, or the whole run is refused before any merge")
    s.add_argument("--accepts-file", metavar="PATH",
                   help="read --accepts values from this file, one 'PHRASE: REASON' per line "
                        "(blank lines and # comments skipped); no shell touches it")
    s.set_defaults(func=cmd_integrate)

    s = sub.add_parser("integration-commit",
                       help="declare a merge commit's provenance: does the staged set match the "
                            "union of what the merged Crawlers edited?")
    _guide(s, "Use before committing a merge of Crawler work, to confirm the staged files match "
              "what the merged Crawlers edited.",
              "showrunner integration-commit --crawler crawler-login-redirect")
    s.add_argument("--crawler", action="append")
    s.add_argument("--branch", action="append")
    s.add_argument("--base", default="HEAD")
    s.set_defaults(func=cmd_integration_commit)

    s = sub.add_parser("guide", help="every verb with what it is for, when to use it, and an "
                                     "example; reads no config and writes nothing")
    _guide(s, "Use to find which verb fits a task and see an example of it; --json gives the "
              "same as data for a tool to build on.",
              "showrunner guide --json lock run", worker=True)
    s.add_argument("verb", nargs="*", help="one verb, or a group such as `lock`, to show alone")
    s.add_argument("--json", action="store_true",
                   help="one object: schema, version (the commit, null when unknown), index "
                        "(true: this build has --index) and verbs")
    s.add_argument("--index", action="store_true",
                   help="one line per verb a person runs, hook-only verbs left out; `whoami` "
                        "points here after its seat's short list")
    s.add_argument("--role", choices=GUIDE_INDEX_ROLES,
                   help="only the verbs this reader uses: worker for a Crawler, lead for an "
                        "orchestrator or solo session")
    s.set_defaults(func=cmd_guide)

    return p


# PROSE THAT SURVIVES THE RUN NEEDS A WAY IN THAT THE SHELL CANNOT EDIT. A backticked word in a
# double-quoted argument is executed and removed before the program sees it; the command reports
# success and the loss is invisible on both sides. That happened to a release note in a sibling
# tool and the damaged text is permanent, because published state should not be rewritten to
# repair a word.
#
# These are the fields whose content OUTLIVES the command: a close reason is a decision's only
# human explanation and is read back off the record months later. `--body` already had a twin;
# nothing else did, and nothing bounded any of them.
#
# DERIVED, NOT ENUMERATED. The twins are generated by walking the parser, so an option added
# later gets one without anybody remembering — the same move game_loop used, and the reason a
# reader grepping for a specific twin name finds nothing and concludes wrongly that none exists.
PROSE_OPTS = ("reason", "title", "who", "stale-proof-reason", "matches-waived", "note", "prompt")

# Long prose on a command line is the shape that invites a heredoc, and a heredoc is where
# backticks live. Bounded so the refusal arrives before the damage rather than after it.
PROSE_MAX = 400


# (verb, opt) pairs where the prose is MANDATORY but may arrive through either twin. Derived by
# `_add_prose_twins` from what the parsers actually declare, never hand-written: a second list of
# which options are required is a list that drifts from the parser, and the drift would be
# invisible exactly the way the defect below was.
_REQUIRED_PROSE = set()


def _add_prose_twins(parser):
    """Give every prose option a `--<name>-file` sibling, wherever it appears.

    AND UN-REQUIRE THE ORIGINAL, because `required=True` makes the sibling UNREACHABLE (#87).
    argparse enforces `required` while parsing, long before `_resolve_prose` gets a chance to
    fold the file in — so `--reason-file x` alone died with "the following arguments are
    required: --reason", and passing both died with "two answers to one question". There was no
    invocation that used the flag, while its own help text promised it was the only way to pass
    prose over %d chars. The one case it existed for was the one case it could not serve.

    Reported against `amend`, and `park` had it too: the same contradiction, unhit, because
    nobody had yet needed a long reason to park something. Fixing the mechanism fixes both and
    stops a third from being added -- a new `required=True` prose option is relaxed here the
    moment its twin appears, and the requirement survives as "one of the two".
    """ % PROSE_MAX
    seen = []

    # RECURSIVE, because the first version walked ONE level and `role claim --who` is two. The
    # consequence was #87 again in a place #87's fix could not reach: `_resolve_prose` enforces
    # the 400-char ceiling by OPTION NAME across every verb, so a long `--who` was refused and
    # told to "Use --who-file" — a flag that was never created for that subparser. A ceiling
    # whose escape hatch is named in the refusal and does not exist is the same defect the file
    # twin was built to prevent, reintroduced by the walk rather than by the rule.
    #
    # Found because game_loop hit the neighbouring version of it — a gate keyed on an option
    # NAME rather than on the (verb, option) pair — and said so. Mine is keyed on the name too;
    # what saved it is that all five prose names happen to be prose wherever they appear. That
    # is luck, and it is recorded here rather than fixed, because the fix is a per-verb
    # declaration and there is no observed failure to justify the churn yet.
    def walk(node, path):
        subs = getattr(node, "_subparsers", None)
        for action in (subs._group_actions if subs else []):
            for name, sub in getattr(action, "choices", {}).items():
                here = "%s %s" % (path, name) if path else name
                have = {o for a in sub._actions for o in a.option_strings}
                for opt in PROSE_OPTS:
                    flag = "--%s" % opt
                    if flag in have and (flag + "-file") not in have:
                        sub.add_argument(flag + "-file", metavar="PATH",
                                         help="read %s from this file instead — no shell touches "
                                              "it, and prose over %d chars must come this way"
                                              % (flag, PROSE_MAX))
                        for a in sub._actions:
                            if flag in a.option_strings and a.required:
                                a.required = False
                                # Keyed on the LEAF verb, which is what `_resolve_prose` can see
                                # on `args`; a nested verb stores its own name under its own dest.
                                _REQUIRED_PROSE.add((name, opt))
                        seen.append("%s %s" % (here, flag))
                walk(sub, here)

    walk(parser, "")
    return seen


def _resolve_prose(parser, args):
    """Fold `--x-file` into `--x`, and refuse prose too long to have survived the shell.

    ALSO ENFORCES THE REQUIREMENT that `_add_prose_twins` had to relax. Dropping `required=True`
    without replacing it would turn an unreachable flag into a missing check -- `amend` with no
    reason at all would have been accepted, which is worse than the bug being fixed.
    """
    # EVERY VERB NAME ON `args`, not just the top one. A nested subcommand stores its own name
    # under its own dest (`rolecmd`, `dispatchcmd`, ...), so keying only on `cmd` would look up
    # "role" for a requirement recorded against "claim" and silently enforce nothing.
    verbs = {getattr(args, d) for d in vars(args)
             if isinstance(getattr(args, d, None), str) and (d == "cmd" or d.endswith("cmd"))}
    for opt in PROSE_OPTS:
        dest = opt.replace("-", "_")
        fdest = dest + "_file"
        path = getattr(args, fdest, None)
        if path:
            if getattr(args, dest, None):
                parser.error("--%s and --%s-file are two answers to one question; pass one"
                             % (opt, opt))
            # `-` IS STDIN (#89). A Crawler closing with a long reason had to WRITE a file first,
            # and the place its brief sends files — its scratch dir — is in the main checkout, where
            # a per-path write guard correctly resolves the orchestrator's seat and refuses. The
            # Crawler then wrote it through Bash instead and learned "the guard is wrong". Reading
            # stdin removes the write entirely; a heredoc piped in touches no file.
            try:
                if path == "-":
                    setattr(args, dest, sys.stdin.read().strip())
                else:
                    with open(path) as fh:
                        setattr(args, dest, fh.read().strip())
            except OSError as exc:
                parser.error("--%s-file could not be read: %s" % (opt, exc))
        val = getattr(args, dest, None)
        if any((v, opt) in _REQUIRED_PROSE for v in verbs) and not val:
            parser.error("--%s is required. Pass it inline, or `--%s-file <path>` for prose over "
                         "%d chars — either satisfies it, and neither is optional."
                         % (opt, opt, PROSE_MAX))
        if isinstance(val, str) and len(val) > PROSE_MAX and not path:
            parser.error("--%s is %d chars, over the %d-char limit for prose on a command line. "
                         "Use --%s-file: a long argument is where backticks and $(...) hide, and "
                         "the shell removes them before this program sees them — the command "
                         "then reports success and neither side can see what was lost."
                         % (opt, len(val), PROSE_MAX, opt))


def _trailing_command_node(parser, argv):
    """Resolve (node, index) for the subcommand `argv` names, if it takes a trailing command.

    Asked BEFORE parsing, and asked of the parser tree rather than assumed, because the answer
    decides whether `--` is stripped at all. Stripping it unconditionally would break every other
    subcommand's use of the POSIX separator — `showrunner add -- --starts-with-a-dash` would lose
    the one thing keeping its title from being read as a flag.

    `index` is where that subcommand's OWN arguments begin, which the bare-form split below needs
    and the `--` split does not. Returns (None, None) when the verb declares no `command`.

    Walks only tokens that ARE subparser choices, so a flag's value can never be mistaken for a
    subcommand name. Reads argparse's private structure; if that ever changes shape this returns
    (None, None) and `lock run`'s own assertions fail loudly, rather than the separator quietly
    going back to being dropped.
    """
    node, i = parser, 0
    for tok in argv:
        subs = next((a for a in node._actions
                     if isinstance(a, argparse._SubParsersAction)), None)
        if subs is None:
            break
        if tok in subs.choices:
            node = subs.choices[tok]
        i += 1
    if not any(a.dest == "command" for a in node._actions):
        return None, None
    return node, i


def _is_number(tok):
    try:
        float(tok)
        return True
    except ValueError:
        return False


def _bare_command_start(node, argv, i):
    """Index in `argv` where the command words begin WITHOUT a `--`, or None if undecidable.

    This is the whole bare form: rather than teaching argparse a second way to reach `command`,
    find the split point ourselves and hand argparse an argv that ends before it — so the bare
    form and the `--` form converge on the ONE path, and anything this scan cannot decide falls
    through to argparse unchanged and is refused there.

    Fails CLOSED on purpose, at every branch that is not certain: an option shape it does not
    model, a positional it cannot count, an option-like token it does not recognise. The last of
    those is the point — `--hodler crawler-a` is not swallowed into the command here, it is left
    in the argv for argparse to reject as an unrecognized argument, which is where the loud
    failure this whole argument exists to preserve comes from.
    """
    opts = {}
    for a in node._actions:
        if a.option_strings:
            n = 1 if a.nargs is None else a.nargs
            if n == "?" and a.type is float:
                n = "?num"             # `--wait [SECONDS]`: takes the next word only if numeric
            elif not isinstance(n, int):
                return None            # '?', '*', '+' on an OPTION — not modelled, so not guessed
            for s in a.option_strings:
                opts[s] = n
    slots = 0
    for a in node._actions:
        if a.option_strings or a.dest == "command":
            continue
        if a.nargs is None:
            slots += 1
        elif a.nargs == "?":
            slots += 1                 # may consume 0; over-counting only DELAYS the split point
        else:
            return None                # a variadic non-command positional has no split point
    j = i
    while j < len(argv):
        tok = argv[j]
        if tok.startswith("-") and tok != "-":
            n = opts.get(tok.split("=", 1)[0])
            if n is None:
                return None            # unrecognized: leave it for argparse to refuse
            if n == "?num":
                j += 1
                if "=" not in tok and j < len(argv) and _is_number(argv[j]):
                    j += 1
                continue
            j += 1 + (0 if "=" in tok else n)
            continue
        if slots:
            slots -= 1
            j += 1
            continue
        return j
    return None                        # no command words at all — cmd_lock_run says so better


def _split_trailing_command(parser, argv):
    """Take the command words away from argparse, for the verbs that exec.

    Returns (argv_for_argparse, trailing_or_None). Argparse cannot parse
    `lock run <resource> --holder X -- <cmd...>` in one pass under any nargs — see the note on
    `lock run`'s `command` argument for the two measured failures — so the separator is honoured
    here and the words after it are handed back to the `command` positional after parsing.

    Without a `--`, the same is done at the split point `_bare_command_start` finds. From that
    point on every token is the command's, INCLUDING flags — `lock run device ./deploy.sh -v`
    gives `-v` to `./deploy.sh`, because a word that arrives after the program name is the
    program's in every shell. The one exception is a flag that is also one of THIS verb's own:
    `lock run device echo hi --holder X` would otherwise run under the default holder while
    looking like it named one, which is the silent mislabelled lock this parser has already
    shipped once. That refuses, and names the `--` that expresses it unambiguously.
    """
    node, i = _trailing_command_node(parser, argv)
    if node is None:
        return argv, None
    if "--" in argv:
        cut = argv.index("--")
        return argv[:cut], argv[cut + 1:]
    if not any(a.dest == "command" and a.nargs == "*" for a in node._actions):
        return argv, None              # REMAINDER already reaches `command` bare; leave it alone
    cut = _bare_command_start(node, argv, i)
    if cut is None:
        return argv, None
    own = {s for a in node._actions for s in a.option_strings}
    stolen = [t for t in argv[cut:] if t.split("=", 1)[0] in own]
    if stolen:
        parser.error("%s after the command words is ambiguous: it would be read as the command's, "
                     "leaving this lock recorded under the DEFAULT holder while looking like it "
                     "named one. Put it before the command, or use `--` to mark where the command "
                     "starts." % stolen[0])
    return argv[:cut], argv[cut:]


def _verb_parser(parser, args):
    """The deepest subparser `args` selected: `lease status` resolves to status's parser."""
    while True:
        acts = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        if not acts:
            return parser
        chosen = getattr(args, acts[0].dest, None)
        if chosen is None or chosen not in acts[0].choices:
            return parser
        parser = acts[0].choices[chosen]


def _parse_or_verb_usage(parser, argv):
    """`parse_args`, except an unknown flag is reported by the VERB that was given it.

    argparse hands a subcommand's leftover arguments back to the root parser, which then errors
    with its own usage: the list of every verb, and nothing about the one the caller typed. The
    same error from the verb's parser prints that verb's usage line. Exit code unchanged (2).
    """
    args, extras = parser.parse_known_args(argv)
    if extras:
        _verb_parser(parser, args).error("unrecognized arguments: %s" % " ".join(extras))
    return args


def parse(argv):
    """(parser, args) for `argv`, by the same path `main` takes, and nothing executed.

    One function because `guide` publishes examples that must parse the way a real invocation
    does, trailing-command split and prose twins included, and a second copy of these steps is
    a second answer to that question.
    """
    parser = build_parser()
    _add_prose_twins(parser)
    argv, trailing = _split_trailing_command(parser, list(argv))
    # `--version` is top-level only, so a line carrying it is a version query in either order.
    parser._sr_argv = argv if "--version" in argv else ()
    args = _parse_or_verb_usage(parser, argv)
    if trailing is not None:
        args.command = list(getattr(args, "command", None) or []) + trailing
    _resolve_prose(parser, args)
    return parser, args


def main(argv=None):
    parser, args = parse(sys.argv[1:] if argv is None else argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 64
    try:
        return args.func(args)
    except Refused as exc:
        # A MARKER ON THE CHANNEL A FILTER READS. The refusal itself belongs on stderr and
        # stays there — but every consumer of this CLI is an agent, this repo's own brief
        # tells them to run `showrunner close ...`, and agents pipe stdout aggressively to
        # protect context. A refusal that appears only on stderr is, to `... | grep -i done`,
        # indistinguishable from a command that did nothing and succeeded.
        #
        # One line, so the filter cannot swallow the fact that something happened. Not the
        # message: duplicating it would double every refusal for the humans reading both
        # streams, and the point is to stop silence, not to repeat the explanation.
        print("showrunner: REFUSED (exit %d) — reason on stderr" % exc.code)
        eprint("%s%s%s" % (RED, exc, OFF))
        if exc.hint:
            eprint("  %s" % exc.hint.replace("\n", "\n  "))
        return exc.code
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 130
