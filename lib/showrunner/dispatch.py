"""Start a Crawler as a REAL Claude Code session, with its own hooks. Issue #15.

Until now showrunner prepared the ground and stopped: a worktree, a branch, a scratch dir,
a brief, a lock, a claim — and then a human started the agent by hand. The README said it
"sends a party of Crawlers into separate rooms in parallel", and the documented workflow ran
`plan → route → spawn → integrate` with no step that starts anything. A reader concluded
spawn launched them, which is the correct reading of what was written and not of what ran.

**A subagent was the obvious shortcut and is the wrong one.** A Task subagent shares the
parent's process and its hooks; it is not a session. game_loop's rails are Claude Code hooks
registered in `<project>/.claude/settings.json`, its usage park and watchdog key on a session,
and the model it observes is read from a session transcript. A Crawler that is not a session
has none of that: no commit gate of its own, no Stop gate, no `model.json`, and nothing to
reap when it dies. The whole point of a Crawler is that it survives and polices itself while
nobody is watching, so it has to be the thing the harness was built for.

So each Crawler is `claude -p` in its own worktree, which carries the hooks because
`.claude/settings.json` is TRACKED and `git worktree add` copies tracked files.

THE ORDER HERE IS LOAD-BEARING, and it is the opposite of the obvious one. The session id is
generated and RECORDED BEFORE the process is launched, not read back from it afterwards.
Launching first and recording second leaves a window where a real agent is running in a real
worktree and no record names it: it cannot be reaped, its claim cannot be reclaimed, and the
only evidence it exists is a process nobody is looking for. Recording first can at worst leave
a record of something that never started, which `reconcile` already reports and `reap` already
clears. One failure is invisible and the other is loud, so the order is chosen for which
failure you get, not for which is tidier.
"""

import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import uuid

from . import campaign, galley
from .util import (Refused, boot_token, die, eprint, now, pid_alive, pid_is_ours,
                   process_started, rel, same_boot, short_session)

# MEASURED, AND THE OPPOSITE OF WHAT I FIRST REASONED. This was `acceptEdits`, chosen because
# bypassPermissions "is a wider door than the problem needs". The prediction was wrong: under
# acceptEdits a launched Crawler can edit files and do NOTHING else — every bash call is refused
# for want of a human who is not there, so it cannot run its harness, cannot commit, and cannot
# close its own leaf. The narrow door did not narrow the blast radius; it removed the work.
#
# The reasoning that survives is the second half: game_loop's PreToolUse hooks gate writes,
# commits and deploy verbs REGARDLESS of this setting, and they are the actual rails. This
# only decides whether Claude Code stops to ask a question nobody is present to answer.
# Configurable via dispatch.permission_mode for anyone who wants the prompt back.
DEFAULT_PERMISSION_MODE = "bypassPermissions"


def dispatch_config(cfg):
    return cfg.data.get("dispatch") or {}


def resolve_model(cfg, decision):
    """The model this leaf's routing calls for, or None to inherit whatever claude defaults to.

    Three sources, most specific first, and each one matched EXACTLY. An earlier version fell
    back to "the first rule carrying this lane", which quietly resolves to a rule that did not
    fire — two rules can share a lane, and the wrong model is not an error anywhere downstream,
    it is just a bill. Routing already records WHICH rule matched, so use it.

    Declared here and never enforced: showrunner records what it ASKED for, game_loop observes
    what actually ran, and `reconcile` compares them. Nothing switches a running session.
    """
    return model_source(cfg, decision)[0]


def _fired_rule(cfg, decision):
    """The lane rule routing matched, by exact name, or None."""
    rule_name = decision.get("rule")
    for rule in cfg.data.get("lanes") or []:
        if rule.get("name") and rule.get("name") == rule_name:
            return rule
    return None


def model_source(cfg, decision):
    """(model, key): `resolve_model`'s answer and the config key it came from.

    The key is `lanes[<rule>].model`, `dispatch.models_by_lane.<lane>` or
    `dispatch.default_model`, or None when no model is set. A refusal about the model names the
    key, because the fix is an edit to that key, and a user-level default chosen for Claude
    reads exactly like one chosen for Codex unless its source is printed.
    """
    dcfg = dispatch_config(cfg)
    rule_name = decision.get("rule")
    for rule in cfg.data.get("lanes") or []:
        if rule.get("name") and rule.get("name") == rule_name and rule.get("model"):
            return rule["model"], "lanes[%s].model" % rule["name"]
    by_lane = dcfg.get("models_by_lane") or {}
    if decision.get("lane") in by_lane:
        return by_lane[decision["lane"]], "dispatch.models_by_lane.%s" % decision["lane"]
    if dcfg.get("default_model"):
        return dcfg["default_model"], "dispatch.default_model"
    return None, None


PROVIDERS = ("claude", "codex")


def provider_source(cfg, decision):
    """(provider name, key) for this leaf's Crawler; absent everywhere is ("claude", None).

    A lane rule's `provider` beats `dispatch.provider`, matched like its `model`. Any value
    other than the names in PROVIDERS is refused here, at resolve time, never replaced by
    Claude: a typo that started Claude would run another agent on another account under a
    config that asked for Codex. Refused here rather than when config loads, because every
    verb and hook loads config and only a dispatch reads this key.
    """
    rule = _fired_rule(cfg, decision)
    if rule is not None and "provider" in rule and rule["provider"] is not None:
        value, key = rule["provider"], "lanes[%s].provider" % rule["name"]
    elif dispatch_config(cfg).get("provider") is not None:
        value, key = dispatch_config(cfg)["provider"], "dispatch.provider"
    else:
        return "claude", None
    if value not in PROVIDERS:
        raise Refused("%s is %r, which is not a provider showrunner knows (it knows %s). It is "
                      "not started on Claude instead: the config asked for something else."
                      % (key, value, ", ".join(PROVIDERS)), code=3)
    return value, key


def resolve_provider(cfg, decision):
    """`claude` or `codex` for this leaf's Crawler. See `provider_source`."""
    return provider_source(cfg, decision)[0]


def codex_bin(cfg):
    """The Codex binary: `dispatch.codex_bin`, else `codex` on PATH. Like `claude_bin`, a path
    on one machine, so `.showrunner/config.local.json` is where an absolute one belongs."""
    return dispatch_config(cfg).get("codex_bin") or "codex"


CODEX_CALL_SECONDS = 30


def codex_call_seconds(cfg):
    """The time limit for each Codex call a check makes: `dispatch.codex_call_seconds`."""
    v = dispatch_config(cfg).get("codex_call_seconds")
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 \
        else CODEX_CALL_SECONDS


def channel_for(cfg, record):
    dcfg = dispatch_config(cfg).get("chat") or {}
    if not dcfg.get("enabled"):
        return None
    prefix = dcfg.get("channel_prefix") or cfg.data.get("project_name") or "showrunner"
    return "%s_%s" % (prefix, record["crawler"])


def orchestrator_identity(cfg):
    """The identity `spawn` joins a Crawler's room under. Never the bare word "orchestrator".

    That word is not reserved: it is exactly the identity a real agent picks when it IS the
    orchestrator. Hardcoding it meant a second agent of that name was silently pulled into
    every Crawler room this campaign opened -- receiving another campaign's messages, accruing
    `owed` debt for questions it never saw, and, because a chat identity resolves per room and
    the room's join wins, having its own `say` go out under the wrong name. All three were
    measured in one checkout running two campaigns.

    Namespaced by PROJECT AND CAMPAIGN, because the reported collision was two campaigns in ONE
    git root -- so a project-only prefix separates nothing in exactly the case that produced
    this. `dispatch.chat.identity` overrides it, for a consumer whose agent already has a name.
    """
    explicit = (dispatch_config(cfg).get("chat") or {}).get("identity")
    if explicit:
        return str(explicit).strip()
    parts = [(dispatch_config(cfg).get("chat") or {}).get("channel_prefix")
             or cfg.data.get("project_name") or "showrunner"]
    if cfg.campaign:
        parts.append(cfg.campaign)
    parts.append("orchestrator")
    # llm_chat identities are 1-64 chars of [a-z0-9._-]; anything else is refused at the far
    # end, where the failure is a room that did not open rather than a name that was wrong.
    ident = re.sub(r"[^a-z0-9._-]+", "-", "-".join(parts).lower()).strip("-")
    return ident[:64] or "showrunner-orchestrator"


def chat_path(cfg, key):
    """Where the chat tool lives, from config — never a vendored path baked into the source.

    An earlier version hardcoded a private vendoring layout, which made this repo unusable to
    anyone who does not share it and quietly pinned a public project to an internal tool. A
    consumer names their own path or turns chat off; showrunner knows only that a CLI exists.
    """
    raw = (dispatch_config(cfg).get("chat") or {}).get(key)
    if not raw:
        return None
    return raw if os.path.isabs(raw) else os.path.join(cfg.root, raw)


CHAT_HOOK_PREFIX = "llm-chat-"


def project_chat_bin(root):
    """`(bin_dir, why)`: the directory the project's OWN llm_chat hooks run from, or None.

    Read from the hook commands in `<root>/.claude/settings.json` and `settings.local.json`:
    every `llm-chat-*` executable they name, resolved to its real directory. `root` is the MAIN
    checkout -- `cfg.root` -- even for a Crawler-as-lead, whose worktree carries hooks spawn
    installed from config, which is the very thing this is checked against.

    `dispatch.chat.cli` can name any copy on the machine, and one consumer's named an old copy
    vendored in a DIFFERENT project: every brief told Crawlers to talk through it, spawn
    installed its hooks into each worktree, and the old copy ran a second listener beside the
    current one -- while the project's own hooks ran `~/dev/llm_chat`. This is the answer the
    config is compared against: what the project itself runs, with no vendoring layout assumed.

    None is "could not tell", never "matches": no settings file, an unreadable one, no llm_chat
    hooks, or hooks in two different directories. `why` says which.
    """
    dirs, read = {}, []
    for name in ("settings.json", "settings.local.json"):
        path = os.path.join(root, ".claude", name)
        if not os.path.exists(path):
            continue
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            return None, "could not read %s: %s" % (path, exc)
        read.append(path)
        hooks = data.get("hooks") if isinstance(data, dict) else None
        for groups in (hooks.values() if isinstance(hooks, dict) else []):
            for group in (groups if isinstance(groups, list) else []):
                entries = group.get("hooks") if isinstance(group, dict) else None
                for entry in (entries if isinstance(entries, list) else []):
                    cmd = entry.get("command") if isinstance(entry, dict) else None
                    if not isinstance(cmd, str):
                        continue
                    try:
                        words = shlex.split(cmd)
                    except ValueError:
                        words = cmd.split()
                    for word in words:
                        if not os.path.basename(word).startswith(CHAT_HOOK_PREFIX):
                            continue
                        word = os.path.expanduser(word.replace("${CLAUDE_PROJECT_DIR}", root)
                                                  .replace("$CLAUDE_PROJECT_DIR", root))
                        if not os.path.isabs(word):
                            word = os.path.join(root, word)
                        dirs.setdefault(os.path.realpath(os.path.dirname(word)), path)
    if not read:
        return None, "no .claude/settings.json or settings.local.json in %s" % root
    if not dirs:
        return None, "no %s* hook is registered in %s" % (CHAT_HOOK_PREFIX, " or ".join(read))
    if len(dirs) > 1:
        return None, ("the project's %s* hooks run from %d different directories: %s"
                      % (CHAT_HOOK_PREFIX, len(dirs), ", ".join(sorted(dirs))))
    return next(iter(dirs)), None


def _checkout_of(path):
    """The git checkout `path` lives in, real-pathed, or None when it is in none."""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    if not os.path.isdir(d):
        return None
    try:
        p = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=d,
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    top = p.stdout.strip()
    return os.path.realpath(top) if p.returncode == 0 and top else None


def chat_mismatch(cfg):
    """`(errors, warnings)` comparing `dispatch.chat` with what the project itself runs.

    Empty when chat is off. Each entry is a complete message with both paths and, for an
    error, the config edit that fixes it. `doctor` prints these; `spawn --launch` refuses on an
    error before it creates anything and prints the warnings in its report.
    """
    chat_cfg = dispatch_config(cfg).get("chat") or {}
    if not chat_cfg.get("enabled"):
        return [], []
    errors, warnings = [], []
    cli, installer = chat_path(cfg, "cli"), chat_path(cfg, "installer")
    if not cli or not os.path.exists(cli):
        return errors, warnings        # unset or missing: doctor's existence check says so
    cli_bin = os.path.realpath(os.path.dirname(cli))
    hook_bin, why = project_chat_bin(cfg.root)
    if hook_bin is None:
        warnings.append("could not tell which llm_chat this project's own hooks run, so "
                        "dispatch.chat.cli (%s) was not compared with it: %s" % (cli, why))
    elif hook_bin != cli_bin:
        fix_cli = os.path.join(hook_bin, os.path.basename(cli))
        fix = 'dispatch.chat.cli to "%s"' % fix_cli
        # The installer keeps its position RELATIVE TO THE CLI, not to a git checkout: a copy
        # vendored inside another project shares that project's checkout, so replanting from
        # the checkout root names a path that does not exist. Offered only if it exists.
        if installer:
            moved = os.path.normpath(os.path.join(
                hook_bin, os.path.relpath(os.path.realpath(installer), cli_bin)))
            if os.path.exists(moved):
                fix += ' and dispatch.chat.installer to "%s"' % moved
            else:
                fix += (' and dispatch.chat.installer to the installer of that same copy '
                        '(%s does not exist)' % moved)
        errors.append(
            "dispatch.chat.cli runs a different llm_chat from the one this project's hooks run.\n"
            "      config cli  %s  (bin %s)\n"
            "      hooks run   %s\n"
            "    Crawler briefs would name the config's copy and spawn would install ITS hooks "
            "into every worktree, beside the project's own.\n"
            "    Fix: in .showrunner/config.local.json set %s"
            % (cli, cli_bin, hook_bin, fix))
    if installer and os.path.exists(installer):
        cli_top, inst_top = _checkout_of(cli), _checkout_of(installer)
        if cli_top and inst_top and cli_top != inst_top:
            errors.append(
                "dispatch.chat.cli and dispatch.chat.installer come from different checkouts.\n"
                "      cli        %s  (checkout %s)\n"
                "      installer  %s  (checkout %s)\n"
                "    Fix: in .showrunner/config.local.json point dispatch.chat.installer at the "
                "installer inside %s" % (cli, cli_top, installer, inst_top, cli_top))
    return errors, warnings


def provision_chat(cfg, record, channel, session=None):
    """Install llm_chat into the Crawler's worktree so it can be talked to while it works.

    Its hooks live in `.claude/settings.local.json`, which is deliberately UNTRACKED because
    the command is an absolute path to this machine's checkout — so unlike game_loop's, they
    do not cross into a worktree and each one needs its own install. That is llm_chat being
    right about machine-specific paths, not a gap.

    Returns (ok, detail, joined). A failure here is reported and does NOT abort the dispatch: a Crawler
    that cannot be chatted with is degraded, not broken, and refusing to start real work over a
    missing convenience would be the guard doing more damage than the thing it guards.
    """
    installer = chat_path(cfg, "installer")
    if not installer or not os.path.exists(installer):
        return False, ("no chat installer configured — set dispatch.chat.installer to the path "
                       "of your chat tool's install script, or dispatch.chat.enabled=false"), False
    wt = cfg.abspath(record["worktree"])
    p = subprocess.run([installer, wt], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        return False, (p.stderr or p.stdout).strip()[:200], False
    # Verify rather than trust the exit code: the thing that matters is the hook file existing
    # in the tree the Crawler will run in, which is a fact we can read.
    local = os.path.join(wt, ".claude", "settings.local.json")
    if not os.path.exists(local):
        return False, "installer reported success but wrote no .claude/settings.local.json", False

    # AND OPEN THE ROOM. Installing the tooling and naming a channel is not the same as the
    # channel existing — the first version of this did exactly that, printed the channel name
    # in the dispatch report, and left the Crawler unreachable in a room nobody had created.
    # A name is not a room, and reporting one as if it were is the failure this whole repo
    # keeps finding: a claim about a thing that was never made.
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return False, "no chat CLI configured — set dispatch.chat.cli", False
    # NAME THE IDENTITY, not the role. "The orchestrator reads here" tells a Crawler nothing it
    # can address, and now that the identity is namespaced it is not guessable either. A room
    # whose topic carries the name is one a Crawler can answer without asking who to answer.
    topic = "Crawler %s — leaf %s. Reply --to %s." % (record["crawler"],
                                                      record.get("leaf", "?"),
                                                      orchestrator_identity(cfg))
    p = subprocess.run([cli, "open", channel, "--as", orchestrator_identity(cfg), "--topic", topic],
                       capture_output=True, text=True, timeout=60, cwd=cfg.root)
    out = (p.stdout + p.stderr).lower()
    if p.returncode != 0 and "exists" not in out and "already" not in out:
        return False, "channel not opened: %s" % (p.stderr or p.stdout).strip()[:160], False
    # THE ROOM IS NOT THE MEMBERSHIP. Opening it made the orchestrator a member; the Crawler is
    # still outside it until somebody joins it, and #78 is the whole cost of leaving that to
    # the Crawler. Reported separately because a room that opened with the Crawler NOT in it is
    # a real, distinct state the brief has to describe honestly.
    # CONFINE THE TREE BEFORE THE CRAWLER JOINS (#123). After the open, because the room has to
    # exist to be the one it is confined to; before the join, because `join` is a restricted
    # verb and a re-spawn into a DIFFERENT room would otherwise be refused at its own join by
    # the list the previous spawn left behind. Recorded on the spawn record, so the dispatch
    # report and the campaign entry both carry it whichever way it went.
    record["restricted"] = restrict_crawler(cfg, record, channel)
    joined, join_detail = join_crawler(cfg, record, channel, session)
    if not joined:
        return True, "joined: no — %s" % join_detail, False
    return True, channel, True


def restrict_crawler(cfg, record, channel):
    """Confine the Crawler's tree to its own room with `<chat cli> restrict` (#123).

    llm_chat owns the rule: a project restricted this way, and any directory inside it, may
    say, join, open, topic, briefing, close, reopen, mode and delete only in the rooms named,
    whatever identity it posts as. Reading, `owed`, `channels` and `leave` stay open, and
    running it again REPLACES the list, so a re-spawn is the same call as a spawn.

    RUN FROM THE ORCHESTRATOR'S CHECKOUT, never the tree. A caller inside a restricted tree
    cannot run `restrict` at all, so a re-spawn run from the tree would be refused by the
    restriction it came to replace.

    A FAILURE DEGRADES, like a failed chat install: reported in the dispatch report and kept on
    the campaign entry, and the dispatch goes on. The restriction keeps a Crawler doing the
    ordinary thing out of rooms that are not its own; it is not what lets the Crawler do its
    work, and an llm_chat that predates `restrict` would otherwise refuse every launch.

    Returns {"rooms": [...], "applied": bool, "detail": str}.
    """
    rooms = [channel]
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return {"rooms": rooms, "applied": False, "detail": "no chat CLI configured"}
    wt = cfg.abspath(record["worktree"])
    try:
        p = subprocess.run([cli, "restrict", "--project", wt, "--rooms", ",".join(rooms)],
                           capture_output=True, text=True, timeout=60, cwd=cfg.root)
    except (OSError, subprocess.SubprocessError) as exc:            # noqa: BLE001
        return {"rooms": rooms, "applied": False, "detail": "restrict could not be run: %s" % exc}
    if p.returncode != 0:
        return {"rooms": rooms, "applied": False,
                "detail": "restrict exited %d: %s" % (p.returncode,
                                                      (p.stderr or p.stdout).strip()[:160])}
    return {"rooms": rooms, "applied": True, "detail": ",".join(rooms)}


def lift_restriction(cfg, path):
    """Lift any `restrict` on `path`. (ok, detail). Never raises.

    EVERY PATH THAT REMOVES A CRAWLER TREE CALLS THIS, after the tree is gone. llm_chat ignores
    an entry whose directory is missing, so a stale one does no harm while the path is empty —
    and comes back the moment a tree is made there again, confining a later spawn that was
    never launched. `--lift` on a missing path is a success, which is why it can run after the
    removal rather than before it, where a failed removal would leave a live tree unconfined.

    From the orchestrator's checkout, for the reason `restrict_crawler` gives. With no chat CLI
    configured there is nothing to lift: a tree can only be restricted through that CLI.
    """
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return True, "no chat CLI configured"
    try:
        p = subprocess.run([cli, "restrict", "--project", path, "--lift"],
                           capture_output=True, text=True, timeout=60, cwd=cfg.root)
    except (OSError, subprocess.SubprocessError) as exc:            # noqa: BLE001
        return False, "lift could not be run: %s" % exc
    if p.returncode != 0:
        return False, "lift exited %d: %s" % (p.returncode, (p.stderr or p.stdout).strip()[:160])
    return True, (p.stdout or "").strip()


def join_crawler(cfg, record, channel, session=None):
    """Join the Crawler to its OWN room, from the Crawler's project, before it starts (#78).

    THE REPORTED FAILURE. Three Crawlers in one session, every correction the orchestrator sent
    answered with `nobody else is in this room yet`, and `read --peek` later confirmed each
    message sat unread until after the Crawler had closed its leaf. One of those unread messages
    was the fix for a red check, which then survived into the PR and cost a full extra dispatch.
    Meanwhile `showrunner edit` refuses while a leaf is `in_progress` — correctly, since editing
    a brief under a Crawler working from it changes instructions already acted on. With chat
    also undelivered there was no correction path at all.

    WHY THE BRIEF DID NOT PREVENT IT. The brief told the Crawler to join. A Crawler goes
    straight to the work — the brief's own task section is what it is optimising for — and
    membership was the one part of "wired delivery into this worktree" that was not actually
    wired. Delivery that depends on the recipient volunteering is not delivery, and the
    asymmetry was ours: `spawn` already joined the room on the ORCHESTRATOR's behalf.

    WHY THE ORCHESTRATOR CAN DO THIS AT ALL, and WHERE — MEASURED against the real tool rather
    than read off its docs. llm_chat keys identity and membership to CLAUDE_CODE_SESSION_ID
    ("you are a SESSION, not a project") and records them under the calling project, in
    `.llm_chat/sessions/<the session>/joined.json`. The project-level `joined.json` is
    documented too, and is a READ-TIME FALLBACK that `join` does not write.

    AN EARLIER DRAFT OF THIS FUNCTION VERIFIED THAT PROJECT FILE, which the real `llm_chat join`
    leaves absent. Every real spawn would have reported the Crawler un-joined while the join had
    in fact succeeded, and every brief would have told an already-joined Crawler to join — a
    regression worse than the defect, arrived at by believing a paragraph. Caught by running the
    real binary against a throwaway room and looking at what appeared on disk.

    So the join needs BOTH the Crawler's project and the Crawler's session id, which showrunner
    already generates before launch — the same id `build_command` hands the process, so the
    membership lands exactly where that session's delivery hook looks. It must not be recorded
    under the ORCHESTRATOR's project or session: llm_chat warns that a shared record makes the
    delivery hook send one agent's messages to the other, and has the incident to go with it.

    AND THE MOMENT IS LAUNCH, not later. Joining starts you at the CURRENT END of the room, so a
    Crawler joined at spawn receives everything sent after it; one joined later silently misses
    whatever arrived in between, which is the same unread-correction failure wearing a
    different hat.

    Returns (joined, detail).
    """
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return False, "no chat CLI configured"
    wt = cfg.abspath(record["worktree"])
    if not wt or not os.path.isdir(wt):
        return False, "the Crawler has no worktree to join from"
    if not session:
        # NAMED, NOT GUESSED. Without the Crawler's session id the membership would land under
        # whatever session the ORCHESTRATOR is running as — the exact collision llm_chat warns
        # about, delivering this Crawler's messages to another agent. Refusing is the only safe
        # answer, and it is reported rather than swallowed.
        return False, ("no session id for the Crawler, so a join would record membership under "
                       "the orchestrator's session and deliver its messages to the wrong agent")
    env = crawler_env(wt, session)
    try:
        p = subprocess.run([cli, "join", channel, "--as", record["crawler"]],
                           capture_output=True, text=True, timeout=60, cwd=wt, env=env)
    except (OSError, subprocess.SubprocessError) as exc:            # noqa: BLE001
        return False, "join could not be run: %s" % exc
    said = (p.stdout + p.stderr).strip()
    # BOTH, NOT EITHER. The exit code alone cannot see a join that returns 0 and records
    # nothing; the record alone cannot see a join that FAILED beside a membership some earlier
    # spawn into this tree had already written. Requiring both fails closed, and the direction
    # matters: a Crawler wrongly reported as joined is told in its brief that it is already
    # reachable, will not join, and will read the resulting silence as the orchestrator having
    # nothing to say — which is worse than being told to join something it already joined.
    if p.returncode != 0 and "already" not in said.lower():
        return False, "join exited %d: %s" % (p.returncode, said[:140])
    # VERIFIED AGAINST THE RECORD, NOT THE EXIT CODE, for the same reason `provision_chat`
    # reads settings.local.json instead of trusting its installer: the thing that matters is a
    # membership the delivery hook will find, and that is a fact we can read. A join that
    # exits 0 and records nothing is precisely the "reported success" this repo keeps catching.
    # The SESSION file is where `join` writes; the project file is the documented read-time
    # fallback a pre-session checkout may still carry. Both are read, so this keeps answering if
    # llm_chat moves back, and NEITHER being present is a real "not joined" rather than an error.
    rooms = {}
    for candidate in (os.path.join(wt, ".llm_chat", "sessions", session, "joined.json"),
                      os.path.join(wt, ".llm_chat", "joined.json")):
        try:
            with open(candidate) as fh:
                rooms = json.load(fh)
            break
        except (OSError, ValueError):
            continue
    if not rooms:
        return False, "no membership recorded in the worktree: %s" % (said[:120] or "no output")
    got = (rooms.get(channel) or {}).get("identity")
    if got != record["crawler"]:
        return False, ("the worktree records %r in %s, not %r"
                       % (got, channel, record["crawler"]))
    return True, channel


def open_channel(cfg, record, session=None):
    """Name the room AND open it, and return WHICH of those actually happened.

    Returns `(channel, opened, detail)`. `channel` is None when chat is switched off; otherwise
    it is the name, and `opened` says whether a room by that name now exists.

    SPLIT OUT OF `launch` SO THE BRIEF CAN BE WRITTEN AFTER THE ROOM IS OPENED, NOT BEFORE.
    `channel_for` returns a NAME whenever `chat.enabled` is true and knows nothing about
    whether provisioning worked, and the brief used to be authored from that bare name — so
    one `spawn` told a Crawler "the orchestrator opened a channel for you" in the brief and
    reported `chat not wired: channel not opened` in its own dispatch report, four lines
    apart, on the same run. Observed four times in one campaign.

    `provision_chat` already carries the lesson for the REPORT: a name is not a room, and
    reporting one as if it were is a claim about a thing that was never made. This is the
    function that lets the BRIEF carry it too, and the only thing that makes that possible is
    that it runs before the sentence rather than after it.
    """
    channel = channel_for(cfg, record)
    if not channel:
        return None, False, "disabled", False
    opened, detail, joined = provision_chat(cfg, record, channel, session)
    return channel, opened, detail, joined


def wire_stop_gate(cfg, record):
    """Give the Crawler's own tree a turn-end trigger that runs showrunner's stop gate.

    `stop-gate` refuses a turn-end while this Crawler's leaf is still claimed and open, and it
    has existed since the beginning — presented in llms.txt under "The gates, as hooks", which
    is a claim about wiring that had no path into a Crawler at all. The gate was real and
    unreachable, so a launched Crawler could end its session with its leaf open and nothing
    would stop it. A gate nobody can wire is documentation.

    Written into the WORKTREE's harness triggers, merged rather than replaced, because the
    harness's trigger file is its own and a project may already have one. Reports rather than
    raises: a Crawler that starts without a turn-end gate is degraded, not broken, and refusing
    to dispatch over it would be the guard doing more damage than the gap.
    """
    wt = cfg.abspath(record["worktree"])
    tf = os.path.join(wt, ".game_loop", "triggers.json")
    if not os.path.isdir(os.path.dirname(tf)):
        return False, "no harness dir in the worktree — nothing to wire a turn-end gate into"
    from .brief import sr_bin
    sr = sr_bin(cfg)   # resolved, not assumed — the same dead-path bug lived here too
    # NO timeout_sec, deliberately. This ran with an explicit 30, and the harness honours an
    # explicit value uncapped — so showrunner was overriding a 10s default the layer below had
    # chosen for a reason it stated: this trigger runs on EVERY turn-end, and a timeout there
    # fails open, which is a turn ending unchecked rather than a refusal. How long a turn-end
    # may be held is the harness's concept and its budget to spend. Omitting the key means a
    # retune there reaches every Crawler here without anyone remembering to follow it.
    # --leaf IS THE WHOLE POINT OF WRITING IT PER TREE. Without it the gate asks "is any leaf
    # open in this campaign" and every Crawler in a wave is gated on every sibling, so with N
    # dispatched, N-1 are structurally guaranteed to be refused — and a headless Crawler has no
    # next turn in which to act on the refusal. This file already writes an absolute path here;
    # naming the leaf costs nothing and is the exact answer to "whose turn-end is this".
    entry = {"name": "showrunner-stop-gate",
             "command": "%s stop-gate --leaf %s" % (sr, record["leaf"])}
    try:
        data = {}
        if os.path.exists(tf):
            with open(tf) as fh:
                data = json.load(fh) or {}
        stops = [t for t in (data.get("stop") or []) if t.get("name") != entry["name"]]
        data["stop"] = stops + [entry]
        with open(tf, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
    except (OSError, ValueError) as exc:
        return False, "could not wire the turn-end gate: %s" % exc
    return True, entry["command"]


def claude_bin(cfg):
    """The binary `spawn --launch` starts, from config, defaulting to `claude` on PATH.

    IT WAS HARDCODED, and that made the whole parallel lane unavailable on a machine where the
    only `claude` is the one bundled inside the editor extension — not on PATH, no standalone
    install, no package-manager formula. Reported by a consumer for whom EVERY `spawn --launch`
    failed, with nothing in `doctor` catching it: the first sign was a failed spawn that had
    already mutated the campaign.

    `dispatch_config` already carries `permission_mode`, `default_model`, `models_by_lane` and
    `claude_args`, and the same file names an absolute path for the chat CLI. The launch binary
    was the one thing that could not be pointed at.

    Machine-specific by nature, so `.showrunner/config.local.json` is where an absolute path
    belongs — the extension directory carries its version and is replaced on update, which is
    the same trap a pinned path has everywhere else.
    """
    return (dispatch_config(cfg).get("claude_bin") or "claude")


def build_command(cfg, record, model, session_id, prompt):
    """The argv for one Crawler. Separated from launching so it can be asserted without
    starting a real session, which costs money and a worktree."""
    dcfg = dispatch_config(cfg)
    cmd = [claude_bin(cfg), "-p", prompt,
           "--session-id", session_id,
           "--permission-mode", dcfg.get("permission_mode") or DEFAULT_PERMISSION_MODE,
           "-n", record["crawler"]]
    if model:
        cmd += ["--model", model]
    for extra in dcfg.get("claude_args") or []:
        cmd.append(extra)
    return cmd


def prompt_bytes(prompt):
    """The bytes a session reads as its prompt: what argv carried. `os.fsencode` encodes argv
    with surrogateescape, so a prompt holding an undecodable byte reaches stdin as that byte
    instead of raising."""
    try:
        return (prompt or "").encode("utf-8", "surrogateescape")
    except UnicodeEncodeError as exc:
        raise Refused("the prompt cannot be encoded for the session's stdin (%s); nothing was "
                      "started" % exc, code=3)


def prompt_file(prompt):
    """An open, rewound, anonymous file holding `prompt_bytes(prompt)`, for a session's stdin.

    A Crawler's brief on its command line is read by `ps`, `pgrep -f` and `pkill -f`, so a
    `pkill -f` naming a file a brief mentions killed every Crawler whose brief mentions it. On
    stdin it is on no command line. A regular file rather than a pipe: the child reads to EOF
    whenever it likes and nothing blocks on a writer. `TemporaryFile` has no name on POSIX, so
    nothing is left to delete; the kernel frees it when the last handle closes. Raises OSError
    when it cannot be written, which callers treat as a failed start.
    """
    fh = tempfile.TemporaryFile()
    try:
        fh.write(prompt_bytes(prompt))
        fh.flush()
        fh.seek(0)
    except BaseException:
        fh.close()
        raise
    return fh


def start_session(argv, prompt, cwd, log_fh, env):
    """Start `argv` with `prompt` on its stdin, as `launch` and `_resume` both do. Raises OSError
    when the prompt file cannot be written or the process cannot start; in either case nothing
    has started. The parent's handle on the file is closed here; the child keeps its own."""
    with prompt_file(prompt) as stdin:
        return subprocess.Popen(argv, cwd=cwd, stdout=log_fh, stderr=subprocess.STDOUT,
                                stdin=stdin, start_new_session=True, env=env)


# A Crawler is not hosted by SRCode and nobody reads it live; see crawler_env.
CRAWLER_ENV_DROPPED = ("SRCODE_HOST", "SRCODE_STATUSLINE")

# crawler_env's default: the inherited SRCODE_TOKEN, unchanged.
KEEP_TOKEN = object()


def running_bin():
    """The absolute path of the showrunner executable running this code, or None.

    The entrypoint finds its library at `<root>/lib` (beside `bin/`) or at `bin/lib`, so the
    executable is `<root>/bin/showrunner` or `<bin>/showrunner`. Only an existing, executable
    file is returned: a path that does not run is worse than none, because a tool would trust it.
    """
    lib = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for cand in (os.path.join(os.path.dirname(lib), "bin", "showrunner"),
                 os.path.join(os.path.dirname(lib), "showrunner")):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def crawler_env(wt, session, srcode_token=KEEP_TOKEN):
    """The environment a process acting AS a Crawler runs in: its own tree, its own session.

    Inherited, CLAUDE_PROJECT_DIR names the ORCHESTRATOR's checkout, and Claude Code keeps an
    inherited value in its Bash tool. MEASURED with a throwaway `claude -p` started with
    CLAUDE_PROJECT_DIR=<elsewhere> and CLAUDE_CODE_SESSION_ID=<another session>: Bash printed
    <elsewhere>, while hooks (SessionStart, PreToolUse, Stop) and MCP servers were handed the
    session's own project dir, and BOTH saw the session's own id. So the hooks were never wrong
    and the Bash tool always was: a Crawler's `llm_chat say` resolved the main checkout's
    identity and session state, where its room is not joined, and refused twice.

    The session id is set as well although Claude Code overrides it today: the variable is what
    llm_chat and game_loop key identity to, and an orchestrator's id surviving into a child
    would write under the orchestrator's identity the moment that override stopped.

    SHOWRUNNER_CRAWLER is the marker a rule keys on to tell a Crawler's session from the
    orchestrator's, and it carries the same session id because its other reader, `lock guard`,
    compares it to a lock holder's `session` — which `lock run` and `lock acquire` record from
    this variable. One value serves both: a presence probe needs only that it is non-empty.
    MEASURED the way the note above was: a throwaway `claude -p` started with it set printed the
    value from SessionStart and PreToolUse hooks as well as from Bash.

    SRCODE_HOST and SRCODE_STATUSLINE are dropped: they say SRCode hosts this session and a
    person reads it, and a Crawler is neither. The rest of SRCODE_* stays, since SRCode's
    Crawler ask-first hook needs SRCODE_CLI, SRCODE_SERVER and SRCODE_TOKEN. That split is
    SRCode's owner's decision. Everything else is inherited unchanged.

    `srcode_token` is what `crawler_srcode_token` decided for the Crawler's session itself:
    KEEP_TOKEN leaves the inherited SRCODE_TOKEN, None drops it, and a string replaces it.
    """
    # SHOWRUNNER_SESSION is set to the Crawler's id because `caller_session`, four cli.py
    # readers and whoami.sh read it ahead of the harness's variable, and a role claim is matched
    # by session before the campaign record: inherited from an orchestrator that exported it, it
    # made every Crawler resolve as that orchestrator's seat. A `claude` the Crawler starts by
    # hand rather than through `spawn` inherits this value and so resolves as the Crawler.
    env = dict(os.environ, CLAUDE_PROJECT_DIR=wt, CLAUDE_CODE_SESSION_ID=session,
               SHOWRUNNER_CRAWLER=session, SHOWRUNNER_SESSION=session)
    # SHOWRUNNER_BIN: the showrunner that owns this Crawler's session. A tool asking a question
    # of it (`design status`) cannot find it by looking for `.showrunner/bin`, because a repo
    # running showrunner centrally or from `.showrunner_self` has none, so it is handed over.
    sr = running_bin()
    if sr:
        env["SHOWRUNNER_BIN"] = sr
    for name in CRAWLER_ENV_DROPPED:
        env.pop(name, None)
    # THE CAMPAIGN TRAVELS BY SESSION BINDING, NOT BY INHERITANCE. `spawn --launch` binds the
    # child's session to the campaign that dispatched it before the process exists, and that
    # binding is what its hooks read. An inherited SHOWRUNNER_CAMPAIGN outranks the binding, so
    # a grandchild dispatched by a Crawler would inherit its GRANDPARENT's campaign, whose record
    # does not name its tree — every write denied. Dropped, so that in a Crawler the variable
    # is present only when somebody set it on purpose, which is what makes it an override.
    env.pop("SHOWRUNNER_CAMPAIGN", None)
    if srcode_token is None:
        env.pop("SRCODE_TOKEN", None)
    elif srcode_token is not KEEP_TOKEN:
        env["SRCODE_TOKEN"] = srcode_token
    return env



# FUNDING: which account pays for a Crawler's session. `inherited` is what `launch` records: the
# Crawler runs on whatever ANTHROPIC_* its launcher carried, unchanged. `key` and `plan` are set
# only by `relaunch`, and every later `resume` of that Crawler keeps them.
FUNDING_INHERITED = "inherited"
FUNDING_KEY = "key"
FUNDING_PLAN = "plan"
FUNDINGS = (FUNDING_KEY, FUNDING_PLAN)

# The names an env-file may set. ANTHROPIC_API_KEY is the one variable key funding needs; a name
# that funding does not need is refused rather than carried, so the file cannot become a general
# way to put secrets into a Crawler's environment.
ENV_FILE_NAMES = ("ANTHROPIC_API_KEY",)

# Removed under BOTH fundings before the chosen one is applied. ANTHROPIC_AUTH_TOKEN is here
# because Claude Code prefers it to ANTHROPIC_API_KEY: an inherited one would make `plan` not the
# plan and `key` not the file's key. SRCODE_KEY_SESSION is re-set to the Crawler's own id on key.
FUNDING_STRIPPED = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "SRCODE_KEY_SESSION")


def read_env_file(path):
    """{name: value} from a funding env-file. Refuses, never echoing a value, when the file:

    - cannot be opened or is not a regular file;
    - has ANY group or other permission bit (`chmod 600` is the fix). Readable leaks the key to
      another user; writable lets another user swap in theirs;
    - has a line that is not `NAME=value` (blank lines and `#` comments are allowed);
    - names anything outside ENV_FILE_NAMES, or sets no non-empty ANTHROPIC_API_KEY.

    Read at each launch and never stored: the record keeps the PATH, the value lives only in
    the file and the child's environment.
    """
    import stat as _stat
    if not path:
        raise Refused("key funding needs an env-file (`--env-file <path>`) holding "
                      "ANTHROPIC_API_KEY=<key>", code=2)
    path = os.path.abspath(os.path.expanduser(path))
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        raise Refused("cannot read the funding env-file %s (%s). It is read at every launch of "
                      "a key-funded Crawler, so a missing file refuses rather than starting the "
                      "session on the plan. Restore it, or `relaunch <leaf> --funding plan`."
                      % (path, exc.strerror or exc), code=3)
    try:
        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            raise Refused("the funding env-file %s is not a regular file" % path, code=3)
        if st.st_mode & 0o077:
            raise Refused("the funding env-file %s is mode %03o: group- or world-readable (or "
                          "writable). It holds an API key, so only its owner may read it; run "
                          "`chmod 600 %s`." % (path, _stat.S_IMODE(st.st_mode), path), code=3)
        with os.fdopen(fd, "r", errors="replace") as fh:
            fd = None
            text = fh.read()
    finally:
        if fd is not None:
            os.close(fd)
    values = {}
    for n, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        name, eq, value = stripped.partition("=")
        name = name.strip()
        if not eq or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            raise Refused("the funding env-file %s line %d is not NAME=value" % (path, n), code=3)
        if name not in ENV_FILE_NAMES:
            raise Refused("the funding env-file %s sets %s; it may set only %s, the names key "
                          "funding needs" % (path, name, ", ".join(ENV_FILE_NAMES)), code=3)
        values[name] = value.strip()
    if not values.get("ANTHROPIC_API_KEY"):
        raise Refused("the funding env-file %s sets no ANTHROPIC_API_KEY" % path, code=3)
    return values


def funding_env(funding, env_file, session):
    """({name: value} to set, names to drop) for a Crawler's session under `funding`.

    `inherited` (or None, a record from before funding was recorded) changes nothing. `plan`
    drops every FUNDING_STRIPPED name, inherited values included. `key` drops them too, then
    sets the file's ANTHROPIC_API_KEY and SRCODE_KEY_SESSION=<this session's id>: game_loop
    exempts a session from the usage park only when that variable EQUALS the session's own id.
    """
    if funding == FUNDING_PLAN:
        return {}, FUNDING_STRIPPED
    if funding == FUNDING_KEY:
        values = read_env_file(env_file)
        return dict(values, SRCODE_KEY_SESSION=session), FUNDING_STRIPPED
    return {}, ()


def _session_env(cfg, entry, wt, session, srcode_token, funding_set, funding_drop):
    env = dict(crawler_env(wt, session, srcode_token), **galley.crawler_env(cfg, entry))
    for name in funding_drop:
        env.pop(name, None)
    env.update(funding_set)
    return env

def crawler_srcode_token(cfg, wt):
    """The SRCODE_TOKEN decision alone; see crawler_srcode."""
    return crawler_srcode(cfg, wt)[0]


def crawler_srcode(cfg, wt):
    """(token, settings) for a Crawler's session. `token` is KEEP_TOKEN, None (dropped) or a new
    token; `settings` is the host's per-session settings as a dict, or None when it named none.

    Inherited, SRCODE_TOKEN is the orchestrator's own session token, and with it a Crawler
    can `srcode decide`, `pin` or `forward` as the orchestrator. `srcode crawler-settings
    --json` mints one from that session that SRCode accepts only for `ask-first --crawler`
    and `GET /resources`, and that cannot mint another. It dies with the orchestrator's
    SRCode session, as the inherited token does, so the swap narrows the scope and leaves the
    lifetime as it was.

    A CLI that does not list crawler-settings in `capabilities`, or no SRCODE_CLI at all,
    leaves the environment as it was. When the mint fails, the orchestrator's token is never
    the fallback. If `dispatch.claude_args` registers the ask-first hook, this refuses: the
    hook denies every call when it cannot reach SRCode, so the Crawler could do nothing.
    Without the hook, SRCODE_TOKEN is dropped and the Crawler launches.

    The answer's `settings` names the file the host made for this session. It is read here, so a
    file that cannot be used refuses before anything moves (read_session_settings), and the
    ask-first check below searches it too, since apply_session_settings passes it.
    """
    cli = os.environ.get("SRCODE_CLI")
    if not cli:
        return KEEP_TOKEN, None
    try:
        caps = subprocess.run([cli, "capabilities"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return KEEP_TOKEN, None
    if caps.returncode != 0 or "crawler-settings" not in caps.stdout.split():
        return KEEP_TOKEN, None
    why = None
    answer = {}
    try:
        p = subprocess.run([cli, "crawler-settings", "--json"], capture_output=True, text=True,
                           timeout=60)
        answer = json.loads(p.stdout) if p.returncode == 0 else {}
        token = answer.get("token")
        if p.returncode != 0:
            why = "exited %d: %s" % (p.returncode, (p.stderr or p.stdout).strip()[:200])
        elif not isinstance(token, str) or not token:
            why = "printed no token"
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
        why = "could not be read: %s" % exc
    settings = read_session_settings(answer.get("settings"), wt) if isinstance(answer, dict) \
        else None
    if why is None:
        return token, settings
    if registers_ask_first(cfg, wt, settings):
        raise Refused("SRCode did not mint a Crawler token (`srcode crawler-settings --json` %s). "
                      "the settings it would launch with register the ask-first hook, which denies every "
                      "call it cannot send to SRCode, so the Crawler could not run a single "
                      "tool. It is not given the orchestrator's token instead. Check that "
                      "SRCode is running and this session is one it hosts (`srcode doctor`)."
                      % why)
    return None, settings


def registers_ask_first(cfg, wt, extra=None):
    """Whether the settings a Crawler is passed register SRCode's `ask-first --crawler` hook:
    `dispatch.claude_args`, and `extra`, the host's per-session settings merged into them.

    Read the way SRCode's CrawlerCoverageReader reads it: each `--settings` value, inline
    JSON or a file (relative to the tree, where the Crawler starts), searched for the
    command. A value that cannot be read counts as registering it, so a mint failure refuses
    rather than launching a Crawler whose every call might be denied.
    """
    if extra is not None and "ask-first --crawler" in json.dumps(extra):
        return True
    args = [a for a in (dispatch_config(cfg).get("claude_args") or []) if isinstance(a, str)]
    for i, arg in enumerate(args):
        if arg == "--settings":
            value = args[i + 1] if i + 1 < len(args) else None
        elif arg.startswith("--settings="):
            value = arg[len("--settings="):]
        else:
            continue
        if value is None:
            return True
        text = value
        if not value.lstrip().startswith("{"):
            try:
                with open(value if os.path.isabs(value) else os.path.join(wt, value)) as fh:
                    text = fh.read()
            except OSError:
                return True
        if "ask-first --crawler" in text:
            return True
    return False


# The settings file a Crawler launches with when the host names one, in its scratch.
SESSION_SETTINGS_FILE = "crawler-settings.json"


def _settings_values(args):
    """[(index, consumed, value)] for every `--settings X` / `--settings=X` in `args`. `value`
    is None for a trailing `--settings` with nothing after it."""
    out = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--settings":
            out.append((i, 2, args[i + 1] if i + 1 < len(args) else None))
            i += 2
            continue
        if isinstance(arg, str) and arg.startswith("--settings="):
            out.append((i, 1, arg[len("--settings="):]))
        i += 1
    return out


def _read_settings_text(value, wt):
    """The text of one `--settings` value: inline JSON as-is, else the file it names, relative
    to the tree. Raises OSError for a file that cannot be read."""
    if value.lstrip().startswith("{"):
        return value
    path = os.path.expanduser(value)
    with open(path if os.path.isabs(path) else os.path.join(wt, path)) as fh:
        return fh.read()


def merge_settings(base, extra):
    """`extra` (the host's per-session settings) merged over `base` (the project's).

    Objects merge key by key. Arrays keep every base element, then add each `extra` element not
    already present, so the hooks of both survive and the same file merged with itself adds no
    second copy of a hook. Anything else, a type mismatch included, takes `extra`'s value: a
    scalar both set and an `env` name both set are the per-session file's.
    """
    if isinstance(base, dict) and isinstance(extra, dict):
        out = dict(base)
        for key, value in extra.items():
            out[key] = merge_settings(base[key], value) if key in base else value
        return out
    if isinstance(base, list) and isinstance(extra, list):
        out = list(base)
        for item in extra:
            if item not in out:
                out.append(item)
        return out
    return extra


def read_session_settings(value, wt):
    """The host's per-session settings as a dict, None when it named none. Refuses when it named
    one that cannot be read: launching on the project file alone is the case that hands an
    agent's Crawler a key helper that agent must not have."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise Refused("`srcode crawler-settings --json` answered settings=%s, not a path. The "
                      "Crawler is not launched on the project-wide settings alone, which may "
                      "carry a key helper its agent must not have." % json.dumps(value)[:120],
                      code=3)
    path = os.path.expanduser(value)
    path = path if os.path.isabs(path) else os.path.join(wt, path)
    why = None
    try:
        with open(path) as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            why = "it is not a JSON object"
    except OSError as exc:
        why = exc.strerror or str(exc)
    except ValueError as exc:
        why = "it is not JSON: %s" % exc
    if why:
        raise Refused("SRCode named %s as this Crawler's settings, and it cannot be used (%s). "
                      "The Crawler is not launched on the project-wide settings alone, which "
                      "may carry a key helper its agent must not have." % (path, why), code=3)
    return data


def apply_session_settings(cfg, record, wt, cmd, extra):
    """`cmd` with its `--settings` replaced by ONE: the project's merged with `extra`.

    Claude Code applies only the LAST `--settings` it is given (measured, 2.1.337), so a second
    flag would drop the project's hooks. The base is that last value from `dispatch.claude_args`.
    The merge is written to the Crawler's scratch, mode 0600, and named by absolute path.
    `extra` None returns `cmd` unchanged.
    """
    if extra is None:
        return cmd
    # build_command appends claude_args LAST, so only that tail is searched: the prompt and the
    # Crawler's name come earlier and are never read as flags.
    args = list(dispatch_config(cfg).get("claude_args") or [])
    head, tail = cmd[:len(cmd) - len(args)], cmd[len(cmd) - len(args):]
    found = _settings_values(tail)
    base = {}
    if found:
        value = found[-1][2]
        try:
            if not isinstance(value, str):
                raise ValueError("`--settings` has no value")
            base = json.loads(_read_settings_text(value, wt))
            if not isinstance(base, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as exc:
            raise Refused("dispatch.claude_args names --settings %s, which cannot be read to "
                          "merge with the host's per-session settings (%s)" % (value, exc),
                          code=3)
    drop = set()
    for i, n, _ in found:
        drop.update(range(i, i + n))
    out = head + [a for i, a in enumerate(tail) if i not in drop]
    scratch = cfg.abspath(record["scratch"])
    os.makedirs(scratch, exist_ok=True)
    path = os.path.join(scratch, SESSION_SETTINGS_FILE)
    tmp = path + ".next"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(merge_settings(base, extra), fh, indent=2, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return out + ["--settings", path]


def new_session_id():
    """Generated by the CALLER, before the claim is taken.

    The claim, the campaign record and the process must all name the same session or the
    orchestrator has two ideas of who is doing the work. Claude Code accepts `--session-id`,
    so this is knowable up front rather than read back from a process that may already have
    died — which is the only version of this that has no window in it.
    """
    return str(uuid.uuid4())


def launch(cfg, record, decision, brief, session_id, dry_run=False, chat=None):
    """Record first, then start. See the module docstring for why that order is not cosmetic.

    `chat` is an already-taken `open_channel` result, `(channel, opened, detail, joined)`. The caller
    passes it when it opened the room ITSELF, before writing the brief — which `spawn` must do,
    because the brief asserts the room exists and the brief is authored once. Opening it again
    here would be a second `open` on a live room, and worse would let the brief and the dispatch
    report disagree about whether it worked, which is exactly the split this parameter closes.
    Left None, this provisions the room itself, so a caller with no brief to write is unchanged.
    """
    wt = cfg.abspath(record["worktree"])
    if not os.path.isdir(wt):
        raise Refused("worktree %s does not exist — spawn it before dispatching" % wt)

    from . import provider as _provider
    prov = _provider.for_record(record)
    model = resolve_model(cfg, decision)
    channel = chat[0] if chat is not None else channel_for(cfg, record)
    cmd = prov.command(cfg, record, model, brief, session=session_id)
    argv = prov.stdin_argv(cmd, brief)
    stdin_bytes = len(prompt_bytes(brief))

    if dry_run:
        return {"session": session_id, "model": model, "channel": channel,
                "cmd": cmd, "argv": argv, "stdin_bytes": stdin_bytes,
                "launched": False, "why": "dry run"}

    # Before the record moves: a refusal here leaves the campaign as it was. The environment is
    # built here too, because a provider can refuse it.
    srcode_token, session_settings = crawler_srcode(cfg, wt)
    env = prov.env(cfg, record, wt, session=session_id, srcode_token=srcode_token,
                   funding=funding_env(FUNDING_INHERITED, None, session_id))
    cmd = apply_session_settings(cfg, record, wt, cmd, session_settings)
    argv = prov.stdin_argv(cmd, brief)

    # The record names a session that does not exist yet. That is the intended window: a
    # record with no process is visible to reconcile; a process with no record is not.
    campaign.set_state(cfg, record["crawler"], "dispatching",
                       session=session_id, model_declared=model, channel=channel,
                       funding=FUNDING_INHERITED, funding_changed_at=now(),
                       funding_env_file=None)

    gate_ok, gate_detail = wire_stop_gate(cfg, record)

    chat_ok, chat_detail, _joined = (False, "disabled", False)
    if chat is not None:
        _, chat_ok, chat_detail, _joined = chat
    elif channel:
        chat_ok, chat_detail, _joined = provision_chat(cfg, record, channel, session_id)

    # THE LAST MOMENT THE TREE IS STILL ONLY SHOWRUNNER'S (#99): the stop gate and chat wiring
    # above write into it too, and none of that is the Crawler's work.
    from . import worktree as _worktree
    _prov = _worktree.provisioning_fingerprint(wt)
    if _prov is not None:
        campaign.set_state(cfg, record["crawler"], "dispatching", provisioned_files=_prov)

    log = os.path.join(cfg.abspath(record["scratch"]), "session.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    offset = _log_size(log)
    try:
        with open(log, "ab") as fh:
            proc = start_session(argv, brief, wt, fh, env)
    except OSError as exc:
        campaign.set_state(cfg, record["crawler"], "dispatch-failed", error=str(exc))
        raise Refused("could not start a session for %s: %s" % (record["crawler"], exc))

    # `pid_started` is what makes this pid checkable days later (#88): a pid alone names a slot
    # the OS will hand to somebody else, and `reap` acts on it. `boot` travels WITH the pid
    # (#135): `live` and `lingering` scope a pid by the boot recorded beside it, and the one
    # `record_spawn` wrote names the boot the record was made in, not the one this process runs in.
    campaign.set_state(cfg, record["crawler"], "running", pid=proc.pid, boot=boot_token(),
                       dispatched_at=now(), pid_started=process_started(proc.pid),
                       restricted=record.get("restricted"), log_offset=offset)
    first = confirm_first_turn(cfg, record["crawler"], proc, log, offset)
    return {"session": session_id, "model": model,
            "channel": channel if (chat_ok and _joined) else None,
            "restricted": record.get("restricted"),
            "joined": bool(_joined), "chat": chat_detail, "cmd": cmd, "argv": argv,
            "stdin_bytes": stdin_bytes, "pid": proc.pid, "log": rel(log, cfg.root),
            "stop_gate": gate_detail if gate_ok else None, "launched": True,
            "first_turn": first}


def resume(cfg, entry, decision, prompt, dry_run=False):
    """Restart a Crawler's RECORDED session in its EXISTING worktree (#97).

    A Crawler stopped by a spend limit, a usage window or a crash holds uncommitted work in its
    tree, and `spawn` would cut a NEW tree from the primary checkout — abandoning it. The
    reported workaround was `claude -p ... --resume <session>` by hand plus a hand-edited
    campaign record, and the result was invisible to `waiting`: the record's pid had no
    `pid_started`, so a process started after the original dispatch read as a recycled pid.

    Refuses when the tree is gone, when no session was recorded, and when a live process
    already owns the session — two processes resuming one session is two writers of one
    transcript. Records the new pid WITH its start time, so `waiting`, `reap` and the watchdog
    see it as this Crawler's.

    KEEPS THE RECORDED FUNDING. A Crawler `relaunch` moved onto a key resumes on that key, by
    re-reading the recorded env-file, and refuses when the file is gone rather than starting on
    the plan; one moved onto the plan resumes with the funding variables stripped.
    """
    with _resume_lock(cfg, entry, dry_run):
        return _resume(cfg, entry, decision, prompt, dry_run=dry_run)


class _resume_lock(object):
    """One resume or relaunch of a Crawler at a time: a non-blocking flock in its scratch.

    `live` cannot see a process that a concurrent call is about to start, so two calls racing
    past it would both start one. The second is refused instead. The fd is not inherited by the
    child (Python opens it close-on-exec), so the lock ends with this call, not the session.
    """

    def __init__(self, cfg, entry, dry_run):
        self.path = None
        if not dry_run and entry.get("scratch"):
            self.path = os.path.join(cfg.abspath(entry["scratch"]), ".resume.lock")
        self.fd = None
        self.name = entry.get("crawler")

    def __enter__(self):
        if self.path is None:
            return self
        try:
            import fcntl
        except ImportError:  # pragma: no cover - no flock on this platform
            return self
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd)
            self.fd = None
            raise Refused("another resume or relaunch of %s is in progress; starting a second "
                          "would put two writers on one session" % self.name, code=3)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        return False


def _resume(cfg, entry, decision, prompt, dry_run=False, funding=None, env_file=None, was=None):
    from . import provider as _provider
    prov = _provider.for_record(entry)
    wt = cfg.abspath(entry.get("worktree") or "")
    if not entry.get("worktree") or not os.path.isdir(wt):
        raise Refused("%s has no worktree at %s — nothing to resume; `spawn` makes a new one"
                      % (entry.get("crawler"), wt or "?"), code=3)
    session_id = entry.get("session")
    if not session_id:
        raise Refused("%s has no recorded session, so there is nothing to resume — it was "
                      "spawned without --launch" % entry.get("crawler"), code=3)
    if campaign.live(entry):
        raise Refused("%s's session %s is still owned by a LIVE process (pid %s). Resuming it "
                      "would put two writers on one session. Message it, or wait for it to "
                      "exit." % (entry.get("crawler"), session_id, entry.get("pid")), code=3)
    changing = funding is not None
    if not changing:
        funding = entry.get("funding") or FUNDING_INHERITED
        env_file = entry.get("funding_env_file")
    # Before anything moves: a key-funded Crawler whose file is gone or loose refuses here.
    funding_set, funding_drop = funding_env(funding, env_file, session_id)
    model = entry.get("model_declared") or resolve_model(cfg, decision)
    cmd = prov.resume_command(cfg, entry, model, prompt, session=session_id,
                              thread=entry.get("thread"))
    argv = prov.stdin_argv(cmd, prompt)
    stdin_bytes = len(prompt_bytes(prompt))
    if dry_run:
        return {"session": session_id, "model": model, "cmd": cmd, "argv": argv,
                "stdin_bytes": stdin_bytes, "launched": False,
                "worktree": wt, "funding": funding}
    # RE-ASKED AT EVERY RESUME: the host's per-session settings follow its agent's current
    # funding, which can have flipped since the spawn. Asked, and the environment built, before
    # the tree is touched: both can refuse.
    srcode_token, session_settings = crawler_srcode(cfg, wt)
    env = prov.env(cfg, entry, wt, session=session_id, srcode_token=srcode_token,
                   funding=(funding_set, funding_drop))
    # A tree spawned before `provision_bin` existed has no `.showrunner/bin`; the session
    # resumes into a verify step that names it, so the link lands first. Idempotent.
    from . import worktree as _wt
    provisioned = _wt.provision_bin(cfg, wt)
    cmd = apply_session_settings(cfg, entry, wt, cmd, session_settings)
    argv = prov.stdin_argv(cmd, prompt)
    log = os.path.join(cfg.abspath(entry["scratch"]), "session.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    offset = _log_size(log)
    try:
        with open(log, "ab") as fh:
            proc = start_session(argv, prompt, wt, fh, env)
    except OSError as exc:
        raise Refused("could not resume %s: %s" % (entry.get("crawler"), exc))
    # A NEW PID IS A NEW BOOT'S PID (#135). Resume exists for the Crawler stopped by a crash or a
    # reboot; keeping the spawn's token made the resumed process read as dead to `live`, and the
    # waker then advised a second `resume` onto the same tree.
    extra = {}
    if changing:
        extra = {"funding": funding, "funding_changed_at": now(),
                 "funding_env_file": (os.path.abspath(os.path.expanduser(env_file))
                                      if funding == FUNDING_KEY else None)}
    campaign.set_state(cfg, entry["crawler"], "running", pid=proc.pid, boot=boot_token(),
                       dispatched_at=now(),
                       pid_started=process_started(proc.pid), resumed_at=now(),
                       resumes=int(entry.get("resumes") or 0) + 1, log_offset=offset, **extra)
    if changing:
        # No key and no path: the event says WHICH funding, which is all a viewer needs.
        from . import events as _events
        _events.emit(cfg, "crawler.funding", {"crawler": entry.get("crawler"),
                                              "leaf": entry.get("leaf"), "session": session_id,
                                              "funding": funding, "was": was})
    first = confirm_first_turn(cfg, entry["crawler"], proc, log, offset)
    return {"session": session_id, "model": model, "cmd": cmd, "argv": argv,
            "stdin_bytes": stdin_bytes, "pid": proc.pid,
            "log": rel(log, cfg.root), "launched": True, "worktree": wt, "first_turn": first,
            "provisioned": provisioned, "funding": funding}


def relaunch_prompt(funding, stopped, inflight, prompt=None):
    """What a relaunched session is told first: why it restarted, and what did not finish.

    `inflight` is `util.transcript_in_flight`'s (state, text). An unreadable transcript is said
    to be unreadable — never reported as "nothing was in flight".
    """
    state, text = inflight
    why = ("This session was relaunched by the orchestrator to change its funding to %s (%s)."
           % (funding, "API key" if funding == FUNDING_KEY else "the subscription plan"))
    if stopped:
        why += " Its process was stopped with SIGTERM to do that."
    else:
        why += " It was not running when it was relaunched."
    if state == "in_flight":
        why += (" Your last tool call did not complete: %s — it returned no result, so check "
                "what it did before relying on it, and rerun it if needed." % text)
    elif state == "none":
        why += " No tool call was in flight; every call you made returned."
    else:
        why += (" Whether a tool call was in flight could not be read from the transcript (%s); "
                "treat your last call as possibly incomplete." % (text or "no transcript"))
    return why + ("\n\n" + prompt if prompt else "")


def _relaunch_reader(cfg, entry, decision, funding, env_file, prompt):
    """The transcript reader for `relaunch`, made after asking the provider every question
    `_resume` will ask it, so each refusal it can make is made now. `_resume` asks again with the
    real prompt; a provider's answers do not depend on the prompt."""
    from . import provider as _provider
    prov = _provider.for_record(entry)
    wt = cfg.abspath(entry.get("worktree") or "")
    reader = prov.transcript(entry, wt)
    session = entry.get("session")
    model = entry.get("model_declared") or resolve_model(cfg, decision)
    prov.resume_command(cfg, entry, model, prompt or "", session=session,
                        thread=entry.get("thread"))
    prov.env(cfg, entry, wt, session=session, funding=funding_env(funding, env_file, session))
    return reader


def relaunch(cfg, entry, decision, funding, env_file, prompt=None, dry_run=False):
    """Stop a Crawler's live process and resume its SAME session on a different funding.

    The env-file is checked before anything is signalled. A live process is stopped through
    `campaign._terminate` — THE one signal site, SIGTERM and never SIGKILL — and only when its
    recorded start time proves it is this Crawler's. A process still alive after the term is
    refused with the record untouched and nothing started. A Crawler that is not running (the
    parked one waiting for a reset) is not refused: it simply resumes on the new funding.
    """
    if funding not in FUNDINGS:
        raise Refused("funding must be one of %s" % ", ".join(FUNDINGS), code=2)
    if funding == FUNDING_KEY:
        read_env_file(env_file)
    elif env_file:
        raise Refused("--env-file goes with --funding key; plan funding reads no file", code=2)
    with _resume_lock(cfg, entry, dry_run):
        # Every answer the provider can refuse is asked for BEFORE the signal: a refusal after it
        # would leave a Crawler stopped and nothing started in its place. The transcript reader
        # is made here for the same reason, and read only after the process has stopped, because
        # a process still running can still be writing the call it is in the middle of.
        reader = _relaunch_reader(cfg, entry, decision, funding, env_file, prompt)
        stopped = False
        if campaign.live(entry):
            pid = entry.get("pid")
            if pid_is_ours(entry) is not True:
                raise Refused("%s's recorded pid %s answers, but its start time does not prove "
                              "it is this Crawler's process, so it is not signalled. Nothing was "
                              "changed." % (entry.get("crawler"), pid), code=3)
            if dry_run:
                stopped = True
            else:
                stopped, err = campaign._terminate(pid)
                if not stopped:
                    raise Refused(
                        "%s: pid %s %s. Nothing was started and the record is unchanged; it is "
                        "never sent SIGKILL. Message it, or stop it yourself, then relaunch."
                        % (entry.get("crawler"), pid,
                           ("could not be signalled: %s" % err) if err else
                           "was sent SIGTERM and is still alive — it is ignoring the signal"),
                        code=3)
        inflight = reader.in_flight()
        text = relaunch_prompt(funding, stopped, inflight, prompt)
        out = _resume(cfg, dict(entry, pid=None) if stopped else entry, decision, text,
                      dry_run=dry_run, funding=funding, env_file=env_file,
                      was=entry.get("funding") or FUNDING_INHERITED)
    out.update(prompt=text, stopped=stopped, in_flight=inflight[1] if inflight[0] == "in_flight"
               else None, in_flight_state=inflight[0] or "unknown")
    return out


def observed_models(cfg, entry):
    """What game_loop saw this session actually run on, read from the CRAWLER's record.

    Returns None when there is nothing to read, and the caller must treat that as UNKNOWN
    rather than as agreement — game_loop warned about exactly this: `changed: false` means the
    model did not move, never that it matched what was asked for, and an absent file means
    nobody looked. An absence here is not evidence of a match.

    The record is the tree's own unless the session's hooks run from the main checkout's
    .game_loop, and then game_loop keeps it there; a Crawler's session id is its own, so reading
    the main checkout's copy second cannot pick up the orchestrator's.
    """
    session = entry.get("session")
    if not session:
        return None
    import json
    for home in (cfg.abspath(entry["worktree"]), cfg.root):
        try:
            with open(os.path.join(home, ".game_loop", "sessions", session, "model.json")) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            continue
    return None


def models_agree(declared, observed):
    """Does an ALIAS name the model that actually ran?

    `--model` takes either an alias ("sonnet") or a full id ("claude-sonnet-5"); the transcript
    only ever records the full id. Comparing the two as strings reports every correctly
    dispatched Crawler as a mismatch — a false positive, which is the expensive direction: a
    real ghost costs somebody four seconds, and a check that cries wolf on correct runs is one
    nobody reads by Thursday. Found by the test rather than in production, but only because the
    fixture used an alias, which is what anyone would actually type.
    """
    if not declared or not observed:
        return False
    if declared == observed:
        return True
    return observed.startswith("claude-%s-" % declared)


# How long a finished Crawler's process is left alone before it counts as LINGERING. A
# Crawler closes its own leaf from inside its own session, so at the instant the leaf closes
# the process is still mid-call: writing its last commit, flushing its transcript, running the
# Stop gate. Terminating there truncates the work it just certified. The grace window is the
# difference between "spun down" and "killed while finishing".
# WHY AN INVENTED NUMBER IS RIGHT HERE, when it is wrong for freshness. `doctor` refuses to
# pick a "too old" tolerance for the waiting journal and asserts a RELATION instead — has the
# probe answered since the thing that would have changed its answer — because that number would
# have produced a VERDICT about an event showrunner does not schedule.
#
# This one produces no verdict. It budgets a RISK, and the costs are asymmetric and known: too
# short truncates work a Crawler has already certified; too long leaves a dead process for one
# more sweep. There is no relation to assert, because the question is not "has anything happened
# since" — a process mid-flush between two writes has, by that measure, done nothing.
#
# So the rule is not "never invent a number". It is: an invented number that yields a FACT is a
# fabrication; one that bounds a DESTRUCTIVE action toward caution is a budget, and a budget is
# defensible as long as the direction of error is stated. Stated: this errs toward leaving a
# process alone.
LINGER_GRACE_SECONDS = 120

# The last one is what `claude -p` prints and exits 1 on when its stdin is empty and no prompt is
# on its argv: a `claude_bin` wrapper that dropped stdin lost the brief. Long, so a Crawler that
# merely talks about stdin is not marked errored.
ERROR_MARKERS = ("Execution error", "API Error", "Invalid API key", "rate limit",
                 "Input must be provided either through stdin")


# Spin-down's three outcomes. A closure that was not OBSERVED must not be recorded as one, and
# "I could not find out" is not a failure to be retried forever nor a success to be written down.
CLOSE_DONE, CLOSE_UNKNOWN, CLOSE_FAILED = "closed", "unknown", "failed"
# A FOURTH, because "retry later" and "nobody can say what landed" call for opposite actions.
# INDETERMINATE is not auto-retried: `open` is two writes, so a throttle between them leaves a
# room half-created, and blindly retrying is how a topic and briefing get silently discarded.
CLOSE_INDETERMINATE = "indeterminate"

# THE CHAT TOOL'S OWN EXIT VOCABULARY, replacing a regex over its prose. The regex was right
# when the text was the only distinguishable thing; it no longer is, and wording that has
# already drifted once is not a contract. Measured by a consumer against the current build:
# a 429 that used to arrive as exit 1 — indistinguishable from a permanent refusal — is now 3.
#   0 worked · 1 REFUSED (permanent) · 2 usage error · 3 THROTTLED · 4 INDETERMINATE
#   5 UNREACHABLE
_CLOSE_BY_CODE = {
    0: (CLOSE_DONE, "closed %s"),
    3: (CLOSE_UNKNOWN, "throttled closing %s — the request was NOT applied; retry later"),
    5: (CLOSE_UNKNOWN, "nothing is listening for %s — nothing was sent; start the server and "
                       "retry"),
    4: (CLOSE_INDETERMINATE, "cannot say what landed for %s — do NOT blindly retry; a throttle "
                             "between two writes can leave a room half-created"),
    2: (CLOSE_FAILED, "showrunner called the chat tool wrongly for %s — a usage error is this "
                      "repo's bug, not the server's"),
}

# THE ONE TEXT CHECK LEFT, and it is a judgement rather than an oversight. `no such channel`
# arrives as exit 1 alongside every other permanent refusal, and for SPIN-DOWN a room that does
# not exist is SUCCESS — a close that had nothing to close is done. Until the server grows a
# distinct code for it, separating that case needs the text. Narrow, named, and stated here
# rather than left to look like the general prose parser it replaced.
_NOTHING_TO_CLOSE = re.compile(r"no such channel", re.I)

def close_channel(cfg, entry):
    """Close the Crawler's room. Safe at any point, so it happens as soon as the leaf closes.

    One room per Crawler is the right shape while it works and a leak the moment it stops:
    under fan-out the rooms accumulate one per leaf forever, and a list of dead rooms is how
    a channel list stops being readable. Leaving as the only member closes it.

    THREE OUTCOMES, not two. Returns (state, detail) where state is CLOSE_DONE, CLOSE_UNKNOWN
    or CLOSE_FAILED, and never raises: spin-down must not be the thing that fails a close.

    Two outcomes cannot express this, which a consumer measured rather than argued: a transient
    `HTTP 429 Rate limit exceeded` and a permanent `<identity> has not joined <room>` are BOTH
    exit 1. Treat 1 as success and a rate-limited close records a room closed that is still
    open; treat it as failure and the never-joined case is a permanent error no retry clears.
    UNKNOWN is the state that lets spin-down decline to record a closure it did not observe.

    `close`, not `leave`. `leave` is a MEMBERSHIP action and refuses when you were never a
    member, which is precisely the case spin-down hits when `spawn`'s `open` failed — so the
    docstring's old promise that "a room already closed, or never opened, is success" was false
    for exactly the case it named. `close` is an owner action, keeps the transcript, and
    `reopen` makes it reversible, which is what makes it safe to run idempotently.

    Prose is no longer the test. It was: `"closed" in out or "no such" in out or "not a member"
    in out` — three phrasings of somebody else's CLI, and the consumer's real output matched
    none of them.
    """
    channel = entry.get("channel")
    if not channel:
        return CLOSE_DONE, "no channel"
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return CLOSE_FAILED, "no chat CLI configured — room %s left open" % channel
    try:
        p = subprocess.run([cli, "close", channel, "--as", orchestrator_identity(cfg),
                            "--reason", "crawler finished"],
                           capture_output=True, text=True, timeout=60, cwd=cfg.root)
    except subprocess.TimeoutExpired as exc:
        # A timeout is the purest UNKNOWN there is: the request may well have landed.
        return CLOSE_UNKNOWN, "%s did not answer within the timeout: %s" % (channel, exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return CLOSE_FAILED, "could not close %s: %s" % (channel, exc)
    out = (p.stdout + p.stderr)
    mapped = _CLOSE_BY_CODE.get(p.returncode)
    if mapped:
        state, shape = mapped
        return state, shape % channel
    if p.returncode == 1 and _NOTHING_TO_CLOSE.search(out):
        return CLOSE_DONE, "nothing to close for %s — the room does not exist" % channel
    return CLOSE_FAILED, (p.stderr or p.stdout).strip()[:160]


def announce_finished(cfg, entry, outcome, reason=None):
    """Tell the orchestrator, in the Crawler's room, that this leaf just closed. (ok, detail).

    THE CLOSE ITSELF WAKES NOBODY. `close` announces the closure FROM the orchestrator's own
    identity with no audience, so the one message the room gets is one its reader skips as its
    own. A Crawler that closed without speaking first left its orchestrator idle: measured by a
    consumer at 77 minutes between a leaf closing and anybody noticing, with a waker alive the
    whole time. This is the message that rings, sent before the room closes.

    AS THE CRAWLER, FROM ITS OWN TREE AND SESSION, for the reason `join_crawler` gives: llm_chat
    keys membership to the session, and posting from the orchestrator's would be the orchestrator
    talking to itself. Never raises: a close must not fail over a notice.
    """
    first = ((reason or "").strip().splitlines() or [""])[0][:200]
    return say_as_crawler(cfg, entry, "%s: leaf %s %s%s\n" % (
        entry.get("crawler"), entry.get("leaf", "?"), outcome, (" — " + first) if first else ""))


def say_as_crawler(cfg, entry, text):
    """Post `text` in the Crawler's room as the Crawler, to the orchestrator. (ok, detail).
    Never raises."""
    channel = entry.get("channel")
    if not channel:
        return False, "no room"
    cli = chat_path(cfg, "cli")
    if not cli or not os.path.exists(cli):
        return False, "no chat CLI configured"
    wt = cfg.abspath(entry.get("worktree") or "")
    session = entry.get("session")
    if not session or not wt or not os.path.isdir(wt):
        return False, "no Crawler session or tree to post from"
    try:
        p = subprocess.run([cli, "say", channel, "--as", entry["crawler"],
                            "--to", orchestrator_identity(cfg), "--file", "-"],
                           input=text, capture_output=True, text=True, timeout=60, cwd=wt,
                           env=crawler_env(wt, session))
    except (OSError, subprocess.SubprocessError) as exc:            # noqa: BLE001
        return False, "could not post: %s" % exc
    if p.returncode != 0:
        return False, "say exited %d: %s" % (p.returncode, (p.stderr or p.stdout).strip()[:140])
    return True, "told %s" % orchestrator_identity(cfg)


def lingering(entry, grace=LINGER_GRACE_SECONDS):
    """Is this Crawler's process still running well after its work ended?

    Two facts, both required. The leaf being finished is what makes stopping SAFE — the work
    is done by definition, so nothing is lost. The grace window is what makes it CORRECT,
    because the moment of closing is the moment the process is busiest.

    Returns None when it is not lingering, so the caller cannot mistake "no opinion" for
    "safe to kill" — an absence here would otherwise read as permission.
    """
    # A PID IS ONLY MEANINGFUL INSIDE THE BOOT THAT ISSUED IT. `pid_alive` in a later boot
    # answers "is some process 36042 alive", not "is my Crawler alive" — and the OS will have
    # reused that number for something that has nothing to do with this campaign. Every other
    # liveness question here already scopes by boot token (`campaign.live`); this one did not,
    # and it is the only one that ACTS, so the consequence of getting it wrong is a SIGTERM
    # sent to a stranger's process rather than a wrong answer on a report.
    #
    # Note which direction the error runs. Resolving an identifier in the wrong namespace
    # usually yields a false NEGATIVE — absent, so you conclude nothing happened. Here it
    # yields a false POSITIVE, and a false positive that is wired to an action is the shape
    # worth being frightened of.
    # THE SHARED COMPARISON, not a third copy of the rule. Named in #68's blast radius, and I
    # fixed the other sites while closing that issue — leaving the drifting-seconds defect live
    # here. A raw `!=` reads a one-second NTP adjustment as a different boot, and would read
    # every pre-upgrade record that way the moment the token format changed.
    # `is not True`, NOT `is False`, and the difference is the whole posture of this check.
    # Its siblings REPORT, so "cannot tell" falls through to a pid test there. This one ACTS —
    # it feeds a SIGTERM — so an unconfirmed boot must not license one. Only a POSITIVE match
    # proceeds; None and False both stop.
    #
    # Caught by a fixture whose token is deliberately malformed (`a-previous-boot`). Under the
    # old string `!=` any difference counted; under a scheme-aware comparison an unparseable
    # token is cannot-tell, and routing that to the acting branch would have turned the one
    # check here that acts into a false positive wired to a signal.
    if entry.get("boot") and same_boot(entry["boot"], boot_token()) is not True:
        return None
    pid = entry.get("pid")
    if not pid or not pid_alive(pid):
        return None
    # ALIVE IS NOT OURS (#88). A boot-scoped pid can still be recycled inside the boot, and on a
    # machine up for days it was — twice, both times to a macOS daemon that `reap` then offered
    # to SIGTERM. Same posture as the boot check above and for the same reason: this branch
    # feeds a signal, so only a POSITIVE identity match proceeds. Recycled and cannot-tell
    # both stop, and a Crawler whose process is gone is not lingering, it is finished.
    if pid_is_ours(entry) is not True:
        return None
    finished = entry.get("finished_at")
    if not finished:
        return None
    try:
        age = now() - float(finished)
    except (TypeError, ValueError):
        return None
    if age < grace:
        return None
    return {"pid": pid, "seconds_since_finished": int(age)}


# How long `spawn --launch` and `resume` watch a new session before handing back. A BOUND, not a
# verdict: the costs are asymmetric the way LINGER_GRACE_SECONDS's are. Too short and a session
# that dies on its first API call (a claude CLI too old for the model: `API Error: 400 ... version
# 2.1.280 or newer is required`) is reported as dispatched, and nothing wakes anybody until a
# human looks hours later. Too long holds the caller. A session still running at the bound is NOT
# a failure — a slow start is normal — so the error is only ever in the direction of waiting a
# few seconds more. `dispatch.first_turn_seconds` overrides it; 0 turns the watch off.
FIRST_TURN_SECONDS = 5


def first_turn_seconds(cfg):
    value = dispatch_config(cfg).get("first_turn_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return FIRST_TURN_SECONDS
    return value


def _log_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def last_error_line(text):
    """The LAST line of `text` carrying one of ERROR_MARKERS, stripped and capped, or None."""
    for line in reversed((text or "").splitlines()):
        low = line.lower()
        if any(m.lower() in low for m in ERROR_MARKERS):
            return line.strip()[:300]
    return None


def log_error(cfg, entry):
    """The last error line in a Crawler's session.log, or None when there is none OR no log.

    Callers print it beside a verdict that already says the process is gone; an absent line
    means "nothing to quote", never "the session was healthy".
    """
    scratch = entry.get("scratch")
    if not scratch:
        return None
    try:
        with open(os.path.join(cfg.abspath(scratch), "session.log"), errors="ignore") as fh:
            return last_error_line(fh.read()[-8000:])
    except OSError:
        return None


RETRYABLE_REASONS = ("api_error",)
EXIT_TAIL_BYTES = 65536


def exit_result(cfg, entry):
    """How a Crawler's LAST run ended, read from its session.log (#125). Never raises.

    {"terminal_reason", "result", "is_error", "retryable", "source"}, where `source` says what
    the answer rests on:

    * "result line" — the last JSON line with `"type": "result"`, which `claude -p` writes when
      `dispatch.claude_args` asks for `--output-format json` or `stream-json`. Its
      `terminal_reason` and `result` are the CLI's own account of the end.
    * "error line" — no result line, but the log's last API-error-shaped line (`log_error`'s
      rule). Plain-text output, the default, writes `API Error: ...` and nothing structured, so
      that line is the most the log can say. An `API Error` there is the same event the result
      line calls `api_error`, and reads as retryable for the same reason.
    * "no result line" — the log has neither, or there is no log to read. An absence, said as
      one: it is not evidence the session ended well.

    READ FROM THIS RUN ONLY. The log is appended to by every resume, so a previous run's error
    would otherwise be quoted for a run that died silently. `launch` and `resume` record
    `log_offset`; an entry from before that reads the tail.
    """
    none = {"terminal_reason": None, "result": None, "is_error": None, "retryable": False,
            "source": "no result line"}
    scratch = entry.get("scratch")
    if not scratch:
        return none
    try:
        with open(os.path.join(cfg.abspath(scratch), "session.log"), "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            off = entry.get("log_offset")
            off = off if isinstance(off, int) and 0 <= off <= size else 0
            fh.seek(max(off, size - EXIT_TAIL_BYTES))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return none
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{") or '"result"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "result":
            continue
        reason = obj.get("terminal_reason") or obj.get("subtype")
        result = " ".join(str(obj.get("result") or "").split())[:300] or None
        return {"terminal_reason": reason, "result": result, "is_error": obj.get("is_error"),
                "retryable": reason in RETRYABLE_REASONS, "source": "result line"}
    err = last_error_line(text)
    if err:
        return {"terminal_reason": None, "result": err, "is_error": True,
                "retryable": err.lstrip().lower().startswith("api error"),
                "source": "error line"}
    return none


def exit_summary(ended):
    """One line for how a run ended: `api_error: API Error: ... (retryable)`."""
    if ended.get("source") == "no result line":
        return "no result line"
    head = ": ".join(x for x in (ended.get("terminal_reason"), ended.get("result")) if x) \
        or "a result line with no reason"
    return head + (" (retryable)" if ended.get("retryable") else "")


def resume_command(leaf):
    """The remedy, backticked: a command printed in backticks is one the CLI-surface check reads."""
    return "`showrunner resume %s`" % leaf


def exited_text(entry, ended):
    """The room message for a Crawler whose process exited with its leaf still open."""
    leaf = entry.get("leaf") or "?"
    return ("%s: leaf %s EXITED WITHOUT CLOSING — %s. %s %s.\n" % (
        entry.get("crawler"), leaf, exit_summary(ended),
        "Retryable; resume it:" if ended.get("retryable") else
        "Read its session.log, then resume it:", resume_command(leaf)))


def announce_exited(cfg, entry, ended):
    """Post `exited_text` in the Crawler's room, as the Crawler, to the orchestrator. (ok, detail).

    A dead process cannot post its own message, so the Crawler waker posts it on its behalf —
    from the Crawler's tree and session, the identity `announce_finished` uses, because that is
    the member of the room and the orchestrator does not deliver its own messages to itself.
    Never raises.
    """
    return say_as_crawler(cfg, entry, exited_text(entry, ended))


def confirm_first_turn(cfg, crawler, proc, log, offset, seconds=None):
    """Watch a just-started session for up to `seconds`: did it exit, or start producing?

    Returns {"outcome": "exited" | "producing" | "pending" | "unwatched", "rc", "error",
    "waited"}. `error` is the last API-error-shaped line the session wrote since `offset` (the
    log is appended to, so a resume must not quote the previous run's error).

    A DEAD FIRST TURN USED TO READ AS A DISPATCH. `spawn` printed the model, pid and rooms — the
    whole checklist — and the process had already exited on `API Error: 400`. `status` called
    the leaf claimed, `reconcile` called the idle tree harmless, and no close happened, so no
    waker fired. The watch ends early on either signal: an exit, or the log growing with no
    error in it. An exit whose new output carries an error is recorded on the Crawler as
    `dispatch-failed` with the line, which is what the caller parks on.
    """
    seconds = first_turn_seconds(cfg) if seconds is None else seconds
    if not seconds:
        return {"outcome": "unwatched", "rc": None, "error": None, "waited": 0}
    start = time.monotonic()
    rc, error = None, None
    while True:
        rc = proc.poll()
        error = None
        try:
            with open(log, "rb") as fh:
                fh.seek(offset)
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        error = last_error_line(text)
        waited = round(time.monotonic() - start, 1)
        if rc is not None:
            break
        if text.strip() and error is None:
            return {"outcome": "producing", "rc": None, "error": None, "waited": waited}
        if waited >= seconds:
            return {"outcome": "pending", "rc": None, "error": error, "waited": waited}
        time.sleep(0.1)
    if error:
        campaign.set_state(cfg, crawler, "dispatch-failed", error=error, exit_code=rc)
    return {"outcome": "exited", "rc": rc, "error": error, "waited": waited}


def session_health(cfg, entry):
    """What the session's own output says, because a live PID is not a working agent.

    Measured, not anticipated: a dispatched Crawler printed `Execution error`, stopped doing
    anything, and kept its process. `reconcile` reported it as `running / alive` — correct
    about the PID and useless about the work. Liveness is deliberately a recomputable fact
    (INV: a heuristic there silences a watchdog that exists to catch a genuinely wedged run),
    so this does not replace it. It reports a SECOND fact beside it, and lets the human tell
    "working" from "sitting on an error" instead of inferring one from the other.

    Returns None when there is no log to read — an absence, reported as one, never as health.
    """
    scratch = entry.get("scratch")
    if not scratch:
        return None
    log = os.path.join(cfg.abspath(scratch), "session.log")
    try:
        size = os.path.getsize(log)
        with open(log, errors="ignore") as fh:
            text = fh.read()[-4000:]
    except OSError:
        return None
    hits = [m for m in ERROR_MARKERS if m.lower() in text.lower()]
    return {"log": rel(log, cfg.root), "bytes": size, "errors": hits,
            "verdict": "errored" if hits else ("quiet" if size == 0 else "producing")}


def model_finding(cfg, entry):
    """Compare what was ASKED for against what RAN. Advisory, never blocking.

    A model mismatch is a COST failure rather than a correctness one: an Opus-priced Crawler
    doing Sonnet work produces perfectly good output, which is precisely why nothing notices
    and why it can run for a week. So this is loud and cheap and never refuses anything.
    """
    declared = entry.get("model_declared")
    obs = observed_models(cfg, entry)
    if obs is None:
        return {"verdict": "unknown", "declared": declared, "observed": None,
                "why": "no model.json for this session — nobody looked, which is not a match"}
    models = obs.get("models") or []
    if obs.get("changed"):
        return {"verdict": "changed-mid-run", "declared": declared, "observed": models,
                "why": "the model changed under the run: %s. A fallback degrades silently and "
                       "the output still looks fine" % " → ".join(models)}
    if declared and models and not models_agree(declared, models[0]):
        return {"verdict": "mismatch", "declared": declared, "observed": models,
                "why": "dispatched as %s, ran as %s" % (declared, models[0])}
    return {"verdict": "match" if declared else "undeclared",
            "declared": declared, "observed": models}


# ---------------------------------------------------------------- dispatch guard
# THE CHEAP PATH HAS NO GATE ON IT (#37). `spawn --launch` is the correct way to start a Crawler;
# the competing path is ONE Bash call —
#
#     GAME_LOOP_SESSION=lane-x nohup claude -p --permission-mode bypassPermissions \
#       --model sonnet "$(cat BRIEF.md)" < /dev/null > /tmp/lane-x.out 2>&1 &
#
# — which was used 42 consecutive times in one real run. It is strictly worse in every way
# showrunner exists to fix: no worktree, no lease, no claim a reaper can reclaim, no leaf-scoped
# stop gate, no room. And it is one line, available immediately, with nothing in the way.
#
# THE PROTOTYPE THAT MISSED IT IS THE LESSON. A consumer's guard registered its PreToolUse matcher
# on `Agent`, so it guarded the in-process subagent tool while every real dispatch went out through
# `Bash`. The guard built specifically to stop flat dispatch was blind to the mechanism actually
# used, 42 times, and reported nothing. A guard matched on the wrong tool is indistinguishable
# from a world with nothing to guard.
#
# A MENTION IS NOT A DISPATCH. This used to search for `claude ` and for ` -p` independently,
# anywhere in the text, so `python3 -m unittest -p "test_*.py"` followed by a commit whose heredoc
# said "restart the claude session" was refused as a raw dispatch (llm_chat's owner, 2026-11-10).
# Now `claude` has to be the COMMAND WORD of a simple command and `-p`/`--print` an argument of
# that same command. Heredoc bodies and quoted arguments are data handed to another program; the
# one place quoted text IS a command — `bash -c "…"`, `eval "…"`, `$(…)` and backticks, which a
# shell runs even inside double quotes — is read as one.
_CLAUDE_CALL = re.compile(r"(?:^|[;&|]|\s)(?:[^\s;|&]*/)?claude\s", re.I)
_PRINT_FLAG = re.compile(r"(?:^|\s)(?:-p|--print)(?:\s|=|$)")
# Words that run the NEXT word as the command, and the options of theirs that take a value.
_RUNS_NEXT = {"env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
              "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-U", "-r", "-t"},
              "xargs": {"-n", "-I", "-i", "-L", "-l", "-P", "-d", "-E", "-e", "-s", "-a"},
              "nice": {"-n"}, "stdbuf": {"-i", "-o", "-e"},
              "exec": {"-a"}, "nohup": set(), "command": set(), "builtin": set(),
              "time": set(), "caffeinate": set(), "timeout": {"-s", "--signal", "-k"},
              "{": set(), "!": set(), "then": set(), "do": set(), "else": set()}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _substitutions(text):
    """The bodies of every `$(…)` and backtick span a shell would EXECUTE — including inside
    double quotes, where `git commit -m "$(claude -p x)"` still runs claude. Single-quoted text
    is skipped because nothing in it runs."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            j = text.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == "`":
            j = text.find("`", i + 1)
            if j < 0:
                break
            out.append(text[i + 1:j])
            i = j + 1
            continue
        if text.startswith("$(", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += {"(": 1, ")": -1}.get(text[j], 0)
                j += 1
            out.append(text[i + 2:j - 1] if depth == 0 else text[i + 2:])
            i = j
            continue
        i += 1
    return out


def _command_word(argv):
    """The argv with every env assignment, wrapper and redirection in front of the real command
    word stripped off: `FOO=1 nohup </dev/null claude -p` → `claude -p`."""
    from .writeguard import _is_redirect
    argv = list(argv)
    while argv:
        head = argv[0]
        if _ASSIGNMENT.match(head):
            argv = argv[1:]
        elif _is_redirect(head) or (head and set(head) <= set("<&") and "<" in head):
            argv = argv[2:]
        elif head.isdigit() and len(argv) > 1 and _is_redirect(argv[1]):
            argv = argv[3:]
        elif head in _RUNS_NEXT:
            takes, argv = _RUNS_NEXT[head], argv[1:]
            while argv and argv[0].startswith("-") and argv[0] != "-":
                argv = argv[2:] if argv[0] in takes else argv[1:]
            if head == "timeout" and argv:
                argv = argv[1:]             # the duration
        else:
            break
    return argv


def _is_headless_claude(command, depth=0):
    """Does this shell text run `claude` with `-p`/`--print`, as a command rather than a mention?

    Tokenized with the write guard's shell-word tokenizer, so the two guards agree about what a
    word is. Text that does not tokenize (an unbalanced quote) falls back to the old textual
    match: a shell would not run it either, and refusing what was refused before is the side to
    err on.
    """
    from .writeguard import _HEREDOC, _OPERATORS, _SHELLS, _tokens
    text = _HEREDOC.sub(lambda m: m.group(0).split("\n", 1)[0] + "\n", command or "")
    if depth < 3 and any(_is_headless_claude(s, depth + 1) for s in _substitutions(text)):
        return True
    toks = _tokens(text.replace("\n", " ; "))
    if toks is None:
        return bool(_CLAUDE_CALL.search(command) and _PRINT_FLAG.search(command))
    argvs, cur = [], []
    for tok in toks + [";"]:
        if tok in _OPERATORS or tok in ("$", "}"):
            if cur:
                argvs.append(cur)
            cur = []
        else:
            cur.append(tok.strip("`"))
    for argv in argvs:
        argv = _command_word(argv)
        if not argv:
            continue
        verb = os.path.basename(argv[0]).lower()
        if verb == "claude" and any(a in ("-p", "--print") or a.startswith(("-p=", "--print="))
                                    for a in argv[1:]):
            return True
        if depth < 3 and verb in _SHELLS:
            flag = next((i for i, a in enumerate(argv[1:], 1)
                         if re.match(r"^-[A-Za-z]*c[A-Za-z]*$", a)), None)
            if flag is not None and flag + 1 < len(argv) \
                    and _is_headless_claude(argv[flag + 1], depth + 1):
                return True
        if depth < 3 and verb == "eval" and _is_headless_claude(" ".join(argv[1:]), depth + 1):
            return True
    return False


def dispatch_guard(cfg, session=None, tool=None, tool_input=None):
    """PreToolUse verdict for a raw `claude -p` dispatch: (allow, message, detail).

    DENIES ON EXACTLY ONE CONDITION — a Bash command that starts a headless `claude` and does not
    go through showrunner, made by a session whose ROLE may not create anything. Every other
    state allows, and none of them is an oversight:

      no roles configured   showrunner has no policy to enforce. It never learns what a role
                            MEANS (#40), and inventing one here would be exactly that: a consumer
                            who has not written roles would find their own dispatches refused by
                            a rule nobody wrote.
      the role may create   the policy permits it; this is not a ban on `claude`, it is a check
                            that the session is allowed to dispatch at all.
      it mentions showrunner  `spawn --launch` builds its own command line, so the tool's own
                            dispatch must pass — a guard that denies its own remedy is one that
                            gets switched off (INV5).
      anything unknown      unparseable payload, no session, no roles file, a bad regex. A
                            PreToolUse that hard-fails on its own plumbing blocks the write that
                            would repair it, so it allows AND SAYS the call went unchecked.

    WHAT IT CANNOT SEE, stated rather than implied: a command built from a shell variable, a
    wrapper script that calls `claude` internally, a launcher word not in `_RUNS_NEXT`
    (`caffeinate` is, `script` is not), or a dispatch through any tool that is not Bash. It catches the honest one-liner — which is the one that was used 42 times — and the
    LEASE is what protects a tree from whatever gets in anyway.
    """
    tool_input = tool_input or {}
    if (tool or "") != "Bash":
        return True, "", {"checked": False, "why": "not a Bash call"}
    command = tool_input.get("command") or ""
    if not command:
        return True, "", {"checked": False, "why": "no command"}

    if not _is_headless_claude(command):
        return True, "", {"checked": True, "why": "not a headless claude dispatch"}
    if "showrunner" in command:
        return True, "", {"checked": True, "why": "routed through showrunner"}

    from . import roles as _roles
    defs, problems = _roles.spec(cfg)
    if problems:
        return True, ("showrunner: DISPATCH WENT UNCHECKED — the role definitions could not be "
                      "read (%s), so this raw `claude -p` was ALLOWED without being checked "
                      "against any policy." % problems[0]), {"checked": False}
    if not defs:
        return True, "", {"checked": False, "why": "no roles configured — no policy to enforce"}

    allowed, role, seat, why = may_dispatch(cfg, session, defs)
    if allowed:
        return True, "", {"checked": True, "role": role, "why": why}

    return False, DISPATCH_DENIED.format(
        role=role, session=short_session(session) if session else "?",
        seat=seat or "unresolved"), {"checked": True, "role": role}


def may_dispatch(cfg, session, defs=None):
    """May THIS session start another one? (allowed, role, seat, why) — #77.

    EXTRACTED SO THE SANCTIONED PATH CAN ASK IT TOO. This lived inside `dispatch_guard`, which
    watches a raw `claude -p` — the path `whoami` steers people AWAY from. `spawn --launch`, the
    path it steers them TOWARD two lines earlier, never asked. So a seat announcing
    "may dispatch: NOTHING — `dispatch guard` refuses a raw `claude -p` from this seat" was
    telling the exact truth and restricting only the behaviour it was already discouraging: two
    Crawlers were launched from that seat, and the operator found out half an hour later when an
    unrelated Write was refused.

    ONE FUNCTION, TWO CALLERS, because a second copy of "may this seat dispatch" is two
    statements of one policy free to disagree — and this file's own DISPATCH_DENIED text argues
    that the sanctioned path is the one that must hold.
    """
    from . import roles as _roles
    if defs is None:
        defs, problems = _roles.spec(cfg)
        if problems:
            # UNREADABLE DEFINITIONS ALLOW, matching `dispatch_guard`. A policy that cannot be
            # read is not a policy that denies; refusing here would make a malformed roles.json
            # stop every dispatch in the campaign.
            return True, _roles.FALLBACK, "unresolved", "role definitions could not be read"
    if not defs:
        # NO ROLES CONFIGURED MEANS NO POLICY, and this escape is the whole reason the suite
        # caught the first version of this check: without it, `spawn --launch` refused every
        # dispatch in every repo that had never written a roles.json. "With no roles defined, no
        # dispatch policy is enforced for anybody" is stated in llms.txt as deliberate —
        # inventing one would refuse the dispatches of every consumer who never wrote any.
        return True, _roles.FALLBACK, "no roles", "no roles configured — no policy to enforce"
    role, seat = resolved_role(cfg, session, defs)
    if (defs.get(role) or {}).get("may_create"):
        return True, role, seat, "role may create"
    return False, role, seat, "role may not create"


def resolved_role(cfg, session, defs=None):
    """(role, how) for this session — exactly what `whoami` announces (roles._resolved)."""
    from . import roles as _roles
    defs = defs if defs is not None else _roles.spec(cfg)[0]
    # ONE RESOLVER. This had its own copy — claims, then the fallback — and never read
    # `seat_roles` or the record, so a session `whoami` announced as `campaign-lead` (mapped
    # from its seat) was the fallback here, and `spawn --launch` refused it. Two statements of
    # one policy, free to disagree; `roles._resolved` is the one `whoami` and the guards read.
    return _roles._resolved(cfg, session, defs)


DISPATCH_DENIED = """\
showrunner: DENIED — a raw `claude -p` dispatch, from a session whose role may not create one.

  role     {role}  ({seat})
  session  {session}

That one line skips everything showrunner exists to provide: no worktree, so two agents edit one
tree; no lease, so nothing refuses the second; no claim, so a reaper cannot tell the work was
abandoned; no leaf-scoped stop gate; and no room, so nobody can reach it. In one real run this
path was taken 42 times and every guarantee was absent for all 42.

  Dispatch through the tool instead:
      showrunner spawn <leaf> --actor <name> --launch

  Or, if this session SHOULD be able to dispatch, give its role a `may_create` naming what it
  may start. Roles are yours to define — showrunner checks the shape and never the meaning."""
