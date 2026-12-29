#!/usr/bin/env python3
"""Mutation sweep: which producers can stop working without the suite noticing?

A check whose PASS is silence cannot distinguish being satisfied from never having run.
That is not a guard problem — it is any assertion whose evidence is the *non-occurrence* of
something, and those are everywhere: empty diffs, absent warnings, "no errors", "not in the
list". Every one is satisfied by a broken producer.

Reading the suite does not find them. Manufacturing the absence does: neuter one producer at
a time, run the whole suite, and count what still passes. A producer that can be replaced by
a stub while the suite stays green is a producer the suite is not testing.

**Where the weak ones cluster is the finding, not the count.** They gather on *restraint* —
the behaviours a project argued itself into: reap is dry-run, an abandoned worktree is
surfaced rather than deleted, notes-drift warns instead of aborting, a parked leaf does not
block a turn-end. Each of those was a deliberate decision to *not* act, each was defended,
and each is asserted by observing that nothing happened — which is exactly what a broken
implementation also produces. Restraint is expensive to design and free to break.

This is a question to re-ask whenever a producer is added, so it is committed as a script
rather than as a one-time result.

    python3 test/mutate.py [--target NAME[|NAME...]]

Not part of `test/run.py`: it runs the whole suite once per target and is far too slow to
owe on every change. Run it when adding a producer, or when a restraint behaviour changes.

A full sweep outlasts the 10-minute cap on one foreground tool call. A Crawler runs it in the
background of its own session (never `nohup` or detached: the suite needs a live session as its
ancestor) and waits with repeated foreground waits of under 10 minutes each, an until-loop on
its exit or its output, never by ending the turn.

WHAT THIS CANNOT SEE — stated here because a number in a docstring becomes a target, and a
target gets optimised rather than understood:

* It measures whether an assertion NOTICES a producer that stopped producing. It says
  nothing about whether the producer is RIGHT. A wrong message and a correct one are killed
  identically, because both are non-empty.
* **It cannot see an assertion that is CONFIDENTLY WRONG, and this is the sharpest limit
  here.** The sweep asks whether an assertion is load-bearing. A wrong assertion is perfectly
  load-bearing: it kills its mutant, reports a healthy number, and reads as coverage. llm_chat
  shipped `test_an_unreadable_pidfile_is_not_mistaken_for_a_live_waker` asserting that
  unreadable EQUALS absent — written from the same belief as the code it covered, so it
  confirmed the bug instead of catching it, and no sweep could have known. This file's own
  near-miss was smaller: a corrupt-lock fixture that also carried a stale boot token, where
  the boot check returned first, so the test passed for a reason unrelated to what it claimed.
  A fixture is falsifiable only by something that did not share the belief — a fixture that
  PREDATES the distinction (the past did not share it) or a second party (they were not
  there). Mutation never qualifies, because sharing the belief is not what it measures.
* It only tests the broken form written down here — silence. It cannot see a validator that
  wrongly ACCEPTS, a detector that fires on EVERYTHING, or a threshold that drifted. Those
  are different mutations and this file does not contain them.
* **A kill count is not coverage.** Ten assertions reading one line of output all flip
  together and count ten. A high number can mean one well-tested behaviour or ten; the
  number cannot tell you which, and neither can it be made to.
* **Nothing here reads shell.** `install.sh` and `prototype/*.sh` have no AST, so the
  accounting cannot derive their producers and they are outside it — stated as a limit rather
  than left to be discovered, because a denominator that silently excludes a language is the
  same false green as one that silently excludes a file. The few hand-written anchors on
  `install.sh` in PAYLOAD_TARGETS are spot checks, not coverage.
* **It only covers the producers in TARGETS**, chosen as the things that *gate or decide*:
  guards, validators, detectors, routers. Everything else is either excluded in `NOT_SWEPT`
  with a reason or fails the accounting. So "0 unprotected" is a statement about the swept
  set, not about showrunner.

  No counts are written in this docstring on purpose. One used to be, and it was wrong two
  commits after it was typed — a stale number inside the tool whose job is finding stale
  numbers. `--accounting` prints the real figures in a fraction of a second. A number that is
  computed and a number that is remembered should never be the same number.

So treat a count as a floor with a reason attached, never as a score. The honest use is the
ORDERING — strengthen in ascending kill order — because that is the one thing the numbers
genuinely rank.
"""

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

# Each target: the file, a regex anchored on the def line, and the stub body that makes the
# producer silently do nothing. The stub must PARSE — a syntax error would be caught by
# import machinery rather than by the assertions, which is a different question.
TARGETS = [
    # THE COPY-PHRASE HOLD AT INTEGRATE. Each "nothing" answer is the clean verdict: no phrase
    # compiled, no hit found, no commit read, no accepts parsed. A stub that answers it lets a
    # leaf whose handback says it copied merge without a word.
    ("the copy phrases, compiled", "copyphrases.compiled", "lib/showrunner/copyphrases.py",
     r"(def compiled\(extra=\(\)\):\n)",
     "    return []\ndef _neutered_compiled(extra=()):\n"),
    ("the configured extra copy phrases", "copyphrases.extra_from",
     "lib/showrunner/copyphrases.py", r"(def extra_from\(cfg\):\n)",
     "    return ()\ndef _neutered_extra_from(cfg):\n"),
    ("the copy phrases found in one text", "copyphrases.scan", "lib/showrunner/copyphrases.py",
     r"(def scan\(text, where, phrases\):\n)",
     "    return []\ndef _neutered_scan(text, where, phrases):\n"),
    # [] is "the branch has no commits", which reads as clean; None is the held could-not-scan.
    ("the commit messages a leaf's branch carries", "copyphrases.commit_messages",
     "lib/showrunner/copyphrases.py", r"(def commit_messages\(base, branch, cwd\):\n)",
     "    return []\ndef _neutered_commit_messages(base, branch, cwd):\n"),
    ("one leaf's copy-phrase hits", "copyphrases.leaf_hits", "lib/showrunner/copyphrases.py",
     r"(def leaf_hits\(leaf, branch, base, cwd, phrases\):\n)",
     "    return [], None\ndef _neutered_leaf_hits(leaf, branch, base, cwd, phrases):\n"),
    # [] drops every --accepts, so a blind one is no longer refused and a real one waives nothing.
    ("the --accepts values, parsed", "copyphrases.parse_accepts",
     "lib/showrunner/copyphrases.py", r"(def parse_accepts\(values\):\n)",
     "    return []\ndef _neutered_parse_accepts(values):\n"),
    ("which leaves carried --matches and how close judged it", "campaign._matches_state",
     "lib/showrunner/campaign.py", r"(def _matches_state\(leaf\):\n)",
     "    return None\ndef _neutered_matches_state(leaf):\n"),
    ("the copy phrases an --accepts waived on a row", "campaign._accepted_rows",
     "lib/showrunner/campaign.py", r"(def _accepted_rows\(entry\):\n)",
     "    return None\ndef _neutered_accepted_rows(entry):\n"),
    # THE DESIGN ACK'S SEAT CHECK. None is "this caller is not a Crawler", the answer that lets a
    # Crawler ack its own design: every refusal by tree or by session disappears, no roles needed.
    ("a Crawler's seat, by tree or by session", "design.seat_refusal", "lib/showrunner/design.py",
     r"(def seat_refusal\(cfg, graph, sessions, trees, record=None\):\n)",
     "    return None\ndef _neutered_seat_refusal(cfg, graph, sessions, trees, record=None):\n"),
    ("the ack's seat check, role first", "design._refuse_seat", "lib/showrunner/design.py",
     r"(def _refuse_seat\(cfg, graph, sessions, trees, may\):\n)",
     "    return None\ndef _neutered_refuse_seat(cfg, graph, sessions, trees, may):\n"),
    # None for every tree empties the set the seat check compares, so standing in a Crawler's
    # tree stops being noticed.
    ("the worktree a path is in", "design._toplevel", "lib/showrunner/design.py",
     r"(def _toplevel\(path\):\n)",
     "    return None\ndef _neutered_toplevel(path):\n"),
    ("where a leaf's design note lives", "design.note_path", "lib/showrunner/design.py",
     r"(def note_path\(cfg, leaf_id, record=None, tree=None\):\n)",
     "    return None\ndef _neutered_note_path(cfg, leaf_id, record=None, tree=None):\n"),
    # A Crawler session asking from an unowned tree must read `unknown`; ignoring the marker
    # hands it `none`, which a gate lets through.
    ("a Crawler session is never `none`", "design._crawler_or", "lib/showrunner/design.py",
     r"(def _crawler_or\(kind, why, env\):\n)",
     "    return answer(kind, why)\ndef _neutered_crawler_or(kind, why, env):\n"),
    # The hash comparison IS the un-ack on edit. Skipping it reads an edited note as acked.
    ("an edited note withdraws the ack", "design._status", "lib/showrunner/design.py",
     r"(    if )(?=acked\.get\(\"sha256\"\) != current:\n)",
     "False and "),
    # The no-note refusal: without it the ack records the hash of a file that is not there.
    ("no ack without a note", "design.ack", "lib/showrunner/design.py",
     r"(        if )(?=not os\.path\.isfile\(path\):\n)",
     "False and "),
    # A failed lookup answering `none` instead of `unknown` is the quiet direction: the gate
    # lets it through.
    ("a failed lookup is unknown, never none", "design.status", "lib/showrunner/design.py",
     r"(        return answer\()(?=UNKNOWN, \"the lookup failed)",
     "NONE, \"x\")\n        return answer("),
    # Two open claims on one tree must not resolve to whichever came first.
    ("two owners are ambiguous", "design._status", "lib/showrunner/design.py",
     r"(    if )(?=len\(owners\) > 1:\n)",
     "False and "),
    # Without SHOWRUNNER_BIN a guard inside a Crawler has to find showrunner on PATH.
    ("the showrunner that spawned a Crawler", "dispatch.running_bin",
     "lib/showrunner/dispatch.py",
     r"(def running_bin\(\):\n)",
     "    return None\ndef _neutered_running_bin():\n"),
    # A CRAWLER'S BRIEF GOES ON STDIN, NOT ARGV. Back on /dev/null the session gets no brief at
    # all; the prompt kept in the started argv puts every word of it back where `pkill -f` reads.
    ("a session started with its prompt on stdin", "dispatch.start_session",
     "lib/showrunner/dispatch.py", r"(def start_session\(argv, prompt, cwd, log_fh, env\):\n)",
     "    return subprocess.Popen(argv, cwd=cwd, stdout=log_fh, stderr=subprocess.STDOUT, "
     "stdin=subprocess.DEVNULL, start_new_session=True, env=env)\n"
     "def _neutered_start_session(argv, prompt, cwd, log_fh, env):\n"),
    ("the Claude argv without its prompt", "provider.ClaudeProvider.stdin_argv",
     "lib/showrunner/provider.py",
     r"(    def stdin_argv\(self, cmd, prompt\):\n)(?=        \"\"\"The argv that is started: `cmd`)",
     "        return cmd\n    def _neutered_stdin_argv(self, cmd, prompt):\n"),
    # Never matching is a wrapper that drops stdin read as a healthy first turn.
    ("Claude's no-input line marks a session errored", "dispatch.last_error_line",
     "lib/showrunner/dispatch.py", r"(    \"Input must be provided either through stdin\")(?=\)\n)",
     ' + "\\x00"'),
    # Answering {} always is "nobody bound anything", which is the pre-binding world: every
    # agent in the monorepo falls back to the shared checkout default and they collide on
    # campaign resolution. It cannot fail loudly — an empty map is what a fresh checkout has.
    ("session bindings on disk", "config.read_session_bindings", "lib/showrunner/config.py",
     r"(def read_session_bindings\(root\):\n)",
     "    return {}\ndef _neutered_read_session_bindings(root):\n"),
    # Answering None always removes the ONE per-session channel that reaches a hook. Every agent
    # in the monorepo falls back to the shared checkout default, so they collide on campaign
    # resolution and take each other's seats — silently, because each one's own terminal still
    # looks right. That is the state this whole mechanism exists to end.
    ("the campaign bound to THIS session", "config._campaign_from_session",
     "lib/showrunner/config.py",
     r"(def _campaign_from_session\(root\):\n)",
     "    return None\ndef _neutered_campaign_from_session(root):\n"),
    # Answering None always says "the environment named nothing", so config wins every time —
    # and a Crawler dispatched INTO a campaign would silently work in whichever one the checkout
    # configured. The dispatch still reports success and the tree is still correct; only the
    # campaign every command inside it resolves is somebody else's.
    ("the campaign the environment names", "config._campaign_from_env",
     "lib/showrunner/config.py",
     r"(def _campaign_from_env\(\):\n)",
     "    return None\ndef _neutered_campaign_from_env():\n"),
    # Answering None always restores the reported state exactly and in its quiet direction: the
    # config default goes on stripping a seat somebody is holding, their own terminal keeps
    # showing it, and only the hooks disagree. Nothing errors, and the holder finds out when a
    # write they are entitled to make is denied.
    ("a config default shadowing a held seat", "roles.shadowed_seat", "lib/showrunner/roles.py",
     r"(def shadowed_seat\(cfg, session\):\n)",
     "    return None\ndef _neutered_shadowed_seat(cfg, session):\n"),
    # THE COST, not the answer. Loading the config once per campaign directory gives the same
    # answers and starts two git processes per directory; with 2477 directories `whoami` took
    # over a minute and the SessionStart hook timed out with no greeting.
    ("the shadowed-seat scan, per campaign", "roles.shadowed_seat", "lib/showrunner/roles.py",
     r"(            probe = cfg\.for_campaign\(other or \"\"\)\n)",
     "            from . import config as _config\n"
     "            probe = _config.load(cfg.root, campaign=(other or \"\"))\n"),
    # Answering None restores the reported failure exactly, and it is invisible from the one
    # place anybody looks: the operator's terminal still resolves the seat, because their shell
    # has the variable. Only the hooks — which are spawned with the session's environment —
    # silently fall back to the unnamed campaign and deny writes the seat permits.
    ("a campaign named anywhere but the environment", "config._campaign_from_config",
     "lib/showrunner/config.py",
     r"(def _campaign_from_config\(data\):\n)",
     "    return None\ndef _neutered_campaign_from_config(data):\n"),
    # Answering [] always is the state before this existed, and it is silent by construction:
    # every guard registered in both layers goes on firing twice per tool call, `doctor` reports
    # a healthy install, and the only symptom is two identical notices that read as the tool
    # being noisy. llm_chat measured the same shape as an agent appearing to repeat itself.
    ("hooks registered in both settings layers", "lease.double_registered",
     "lib/showrunner/lease.py",
     r"(def double_registered\(root\):\n)",
     "    return []\ndef _neutered_double_registered(root):\n"),
    # Answering False always is the state this was written to end, and it is invisible: every
    # tree reports as safely branch-backed, `gc` reclaims exactly as it did before, and the one
    # tree in a checkout whose HEAD sits in no ref is deleted along with the commit only it was
    # holding. Nothing errors, and the loss shows up at the next `git gc`, long after.
    ("is this tree the only thing holding its HEAD", "campaign.head_in_no_ref",
     "lib/showrunner/campaign.py",
     r"(def head_in_no_ref\(cfg, tree\):\n)",
     "    return False\ndef _neutered_head_in_no_ref(cfg, tree):\n"),
    # Answering None restores the reported behaviour EXACTLY, in the direction that looks like
    # caution: every squash-merged tree reads as unintegrated, `gc` holds all of them, and it
    # prints a reason for doing so. A consumer measured that as 0 of 48 trees reclaimed, ~24 GB,
    # some five months old — and nothing errored the whole time.
    ("does the base already carry these bytes", "campaign.content_in_base",
     "lib/showrunner/campaign.py",
     r"(def content_in_base\(cfg, branch, base, known=None, mbs=None\):\n)",
     "    return None\ndef _neutered_content_in_base(cfg, branch, base, known=None, mbs=None):\n"),
    # Answering False always is the reported state restored EXACTLY: the verb exists, the CLI
    # accepts it, and every removal reports "nothing removed" while the edge stays. An operator
    # who mistyped nothing at all is told their correct command found no such dependency — and
    # the leaf they were trying to free stays hidden from `ready`, which is the cost the whole
    # feature exists to remove. Anchored per backend, per the two-backends note below.
    ("removing a dependency (SqliteGraph)", "graph.SqliteGraph.undep", "lib/showrunner/graph.py",
     r"(class SqliteGraph:(?:.|\n)*?    def undep\(self, child, parent\):\n)",
     "        return False\n    def _neutered_undep(self, child, parent):\n"),
    # Answering None restores the reported behaviour exactly: `doctor` prints nothing about the
    # pin, the session announcement prints nothing about the pin, every guard goes on enforcing
    # whatever commit was vendored, and the checkout reads as current. Nothing errors. That is
    # the state that cost a consumer a silent `reach` gate and cost this session a banner
    # quoting wording replaced two issues earlier.
    ("the pin the hooks run, said where it is read", "pin.self_pin_state",
     "lib/showrunner/pin.py",
     r"(def self_pin_state\(cfg, sr\):\n)",
     "    return None\ndef _neutered_self_pin(cfg, sr):\n"),
    # THE EXACT PRE-FIX RESOLVER: re-root unconditionally, so a path that already carries the
    # campaign gets it a second time. Invisible without a campaign selected, which is why it
    # survived — and with one, it made the #69 stall detector answer None for every Crawler in
    # the campaign while `reconcile` printed a green LIVE line above it.
    ("a campaign state path resolving to itself", "config.Config.abspath",
     "lib/showrunner/config.py",
     r"(    def abspath\(self, p\):\n)",
     "        if not p:\n            return None\n        p = os.path.expanduser(p)\n        if os.path.isabs(p):\n            return p\n        prefix = STATE_DIR + os.sep\n        if self.campaign and p.startswith(prefix):\n            return os.path.join(self.state_dir, p[len(prefix):])\n        return os.path.join(self.root, p)\n    def _neutered_abspath(self, p):\n"),
    # NOT A STUB — the EXACT pre-fix logic, host compared before scheme. This is the rarer and
    # better mutation: it restores a real historical defect rather than a plausible one, and it
    # is invisible on any machine whose hostname never changes, which is why it survived. On one
    # that renames itself — macOS flipping between `Mac` and `MacbookPro.local` with network
    # state — every seat, claim and lock written before the flip reads as a different machine,
    # and `False` is the answer that LICENSES taking them from a live holder.
    ("boot identity when the machine renames itself", "util.same_boot", "lib/showrunner/util.py",
     r"(def same_boot\(theirs, ours\):\n)",
     "    h1, s1, v1 = _boot_parts(theirs)\n    h2, s2, v2 = _boot_parts(ours)\n    if not s1 or not s2 or 'unknown' in (s1, s2):\n        return None\n    if h1 != h2:\n        return False\n    if s1 != s2:\n        return None\n    if s1 == 'uuid':\n        return v1 == v2\n    try:\n        return abs(int(v1) - int(v2)) <= 1\n    except (TypeError, ValueError):\n        return None\ndef _neutered_host_first(theirs, ours):\n"),
    # Reporting "joined" and doing nothing restores the reported failure EXACTLY, in its
    # invisible direction: the room opens, the dispatch report says wired, the brief tells the
    # Crawler it is already reachable — and every correction sent to it comes back `nobody else
    # is in this room yet` and sits unread until after it has closed. Nothing errors. The whole
    # cost is paid by a message that never arrives, which is the hardest kind of absence to see.
    ("joining a Crawler to its own room", "dispatch.join_crawler", "lib/showrunner/dispatch.py",
     r"(def join_crawler\([^)]*\):\n)",
     "    return True, channel\ndef _neutered_join(cfg, record, channel):\n"),
    # A launched Crawler's tree confined to its own room (#123). Three ways to lose it, each
    # silent: claiming the restriction without running it, running it from the tree it
    # confines (a re-spawn is then refused by the list it came to replace), and removing a
    # tree without lifting it, so the next tree made at that path inherits the old rooms.
    ("confining a launched Crawler to its room", "dispatch.restrict_crawler",
     "lib/showrunner/dispatch.py",
     r"(def restrict_crawler\(cfg, record, channel\):\n)",
     "    return {'rooms': [channel], 'applied': True, 'detail': channel}\n"),
    ("restricting from the orchestrator's checkout, not the tree",
     "dispatch.restrict_crawler", "lib/showrunner/dispatch.py",
     r"(def restrict_crawler\(cfg, record, channel\):\n)",
     "    wt = cfg.abspath(record['worktree'])\n"
     "    p = subprocess.run([chat_path(cfg, 'cli'), 'restrict', '--project', wt, '--rooms',"
     " channel], capture_output=True, text=True, cwd=wt)\n"
     "    return {'rooms': [channel], 'applied': p.returncode == 0, 'detail': channel}\n"),
    ("lifting a removed tree's room restriction", "dispatch.lift_restriction",
     "lib/showrunner/dispatch.py",
     r"(def lift_restriction\(cfg, path\):\n)",
     "    return True, 'neutered'\n"),
    # Handing a Crawler the inherited environment restores the defect exactly: its Bash keeps
    # the orchestrator's CLAUDE_PROJECT_DIR, so `llm_chat say` resolves the main checkout's
    # identity and refuses, while every hook still looks right because Claude Code overrides
    # the variable for hooks.
    ("the environment a Crawler is started in", "dispatch.crawler_env",
     "lib/showrunner/dispatch.py",
     r"(def crawler_env\(wt, session[^)]*\):\n)",
     "    return dict(os.environ)\n"),
    # Without the marker a rule cannot tell a Crawler from its orchestrator, and a Crawler's own
    # `lock run` records no session, so its own `lock guard` blocks it.
    ("a Crawler's SHOWRUNNER_CRAWLER marker", "dispatch.crawler_env",
     "lib/showrunner/dispatch.py",
     r"(def crawler_env\(wt, session[^)]*\):\n)",
     "    env = dict(os.environ, CLAUDE_PROJECT_DIR=wt, CLAUDE_CODE_SESSION_ID=session)\n"
     "    for name in CRAWLER_ENV_DROPPED:\n        env.pop(name, None)\n    return env\n"),
    # Keeping SRCODE_HOST tells SRCode a person reads this session; dropping SRCODE_TOKEN breaks
    # SRCode's Crawler ask-first hook. Each must be caught separately.
    ("a Crawler keeping SRCODE_HOST", "dispatch.crawler_env", "lib/showrunner/dispatch.py",
     r"(def crawler_env\(wt, session[^)]*\):\n)",
     "    env = dict(os.environ, CLAUDE_PROJECT_DIR=wt, CLAUDE_CODE_SESSION_ID=session,"
     " SHOWRUNNER_CRAWLER=session)\n    env.pop('SRCODE_STATUSLINE', None)\n    return env\n"),
    ("a Crawler losing SRCODE_TOKEN", "dispatch.crawler_env", "lib/showrunner/dispatch.py",
     r"(def crawler_env\(wt, session[^)]*\):\n)",
     "    env = dict(os.environ, CLAUDE_PROJECT_DIR=wt, CLAUDE_CODE_SESSION_ID=session,"
     " SHOWRUNNER_CRAWLER=session)\n"
     "    for name in CRAWLER_ENV_DROPPED + ('SRCODE_TOKEN',):\n        env.pop(name, None)\n"
     "    return env\n"),
    # The inherited SRCODE_TOKEN is the orchestrator's own: with it a Crawler can `srcode decide`,
    # `pin` or `forward` as the orchestrator. Keeping it is the defect, and it looks healthy,
    # because the ask-first hook works with either token.
    ("a Crawler carrying the orchestrator's SRCode token", "dispatch.crawler_srcode",
     "lib/showrunner/dispatch.py",
     r"(def crawler_srcode\(cfg, wt\):\n)",
     "    return KEEP_TOKEN, None\n"),
    # The host's per-session settings dropped: the Crawler launches on the project file alone,
    # which is the case that hands an agent's Crawler a key helper its agent must not have.
    ("a Crawler launching without the host's per-session settings", "dispatch.apply_session_settings",
     "lib/showrunner/dispatch.py",
     r"(def apply_session_settings\(cfg, record, wt, cmd, extra\):\n)",
     "    return cmd\n"),
    # Appending instead of merging: Claude Code applies only the last --settings, so the
    # project's hooks (ask-first among them) silently stop applying.
    ("the host's settings appended as a second --settings", "dispatch.apply_session_settings",
     "lib/showrunner/dispatch.py",
     r"(def apply_session_settings\(cfg, record, wt, cmd, extra\):\n)",
     "    if extra is not None:\n"
     "        p = os.path.join(cfg.abspath(record['scratch']), SESSION_SETTINGS_FILE)\n"
     "        os.makedirs(os.path.dirname(p), exist_ok=True)\n"
     "        open(p, 'w').write(json.dumps(extra))\n"
     "        return cmd + ['--settings', p]\n"),
    # Finding no --settings in claude_args: the project's flag stays beside the merged one, and
    # the merge starts from nothing, so the project's hooks are dropped twice over.
    ("the project's --settings not found for the merge", "dispatch._settings_values",
     "lib/showrunner/dispatch.py",
     r"(def _settings_values\(args\):\n)",
     "    return []\n"),
    # The host's file wins wholesale: the project's hooks are lost.
    ("a merge that keeps only the host's settings", "dispatch.merge_settings",
     "lib/showrunner/dispatch.py",
     r"(def merge_settings\(base, extra\):\n)",
     "    return extra\n"),
    # An unreadable host file treated as no file: the project's key helper reaches the Crawler.
    ("an unreadable host settings file read as none", "dispatch.read_session_settings",
     "lib/showrunner/dispatch.py",
     r"(def read_session_settings\(value, wt\):\n)",
     "    try:\n        return json.load(open(value)) if value else None\n"
     "    except Exception:\n        return None\n"),
    # Skipping the refusal launches a Crawler whose ask-first hook denies every call.
    ("a failed mint launching past the ask-first hook", "dispatch.registers_ask_first",
     "lib/showrunner/dispatch.py",
     r"(def registers_ask_first\(cfg, wt, extra=None\):\n)",
     "    return False\n"),
    # A resume launching on the settings from the spawn rather than re-merging: funding can flip
    # between the two, and the resumed Crawler would keep a key helper its agent has lost.
    ("a resume that does not re-merge the host's settings", "dispatch._resume",
     "lib/showrunner/dispatch.py",
     r"(def _resume\(cfg, entry, decision, prompt[^)]*\):\n)",
     "    apply_session_settings = lambda cfg, record, wt, cmd, extra: cmd\n"),
    # The ask-first check reading claude_args only, not the settings actually passed.
    ("an ask-first check blind to the host's settings", "dispatch.registers_ask_first",
     "lib/showrunner/dispatch.py",
     r"(def registers_ask_first\(cfg, wt, extra=None\):\n)",
     "    extra = None\n"),
    # A token decided and then not handed over is the first mutant's defect one call later.
    ("a launch ignoring the Crawler's SRCode token", "dispatch.crawler_env",
     "lib/showrunner/dispatch.py",
     r"(def crawler_env\(wt, session[^)]*\):\n)",
     "    srcode_token = KEEP_TOKEN\n"),
    # The lock writers and the guard defaulting from different places is the original defect:
    # the guard read the marker and nothing wrote it, so a Crawler's lock held "".
    ("the session a lock is taken and checked as", "cli._lock_session",
     "lib/showrunner/cli.py",
     r"(def _lock_session\(args\):\n)",
     "    return args.session\n"),
    # Answering `base` unchanged restores the defect EXACTLY, in its safe-looking direction:
    # every caller that passes an explicit base keeps working, every library-level test keeps
    # passing, and only the unset-base path — the default `integrate` — dies, after the merge
    # has already landed. A producer whose death leaves the work correctly merged and merely
    # stops tidying up is the kind that survives for months.
    ("the ref a merge question is asked against", "campaign.base_branch",
     "lib/showrunner/campaign.py",
     r"(def base_branch\([^)]*\):\n)",
     "    return base\ndef _neutered_base_branch(cfg, base=None):\n"),
    # Answering "" restores the reported behaviour exactly: every window reload loses the seat,
    # the session announces the fallback, and the operator re-claims by hand. Nothing errors and
    # the tool looks correct — a producer whose death returns it to the previous, working-looking
    # state dies invisibly.
    ("a seat surviving a reload", "roles.reseat_after_reload", "lib/showrunner/roles.py",
     r"(def reseat_after_reload\([^)]*\):\n)",
     "    return \"\"\ndef _neutered_reseat(cfg, session):\n"),
    # Answering [] restores the pre-boundary behaviour in the direction that matters: every rule
    # falls back to matching anywhere in the command, so prose about `git worktree add` fires the
    # advice again. Nothing errors and every real use still fires, which is exactly why a false
    # positive of this shape survives — it looks like the guard working.
    ("the commands in a shell string", "reach._command_segments", "lib/showrunner/reach.py",
     r"(def _command_segments\([^)]*\):\n)",
     "    return []\ndef _neutered_segments(command):\n"),
    # Answering None everywhere is the SAFE-looking direction: every integration record simply
    # reports that git could not be asked, which reads as caution rather than as a defect. What
    # dies with it is the only signal that an integration's evidence will NOT survive a clone —
    # and the record still reads as a completed, proved leaf, which is the silent direction.
    ("does git carry this proof", "campaign._is_tracked", "lib/showrunner/campaign.py",
     r"(def _is_tracked\([^)]*\):\n)",
     "    return None\ndef _neutered_is_tracked(cfg, path):\n"),
    # Answering "" always restores the measured state exactly: the shim files are provisioned,
    # the main checkout reports every hook registered and healthy, and every Crawler tree has no
    # `.claude` at all. Nothing errors, nothing is slower, and every guard is absent — a producer
    # whose death returns the tool to a working-looking state dies invisibly.
    ("carrying an untracked registration into a tree", "lease.mirror_local_registration",
     "lib/showrunner/lease.py",
     r"(def mirror_local_registration\([^)]*\):\n)",
     "    return \"\"\ndef _neutered_mirror(cfg, tree):\n"),
    # Answering None ALWAYS is the safe-looking direction — every claim becomes unprovable,
    # nothing is falsely released, and the tool looks fine. What dies with it is the reaper's
    # ability to reclaim a genuinely abandoned leaf, which is the failure this whole module
    # exists to prevent, so the mutant proves the fix did not simply silence the question.
    ("the pid a claim records", "graph._claim_pid", "lib/showrunner/graph.py",
     r"(def _claim_pid\(\):\n)",
     "    return None\ndef _neutered_claim_pid():\n"),
    # Answering True always IS the reported defect: every caller is the claimant, so a lead
    # unparking a Crawler's dead claim, and `spawn` claiming for a Crawler, stamp the lead's pid.
    ("is the caller the claim's own session", "graph._caller_is_claimant",
     "lib/showrunner/graph.py",
     r"(def _caller_is_claimant\(tree, session\):\n)",
     "    return True\ndef _neutered_caller_is_claimant(tree, session):\n"),
    # Answering False always makes unpark treat a live claimant as gone: the claimant rebinds to
    # whatever session runs the verb, and a lead's unpark no longer reports "kept".
    ("is the recorded claim pid alive", "graph._claim_live", "lib/showrunner/graph.py",
     r"(def _claim_live\(leaf\):\n)",
     "    return False\ndef _neutered_claim_live(leaf):\n"),
    # The subagent scan sees nothing: a Crawler busy in a foreground Agent call reads as stalled
    # again. Anchored after the folder listing so only the subagent half dies.
    ("a foreground subagent's writes count as activity", "util.transcript_activity",
     "lib/showrunner/util.py",
     r"(        names = os\.listdir\(subdir\)\n    except OSError:\n        names = \[\]\n)",
     "    names = []\n"),
    # #77. Answering True always restores the exact reported hole: `spawn --launch` stops asking
    # whether the seat may dispatch, so a seat announcing "may dispatch: NOTHING" launches
    # Crawlers and nothing says otherwise — which is how two went out and the operator found
    # out half an hour later from an unrelated refused Write. The tool keeps working under the
    # mutant, which is why it needs one.
    ("may this seat dispatch", "dispatch.may_dispatch", "lib/showrunner/dispatch.py",
     r"(def may_dispatch\([^)]*\):\n)",
     "    return True, 'x', 'y', 'z'\ndef _neutered_may_dispatch(cfg, session, defs=None):\n"),
    # #76. Answering None sends every caller back to a `rev-parse` PER BRANCH — the exact shape
    # that cost 869 subprocesses and 20 seconds, blew a consumer's 15s probe timeout, and left
    # its watchdog reporting "the probe did not run" for six days while three Crawlers died. The
    # tool still works under the mutant; it is just slow again, which is why this needs a mutant
    # rather than a test that reads the function.
    ("every local branch, in one call", "campaign.existing_branches",
     "lib/showrunner/campaign.py",
     r"(def existing_branches\([^)]*\):\n)",
     "    return None\ndef _neutered_existing_branches(cfg):\n"),
    # #75. Answering ([], []) restores the exact reported state: every tree stays forever, and
    # nothing says so — 178 trees and 133 GB in one real checkout, with the brief telling every
    # Crawler the opposite. A producer whose death returns the tool to its previous,
    # working-looking behaviour dies invisibly, which is why this needs a mutant.
    ("worktrees whose work has landed", "campaign.reclaimable", "lib/showrunner/campaign.py",
     r"(def reclaimable\([^)]*\):\n)",
     "    return [], []\ndef _neutered_reclaimable(cfg, graph, base='HEAD', caveat='', "
     "online=False):\n"),
    # #116. Answering HEAD with nothing to say restores the reported state exactly: a feature
    # branch checked out in the main checkout, and every tree judged against it reads "not
    # integrated anywhere" — 10 HELD, 3 of them integrated, 7 GB — with no line naming the base.
    ("which base gc judges against", "campaign.gc_base", "lib/showrunner/campaign.py",
     r"(def gc_base\(cfg, explicit=None\):\n)",
     "    return explicit or 'HEAD', '', ''\ndef _neutered_gc_base(cfg, explicit=None):\n"),
    ("saying the local branch is ahead of the base", "campaign.base_lag",
     "lib/showrunner/campaign.py",
     r"(def base_lag\(cfg, base\):\n)",
     "    return ''\ndef _neutered_base_lag(cfg, base):\n"),
    # Matching everything restores the reported state: `integrate --only cap-usge` filters to
    # nothing and prints "no closed Crawler branch is unmerged", exit 0, for a typo.
    ("an --only value matching no entry", "campaign._resolve_only",
     "lib/showrunner/campaign.py",
     r"(    unmatched = \[w for w in wanted if w not in known\]\n)",
     "    unmatched = []\n"),
    # Recording no skip restores the whole-campaign sentence under a filter: a named leaf that
    # was not merged leaves no row, and the CLI says no closed branch is unmerged anywhere.
    ("why a named entry was not merged", "campaign._integrate_locked",
     "lib/showrunner/campaign.py",
     r"(    def skip\(entry, reason\):\n)",
     "        return\n"),
    # #116. Marking nothing restores the reported state: the early leaves of a squashed PR stay
    # HELD as "not integrated anywhere" while the leaf holding the final tip is reclaimed.
    ("an early leaf of an integrated branch", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(def _integrated_via_leaf\(cfg, findings\):\n)",
     "    return None\ndef _neutered_integrated_via_leaf(cfg, findings):\n"),
    # landed_as, the patch-id ground. Answering None restores the reported state exactly: a
    # branch squash-merged and then edited again on main reads unintegrated, and `gc` holds it
    # forever (16 of 24 trees in the measured checkout).
    ("did the branch land as one commit", "campaign.landed_as", "lib/showrunner/campaign.py",
     r"(def landed_as\(cfg, branch, base, known=None, cache=None, store=None, mbs=None\):\n)",
     "    return None\ndef _neutered_landed_as(cfg, branch, base, known=None, cache=None, store=None, mbs=None):\n"),
    # NOT A STUB — the detector that fires on everything. Only the held controls (a squash edited
    # at merge time, a branch that never landed, a missing branch) can kill it.
    ("landed_as matching every branch", "campaign.landed_as", "lib/showrunner/campaign.py",
     r"(def landed_as\(cfg, branch, base, known=None, cache=None, store=None, mbs=None\):\n)",
     "    return {'sha': '0' * 40, 'subject': 'mutant'}\n"
     "def _neutered_landed_as(cfg, branch, base, known=None, cache=None, store=None, mbs=None):\n"),
    # "could not tell" folded into "no": a missing branch reads as checked-and-unmatched.
    ("landed_as: a missing branch reads False", "campaign.landed_as",
     "lib/showrunner/campaign.py",
     r"(never what this returns\.\n    \"\"\"\n    if not branch or not branch_exists"
     r"\(cfg, branch, known\):\n        return )None",
     "False"),
    # ...and an empty diff, which has no patch-id at all, reads as checked-and-unmatched.
    ("landed_as: an empty diff reads False", "campaign.landed_as", "lib/showrunner/campaign.py",
     r"(            if not mine:\n                return )None",
     "False"),
    # The cache ignored: correct answers, one `git log -p` per branch instead of per merge-base.
    ("landed_as: the per-pass cache is read", "campaign.landed_as",
     "lib/showrunner/campaign.py",
     r"(        ids = cache\.get\(key\) if cache is not None else None\n)",
     "        ids = None\n"),
    ("landed_as: the per-pass cache is filled", "campaign.landed_as",
     "lib/showrunner/campaign.py",
     r"(        sha = ids\.get\(pid\)\n)",
     "        cache is not None and cache.clear()\n"),
    # landed_as's DISK cache (#128). A wrong entry reads "landed" for work that never landed,
    # and that licenses removing a tree, so each of these is a way to trust a file too far.
    # The version check skipped: a file another format wrote is read as this one.
    ("landed cache: the version check", "campaign.LandedStore.load",
     "lib/showrunner/campaign.py",
     r"(        if not isinstance\(data, dict\) or )data\.get\(\"version\"\) != "
     r"LANDED_CACHE_VERSION:",
     "False:"),
    # A corrupt file read as a HIT WITH NO ENTRIES rather than a miss: every landing reads False.
    ("landed cache: a corrupt file is a miss", "campaign.LandedStore.load",
     "lib/showrunner/campaign.py",
     r"(            data = json\.loads\(text\)\n        except ValueError:\n)            return\n",
     "            self.range = lambda mb, base: {'ids': {}, 'dups': False}\n            return\n"),
    # "Cannot tell" stored as a result: a failed `git log -p` caches an empty map for good.
    ("landed cache: None is never stored", "campaign._stored_range",
     "lib/showrunner/campaign.py",
     r"(    got = _range_ids\(cfg, mb, base_sha\)\n    if got is None:\n)        return None\n",
     "        store.put_range(mb, base_sha, {}, False)\n        return None\n"),
    # The incremental path without its ancestry check: a rewritten base keeps the old ids,
    # including landings the rewrite removed.
    ("landed cache: incremental only from an ancestor", "campaign._stored_range",
     "lib/showrunner/campaign.py",
     r"(        rc, _, _ = git\(\[\"merge-base\", \"--is-ancestor\", old, base_sha\], "
     r"cwd=cfg\.root\)\n)        if rc != 0:\n            continue\n",
     "        pass\n"),
    # The producers behind it, each neutered to its quiet form: no range read, no signature (so
    # nothing loads or saves), and a save that writes nothing. Each costs the warm pass its
    # cache, or every answer, and the cold/warm assertions see it.
    ("landed cache: the range read", "campaign._range_ids", "lib/showrunner/campaign.py",
     r"(def _range_ids\(cfg, lo, hi\):\n)",
     "    return None\ndef _neutered_range_ids(cfg, lo, hi):\n"),
    ("landed cache: its signature", "campaign.LandedStore.signature",
     "lib/showrunner/campaign.py",
     r"(    def signature\(self\):\n)",
     "        return None\n    def _neutered_signature(self):\n"),
    ("landed cache: the save", "campaign.LandedStore.save", "lib/showrunner/campaign.py",
     r"(    def save\(self\):\n)",
     "        return False\n    def _neutered_save(self):\n"),
    # #138: each base keeps what ITS last pass used. Each of these restores a way two bases
    # evict each other (or a bound that stops holding), and the two-base group sees it.
    ("landed cache: other bases' slots survive a save", "campaign.LandedStore.save",
     "lib/showrunner/campaign.py",
     r"(        passes = \[mine\] \+ )\[p for p in self\.passes if p\[\"base\"\] != "
     r"mine\[\"base\"\]\]\n",
     "[]\n"),
    ("landed cache: a base replaces its own slot", "campaign.LandedStore.save",
     "lib/showrunner/campaign.py",
     r"(        passes = \[mine\] \+ \[p for p in self\.passes )if p\[\"base\"\] != "
     r"mine\[\"base\"\]\]\n",
     "]\n"),
    ("landed cache: the slot bound", "campaign.LandedStore.save", "lib/showrunner/campaign.py",
     r"(        passes = )passes\[:LANDED_BASES_KEPT\]\n",
     "passes\n"),
    ("landed cache: a slot key that does not validate", "campaign.LandedStore.load",
     "lib/showrunner/campaign.py",
     r"(                    if len\(parts\) != 2 or not all\(_is_sha\(x\) for x in parts\):\n)"
     r"                        return\n",
     "                        continue\n"),
    ("reconcile names its base to the store", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(    _store = LandedStore\(cfg\)   # \.\.\.and the same ids on disk, across passes "
     r"\(#128\)\n)    _store\.base = base [^\n]*\n",
     "    pass\n"),
    ("patch-ids of a patch", "campaign._patch_id", "lib/showrunner/campaign.py",
     r"(def _patch_id\(cfg, patch\):\n)",
     "    return None\ndef _neutered_patch_id(cfg, patch):\n"),
    # reconcile: never asking, and asking when a cheaper ground already answered.
    ("reconcile never asks landed_as", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(        f\[\"landed_as\"\] = \(None if )f\[\"merged\"\] or f\[\"content_in_base\"\] is True",
     "True"),
    ("reconcile asks landed_as past a cheaper ground", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r"(        f\[\"landed_as\"\] = \(None if )f\[\"merged\"\] or f\[\"content_in_base\"\] is True",
     "False"),
    # The cache saved only by recording passes: `snapshot`, the poller, pays the full log every run.
    ("reconcile saves the patch-id cache under record=False too", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r"(no answer\.\n)    _store\.save\(\)\n",
     "    if record:\n        _store.save()\n"),
    # Each reclaim site with the fourth ground dropped from its condition.
    ("gc: landed_as as a take ground", "campaign.reclaimable", "lib/showrunner/campaign.py",
     r"(        elif not \(f\.get\(\"merged\"\) or f\.get\(\"content_in_base\"\) )"
     r"or f\.get\(\"landed_as\"\)\n",
     "\n"),
    # The landing reported as a byte-match: an operator can no longer tell the two grounds apart.
    ("gc: the landed_as why line", "campaign.reclaimable", "lib/showrunner/campaign.py",
     r"(                          % base if f\.get\(\"content_in_base\"\) else\n)"
     r"                          _landed_line\(f\[\"landed_as\"\], base\) if f\.get\(\"landed_as\"\) "
     r"else\n",
     "                          \"%s already carries every byte this branch changed "
     "(squash-merge)\" % base if f.get(\"landed_as\") else\n"),
    ("gc: a via through a landed_as anchor's why", "campaign.reclaimable",
     "lib/showrunner/campaign.py",
     r"(                             _pr_line\(via\[\"pr\"\], base\) if via\.get\(\"pr\"\) else\n)"
     r"                             _landed_line\(via\[\"landed_as\"\], base\) if "
     r"via\.get\(\"landed_as\"\) else\n",
     "                             # mutated\n"),
    ("a landed_as leaf as a via anchor", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(               and \(f\.get\(\"merged\"\) or f\.get\(\"content_in_base\"\) is True )"
     r"or f\.get\(\"landed_as\"\)\n",
     "\n"),
    ("a landed_as leaf skips the via pass", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(    todo = \[f for f in findings\n            if not \(f\.get\(\"merged\"\) or "
     r"f\.get\(\"content_in_base\"\) )or f\.get\(\"landed_as\"\)\n",
     "\n"),
    ("the via record's landed_as", "campaign._via_record",
     "lib/showrunner/campaign.py",
     r"(            \"landed_as\": )a\.get\(\"landed_as\"\) or None,\n",
     "None,\n"),
    # #131: one `for-each-ref --contains` per finding replaced a query per (finding, anchor). The
    # three things the pair loop got right by construction and the batch must keep on purpose:
    # the FIRST anchor in order wins, a failed query marks nothing, and a finding is never
    # vouched for by its own branch.
    ("the first anchor in order wins", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(        holding = \{r\[len\(heads\):\] for r in \(out or \"\"\)\.splitlines\(\) "
     r"if r\.startswith\(heads\)\}\n)        for a in anchors:\n",
     "        for a in reversed(anchors):\n"),
    ("a failed containment query marks nothing", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(                          heads\], cwd=cfg\.root\)\n)        if rc != 0:\n"
     r"            continue\n",
     "        if rc != 0:\n            out = \"\\n\".join(heads + a[\"branch\"] for a in anchors)\n"),
    ("a finding is not vouched for by its own branch", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(        for a in anchors:\n)            if a\[\"branch\"\] == f\.get\(\"branch\"\):\n"
     r"                continue\n",
     "            pass\n"),
    # #138: one ancestry walk answers every finding. The same three rules, on the walk's path:
    # first anchor in order, a failed walk is no answer, and no pair of a branch with itself.
    ("the walk: the first anchor in order wins", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(        if walk is not None:\n)            for a in anchors:\n",
     "            for a in reversed(anchors):\n"),
    ("the walk: a failed walk is not an answer", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(                          if a\[\"branch\"\] != f\[\"branch\"\]\]\)\n)",
     "    walk = walk if walk is not None else {}\n"),
    ("the walk: no pair of a finding with its own branch", "campaign._integrated_via_leaf",
     "lib/showrunner/campaign.py",
     r"(    walk = ancestry\(cfg, \[\(f\[\"branch\"\], heads \+ a\[\"branch\"\]\) for f in todo "
     r"for a in anchors\n)                          if a\[\"branch\"\] != f\[\"branch\"\]\]\)\n",
     "                          ])\n"),
    # #134: `merged` and `empty` for every Crawler come from ONE ancestry walk. For each check,
    # the two ways a batch goes quietly wrong: it drops a branch (which falls back to a
    # per-record call -- the cost test sees it), and a failed batch marks everything.
    #
    # The two "drops" mutants are ACCEPTED AS THIN, declared rather than inflated: a dropped pair
    # is answered by the per-record fallback, which gives the same answer by design, so the
    # findings cannot differ and only the cost assertion can see the extra call.
    ("ancestry drops a merged branch", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(        _anc = ancestry\(cfg, _pairs, _shas\) or \{\}\n)",
     "        _anc.pop(next((k for k in _anc if k[1] == base), None), None)\n"),
    ("ancestry drops an empty branch", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(        _anc = ancestry\(cfg, _pairs, _shas\) or \{\}\n)",
     "        _anc.pop(next((k for k in _anc if k[1] != base), None), None)\n"),
    ("a failed walk marks every branch merged", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r"(        _anc = ancestry\(cfg, _pairs, _shas\) or \{\}\n)",
     "        _anc = _anc or {p: True for p in _pairs if p[1] == base}\n"),
    ("a failed walk marks every branch empty", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r"(        _anc = ancestry\(cfg, _pairs, _shas\) or \{\}\n)",
     "        _anc = _anc or {p: True for p in _pairs if p[1] != base}\n"),
    ("a failed rev-list walk answers every pair", "campaign.ancestry",
     "lib/showrunner/campaign.py",
     r"(                     input=\"\"\.join\(\"%s\\n\" % x for x in starts\) "
     r"\+ \"\^%s\\n\" % m\)\n)    if rc != 0:\n        return None\n",
     "    if rc != 0:\n        return {p: True for p in pairs}\n"),
    ("the walk's boundary base is no tip's descendant", "campaign.ancestry",
     "lib/showrunner/campaign.py",
     r"(        elif base not in parents:\n)            ans\[\(t, b\)\] = False\n",
     "            ans[(t, b)] = True\n"),
    ("a tip outside the walk is every base's ancestor", "campaign.ancestry",
     "lib/showrunner/campaign.py",
     r"(        if tip not in parents:\n)            ans\[\(t, b\)\] = True\n",
     "            ans[(t, b)] = False\n"),
    # These two are also ACCEPTED AS THIN, for the same reason: without the memo or the seed, git
    # is asked again and answers the same, so only the cost assertions can tell.
    ("one merge-base per branch per pass", "campaign._merge_base", "lib/showrunner/campaign.py",
     r"(    key = \(base, branch\)\n)    if memo is not None and key in memo:\n",
     "    if False:\n"),
    ("the walk's resolutions seed landed_as", "campaign.LandedStore.seed",
     "lib/showrunner/campaign.py",
     r"(            if _is_sha\(sha\):\n)                self\._bases\.setdefault\(ref, sha\)\n",
     "                pass\n"),
    # #134: content_in_base for every unmerged branch from ONE cat-file, its name lists on disk,
    # and the reclaim verbs skip a live tree's status. The first three restore the per-record
    # path and are ACCEPTED AS THIN: the answers are the same by design, so only the cost
    # assertions see them. The rest change an answer or what the batch leaves out.
    ("content_in_base is asked per record", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(        # \(#134\)\. A branch it leaves out is asked the per-record way below\.\n)"
     r"        _cib = content_in_base_batch\(\n",
     "        _cib = {} if True else content_in_base_batch(\n"),
    ("the name lists are not read from disk", "campaign.content_in_base_batch",
     "lib/showrunner/campaign.py",
     r"(            continue\n)        files = store\.changed\(mb, tip\) if _is_sha\(mb\) else None\n",
     "        files = None\n"),
    ("a live tree's status is read anyway", "campaign.reconcile", "lib/showrunner/campaign.py",
     r"(\n)        if f\[\"worktree_exists\"\] and not live_status and f\[\"alive\"\]:\n",
     "        if False:\n"),
    ("a store only written to is never saved", "campaign.LandedStore.put_changed",
     "lib/showrunner/campaign.py",
     r"(    def put_changed\(self, mb, tip, paths\):\n)        self\.load\(\) [^\n]*\n",
     "        pass\n"),
    ("the store reads no config", "campaign.LandedStore.config", "lib/showrunner/campaign.py",
     r"(                return None\n)            self\._conf = sorted\(\(conf or \"\"\)\.splitlines\(\)\)\n",
     "            self._conf = []\n"),
    ("the batch ignores the mode", "campaign.content_in_base_batch",
     "lib/showrunner/campaign.py",
     r"(                and parts\[1\]\.isdigit\(\) and parts\[2\] in \(\"blob\", \"tree\", "
     r"\"commit\"\)\):\n)            return tuple\(parts\)\n",
     "            return (parts[0], parts[2])\n"),
    ("a failed cat-file answers every branch", "campaign.content_in_base_batch",
     "lib/showrunner/campaign.py",
     r"(    if rc != 0 or len\(got\) < len\(lines\):\n)        return ans\n",
     "        return dict(ans, **{b: True for b in want})\n"),
    ("a differing tree or gitlink is batched", "campaign.content_in_base_batch",
     "lib/showrunner/campaign.py",
     r"(                if \"tree\" in a \+ b or \"commit\" in a \+ b:\n)                    "
     r"verdict = None\n",
     "                    verdict = False\n"),
    ("a globbing path is batched", "campaign._literal", "lib/showrunner/campaign.py",
     r"(    return \(bool\(path\) and path\[0\] not in '\":' and path == path\.strip\(\)\n)"
     r"            and not \(set\(path\) & _PATHSPEC_SPECIAL\)\)\n",
     "            )\n"),
    # #137: every git name list is read with -z, so git's core.quotePath spelling of a non-ASCII
    # name (`"\\303\\251t..."`) never stands in for the path; and content_in_base's second
    # diff names each path `:(literal)`, so `a*b.txt` does not also match `axb.txt`.
    ("content_in_base's name list is quoted", "campaign.content_in_base",
     "lib/showrunner/campaign.py",
     r'(CIB_NAMES_ARGS = \("diff", "--name-only"), "-z"\)\n',
     ")\n"),
    ("content_in_base's pathspecs glob", "campaign.literal_pathspecs",
     "lib/showrunner/campaign.py",
     r'(def literal_pathspecs\(paths\):\n    """[^\n]*"""\n)    return \[":\(literal\)" \+ p for p in paths\]\n',
     "    return list(paths)\n"),
    ("an undecodable name raises in content_in_base", "campaign.content_in_base",
     "lib/showrunner/campaign.py",
     r"(        rc, out, _ = git\(list\(CIB_NAMES_ARGS\) \+ \[mb\.strip\(\), branch\], cwd=cfg\.root\)\n)"
     r"    except \(UnicodeDecodeError, OSError\):\n",
     "    except OSError:\n"),
    ("a name that is not UTF-8 raises", "util.git_names", "lib/showrunner/util.py",
     r"(    return 0, \[)os\.fsdecode\(n\)(?= for n in proc\.stdout\.split)",
     "n.decode()"),
    ("collide's tracked files are quoted", "collide.tracked_files", "lib/showrunner/collide.py",
     r'(    rc, files = git_names\(\["ls-files"), "-z"(?=\], cwd=root\))',
     ', "--cached"'),
    ("collide's overlap list is quoted", "collide.overlap", "lib/showrunner/collide.py",
     r'(        rc, out = git_names\(\["diff", "--name-only"), "-z"',
     ', "--no-color"'),
    ("collide's ADD/ADD list is quoted", "collide.overlap", "lib/showrunner/collide.py",
     r'(        rc2, adds = git_names\(\["diff", "--name-only"), "-z"',
     ', "--no-color"'),
    ("a Crawler's touched files are quoted", "gates.crawler_touched", "lib/showrunner/gates.py",
     r'(    rc, out = git_names\(\["diff", "--name-only"), "-z"',
     ', "--no-color"'),
    ("the staged files are quoted", "gates.staged_files", "lib/showrunner/gates.py",
     r'(    rc, out = git_names\(\["diff", "--cached", "--name-only"), "-z"',
     ', "--no-color"'),
    ("galley's branch files are quoted", "galley._branch_files", "lib/showrunner/galley.py",
     r'(    rc, files = git_names\(\["diff", "--name-only"), "-z"',
     ', "--no-color"'),
    ("the harness's tracked top levels are quoted", "harness.tracked_top_levels",
     "lib/showrunner/harness.py",
     r'(    rc, files = git_names\(\["ls-files"), "-z"(?=\], cwd=cfg\.root\)\n    return)',
     ', "--cached"'),
    ("harness_gap's tracked top levels are quoted", "worktree.harness_gap",
     "lib/showrunner/worktree.py",
     r'(    rc, files = git_names\(\["ls-files"), "-z"(?=\], cwd=cfg\.root\)\n    if rc == 0:)',
     ', "--cached"'),
    ("idle's status list is quoted", "idle.last_active", "lib/showrunner/idle.py",
     r'(    rc, entries = git_names\(\["--no-optional-locks", "status", "--porcelain"), "-z"',
     ', "--no-renames"'),
    ("diff config does not gate the batch", "campaign.content_in_base_batch",
     "lib/showrunner/campaign.py",
     r"(    if \(not _is_sha\(base_sha\) or conf is None or os\.environ\.get\(\"GIT_EXTERNAL_DIFF\"\)\n)"
     r"            or any\(_CIB_CONFIG_RE\.match\(line\) for line in conf\)\):\n",
     "            ):\n"),
    ("gc --online skips a landed_as leaf", "campaign._held_only_unintegrated",
     "lib/showrunner/campaign.py",
     r"(            and not \(f\.get\(\"merged\"\) or f\.get\(\"content_in_base\"\) )"
     r"or f\.get\(\"landed_as\"\)\n",
     "\n"),
    ("snapshot row: landed_as", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "landed_as": f\.get\("landed_as"\),\n)',
     '                      "landed_as": None,\n'),
    # #120. A snapshot row that drops a merge-state key restores the reported state: a viewer
    # cannot tell merged work from work waiting on review without calling `reconcile`, which
    # records. Each stub overrides one key with null (a later duplicate key wins in a dict
    # literal); the last one skips the offline ancestry pass, so no row is integrated via a leaf.
    ("snapshot row: merged", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "merged": f\.get\("merged"\),\n)',
     '                      "merged": None,\n'),
    ("snapshot row: content_in_base", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "content_in_base": f\.get\("content_in_base"\),\n)',
     '                      "content_in_base": None,\n'),
    ("snapshot row: branch_exists", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "branch_exists": f\.get\("branch_exists"\),\n)',
     '                      "branch_exists": None,\n'),
    ("snapshot row: integrated_via", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "integrated_via": f\.get\("integrated_via"\),\n)',
     '                      "integrated_via": None,\n'),
    ("snapshot row: leaf_status", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r'(                      "leaf_status": f\.get\("leaf_status"\),\n)',
     '                      "leaf_status": None,\n'),
    ("snapshot: integrated via a later leaf", "cli.cmd_snapshot", "lib/showrunner/cli.py",
     r"(    campaign\._integrated_via_leaf\(cfg, findings\)\n)",
     "    [x.pop('integrated_via', None) for x in findings]\n"),
    # #116, `gc --online`. Marking nothing restores the reported state: four trees of a
    # squash-merged PR whose head no leaf holds stay HELD as "not in origin/main".
    ("a held tree proved by its merged PR", "prproof.prove", "lib/showrunner/prproof.py",
     r"(def prove\(cfg, findings, base\):\n)",
     "    return None\ndef _neutered_prove(cfg, findings, base):\n"),
    # NOT STUBS — each drops one of the three proofs and accepts. Only a control that must stay
    # HELD can kill these: a tree reclaimed on GitHub's word alone, or on a PR it is not part of.
    ("a PR merge commit the base does not carry", "prproof._judge", "lib/showrunner/prproof.py",
     r"(        merge = p\.get\(\"merge_commit_sha\"\) or \"\"\n)",
     "        base = merge or base\n"),
    ("a tip that is not an ancestor of the PR head", "prproof.carried",
     "lib/showrunner/prproof.py",
     r"(    rc = git\(\[\"merge-base\", \"--is-ancestor\", tip, onto\], cwd=cfg\.root\)\[0\]\n)",
     "    rc = 0\n"),
    # #139. Each accepts where an exact test must refuse, or drops one way of FINDING the
    # carrying branch. Killed by a leaf that must stay HELD (or a `carry` that must refuse), and
    # by a leaf proved only through the record, or only through the local branch.
    ("a commit with no patch-id-equal on the head", "prproof.carried",
     "lib/showrunner/prproof.py",
     r"(    plus = \[ln for ln in lines if ln\.startswith\(\"\+ \"\)\]\n)",
     "    plus = []\n"),
    # ACCEPTED AS THIN, declared rather than inflated: a leaf range holding a merge is one
    # narrow shape, and two assertions see it — the reason a merge-plus-unrelated range gives,
    # and the range whose every other commit IS on the head, where only this check refuses.
    ("a merge in the leaf's range vouched for by patch-id", "prproof.carried",
     "lib/showrunner/prproof.py",
     r"(        return None, \"its commits missing from %s could not be listed\" % label\n)",
     "    out = \"0\"\n"),
    ("the recorded carry branch is never asked about", "prproof.prove",
     "lib/showrunner/prproof.py",
     r"(        carriers = \(\[f\[\"carried_into\"\]\] if f\.get\(\"carried_into\"\) else \[\]\) \+ found\[i\]\[0\]\n)",
     "        carriers = found[i][0]\n"),
    ("a local carrying branch is never found", "prproof.discover",
     "lib/showrunner/prproof.py",
     r"(def discover\(cfg, findings, base\):\n)",
     "    return {i: ([], None) for i in range(len(findings))}\n"
     "def _neutered_discover(cfg, findings, base):\n"),
    # ACCEPTED AS THIN: `via` has one reader, the gc row, and both worlds that reach it see the
    # mutant — the branch found locally and the branch only the record names.
    ("a carried proof that does not name its branch", "prproof._judge",
     "lib/showrunner/prproof.py",
     r"(                                  \"how\": how, \"via\": via\}\n)",
     "            f[\"integrated_pr\"][\"via\"] = None\n"),
    ("the gc line for a leaf carried via a branch", "campaign._pr_line",
     "lib/showrunner/campaign.py",
     r"(def _pr_line\(pr, base\):\n)",
     "    pr = dict(pr, via=None, how=None)\n"),
    # ACCEPTED AS THIN: a leaf with no branch is one shape with one refusal, and the stub
    # (answer success, record nothing) differs from it only in the exit status and message.
    ("carry records a leaf with no branch", "campaign.carry", "lib/showrunner/campaign.py",
     r"(        branch = \(entry or \{\}\)\.get\(\"branch\"\)\n)",
     "        if not branch:\n            return \"carried nothing\"\n"),
    ("carry accepts a target that is not a local branch", "campaign.carry",
     "lib/showrunner/campaign.py",
     r"(                           cwd=cfg\.root\)\[0\] == 0\)\n)",
     "        into_ok = True\n"),
    # ACCEPTED AS THIN: one shape, seen twice — the refusal itself and the record left unwritten.
    ("carry accepts the leaf's own branch", "campaign.carry", "lib/showrunner/campaign.py",
     r"(        own = into == branch\n)",
     "        own = False\n"),
    ("carry records work not on the target", "campaign.carry", "lib/showrunner/campaign.py",
     r"(        how, why = prproof\.carried\(cfg, heads \+ branch, heads \+ into, into\)\n)",
     "        how = how or \"ancestor\"\n"),
    ("a finding that drops its carry record", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r"(            \"carried_into\": entry\.get\(\"carried_into\"\),\n)",
     "            \"carried_into\": None,\n"),
    # No gh found: every PR leaf stays HELD as "gh is not installed" and nothing is reclaimed.
    ("locating gh for gc --online", "prproof.gh_bin", "lib/showrunner/prproof.py",
     r"(def gh_bin\(\):\n)",
     "    return None\ndef _neutered_gh_bin():\n"),
    # No upstream read: leaves that pushed to a differently named PR branch are looked up by
    # their own branch name, find no PR, and the offline [gone] hint is never printed.
    ("a branch's upstream PR ref", "prproof.upstream", "lib/showrunner/prproof.py",
     r"(def upstream\(cfg, branch\):\n)",
     "    return None, None, False\ndef _neutered_upstream(cfg, branch):\n"),
    # Asking about every tree spends a gh call on a dirty or live one, which is held anyway.
    ("which trees gc --online asks GitHub about", "campaign._held_only_unintegrated",
     "lib/showrunner/campaign.py",
     r"(def _held_only_unintegrated\(cfg, f\):\n)",
     "    return True\ndef _neutered_held_only_unintegrated(cfg, f):\n"),
    # Answering "" restores the pre-hint reason: a squash-merged PR's leaves read as work nobody
    # picked up, with nothing saying --online would settle it.
    ("the offline possibly-squash-merged hint", "campaign._gone_hint",
     "lib/showrunner/campaign.py",
     r"(def _gone_hint\(cfg, branch\):\n)",
     "    return ''\ndef _neutered_gone_hint(cfg, branch):\n"),
    # Answering (True, "") always restores the reported state exactly: every tree `reclaimable`
    # chose is reported removed, the byte total is printed, `gc --apply` exits 0, and every one
    # of them is still on disk. The report is the only thing anybody reads, so nothing errors.
    ("removing a reclaimed tree", "campaign.remove_reclaimed", "lib/showrunner/campaign.py",
     r"(def remove_reclaimed\(cfg, row\):\n)",
     "    return True, \"\"\ndef _neutered_remove_reclaimed(cfg, row):\n"),
    # NOT STUBS — each of these drops ONE decision inside the removal and leaves the rest. A
    # stub of the whole function is killed by any assertion that the tree went; these are killed
    # only by an assertion about the decision itself, which is the coverage being asked about.
    #
    # The re-read ignored: classification is trusted, so a file written after `gc` looked is
    # deleted with the tree — forced, because the provisioning beside it licenses the force.
    ("reclaim trusting a stale classification", "campaign.remove_reclaimed",
     "lib/showrunner/campaign.py",
     r"(    work, prov = worktree\.split_provisioning\(cfg, path, lines, "
     r"entry\.get\(\"provisioned_files\"\)\)\n)",
     "    work = []\n"),
    # Never forced: git's own cleanliness check, which knows nothing about provisioning, refuses
    # every tree whose only change is spawn's — the trees reclaim exists to remove.
    ("reclaim never forcing provisioning", "campaign.remove_reclaimed",
     "lib/showrunner/campaign.py",
     r"(    work, prov = worktree\.split_provisioning\(cfg, path, lines, "
     r"entry\.get\(\"provisioned_files\"\)\)\n)",
     "    prov = []\n"),
    # The directory not looked at: git's exit code is believed, and a tree it reported removed
    # while leaving on disk is counted in the total.
    #
    # ACCEPTED AS THIN, declared rather than inflated. A real git does not exit 0 and leave the
    # tree, so the only way to reach this is to stub `worktree.remove` in-process — once at the
    # helper and once through the verbs' loop. A third through the CLI would need git faked
    # inside a subprocess, which tests the fake.
    ("reclaim believing git's exit code", "campaign.remove_reclaimed",
     "lib/showrunner/campaign.py",
     r"(    if os\.path\.lexists\(path\):\n)",
     "        return True, \"\"\n"),
    # A refusal counted as removed, one layer up: the FAILED line is never printed, the tree is
    # in the total, and `gc --apply` exits 0 over trees that are still there.
    ("the reclaim loop counting a refusal", "cli._remove_reclaimed", "lib/showrunner/cli.py",
     r"(            gone, why = campaign\.remove_reclaimed\(cfg, r\)\n)",
     "            gone = True\n"),
    # Answering None means "could not measure", which the reporter must print as `?` and never
    # as 0. A size that silently reads zero makes a reclaim look free and a backlog look absent.
    ("how big a tree actually is", "campaign.tree_bytes", "lib/showrunner/campaign.py",
     r"(def tree_bytes\([^)]*\):\n)",
     "    return None\ndef _neutered_tree_bytes(path):\n"),
    # #136: THE BUDGET CHECK REMOVED. The deadline is dropped before the walk, so a size probe
    # walks the whole tree again — the doctor that never finished on 150 monorepo trees.
    ("#136 the tree size budget check", "campaign.measure_tree", "lib/showrunner/campaign.py",
     r"(    for root, _dirs, files in os\.walk\(path, onerror=failed\.append\):\n)",
     "        deadline = None\n"),
    # #138: THE PER-FILE CHECK REMOVED. One flat directory is one step of the walk, so it is
    # summed whole however long it takes.
    ("#138 the per-file size budget check", "campaign.measure_tree",
     "lib/showrunner/campaign.py",
     r"(        for name in files:\n)            if deadline is not None and _clock\(\) > "
     r"deadline:\n                return None, SIZE_OVER_BUDGET\n",
     "            pass\n"),
    # #136: THE FLUSH REMOVED. Doctor's stdout stays block-buffered into a pipe, so a doctor
    # killed partway shows nothing of the sections it finished.
    ("#136 doctor's line-buffered stdout", "cli.cmd_doctor", "lib/showrunner/cli.py",
     r"(    _reconfigure = getattr\(sys\.stdout, \"reconfigure\", None\)\n)",
     "    _reconfigure = None\n"),
    # #136: gc's shared size deadline dropped: every tree it would remove is walked in full.
    ("#136 gc's size deadline", "campaign.reclaimable", "lib/showrunner/campaign.py",
     r"(    for row in take:\n)",
     "        deadline = None\n"),
    # #136: doctor's classify deadline ignored: git is asked about every tree, however many.
    ("#136 doctor's idle-classify deadline", "idle.classify", "lib/showrunner/idle.py",
     r"(    idle, kept = \[\], \[\]\n)",
     "    deadline = None\n"),
    # Answering [] is the SAFE-looking direction: every call still proceeds, nothing errors, and
    # the tool returns to exactly the state that was reported — an agent reaching for what it
    # already knows and nothing naming the mechanism. A producer whose death restores the
    # previous, working-looking behaviour dies invisibly, which is the whole reason this one
    # needs a mutant rather than a test that merely reads its table.
    # Answering "" makes every rule fail to match, which looks exactly like a repo where nobody
    # reached for anything — the silent, healthy-looking state. This producer is also where the
    # FIELD SCOPING lives: matching a dumped payload instead would fire on the content of a
    # write, so its death is both "no advice" and "advice about the wrong thing".
    ("the text a reach rule matches against", "reach._searchable", "lib/showrunner/reach.py",
     r"(def _searchable\([^)]*\):\n)",
     "    return \"\"\ndef _neutered_searchable(tool, tool_input):\n"),
    # Answering "" means the hook prints nothing, which is INDISTINGUISHABLE from the silence it
    # is supposed to keep when it has nothing to say — the identity element sitting exactly on
    # top of the healthy case.
    ("the advice text a reach renders", "reach.render", "lib/showrunner/reach.py",
     r"(def render\([^)]*\):\n)",
     "    return \"\"\ndef _neutered_render(hits, sr=None):\n"),
    # Restoring the blind replace rewrites a path ENDING in showrunner as well as the verb: the
    # worktree-read advice's `git -C /…/dev/showrunner show` came out with the binary path spliced
    # into the middle of the checkout path. Every verb-only message still renders right, so only
    # a message carrying such a path can tell the two apart.
    ("render substitutes the verb, not the substring", "reach._render_verb",
     "lib/showrunner/reach.py",
     r"(def _render_verb\([^)]*\):\n)",
     "    return message.replace(\"showrunner \", \"%s \" % sr) if sr else message\n"
     "def _neutered_render_verb(message, sr):\n"),
    ("the mechanism for what a call reached for", "reach.advise", "lib/showrunner/reach.py",
     r"(def advise\([^)]*\):\n)",
     "    return []\ndef _neutered_advise(tool, tool_input, root=None):\n"),
    # Answering {} means "no leaves", which whoami prints as a campaign with nothing in it — the
    # confident zero this repo keeps finding. The compacted agent is told there is no work
    # rather than told the count could not be taken.
    ("what the campaign is doing", "roles.campaign_state", "lib/showrunner/roles.py",
     r"(def campaign_state\([^)]*\):\n)",
     "    return None\ndef _neutered_campaign_state(cfg):\n"),
    # Answering [] restores the exact reported failure: the inventory silently disappears and
    # whoami goes back to naming only the dispatch verbs, which is what left an agent with no
    # reason to believe the tool could do anything else.
    ("every verb the parser defines", "roles.verb_inventory", "lib/showrunner/roles.py",
     r"(def verb_inventory\([^)]*\):\n)",
     "    return []\ndef _neutered_verb_inventory():\n"),
    # #73, the arm that does not need a graph edge. Answering nothing restores the exact
    # reported behaviour: four Crawlers cut from whatever branch the checkout was on, with the
    # base named only in the brief\'s prose, which showrunner cannot read.
    ("refuse an implicit base off the default branch", "cli._implicit_base_check",
     "lib/showrunner/cli.py",
     r"(def _implicit_base_check\([^)]*\):\n)",
     "    return\ndef _neutered_implicit_base_check(cfg, leaf, report, rehearsing=False):\n"),
    # Answering None means "cannot tell", and the caller is required to treat that as a reason
    # NOT to refuse — so a neutered version disables the guard above while every message still
    # reads correctly. The safe-looking direction again: nothing breaks, nothing is checked.
    ("which branch an implicit base is defensible from", "worktree.default_branch",
     "lib/showrunner/worktree.py",
     r"(def default_branch\([^)]*\):\n)",
     "    return None\ndef _neutered_default_branch(cfg):\n"),
    # #73. Answering nothing restores #33 EXACTLY: the base is still computed, still printed,
    # still correct — and nothing refuses. That is the state four Crawlers were dispatched from,
    # so the mutant is not a hypothetical regression but the shipped behaviour this replaced.
    # A producer whose death returns the tool to its previous, working-looking state dies
    # invisibly, which is why a printed line needed a mutant to prove it had grown teeth.
    ("refuse a base missing a dependency", "cli._base_dependency_check", "lib/showrunner/cli.py",
     r"(def _base_dependency_check\(leaf, report, despite, rehearsing=False\):\n)",
     "    return\ndef _neutered_base_dependency_check(leaf, report, despite, rehearsing=False):\n"),
    # #71. Answering nothing is the SAFE-looking direction: every guard still fails open, still
    # prints its notice, still allows the call — the system returns exactly to the state the
    # issue described, where the only trace is a line beside a successful result that the
    # reporter said they skimmed themselves. Nothing in a run says the ledger stopped being
    # written, which is why the count needs a mutant rather than a test that merely reads it.
    # THE SHIM HALF IS MEASURED BY HAND, not here. This tool derives its targets from PYTHON
    # sources, so a bash producer is rejected as a stale declaration — correctly, and a target
    # that reports STALE on every run is a permanent false alarm, which is the exact failure
    # #71 is about. Measured manually instead, on 2026-08-28: neutering `_record_fail_open` in
    # .showrunner/hooks/dispatch-guard.sh fails "...and it left a durable record", and nothing
    # else. So the shim recorder IS covered; what is missing is the automation, not the check.
    # Answering None means "no .showrunner anywhere", which drops the record silently — and it
    # is the SAFE-looking direction, because the guard still fails open and still prints. This
    # producer exists only because the first version keyed the ledger off config, which is
    # unavailable in exactly the case that makes a guard fail open; a mutant is what proves the
    # replacement is load-bearing rather than decorative.
    ("where the fail-open ledger lives", "cli._fail_open_root", "lib/showrunner/cli.py",
     r"(def _fail_open_root\(\):\n)",
     "    return None\ndef _neutered_fail_open_root():\n"),
    ("the fail-open ledger", "cli._record_fail_open", "lib/showrunner/cli.py",
     r"(def _record_fail_open\(notice, guard=None, cause=None, detail=None\):\n)",
     "    return\ndef _neutered_record_fail_open(notice, guard=None, cause=None, detail=None):\n"),
    # Answering None everywhere restores the exact defect: doctor goes back to reporting only
    # PROVENANCE, which fires identically whether a copy is current or twenty commits behind. A
    # producer whose death returns the tool to its previous, working-looking state dies
    # invisibly, and this one cost a consumer an evening rediscovering a fix that already
    # existed.
    ("is this copy behind its source", "pin.staleness", "lib/showrunner/pin.py",
     r"(def staleness\(source_repo=None\):\n)",
     "    return None\ndef _neutered_staleness(source_repo=None):\n"),
    # "ok" everywhere restores #122: a detached checkout behind the release reads as current.
    ("a detached checkout against stable", "pin._detached_staleness", "lib/showrunner/pin.py",
     r"(def _detached_staleness\(repo\):\n)",
     "    return (\"ok\", \"detached checkout\")\ndef _neutered_detached_staleness(repo):\n"),
    # The old "ok" for a branch that tracks nothing: it sits behind the release, silently.
    ("a branch with no upstream against stable", "pin._untracked_staleness",
     "lib/showrunner/pin.py",
     r"(def _untracked_staleness\(repo, branch\):\n)",
     "    return (\"ok\", \"no upstream is tracked\")\n"
     "def _neutered_untracked_staleness(repo, branch):\n"),
    # #112. "stageable" everywhere restores the reported defect: a tree spawn did not make is
    # told to track or ignore hooks the repo already ignores, and the real cause goes unsaid.
    ("how the main checkout holds showrunner's shim", "worktree._own_hooks_state",
     "lib/showrunner/worktree.py",
     r"(def _own_hooks_state\(cfg, shim\):\n)",
     "    return \"stageable\"\ndef _neutered_own_hooks_state(cfg, shim):\n"),
    # False everywhere leaves every existing install announcing its seat twice per compaction.
    ("retiring the PostCompact seat announcement", "lease._retire_postcompact_whoami",
     "lib/showrunner/lease.py",
     r"(def _retire_postcompact_whoami\(path, json, atomic_write_json\):\n)",
     "    return False\ndef _neutered_retire_postcompact_whoami(path, json, atomic_write_json):\n"),
    # False everywhere compares a bare-sha pin with itself, which always reads "level".
    ("is the pin a bare commit", "pin._is_bare_sha", "lib/showrunner/pin.py",
     r"(def _is_bare_sha\(ref, sha\):\n)",
     "    return False\ndef _neutered_is_bare_sha(ref, sha):\n"),
    # Answering [] everywhere is the SAFE-looking direction — every prose option simply loses its
    # file twin and the CLI still works — which is exactly why it needs a mutant: the failure is
    # that a caller with backticked prose has nowhere safe to put it, and nothing about the run
    # says so. A producer whose death restores the previous, working-looking state dies invisibly.
    ("prose file twins", "cli._add_prose_twins", "lib/showrunner/cli.py",
     r"(def _add_prose_twins\(parser\):\n)",
     "    return []\ndef _neutered_add_prose_twins(parser):\n"),
    # #58. Answering [] everywhere is the SAFE direction — it restores the old behaviour of not
    # reading the command string at all — which is exactly why it needs a mutant: a producer
    # whose death returns the system to its previous, working state dies invisibly.
    ("paths a shell command names", "lease.command_paths", "lib/showrunner/lease.py",
     r"(def command_paths\(command\):\n)",
     "    return []\ndef _neutered_command_paths(command):\n"),
    # It gates an ACCEPT: None means "this path is fine", so a neutered version lets every
    # unexpanded variable through silently. `$HOME/x` survives an isabs() check because abspath
    # makes anything absolute, and for a lock root that is a different directory per caller — a
    # mutex that is quietly a no-op.
    ("a path that will not mean what it says", "config.path_problem", "lib/showrunner/config.py",
     r"(def path_problem\(label, raw\):\n)",
     "    return None\ndef _neutered_path_problem(label, raw):\n"),
    # An always-None removes doctor's only warning about the most invisible spawn failure there
    # is: a gitignored harness never crosses into a worktree, so the Crawler is denied its first
    # commit and nothing said so at spawn time.
    ("the untracked-harness warning", "worktree.harness_gap", "lib/showrunner/worktree.py",
     r"(def harness_gap\(cfg, worktree_path=None\):\n)",
     "    return None\ndef _neutered_harness_gap(cfg, worktree_path=None):\n"),
    # MEASURED ZERO — the only genuinely unprotected producer the OWED queue held. Its note said
    # an always-None "would silently drop the provenance command from integration", and nothing
    # noticed: `integration-commit` still exits 0, still reports every staged file accounted
    # for, and the block simply stops printing. Six assertions now; the mutant kills 4.
    ("the provenance declaration", "gates.attribution", "lib/showrunner/gates.py",
     r"(def attribution\(cfg, entries, harness_bin=None\):\n)",
     "    return None\ndef _neutered_attribution(cfg, entries, harness_bin=None):\n"),
    # Note claimed no coverage; measured 6. Stale, like locks.Lock.acquire's — registering it
    # was the whole debt, and only running the mutant distinguished it from the one that was
    # genuinely uncovered while both sat in the same list worded the same way.
    ("the baseline a comparison rests on", "gates.load_baseline", "lib/showrunner/gates.py",
     r"(def load_baseline\(cfg\):\n)",
     "    return None\ndef _neutered_load_baseline(cfg):\n"),
    # Note claimed no coverage; measured 26. Also stale.
    ("releasing a held lock", "locks.Lock.release", "lib/showrunner/locks.py",
     r"(    def release\(self, pid=None, force=False\):\n)",
     "        return False\n    def _neutered_release(self, pid=None, force=False):\n"),
    # Its note said an always-empty answer reports every abandoned worktree as clean — a real
    # loss-of-work path. Measured before acting: the note was ACCURATE, one assertion noticed.
    # Now five, on content and on CHANGE (it empties once work is committed), which is the
    # assertion a producer stuck replaying its last answer cannot pass.
    ("uncommitted work in a tree", "worktree.dirty", "lib/showrunner/worktree.py",
     r"(def dirty\(path, tracked_only=False\):\n)",
     "    return []\ndef _neutered_dirty(path, tracked_only=False):\n"),
    # NEUTERED TO TRUE, NOT FALSE, and the note is why: "always-False is loud (nothing
    # acquires), but always-True would hand two callers the same resource." A mutant must take
    # the SILENT direction or it measures how loudly the code fails rather than whether anything
    # was watching. Its note claimed no coverage; measured, 35 assertions notice. The note was
    # years behind its own subject and sat in the same list as one that was accurate.
    ("mutual exclusion itself", "locks.Lock.acquire", "lib/showrunner/locks.py",
     r"(    def acquire\(self, pid, who, session=None, wait=0, poll=1\.0, extra=None, quiet_stale=False\):\n)",
     "        return True\n    def _neutered_acquire(self, pid, who, session=None, wait=0, "
     "poll=1.0, extra=None, quiet_stale=False):\n"),
    # FIRST DEBT PAID FROM THE OWED QUEUE. Its exclusion read "SHOULD BE SWEPT, IS NOT YET --
    # doctor's harness lines would vanish and no assertion currently requires them", which is a
    # work item, not a decision. Three assertions now require those lines, so it can be swept
    # rather than excused.
    ("doctor's account of the harness", "harness.report", "lib/showrunner/harness.py",
     r"(def report\(cfg\):\n)",
     "    return []\ndef _neutered_report(cfg):\n"),
    # The placeholder-check detector (consumer report). Answering "nothing is unconfigured"
    # everywhere restores the exact bug: `baseline` accepts a command that cannot fail and
    # records it as clean, and every later no-new-failures verdict is measured against it. A
    # detector whose neutered form is SILENT needs a mutant, because silence is also its
    # ordinary output on a correctly configured repo.
    ("placeholder-check detector", "gates.unconfigured_checks", "lib/showrunner/gates.py",
     r"(def unconfigured_checks\(cfg\):\n)",
     "    return []\ndef _neutered_unconfigured_checks(cfg):\n"),
    # The corroborating signal for a blocked report (#54). Answering "no evidence" everywhere is
    # the SAFE direction -- it restores the old always-refuse gate -- which is exactly why it
    # needs a mutant: a producer that fails safe is one whose death is invisible, and the four
    # restraint assertions around it agree with a neutered version. Only the positive case can
    # notice, and this is what proves that is still true.
    ("work-since-block evidence", "campaign.work_since_block", "lib/showrunner/campaign.py",
     r"(def work_since_block\(cfg, crawler, branch, worktree, scratch=None, session=None, pid=None\):\n)",
     "    return False, \"\"\ndef _neutered_work_since_block(cfg, crawler, branch, worktree):\n"),
    # NOT STUBS — the scratch rule's attribution guard, each direction once. Never quiet: a
    # scratch log appended by a job started before the refusal releases the block again while
    # the session's own transcript sits still, which is the false release the guard exists for.
    ("work-since-block crediting a pre-block job's scratch writes", "campaign.work_since_block",
     "lib/showrunner/campaign.py",
     r"(                transcript_quiet = not acted\n)",
     "                transcript_quiet = False\n"),
    # Always quiet: an UNREADABLE transcript is treated as a quiet one, so a failed read makes
    # the gate stricter, and the report-writing Crawler on a host whose transcripts this cannot
    # find is reported inert mid-report.
    ("work-since-block reading an unreadable transcript as quiet", "campaign.work_since_block",
     "lib/showrunner/campaign.py",
     r"(    transcript_quiet = False\n)",
     "    transcript_quiet = True\n"),
    # Added when the release gate's accounting refused: five producers arrived from another
    # session unswept. These two are registered rather than excused, because both are POLICY.
    #
    # Whether this worktree is one `spawn` PLACED or one somebody added by hand. None everywhere
    # makes every tree look hand-added -- but this same function is what stops `git worktree add`
    # being a way to grant yourself a role, and a mutant proves the assertions tell those apart.
    # NULL IS THE HAPPY PATH FOR EVERY NON-CRAWLER, which is what makes this worth sweeping:
    # a version that always answers None is correct for the orchestrator, correct for a solo
    # session, and silently publishes nothing for the one caller that needs it. A boundary
    # guard reading `scratch: null` cannot tell "you are not a Crawler" from "this tool has
    # stopped telling you", and the second one sends it back to hardcoding the path that
    # campaign scoping already moved once.
    ("the scratch path a guard is told to allowlist", "roles.crawler_scratch",
     "lib/showrunner/roles.py",
     r"(def crawler_scratch\(cfg, session=None\):\n)",
     "    return None\ndef _neutered_crawler_scratch(cfg, session=None):\n"),
    ("crawler leaf resolution", "roles.crawler_leaf", "lib/showrunner/roles.py",
     r"(def crawler_leaf\(cfg\):\n)",
     "    return None\ndef _neutered_crawler_leaf(cfg):\n"),
    # The identity two worktrees of one repo must AGREE on. None everywhere means no two trees
    # ever share a git dir, so lease and lock identity silently stop matching -- every check still
    # runs, still returns, and never fires. Same shape as the jurisdiction mutant below.
    # THE ONE COMPARISON BOTH LIVENESS SITES SHARE. Neutered to always answer None it says
    # "cannot tell" everywhere, which is the SAFE direction — so the mutant proves the
    # assertions notice a comparison that stopped discriminating, not merely one that broke.
    ("boot identity, shared by graph and locks", "util.same_boot", "lib/showrunner/util.py",
     r"(def same_boot\(theirs, ours\):\n)",
     "    return None\ndef _neutered_same_boot(theirs, ours):\n"),
    # ARRIVED WITH THE PARALLEL #69 WORK and was unaccounted on the merged trunk. Swept rather
    # than excused: it derives a path against somebody else's directory layout, so a mutant is
    # what says whether the new stalled-Crawler assertions notice it going silent — which is
    # exactly the case its own docstring warns about, an absent file meaning "not where we
    # looked" rather than "no session".
    # ARRIVED WITH PARALLEL WORK ON THE TRUNK, and the accounting refused to let any of them
    # pass unaccounted — which is the gate doing its job on code I did not write. Each is
    # swept rather than excused, because each answers a question something acts on: where the
    # bare form's command begins, which config layer won a key, and what a session's transcript
    # path is. A neutered one that returns nothing must be noticed by something.
    # ARRIVED WITH THE COLLISION-BLIND-TO-LIVE-CLAIMS WORK. Swept rather than excused: it
    # decides whether starting a leaf would put it in files a LIVE Crawler already holds, and a
    # neutered one answers "no conflicts" — which reads as safe and is the direction that costs.
    ("the spawn-time live-collision check", "cli._live_collision_check",
     "lib/showrunner/cli.py",
     r"(def _live_collision_check\([^)]*\):\n)",
     "    return None\ndef _neutered_live_collision(*a, **k):\n"),
    ("prose-only evidence does not block when firm evidence exists", "collide.estimate",
     "lib/showrunner/collide.py",
     r"(    blocking = \(firm if firm else grepped_bare \| house\) - shared\n)",
     "    blocking = all_paths - shared\n"),
    # ARRIVED WITH BOILERPLATE PATHS (#119). Each neutered form answers in the direction a
    # reader cannot see: every shared house path blocks again, a `--path` glob names nothing and
    # the leaf goes blind, or a blind leaf is refused without saying why.
    ("a prose path most briefs share is loose", "collide.estimate",
     "lib/showrunner/collide.py",
     r"(    house = \(prose - named\) & \(boilerplate or set\(\)\)\n)",
     "    house = set()\n"),
    ("which prose paths are campaign boilerplate", "collide.boilerplate_paths",
     "lib/showrunner/collide.py",
     r"(def boilerplate_paths\(cfg, leaves, files=None\):\n)",
     "    return set()\ndef _neutered_boilerplate_paths(cfg, leaves, files=None):\n"),
    ("paths a leaf names, by the evidence that named them", "collide._path_kinds",
     "lib/showrunner/collide.py",
     r"(def _path_kinds\(leaf, root, files\):\n)",
     "    return set(), set(), [], []\ndef _neutered_path_kinds(leaf, root, files):\n"),
    ("a --path glob expands against the tracked files", "collide._path_kinds",
     "lib/showrunner/collide.py",
     r"(_GLOB_CHARS = re\.compile\(r\"\[\*\?\\\[\]\"\)\n)",
     "_GLOB_CHARS = re.compile(r\"(?!x)x\")\n"),
    ("why a blind leaf is blind", "collide.blind_reasons", "lib/showrunner/collide.py",
     r"(def blind_reasons\(est\):\n)",
     "    return []\ndef _neutered_blind_reasons(est):\n"),
    ("backticked vs bare symbols in a brief", "collide._symbol_kinds",
     "lib/showrunner/collide.py",
     r"(def _symbol_kinds\(leaf\):\n)",
     "    return set(), set()\ndef _neutered_symbol_kinds(leaf):\n"),
    ("collisions against a LIVE Crawler", "collide.live_conflicts", "lib/showrunner/collide.py",
     r"(def live_conflicts\(cfg, leaf, live, files=None, population=None\):\n)",
     "    return []\ndef _neutered_live_conflicts(cfg, leaf, live, files=None, population=None):\n"),
    ("a dotted key present in a config layer", "config._dotted", "lib/showrunner/config.py",
     r"(def _dotted\(data, key\):\n)",
     "    return False, None\ndef _neutered_dotted(data, key):\n"),
    ("a config file read, distinguishing absent from unparseable", "config.read_config_file",
     "lib/showrunner/config.py",
     r"(def read_config_file\(path\):\n)",
     "    return None\ndef _neutered_read_config(path):\n"),
    ("the user-level config layer", "config.user_layer", "lib/showrunner/config.py",
     r"(def user_layer\(path=None\):\n)",
     "    return {}\ndef _neutered_user_layer(path=None):\n"),
    # THE POOL IS THE MUTEX NOW, for every resource taken through `lock run`. Neutered in the
    # SILENT direction, as `Lock.acquire` is: handing back slot 1 without taking it gives two
    # callers the same resource and reports success to both.
    ("taking a slot of a pool", "locks.Pool.acquire", "lib/showrunner/locks.py",
     r"(    def acquire\(self, pid, who, session=None, wait=0, poll=1\.0, extra=None, announce=None\):\n)",
     "        return self.slots[0]\n    def _neutered_pool_acquire(self, pid, who, session=None, "
     "wait=0, poll=1.0, extra=None, announce=None):\n"),
    # A LOCK THIS PROCESS CANNOT WRITE. Each is the silent direction: the failure swallowed and
    # reported as busy, as reclaimed, as released, or not reported at all — which is what the
    # loop that spun on an undeletable stale lock did. The time-limited tests catch a mutant
    # that hangs, rather than hanging the sweep.
    ("an uncreatable lock folder is refused, not busy", "locks.Lock._create",
     "lib/showrunner/locks.py",
     r"(        except OSError as exc:\n            )(?=raise self\._unwritable\(\"cannot create %s\")",
     "return False\n            "),
    ("an uncreatable lock root is refused", "locks.Lock._create", "lib/showrunner/locks.py",
     r"(        except OSError as exc:\n            )(?=raise self\._unwritable\(\"cannot create its lock root)",
     "return False\n            "),
    ("a half-made lock folder is removed again", "locks.Lock._create",
     "lib/showrunner/locks.py",
     r"(                )(?=shutil\.rmtree\(self\.dir\)\n)",
     "0 and "),
    ("a reclaimer that cannot get the gate has lost", "locks.Lock._reclaim",
     "lib/showrunner/locks.py",
     r"(                    if )(?=exc\.errno in \(errno\.EWOULDBLOCK, errno\.EAGAIN\):)",
     "False and "),
    ("a reclaim re-reads the holder inside the gate", "locks.Lock._reclaim",
     "lib/showrunner/locks.py",
     r"(            state, now_h = self\.state\(\)\n)(?=            if state != STALE)",
     "            state, now_h = STALE, h\n"),
    ("an unmovable stale lock is refused, not a lost race", "locks.Lock._reclaim",
     "lib/showrunner/locks.py",
     r"(            except OSError as exc:\n                )(?=raise self\._unremovable\(h, exc\))",
     "return False\n                "),
    ("an unopenable reclaim gate is refused", "locks.Lock._reclaim", "lib/showrunner/locks.py",
     r"(        except OSError as exc:\n            )(?=raise self\._unremovable\(h, exc\)\n        try:)",
     "return False\n            "),
    # THE RECLAIM GATE UNDER locks/. Each mutant brings back one way the gate showed up in a
    # consumer's tree or let two versions both reclaim.
    ("a reclaim gate lives under the ignored locks/ folder", "locks.Lock.__init__",
     "lib/showrunner/locks.py",
     r"(        self\.gate = )(?=os\.path\.join\(root, GATE_DIR, )",
     "os.path.join(root, \".%s.reclaim\" % name) or "),
    ("an older version holding its gate is a lost race", "locks.Lock._hold_legacy_gate",
     "lib/showrunner/locks.py",
     r"(                    os\.close\(fd\)\n                    return )(?=False, None)",
     "True, None\n                    return "),
    ("the ignore file covers the gates older versions left", "config.state_ignore_text",
     "lib/showrunner/config.py",
     r"(def state_ignore_text\(\):\n)",
     "    return _neutered_state_ignore_text().replace(\"\\n*.reclaim\\n\", \"\\n\")\n"
     "def _neutered_state_ignore_text():\n"),
    ("only a vanished lock folder is already gone", "locks.Lock._remove",
     "lib/showrunner/locks.py",
     r"(            os\.rename\(self\.dir, tomb\)\n        except )(?=FileNotFoundError:)",
     "OSError if 1 else "),
    ("an undeletable leftover is named", "locks.Lock._remove", "lib/showrunner/locks.py",
     r"(        except OSError as exc:\n            )(?=eprint\(\"note: %s lock %r, but its old folder)",
     "return True\n            "),
    ("one pass without a pause, and only one", "locks.Lock.acquire", "lib/showrunner/locks.py",
     r"(                    if )(?=free_pass:\n)",
     "True or "),
    ("a pool with no writable slot refuses", "locks.Pool.acquire", "lib/showrunner/locks.py",
     r"(            if )(?=refused:\n                raise refused)",
     "False and "),
    ("a pool skips an unwritable slot", "locks.Pool.acquire", "lib/showrunner/locks.py",
     r"(                    refused = refused or exc\n                    )(?=continue)",
     "raise\n                    "),
    ("a release that did not remove the folder refuses", "locks.Lock.release",
     "lib/showrunner/locks.py",
     r"(        except OSError as exc:\n            )(?=raise Unwritable\(\"cannot release lock)",
     "return True\n            "),
    ("`lock run` says a release that failed", "cli.cmd_lock_run", "lib/showrunner/cli.py",
     r"(        except locks\.Unwritable as exc:\n            )(?=eprint\(\"showrunner: %s\" % exc\))",
     "pass  # "),
    ("reap reports a lock it could not release", "campaign.reap", "lib/showrunner/campaign.py",
     r"(                    actions\[-1\]\[\"action\"\] = )(?=\"NOT released)",
     "\"release\" or "),
    ("resume reports a lock it could not release", "cli._resume_report", "lib/showrunner/cli.py",
     r"(        except locks\.Unwritable as exc:\n            )(?=print\(\"  lock     NOT released)",
     "pass  # "),
    # A STALE READING ACTED ON LATER: reap and resume remove a lock only while it is still the
    # dead holder they read. Each mutant puts the forced release back in front of that check.
    ("reap removes a lock only while it is still the dead holder it read", "campaign.reap",
     "lib/showrunner/campaign.py",
     r"(                try:\n                    )(?=verdict, taker = lock\.remove_if_stale\(holder\))",
     "lock.release(force=True)\n                    "),
    ("resume removes a lock only while it is still the dead holder it read",
     "cli._resume_report", "lib/showrunner/cli.py",
     r"(        try:\n            )(?=verdict, taker = lock\.remove_if_stale\(h\))",
     "lock.release(force=True)\n            "),
    ("a lock already gone is not reported removed", "locks.Lock.remove_if_stale",
     "lib/showrunner/locks.py",
     r"(        if state == FREE:\n            return )(?=\"gone\", None)",
     "\"removed\", None\n            return "),
    ("a lost race names who took the lock", "locks.Lock.left_alone", "lib/showrunner/locks.py",
     r"(        if verdict == \"retaken\":\n            return )(?=\(\"left alone — taken by)",
     "\"NOT released\" or "),
    ("worktree remove warns of a lease it could not release", "worktree.remove",
     "lib/showrunner/worktree.py",
     r"(        if )(?=not freed and why != \"not held\":)",
     "False and "),
    ("a lease release that failed is not released", "lease.Lease.release",
     "lib/showrunner/lease.py",
     r"(        except locks\.Unwritable as exc:\n            return )(?=False, str\(exc\))",
     "True, \"released\"\n            return "),
    ("an unwritable lease at entry is its own verdict", "lease.enter", "lib/showrunner/lease.py",
     r"(        return )(?=\"unwritable\", \{\"tree\": tree)",
     "\"not-a-worktree\", {}\n        return "),
    ("`worktree enter` says an unwritable lease", "cli.cmd_worktree_enter",
     "lib/showrunner/cli.py",
     r"(    elif verdict == \"unwritable\":\n        )(?=print\()",
     "return 0\n        "),
    ("fork reports a lease it could not write", "lease.fork", "lib/showrunner/lease.py",
     r"(        got, holder = False, )(?=\{\"why\": str\(exc\)\})",
     "{} if True else "),
    ("a reload re-seat says a seat it could not re-take", "roles.reseat_after_reload",
     "lib/showrunner/roles.py",
     r"(            except locks\.Unwritable as exc:\n                return )(?=\(\"seat %s could not be re-taken)",
     "\"\"\n                return "),
    # CAPACITY FROM A FILE (#127), read ONCE instead of per attempt: the first read stands for
    # the pool's life, so a queued `lock run --wait` never sees a policy raise the count and
    # waits out its deadline behind a slot that is free.
    ("the count read per attempt", "locks.Pool.refresh", "lib/showrunner/locks.py",
     r"(    def refresh\(self\):\n)",
     "        if not hasattr(self, '_read_once'):\n"
     "            self._read_once = self._neutered_refresh()\n"
     "        return self._read_once\n"
     "    def _neutered_refresh(self):\n"),
    # THE FALLBACK SKIPPED: a missing file or garbage becomes 1, and 0 or a negative is taken as
    # written — a policy that is down narrows every pool to one, or empties it, instead of
    # leaving the capacity it would have without the file.
    ("a capacity_from file's count or its fallback", "locks.read_capacity",
     "lib/showrunner/locks.py",
     r"(def read_capacity\(path, fallback\):\n)",
     "    try:\n"
     "        n = int(open(path).read().strip())\n"
     "    except (OSError, ValueError):\n"
     "        n = 1\n"
     "    return n, 'from %s' % path\n"
     "def _neutered_read_capacity(path, fallback):\n"),
    # A SLOT AT OR ABOVE THE CURRENT COUNT: every free index up to count+1, with no check of
    # what is already held — a lowered count admits one more than it says.
    ("the slots a new take may use", "locks.Pool._open_slots", "lib/showrunner/locks.py",
     r"(    def _open_slots\(self, rows\):\n)",
     "        return [l for l in (Lock(self.root, slot_name(self.name, i))\n"
     "                            for i in range(self.capacity + 1)) if l.state()[0] in (FREE, STALE)]\n"
     "    def _open_slots_neutered(self, rows):\n"),
    # [] forgets the slots held above a lowered count: they vanish from `lock status`, stop
    # counting against the count, and a new take lands beside them.
    ("slots held above the current count", "locks.Pool._beyond", "lib/showrunner/locks.py",
     r"(    def _beyond\(self\):\n)",
     "        return []\n    def _neutered_beyond(self):\n"),
    # NOT None. None is "no such resource", and `pool()` dies on it: every lock in every group
    # refuses, which is loud and crashes groups instead of measuring them. The SILENT direction
    # is the one that matters — the plain single repo lock it replaced, ignoring the built-in
    # and the config — so `suite` stops being machine-wide and capacity stops counting.
    ("a resource's capacity and scope", "locks.LockSet.spec", "lib/showrunner/locks.py",
     r"(    def spec\(self, name\):\n)",
     "        return {'name': name, 'scope': REPO, 'capacity': 1}\n"
     "    def _neutered_spec(self, name):\n"),
    # None is "this capacity and scope are fine": a capacity of 0 is accepted and a typo'd scope
    # silently means repo, which is a machine-wide mutex quietly scoped to one repo.
    ("an unusable capacity or scope", "locks.spec_problem", "lib/showrunner/locks.py",
     r"(def spec_problem\(spec\):\n)",
     "    return None\ndef _neutered_spec_problem(spec):\n"),
    # Configured names only: `lock status` stops listing the built-in, so a repo that never
    # configured it cannot see who holds the machine's suite slots.
    ("configured AND built-in resources", "locks.LockSet.all_names", "lib/showrunner/locks.py",
     r"(    def all_names\(self\):\n)",
     "        return self.names()\n    def _neutered_all_names(self):\n"),
    # [] is "reap found no stale locks", which is what a machine holding none says too.
    ("every lock reap looks at", "locks.LockSet.every_lock", "lib/showrunner/locks.py",
     r"(    def every_lock\(self\):\n)",
     "        return []\n    def _neutered_every_lock(self):\n"),
    # 1 everywhere is the old single-holder world: still correct, just slower — the direction
    # nobody notices.
    ("suite capacity from the CPU count", "locks.default_capacity", "lib/showrunner/locks.py",
     r"(def default_capacity\(name\):\n)",
     "    return 1\ndef _neutered_default_capacity(name):\n"),
    # A refusal that returns instead of exiting falls through to polling, and an UNREADABLE lock
    # then reads exactly like a busy one.
    ("the UNREADABLE refusal", "locks.Lock.refuse_unreadable", "lib/showrunner/locks.py",
     r"(    def refuse_unreadable\(self, h\):\n)",
     "        return None\n    def _neutered_refuse_unreadable(self, h):\n"),
    # {} drops every holder from the `lock.refused` event, so a queue view draws nobody waited on.
    ("who a lock.refused event names", "cli._refused_fields", "lib/showrunner/cli.py",
     r"(def _refused_fields\(pool\):\n)",
     "    return {}\ndef _neutered_refused_fields(pool):\n"),
    # [] makes every BLOCKED line say "held by pid None", which is a refusal naming nobody.
    ("every holder a BLOCKED line names", "locks.Pool.holders", "lib/showrunner/locks.py",
     r"(    def holders\(self\):\n)",
     "        return []\n    def _neutered_holders(self):\n"),
    # One holder and no capacity is the observed defect: a full capacity-2 pool read as
    # "one consumer at a time".
    ("what a BLOCKED line says", "locks.Pool.blocked", "lib/showrunner/locks.py",
     r"(    def blocked\(self, holders=None\):\n)",
     "        return '%r held by pid ?' % self.name\n    def _neutered_blocked(self, holders=None):\n"),
    # False makes `--wait 5 cmd` read "5" as the command, in the bare form only.
    ("is this word --wait's seconds", "cli._is_number", "lib/showrunner/cli.py",
     r"(def _is_number\(tok\):\n)",
     "    return False\ndef _neutered_is_number(tok):\n"),
    ("where the bare form's command begins", "cli._bare_command_start",
     "lib/showrunner/cli.py",
     r"(def _bare_command_start\(node, argv, i\):\n)",
     "    return None\ndef _neutered_bare_start(node, argv, i):\n"),
    ("which config layer shadowed which", "cli._config_layer_shadows",
     "lib/showrunner/cli.py",
     r"(def _config_layer_shadows\(cfg\):\n)",
     "    return []\ndef _neutered_layer_shadows(cfg):\n"),
    ("the config files, layer by layer", "cli._config_layers", "lib/showrunner/cli.py",
     r"(def _config_layers\(cfg\):\n)",
     "    return []\ndef _neutered_config_layers(cfg):\n"),
    ("which layer a config value came from", "cli._config_source", "lib/showrunner/cli.py",
     r"(def _config_source\(cfg, key, layers=None\):\n)",
     "    return (\"default\", None)\ndef _neutered_config_source(cfg, key, layers=None):\n"),
    ("the GitHub waker's effective watch", "waker.watch", "lib/showrunner/waker.py",
     r"(def watch\(cfg, source\):\n)",
     "    return {}\ndef _neutered_watch(cfg, source):\n"),
    ("the effective watch in words", "waker.watch_lines", "lib/showrunner/waker.py",
     r"(def watch_lines\(wt, shown_path=lambda p: p\):\n)",
     "    return []\ndef _neutered_watch_lines(wt, shown_path=lambda p: p):\n"),
    ("the heartbeat path shims and readers share", "lostring.heartbeat_path",
     "lib/showrunner/lostring.py", r"(def heartbeat_path\(cfg\):\n)",
     "    return os.path.join(cfg.state_dir, \"hook-heartbeat.jsonl\")\n"
     "def _neutered_heartbeat_path(cfg):\n"),
    # Every stamp counting is the reported fault: a session-start stamp sets the newest and
    # every Stop hook reads as BEHIND it until a turn ends.
    ("the stamps doctor compares Stop hooks against", "cli._stop_hook_stamps",
     "lib/showrunner/cli.py", r"(def _stop_hook_stamps\(stamps, expected\):\n)",
     "    return {n: t for n, t in stamps.items() if t}\n"
     "def _neutered_stop_hook_stamps(stamps, expected):\n"),
    # Always "in step with the others" claims a relation nobody measured when only one ran.
    ("the ok line for a Stop hook that stamped", "cli._stop_hook_ok_line",
     "lib/showrunner/cli.py", r"(def _stop_hook_ok_line\(name, ago, siblings\):\n)",
     "    return ('Stop hook `%s` stamped an invocation %s ago, in step with the others'\n"
     "            % (name, ago))\n"
     "def _neutered_stop_hook_ok_line(name, ago, siblings):\n"),
    ("every leaf key in a config layer", "cli._flatten_leaves", "lib/showrunner/cli.py",
     r"(def _flatten_leaves\(data, prefix=\"\"\):\n)",
     "    return {}\ndef _neutered_flatten(data, prefix=\"\"):\n"),
    ("the subcommand that takes a trailing command", "cli._trailing_command_node",
     "lib/showrunner/cli.py",
     r"(def _trailing_command_node\(parser, argv\):\n)",
     "    return None, None\ndef _neutered_trailing(parser, argv):\n"),
    ("the transcript path derived from another tool's layout", "util.transcript_path",
     "lib/showrunner/util.py",
     r"(def transcript_path\(tree, session\):\n)",
     "    return None\ndef _neutered_transcript_path(tree, session):\n"),
    ("shared git dir identity", "util.git_common_dir", "lib/showrunner/util.py",
     r"(def git_common_dir\(path\):\n)",
     "    return None\ndef _neutered_git_common_dir(path):\n"),
    # The lease's JURISDICTION. Answering None everywhere means no path is ever inside a
    # managed worktree, so every lease check silently becomes a no-op — the guard is still
    # called, still returns, and never fires. That is the exact shape this file exists to
    # catch, and it is indistinguishable from "no hijack happened" without a mutant.
    ("worktree-lease jurisdiction", "lease.tree_for", "lib/showrunner/lease.py",
     r"(def tree_for\(cfg, path=None\):\n)",
     "    return None\ndef _neutered_tree_for(cfg, path=None):\n"),
    # Reporting, but the reporting IS the product for a read-only verb: an empty list reads
    # as "no tree is held" to a human deciding whether to take one.
    ("worktree-lease status", "lease.status", "lib/showrunner/lease.py",
     r"(def status\(cfg, tree=None\):\n)",
     "    return []\ndef _neutered_status(cfg, tree=None):\n"),
    # The hijack DETECTOR. 'not-a-worktree' is its silent, reassuring answer — every session
    # reads as being nowhere in particular, no lease is ever taken, no hijack is ever seen, and
    # the journal WL-05's gate is owed stays empty. A detector that never fires and a world
    # with nothing to detect are the same observation from outside.
    # Answering None always means fork can never find a recorded base — which lands in the
    # REFUSAL, not in a wrong tree, so this one degrades safely. Swept anyway rather than
    # excused, because "it fails safe" is a claim about today's caller: the moment anything
    # falls back to HEAD instead of refusing, a silent None becomes a fork off the wrong
    # commit, and nothing would be watching.
    ("fork's recorded base", "lease.base_sha_of", "lib/showrunner/lease.py",
     r"(def base_sha_of\(cfg, tree\):\n)",
     "    return None\ndef _neutered_base_sha_of(cfg, tree):\n"),
    ("worktree enter (hijack detection)", "lease.enter", "lib/showrunner/lease.py",
     r"(def enter\(cfg, session, path=None, who=None\):\n)",
     "    return 'not-a-worktree', {}\n"
     "def _neutered_enter(cfg, session, path=None, who=None):\n"),
    # THE TEETH. An always-allow guard is the exact failure this file exists for: every
    # assertion about a lease being HELD still passes, `enter` still detects and prints, the
    # journal still fills with hijack events — and nothing is ever refused. "Allowed" and
    # "never looked" are the same observation from outside, which is why the plan named this
    # mutant specifically before the guard was written.
    ("worktree guard (the teeth)", "lease.guard", "lib/showrunner/lease.py",
     r"(def guard\(cfg, session, tool=None, tool_input=None, cwd=None, sr=None\):\n)",
     "    return True, '', {}\n"
     "def _neutered_guard(cfg, session, tool=None, tool_input=None, cwd=None, sr=None):\n"),
    # The foreign-tree NOTE back on plain stdout: the guard still allows and still prints it,
    # and on a PreToolUse allow that line reaches the transcript and never the agent.
    ("guard NOTE as additionalContext", "lease.guard", "lib/showrunner/lease.py",
     r'(                 notice="\\n"\.join\(n for n in \(detail\.get\("notice"\), note\) if n\)\)\n)',
     '        d.pop("notice", None)\n'),
    # The carve-out, in the direction that switches the guard OFF rather than the one that
    # blocks a remedy. Always-True means every Bash command reads as showrunner's own verb.
    ("guard carve-out", "lease.own_command", "lib/showrunner/lease.py",
     r"(def own_command\(command\):\n)",
     "    return True\ndef _neutered_own_command(command):\n"),
    # Is the guard WIRED? An always-empty answer removes every one of doctor's three checks
    # AND the line `worktree enter` prints when the guard is inert — so a repo with no
    # registration at all would report clean, which is precisely the state this leaf found the
    # repo in and the state nothing could see.
    ("guard wiring checks", "lease.guard_health", "lib/showrunner/lease.py",
     r"(def guard_health\(cfg\):\n)",
     "    return []\ndef _neutered_guard_health(cfg):\n"),
    # An always-no-op registration is the SILENT half of shipping one: `init` prints nothing,
    # exits 0, and the guard it just placed is never wired to anything. That is the state this
    # leaf found `lock guard` in after the repo's entire life, reproduced by a stub.
    # ANCHORED ON THE NAME, NOT THE FULL SIGNATURE. This matched `def register_guard(cfg):`
    # exactly, so adding a `local=False` parameter made it match nothing — and the sweep
    # correctly reported UNSCOREABLE rather than pretending a measurement had happened.
    ("guard registration", "lease.register_guard", "lib/showrunner/lease.py",
     r"(def register_guard\([^)]*\):\n)",
     "    return False, ''\ndef _neutered_register_guard(*a, **k):\n"),
    # Every lock directory that EXISTS, which is not the same set as the configured resources —
    # a worktree lease is named `worktree:<tree>` and never appears in config. An always-empty
    # answer makes `reap` blind to abandoned leases again (the state it exists to surface) and
    # makes `lock release <lease>` refuse the one name a human needs to clear.
    # NOT auto-derived either — it always returns a dict, so it can never answer "nothing" in
    # the shape the derivation looks for. Swept anyway, for the same reason `looks_pinned` is:
    # its WRONG answer is the reassuring one. An always-empty `missing` restores exactly the
    # silence #33 was filed about, where a chained leaf starts without its dependency and ships
    # half the item with every gate green.
    ("the base a spawn will actually use", "worktree.base_report", "lib/showrunner/worktree.py",
     # WIDENED TO THE PARAMETER LIST, not pinned to a signature. This anchor went stale the
     # moment `explicit=` was added, and a stale anchor is a target that silently measures
     # nothing — the suite's own floor caught it, which is why that floor exists.
     r'(def base_report\([^)]*\):\n)',
     "    return {'base': base, 'sha': None, 'branch': base, 'explicit': False,\n"
     "            'missing': [], 'present': [], 'unknown': []}\n"
     "def _neutered_base_report(cfg, graph, leaf, base='HEAD'):\n"),
    # An always-empty answer is the SILENT half of not provisioning: the spawn succeeds, the
    # record says nothing, and the guard is absent in the one place it runs — which is the exact
    # state #31 was filed about, restored without a word.
    ("showrunner's own hooks, crossing", "lease.provision_hooks", "lib/showrunner/lease.py",
     r"(def provision_hooks\(cfg, worktree_path\):\n)",
     "    return []\ndef _neutered_provision_hooks(cfg, worktree_path):\n"),
    # The reader that turns an accumulating log into a signal. An always-(None, None) answer is
    # the SILENT half of not having it: doctor prints "nothing recorded yet", which is exactly
    # what a repo with no routing gap looks like, and the missing lane rules stay invisible.
    ("routing gaps, read back", "lanes.unmatched", "lib/showrunner/lanes.py",
     r"(def unmatched\(cfg, tail=200\):\n)",
     "    return None, None\ndef _neutered_unmatched(cfg, tail=200):\n"),
    # THE ENFORCED BLOCK (#36/#40). An empty answer means a session is greeted, told its seat,
    # and told NOTHING about what it may not do — while the guards go on refusing. Announcement
    # and enforcement disagreeing is the failure generating one from the other exists to prevent,
    # and an empty generation is the quietest form of that disagreement.
    ("what the seat may not do", "roles.enforced_lines", "lib/showrunner/roles.py",
     r"(def enforced_lines\(role_def, write_guard=False\):\n)",
     "    return []\ndef _neutered_enforced_lines(role_def, write_guard=False):\n"),
    ("the write guard's decision for one tool call", "writeguard.verdict",
     "lib/showrunner/writeguard.py",
     r"(def verdict\(cfg, session, tool, tool_input, cwd=None\):\n)",
     "    return True, \"\"\ndef _neutered_verdict(cfg, session, tool, tool_input, cwd=None):\n"),
    ("the paths a Bash command would write", "writeguard.targets_of",
     "lib/showrunner/writeguard.py",
     r"(def targets_of\(command, depth=0\):\n)",
     "    return [], False\ndef _neutered_targets_of(command, depth=0):\n"),
    ("whether a role's writes permit a path", "writeguard.permits",
     "lib/showrunner/writeguard.py",
     r"(def permits\(writes, rel\):\n)",
     "    return True, None\ndef _neutered_permits(writes, rel):\n"),
    ("literal paths in inline code that writes", "writeguard._inline_paths",
     "lib/showrunner/writeguard.py",
     r"(def _inline_paths\(code\):\n)",
     "    return []\ndef _neutered_inline_paths(code):\n"),
    ("which argv writes which operands", "writeguard._argv_targets",
     "lib/showrunner/writeguard.py",
     r"(def _argv_targets\(argv, bodies, depth\):\n)",
     "    return []\ndef _neutered_argv_targets(argv, bodies, depth):\n"),
    ("shell tokens, quotes resolved", "writeguard._tokens", "lib/showrunner/writeguard.py",
     r"(def _tokens\(text\):\n)",
     "    return []\ndef _neutered_tokens(text):\n"),
    ("whether the write guard is registered to enforce", "lease.write_guard_enforces",
     "lib/showrunner/lease.py",
     r"(def write_guard_enforces\(cfg\):\n)",
     "    return False\ndef _neutered_write_guard_enforces(cfg):\n"),
    # THE CHEAP DISPATCH PATH. An always-allow guard is the state this issue reports: 42 raw
    # `claude -p` calls in one run, every showrunner guarantee absent for all 42, and nothing
    # said a word. "Allowed" and "never looked" are the same observation from outside.
    ("the dispatch guard", "dispatch.dispatch_guard", "lib/showrunner/dispatch.py",
     r"(def dispatch_guard\(cfg, session=None, tool=None, tool_input=None\):\n)",
     "    return True, '', {}\n"
     "def _neutered_dispatch_guard(cfg, session=None, tool=None, tool_input=None):\n"),
    # A MENTION IS NOT A DISPATCH. Always-True is the reported defect — unittest's `-p` beside a
    # heredoc that says "claude" refused as a raw dispatch; always-False is the silent half, every
    # real `claude -p` allowed with the guard still registered.
    ("claude as the command word, not a mention", "dispatch._is_headless_claude",
     "lib/showrunner/dispatch.py",
     r"(def _is_headless_claude\(command, depth=0\):\n)",
     "    return True\ndef _neutered_is_headless_claude(command, depth=0):\n"),
    ("claude as the command word, not a mention (silent half)", "dispatch._is_headless_claude",
     "lib/showrunner/dispatch.py",
     r"(def _is_headless_claude\(command, depth=0\):\n)",
     "    return False\ndef _neutered_is_headless_claude(command, depth=0):\n"),
    ("wrappers stripped to the real command word", "dispatch._command_word",
     "lib/showrunner/dispatch.py",
     r"(def _command_word\(argv\):\n)",
     "    return list(argv)\ndef _neutered_command_word(argv):\n"),
    ("substitutions a shell executes", "dispatch._substitutions", "lib/showrunner/dispatch.py",
     r"(def _substitutions\(text\):\n)",
     "    return []\ndef _neutered_substitutions(text):\n"),
    # THE VALIDITY PRECONDITION (#41). An always-empty answer is the exact silence it exists to
    # break: a run that could not reach the world reports its failure count as though the count
    # meant something, and a confident verdict lands about code that was never exercised.
    ("could this run measure anything", "gates._void_hits", "lib/showrunner/gates.py",
     r"(def _void_hits\(cfg, blob\):\n)",
     "    return []\ndef _neutered_void_hits(cfg, blob):\n"),
    # An always-None answer is the silent half of not having it: doctor says nothing, and every
    # Crawler keeps being provisioned from whatever is uncommitted in somebody's clone.
    ("where the harness came from", "harness.installer_provenance", "lib/showrunner/harness.py",
     r"(def installer_provenance\(cfg, sp=None\):\n)",
     "    return None\ndef _neutered_installer_provenance(cfg, sp=None):\n"),
    # THE ROLE VALIDATOR. An always-empty answer is the silent half of having no policy: doctor
    # prints nothing, every config reads as valid, and an org whose escalation cycles or whose
    # fallback may dispatch passes review. A validator that never objects and a configuration
    # with nothing wrong are the same output.
    ("role shape validation", "roles.validate", "lib/showrunner/roles.py",
     r"(def validate\(roles\):\n)",
     "    return []\ndef _neutered_validate(roles):\n"),
    # An empty roster reads as "no seat is held", which is exactly what a session checks before
    # claiming one — so it is the answer that lets two sessions hold the same role.
    # EVERY ONE OF THESE NEUTERS THE GATE INTO SILENCE, which is the only failure mode it has.
    # It never refuses and never blocks, so a broken version does not break anything — it just
    # stops telling agents the one thing they demonstrably do not know, and looks exactly like a
    # world where every session is properly armed. There is no louder symptom to fall back on.
    ("whether this session was already told", "wake.already_told", "lib/showrunner/wake.py",
     r"(def already_told\(root, session\):\n)",
     "    return True\ndef _neutered_already_told(root, session):\n"),
    # "absent" is the correct answer for every repo without game_loop, so this mutant is RIGHT
    # everywhere except the repos that need the gate — the same shape that made crawler_scratch
    # and ignored_project_grants score THIN.
    ("finding the game_loop that owns the doorbell", "wake.game_loop_bin",
     "lib/showrunner/wake.py",
     r"(def game_loop_bin\(root\):\n)",
     "    return None\ndef _neutered_game_loop_bin(root):\n"),
    ("what the gate actually says", "wake.notice_lines", "lib/showrunner/wake.py",
     r"(def notice_lines\(state, detail, why\):\n)",
     "    return []\ndef _neutered_notice_lines(state, detail, why):\n"),
    # BOTH NEUTER TOWARD THE SAME PLACE — "cannot tell" — which lingering() treats as stop.
    # So the dangerous mutant here is not a crash; it is reap silently never acting again.
    ("when the process at a pid started", "util.process_started", "lib/showrunner/util.py",
     r"(def process_started\(pid\):\n)",
     "    return None\ndef _neutered_process_started(pid):\n"),
    ("whether a live pid is still the process a record started", "util.pid_is_ours",
     "lib/showrunner/util.py",
     r"(def pid_is_ours\(entry\):\n)",
     "    return True\ndef _neutered_pid_is_ours(entry):\n"),
    # `a == b` IS the pre-fix rule, so this mutant restores the reported defect exactly.
    ("whether two session ids name one session", "util.same_session", "lib/showrunner/util.py",
     r"(def same_session\(a, b\):\n)",
     "    return a == b\ndef _neutered_same_session(a, b):\n"),
    # #90. The two that matter most fail SILENT: an empty gap list hands over a tree whose hooks
    # are gone, and an empty hook set builds a cone without them — an unguarded Crawler either way.
    ("what a sparse tree lacks that its hooks need", "worktree.cone_gaps", "lib/showrunner/worktree.py",
     r"(def cone_gaps\(cfg, tree, base=\"HEAD\"\):\n)",
     "    return []\ndef _neutered_cone_gaps(cfg, tree, base=\"HEAD\"):\n"),
    ("the directories registered hooks exec from", "worktree.hook_dirs", "lib/showrunner/worktree.py",
     r"(def hook_dirs\(cfg, base=\"HEAD\"\):\n)",
     "    return set()\ndef _neutered_hook_dirs(cfg, base=\"HEAD\"):\n"),
    ("registered hooks with no directory in the finished tree", "worktree.hook_gaps",
     "lib/showrunner/worktree.py",
     r"(def hook_gaps\(cfg, tree\):\n)",
     "    return []\ndef _neutered_hook_gaps(cfg, tree):\n"),
    ("whether a leaf is never integrated", "collide.never_integrated",
     "lib/showrunner/collide.py",
     r"(def never_integrated\(leaf\):\n)",
     "    return False\ndef _neutered_never_integrated(leaf):\n"),
    ("integrate refusing a never-integrated leaf", "campaign._integrate_locked",
     "lib/showrunner/campaign.py",
     r"(        from \.collide import never_integrated\n)",
     "        never_integrated = lambda _leaf: False\n"),
    ("doctor naming existing trees with a hook gate off", "cli.cmd_doctor",
     "lib/showrunner/cli.py",
     r"(        _g = worktree.hook_gaps\(cfg, _t\[\"path\"\]\)\n)",
     "        _g = []\n"),
    ("every worktree git has registered", "idle.registered", "lib/showrunner/idle.py",
     r"(def registered\(cfg\):\n)",
     "    return []\ndef _neutered_registered(cfg):\n"),
    ("which trees are idle, and why the rest are kept", "idle.classify",
     "lib/showrunner/idle.py",
     # Anchored on the name and the leading parameters, not the whole signature: #136 added
     # `deadline=` and the full-signature anchor silently stopped matching.
     r"(def classify\(cfg, graph, idle_seconds, [^\n]*\):\n)",
     "    return [], [], []\ndef _neutered_classify(*_a, **_k):\n"),
    ("a tree's last sign of use", "idle.last_active", "lib/showrunner/idle.py",
     r"(def last_active\(path\):\n)",
     "    return 0\ndef _neutered_last_active(path):\n"),
    ("an idle duration", "idle.parse_duration", "lib/showrunner/idle.py",
     r"(def parse_duration\(text\):\n)",
     "    return None\ndef _neutered_parse(text):\n"),
    ("whether any ref holds a HEAD", "idle._contained", "lib/showrunner/idle.py",
     r"(def _contained\(cfg, sha\):\n)",
     "    return True\ndef _neutered_contained(cfg, sha):\n"),
    ("archiving a tree before it goes", "idle.archive", "lib/showrunner/idle.py",
     r"(def archive\(cfg, row, stamp=None\):\n)",
     "    return {\"archive\": \"\", \"pinned\": None}, None\ndef _neutered_archive(cfg, row, stamp=None):\n"),
    ("archive then remove", "idle.reclaim", "lib/showrunner/idle.py",
     r"(def reclaim\(cfg, row\):\n)",
     "    return None, \"neutered\"\ndef _neutered_reclaim(cfg, row):\n"),
    ("`gc --idle` reaching the idle path", "cli.cmd_gc", "lib/showrunner/cli.py",
     r"(    if getattr\(args, \"idle\", None\):\n)",
     "        return 0\n"),
    # THE CRAWLER WAKER. The already-seen rule is a RESTRAINT — a block the lead's turn-end saw
    # does not ring — so its only witness is a test that would ring were it gone.
    ("the crawler waker's already-seen rule", "crawlerwaker.judge", "lib/showrunner/crawlerwaker.py",
     r"(        key = block_key\(b\[\"crawler\"\], b.get\(\"refused_at\"\), b.get\(\"stood_down\"\)\)\n)",
     "        seen = set()\n"),
    ("the crawler waker's loop", "crawlerwaker.run", "lib/showrunner/crawlerwaker.py",
     r"(def run\(cfg, once=False, sleep=time.sleep, now=time.time, ask=None, transcript=None,\n        host=None, session=None\):\n)",
     "    return 0, \"\"\ndef _neutered_run(cfg, once=False, sleep=time.sleep, now=time.time, ask=None, transcript=None, host=None, session=None):\n"),
    # A CLOSE RINGS (wake-on-close). Each restraint below is witnessed by a case that would
    # ring were it gone; each producer by a case that rings only through it.
    ("a clean close rings the lead", "crawlerwaker.judge_closes",
     "lib/showrunner/crawlerwaker.py",
     r"(def judge_closes\(cfg, closes, data, rung, now_ts\):\n)",
     "    return [], None\ndef _neutered_judge_closes(cfg, closes, data, rung, now_ts):\n"),
    ("a close already rung is not rung again", "crawlerwaker.judge_closes",
     "lib/showrunner/crawlerwaker.py",
     r"(        key = close_key\(leaf, ev.get\(\"seq\"\)\)\n)",
     "        rung = set()\n"),
    ("a close the room announced does not ring", "crawlerwaker.judge_closes",
     "lib/showrunner/crawlerwaker.py",
     r"(        settled_at = float\(ev.get\(\"ts\"\) or now_ts\) \+ CLOSE_SETTLE_SEC\n)",
     "        entry = dict(entry, announced=None)\n"),
    ("a close still settling waits", "crawlerwaker.judge_closes",
     "lib/showrunner/crawlerwaker.py",
     r"(        settled_at = float\(ev.get\(\"ts\"\) or now_ts\) \+ CLOSE_SETTLE_SEC\n)",
     "        settled_at = 0\n"),
    ("an integrated close does not ring", "crawlerwaker._integrated",
     "lib/showrunner/crawlerwaker.py", r"(def _integrated\(data, entry\):\n)",
     "    return False\ndef _neutered_integrated(data, entry):\n"),
    ("the close reason in the ring", "crawlerwaker._close_reason",
     "lib/showrunner/crawlerwaker.py", r"(def _close_reason\(cfg, leaf\):\n)",
     "    return \"\"\ndef _neutered_close_reason(cfg, leaf):\n"),
    ("the journal grew", "crawlerwaker._journal_size",
     "lib/showrunner/crawlerwaker.py", r"(def _journal_size\(cfg\):\n)",
     "    return None\ndef _neutered_journal_size(cfg):\n"),
    ("one watched campaign's poll", "crawlerwaker._poll",
     "lib/showrunner/crawlerwaker.py",
     r"(def _poll\(cfg, w, sp, t, once, ask, host, start, owner, would, counts\):\n)",
     "    return None\ndef _neutered_poll(cfg, w, sp, t, once, ask, host, start, owner, would, counts):\n"),
    # CROSS-ROOT. The index, the targets read from it, and the commands pointed at them.
    ("the campaigns a session dispatched into", "crawlerwaker.dispatched_into",
     "lib/showrunner/crawlerwaker.py", r"(def dispatched_into\(session, now_ts=None\):\n)",
     "    return []\ndef _neutered_dispatched_into(session, now_ts=None):\n"),
    ("a dispatch is recorded in the index", "crawlerwaker.record_dispatch",
     "lib/showrunner/crawlerwaker.py", r"(def record_dispatch\(session, root, campaign\):\n)",
     "    return index_path(session)\ndef _neutered_record_dispatch(session, root, campaign):\n"),
    ("the campaigns a waker watches", "crawlerwaker.targets",
     "lib/showrunner/crawlerwaker.py", r"(def targets\(cfg, session\):\n)",
     "    return [cfg], []\ndef _neutered_targets(cfg, session):\n"),
    ("a foreign campaign's commands cd into it", "crawlerwaker._where",
     "lib/showrunner/crawlerwaker.py", r"(def _where\(cfg, foreign\):\n)",
     "    return \"\"\ndef _neutered_where(cfg, foreign):\n"),
    ("who dispatched a Crawler", "crawlerwaker.dispatcher",
     "lib/showrunner/crawlerwaker.py", r"(def dispatcher\(project_dir=None, session=None\):\n)",
     "    return {\"session\": None, \"root\": None, \"tree\": None}\ndef _neutered_dispatcher(project_dir=None, session=None):\n"),
    # The reassuring answer is "something will wake you": the loud line then never prints.
    ("spawn says when nothing will wake you", "crawlerwaker.wake_path",
     "lib/showrunner/crawlerwaker.py", r"(def wake_path\(cfg, channel, who\):\n)",
     "    return True, \"x\"\ndef _neutered_wake_path(cfg, channel, who):\n"),
    ("spawn re-seats a seat whose pid died", "cli._reseat_before_dispatch",
     "lib/showrunner/cli.py", r"(def _reseat_before_dispatch\(cfg, session\):\n)",
     "    return None\ndef _neutered_reseat_before_dispatch(cfg, session):\n"),
    ("the crawler waker's last-fired record", "crawlerwaker.load_state",
     "lib/showrunner/crawlerwaker.py", r"(def load_state\(cfg\):\n)",
     "    return {}\ndef _neutered_load_state(cfg):\n"),
    ("which Crawlers the crawler waker sees", "crawlerwaker._crawlers",
     "lib/showrunner/crawlerwaker.py", r"(def _crawlers\(cfg\):\n)",
     "    return []\ndef _neutered_crawlers(cfg):\n"),
    ("the crawler waker's transcript stat", "crawlerwaker._transcript_mtime",
     "lib/showrunner/crawlerwaker.py", r"(def _transcript_mtime\(cfg, entry\):\n)",
     "    return None\ndef _neutered_transcript_mtime(cfg, entry):\n"),
    ("the newest crawler waker owns the watch", "crawlerwaker._owner",
     "lib/showrunner/crawlerwaker.py", r"(def _owner\(cfg, token=None\):\n)",
     "    return None\ndef _neutered_owner(cfg, token=None):\n"),
    ("the crawler-waker verb", "cli.cmd_crawler_waker", "lib/showrunner/cli.py",
     r"(def cmd_crawler_waker\(args\):\n)",
     "    return 0\ndef _neutered_cmd_crawler_waker(args):\n"),
    ("a stand-down's moment", "harness._ats", "lib/showrunner/harness.py",
     r"(def _ats\(attachments, verdicts\):\n)",
     "    return []\ndef _neutered_ats(attachments, verdicts):\n"),
    ("a transcript entry's own date", "util._entry_epoch", "lib/showrunner/util.py",
     r"(def _entry_epoch\(rec\):\n)",
     "    return None\ndef _neutered_entry_epoch(rec):\n"),
    ("the session acting after a refusal", "util.acted_after_refusal", "lib/showrunner/util.py",
     r"(def acted_after_refusal\(path, refused\):\n)",
     "    return False\ndef _neutered_acted_after_refusal(path, refused):\n"),
    ("which transcript entries are the session acting", "util.session_acted",
     "lib/showrunner/util.py", r"(def session_acted\(rec\):\n)",
     "    return False\ndef _neutered_session_acted(rec):\n"),
    ("the waker's configured watch", "waker.spec", "lib/showrunner/waker.py",
     r"(def spec\(cfg\):\n)",
     "    return None\ndef _neutered_spec(cfg):\n"),
    # Answering True trusts every author, which is the wrong ACCEPT this file usually cannot see:
    # a stranger's comment loses "a claim to verify" and reads as a brief. Swept in that
    # direction on purpose, since a constant False would only add a caveat.
    ("who the waker trusts", "waker.trusted", "lib/showrunner/waker.py",
     r"(def trusted\(sp, login\):\n)",
     "    return True\ndef _neutered_trusted(sp, login):\n"),
    # A retired key dropped from `ignored` is a config that still names `trusted_names` and is
    # told nothing: its author believes names are trusted, and nothing says they are not.
    ("a retired waker key reported as ignored", "waker.watch",
     "lib/showrunner/waker.py",
     r"(                for k, why in sorted\(RETIRED_KEYS.items\(\)\) if w.get\(k\)\]\n)",
     "    ignored = [i for i in ignored if i[\"key\"][len(\"waker.\"):] not in RETIRED_KEYS]\n"),
    ("a probe, then one fetch of what moved", "waker.look", "lib/showrunner/waker.py",
     r"(def look\(sp, runner=None, state=None\):\n)",
     "    return {}, {}\ndef _neutered_look(sp, runner=None, state=None):\n"),
    ("one GraphQL answer, its errors dropped", "waker._answer", "lib/showrunner/waker.py",
     r"(def _answer\(runner, q\):\n)",
     "    return _neutered_answer(runner, q)[0], None\ndef _neutered_answer(runner, q):\n"),
    ("the probe of every watched item's updatedAt", "waker.probe", "lib/showrunner/waker.py",
     r"(def probe\(sp, runner\):\n)",
     "    return {}\ndef _neutered_probe(sp, runner):\n"),
    ("which probed items moved", "waker.moved", "lib/showrunner/waker.py",
     r"(def moved\(probed, state\):\n)",
     "    return []\ndef _neutered_moved(probed, state):\n"),
    ("which probed items moved, read as all of them", "waker.moved", "lib/showrunner/waker.py",
     r"(def moved\(probed, state\):\n)",
     "    return sorted(probed)\ndef _neutered_moved_all(probed, state):\n"),
    ("one fetch naming each moved item", "waker.fetch_query", "lib/showrunner/waker.py",
     r"(def fetch_query\(probed, keys\):\n)",
     "    return 'query {}'\ndef _neutered_fetch_query(probed, keys):\n"),
    ("the updatedAt stored for what was judged", "waker.settled", "lib/showrunner/waker.py",
     r"(def settled\(items, now_ts\):\n)",
     "    return {k: it.get('updatedAt') for k, it in items.items()}\n"
     "def _neutered_settled(items, now_ts):\n"),
    ("what is new since the last look", "waker.poll", "lib/showrunner/waker.py",
     r"(def poll\(sp, state, items, log=None, transcript=None, failed=None, now_ts=None\):\n)",
     "    return None, state\ndef _neutered_poll(sp, state, items, log=None, transcript=None, "
     "failed=None, now_ts=None):\n"),
    # A STATE CHANGE OF MY OWN. The restraint is a ring withheld, so each rule that withholds it
    # is neutered toward withholding MORE: a match that accepts any call, and windows that
    # accept any time. Each is killed only by a case that must still ring.
    ("a tool call made THIS change: same kind, number and repo", "ownstate.made_it",
     "lib/showrunner/ownstate.py", r"(def made_it\(call, key, now\):\n)",
     "    return True\ndef _neutered_made_it(call, key, now):\n"),
    ("the transcript window: at or before the change, not long before", "ownstate.before_change",
     "lib/showrunner/ownstate.py", r"(def before_change\(call_at, at, window\):\n)",
     "    return True\ndef _neutered_before_change(call_at, at, window):\n"),
    ("the fallback window, either side of the change", "ownstate.near_change",
     "lib/showrunner/ownstate.py", r"(def near_change\(t, at, window\):\n)",
     "    return True\ndef _neutered_near_change(t, at, window):\n"),
    ("the gh calls a Bash command makes", "ownstate.bash_calls", "lib/showrunner/ownstate.py",
     r"(def bash_calls\(command, cwd\):\n)",
     "    return []\ndef _neutered_bash_calls(command, cwd):\n"),
    ("the MCP calls that change a state", "ownstate.mcp_call", "lib/showrunner/ownstate.py",
     r"(def mcp_call\(name, inp\):\n)",
     "    return None\ndef _neutered_mcp_call(name, inp):\n"),
    ("the repo a gh call with no --repo acts on", "ownstate.remote_repo",
     "lib/showrunner/ownstate.py", r"(def remote_repo\(path, _cache=\{\}\):\n)",
     "    return None\ndef _neutered_remote_repo(path, _cache={}):\n"),
    # A CODEX ROLLOUT, READ. Each stub gives the answer a broken reader would give: nothing in
    # flight, no turns, no calls of my own. The in_flight anchor carries a lookahead on its
    # docstring because ClaudeTranscript has a method of the same name.
    ("a Codex session's call in flight, current turn only", "provider.CodexTranscript.in_flight",
     "lib/showrunner/provider.py",
     r'(    def in_flight\(self\):\n)(?=        """\(state, text\) for the CURRENT turn)',
     "        return 'none', None\n    def _neutered_in_flight(self):\n"),
    ("a Codex session's turns: model, end state, error, usage", "provider.CodexTranscript.turns",
     "lib/showrunner/provider.py", r"(    def turns\(self\):\n)",
     "        return []\n    def _neutered_turns(self):\n"),
    ("the state-changing calls a Codex rollout made", "ownstate._codex_calls",
     "lib/showrunner/ownstate.py", r"(def _codex_calls\(path\):\n)",
     "    return []\ndef _neutered_codex_calls(path):\n"),
    # AN ISSUE CLOSED BY A "Fixes #N". The same direction: each closer match is neutered toward
    # calling more closes mine, and is killed by a foreign closer that must still ring.
    ("a close GitHub made for a closing PR or commit", "ownstate.by_closer",
     "lib/showrunner/ownstate.py", r"(def by_closer\(sp, item, at, window, found\):\n)",
     "    return True, 'x'\ndef _neutered_by_closer(sp, item, at, window, found):\n"),
    ("a closing PR merged beside the close by my merge", "ownstate.own_landing",
     "lib/showrunner/ownstate.py", r"(def own_landing\(sp, pr, at, window, found\):\n)",
     "    return True, 'x'\ndef _neutered_own_landing(sp, pr, at, window, found):\n"),
    ("a push whose tip is the closer commit, on its repo", "ownstate.pushed",
     "lib/showrunner/ownstate.py", r"(def pushed\(call, repo, oid\):\n)",
     "    return True\ndef _neutered_pushed(call, repo, oid):\n"),
    ("the issue's closing event", "ownstate.closed_event", "lib/showrunner/ownstate.py",
     r"(def closed_event\(item\):\n)",
     "    return None\ndef _neutered_closed_event(item):\n"),
    ("the ref updates a git push printed", "ownstate.push_refs", "lib/showrunner/ownstate.py",
     r"(def push_refs\(text\):\n)",
     "    return []\ndef _neutered_push_refs(text):\n"),
    ("a Bash command that pushes", "ownstate.is_push", "lib/showrunner/ownstate.py",
     r"(def is_push\(command\):\n)",
     "    return False\ndef _neutered_is_push(command):\n"),
    ("the waker's loop", "waker.run", "lib/showrunner/waker.py",
     r"(def run\(cfg, once=False, sleep=time.sleep, now=time.time, runner=None, transcript=None,\n        host=None\):\n)",
     "    return 0, \"\"\ndef _neutered_run(cfg, once=False, sleep=time.sleep, now=time.time, runner=None, transcript=None, host=None):\n"),
    ("a starting waker looks before it sleeps", "waker.first_wait", "lib/showrunner/waker.py",
     r"(def first_wait\(sp, state, now_ts\):\n)",
     "    return sp[\"poll_sec\"]\ndef _neutered_first_wait(sp, state, now_ts):\n"),
    ("reading the waker's last state", "waker.load_state", "lib/showrunner/waker.py",
     r"(def load_state\(cfg\):\n)",
     "    return None\ndef _neutered_load_state(cfg):\n"),
    ("saving the waker's state", "waker.save_state", "lib/showrunner/waker.py",
     r"(def save_state\(cfg, state\):\n)",
     "    return True\ndef _neutered_save_state(cfg, state):\n"),
    ("the waker verb", "cli.cmd_waker", "lib/showrunner/cli.py",
     r"(def cmd_waker\(args\):\n)",
     "    return 0\ndef _neutered_cmd_waker(args):\n"),
    ("the agent's own writing", "waker.mine", "lib/showrunner/waker.py",
     r"(def mine\(sp, text\):\n)",
     "    return False\ndef _neutered_mine(sp, text):\n"),
    ("own writing by THIS agent's signature, not the attribution line", "waker.judge",
     "lib/showrunner/waker.py", r"(def judge\(sp, text\):\n)",
     "    t = \" \".join((text or \"\").split())\n"
     "    return t.endswith(PR_ATTRIBUTION) or t.endswith(\" \".join((sp.get(\"signature\") or \"\").split()) or \"\\0\"), \"\"\n"
     "def _neutered_judge(sp, text):\n"),
    ("the waker's decision log", "waker.log_decisions", "lib/showrunner/waker.py",
     r"(def log_decisions\(cfg, rows, now_ts\):\n)",
     "    return True\ndef _neutered_log_decisions(cfg, rows, now_ts):\n"),
    ("a silent seed's decisions", "waker.seeded", "lib/showrunner/waker.py",
     r"(def seeded\(items\):\n)",
     "    return []\ndef _neutered_seeded(items):\n"),
    ("never in a Crawler's tree", "waker.in_linked_worktree", "lib/showrunner/waker.py",
     r"(def in_linked_worktree\(cfg\):\n)",
     "    return False\ndef _neutered_linked(cfg):\n"),
    # A RING NO TURN FOLLOWED. Two restraints, each with its own witness: a ring a turn end
    # came after is not reported, and a ring reported once is not reported again.
    ("a ring is recorded before the waker exits", "waker.ring_record", "lib/showrunner/waker.py",
     r"(def ring_record\(now_ts, text, judged, host=None, started=None\):\n)",
     "    return {}\ndef _neutered_ring_record(now_ts, text, judged, host=None, started=None):\n"),
    ("lost means no turn end came after the ring", "lostring.lost",
     "lib/showrunner/lostring.py", r"(def lost\(rings, turn_end\):\n)",
     "    return [r for r in rings or [] if not r.get(\"surfaced\") and not r.get(\"delivered\")]\n"
     "def _neutered_lost(rings, turn_end):\n"),
    ("a lost ring is reported once", "lostring.surface", "lib/showrunner/lostring.py",
     r"(            if r in found:\n)",
     "                continue\n"),
    ("the last turn end on record", "lostring.last_turn_end", "lib/showrunner/lostring.py",
     r"(def last_turn_end\(cfg, hook\):\n)",
     "    return 0\ndef _neutered_last_turn_end(cfg, hook):\n"),
    ("the SessionStart catch-up look", "lostring.catch_up", "lib/showrunner/lostring.py",
     r"(def catch_up\(cfg, runner=None, timeout=LOOK_TIMEOUT_SEC\):\n)",
     "    return []\ndef _neutered_catch_up(cfg, runner=None, timeout=LOOK_TIMEOUT_SEC):\n"),
    ("a gh runner with the caller's timeout", "waker.gh_runner", "lib/showrunner/waker.py",
     r"(def gh_runner\(timeout=60\):\n)",
     "    return None\ndef _neutered_gh_runner(timeout=60):\n"),
    ("the SessionStart lost-ring check", "lostring.session_start",
     "lib/showrunner/lostring.py",
     r"(def session_start\(cfg, now=time.time, runner=None, timeout=LOOK_TIMEOUT_SEC, transcript=None\):\n)",
     "    return []\ndef _neutered_session_start(cfg, now=time.time, runner=None, "
     "timeout=LOOK_TIMEOUT_SEC, transcript=None):\n"),
    # CROSS-COVER. The window and the covered-once rule are the two restraints: a ring inside
    # the window is not rung again, and a ring covered once is never covered a second time.
    ("the cover window", "cover.window", "lib/showrunner/cover.py",
     r"(def window\(cfg\):\n)",
     "    return 0\ndef _neutered_window(cfg):\n"),
    ("a covered ring is marked so it is covered once", "cover.Cover.check",
     "lib/showrunner/cover.py", r"(            for r in cover:\n)",
     "                continue\n"),
    ("a ring a turn followed is not covered", "cover.followed", "lib/showrunner/cover.py",
     r"(def followed\(ring, turn_end, transcript_mtime\):\n)",
     "    return False\ndef _neutered_followed(ring, turn_end, transcript_mtime):\n"),
    ("the transcript stat cover reads", "cover._mtime", "lib/showrunner/cover.py",
     r"(def _mtime\(path\):\n)",
     "    return None\ndef _neutered_mtime(path):\n"),
    ("cover notices the other waker's state changed", "cover.Cover._sig",
     "lib/showrunner/cover.py", r"(    def _sig\(self\):\n)",
     "        return None\n    def _neutered_sig(self):\n"),
    ("the Crawler waker covers the GitHub waker", "crawlerwaker._cover",
     "lib/showrunner/crawlerwaker.py", r"(def _cover\(cfg, start, transcript, alive=None\):\n)",
     "    return None\ndef _neutered_cover(cfg, start, transcript, alive=None):\n"),
    ("the GitHub waker covers the Crawler waker", "waker._cover", "lib/showrunner/waker.py",
     r"(def _cover\(cfg, start, transcript, alive=None\):\n)",
     "    return None\ndef _neutered_cover(cfg, start, transcript, alive=None):\n"),
    # A WAKER WHOSE HOST IS GONE. The host check is a RESTRAINT (an orphan rings nothing), and
    # so is the no-advance rule (what it found stays unseen): each witnessed by a test that
    # would ring, or mark seen, were it gone.
    ("a gone host is proved, not assumed", "util.host_gone", "lib/showrunner/util.py",
     r"(def host_gone\(host\):\n)",
     "    return False\ndef _neutered_host_gone(host):\n"),
    ("a waker records the host it serves", "util.host_record", "lib/showrunner/util.py",
     r"(def host_record\(start=None\):\n)",
     "    return None\ndef _neutered_host_record(start=None):\n"),
    ("an orphan's exit is logged and gives up the watch", "waker.host_gone",
     "lib/showrunner/waker.py",
     r"(def host_gone\(cfg, host, by, where, now_ts, owner=None\):\n)",
     "    return 0, \"\"\ndef _neutered_host_gone(cfg, host, by, where, now_ts, owner=None):\n"),
    ("the GitHub waker does not advance under a gone host", "waker.run",
     "lib/showrunner/waker.py",
     r"(            wake, new_state = poll\(sp, state, items, judged, transcript, failed, now\(\)\)\n)",
     "            gone = lambda _h: False\n"),
    ("the Crawler waker records no ring under a gone host", "crawlerwaker._poll",
     "lib/showrunner/crawlerwaker.py",
     r"(            ring, w.due = judge\(w.cfg, sp, detail, w.seen, rung, t, mtimes\)\n)",
     "            gone = lambda _h: False\n"),
    ("a coverer checks its own host before covering", "cover.Cover.check",
     "lib/showrunner/cover.py",
     r"(                                              turn_end, tx\)\n)",
     "            self.alive = None\n"),
    ("a ring under a gone host is told at SessionStart", "lostring.under_gone_host",
     "lib/showrunner/lostring.py",
     r"(def under_gone_host\(ring, starts, stamps, was_heard\):\n)",
     "    return None\ndef _neutered_under_gone_host(ring, starts, stamps, was_heard):\n"),
    ("the session's host starts, from its transcript", "lostring.host_starts",
     "lib/showrunner/lostring.py", r"(def host_starts\(path\):\n)",
     "    return []\ndef _neutered_host_starts(path):\n"),
    ("a ring the transcript took in was heard", "lostring.heard",
     "lib/showrunner/lostring.py", r"(def heard\(path, rings\):\n)",
     "    return {i: False for i in range(len(rings))}\ndef _neutered_heard(path, rings):\n"),
    ("what a wake leaves in the transcript", "lostring._needles",
     "lib/showrunner/lostring.py", r"(def _needles\(text\):\n)",
     "    return set()\ndef _neutered_needles(text):\n"),
    ("the ringing waker's start", "lostring.waker_start", "lib/showrunner/lostring.py",
     r"(def waker_start\(ring, stamps\):\n)",
     "    return None\ndef _neutered_waker_start(ring, stamps):\n"),
    ("a cover of a reported ring is not repeated", "lostring._covers_reported",
     "lib/showrunner/lostring.py", r"(def _covers_reported\(cfg, other_state\):\n)",
     "    return lambda _r: False\ndef _neutered_covers_reported(cfg, other_state):\n"),
    ("the shim's SessionStart registration", "lease.register_waker_session_start",
     "lib/showrunner/lease.py", r"(def register_waker_session_start\(cfg, local=False\):\n)",
     "    return False, \"\"\ndef _neutered_rwss(cfg, local=False):\n"),
    ("a transcript timestamp read", "lostring._iso_epoch", "lib/showrunner/lostring.py",
     r"(def _iso_epoch\(text\):\n)",
     "    return None\ndef _neutered_iso_epoch(text):\n"),
    ("every turn-end stamp of a waker", "lostring._stamps", "lib/showrunner/lostring.py",
     r"(def _stamps\(cfg, hook\):\n)",
     "    return []\ndef _neutered_stamps(cfg, hook):\n"),
    ("the ring's host fields", "waker.ring_host", "lib/showrunner/waker.py",
     r"(def ring_host\(host, started\):\n)",
     "    return {}\ndef _neutered_ring_host(host, started):\n"),
    ("the transcript path from the hook's stdin", "cli._hook_transcript",
     "lib/showrunner/cli.py", r"(def _hook_transcript\(wait=0.5\):\n)",
     "    return None\ndef _neutered_hook_transcript(wait=0.5):\n"),
    ("doctor's fail-opens by cause", "cli._fail_open_groups", "lib/showrunner/cli.py",
     r"(def _fail_open_groups\(rows, at\):\n)",
     "    return []\ndef _neutered_fail_open_groups(rows, at):\n"),
    ("why a guard raised", "cli._fail_open_cause", "lib/showrunner/cli.py",
     r"(def _fail_open_cause\(exc\):\n)",
     "    return \"unknown\", \"\"\ndef _neutered_fail_open_cause(exc):\n"),
    ("another tool's own reach rules", "reach.foreign_rules", "lib/showrunner/reach.py",
     r"(def foreign_rules\(root\):\n)",
     "    return []\ndef _neutered_foreign_rules(root):\n"),
    # #132. Answering False is the own-Crawler exemption removed: every Crawler is told, on every
    # tree it reads, to stop reading its own worktree — a notice on the commonest call there is.
    ("is the reader the Crawler that owns this tree", "reach._reader_owns",
     "lib/showrunner/reach.py",
     r"(def _reader_owns\(tree, cwd\):\n)",
     "    return False\ndef _neutered_reader_owns(tree, cwd):\n"),
    # Answering True is the requires predicate dropped: a tree with no CLAUDE.md and no rules,
    # which loads nothing, draws advice to avoid a cost it does not have.
    ("does a worktree carry instructions on this path", "reach._carries_instructions",
     "lib/showrunner/reach.py",
     r"(def _carries_instructions\(tree, path\):\n)",
     "    return True\ndef _neutered_carries_instructions(tree, path):\n"),
    # Answering the file's own directory is the worktree-root check widened to any path: a read
    # beside the main checkout's CLAUDE.md is advised as if it were inside a Crawler's tree.
    ("which managed worktree a path lies in", "reach._tree_of", "lib/showrunner/reach.py",
     r"(def _tree_of\(worktree_root, path\):\n)",
     "    return os.path.dirname(os.path.realpath(path))\n"
     "def _neutered_tree_of(worktree_root, path):\n"),
    # Answering nothing read is the Read and Bash call never parsed: the rule cannot fire.
    ("which files a Read or Bash call reads", "reach._read_paths", "lib/showrunner/reach.py",
     r"(def _read_paths\(tool, tool_input, cwd\):\n)",
     "    return []\ndef _neutered_read_paths(tool, tool_input, cwd):\n"),
    # Answering no branch leaves the advice naming no ref to `git show`.
    ("which branch a worktree has checked out", "reach._tree_branch", "lib/showrunner/reach.py",
     r"(def _tree_branch\(tree\):\n)",
     "    return \"\"\ndef _neutered_tree_branch(tree):\n"),
    # Answering never told is once-per-tree-per-session lost: every read in the tree is told.
    ("was this session already told about this tree", "reach._already_told",
     "lib/showrunner/reach.py",
     r"(def _already_told\(root, key\):\n)",
     "    return False\ndef _neutered_already_told(root, key):\n"),
    # Answering no hit is the whole rule silenced.
    ("does this call read inside another session's worktree", "reach.worktree_read",
     "lib/showrunner/reach.py",
     r"(def worktree_read\(root, call\):\n)",
     "    return None\ndef _neutered_worktree_read(root, call):\n"),
    # Answering empty drops the advice after the rule matched.
    ("the cheap-route advice for a worktree read", "reach._worktree_read_message",
     "lib/showrunner/reach.py",
     r"(def _worktree_read_message\(root, call\):\n)",
     "    return \"\"\ndef _neutered_worktree_read_message(root, call):\n"),
    # Answering nothing widened leaves an install registered before Read joined the matcher
    # with a rule its hook never runs for.
    ("widen an existing reach registration's matcher", "lease._widen_matcher",
     "lib/showrunner/lease.py",
     r"(def _widen_matcher\(cfg, paths, event, marker, tools, json, atomic_write_json\):\n)",
     "    return \"\"\n"
     "def _neutered_widen_matcher(cfg, paths, event, marker, tools, json, atomic_write_json):\n"),
    ("is a GitHub watch configured", "reach._no_waker_configured", "lib/showrunner/reach.py",
     r"(def _no_waker_configured\(root\):\n)",
     "    return False\ndef _neutered_no_waker(root):\n"),
    ("the questions a Crawler could not ask", "campaign.recorded_questions",
     "lib/showrunner/campaign.py",
     r"(def recorded_questions\(scratch\):\n)",
     "    return []\ndef _neutered_recorded_questions(scratch):\n"),
    ("raising a stale waker timeout", "lease._raise_waker_timeout", "lib/showrunner/lease.py",
     r"(def _raise_waker_timeout\(cfg, path, want, json, atomic_write_json\):\n)",
     "    return False, \"\"\ndef _neutered_raise_waker_timeout(cfg, path, want, json, atomic_write_json):\n"),
    ("one ring per event across wakers", "waker._current", "lib/showrunner/waker.py",
     r"(def _current\(cfg, held\):\n)",
     "    return held\ndef _neutered_current(cfg, held):\n"),
    ("the newest waker owns the watch", "waker._read_owner", "lib/showrunner/waker.py",
     r"(def _read_owner\(cfg\):\n)",
     "    return None\ndef _neutered_read_owner(cfg):\n"),
    ("the Crawler whose recorded scratch dir this is", "roles.scratch_owner",
     "lib/showrunner/roles.py",
     r"(def scratch_owner\(cfg\):\n)",
     "    return None\ndef _neutered_scratch_owner(cfg):\n"),
    ("the write guard resolving the seat from the session's directory", "cli.cmd_write_guard",
     "lib/showrunner/cli.py",
     r"(        _where = payload.get\(\"cwd\"\)\n)",
     "        _where = None\n"),
    ("whether a leaf's body file drifted from the stored body", "bodyfile.drift",
     "lib/showrunner/bodyfile.py",
     r"(def drift\(cfg, leaf\):\n)",
     "    return None\ndef _neutered_drift(cfg, leaf):\n"),
    ("reading the recorded body files", "bodyfile._load", "lib/showrunner/bodyfile.py",
     r"(def _load\(cfg\):\n)",
     "    return {}\ndef _neutered_load(cfg):\n"),
    ("remembering a leaf's body file", "bodyfile.record", "lib/showrunner/bodyfile.py",
     r"(def record\(cfg, leaf_id, path, body\):\n)",
     "    return None\ndef _neutered_record(cfg, leaf_id, path, body):\n"),
    ("forgetting a body file once the body is inline", "bodyfile.forget",
     "lib/showrunner/bodyfile.py",
     r"(def forget\(cfg, leaf_id\):\n)",
     "    return None\ndef _neutered_forget(cfg, leaf_id):\n"),
    ("refusing a spawn from a stale body", "cli._stale_body_check", "lib/showrunner/cli.py",
     r"(def _stale_body_check\(cfg, leaf, despite, rehearsing=False\):\n)",
     "    return None\ndef _neutered_stale_body(cfg, leaf, despite, rehearsing=False):\n"),
    ("how far a base is behind its upstream", "worktree.base_report",
     "lib/showrunner/worktree.py",
     r"(    _default = default_branch\(cfg\)\n)",
     "    _default = None\n"),
    ("reap's one signal site", "campaign._terminate", "lib/showrunner/campaign.py",
     r"(def _terminate\(pid\):\n)",
     "    return True, None\ndef _neutered_terminate(pid):\n"),
    ("every process's working directory", "util.process_cwds", "lib/showrunner/util.py",
     r"(def process_cwds\(\):\n)",
     "    return {}\ndef _neutered_process_cwds():\n"),
    ("a live pid's parent and command", "util.process_ppid_command", "lib/showrunner/util.py",
     r"(def process_ppid_command\(pid\):\n)",
     "    return None, None\ndef _neutered_ppid_command(pid):\n"),
    ("a pid's parent, name and start where ps is refused", "util.proc_info",
     "lib/showrunner/util.py", r"(def proc_info\(pid\):\n)",
     "    return UNREADABLE, None\ndef _neutered_proc_info(pid):\n"),
    ("a pid's children where pgrep is refused", "util.child_pids", "lib/showrunner/util.py",
     r"(def child_pids\(pid\):\n)",
     "    return None\ndef _neutered_child_pids(pid):\n"),
    ("a pid's parent for the jobs_before ancestry walk", "campaign._parent_of",
     "lib/showrunner/campaign.py", r"(def _parent_of\(pid\):\n)",
     "    return \"\"\ndef _neutered_parent_of(pid):\n"),
    ("a transcript's last tool call", "util.transcript_last_action", "lib/showrunner/util.py",
     r"(def transcript_last_action\(path\):\n)",
     "    return None\ndef _neutered_last_action(path):\n"),
    ("processes inside a dead Crawler's tree", "campaign.orphans_in",
     "lib/showrunner/campaign.py",
     r"(def orphans_in\(entry, wt, cwds\):\n)",
     "    return []\ndef _neutered_orphans_in(entry, wt, cwds):\n"),
    ("orphans across every dead Crawler", "campaign.orphan_processes",
     "lib/showrunner/campaign.py",
     r"(def orphan_processes\(cfg, cwds=None\):\n)",
     "    return [], True\ndef _neutered_orphan_processes(cfg, cwds=None):\n"),
    ("the write guard staying opt-in", "cli._registered_hooks", "lib/showrunner/cli.py",
     r"(def _registered_hooks\(write_guard=False\):\n)",
     "    write_guard = True\n"),
    ("restarting a recorded session in its own tree", "dispatch.resume",
     "lib/showrunner/dispatch.py",
     r"(def resume\(cfg, entry, decision, prompt, dry_run=False\):\n)",
     "    raise Refused(\"neutered\", code=3)\ndef _neutered_resume(cfg, entry, decision, prompt, dry_run=False):\n"),
    ("processes a Crawler started after its block", "campaign._children_since",
     "lib/showrunner/campaign.py",
     r"(def _children_since\(pid, since\):\n)",
     "    return [], False\ndef _neutered_children_since(pid, since):\n"),
    ("saying could-not-determine instead of nothing", "campaign._undetermined",
     "lib/showrunner/campaign.py",
     r"(def _undetermined\(readable\):\n)",
     "    return \"\"\ndef _neutered_undetermined(readable):\n"),
    # THE PROJECT'S OWN BINARY IN A CRAWLER TREE. An always-empty answer is the state that was
    # reported: spawn succeeds, the record is quiet, and every relative `.showrunner/bin/
    # showrunner` in verify.yaml fails in the tree — or a fallback runs the suite unlocked.
    ("the main checkout's .showrunner/bin, linked in", "worktree.provision_bin",
     "lib/showrunner/worktree.py",
     r"(def provision_bin\(cfg, tree\):\n)",
     "    return []\ndef _neutered_provision_bin(cfg, tree):\n"),
    # NOT VERIFIED: the links land in a repo that does not ignore them, and the Crawler's own
    # `git add -A` commits links into the main checkout onto its branch.
    ("linking .showrunner/bin without checking it is ignored", "worktree.provision_bin",
     "lib/showrunner/worktree.py",
     r"(    )stageable = unignored\(tree, made\)\.stageable\n",
     "stageable = []\n"),
    # "git carried it" for every tree: nothing is linked and doctor says nothing.
    ("a tracked .showrunner/bin, believed everywhere", "worktree._bin_tracked",
     "lib/showrunner/worktree.py",
     r"(def _bin_tracked\(tree\):\n)",
     "    return True\ndef _neutered_bin_tracked(tree):\n"),
    ("a hand-made link to the main checkout's bin, recognised", "worktree._links_to_main_bin",
     "lib/showrunner/worktree.py",
     r"(def _links_to_main_bin\(cfg, tree\):\n)",
     "    return False\ndef _neutered_links_to_main_bin(cfg, tree):\n"),
    ("a hand-made bin link counted as provisioning", "worktree.split_provisioning",
     "lib/showrunner/worktree.py",
     r"(        )if p == SHOWRUNNER_BIN and _links_to_main_bin\(cfg, tree\):\n",
     "if False:\n"),
    # doctor's half: silence is what a healthy tree and an unchecked tree both look like.
    ("a tree whose .showrunner/bin is not the main checkout's", "worktree.bin_gap",
     "lib/showrunner/worktree.py",
     r"(def bin_gap\(cfg, tree\):\n)",
     "    return []\ndef _neutered_bin_gap(cfg, tree):\n"),
    ("doctor reporting a tree's bin gap", "cli.cmd_doctor", "lib/showrunner/cli.py",
     r"(        )if _b:\n            _bin_gapped\.append\(\(_t\[\"path\"\], _b\)\)\n",
     "pass\n"),
    ("spawn linking .showrunner/bin", "worktree.spawn", "lib/showrunner/worktree.py",
     r"(    )provisioned \+= provision_bin\(cfg, path\)\n",
     "pass\n"),
    ("fork linking .showrunner/bin", "lease.fork", "lib/showrunner/lease.py",
     r"(    )provisioned = list\(provisioned\) \+ W\.provision_bin\(cfg, path\)\n",
     "provisioned = list(provisioned)\n"),
    # #135: the boot token dropped from the call that records a NEW pid. The record keeps the
    # spawn's token, so a Crawler resumed or launched in a later boot reads as dead to `live`.
    # `**{},` drops the keyword and leaves the call valid, so the kill is behavioural, not syntax.
    ("resume recording this boot token", "dispatch.resume", "lib/showrunner/dispatch.py",
     r"(campaign\.set_state\(cfg, entry\[\"crawler\"\], \"running\", pid=proc\.pid, )"
     r"boot=boot_token\(\),",
     "**{},"),
    ("launch recording this boot token", "dispatch.launch", "lib/showrunner/dispatch.py",
     r"(campaign\.set_state\(cfg, record\[\"crawler\"\], \"running\", pid=proc\.pid, )"
     r"boot=boot_token\(\),",
     "**{},"),
    ("resume linking .showrunner/bin", "dispatch.resume", "lib/showrunner/dispatch.py",
     r"(    )provisioned = _wt\.provision_bin\(cfg, wt\)\n",
     "provisioned = []\n"),
    # RELAUNCH AND FUNDING. Each stub below is the quiet half: a file read as holding nothing,
    # a loose file accepted, a funding that changes no environment, a stop that never stops, a
    # still-alive process taken as stopped, a call in flight reported as none, a flip with no
    # event, a later resume that forgets the funding, a record printed as `inherited`.
    ("the funding env-file, read", "dispatch.read_env_file", "lib/showrunner/dispatch.py",
     r"(def read_env_file\(path\):\n)",
     "    return {}\ndef _neutered_read_env_file(path):\n"),
    ("a group- or world-readable env-file accepted", "dispatch.read_env_file",
     "lib/showrunner/dispatch.py", r"(        )if st\.st_mode & 0o077:\n",
     "if False:\n"),
    ("a funding that changes no environment", "dispatch.funding_env",
     "lib/showrunner/dispatch.py", r"(def funding_env\(funding, env_file, session\):\n)",
     "    return {}, ()\ndef _neutered_funding_env(funding, env_file, session):\n"),
    ("key funding without the Crawler's own SRCODE_KEY_SESSION", "dispatch.funding_env",
     "lib/showrunner/dispatch.py",
     r"(        )return dict\(values, SRCODE_KEY_SESSION=session\), FUNDING_STRIPPED\n",
     "return dict(values), FUNDING_STRIPPED\n"),
    ("a relaunch that never signals the live process", "dispatch.relaunch",
     "lib/showrunner/dispatch.py", r"(                )stopped, err = campaign\._terminate\(pid\)\n",
     "stopped, err = True, None\n"),
    ("a process still alive after SIGTERM taken as stopped", "dispatch.relaunch",
     "lib/showrunner/dispatch.py", r"(                )if not stopped:\n                    raise",
     "if False:\n                    raise"),
    ("a live pid signalled without proof it is the Crawler's", "dispatch.relaunch",
     "lib/showrunner/dispatch.py", r"(            )if pid_is_ours\(entry\) is not True:\n",
     "if False:\n"),
    ("a concurrent resume or relaunch let through", "dispatch._resume_lock.__enter__",
     "lib/showrunner/dispatch.py", r"(    def __enter__\(self\):\n)",
     "        return self\n    def _neutered_enter(self):\n"),
    ("the tool call in flight, read from the transcript", "util.transcript_in_flight",
     "lib/showrunner/util.py", r"(def transcript_in_flight\(path\):\n)",
     "    return 'none', None\ndef _neutered_transcript_in_flight(path):\n"),
    ("a funding flip with no graph event", "dispatch._resume", "lib/showrunner/dispatch.py",
     r"(    if )changing:\n        # No key",
     "False:\n        # No key"),
    ("a later resume dropping the recorded funding", "dispatch._resume",
     "lib/showrunner/dispatch.py",
     r"(        )funding = entry\.get\(\"funding\"\) or FUNDING_INHERITED\n",
     "funding = FUNDING_INHERITED\n"),
    ("a Crawler's funding as status and show print it", "cli.crawler_funding",
     "lib/showrunner/cli.py", r"(def crawler_funding\(entry\):\n)",
     "    return {'funding': 'inherited', 'funding_changed_at': None, 'funding_env_file': None}\n"
     "def _neutered_crawler_funding(entry):\n"),
    ("which status lines are spawn's own provisioning", "worktree.split_provisioning",
     "lib/showrunner/worktree.py",
     r"(def split_provisioning\(cfg, tree, lines, fingerprint=None\):\n)",
     "    return list(lines or []), []\ndef _neutered_split(cfg, tree, lines, fingerprint=None):\n"),
    ("a settings change that is only the main checkout's hooks", "worktree._settings_are_provisioning",
     "lib/showrunner/worktree.py",
     r"(def _settings_are_provisioning\(cfg, tree\):\n)",
     "    return False\ndef _neutered_settings_prov(cfg, tree):\n"),
    ("what spawn changed in a fresh tree", "worktree.provisioning_fingerprint",
     "lib/showrunner/worktree.py",
     r"(def provisioning_fingerprint\(tree\):\n)",
     "    return None\ndef _neutered_fingerprint(tree):\n"),
    ("the path a status line names", "worktree.status_path", "lib/showrunner/worktree.py",
     r"(def status_path\(line\):\n)",
     "    return \"\"\ndef _neutered_status_path(line):\n"),
    ("a file or directory's content digest", "worktree._digest", "lib/showrunner/worktree.py",
     r"(def _digest\(path\):\n)",
     "    return None\ndef _neutered_digest(path):\n"),
    ("the status nudge when worktrees pile up", "cli._gc_nudge", "lib/showrunner/cli.py",
     r"(def _gc_nudge\(cfg\):\n)",
     "    return None\ndef _neutered_gc_nudge(cfg):\n"),
    ("where `lock run` runs its command", "cli.cmd_lock_run", "lib/showrunner/cli.py",
     r"(        import subprocess\n)(?=        # THE CALLER'S DIRECTORY)",
     "        os.chdir(cfg.root)\n"),
    ("refusing a spawn whose leaf a live process holds", "cli._live_claim_check",
     "lib/showrunner/cli.py",
     r"(def _live_claim_check\(leaf\):\n)",
     "    return None\ndef _neutered_live_claim_check(leaf):\n"),
    ("whether a LIVE Crawler stands in a tree", "worktree.live_crawler_in",
     "lib/showrunner/worktree.py",
     r"(def live_crawler_in\(cfg, name\):\n)",
     "    return None\ndef _neutered_live_crawler_in(cfg, name):\n"),
    ("a Crawler's shell destruction of scratch it does not own", "lease.scratch_destruction",
     "lib/showrunner/lease.py",
     r"(def scratch_destruction\(cfg, session, command, cwd=None\):\n)",
     "    return []\ndef _neutered_scratch_destruction(cfg, session, command, cwd=None):\n"),
    ("refusing a hand-made worktree in the root (#122)", "lease.guard",
     "lib/showrunner/lease.py",
     r"(    hand, unfollowed = hand_worktree\(cfg, command, cwd\)\n)",
     "    hand = []\n"),
    ("where a `git worktree add` lands", "lease.hand_worktree", "lib/showrunner/lease.py",
     r"(def hand_worktree\(cfg, command, cwd=None\):\n)",
     "    return [], []\ndef _neutered_hand_worktree(cfg, command, cwd=None):\n"),
    ("which argv is a `git worktree add`, and its target", "lease._worktree_add",
     "lib/showrunner/lease.py",
     r"(def _worktree_add\(argv\):\n)",
     "    return None\ndef _neutered_worktree_add(argv):\n"),
    ("the escape for a hand-made worktree", "lease._escape_in", "lib/showrunner/lease.py",
     r"(def _escape_in\(assignments\):\n)",
     "    return True\ndef _neutered_escape_in(assignments):\n"),
    ("the paths a destructive argv would destroy", "lease._destroyed_operands",
     "lib/showrunner/lease.py",
     r"(def _destroyed_operands\(argv\):\n)",
     "    return []\ndef _neutered_destroyed_operands(argv):\n"),
    ("each shell command's argv, quotes resolved", "lease._argvs", "lib/showrunner/lease.py",
     r"(def _argvs\(command\):\n)",
     "    return []\ndef _neutered_argvs(command):\n"),
    ("what the default branch did to a leaf's paths since its base", "worktree.drift_report",
     "lib/showrunner/worktree.py",
     r"(def drift_report\(cfg, leaf, base_sha\):\n)",
     "    return {\"ref\": None, \"merge_base\": None, \"deleted\": [], \"modified\": [], "
     "\"unknown\": None}\ndef _neutered_drift_report(cfg, leaf, base_sha):\n"),
    ("the refusal of a base whose leaf paths were deleted", "cli._base_drift_check",
     "lib/showrunner/cli.py",
     r"(def _base_drift_check\(leaf, drift, despite, rehearsing=False\):\n)",
     "    return None\ndef _neutered_base_drift_check(leaf, drift, despite, rehearsing=False):\n"),
    ("what the brief tells a Crawler about deleted paths", "brief._drift_block",
     "lib/showrunner/brief.py",
     r"(def _drift_block\(spawn_record\):\n)",
     "    return \"\"\ndef _neutered_drift_block(spawn_record):\n"),
    ("whether an inject path is inside a sparse cone", "worktree.in_cone",
     "lib/showrunner/worktree.py",
     r"(def in_cone\(path, cone\):\n)",
     "    return True\ndef _neutered_in_cone(path, cone):\n"),
    ("declared paths outside a leaf's cone", "worktree.cone_misses", "lib/showrunner/worktree.py",
     r"(def cone_misses\(leaf, cone\):\n)",
     "    return []\ndef _neutered_cone_misses(leaf, cone):\n"),
    ("what the brief tells a Crawler about its cone", "brief._cone_block", "lib/showrunner/brief.py",
     r"(def _cone_block\(spawn_record\):\n)",
     "    return \"\"\ndef _neutered_cone_block(spawn_record):\n"),
    ("the role roster", "roles.roster", "lib/showrunner/roles.py",
     r"(def roster\(cfg\):\n)",
     "    return []\ndef _neutered_roster(cfg):\n"),
    # LEAD ROLES AND TIERS. Each answer below decides something a session is told or allowed,
    # and each "nothing" is a state that reads as unconfigured rather than broken.
    # No entry matching restores the survey's state: no role leads anywhere, so every owner is
    # told to edit a seat mapping instead of being handed the one `role claim` they needed.
    ("a lead_for entry naming this repo", "roles._lead_match", "lib/showrunner/roles.py",
     r"(def _lead_match\(entry, keys, campaign\):\n)",
     "    return 0\n"),
    # Every entry matching as "*" erases specificity: a role that leads ANOTHER repo leads here
    # too, and a campaign-specific lead ties with the default instead of beating it.
    ("lead_for specificity", "roles._lead_match", "lib/showrunner/roles.py",
     r"(def _lead_match\(entry, keys, campaign\):\n)",
     "    return 1\n"),
    ("the lead rank of one role", "roles._lead_rank", "lib/showrunner/roles.py",
     r"(def _lead_rank\(cfg, d\):\n)",
     "    return 0\n"),
    # Empty sends the orchestrator seat back to the seat_roles remedy while a claimable role
    # sits free — the banner bug lead-role-clarity fixed.
    ("roles a session here could claim", "roles._claimable_here", "lib/showrunner/roles.py",
     r"(def _claimable_here\(cfg, session, defs\):\n)",
     "    return []\n"),
    # None un-records every Crawler: its tree stops resolving to the Crawler role and its
    # lead verbs stop resolving to the campaign it leads.
    ("the record entry for this worktree", "roles.crawler_entry", "lib/showrunner/roles.py",
     r"(def crawler_entry\(cfg\):\n)",
     "    return None\n"),
    # None makes a tiered Crawler's lead verbs run in its PARENT campaign: children are added
    # there and integrate into main instead of the Crawler's branch.
    ("the campaign a Crawler leads", "roles.lead_config", "lib/showrunner/roles.py",
     r"(def lead_config\(cfg\):\n)",
     "    return None\n"),
    # `campaign show --json` is the one surface a consumer reads the campaign and the orchestrator
    # identity from. An empty object parses fine and every key is simply missing, so a consumer
    # that defaults on absence names its session "showrunner-orchestrator" and never errors.
    ("campaign show --json's object", "cli._campaign_show_doc", "lib/showrunner/cli.py",
     r"(def _campaign_show_doc\(cfg, session, started\):\n)",
     "    return {}\ndef _neutered_campaign_show_doc(cfg, session, started):\n"),
    # The falsy coercion `show` once had in its text: "" (bound to the repo-wide campaign, on
    # purpose) collapsed into null (not bound). A consumer then reads a pinned session as loose.
    ("campaign show --json keeping \"\" apart from null", "cli._campaign_show_doc",
     "lib/showrunner/cli.py",
     r"(def _campaign_show_doc\(cfg, session, started\):\n)",
     "    _d = _orig_campaign_show_doc(cfg, session, started)\n"
     "    _d['bound'] = _d['bound'] or None\n"
     "    return _d\n"
     "def _orig_campaign_show_doc(cfg, session, started):\n"),
    # The identity REBUILT from project and campaign, which is exactly what a consumer did before
    # this field existed — right by default, wrong wherever dispatch.chat.identity or
    # chat.channel_prefix is set.
    ("campaign show --json's identity is dispatch's", "cli._campaign_show_doc",
     "lib/showrunner/cli.py",
     r"(def _campaign_show_doc\(cfg, session, started\):\n)",
     "    _d = _orig_campaign_show_doc(cfg, session, started)\n"
     "    _d['orchestrator_identity'] = '-'.join(\n"
     "        [cfg.data.get('project_name') or 'showrunner'] + ([cfg.campaign] if cfg.campaign "
     "else []) + ['orchestrator'])\n"
     "    return _d\n"
     "def _orig_campaign_show_doc(cfg, session, started):\n"),
    # `role` gone from the object: a consumer reads `you_lead`, the one lead-shaped field left,
    # as the session's lead role, which is the misread the field was added to end.
    ("campaign show --json's role", "cli._campaign_show_doc", "lib/showrunner/cli.py",
     r"(def _campaign_show_doc\(cfg, session, started\):\n)",
     "    _d = _orig_campaign_show_doc(cfg, session, started)\n"
     "    _d['role'] = None\n"
     "    return _d\n"
     "def _orig_campaign_show_doc(cfg, session, started):\n"),
    # None always is "this session holds nothing", which is what a fresh session really does
    # hold, so it can only be caught where a claim or an assignment exists.
    ("the role this session holds", "roles.held_role", "lib/showrunner/roles.py",
     r"(def held_role\(cfg, session, defs=None\):\n)",
     "    return None\ndef _neutered_held_role(cfg, session, defs=None):\n"),
    # Claims only: a recorded Crawler holds no claim, so it reads null beside `you_lead` set.
    ("the ASSIGNED role a Crawler holds", "roles.held_role", "lib/showrunner/roles.py",
     r"(def held_role\(cfg, session, defs=None\):\n)",
     "    _r = _orig_held_role(cfg, session, defs)\n"
     "    return _r if _r and _r['source'] == 'claim' else None\n"
     "def _orig_held_role(cfg, session, defs=None):\n"),
    # `lead` never true: the field then disagrees with the roster's LEAD marker.
    ("the held role's lead flag", "roles.held_role", "lib/showrunner/roles.py",
     r"(def held_role\(cfg, session, defs=None\):\n)",
     "    _r = _orig_held_role(cfg, session, defs)\n"
     "    return dict(_r, lead=False) if _r else _r\n"
     "def _orig_held_role(cfg, session, defs=None):\n"),
    # Empty lets a leading Crawler close with children still open, handing its parent a branch
    # that lacks their work — and the parent never looks inside the sub-campaign.
    ("open children refusing a lead's close", "campaign.open_children",
     "lib/showrunner/campaign.py",
     r"(def open_children\(sub, graph=None\):\n)",
     "    return []\n"),
    # Reporting success without writing: `role claim --who` says the label changed and the
    # roster keeps showing the old one.
    ("relabelling a held lock in place", "locks.Lock.relabel", "lib/showrunner/locks.py",
     r"(    def relabel\(self, who\):\n)",
     "        return True\n"),
    # PID FIRST AGAIN, the order the slot was written in before. Every field still lands and
    # every finished slot reads identically, so only a reader that looks BETWEEN two writes can
    # tell: it sees a live pid with no holder, and a waiter announces "held by ?".
    ("a slot's pid written after the fields it describes", "locks.Lock._write_owner",
     "lib/showrunner/locks.py",
     r"(    def _write_owner\(self, pid, who, session, extra=None\):\n)",
     "        for key, val in [('pid', pid), ('boot', boot_token()), ('holder', who),\n"
     "                         ('session', session or ''), ('ts', now())] + [\n"
     "                (k, v) for k, v in (extra or {}).items()\n"
     "                if k not in ('pid', 'boot', 'holder', 'session', 'ts')]:\n"
     "            with open(os.path.join(self.dir, key), 'w') as fh:\n"
     "                fh.write('%s\\n' % val)\n"
     "        return\n"),
    # THE REFUSAL HAS TO BE AUDIBLE. Returning [] here is the shape a silent drop takes: the
    # project's roles are still correctly ignored, so nothing is granted and no escalation is
    # possible — the security property survives this mutant intact. What dies is the operator's
    # ability to find out. A repo whose roles were its only roles goes from a working role
    # system to none, and `whoami`/`doctor` say nothing that distinguishes that from "roles were
    # never configured here". Refusing well and refusing invisibly look identical from inside.
    ("project roles refused OUT LOUD", "roles.ignored_project_grants", "lib/showrunner/roles.py",
     r"(def ignored_project_grants\(cfg\):\n)",
     "    return []\ndef _neutered_ignored_project_grants(cfg):\n"),
    ("locks present on disk", "locks.LockSet.on_disk", "lib/showrunner/locks.py",
     r"(    def on_disk\(self\):\n)",
     "        return []\n    def _neutered_on_disk(self):\n"),
    # NOT auto-derived as a candidate — it has one return and no "nothing" branch — and swept
    # anyway, because it is the most dangerous predicate in this repo: it decides whether `pin`
    # may DELETE its destination wholesale. Always-True turns a mistyped --dest into rm -rf on
    # somebody's directory. The derivation finds producers that can answer 'nothing'; it cannot
    # find one whose wrong answer is 'yes'.
    ("is this destination ours to delete", "pin.looks_pinned", "lib/showrunner/pin.py",
     r"(def looks_pinned\(dest\):\n)",
     "    return True\ndef _neutered_looks_pinned(dest):\n"),
    # The READ side of the stamp. Always-None means every consumer reports "no pin here" about
    # a directory that is correctly pinned — which reads as 'not configured', the reassuring
    # answer, and is the exact write-side-with-no-read-side defect this module was written to
    # avoid repeating.
    ("the pin's stamp, read back", "pin.read_pin", "lib/showrunner/pin.py",
     r"(def read_pin\(dest\):\n)",
     "    return None\ndef _neutered_read_pin(dest):\n"),
    # NOT auto-derived — both its returns are dicts, so it never answers "nothing" — and swept
    # in the REASSURING direction, which is the one that matters here. A crawler report saying
    # "something will re-check this" when nothing will is how a reader decides it is safe to
    # walk away from a fan-out. The loud direction (always 'NONE SCHEDULED') would be noticed
    # by the first person who read it; this one never would.
    ("is anything re-checking this campaign", "harness.follow_up", "lib/showrunner/harness.py",
     r"(def follow_up\(cfg\):\n)",
     "    return {'harness': None, 'last': None, 'waiting': None, 'scheduled': True, 'why': ''}\n"
     "def _neutered_follow_up(cfg):\n"),
    # NOT auto-derived (it always returns a string), and swept because the mutant is the exact
    # state this repo was in until today: `--version` printing a bare literal that has never
    # been bumped. That answered every "which build is this?" with the same six characters, and
    # proving seven consumers were stale took a file-by-file diff because of it. A regression
    # here would be invisible — the output still looks like a version string.
    # THE DIRTY FLAG on a copy's stamp. Always-False is the reassuring direction: a copy cut
    # from a working tree with uncommitted edits is presented as exactly that commit, and SRCode
    # compares it against the release and says "current" about code that is not.
    ("is the copied code its commit", "pin._payload_dirty", "lib/showrunner/pin.py",
     r"(def _payload_dirty\(source\):\n)",
     "    return False\ndef _neutered_payload_dirty(source):\n"),
    # THE PROVENANCE KIND. Always 'copy' promotes a commit somebody TYPED into one git
    # verified, and the declared/verified distinction is the whole value of the stamp.
    ("verified or declared", "pin._stamp_kind", "lib/showrunner/pin.py",
     r"(def _stamp_kind\(verified\):\n)",
     "    return 'copy'\ndef _neutered_stamp_kind(verified):\n"),
    # The READ side of the copy's stamp. Always-None is every stamped copy reporting "no commit
    # names this code" — the honest-sounding absence, about code a stamp does name.
    ("the copy's stamp, read back", "pin.read_install_stamp", "lib/showrunner/pin.py",
     r"(def read_install_stamp\(root\):\n)",
     "    return None\ndef _neutered_read_install_stamp(root):\n"),
    # The WRITE side. A no-op leaves whatever stamp an EARLIER install wrote, so a re-install
    # from a different tree goes on naming code that is no longer there.
    ("the copy's stamp, written", "pin.write_install_stamp", "lib/showrunner/pin.py",
     r"(def write_install_stamp\(dest, stamp\):\n)",
     "    return None\ndef _neutered_write_install_stamp(dest, stamp):\n"),
    # `install.sh --ref` VERIFIES the exported commit in the clone. The reassuring wrong answer
    # is the declared stamp the export's own installer already wrote: the sha the caller named,
    # unresolved, and marked as nobody having checked it.
    ("a --ref copy's stamp, verified", "pin.ref_install_stamp", "lib/showrunner/pin.py",
     r"(def ref_install_stamp\(repo, commit\):\n)",
     "    return {'kind': 'declared', 'sha': commit, 'dirty': None, 'tags': [], "
     "'branch': None, 'origin': None, 'path': repo}\n"
     "def _neutered_ref_install_stamp(repo, commit):\n"),
    ("what code is running", "pin.describe", "lib/showrunner/pin.py",
     r"(def describe\(\):\n)",
     "    return 'showrunner 0.1.0'\ndef _neutered_describe():\n"),
    ("lock guard", "locks.LockSet.guard", "lib/showrunner/locks.py",
     r"(    def guard\(self, command, session=None\):\n)",
     "        return True, ''\n    def _neutered_guard(self, command, session=None):\n"),
    ("unreadable-vs-dead pid", "util.pid_readable", "lib/showrunner/util.py",
     r"(def pid_readable\(pid\):\n)",
     "    return True\ndef _neutered_readable(pid):\n"),
    ("unignored (silent on allow)", "worktree.unignored", "lib/showrunner/worktree.py",
     r"(def unignored\(worktree, paths\):\n)",
     "    return IgnoreCheck([], [])\ndef _neutered_unignored(worktree, paths):\n"),
    ("config validate", "config.Config.validate", "lib/showrunner/config.py",
     r"(    def validate\(self\):\n)",
     "        return []\n    def _neutered_validate(self):\n"),
    # TWO BACKENDS, TWO TARGETS. One anchor matched BOTH and `count=1` neutered only the
    # first, so this producer scored as covered on the strength of mutating SqliteGraph while
    # BrGraph was never touched. The sweep now refuses an ambiguous anchor outright, which is
    # what surfaced this; the repair is to anchor each implementation separately so both are
    # actually measured rather than one standing in for the pair.
    ("stale_claims (reap's evidence, SqliteGraph)", "graph.SqliteGraph.stale_claims",
     "lib/showrunner/graph.py",
     r"(class SqliteGraph:(?:.|\n)*?    def stale_claims\(self\):\n)",
     "        return []\n    def _neutered_stale_sqlite(self):\n"),
    ("stale_claims (reap's evidence, BrGraph)", "graph.BrGraph.stale_claims",
     "lib/showrunner/graph.py",
     r"(class BrGraph:(?:.|\n)*?    def stale_claims\(self\):\n)",
     "        return []\n    def _neutered_stale_br(self):\n"),
    # A RESUME THAT LAUNCHED ENDS THE PARK. The first stub is the exact pre-fix behaviour: the
    # claim rebound to the new process and the park left standing, so a working Crawler read as
    # parked to `waiting`, `status` and `reconcile`. The `0 and` stubs keep each line parsing and
    # silence it alone: the printed line, the events.jsonl event, the graph's event, the dry
    # run's forecast. The order stub clears the park AFTER the first-turn verdict, which erases
    # the NEW park a failed first turn records.
    ("a resume that leaves the park standing", "graph.SqliteGraph.resume_claim",
     "lib/showrunner/graph.py",
     r"(class SqliteGraph:(?:.|\n)*?    def resume_claim\(self, leaf_id, pid\):\n)",
     "        return self.rebind_claim(leaf_id, pid) and None\n"
     "    def _neutered_resume_claim(self, leaf_id, pid):\n"),
    ("a resume that clears the park without saying so", "cli._resume_report",
     "lib/showrunner/cli.py",
     r"(\n\s+)(?=print\('  unparked cleared the park )", "0 and "),
    ("a resume that clears the park without its event", "cli._resume_report",
     "lib/showrunner/cli.py",
     r"(\n\s+)(?=events\.emit\(cfg, \"leaf\.unparked\", \{\"leaf\": leaf\[\"id\"\], \"claim_pid\")",
     "0 and "),
    ("a resume that clears the park off the graph's record", "graph.SqliteGraph.resume_claim",
     "lib/showrunner/graph.py",
     r"(\n\s+)(?=self\._event\(leaf_id, \"unpark\", \"resumed: )", "0 and "),
    ("a dry-run resume silent about the park", "cli._resume_report",
     "lib/showrunner/cli.py",
     r"(\n\s+)(?=print\('  park     would clear )", "0 and "),
    ("a resume that clears the first turn's new park", "cli._resume_report",
     "lib/showrunner/cli.py",
     r"(\n)(?=    return _first_turn_verdict\(g, leaf, out, park=leaf\.get\(\"status\"\) == \"in_progress\"\))",
     "    _rc = _first_turn_verdict(g, leaf, out, park=leaf.get(\"status\") == \"in_progress\")\n"
     "    if leaf.get(\"status\") == \"in_progress\":\n"
     "        g.resume_claim(leaf[\"id\"], out[\"pid\"])\n"
     "    return _rc\n"),
    # br HAS NO CLAIM LIVENESS OR PARK, and both calls come after the process is running; the
    # stub is the pre-fix state, where the method did not exist. ACCEPTED AS THIN at 2 each,
    # declared rather than inflated: the one rule is "do not raise", seen once end to end (the
    # verb exits 0 with no traceback) and once directly (the method answers None), and a no-op
    # has no third behaviour to assert.
    ("br: spawn --launch crashing after the launch", "graph.BrGraph.rebind_claim",
     "lib/showrunner/graph.py",
     r"(class BrGraph:(?:.|\n)*?    def rebind_claim\(self, leaf_id, pid\):\n)",
     "        raise AttributeError(\"'BrGraph' object has no attribute 'rebind_claim'\")\n"
     "    def _neutered_br_rebind(self, leaf_id, pid):\n"),
    ("br: resume crashing after the launch", "graph.BrGraph.resume_claim",
     "lib/showrunner/graph.py",
     r"(class BrGraph:(?:.|\n)*?    def resume_claim\(self, leaf_id, pid\):\n)",
     "        raise AttributeError(\"'BrGraph' object has no attribute 'resume_claim'\")\n"
     "    def _neutered_br_resume(self, leaf_id, pid):\n"),
    # REAP KEEPS A PARKED CLAIM, the lapsed watcher park included. Without the skip, an exited
    # Crawler on a lapsed park has its claim released by `reap --apply`, so the told-once remedy
    # (`showrunner resume`) has nothing left to resume.
    ("reap releasing a parked claim", "graph.SqliteGraph.stale_claims",
     "lib/showrunner/graph.py",
     r"(class SqliteGraph:(?:.|\n)*?    def stale_claims\(self\):(?:.|\n)*?            if )(?=leaf\.get\(\"parked\"\):)",
     "False and "),
    ("what a park waited on, said as nothing", "graph.park_watch_text",
     "lib/showrunner/graph.py",
     r"(def park_watch_text\(watch\):\n)",
     "    return \"\"\ndef _neutered_park_watch_text(watch):\n"),
    ("a stored park watcher read as none", "graph.park_watch_text",
     "lib/showrunner/graph.py",
     r"(def park_watch_text\(watch\):\n(?:.|\n)*?\"\"\"\n)",
     "    watch = watch if isinstance(watch, dict) else {}\n"),
    ("stop gate", "gates.stop_gate", "lib/showrunner/gates.py",
     r"(def stop_gate\(cfg, graph, leaf_id=None, tree=None, jobs=None\):\n)",
     "    return True, 'stop OK'\n"
     "def _neutered_stop_gate(cfg, graph, leaf_id=None, tree=None, jobs=None):\n"),
    ("a refusal naming the caller's own running job", "gates.stop_gate",
     "lib/showrunner/gates.py",
     r"(def stop_gate\(cfg, graph, leaf_id=None, tree=None, jobs=None\):\n)",
     "    jobs = None\n"),
    ("the session's own jobs at a refusal", "campaign.jobs_before",
     "lib/showrunner/campaign.py",
     r"(def jobs_before\(pid, until\):\n)",
     "    return []\ndef _neutered_jobs_before(pid, until):\n"),
    ("no-new-failures comparison", "gates.compare_to_baseline", "lib/showrunner/gates.py",
     r"(def compare_to_baseline\(cfg, current, baseline\):\n)",
     "    return True, []\ndef _neutered_compare(cfg, current, baseline):\n"),
    ("chat tool path from CONFIG", "dispatch.chat_path", "lib/showrunner/dispatch.py",
     r"(def chat_path\(cfg, key\):\n)",
     "    return None\ndef _neutered_chat_path(cfg, key):\n"),
    # Answering "could not tell" always: doctor warns where it should say ok or ERROR, and spawn
    # launches with a config that names another project's llm_chat -- the reported state.
    ("which llm_chat the project's hooks run", "dispatch.project_chat_bin",
     "lib/showrunner/dispatch.py",
     r"(def project_chat_bin\(root\):\n)",
     "    return None, 'neutered'\ndef _neutered_project_chat_bin(root):\n"),
    # Answering ([], []) always is the world before the check: doctor says nothing beyond "the
    # path resolves" and spawn puts a mismatched copy in every brief and worktree.
    ("chat cli vs the project's own hooks", "dispatch.chat_mismatch",
     "lib/showrunner/dispatch.py",
     r"(def chat_mismatch\(cfg\):\n)",
     "    return [], []\ndef _neutered_chat_mismatch(cfg):\n"),
    # Answering None always: a cli and installer from two checkouts pass as "could not tell".
    ("which checkout a chat path is in", "dispatch._checkout_of", "lib/showrunner/dispatch.py",
     r"(def _checkout_of\(path\):\n)",
     "    return None\ndef _neutered_checkout_of(path):\n"),
    ("spin-down on close", "campaign.finish", "lib/showrunner/campaign.py",
     r"(def finish\(cfg, leaf_id, why=\"leaf closed\", outcome=None, reason=None\):\n)",
     "    return []\ndef _neutered_finish(cfg, leaf_id, why=\"x\", outcome=None, reason=None):\n"),
    ("lingering process detection", "dispatch.lingering", "lib/showrunner/dispatch.py",
     r"(def lingering\(entry, grace=LINGER_GRACE_SECONDS\):\n)",
     "    return None\ndef _neutered_lingering(entry, grace=LINGER_GRACE_SECONDS):\n"),
    ("session health beside liveness", "dispatch.session_health", "lib/showrunner/dispatch.py",
     r"(def session_health\(cfg, entry\):\n)",
     "    return None\ndef _neutered_health(cfg, entry):\n"),
    # A Crawler that dies on its first turn: each producer answers "nothing wrong" in turn.
    ("first-turn watch after launch", "dispatch.confirm_first_turn", "lib/showrunner/dispatch.py",
     r"(def confirm_first_turn\(cfg, crawler, proc, log, offset, seconds=None\):\n)",
     "    return {\"outcome\": \"pending\", \"rc\": None, \"error\": None, \"waited\": 0}\n"
     "def _neutered_confirm(cfg, crawler, proc, log, offset, seconds=None):\n"),
    ("error line in a session log", "dispatch.last_error_line", "lib/showrunner/dispatch.py",
     r"(def last_error_line\(text\):\n)",
     "    return None\ndef _neutered_last_error(text):\n"),
    ("a Crawler's last logged error", "dispatch.log_error", "lib/showrunner/dispatch.py",
     r"(def log_error\(cfg, entry\):\n)",
     "    return None\ndef _neutered_log_error(cfg, entry):\n"),
    ("dead holder of a claimed leaf", "campaign.is_dead_holder", "lib/showrunner/campaign.py",
     r"(def is_dead_holder\(entry, leaf_status, parked, park_lapsed\):\n)",
     "    return False\ndef _neutered_dead_holder(entry, leaf_status, parked, park_lapsed):\n"),
    # A LAPSED WATCHER PARK ACCOUNTS FOR NOBODY. Each mutant restores "every park excludes" at
    # one link: the rule, the two callers that feed it the lapse, the exited entry's watcher,
    # and status's tag. `0 * park_lapsed` is "", so the rule reads `not parked` again.
    ("a lapsed park does not excuse a dead holder", "campaign.is_dead_holder",
     "lib/showrunner/campaign.py",
     r"(                and not \(parked and not )(?=park_lapsed\))",
     "0 * "),
    ("dead holders for status", "campaign.dead_holders", "lib/showrunner/campaign.py",
     r"(def dead_holders\(cfg, leaves\):\n)",
     "    return {}\ndef _neutered_dead_holders(cfg, leaves):\n"),
    ("status reads a lapsed park as a dead holder", "campaign.dead_holders",
     "lib/showrunner/campaign.py",
     r"(leaf\.get\(\"parked\"\),\n\s+)(?=crawler_watch_lapsed\(leaf\))",
     "\"\" if True else "),
    ("reconcile reads a lapsed park as a dead holder", "campaign._dead_holder",
     "lib/showrunner/campaign.py",
     r"(f\.get\(\"parked\"\),\n\s+)(?=f\.get\(\"park_lapsed\"\))",
     "\"\" if True else "),
    ("an exited Crawler names the dead watcher", "campaign.waiting",
     "lib/showrunner/campaign.py",
     r"(\"why\": _d\[\"summary\"\] \+ \()(?=\"; \" \+ lapsed)",
     "\"\" if True else "),
    ("an exited Crawler carries the dead watcher", "campaign.waiting",
     "lib/showrunner/campaign.py",
     r"(\"watcher\": )(?=watch if lapsed else None,\n\s+\"remedy\")",
     "None if True else "),
    ("status tags a dead holder exited before parked", "cli.cmd_status",
     "lib/showrunner/cli.py",
     r"(        tag = \()(?=\"exited\" if d else)",
     "\"parked\" if leaf.get(\"parked\") else "),
    # EXITED WITHOUT CLOSING (#125). Each producer is witnessed by the exit group's message,
    # ring or status line; each restraint by a case that would tell twice were it gone.
    ("a dead holder found by reconcile", "campaign._dead_holder", "lib/showrunner/campaign.py",
     r"(def _dead_holder\(cfg, entry, f, latest\):\n)",
     "    return None\ndef _neutered__dead_holder(cfg, entry, f, latest):\n"),
    ("one exit is one key (pid start time)", "campaign.exit_key", "lib/showrunner/campaign.py",
     r"(def exit_key\(entry\):\n)",
     "    return \"exited|%s|%s\" % (entry.get(\"crawler\"), entry.get(\"pid\"))\n"
     "def _neutered_exit_key(entry):\n"),
    ("waiting lists an exited Crawler", "campaign.waiting", "lib/showrunner/campaign.py",
     r"(        elif )(?=f\.get\(\"dead_holder\"\):)",
     "False and "),
    ("how a Crawler's last run ended", "dispatch.exit_result", "lib/showrunner/dispatch.py",
     r"(def exit_result\(cfg, entry\):\n)",
     "    return {\"terminal_reason\": None, \"result\": None, \"is_error\": None, "
     "\"retryable\": False, \"source\": \"no result line\"}\ndef _neutered_exit_result(cfg, entry):\n"),
    ("an api_error result line is retryable", "dispatch.exit_result",
     "lib/showrunner/dispatch.py",
     r"(                \"retryable\": )(?=reason in RETRYABLE_REASONS)",
     "False and "),
    ("an API Error line is retryable", "dispatch.exit_result", "lib/showrunner/dispatch.py",
     r"(                \"retryable\": )(?=err\.lstrip\(\))",
     "False and "),
    ("one line for how a run ended", "dispatch.exit_summary", "lib/showrunner/dispatch.py",
     r"(def exit_summary\(ended\):\n)",
     "    return \"no result line\"\ndef _neutered_exit_summary(ended):\n"),
    ("the exit's room message", "dispatch.announce_exited", "lib/showrunner/dispatch.py",
     r"(def announce_exited\(cfg, entry, ended\):\n)",
     "    return False, None\ndef _neutered_announce_exited(cfg, entry, ended):\n"),
    ("the waker judges an exited Crawler", "crawlerwaker.judge",
     "lib/showrunner/crawlerwaker.py",
     r"(        if )(?=x\.get\(\"key\"\) and x\[\"key\"\] not in rung:)",
     "False and "),
    ("an exit already told is not told again", "crawlerwaker.judge",
     "lib/showrunner/crawlerwaker.py",
     r"(        if x\.get\(\"key\"\) and )(?=x\[\"key\"\] not in rung:)",
     "True or "),
    ("a first look judges an exit before it", "crawlerwaker._exit_candidate",
     "lib/showrunner/crawlerwaker.py", r"(def _exit_candidate\(entry, alive\):\n)",
     "    return False\ndef _neutered_exit_candidate(entry, alive):\n"),
    ("an exit is told in its room", "crawlerwaker._announce",
     "lib/showrunner/crawlerwaker.py", r"(def _announce\(cfg, data, ring\):\n)",
     "    return ring\ndef _neutered_announce(cfg, data, ring):\n"),
    ("a failed room post still rings", "crawlerwaker._announce",
     "lib/showrunner/crawlerwaker.py", r"(            if )(?=ok:\n                continue)",
     "True or "),
    ("first-turn verdict parks and exits 2", "cli._first_turn_verdict", "lib/showrunner/cli.py",
     r"(def _first_turn_verdict\(g, leaf, out, park=True\):\n)",
     "    return 0\ndef _neutered_first_turn_verdict(g, leaf, out, park=True):\n"),
    ("alias-vs-full model agreement", "dispatch.models_agree", "lib/showrunner/dispatch.py",
     r"(def models_agree\(declared, observed\):\n)",
     "    return False\ndef _neutered_agree(declared, observed):\n"),
    ("the Crawler's chat channel", "dispatch.channel_for", "lib/showrunner/dispatch.py",
     r"(def channel_for\(cfg, record\):\n)",
     "    return None\ndef _neutered_channel_for(cfg, record):\n"),
    ("the model game_loop OBSERVED", "dispatch.observed_models", "lib/showrunner/dispatch.py",
     r"(def observed_models\(cfg, entry\):\n)",
     "    return None\ndef _neutered_observed(cfg, entry):\n"),
    ("lane routing", "lanes.route", "lib/showrunner/lanes.py",
     r"(def route\(cfg, leaf\):\n)",
     "    return Decision({'leaf': leaf['id'], 'title': '', 'lane': 'headless',\n"
     "                     'resource': None, 'rule': None, 'why': '', 'matched': True,\n"
     "                     'ts': 0})\ndef _neutered_route(cfg, leaf):\n"),
    ("collision prediction", "collide.plan_waves", "lib/showrunner/collide.py",
     r"(def plan_waves\(cfg, leaves, files=None, population=None\):\n)",
     "    return [[l['id'] for l in leaves]], {l['id']: {'paths': set(), 'exclusive': set(),\n"
     "            'shared': set(), 'symbols': set(), 'basis': '', 'estimable': True}\n"
     "            for l in leaves}, []\ndef _neutered_plan(cfg, leaves, files=None, population=None):\n"),
    # ACCEPTED AS THIN, declared rather than inflated. The integrate-refusal test STUBS
    # check_tree deliberately, to isolate integrate's decision from the detector's — so the
    # sweep correctly gives it no credit here. The two assertions that do cover it exercise
    # the real function against a fixture harness. Padding this number by un-stubbing a test
    # that is right to stub would be gaming the metric, which is the same rounding-up the
    # sweep exists to catch.
    # The mutant returns the CURRENT arity on purpose. When check_tree grew a third element the
    # old two-tuple mutant started raising instead of lying, and a mutant that crashes is caught
    # by every test that merely touches the call — so the sweep would still have scored this
    # green while no longer testing the thing it names. A neutered producer has to be plausible
    # to be evidence: it must report the reassuring answer, not fail to report at all.
    ("harness drift check", "harness.check_tree", "lib/showrunner/harness.py",
     r"(def check_tree\(cfg, worktree_path\):\n)",
     "    return 'clean', '', False\ndef _neutered_check_tree(cfg, worktree_path):\n"),
    # Neutered, spawn writes no scratch write root and says nothing: a Crawler's nested repo in
    # its own scratch is refused again, which is the report this exists to end.
    ("scratch write root provisioning", "harness.provision_scratch_root",
     "lib/showrunner/harness.py",
     r"(def provision_scratch_root\(worktree_path, scratch, main_root=None\):\n)",
     "    return None, None\ndef _neutered_provision_scratch_root(worktree_path, scratch, "
     "main_root=None):\n"),
    # Neutered toward the reassuring answer, ANY config.local.json drift reads as clean: the
    # check silenced wholesale, which is exactly what the excuse must stay narrower than.
    ("scratch-only drift excuse", "harness.local_drift_is_scratch_only",
     "lib/showrunner/harness.py",
     r"(def local_drift_is_scratch_only\(cfg, worktree_path\):\n)",
     "    return True\ndef _neutered_local_drift_is_scratch_only(cfg, worktree_path):\n"),
    # The same excuse judged from game_loop's own key list, which is the path a current game_loop
    # takes. Stubbed toward the reassuring answer, every config.local.json drift reads clean.
    ("scratch key list match", "harness.keys_say_scratch_only", "lib/showrunner/harness.py",
     r"(def keys_say_scratch_only\(cfg, worktree_path, keys\):\n)",
     "    return True\ndef _neutered_keys_say_scratch_only(cfg, worktree_path, keys):\n"),
    # NOT STUBS, each one narrowing the match lets through, spliced after its anchor. Membership
    # for "exactly": a second root beside ours, a grant nobody made, reads as spawn's.
    ("scratch key list: only_here exactly ours", "harness.keys_say_scratch_only",
     "lib/showrunner/harness.py",
     r"(            if set\(v\) == \{\"only_here\", \"only_there\"\}:\n)",
     '                v = dict(v, only_here=[ours]) if ours in v["only_here"] else v\n'),
    # Any other key accepted: a tree that ADDED an mcp_* grant beside our entry reads clean.
    ("scratch key list: other keys must be main's", "harness.keys_say_scratch_only",
     "lib/showrunner/harness.py",
     r"(    for k, v in keys.items\(\):\n)",
     "        if k != WRITE_ROOTS_KEY:\n            continue\n"),
    # #123. The repo check widened: an allowance naming any repo is seeded, so a Crawler gets
    # standing PR writes on a repository the campaign is not about.
    ("standing writes: only the campaign's own repo", "harness.crawler_standing_allowance",
     "lib/showrunner/harness.py",
     r"(    other = \[r for r in value if not isinstance\(r, str\) or r.lower\(\) != own.lower\(\)\]\n)",
     "    other = []\n"),
    # Neutered, spawn seeds nothing and says nothing: the Crawler is back to the authorize hatch.
    ("standing writes seeding", "harness.provision_standing_writes", "lib/showrunner/harness.py",
     r"(def provision_standing_writes\(worktree_path, allowance\):\n)",
     "    return None, None\ndef _neutered_provision_standing_writes(worktree_path, allowance):\n"),
    # game_loop's verdict replaced by "no errors": a verb it never lets stand is seeded anyway.
    ("standing writes: game_loop's verb verdict", "harness._gh_policy_errors",
     "lib/showrunner/harness.py",
     r"(def _gh_policy_errors\(cfg, allowance\):\n)",
     "    return [], None\ndef _neutered_gh_policy_errors(cfg, allowance):\n"),
    # Any gh_standing_writes in a tree excused: a Crawler that widened its own grant reads clean.
    ("scratch key list: gh grant must be spawn's", "harness.keys_say_scratch_only",
     "lib/showrunner/harness.py",
     r"(            if v\[\"here\"\] != _seeded_standing\(cfg\):\n)",
     "                continue\n"),
    # The script check dropped: on a game_loop older than df5eed5, a drifted harness script next
    # to the scratch entry came back notes-drifted, and the excuse turned it into clean.
    ("scratch key list: a drifted script is never excused", "harness._excuse_scratch_root",
     "lib/showrunner/harness.py",
     r"(    code_drift = \(payload.get\(\"code\"\) or \{\}\).get\(\"drifted\"\) or \[\]\n)",
     "    code_drift = []\n"),
    # All four below were invisible until the candidate scan learned that `return None, ""` is
    # the same report as `return None`. Two are new; two have been in this file since the
    # harness contract was written, uncovered AND unlisted, which is the exact defect this tool
    # exists to find, in the tool.
    # `return False` is how emit reports a journal it could not write. Neutered, every event
    # silently vanishes and a viewer shows a busy campaign as idle — the exact failure the
    # module exists to make loud, so it owes a sweep rather than an exclusion.
    # `(None, None)` is "no cursor given, no error" — so neutered, EVERY cursor reads as absent
    # and a cross-instance one resumes from the start of the wrong campaign in silence. That is
    # the whole failure the cursor exists to prevent, which is why it owes a sweep.
    ("cursor scoping (whose seq is this?)", "events.parse_cursor", "lib/showrunner/events.py",
     r"(def parse_cursor\(cfg, raw\):\n)",
     "    return None, None\ndef _neutered_parse_cursor(cfg, raw):\n"),
    # `return None` is "this crawler has no previous transition". Neutered, EVERY poll looks
    # like a first sighting, so `crawler.blocked` is re-emitted on every reconcile and a viewer
    # drowns in identical lines — the edge detection silently becoming state reporting.
    ("transition edge detection", "events.latest", "lib/showrunner/events.py",
     r"(def latest\(cfg, kinds, field, value, tail_bytes=64 \* 1024\):\n)",
     "    return None\ndef _neutered_latest(cfg, kinds, field, value, tail_bytes=0):\n"),
    ("the event journal", "events.emit", "lib/showrunner/events.py",
     r"(def emit\(cfg, kind, fields=None\):\n)",
     "    return False\ndef _neutered_emit(cfg, kind, fields=None):\n"),
    ("blocked-vs-working (a refused turn-end)", "harness.stop_gate", "lib/showrunner/harness.py",
     r"(def stop_gate\(cfg, worktree_path, session, seen=None\):\n)",
     "    return None, ''\ndef _neutered_stop_gate(cfg, worktree_path, session, seen=None):\n"),
    # [] is "this Crawler holds no dead locks" — what a broken matcher says too, and then resume
    # leaves the lock STALE for a lead to clear by hand, which is the report it exists for (#108).
    ("a resumed Crawler's own dead locks", "locks.LockSet.stale_held_by",
     "lib/showrunner/locks.py",
     r"(    def stale_held_by\(self, names\):\n)",
     "        return []\n    def _neutered_stale_held_by(self, names):\n"),
    # Returning at once is "this child id belongs to nobody", which is also what a check that
    # never looks says — and then a Crawler launches wearing its orchestrator's identity (#109).
    ("a borrowed Crawler session id", "cli._child_session_check",
     "lib/showrunner/cli.py",
     r"(def _child_session_check\(cfg, child, caller, rehearsing=False\):\n)",
     "    return\ndef _neutered_child_session_check(cfg, child, caller, rehearsing=False):\n"),
    # (False, ...) is "could not post", which is also what a spin-down that never told anyone
    # looks like — and then an orchestrator waits idle for a leaf that already closed.
    ("telling the orchestrator a leaf closed", "dispatch.announce_finished",
     "lib/showrunner/dispatch.py",
     r"(def announce_finished\(cfg, entry, outcome, reason=None\):\n)",
     "    return False, 'neutered'\ndef _neutered_announce_finished(cfg, entry, outcome, reason=None):\n"),
    # The last flag only is argparse's own answer for a non-append --path, and the reported shape:
    # a leaf re-scoped to its last path, whose Crawler is then denied every other write.
    ("every --path a leaf is given", "cli._path_args",
     "lib/showrunner/cli.py",
     r"(def _path_args\(values\):\n)",
     "    return (values or [])[-1:]\ndef _neutered_path_args(values):\n"),
    # None is "the harness gave no refusal time", and the gate then measures from when showrunner
    # noticed — so a neutered reader silently restores the false-inert window it exists to close.
    ("refusal time (when the harness blocked)", "harness._earliest_block",
     "lib/showrunner/harness.py",
     r"(def _earliest_block\(attachments\):\n)",
     "    return None\ndef _neutered_earliest_block(attachments):\n"),
    # An empty list is "no inject path conflicts with the harness" — the reassuring answer, and
    # the one a broken detector also gives. Neutered, doctor goes quiet and every spawn goes back
    # to aborting with a message blaming the harness for a config conflict (#22).
    # THE rule, shared by both callers — `worktree.inject` refuses an entry as it materialises
    # and `doctor` reports it from the config. Written twice it would be two rules that agree
    # today, and the quieter one wins when they drift. Sweeping the predicate covers both;
    # `inject_conflicts` above it is now a loop and is excluded as reporting.
    ("inject-vs-harness rule", "harness.owns_path", "lib/showrunner/harness.py",
     r"(def owns_path\(cfg, path\):\n)",
     "    return None\ndef _neutered_owns_path(cfg, path):\n"),
    # An empty list is "nothing is stacking" — the reassuring answer, and the one a broken
    # detector also gives. Neutered, status and snapshot both go quiet and the condition returns
    # to being invisible by construction, which is the whole of #29.
    # It returns a populated dict, so the candidate scan (which looks for producers that report
    # NOTHING) never sees it — and an empty `overlaps` list is exactly the reassuring answer.
    # Swept explicitly rather than left outside the denominator on a technicality.
    ("cross-branch overlap", "collide.overlap", "lib/showrunner/collide.py",
     r"(def overlap\(cfg, branches, base=None\):\n)",
     "    return {'base': '', 'branches': {}, 'overlaps': [], 'unresolvable': []}\n"
     "def _neutered_overlap(cfg, branches, base=None):\n"),
    ("lingering processes, surfaced", "campaign.lingering_crawlers", "lib/showrunner/campaign.py",
     r"(def lingering_crawlers\(cfg\):\n)",
     "    return []\ndef _neutered_lingering_crawlers(cfg):\n"),
    ("the unarmed watchdog", "harness.waiting_probe", "lib/showrunner/harness.py",
     r"(def waiting_probe\(cfg, dirname\):\n)",
     "    return None, ''\ndef _neutered_waiting_probe(cfg, dirname):\n"),
    ("the harness answering its contract", "harness._verify_with_harness",
     "lib/showrunner/harness.py",
     r"(def _verify_with_harness\(worktree_path, dirname\):\n)",
     "    return None, None\ndef _neutered_verify_with(worktree_path, dirname):\n"),
    ("the porcelain read itself", "harness._porcelain", "lib/showrunner/harness.py",
     r"(def _porcelain\(binary, verb\):\n)",
     "    return None, None\ndef _neutered_porcelain(binary, verb):\n"),
    # Added by applying the RECENCY lens: the most recently argued producer is the one with
    # the least behind it, because the argument is fresh and feels like evidence.
    # #126. The fixed string restored EXACTLY: every plain park reads "at a usage limit",
    # whatever it recorded — a failed first turn included. Silent because a park that really
    # was a usage limit reads correctly either way.
    ("waiting's why for a plain park (#126)", "campaign.waiting", "lib/showrunner/campaign.py",
     r'(                           )(?="parked — %s" % park_why\(f\.get\("park_reason"\)\)\}\))',
     '"parked at a usage limit — not dead, and its claim survives" if True else '),
    ("what a plain park says about itself (#126)", "campaign.park_why",
     "lib/showrunner/campaign.py",
     r"(def park_why\(reason\):\n)",
     "    return \"at a usage limit — not dead, and its claim survives\"\n"
     "def _neutered_park_why(reason):\n"),
    ("waiting (orchestrator liveness)", "campaign.waiting", "lib/showrunner/campaign.py",
     r'(def waiting\(cfg, graph, base="HEAD", record=True\):\n)',
     "    return False, {'waiting': False, 'live_crawlers': [], 'parked_crawlers': [],\n"
     "                   'blocked_crawlers': [], 'stalled_crawlers': [], 'exited_crawlers': [],\n"
     "                   'parked_leads': [], 'unwatched_leads': [], 'basis': ''}\n"
     "def _neutered_waiting(cfg, graph, base='HEAD', record=True):\n"),
    # Answering "does not count" always puts back #114 exactly: a lead waiting on an external
    # event with a live watcher reads as not waiting, and the watchdog rings it every 300 s. It
    # is silent because "not waiting" is also the right answer for every unwatched lead park.
    ("a lead park's watcher (#114)", "campaign.watcher_alive", "lib/showrunner/campaign.py",
     r"(def watcher_alive\(watch, claim_pid=None\):\n)",
     "    return False, ''\ndef _neutered_watcher_alive(watch, claim_pid=None):\n"),
    # #121. A lapse that never fires puts the issue's danger back: a Crawler parked on a waiter
    # that died reads as parked forever, and nothing rings. Silent because "not lapsed" is also
    # the right answer for every live watcher and every park without one.
    ("a Crawler's watcher park lapsing (#121)", "campaign.crawler_watch_lapsed",
     "lib/showrunner/campaign.py",
     r"(def crawler_watch_lapsed\(leaf\):\n)",
     "    return ''\ndef _neutered_crawler_watch_lapsed(leaf):\n"),
    # THE OTHER DIRECTION: every watcher park lapsed, so a Crawler waiting correctly on a live
    # waiter is called inert again, which is #121 as filed.
    ("a Crawler's live watcher counting (#121)", "campaign.crawler_watch_lapsed",
     "lib/showrunner/campaign.py",
     r"(def crawler_watch_lapsed\(leaf\):\n)",
     "    return 'lapsed' if park_watch(leaf) else ''\n"
     "def _neutered_crawler_watch_lapsed(leaf):\n"),
    # ONE RULE FOR EVERY SURFACE THAT PRINTS A PARK. Never lapsed: `status`, `plan`, the overlap
    # refusal and the JSON call a live Crawler on a dead watcher parked, and the stop gate
    # excuses it. Lapsed for every park: a lead's own dead-watcher park is called lapsed too.
    ("a printed park lapsing", "campaign.park_lapsed", "lib/showrunner/campaign.py",
     r"(def park_lapsed\(leaf, crawler_leaves\):\n)",
     "    return ''\ndef _neutered_park_lapsed(leaf, crawler_leaves):\n"),
    ("a lead's park is never lapsed", "campaign.park_lapsed", "lib/showrunner/campaign.py",
     r"(def park_lapsed\(leaf, crawler_leaves\):\n)",
     "    return crawler_watch_lapsed(leaf) if (leaf or {}).get('parked') else ''\n"
     "def _neutered_park_lapsed(leaf, crawler_leaves):\n"),
    ("the leaves a Crawler record names", "campaign.crawler_leaf_ids", "lib/showrunner/campaign.py",
     r"(def crawler_leaf_ids\(cfg\):\n)",
     "    return set()\ndef _neutered_crawler_leaf_ids(cfg):\n"),
    # EACH SURFACE ASKS IT. One line each, so a surface that stops asking is caught on its own.
    ("status: the lapsed tag", "cli.cmd_status", "lib/showrunner/cli.py",
     r'(        lapsed = )"" if d else campaign\.park_lapsed\(leaf, crawler_leaves\)\n',
     '""\n'),
    ("status: the lapse line", "cli.cmd_status", "lib/showrunner/cli.py",
     r'(        if lapsed:\n)            print\("        park lapsed: %s" % lapsed\)\n',
     "            pass\n"),
    ("status/snapshot json: park_lapsed", "cli._in_progress_rows", "lib/showrunner/cli.py",
     r'(             "park_lapsed": )campaign\.park_lapsed\(x, crawler_leaves\)\}',
     '""}'),
    ("plan: PARK LAPSED", "cli.cmd_plan", "lib/showrunner/cli.py",
     r'(                     )" \(PARK LAPSED\)" if campaign\.park_lapsed\(leaf, crawler_leaves\)\n'
     r'                     else ',
     '"" if False else '),
    ("overlap: the lapse is computed", "collide.live_conflicts", "lib/showrunner/collide.py",
     r'(            "park_lapsed": )campaign\.park_lapsed\(other, crawler_leaves\),\n',
     '"",\n'),
    ("overlap: PARK LAPSED", "cli._live_collision_check", "lib/showrunner/cli.py",
     r'(                     % \(c\["leaf"\], who, )", PARK LAPSED" if c\.get\("park_lapsed"\)\n'
     r'                        else ',
     '"" if False else '),
    ("stop gate: asks park_lapsed", "gates.stop_gate", "lib/showrunner/gates.py",
     r'(            why = )campaign\.park_lapsed\(x, crawler_leaves\)\n',
     '""\n'),
    ("first turn: resume alone", "cli._first_turn_verdict", "lib/showrunner/cli.py",
     r'(            eprint\("%sPARKED %s%s — fix what the line above names, then )`showrunner resume %s`\. "\n'
     r'                   "The worktree is kept\." % \(YEL, leaf\["id"\], OFF, leaf\["id"\]\)\)\n',
     '`showrunner unpark %s` "\n                   "and `showrunner resume %s`. The worktree is kept."'
     ' % (YEL, leaf["id"], OFF, leaf["id"], leaf["id"]))\n'),
    # Reading no watcher off any leaf: both gates fall back to the plain-park excuse, so a dead
    # waiter is never noticed.
    ("a parked leaf's recorded watcher (#121)", "campaign.park_watch", "lib/showrunner/campaign.py",
     r"(def park_watch\(leaf\):\n)",
     "    return None\ndef _neutered_park_watch(leaf):\n"),
    # THE CRAWLER'S OWN GATE, separately from `waiting`: skipping its lapse check lets a Crawler
    # whose waiter died end its turn with nothing left to wake it.
    ("a Crawler's own gate judging its watcher (#121)", "gates.stop_gate", "lib/showrunner/gates.py",
     r"(    lapsed = \{\}\n    if )(?=any\(x\.get\(\"parked\"\))",
     "False and "),
    # The waker's key without the watcher: a Crawler's second dead waiter reads as a block
    # already rung, and the waker stays quiet for every lapse after the first.
    ("a dead watcher's own waker key (#121b)", "crawlerwaker.judge",
     "lib/showrunner/crawlerwaker.py",
     r"(        if )(?=b\.get\(\"refused_at\"\) is None and b\.get\(\"watcher\"\):)",
     "False and "),
    # #115. A parser that refuses nothing lets a lead silence the watchdog for a week with
    # `--until 7d`, or for any span at all with a bare "2" read whichever way it lands. Silent
    # because every accepted deadline also parses.
    ("park --until's bounded parse (#115)", "campaign.parse_until", "lib/showrunner/campaign.py",
     r"(def parse_until\(spec, max_sec, at=None\):\n)",
     "    return int((time.time() if at is None else at) + 60)\n"
     "def _neutered_parse_until(spec, max_sec, at=None):\n"),
    # Answering "does not count" always puts back #115 itself: a lead on a scheduled slot reads
    # as not waiting and the watchdog rings until the slot fires.
    ("a lead park's deadline (#115)", "campaign.lead_park_counts", "lib/showrunner/campaign.py",
     r"(def lead_park_counts\(watch, claim_pid=None, at=None\):\n)",
     "    return False, ''\ndef _neutered_lead_park_counts(watch, claim_pid=None, at=None):\n"),
    # THE OTHER DIRECTION: "either" instead of "both". A future deadline then masks a dead
    # watcher, which is the one case where the watcher dying is the news.
    ("a lead park's deadline AND watcher (#115)", "campaign.lead_park_counts",
     "lib/showrunner/campaign.py",
     r"(def lead_park_counts\(watch, claim_pid=None, at=None\):\n)",
     "    w = watch or {}\n"
     "    if w.get('until') is not None and (time.time() if at is None else at) < float(w['until']):\n"
     "        return True, 'left'\n"
     "    return watcher_alive(w, claim_pid)\n"
     "def _neutered_lead_park_counts(watch, claim_pid=None, at=None):\n"),
    # THE REPORT VERBS' RESTRAINT. Both are asserted by observing that nothing changed, which
    # is what a broken producer also yields -- so each mutant puts the old write back. Opening
    # the graph read-write again must turn the byte-identical tree red; answering "appendable"
    # for everything must turn doctor's CANNOT BE WRITTEN case red.
    ("a report verb's graph, opened without writing", "graph.SqliteGraph._open_readonly",
     "lib/showrunner/graph.py",
     r"(    @staticmethod\n    def _open_readonly\(path\):\n)",
     "        os.makedirs(os.path.dirname(path), exist_ok=True)\n"
     "        db = sqlite3.connect(path)\n"
     "        db.execute('PRAGMA journal_mode=WAL')\n"
     "        db.executescript(SCHEMA)\n"
     "        return db\n"
     "    @staticmethod\n    def _neutered_open_readonly(path):\n"),
    ("doctor's journal writability, asked without writing", "cli._check_appendable",
     "lib/showrunner/cli.py",
     r"(def _check_appendable\(path\):\n)",
     "    return None\ndef _neutered_check_appendable(path):\n"),
    # Both added by the derived candidate scan rather than by me noticing them.
    ("claim --next (fleet work division)", "graph.SqliteGraph.claim_next", "lib/showrunner/graph.py",
     r"(    def claim_next\(self, actor, pid=None, tree=None, session=None, prefer=None\):\n)",
     "        return None\n    def _neutered_claim_next(self, actor, pid=None, tree=None,\n"
     "                                 session=None, prefer=None):\n"),
    ("campaign reconcile (resume)", "campaign.reconcile", "lib/showrunner/campaign.py",
     # WIDENED TO THE PARAMETER LIST, not pinned to a signature: this anchor went stale the
     # moment `deep=` was added, and a stale anchor is a target that silently measures nothing.
     r'(def reconcile\([^)]*\):\n)',
     "    return []\ndef _neutered_reconcile(cfg, graph, base='HEAD', deep=True):\n"),
    ("shared-state audit", "worktree.audit_shared", "lib/showrunner/worktree.py",
     r"(def audit_shared\(cfg\):\n)",
     "    return []\ndef _neutered_audit(cfg):\n"),
    # [] is a guide that lists no verbs, and a consumer that falls back to `--help` when the guide
    # says nothing would read that as "this tool has no guide" rather than as a broken one.
    ("the guide's entries", "cli.guide_entries", "lib/showrunner/cli.py",
     r"(def guide_entries\(parser\):\n)",
     "    return []\ndef _neutered_guide_entries(parser):\n"),
    ("every verb the guide walks", "cli._verb_nodes", "lib/showrunner/cli.py",
     r"(def _verb_nodes\(parser\):\n)",
     "    return []\ndef _neutered_verb_nodes(parser):\n"),
    # [] is a verb that takes no flags, which is the honest answer for `doctor` and so is exactly
    # the answer a reader would not question for any other verb.
    ("a verb's flags in the guide", "cli._guide_flags", "lib/showrunner/cli.py",
     r"(def _guide_flags\(node\):\n)",
     "    return []\ndef _neutered_guide_flags(node):\n"),
    # [] is an index with no verbs, which a session reads as a tool with nothing to offer.
    ("the tools index", "cli.guide_index", "lib/showrunner/cli.py",
     r"(def guide_index\(role=None, sr=\"showrunner\"\):\n)",
     "    return []\ndef _neutered_guide_index(role=None, sr='showrunner'):\n"),
    # [] is whoami printing no index at all, which is the silence the index exists to end.
    ("the index whoami prints", "roles.tools_index", "lib/showrunner/roles.py",
     r"(def tools_index\(seat, sr=\"showrunner\"\):\n)",
     "    return []\ndef _neutered_tools_index(seat, sr='showrunner'):\n"),
    # #130. The greeting printing the full index again is the reported cost exactly: every verb
    # into every request of every wired session, with `guide` one call away.
    ("the greeting's short verb list", "roles.next_steps", "lib/showrunner/roles.py",
     r"(def next_steps\(seat, sr=\"showrunner\"\):\n)",
     "    return tools_index(seat, sr)\ndef _neutered_next_steps(seat, sr='showrunner'):\n"),
    # A short list naming a verb the parser does not have: a renamed or removed verb the greeting
    # still tells every session to reach for.
    # Keyed to the function that reads the list, since the sweep's accounting counts functions.
    ("a short list naming a verb that does not exist", "roles.next_steps",
     "lib/showrunner/roles.py",
     r"(    CRAWLER: \(\"show\", )",
     "\"no-such-verb\", "),
    # 0 is the size of an absent note, so a broken counter reads as a note that costs nothing.
    ("the role note's size in the greeting", "roles.note_bytes", "lib/showrunner/roles.py",
     r"(def note_bytes\(notes\):\n)",
     "    return 0\ndef _neutered_note_bytes(notes):\n"),
    # #133. The compact greeting is the startup one: the reported cost, every compaction.
    ("the compact greeting", "roles.is_compact", "lib/showrunner/roles.py",
     r"(def is_compact\(source\):\n)",
     "    return False\ndef _neutered_is_compact(source):\n"),
    # An unknown source read as compact: a session whose host sends a new source is told less.
    ("an unknown source failing open", "roles.is_compact", "lib/showrunner/roles.py",
     r"(def is_compact\(source\):\n)",
     "    return source not in ('startup', 'resume', 'clear')\n"
     "def _unknown_is_compact(source):\n"),
    # note_on_compact ignored: the role's opt-out read as the default, so the note is re-printed.
    ("note_on_compact read from the role", "roles.resolution", "lib/showrunner/roles.py",
     r"(        \"note_on_compact\": )",
     "True or "),
    # `whoami --note` printing nothing: the pointer names a command that tells the session nothing.
    ("the note the compact pointer names", "cli._whoami_note", "lib/showrunner/cli.py",
     r"(def _whoami_note\(cfg, session\):\n)",
     "    return 0\ndef _neutered_whoami_note(cfg, session):\n"),
    # "" is an index line with the verb and no purpose.
    ("an index line's purpose", "cli._index_purpose", "lib/showrunner/cli.py",
     r"(def _index_purpose\(purpose\):\n)",
     "    return ''\ndef _neutered_index_purpose(purpose):\n"),
    # #124. Each restores the reported state or a quieter one: a leaf dispatched on an issue whose
    # PR already merged, with nothing said. Dropping the print is the incident itself.
    ("the cited-PR lines add and spawn print", "cli._cited_prs", "lib/showrunner/cli.py",
     r"(def _cited_prs\(cfg, body\):\n)",
     "    return None\ndef _neutered_cited_prs(cfg, body):\n"),
    # The lane line printed only for an UNMATCHED leaf is the old behaviour exactly: a leaf a
    # serialized rule caught queues for its resource and `add` says nothing about it.
    ("add's lane line for a matched leaf", "cli._lane_line", "lib/showrunner/cli.py",
     r"(def _lane_line\(d, leaf_id, has_paths\):\n)",
     "    if d.get('matched'):\n        return ''\n"
     "    return _neutered_lane_line(d, leaf_id, has_paths)\n"
     "def _neutered_lane_line(d, leaf_id, has_paths):\n"),
    # `--launch` dropped from resume's parser: the add_argument call is turned into a no-op and
    # a differently named flag takes its place, so `resume --launch` is refused again.
    ("resume accepts --launch", "cli.build_parser", "lib/showrunner/cli.py",
     r"(    s\.add_argument\()(?=\"--launch\", action=\"store_true\",\n\s+help=\"accepted for symmetry)",
     "\"--launch-dropped-by-mutant\", action=\"store_true\")\n    (lambda *a, **k: None)("),
    ("every cited issue's lookup", "citedprs.report", "lib/showrunner/citedprs.py",
     r"(def report\(cfg, body\):\n)",
     "    return []\ndef _neutered_report(cfg, body):\n"),
    # NOT A STUB: a failed look turned into silence, which reads as "no merged PR".
    ("a failed lookup said, not silent", "citedprs._lines", "lib/showrunner/citedprs.py",
     r"(    if why:\n)",
     "        return []\n"),
    # {} reads every merged PR as none: "checked — no merged PR" for the incident's #308.
    ("the merged PRs in one timeline", "citedprs._merged", "lib/showrunner/citedprs.py",
     r"(def _merged\(node\):\n)",
     "    return {}\ndef _neutered_merged(node):\n"),
    # No default branch or no log: a failed look loses the commits that mention the issue.
    ("the default branch the git fallback reads", "citedprs._default_branch",
     "lib/showrunner/citedprs.py",
     r"(def _default_branch\(cfg, remote\):\n)",
     "    return None\ndef _neutered_default_branch(cfg, remote):\n"),
    ("commits mentioning a cited issue", "citedprs._git_mentions", "lib/showrunner/citedprs.py",
     r"(def _git_mentions\(cfg, ref, n\):\n)",
     "    return None\ndef _neutered_git_mentions(cfg, ref, n):\n"),
    # DISPATCH.GALLEY. The gate is a REFUSAL, so each held reason is witnessed by a case that
    # would merge were it gone; the opt-outs are ACCEPTS, witnessed by a case that would be held.
    ("galley: the brief's Galley section", "galley.brief_block", "lib/showrunner/galley.py",
     r"(def brief_block\(cfg, leaf, record\):\n)",
     "    return \"\"\ndef _neutered_brief_block(cfg, leaf, record):\n"),
    ("galley: GALLEY_BY in the Crawler's env", "galley.crawler_env", "lib/showrunner/galley.py",
     r"(def crawler_env\(cfg, record\):\n)",
     "    return {}\ndef _neutered_crawler_env(cfg, record):\n"),
    ("galley: only open and reopened marks are listed", "galley.open_marks",
     "lib/showrunner/galley.py", r"(    for it in data\[\"items\"\]:\n)",
     "        it = dict(it, status=\"open\")\n"),
    ("galley: a no-rounds refusal is recognised", "galley._no_rounds", "lib/showrunner/galley.py",
     r"(def _no_rounds\(rc, err\):\n)",
     "    return False\ndef _neutered_no_rounds(rc, err):\n"),
    ("galley: the no-galley label is read", "galley._labels", "lib/showrunner/galley.py",
     r"(def _labels\(leaf\):\n)",
     "    return []\ndef _neutered_labels(leaf):\n"),
    ("galley: the branch's files are read", "galley._branch_files", "lib/showrunner/galley.py",
     r"(def _branch_files\(cfg, base, branch, cwd\):\n)",
     "    return []\ndef _neutered_branch_files(cfg, base, branch, cwd):\n"),
    ("galley gate: an unreadable diff is UNKNOWN, not an opt-out", "galley.gate_full",
     "lib/showrunner/galley.py", r"(        files = _branch_files\(cfg, base, branch, cwd\)\n)",
     "        files = [] if files is None else files\n"),
    ("galley gate: no round + a UI change is held", "galley.gate_full",
     "lib/showrunner/galley.py", r"(        ui = touches_ui\(cfg, files\)\n)",
     "        ui = []\n"),
    ("galley gate: a failed galley is UNKNOWN", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    if rc != 0 or not isinstance\(data, dict\):\n)",
     "        return \"pass\", \"x\", \"clear\"\n"),
    ("galley gate: no newest round is UNKNOWN", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    if data.get\(\"newest\"\) is None:\n)",
     "        return \"pass\", \"x\", \"clear\"\n"),
    ("galley gate: an unresolved mark holds", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    why = \[\]\n)", "    data = dict(data, unresolved=0)\n"),
    ("galley gate: a damaged mark holds", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    why = \[\]\n)", "    data = dict(data, damaged=[])\n"),
    ("galley gate: an unknown feature holds", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    why = \[\]\n)", "    data = dict(data, feature_unknown=[])\n"),
    ("galley gate: an unapproved round holds", "galley.gate_full", "lib/showrunner/galley.py",
     r"(    why = \[\]\n)", "    data = dict(data, approved=True)\n"),
    ("galley gate: integrate applies it", "campaign.integrate", "lib/showrunner/campaign.py",
     r"(                                                   trunk\(cfg\)\)\n)",
     "            verdict = \"pass\"\n"),
    # NEXT FOLLOWS THE CAUSE. Each stub is the one fixed NEXT integrate used to print for every
    # held leaf, or the cause integrate passes collapsed to one.
    ("galley NEXT: each cause gets its own remedy", "galley.gate_next",
     "lib/showrunner/galley.py",
     r"(def gate_next\(cfg, leaf, cause, branch=None, base=None, crawler=None, tree=None\):\n)",
     "    return HELD_NEXT % {\"label\": NO_GALLEY, \"approve\": \" and have the newest round "
     "approved\"}\ndef _neutered_gate_next(cfg, leaf, cause, branch=None, base=None, "
     "crawler=None, tree=None):\n"),
    ("galley NEXT: integrate passes the gate's cause", "campaign.integrate",
     "lib/showrunner/campaign.py",
     r"(            if verdict not in \(\"pass\", \"opt-out\"\):\n)",
     "                cause = \"no-answer\"\n"),
    ("galley close: the verdict line is printed", "galley.close_line",
     "lib/showrunner/galley.py", r"(def close_line\(verdict, why\):\n)",
     "    return \"\"\ndef _neutered_close_line_empty(verdict, why):\n"),
    ("galley gate: a long UI file list is elided", "galley.gate_full",
     "lib/showrunner/galley.py", r"(        ui = touches_ui\(cfg, files\)\n)",
     "        ui = ui[:3]\n"),
    ("galley NEXT: integrate names the leaf's tree for the pack command", "campaign.integrate",
     "lib/showrunner/campaign.py",
     r"(                wt = cfg.abspath\(entry.get\(\"worktree\"\)\) if entry.get\(\"worktree\"\) else None\n)",
     "                wt = None\n"),
    ("galley NEXT: the pack command is the brief's", "galley.pack_command",
     "lib/showrunner/galley.py",
     r"(def pack_command\(cfg, leaf_id, crawler, tree, branch\):\n)",
     "    return \"pack\"\ndef _neutered_pack_command(cfg, leaf_id, crawler, tree, branch):\n"),
    ("galley NEXT: approval is asked for only when required", "galley.gate_next",
     "lib/showrunner/galley.py", r"(    if cause == \"review\":\n)",
     "        return HELD_NEXT % {\"label\": NO_GALLEY, \"approve\": \" and have the newest "
     "round approved\"}\n"),
    ("galley NEXT: the clear words follow require_approval", "galley._clear_words",
     "lib/showrunner/galley.py", r"(def _clear_words\(cfg\):\n)",
     "    return \"have it approved and its marks answered\"\ndef _neutered_clear_words(cfg):\n"),
    ("galley close: a reason's own period is not doubled", "galley.close_line",
     "lib/showrunner/galley.py", r"(def close_line\(verdict, why\):\n)",
     "    return \"galley: %s — %s. integrate %s.\" % (verdict, why, \"will hold it until that "
     "clears\")\ndef _neutered_close_line(verdict, why):\n"),
    ("galley gate: a held leaf fails the batch", "campaign.integrate",
     "lib/showrunner/campaign.py", r"(                galley_held = True\n)",
     "                galley_held = False\n"),
    ("galley gate: integrate says HELD, not STOPPED", "cli.cmd_integrate", "lib/showrunner/cli.py",
     r"(        held = \[r for r in results if r\[\"status\"\].startswith\(\"galley-\"\)\]\n)",
     "        held = []\n"),
    ("galley wake: the changed file is stat'ed", "galley.changed_mtime", "lib/showrunner/galley.py",
     r"(def changed_mtime\(cfg\):\n)",
     "    return None\ndef _neutered_changed_mtime(cfg):\n"),
    ("galley wake: a linked galley is not watched", "galley.linked", "lib/showrunner/galley.py",
     r"(def linked\(cfg\):\n)", "    return False\ndef _neutered_linked(cfg):\n"),
    ("galley wake: no token seeds one and says so", "galley.wake", "lib/showrunner/galley.py",
     r"(    if not state.get\(\"token\"\):\n)", "        return [], state\n"),
    ("galley wake: a refused token is reset and reported", "galley.wake",
     "lib/showrunner/galley.py", r"(    if rc == REFUSED:\n)", "        return [], state\n"),
    ("galley wake: another feature's events do not ring", "galley.wake",
     "lib/showrunner/galley.py",
     r"(    want = \{feature_name\(cfg, l\): l for l in leaves\}\n)",
     "    want = type(\"All\", (dict,), {\"__contains__\": lambda s, k: True, \"__missing__\": lambda s, k: k})()\n"),
    ("galley wake: an unknown round rings, never dropped", "galley.wake",
     "lib/showrunner/galley.py", r"(        f, unknown = where\(m.get\(\"raised_in\"\)\)\n)",
     "        if f is None: continue\n"),
    ("galley wake: a damaged mark rings once", "galley.wake", "lib/showrunner/galley.py",
     r"(    done = list\(state.get\(\"damaged\"\) or \[\]\)\n)", "    done = []\n"),
    ("galley wake: the waker knows it has leaves to watch", "crawlerwaker._Watch.galley_live",
     "lib/showrunner/crawlerwaker.py", r"(    def galley_live\(self\):\n)",
     "        return False\n    def _neutered_galley_live(self):\n"),
    ("galley wake: the waker polls galley", "crawlerwaker._poll_galley",
     "lib/showrunner/crawlerwaker.py",
     r"(def _poll_galley\(cfg, w, t, once, host, start, owner, would\):\n)",
     "    return None\ndef _neutered_poll_galley(cfg, w, t, once, host, start, owner, would):\n"),
    ("galley doctor", "galley.doctor", "lib/showrunner/galley.py", r"(def doctor\(cfg\):\n)",
     "    return []\ndef _neutered_doctor(cfg):\n"),
    ("galley doctor: the version floor", "galley.version_ok", "lib/showrunner/galley.py",
     r"(def version_ok\(v\):\n)", "    return v is not None\ndef _neutered_version_ok(v):\n"),
    # Each stub is INSERTED after its anchor (group 1), never a replacement.
    ("galley doctor: 0.8 is accepted", "galley.version_ok", "lib/showrunner/galley.py",
     r"(ACCEPTED = \{\(0, 7\): 2, \(0, 8\): 0\}\n)", "ACCEPTED = {(0, 7): 2}\n"),
    ("galley doctor: the patch floor per minor", "galley.version_ok", "lib/showrunner/galley.py",
     r"(    if v is None or tuple\(v\[:2\]\) not in ACCEPTED:\n        return False\n)",
     "    return True\n"),
    ("galley doctor: reviewers are checked from 0.8", "galley.doctor", "lib/showrunner/galley.py",
     r"(    elif tuple\(v\[:2\]\) >= REVIEWERS_FROM:\n)", "        pass\n    elif False:\n"),
    ("galley doctor: reviewers are not checked before 0.8", "galley.doctor",
     "lib/showrunner/galley.py", r"(REVIEWERS_FROM = \(0, 8\)\n)", "REVIEWERS_FROM = (0, 0)\n"),
    ("galley doctor: a linked galley is not asked for reviewers", "galley.doctor",
     "lib/showrunner/galley.py",
     r"(                            \"Crawler waker does not watch it\" % rel\)\)\n)",
     "        out.append(_reviewers_line(cfg))\n"),
    ("galley doctor: an empty reviewer list warns", "galley._reviewers_line",
     "lib/showrunner/galley.py",
     r"(    names = rec.get\(\"value\"\) if isinstance\(rec, dict\) else None\n)",
     "    if rc == 0 and isinstance(names, list):\n"
     "        return \"ok\", \"galley takes verdicts from its reviewers: %s\" % names\n"),
    ("galley doctor: an unreadable reviewers answer warns", "galley._reviewers_line",
     "lib/showrunner/galley.py", r"(    rc, data, err = run\(cfg, \[\"reviewers\", \"--json\"\]\)\n)",
     "    if rc != 0:\n        return \"ok\", \"galley takes verdicts from its reviewers: ?\"\n"),
    ("galley doctor: the held-leaf consequence follows require_approval", "galley._reviewers_line",
     "lib/showrunner/galley.py",
     r"(            \"approved\\\"\" if require_approval\(cfg\) else \"\"\)\n)",
     "    held = \", so integrate holds every leaf that changes UI with \\\"not approved\\\"\"\n"),
    ("galley wake: a verdict names its via", "galley.wake", "lib/showrunner/galley.py",
     r"(    for v in data.get\(\"verdicts\"\) or \[\]:\n)",
     "        v = dict(v, via=None)\n"),
    ("galley doctor: .galley must be git-ignored", "galley.doctor", "lib/showrunner/galley.py",
     r"(        p = subprocess.run\(\[\"git\", \"check-ignore\", \"-q\", rel \+ \"/\"\], cwd=cfg.root,\n                           capture_output=True, text=True\)\n)",
     "        p = subprocess.CompletedProcess([], 0)\n"),
    # --matches. Each stub is the reassuring answer: the gate that passes everything.
    # "" from the gate is "this leaf has nothing to match" — a lookalike copy closes clean.
    ("--matches: close checks the diff", "gates._matches_gate", "lib/showrunner/gates.py",
     r"(def _matches_gate\(cfg, leaf, leaf_id, not_done, waived, notes\):\n)",
     "    return \"\"\ndef _neutered_matches_gate(cfg, leaf, leaf_id, not_done, waived, notes):\n"),
    # Every path value passes as "changed": the lookalike that touches nothing closes.
    ("--matches: a path value is tested", "matches.check_path", "lib/showrunner/matches.py",
     r"(def check_path\(value, diff, branch, cwd\):\n)",
     "    return \"changed\"\ndef _neutered_check_path(value, diff, branch, cwd):\n"),
    # Every symbol value passes as "referenced".
    ("--matches: a symbol value is tested", "matches.check_symbol", "lib/showrunner/matches.py",
     r"(def check_symbol\(value, diff, branch, cwd\):\n)",
     "    return \"referenced\"\ndef _neutered_check_symbol(value, diff, branch, cwd):\n"),
    # No defining file found: the "shared" route goes dark and only "referenced" is left.
    ("--matches: the file that defines a symbol", "matches._defining_files",
     "lib/showrunner/matches.py", r"(def _defining_files\(symbol, branch, cwd\):\n)",
     "    return []\ndef _neutered_defining_files(symbol, branch, cwd):\n"),
    # The brief says nothing, so the Crawler learns the requirement only from a refusal.
    ("--matches: the brief states the requirement", "brief._matches_block",
     "lib/showrunner/brief.py", r"(def _matches_block\(cfg, leaf\):\n)",
     "    return \"\"\ndef _neutered_matches_block(cfg, leaf):\n"),
    # PARKED STAND-DOWN: a parked leaf whose Crawler stood down reads PARKED, not BLOCKED.
    ("parked stand-down: reconcile reads PARKED", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()        if f\["blocked"\] and f\["parked"\] and not f\["park_lapsed"\]:\n',
     "        if False:\n"),
    # A lapsed watcher park is unparked: it must stay BLOCKED, not read PARKED.
    ("parked stand-down: a lapsed park is not PARKED", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()        if f\["blocked"\] and f\["parked"\] and not f\["park_lapsed"\]:\n',
     "        if f[\"blocked\"] and f[\"parked\"]:\n"),
    ("parked stand-down: the lapse is computed", "campaign._shallow_tail",
     "lib/showrunner/campaign.py",
     r'(    f\["park_lapsed"\] = )crawler_watch_lapsed\(leaf\) if f\["parked"\] else ""\n',
     '""\n'),
    # The PARKED verdict says whether the process is there.
    ("parked stand-down: PARKED names the exit", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'(                else "was refused at a turn-end",\n)                "is still running" if f\["alive"\] else "has exited"\)\n',
     '                "has exited")\n'),
    # An exited stand-down is not called alive by reconcile.
    ("parked stand-down: reconcile BLOCKED exited", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()        elif f\["blocked"\] and not f\["alive"\]:\n',
     "        elif False:\n"),
    # waiting's parked entry names the stand-down.
    ("parked stand-down: waiting names it", "campaign.waiting",
     "lib/showrunner/campaign.py",
     r'(                   if f\["blocked"\] and f\.get\("stood_down"\) else ""\)\n)',
     '            _sd = ""\n'),
    ("parked stand-down: waiting BLOCKED exited", "cli.cmd_waiting",
     "lib/showrunner/cli.py",
     r'()                    if c\.get\("alive"\) is False else\n',
     "                    if False else\n"),
    ("parked stand-down: waker exited remedy", "crawlerwaker.wake_text",
     "lib/showrunner/crawlerwaker.py",
     r'()    elif item\.get\("stood_down"\) and item\.get\("alive"\) is False:\n',
     "    elif False:\n"),
    # DRIFT BESIDE THE VERDICT: the harness is a second fact, never the verdict.
    ("drift beside: the fact is stated at all", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()        _with_harness_fact\(f\)\n',
     "        f[\"harness_note\"], f[\"drift_folded\"] = None, False\n"),
    ("drift beside: the fact follows unless alive and LIVE or BLOCKED",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()    if f\.get\("alive"\) and f\["verdict"\]\.startswith\(\("LIVE", "BLOCKED"\)\):\n',
     "    if True:\n"),
    ("drift beside: a live parked Crawler still leads with PARKED",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()    if f\.get\("alive"\) and f\["verdict"\]\.startswith\(\("LIVE", "BLOCKED"\)\):\n',
     "    if f.get(\"alive\"):\n"),
    ("drift beside: a live drifted Crawler still leads with the drift",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()    if f\.get\("alive"\) and f\["verdict"\]\.startswith\(\("LIVE", "BLOCKED"\)\):\n',
     "    if False:\n"),
    ("drift beside: an exited Crawler is never called still running",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()    note = _HARNESS_FACT\.get\(\(f\.get\("harness"\), bool\(f\.get\("alive"\)\)\)\)\n',
     "    note = _HARNESS_FACT.get((f.get(\"harness\"), True))\n"),
    ("drift beside: only drift folds, not an undetermined harness",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()        f\.get\("harness"\) == "drifted"\n',
     "        f.get(\"harness\") in (\"drifted\", \"undetermined\")\n"),
    ("drift beside: only a verdict on the allow-list folds", "campaign._with_harness_fact",
     "lib/showrunner/campaign.py",
     r'()        and f\["verdict"\]\.startswith\(DRIFT_FOLDABLE\)\n',
     "        and True\n"),
    ("drift beside: finished work awaiting integrate is not on the allow-list",
     "campaign._with_harness_fact", "lib/showrunner/campaign.py",
     r'()DRIFT_FOLDABLE = \("MERGED — safe to clean up", "NOTHING TO INTEGRATE", "RETIRED", "GONE"\)\n',
     "DRIFT_FOLDABLE = (\"MERGED — safe to clean up\", \"NOTHING TO INTEGRATE\", \"RETIRED\", "
     "\"GONE\", \"DONE BUT NOT INTEGRATED\", \"NEVER COMMITTED\")\n"),
    ("drift beside: a tree with questions is not folded", "campaign._with_harness_fact",
     "lib/showrunner/campaign.py",
     r'()        and not f\.get\("orphans"\) and not f\.get\("questions"\)\n',
     "        and not f.get(\"orphans\")\n"),
    ("drift beside: the printer folds what reconcile marked", "cli.cmd_reconcile",
     "lib/showrunner/cli.py",
     r'()    idle_drift = \[f for f in findings if f\.get\("drift_folded"\)\]\n',
     "    idle_drift = []\n"),
    ("drift beside: the printer folds ONLY what reconcile marked", "cli.cmd_reconcile",
     "lib/showrunner/cli.py",
     r'()    idle_drift = \[f for f in findings if f\.get\("drift_folded"\)\]\n',
     "    idle_drift = [f for f in findings if f.get(\"harness\") == \"drifted\" and not f[\"alive\"]]\n"),
    # A live Crawler on a parked leaf: LIVE leads and the park is named, so the verbs agree.
    ("drift beside: LIVE names a parked leaf", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()                if f\["parked"\] and not f\["park_lapsed"\] else ""\)\n',
     "                if False else \"\")\n"),
    # A lapsed watcher park is not PARKED in reconcile either, as `waiting` concludes.
    ("drift beside: a lapsed park is not PARKED", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'()        elif f\["parked"\] and not f\["park_lapsed"\]:\n',
     "        elif f[\"parked\"]:\n"),
    ("drift beside: a lapsed park says so", "campaign.reconcile",
     "lib/showrunner/campaign.py",
     r'(            f\["verdict"\] = )"PARK LAPSED — %s" % f\["park_lapsed"\]\n',
     "\"PARKED — %s\" % park_why(f.get(\"park_reason\"))\n"),
    # A CODEX SESSION RESOLVES. Each line of the session-process rule, and each caller of it.
    ("codex: one predicate says a basis resolved", "util.is_resolved", "lib/showrunner/util.py",
     r'(    """True when `basis` names a session process found in the ancestry\."""\n)'
     r'    return basis in RESOLVED_BASES\n',
     "    return basis == \"ancestor-claude\"\n"),
    ("codex: a codex process is a session process", "util.session_basis", "lib/showrunner/util.py",
     r'()    codex = \[n for n in names if _CODEX_NAME\.match\(n\)\]\n',
     "    codex = []\n"),
    ("codex: a codex- helper is not a session process", "util.session_basis",
     "lib/showrunner/util.py",
     r'()    codex = \[n for n in names if _CODEX_NAME\.match\(n\)\]\n',
     "    codex = [n for n in names if n.startswith(\"codex\")]\n"),
    ("codex: a standalone codex-app-server is an app-server", "util.session_basis",
     "lib/showrunner/util.py",
     r'()    if "codex-app-server" in codex:\n',
     "    if False:\n"),
    ("codex: the app-server subcommand is recognized", "util._codex_subcommand_is_app_server",
     "lib/showrunner/util.py",
     r'(    app-server, whose basis is the weaker claim\."""\n)',
     "    return False\n"),
    ("codex: app-server counts only in the subcommand position",
     "util._codex_subcommand_is_app_server", "lib/showrunner/util.py",
     r'(    app-server, whose basis is the weaker claim\."""\n)',
     "    return \"app-server\" in (args or \"\").split()\n"),
    ("codex: a word after a value-taking option may be the subcommand",
     "util._codex_subcommand_is_app_server", "lib/showrunner/util.py",
     r'(            after_option = )"=" not in w and w not in _CODEX_FLAGS\n',
     "False\n"),
    ("codex: session_pid takes a codex ancestor", "util.session_pid", "lib/showrunner/util.py",
     r'(            )basis = session_basis\(comm, lambda p=pid: _ps_args\(p\)\)\n',
     "basis = CLAUDE_BASIS if os.path.basename(comm).startswith(\"claude\") else None\n"),
    ("codex: PID namespace is read from NSpid", "util.in_pid_namespace", "lib/showrunner/util.py",
     r'(    the namespace, so no session process outside it can be found or proved alive\."""\n)',
     "    return None\n"),
    ("codex: a harness name marks an agent session", "util.agent_session_env",
     "lib/showrunner/util.py",
     r'(    """True when a harness names this session \(one of `HARNESS_SESSION_VARS` is set\)\."""\n)',
     "    return False\n"),
    ("codex: caller_session reads CODEX_THREAD_ID last", "util.caller_session",
     "lib/showrunner/util.py",
     r'(    thread = )os\.environ\.get\("CODEX_THREAD_ID"\)\n',
     "\"\"\n"),
    ("codex: a Claude inside Codex keeps its own id", "util.caller_session",
     "lib/showrunner/util.py",
     r'()    if thread and session_pid\(\)\[1\] != CLAUDE_BASIS:\n',
     "    if thread:\n"),
    ("codex: a leaf claim binds to any resolved basis", "graph._claim_pid",
     "lib/showrunner/graph.py",
     r'(    return pid if )is_resolved\(basis\) else None\n',
     "basis == \"ancestor-claude\" else None\n"),
    ("codex: a reloaded codex thread is re-seated", "roles.reseat_after_reload",
     "lib/showrunner/roles.py",
     r'(            if not mine or not )is_resolved\(basis\)( or recorded == str\(mine\):\n)',
     "basis == \"ancestor-claude\" or recorded == str(mine):\n"),
    ("codex: a dead-on-arrival agent claim is refused", "roles.claim", "lib/showrunner/roles.py",
     r'(        if )not is_resolved\(basis\) and agent_session_env\(\):\n',
     "False:\n"),
    ("codex: a person's terminal still claims", "roles.claim", "lib/showrunner/roles.py",
     r'(        if )not is_resolved\(basis\) and agent_session_env\(\):\n',
     "not is_resolved(basis):\n"),
    ("codex: the refusal is printed, not BLOCKED", "cli.cmd_role_claim", "lib/showrunner/cli.py",
     r'(    if not ok and holder\.get\("refused"\) == "unresolved-agent":\n)'
     r'        eprint\(_unresolved_agent_refusal\(cfg, args, holder\)\)\n',
     "        pass\n"),
    ("codex: the app-server claim prints its NOTE", "cli.cmd_role_claim", "lib/showrunner/cli.py",
     r'(    elif \(holder\.get\("pid_basis"\) == CODEX_APP_SERVER_BASIS\n)',
     "          and False\n"),
    ("codex: no app-server NOTE when SRCode names the session", "cli.cmd_role_claim",
     "lib/showrunner/cli.py",
     r'(    elif \(holder\.get\("pid_basis"\) == CODEX_APP_SERVER_BASIS\n)'
     r'          and not same_session\(os\.environ\.get\("SRCODE_AGENT_SESSION"\), session\)\):\n',
     "          and True):\n"),
    ("codex: inside a PID namespace the remedy is the sandbox", "cli._unresolved_agent_refusal",
     "lib/showrunner/cli.py",
     r'(    ns = )holder\.get\("pid_namespace"\)\n',
     "False\n"),
    ("codex: a lease under an app-server says what its pid proves", "lease.app_server_caveat",
     "lib/showrunner/lease.py",
     r'()    if \(holder or \{\}\)\.get\("pid_basis"\) != CODEX_APP_SERVER_BASIS:\n        return ""\n',
     "    return \"\"\n"),
    ("codex: the lease denial carries the caveat", "lease.guard", "lib/showrunner/lease.py",
     r'(            caveat=)app_server_caveat\(cfg, tree, h\)\), \{"tree": tree, "holder": h\}',
     "\"\"), {\"tree\": tree, \"holder\": h}"),
    ("codex: lease status carries the caveat", "lease.status", "lib/showrunner/lease.py",
     r'(            "caveat": )app_server_caveat\(cfg, t, h\) if state == locks\.HELD else "",\n',
     "\"\",\n"),
    ("codex: lease status prints the caveat", "cli.cmd_lease_status", "lib/showrunner/cli.py",
     r'(        if )r\.get\("caveat"\):\n            print\(r\["caveat"\]\.rstrip\("\\n"\)\)\n',
     "False:\n            pass\n"),
    ("codex: ps refused is told apart from a walk that found nothing", "util.ps_refusal",
     "lib/showrunner/util.py",
     r'(    and the way out it needs is different\."""\n)',
     "    return \"\"\n"),
    ("codex: an agent claim with no pid at all is the agent refusal", "roles.claim",
     "lib/showrunner/roles.py",
     r'(        if pid is None )and agent_session_env\(\):\n',
     "and False:\n"),
    ("codex: the ps-refused refusal does not send the reader to ps",
     "cli._unresolved_agent_refusal", "lib/showrunner/cli.py",
     r'(    if )holder\.get\("ps_error"\):\n',
     "False:\n"),
    ("codex: the seat's own session releases it", "roles.release", "lib/showrunner/roles.py",
     r'(        if \(before and not force and str\(before\.get\("pid"\)\) != str\(pid\) and mine\n)'
     r'                and same_session\(before\.get\("session"\), mine\)\):\n',
     "                and False):\n"),
    ("codex: only the seat's own session releases it", "roles.release", "lib/showrunner/roles.py",
     r'(        if \(before and not force and str\(before\.get\("pid"\)\) != str\(pid\) and mine\n)'
     r'                and same_session\(before\.get\("session"\), mine\)\):\n',
     "                ):\n"),
    ("codex: worktree enter carries the caveat", "cli.cmd_worktree_enter",
     "lib/showrunner/cli.py",
     r'(            caveat=)lease\.app_server_caveat\(cfg, tree, h\),\n',
     "\"\",\n"),
    ("codex: an argv ps cannot read is not an empty argv", "util._ps_args",
     "lib/showrunner/util.py",
     r'(    return )\(out\.strip\(\) or None\) if rc == 0 else None\n',
     "out.strip() if rc == 0 else \"\"\n"),
    ("codex: a program that cannot be started is a code, not a raise", "util.run",
     "lib/showrunner/util.py",
     r'(        # its execute bit does too\.\n)',
     "        raise\n"),
    ("codex: where ps gives no row the walk reads libproc", "util.session_pid",
     "lib/showrunner/util.py",
     r'(            row = )_libproc_row\(pid\)\n',
     "None\n"),
    ("codex: libproc reads a process", "util._libproc_row", "lib/showrunner/util.py",
     r'(    "could not read", never an exception\."""\n)',
     "    return None\n"),
    ("codex: argv is read through KERN_PROCARGS2", "util._procargs", "lib/showrunner/util.py",
     r'(    """argv of `pid` through sysctl KERN_PROCARGS2 \(macOS\), or None when it cannot be read\."""\n)',
     "    return None\n"),
    ("codex: a Claude kept under claude/versions is a Claude", "util._is_claude_path",
     "lib/showrunner/util.py",
     r'(    \(`\.\.\./claude/versions/<n>`\), so its file name alone says nothing\."""\n)',
     "    return False\n"),
    ("codex: the other names of a process are matched too", "util.session_basis",
     "lib/showrunner/util.py",
     r'(    names = \[os\.path\.basename\(\(n or ""\)\.strip\(\)\) for n in )\(comm,\) \+ tuple\(paths\)\]\n',
     "(comm,)]\n"),
    ("codex: unreadable argv takes the app-server basis", "util.session_basis",
     "lib/showrunner/util.py",
     r'(    if row is None:\n        return )CODEX_APP_SERVER_BASIS\n',
     "CODEX_BASIS\n"),
    ("codex: under the seatbelt the refusal names --pid $PPID", "cli._unresolved_agent_refusal",
     "lib/showrunner/cli.py",
     r'(        if )os\.environ\.get\("CODEX_SANDBOX"\) == "seatbelt":\n',
     "False:\n"),
    ("codex: only under the seatbelt does the refusal name --pid $PPID",
     "cli._unresolved_agent_refusal", "lib/showrunner/cli.py",
     r'(        if )os\.environ\.get\("CODEX_SANDBOX"\) == "seatbelt":\n',
     "True:\n"),
    # THE PROVIDER SEAM'S TWO RESTRAINTS. Each mutant is the quiet fallback: an unknown provider
    # started on Claude, and a Codex Crawler started on the person's own ~/.codex.
    ("an unknown provider is refused, not run on Claude", "provider.for_record",
     "lib/showrunner/provider.py",
     r'(    if name == CODEX:\n        return CodexProvider\(\)\n)',
     "    return ClaudeProvider()\n"),
    ("a Codex Crawler is refused without its own CODEX_HOME", "provider.CodexProvider.env",
     "lib/showrunner/provider.py", r'(        if )not codex_home:\n', "False:\n"),
    # THE CODEX PREFLIGHT'S CONFIG READS AND ITS FENCE. Each mutant is the quiet answer: no model
    # set anywhere (so Codex is refused for a model it was given, and Claude gets none), the
    # provider read as Claude whatever the config says, and a narrow profile that refuses no
    # layout and grants nothing.
    ("the model and the config key it came from", "dispatch.model_source",
     "lib/showrunner/dispatch.py", r"(def model_source\(cfg, decision\):\n)",
     "    return None, None\ndef _neutered_model_source(cfg, decision):\n"),
    ("the provider and the config key it came from", "dispatch.provider_source",
     "lib/showrunner/dispatch.py", r"(def provider_source\(cfg, decision\):\n)",
     "    return \"claude\", None\ndef _neutered_provider_source(cfg, decision):\n"),
    ("the paths the narrow Codex profile grants, or its refusal", "provider.profile_roots",
     "lib/showrunner/provider.py", r"(def profile_roots\(cfg, crawler, branch, worktree_path\):\n)",
     "    return []\ndef _neutered_profile_roots(cfg, crawler, branch, worktree_path):\n"),
]


# ---------------------------------------------------------------- candidates
# The list below is a DENYLIST unless something derives the set it should cover. A tool built
# to find unprotected producers, whose own scope is a hand-written list nobody audits, has the
# exact defect it exists to catch: a producer nobody added is uncovered AND does not appear as
# a gap. So the candidate set is derived from the source, and every candidate must be either
# swept or explicitly excluded with a reason.
#
# Two signatures, because one is not enough. game_loop proposed the first; applied here it
# missed `Config.validate` — the site of the worst defect this project has had — because that
# function accumulates into a local and returns the variable, so it has no literal empty
# return to spot. The accumulator pattern is how most real producers are written.
EMPTY_LITERALS = (ast.List, ast.Dict, ast.Set, ast.Tuple)


def _is_nothing(ret):
    v = ret.value
    if v is None:
        return True
    if isinstance(v, ast.Constant) and v.value in (None, False, ""):
        return True
    if isinstance(v, EMPTY_LITERALS) and not (getattr(v, "elts", None) or getattr(v, "keys", None)):
        return True
    # A TUPLE OF NOTHINGS is the same report with more punctuation. `return None, ""` says "I have
    # no answer" exactly as `return None` does, and this scan could not see it — so two producers
    # added the same afternoon, both answering questions about whether a Crawler is in trouble,
    # joined the source without appearing as candidates. The detector was blind in precisely the
    # direction it exists to see, and the accounting said 0 unaccounted the whole time.
    if isinstance(v, ast.Tuple) and v.elts and all(
            isinstance(e, ast.Constant) and e.value in (None, False, "") for e in v.elts):
        return True
    return False


def _returns_empty_accumulator(fn):
    """`out = []` ... `return out` — a producer that reports nothing by returning an empty
    collection it built. Invisible to a scan for literal empty returns, and it is the shape
    `Config.validate` had when its only real check turned out to be unfailable."""
    empties = {t.id for n in ast.walk(fn) if isinstance(n, ast.Assign)
               for t in n.targets if isinstance(t, ast.Name)
               and isinstance(n.value, EMPTY_LITERALS)
               and not (getattr(n.value, "elts", None) or getattr(n.value, "keys", None))}
    return any(isinstance(r.value, ast.Name) and r.value.id in empties
               for r in ast.walk(fn) if isinstance(r, ast.Return) and r.value is not None)


def _qualified(module, tree):
    """(name, node) for every function, methods qualified by their class.

    Unqualified names collide: `graph.stale_claims` is a method on TWO backends, and the
    sweep's regex mutates only the first match — so the second read as accounted-for while
    nothing swept it. Seventeen names in this library collide that way.
    """
    out = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            out.append(("%s.%s" % (module, node.name), node))
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef):
                    out.append(("%s.%s.%s" % (module, node.name, sub.name), sub))
    return out


def _is_python_source(path):
    """Parses as Python AND declares something. game_loop's refinement, and it fixes a flaw in
    BOTH obvious tests: `ast.parse` alone accepts JSON and YAML (they are valid Python
    expressions), while an extension-or-shebang gate silently skips a Python file that has
    neither. Requiring a def, class or import keeps config out and cannot miss real source."""
    try:
        tree = ast.parse(open(path).read())
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return None
    if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                          ast.Import, ast.ImportFrom)) for n in tree.body):
        return tree
    return None


def python_sources():
    """Every Python file in the product, found by CONTENT rather than by extension.

    The scan used to read `lib/showrunner/*.py` and nothing else, so `bin/showrunner` — Python
    with no extension — was ABSENT rather than unaccounted-for, and absent is the state that
    produces no report. It happens to define no functions today, which is precisely the
    trap: the set was complete by accident and would have shrunk silently the first time
    somebody added one. Discovery is a predicate now, so a new file cannot fall outside it.
    """
    out = []
    for rel in PRODUCT_ROOTS:
        d = os.path.join(ROOT, rel)
        if not os.path.isdir(d):
            continue
        for dirpath, dirnames, files in os.walk(d):
            dirnames[:] = [x for x in dirnames if x != "__pycache__"]
            for f in sorted(files):
                full = os.path.join(dirpath, f)
                if _is_python_source(full) is not None:
                    out.append((f[:-3] if f.endswith(".py") else f, full))
    return out


# Named roots, but CHECKED — see unscanned_python(). A hardcoded list is the denylist defect
# at the directory level, which is where it landed after being fixed at the target level, the
# signature level, the namespace level and the file level.
PRODUCT_ROOTS = ("lib", "bin")
NOT_PRODUCT = (
    "test/",        # the harness itself; mutating it would test the test
    "prototype/",   # shell, and superseded — see the module docstring's stated limits
    "docs/",
    # The VENDORED HARNESS. Another project's source, tracked here only so it crosses into
    # Crawler worktrees; it carries its own suite and its own mutation sweep upstream, and
    # .game_loop/** is excluded from this repo's owed checks for the same reason. Declared
    # rather than silently absorbed into PRODUCT_ROOTS, because "not mine to test" and "not
    # noticed" are the two states this whole exercise exists to keep apart.
    ".game_loop/",
    ".claude/",
    # SITE WIRING, not product. `.showrunner/hooks/issue-waker.py` names ONE repo and ONE trusted
    # set of authors — this repo's, and its maintainer's. `install.sh` does not copy it for that
    # reason, so no consumer receives it. Generalising it (repo and trust set from config, the
    # way lane rules and the chat path already are) would make it product and bring it into the
    # swept set; until then, declaring it is the honest state rather than letting a tracked
    # Python file sit outside the denominator unnoticed.
    #
    # THIS EXCLUSION USED TO SAY "and no consumer's behaviour depends on it". That was true of
    # INSTALLED consumers and false of the ones this repo makes itself: it is tracked, and
    # `git worktree add` copies tracked files, so every Crawler inherited it as a Stop hook with
    # a 1860s budget and was held at the end of its work — an empty log, an established
    # connection, no CPU, and nothing to distinguish it from a Crawler thinking hard. Two
    # dispatches in a row died that way before it was bisected. The sentence is gone because it
    # was the load-bearing half of the reason and it was wrong; what remains is true. The guard
    # that fixed it is covered behaviourally in test/run.py, since nothing in here can reach it.
    ".showrunner/hooks/issue-waker.py",
)


def unscanned_python():
    """Python the repo tracks that the sweep never parses. Derived from git, not from guesses."""
    rc, out, _ = None, "", ""
    import subprocess
    proc = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    if proc.returncode != 0:
        return []
    scanned = {os.path.realpath(p) for _, p in python_sources()}
    missed = []
    for rel in proc.stdout.splitlines():
        if not rel.strip() or rel.startswith(NOT_PRODUCT):
            continue
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        if _is_python_source(full) is None:
            continue
        if os.path.realpath(full) not in scanned:
            missed.append(rel)
    return sorted(missed)


def candidates():
    """Every function that can answer 'nothing' as well as 'something'. Derived, not declared."""
    found = []
    for module, path in python_sources():
        tree = ast.parse(open(path).read())
        for qname, node in _qualified(module, tree):
            rets = [n for n in ast.walk(node) if isinstance(n, ast.Return)]
            if not rets:
                continue
            nothings = [r for r in rets if _is_nothing(r)]
            somethings = [r for r in rets if not _is_nothing(r)]
            if (nothings and somethings) or _returns_empty_accumulator(node):
                found.append(qname)
    return found


# Every candidate must be SWEPT or excluded HERE with a reason. An unaccounted-for one fails
# the run, same as UNPROTECTED, because a producer nobody decided about is exactly the case
# this file exists for.
#
# The reasons have to be real. Writing "not a real producer" about one that is, to clear the
# list, is the gaming this whole family is about — so where the honest answer is "should be
# swept, is not yet", it says that and stays visible instead of being excused.
NOT_SWEPT = {
    "matches.read_diff": "read only by matches.check, through the swept gate: a None makes every --matches close refuse as unreadable, which fails each pass route in the --matches group; an empty diff fails the same assertions",
    "matches.check": "read only by gates._matches_gate, which is swept; a None refuses every pass route and an all-passed answer fails the refusal that names the value",
    "harness._load_local": "read only by local_drift_is_scratch_only and provision_scratch_root, both swept. Its reassuring answer is None (no file), which makes the drift excuse False and so fails the scratch group's 'showrunner reads that one difference as clean'; a None for main's file keeps a copied waiting probe, which fails 'holds exactly the Crawler's own scratch'",
    "ownstate._git_config": "read only by remote_repo, which is swept; the worktree and no-checkout cases assert both of its answers through it",
    "ownstate._opt": "read only by bash_calls, which is swept; the --repo, -R and --method shapes are asserted case by case",
    "ownstate._text": "read only by calls, through the push case, which is swept by push_refs and is_push: a tool result given as a list of text blocks is the shape the own-push case asserts",
    "ownstate._is_rollout": "read only by calls, to send a rollout to _codex_calls, which is swept; with it answering False every Codex ownstate case in test_codex_rollout goes red",
    "provider.CodexTranscript.acted_after": "no caller reads it yet; test_codex_rollout pins each branch: the refusal's own second, the host's abort output in both texts, the 1 MB fallback, a half-written line and an unknown line either side of the refusal",
    "provider.CodexTranscript.last_action": "no caller reads it yet; test_codex_rollout asserts the call it names, and a call before the 256 KB tail is still found",
    "provider.CodexTranscript.models": "a dedup over turns, which is swept; test_codex_rollout asserts two models in order and two turns on one model listed once",
    "provider._acting": "read only by CodexTranscript.acted_after; the host-abort, real-output and same-second cases in test_codex_rollout assert what counts as acting",
    "provider._args": "read only by _rollout_call_text, which last_action's asserted text goes through",
    "provider._call": "read by in_flight, which is swept; the family-pairing and known-no-output cases assert its (family, id) answer",
    "provider._output": "read by in_flight, which is swept; an output of another family with the same call id is asserted not to answer a call",
    "provider._output_text": "read only by _acting; the host-abort cases for exec_command and other tools assert the text it returns",
    "provider._unknown": "read by in_flight, which is swept, and by acted_after; an unknown line type and an unknown response item are each asserted to make the answer None",
    "ownstate._segments": "read only by bash_calls, which is swept; the two-calls-in-one-command and cd-first cases assert the split",
    # Exercised entirely through a swept caller; a wrong answer surfaces there, and sweeping
    # each costs a full suite run for a signal already carried.
    "campaign.commits_ahead": "read only by is_merged/is_empty, both reached via reconcile in BOTH directions — the abandoned group asserts a branch with a commit and one without",
    "campaign.is_merged": "reached through reconcile, which the integration group asserts",
    "campaign.is_empty": "reached through reconcile, asserted BOTH ways in the abandoned group. The reason here used to read 'the abandoned-branch verdict asserts it' — true, and it excused a producer that was returning a constant True for every branch, because a constant True is what the empty-branch verdict expects. An exclusion reason has to name the direction it covers, or it excuses the half it never looked at",
    "campaign.latest_by_leaf": "read only by dead_holders and reconcile's dead_holder; both are swept through is_dead_holder/dead_holders, and the first-turn group asserts a dead F2 shown and a parked F1 (an older entry) not shown",
    "dispatch._log_size": "the offset confirm_first_turn reads past; a wrong 0 makes resume re-read the previous run's error, which the first-turn group asserts against (resume with a clean exit after a failed spawn stays unparked)",
    "cli.cmd_spawn": "its new return is _first_turn_verdict's, which is swept; the first-turn group asserts rc 2 for a dying fake and rc 0 for a live one",
    "cli.cmd_resume": "its new return is _first_turn_verdict's, which is swept; the first-turn group asserts resume's rc 2 on a dying fake and rc 0 on a clean exit",
    "cli._resume_report": "resume's and relaunch's printer; its returns are the dry run's 0 and _first_turn_verdict's, which is swept; the first-turn group asserts resume's rc 2 on a dying fake and rc 0 on a clean exit, and the relaunch group asserts relaunch's rc 0",
    "cli.cmd_status": "its one new return is _status_json's; the relaunch group asserts the Crawler's funding and funding_changed_at in `status --json`, and the funding field is swept through cli.crawler_funding",
    "campaign.live": "liveness of one record; the waiting and reap groups assert its effect",
    "waker._gh": "locates the gh binary for a REAL look; the suite drives `look` through an injected runner and never reaches GitHub, so a neutered locator changes nothing the suite can observe — the real query was verified by hand against GitHub when the waker shipped",
    "graph.SqliteGraph.blockers": "the ready/dependency assertions fail directly if it answers wrongly. NOTE: this reason was written unqualified and silently also excused BrGraph.blockers, which returned [] unconditionally until it was made to refuse — an unfailable accept hidden by an ambiguous key",
    "graph.SqliteGraph.ready": "asserted by name in the graph group, not via a producer stub",
    "graph.SqliteGraph._would_cycle": "private; the cycle refusal asserts it",
    "graph.BrGraph.available": "static probe for the br binary; the OPTIONAL group skips loudly on it",
    "lanes._rule_matches": "private; route's own assertions cover both match and no-match",
    "locks.Lock._read": "private file read; lock state assertions cover it",
    "locks.Lock._live": "private; the STALE/HELD assertions cover both answers",
    "locks.Lock.holder": "reflects _read; covered by the same assertions",
    "locks.LockSet.matching": "reached by guard, which IS swept",
    "harness._is_runtime": "private; the runtime-exclusion assertions cover both answers",
    "harness._install": "private; the installer path is asserted end to end in the harness group",
    "gates._harness_bin": "private lookup for attribution's command string",
    "config.Config.abspath": "one-line join; every path property asserts its result",
    "config.Config.resource": "lookup; the lock group fails if it answers wrongly",
    "util.pid_alive": "the claim-liveness and lock-staleness assertions cover both answers",
    "util.repo_root": "every fixture would fail to build if it answered wrongly",
    # A PRIVATE HELPER WITH ONE CALLER, and that caller IS swept. Neutering `_boot_parts`
    # neuters `same_boot` by construction, so a separate mutant measures the same assertions
    # twice and reports it as extra coverage — a number bought with no safety.
    "util._boot_parts": "the only caller is util.same_boot, which is swept; neutering this "
                        "neuters that by construction",
    # SAME CLASS AS ITS SIBLING ABOVE, and MEASURED before being excused rather than assumed:
    # neutering it CRASHED ten groups instead of flipping their assertions, so the sweep
    # reported UNSCOREABLE — no measurement, which is not a coverage result. Hardening ten
    # groups against a None repo root to score a producer whose neutering takes the whole
    # suite down is work that buys a number and no safety.
    #
    # What the exclusion is NOT covering for: the CLAUDE_PROJECT_DIR fallback this function
    # gained is asserted directly, in `test_guard_entrypoints_agree`, by driving BOTH
    # entrypoints in three environments and requiring them to agree.
    "util.main_checkout": "every fixture resolves through it, so neutering it crashes ten "
                          "groups rather than flipping assertions — measured, and reported "
                          "UNSCOREABLE. Its new fallback is covered by the entrypoint-agreement "
                          "assertions instead",
    "collide.tracked_files": "git listing; plan_waves is swept and consumes it",

    # Return an exit code rather than a finding. Their behaviour is asserted through the CLI
    # group by exit code, which is the contract callers actually depend on.
    "cli.main": "dispatch; asserted by every CLI-group exit code",
    "cli.cmd_campaign": "CLI wrapper over config.bind_session; its effect is asserted through "
                        "what a second process RESOLVES — two agents in one checkout each "
                        "reading their own campaign — which is stronger than mutating the "
                        "wrapper, and its refusals (no session id, no name) are driven directly",
    "cli.cmd_claim": "CLI wrapper over graph.claim; exit code asserted",
    # The roles seam's three verbs, arriving with that work. Excused as wrappers ONLY because
    # the suite drives each as a real subprocess and asserts its exit code and its output --
    # checked, not assumed: `role claim` is driven for a free seat, a taken seat and an unknown
    # role; `whoami` in both human and --porcelain form. The underlying policy they wrap
    # (roles.validate, roles.roster, roles.enforced_lines, roles.crawler_leaf) is swept above.
    # Named one key at a time: an unqualified reason here once excused a second function that
    # returned [] unconditionally, so a shared reason is how an unfailable accept hides.
    "cli.cmd_whoami": "CLI wrapper; the announcement's content is asserted by name in both "
                      "human and --porcelain form, and roles.enforced_lines IS swept",
    "cli.cmd_role_claim": "CLI wrapper over the roster; driven for a free seat, a seat already "
                          "held and an unknown role, with exit codes asserted",
    "cli.cmd_role_release": "CLI wrapper; its effect is asserted through roles.roster, which "
                            "IS swept, rather than through this function's own return",
    "cli.cmd_lock_acquire": "CLI wrapper; lock state asserted directly",
    "cli.cmd_lock_guard": "CLI wrapper; exit 2/0 asserted in the CLI group",
    "cli.cmd_worktree_guard": "CLI wrapper over lease.guard, which IS swept. Its exit 2 and its "
                              "fail-open exit 0 are BOTH asserted end to end through the shim, "
                              "from inside a real linked worktree. WHAT THAT DOES NOT COVER: "
                              "the payload plumbing between stdin and lease.guard — a bug that "
                              "read the wrong key would allow everything, and the shim tests "
                              "supply a well-formed payload, so they would not see it.",
    "cli.cmd_self": "CLI wrapper over pin.pin / pin.read_pin, both of which ARE swept. Its own "
                    "decisions are exit codes, and both branches are asserted THROUGH the CLI: "
                    "0 on a clean pin, 2 on a directory edited since it was pinned; and the "
                    "updated-in-place vs first-pin line, read from pin.pin's `replaced`, is "
                    "asserted through the CLI both ways. WHAT THAT "
                    "DOES NOT COVER: the two argument refusals (--pin without --dest, --dest "
                    "without either), which are asserted nowhere.",
    "lease._register_locked": "the shared body of register_guard and register_stop_trigger, "
                              "split out so the whole read-modify-write sits under one file "
                              "lock. Stubbing register_guard (which IS swept) neuters it.",
    "lease._registration": "the shared reader behind _guard_registration and "
                           "_stop_registration. An always-None answer makes `doctor` report "
                           "both gates unregistered and makes register_* write a duplicate — "
                           "both loud, and both asserted through guard_health, which IS swept.",
    "cli.cmd_dispatch_guard": "CLI wrapper over dispatch.dispatch_guard, which IS swept below. "
                              "It reads a hook payload and maps the verdict onto exit codes; "
                              "the decision it reports is not made here.",
    "cli.cmd_worktree_register": "CLI wrapper over lease.register_guard, which IS swept. Its "
                                 "effect is asserted end to end through install.sh, on the "
                                 "UPGRADE path that had the bug: a repo with an existing config "
                                 "comes out registered, keeps its own hooks, and a second run "
                                 "adds nothing. WHAT THAT DOES NOT COVER: its exit 2 on an "
                                 "unwritable/unparseable settings file, asserted nowhere.",
    "lease._guard_registration": "private; reached only through guard_health, which IS swept, "
                                 "and both of its answers (registered / not) are asserted there",
    "campaign._child_pids": "pgrep's answer, or util.child_pids when pgrep cannot look. The "
                            "kernel half IS swept as util.child_pids; the pgrep half is what "
                            "every existing _children_since and jobs_before assertion runs on. "
                            "test_process_readers_where_ps_and_pgrep_are_refused asserts both "
                            "halves give the same children.",
    "util._argv_text": "FORMATTING: rebuilds ps's escaped command text from argv. Asserted "
                       "directly: the refused-ps group compares its output with ps's for a "
                       "command holding a newline, a tab and control bytes.",
    "util._bsdinfo": "the libproc half of util.proc_info, which IS swept. HONEST GAP: a stubbed "
                     "_bsdinfo is masked inside proc_info, because the sysctl half answers the "
                     "same three fields; only the asserted control that libproc refuses pid 1 "
                     "and _libproc_row's own callers would notice it.",
    "cli.cmd_integrate": "CLI wrapper over campaign.integrate, which is asserted directly",
    "cli.cmd_integration_commit": "CLI wrapper over declare_integration, asserted directly",

    "dispatch._fired_rule": "private; reached only through model_source and provider_source, "
                            "which ARE swept. Its None (no rule fired) is the answer for every "
                            "leaf no lane rule names, asserted through both.",

    # Honest gaps. Named rather than excused, because a false exclusion is the failure this
    # file is about and an admitted hole is worth more than a tidy list.
    "harness.inject_conflicts": "REPORTING over the rule, not the rule. It is a loop that\n                                 calls harness.owns_path, which IS swept — sweeping the\n                                 wrapper would count the same predicate twice and read as\n                                 more coverage than exists.",
    "cli.cmd_overlap": "A COMMAND, not a producer — it formats what collide.overlap\n                       returns and chooses an exit code. collide.overlap carries the\n                       rule and is swept above; sweeping the printer too would count\n                       one finding twice.",
}


# MUTANTS OF THE VENDORED PAYLOAD, which is not product and so has no function key for the
# accounting to hold: kept apart from TARGETS for that reason alone, and swept by the same loop.
# Each one manufactures a payload shape a cross-layer check in run.py must FAIL on, because the
# alternative it replaced was a skip — and a skip is what a check that has stopped looking
# prints. Only the temporary copy is mutated; .game_loop/ itself is never written.
PAYLOAD_TARGETS = [
    # The exit map stops being a literal anyone can read, while game_loop keeps a working one:
    # `_UNDECLARED = WORKTREE_EXIT = {...}` still runs, so the only assertion that can flip is
    # the one asking whether showrunner found the map. That check once named a single file and
    # skipped, unnoticed, after the map moved out of it.
    ("the exit map the payload declares", "payload.WORKTREE_EXIT",
     ".game_loop/bin/_gl_impl.py",
     r"(\n)(?=WORKTREE_EXIT = \{)",
     "_UNDECLARED = "),
    # One blank line above `EDITED_F=` slides every guard citation from 362 on by one, which is
    # the shape of every real slide here — an upstream insertion, with the prose untouched.
    ("a guard line inserted above every citation", "payload.guard-line-shift",
     ".game_loop/bin/guard-writes-impl.sh",
     r"(\n)(?=EDITED_F=)",
     "\n"),
]


# MUTANTS OF THE CLAIMS THAT CITE THE PAYLOAD: one BOUNDARY.md citation moved by one line, each
# in a form the cited-line check once did not read — an ungoverned bullet (705, 711), "at N"
# (1999, 3508, 471) and an unanchored one (1183). All six were eight lines stale at once and the
# check passed. The match consumes the last digit, so the stub replaces it rather than appends.
# EACH SCORES 3 AND IS REALLY 2. The third kill is run.py's check that every anchor here still
# matches its file — which a mutated BOUNDARY.md no longer does — so it measures the sweep, not
# the claim. The two real ones are the cited-line assertion naming the moved number and the
# shift-by-one control finding the citation's true line one away. ACCEPTED AS THIN, declared
# rather than inflated: both are the one rule, and a single slid number has no third behaviour.
PAYLOAD_TARGETS += [
    ("BOUNDARY cites 770 as 771", "boundary.cite.770", "docs/BOUNDARY.md",
     r"(\(line 77)0\)", "1)"),
    ("BOUNDARY cites 776 as 777", "boundary.cite.776", "docs/BOUNDARY.md",
     r"(\(line 77)6,", "7,"),
    ("BOUNDARY cites 2089 as 2090", "boundary.cite.2089", "docs/BOUNDARY.md",
     r"(assigned at 20)89", "90"),
    ("BOUNDARY cites 3651 as 3652", "boundary.cite.3651", "docs/BOUNDARY.md",
     r"(consumed at 365)1", "2"),
    ("BOUNDARY cites 510 as 511", "boundary.cite.510", "docs/BOUNDARY.md",
     r"(stated at 51)0", "1"),
    ("BOUNDARY cites 1266 as 1267", "boundary.cite.1266", "docs/BOUNDARY.md",
     r"(guard-writes-impl\.sh:126)6", "7"),
]


# MUTANTS OF THE INSTALLER, which is shell and so has no function key either; the same regex
# anchors reach it. `install.sh --ref` exports the ref's tree: installing the clone's WORKING
# TREE instead runs, succeeds, stamps the ref's sha, and leaves the clone untouched, so only an
# assertion about WHICH code landed can flip.
PAYLOAD_TARGETS += [
    ("--ref exports the working tree", "install.ref-export",
     "install.sh",
     r"(\n)(?=  git -C \"\$SRC\" archive --format=tar \"\$REF_SHA\")",
     '  (cd "$SRC" && tar --exclude=.git -cf - .) | tar -x -C "$EXPORT"; : # '),
]


# DERIVED from TARGETS, never mirrored. A hand-kept parallel set drifts in the silent
# direction: delete a target, leave its key, and a candidate reads as covered while nothing
# sweeps it.
SWEPT_KEYS = {t[1] for t in TARGETS}


def all_functions():
    """Every module.function that exists, so a declaration naming a vanished one is caught."""
    names = set()
    for module, path in python_sources():
        names.update(q for q, _ in _qualified(module, ast.parse(open(path).read())))
    return names


# A MUTANT THAT HANGS MEASURES NOTHING, AND WAITING FOR IT MEASURES NOTHING EITHER. A stub that
# returns the wrong shape can put a caller into a poll that never ends — `settled_state` and
# `lock run` both wait on something — and without a deadline the sweep stops at that producer
# forever, which reads to whoever started it as "still running" rather than as a result.
#
# THE MUTANTS' DEADLINE COMES FROM THE BASELINE, measured on this machine minutes earlier, not
# from a constant: the suite grows, and a fixed bound it outgrows times out on the baseline
# itself. Twice the baseline plus a minute leaves room for a mutant that only adds work (an
# ignored cache) on a machine shared with other sessions. The baseline has nothing to measure
# against, so it gets its own, much larger bound. `MUTATE_SUITE_DEADLINE` (seconds) overrides
# both.
SUITE_CMD = [sys.executable, os.path.join("test", "run.py")]
BASELINE_DEADLINE = 3600
MIN_MUTANT_DEADLINE = 120


def env_deadline():
    """`MUTATE_SUITE_DEADLINE` as seconds, or None when it is unset or empty."""
    raw = os.environ.get("MUTATE_SUITE_DEADLINE")
    return int(raw) if raw else None


def baseline_deadline():
    return env_deadline() or BASELINE_DEADLINE


def mutant_deadline(baseline_sec):
    """Seconds a mutant's suite may run: the override if set, else twice the measured baseline
    plus a minute, and never under MIN_MUTANT_DEADLINE."""
    return env_deadline() or max(MIN_MUTANT_DEADLINE, int(baseline_sec * 2) + 60)


def run_suite(cwd, deadline, cmd=None):
    try:
        proc = subprocess.run(cmd or SUITE_CMD, cwd=cwd, capture_output=True, text=True,
                              timeout=deadline)
    except subprocess.TimeoutExpired:
        # Reported as its own outcome rather than as zero kills. "Nothing noticed" and "nothing
        # finished" are the same number and opposite findings — the second is unscoreable.
        return None, None, ("HUNG — the suite did not finish within %ss under this mutant, so "
                            "no assertion was measured. A stub that makes a caller poll forever "
                            "produces this; fix the stub or give the producer a bounded one."
                            % deadline)
    m = re.search(r"RESULT: (\d+) passed, (\d+) failed", proc.stdout)
    if not m:
        return None, None, proc.stdout[-800:]
    return int(m.group(1)), int(m.group(2)), proc.stdout


def baseline_refusal(b_out, deadline):
    """Why the sweep cannot start from a baseline run that gave no counts. One that ran out of
    time says THAT, never "no RESULT line": the remedy is a larger bound, not a fix to the
    suite."""
    if isinstance(b_out, str) and b_out.startswith("HUNG"):
        return ("the BASELINE suite did not finish within %ss, so no mutant was run. Set "
                "MUTATE_SUITE_DEADLINE (seconds) above how long `test/run.py` takes here."
                % deadline)
    return "baseline suite did not report a RESULT line; fix that first"


def failing(output):
    """The SET OF ASSERTION NAMES that failed. Names, not a count.

    A count moves for reasons that have nothing to do with the mutation — one flaky
    failure in the mutated run reads as coverage the suite does not have. What proves an
    assertion noticed is that it FLIPPED: passing unmutated, failing mutated. So the kill
    set is a set difference over names, and the baseline is subtracted from every run.
    """
    return {l[8:].strip() for l in output.splitlines() if l.startswith("  FAIL  ")}


def crashed_groups(output):
    """Groups that died mid-run. A kill count from such a run is NOT a coverage measure.

    A neutered producer often returns None where callers subscript it, and an exception takes
    the whole GROUP down: test/run.py catches it, records one "group crashed" entry, and the
    group's remaining assertions never execute. So the mutant produces exactly ONE new FAIL
    line, and every assertion that would have flipped is simply absent from the run.

    The number that comes out is not high or low — it is meaningless, and it reads as THIN,
    which is a verdict about the SUITE. It sent me strengthening a detector that was already
    covered by three assertions, none of which had run.

    This file's docstring has warned about mutants killed by crashing since it was written.
    Prose did not stop it happening; a check does. Reported separately so nobody reads a
    crash-shaped run as evidence of anything.
    """
    # index 1: the line is "  FAIL  <group> crashed: <exc>", and split() drops the
    # leading spaces — [2] picked the literal word "crashed:" for every group.
    return {l.split()[1] for l in output.splitlines()
            if l.startswith("  FAIL  ") and " crashed:" in l}


def accounting():
    """The denominator checks only — no mutation, no suite runs. Seconds, not minutes.

    Separated so it can gate a release. The full sweep cannot: it runs the whole suite once
    per target, and a gate that slow is a gate somebody routes around. These three checks are
    the ones that catch a producer arriving without a decision, and they need no suite at all.
    """
    problems = 0
    outside = unscanned_python()
    if outside:
        print("PYTHON THE SWEEP NEVER PARSES — extend PRODUCT_ROOTS or declare it not product:")
        for f in outside:
            print("  %s" % f)
        problems += 1
    stale = sorted((SWEPT_KEYS | set(NOT_SWEPT)) - all_functions())
    if stale:
        print("STALE DECLARATIONS — these name functions that no longer exist:")
        for k in stale:
            print("  %s" % k)
        problems += 1
    unaccounted = sorted(set(candidates()) - SWEPT_KEYS - set(NOT_SWEPT))
    if unaccounted:
        print("UNACCOUNTED CANDIDATES — sweep them, or exclude them in NOT_SWEPT with a reason:")
        for c in unaccounted:
            print("  %s" % c)
        problems += 1
    # AN EXCLUSION THAT NAMES A REMEDY IS A DEBT, NOT A DECISION. Eight entries here read
    # "SHOULD BE SWEPT, IS NOT YET" — each one a work item wearing an exclusion's clothes — and
    # because they were excused the accounting counted them as ACCOUNTED FOR and printed
    # "0 unaccounted". The tool that would have chased the debt was the tool hiding it.
    #
    # Printed as a QUEUE rather than made an error: they are genuinely accounted for, and
    # failing on them would either stop the sweep or teach somebody to soften the wording, which
    # would lose the only thing that makes them findable. A note that names a REMEDY has a
    # done-state; one that names a REASON does not.
    owed = sorted(k for k, v in NOT_SWEPT.items() if "SHOULD BE SWEPT" in v)
    if owed:
        print("OWED — excluded with a reason that names its own remedy (%d):" % len(owed))
        for k in owed:
            print("  %-28s %s" % (k, NOT_SWEPT[k].split("—", 1)[-1].strip()[:74]))
        print("  These count as accounted, deliberately. They are not resolved.")
    if not problems:
        print("accounting ok: %d files, %d candidates, %d swept, %d excluded, 0 unaccounted, "
              "0 stale, 0 unscanned"
              % (len(python_sources()), len(candidates()), len(SWEPT_KEYS), len(NOT_SWEPT)))
    return 1 if problems else 0


# A PRODUCER WHOSE ONLY COVERAGE LIVES BEHIND AN OPTIONAL BINARY. Stated per producer rather
# than guessed, because the sweep cannot see WHY a group skipped — and a wrong guess here would
# convert a real hole into a reassurance, which is the direction that costs.
NEEDS_BINARY = {
    "stale_claims (reap's evidence, BrGraph)": "br",
}


def apply_anchor(src, pattern, stub):
    """Splice a neutering stub in after the anchor. Returns (new_text, times_applied).

    EXTRACTED SO THE REFUSAL CAN BE TESTED. The `n != 1` branch is what stops a renamed
    producer from reading as a clean sweep — and it lived inline in `main()`, which runs the
    entire sweep, so nothing could reach it. It was described in three comments and exercised
    by nothing.

    That is the shape wcs hit and fixed the same way: their lock reader was unreachable where
    it sat because the script exited before it, so they moved it out to be fed a state
    directly. A refusal nobody can invoke is a refusal nobody has seen work.
    """
    hits = len(re.findall(pattern, src))
    if hits > 1:
        # AMBIGUOUS IS NOT APPLIED. `count=1` silently neuters the FIRST match and leaves the
        # rest running, so a name implemented twice — `graph.stale_claims` is a method on TWO
        # backends here — scores as covered on the strength of mutating one of them. The other
        # can be entirely unprotected and the number never moves.
        #
        # Named by game_loop's auditor as one of three refusal modes a sweep owes; this file
        # had only the first.
        return src, -hits
    if not stub:
        # APPLIED AND CHANGED NOTHING is the third refusal a sweep owes, and here it can only
        # arise ONE way. The replacement is `group(1) + stub`, an INSERTION, so the text always
        # grows unless the stub is empty — I added a `new == src` branch for this and then
        # measured it unreachable: 69 targets, shortest stub 40 characters.
        #
        # A defensive branch that cannot fire is gameloop's `or` — belt-and-braces that does
        # nothing, or worse. So the unreachable check is gone and the INVARIANT that makes it
        # unreachable is enforced instead, which is a thing that can actually be violated by a
        # future edit.
        return src, 0
    return re.subn(pattern, lambda m: m.group(1) + stub, src, count=1)


def main():
    if "--accounting" in sys.argv:
        return accounting()
    only = None
    if "--target" in sys.argv:
        only = sys.argv[sys.argv.index("--target") + 1]

    # THE COPY IS THE SAFETY PROPERTY, NOT AN IMPLEMENTATION DETAIL. Every mutation lands in a
    # throwaway tree, so there is no restore step for a SIGKILL to skip and no window in which
    # this repo holds a deliberately broken file. llm_chat lost hours to the other design: a
    # sweep that mutated in place, a kill that missed the `finally`, and four broken files left
    # in a live tree looking like ordinary work.
    #
    # It also makes staleness UNREACHABLE rather than merely detected — the tree under test is
    # copied from source at the moment of the run, so a mutant can never be measured against
    # bytes that no longer exist. A neighbouring project lost a day to the detected-too-late
    # version of that: three false conclusions in a row, each reporting a real change as having
    # had no effect, every one of them against a green suite.
    #
    # The tempting edit is "why copy the whole repo 21 times, just mutate and restore" — it
    # reads as a speedup and it is how both of those failures are reintroduced.
    base_dir = tempfile.mkdtemp(prefix="mutate-base-")
    shutil.copytree(ROOT, os.path.join(base_dir, "s"), symlinks=True,
                    ignore=shutil.ignore_patterns(".worktrees", "*.db", "scratch"))
    b_deadline = baseline_deadline()
    b_started = time.time()
    b_pass, b_fail, b_out = run_suite(os.path.join(base_dir, "s"), b_deadline)
    b_took = time.time() - b_started
    shutil.rmtree(base_dir, ignore_errors=True)
    if b_pass is None:
        print(baseline_refusal(b_out, b_deadline))
        return 2
    deadline = mutant_deadline(b_took)
    baseline_failures = failing(b_out)
    # REFUSE ON A RED BASELINE. This printed "baseline: 357 passed, 1 failed" and swept anyway,
    # and the numbers it produced were wrong in the direction nobody checks: a kill is
    # `failing(mutant) - baseline_failures`, so an assertion that was ALREADY failing can never
    # count as one. Every producer covered only by such assertions reads UNPROTECTED — the
    # instrument reporting a coverage hole it had just created itself.
    #
    # It happened here, on a copy: an edit landed after the last green run and the sweep, whose
    # tree is a fresh copytree of this one, picked it up while the terminal still showed green.
    # The tell was the one that always works — the number contradicted something already
    # observed directly, a producer that had assertions written for it the same hour.
    #
    # WHAT THIS INSTRUMENT STILL CANNOT SEE, since a refusal is not a blind spot: a mutation
    # killed by CRASHING rather than by being caught (a neutered producer must return the
    # reassuring answer, not fail to return one); anything reached only through the two skipped
    # groups; and any assertion whose subject is this file.
    if b_fail:
        print("REFUSING TO SWEEP — the baseline is not green (%d failing), so every number "
              "below would be computed against it:" % b_fail)
        for name in sorted(baseline_failures)[:10]:
            print("  %s" % name[:100])
        print("\nA kill is measured as 'fails under the mutant, did not fail before'. An "
              "assertion already failing can never count as one, so a producer covered only "
              "by those reads as UNPROTECTED and the tool reports a hole it invented.\n"
              "Fix the suite, then sweep. A number from a red baseline is worse than none.")
        return 2
    # Default-deny: a candidate nobody decided about fails the run. Without this the target
    # list is a denylist that nobody audits, which is this tool having the very defect it
    # exists to find — a producer nobody added is uncovered AND invisible as a gap.
    cands = set(candidates())
    # A stale declaration is the same defect pointing the other way: an exclusion whose
    # function is gone silently shrinks nothing today and silently covers a FUTURE function
    # that happens to reuse the name.
    outside = unscanned_python()
    if outside:
        print("PYTHON THE SWEEP NEVER PARSES — extend PRODUCT_ROOTS or declare it not product:")
        for f in outside:
            print("  %s" % f)
        return 1
    exists = all_functions()
    stale = sorted((SWEPT_KEYS | set(NOT_SWEPT)) - exists)
    if stale:
        print("STALE DECLARATIONS — these name functions that no longer exist:")
        for k in stale:
            print("  %s" % k)
        return 1
    unaccounted = sorted(cands - SWEPT_KEYS - set(NOT_SWEPT))
    print("candidates derived from source: %d  ·  swept: %d  ·  excluded with a reason: %d"
          % (len(cands), len(SWEPT_KEYS & cands), len(set(NOT_SWEPT) & cands)))
    if unaccounted:
        print("\nUNACCOUNTED CANDIDATES — sweep them, or exclude them in NOT_SWEPT with a "
              "reason:")
        for c in unaccounted:
            print("  %s" % c)
        return 1
    print("baseline: %d passed, %d failed in %ds; each mutant's suite may run %ds%s\n"
          % (b_pass, b_fail, b_took, deadline,
             " (MUTATE_SUITE_DEADLINE)" if env_deadline() else ""))
    print("%-34s %8s   %s" % ("producer neutered", "killed", "verdict"))
    print("-" * 78)

    # UNSCOREABLE IS NOT THIN, and they were printed under one heading. A producer whose
    # mutant CRASHED a group has no measurement at all — its remaining assertions never ran —
    # while a THIN one was measured and came back low. Filing the first under "thinly covered"
    # mislabels the exact category the crashed-group detector was built to separate out.
    weak, unscoreable = [], []
    # A --target that matches nothing swept NOTHING and then printed "every producer above is
    # noticed", which is a clean bill of health for a run that did no work. Found by typing a
    # KEY where the filter only ever read the label. Both are matched now, and matching zero
    # is an error rather than a quiet success — the whole point of this tool is that a check
    # which cannot fail is worse than no check.
    # SEVERAL FILTERS, ONE BASELINE: `--target 'a|b'` sweeps what matches any of them. Each
    # filter must match something on its own, so a typo in one is not hidden by the others.
    wants = [w.lower() for w in only.split("|") if w] if only else []

    def wanted(name, key, w=None):
        return any(x in name.lower() or x in key.lower() for x in ([w] if w else wants))

    if only:
        for w in wants:
            if not any(wanted(t[0], t[1], w) for t in TARGETS + PAYLOAD_TARGETS):
                print("--target %r matched no producer. Names and keys available:" % w)
                for name, key, _r, _p, _s in TARGETS + PAYLOAD_TARGETS:
                    print("  %-34s %s" % (name, key))
                return 1
    for name, _key, relpath, pattern, stub in TARGETS + PAYLOAD_TARGETS:
        if only and not wanted(name, _key):
            continue
        work = tempfile.mkdtemp(prefix="mutate-")
        tree = os.path.join(work, "s")
        shutil.copytree(ROOT, tree, symlinks=True,
                        ignore=shutil.ignore_patterns(".worktrees", "*.db", "scratch"))
        target = os.path.join(tree, relpath)
        with open(target) as fh:
            src = fh.read()
        new, n = apply_anchor(src, pattern, stub)
        if n < 0:
            print("%-34s %8s   AMBIGUOUS — the anchor matched %d times; count=1 would have "
                  "neutered only the first and left the rest running"
                  % (name, "-", -n))
            unscoreable.append((name, 0, "the anchor matched %d times, so a mutation would "
                                         "have covered only one of them" % -n))
            shutil.rmtree(work, ignore_errors=True)
            continue
        if n != 1:
            # A named producer that no longer exists is UNPROTECTED, not a skip. A sweep that
            # shrugs at a rename is a check that cannot fail — which is precisely the defect
            # the sweep exists to find, arriving inside the sweep itself.
            print("%-34s %8s   NOT FOUND — the anchor matched nothing (renamed? removed? "
                  "over-escaped?)" % (name, "-"))
            # UNSCOREABLE, not thin. This line USED to say UNPROTECTED and file the producer
            # among the thinly-covered, which reads as "nothing notices this" — a hole, stated
            # about code the sweep never mutated. It is the same conflation the CRASHED case
            # had: no measurement was taken. Caught by hitting it — an anchor that arrived
            # double-escaped reported a real, well-tested producer as UNPROTECTED, and the
            # summary heading was where I believed it.
            unscoreable.append((name, 0, "the anchor matched nothing, so nothing was mutated"))
            shutil.rmtree(work, ignore_errors=True)
            continue
        with open(target, "w") as fh:
            fh.write(new)
        p, f, out = run_suite(tree, deadline)
        shutil.rmtree(work, ignore_errors=True)
        if p is None:
            hung = isinstance(out, str) and out.startswith("HUNG")
            print("%-34s %8s   %s" % (name, "-",
                                      "SUITE HUNG (no measurement taken)" if hung
                                      else "SUITE CRASHED (stub may not parse)"))
            unscoreable.append((name, 0, "the suite hung" if hung
                                else "the suite did not run — the stub may not parse"))
            continue
        # Only assertions that FLIPPED count. Anything already failing unmutated is noise.
        killed = failing(out) - baseline_failures
        f = len(killed)
        # A group that crashed under the mutant took its remaining assertions with it, so this
        # count is not comparable with any other. Said before the verdict rather than beside it.
        crashed = crashed_groups(out) - crashed_groups(b_out)
        if crashed:
            print("%-34s %8d   CRASHED (%s) — this count is NOT a coverage measure: the group "
                  "died and its remaining assertions never ran. Make them fail rather than "
                  "raise (`or {}` on a possibly-None result), then re-sweep."
                  % (name, f, ", ".join(sorted(crashed))))
            unscoreable.append((name, f, "group(s) crashed: %s" % ", ".join(sorted(crashed))))
            continue
        # 3+ is comfortable; 1-2 is thin and worth naming rather than rounding up to "ok";
        # 0 is the real defect. Reporting thin as ok would be the same rounding-up this whole
        # exercise exists to refuse.
        # A SKIPPED GROUP'S ZERO IS NOT AN UNCOVERED PRODUCER'S ZERO, and the sweep could not
        # tell them apart. `BrGraph.stale_claims` scored 0 kills here and read as UNPROTECTED —
        # but `br` is not on PATH, so the group that covers it SKIPS, and no measurement was
        # taken at all. Same identity element as everything else: nothing noticed, and nothing
        # ran, produce the same number.
        #
        # Surfaced only because an ambiguous anchor was split: the pair had been scoring 7 on
        # the strength of the SqliteGraph half, so this producer's zero had never been visible.
        need = NEEDS_BINARY.get(name)
        if f == 0 and need and not shutil.which(need):
            print("%-34s %8d   UNMEASURABLE HERE — `%s` is not installed, so the group that "
                  "covers this SKIPS. Nothing was measured; this is not a coverage hole."
                  % (name, f, need))
            unscoreable.append((name, 0, "`%s` absent, so the covering group skipped" % need))
            continue
        if f == 0:
            verdict = "UNPROTECTED — nothing notices"
        elif f <= 2:
            verdict = "THIN — only %d assertion(s) notice" % f
        else:
            verdict = "ok"
        if f <= 2:
            weak.append((name, f))
        print("%-34s %8d   %s" % (name, f, verdict))

    print()
    if unscoreable:
        print("UNSCOREABLE producers (no measurement was taken — not a coverage result):")
        # THE TEMPLATE ASSUMED ONE CAUSE. "N killed before it died" describes a crashed group
        # and reads as nonsense for an anchor that never matched or a group that skipped — and
        # a summary line that does not fit its case is one a reader stops trusting. Each
        # unscoreable now states its own reason as the sentence rather than as a parenthetical
        # after a fixed phrase.
        for name, f, why in unscoreable:
            print("  %-32s %s" % (name, why))
            if f:
                print("  %-32s   (%d assertion(s) had flipped before the measurement stopped)"
                      % ("", f))
        print("  These are NOT coverage results. Until each is scoreable, the number beside it")
        print("  is a floor from a run that stopped early, or no run at all.")
        print()
    unprotected = [w for w in weak if w[1] == 0]
    if weak:
        print("Thinly covered producers (2 or fewer assertions notice):")
        for name, f in weak:
            print("  %-32s %d%s" % (name, f, "   <-- UNPROTECTED" if f == 0 else ""))
        print("\nThe remedy is chosen by what the check has on its happy path:")
        print("  speaks when it permits  -> assert the reason")
        print("  silent when it permits  -> make it carry a mark, assert the mark advanced")
        print("  a pure observation      -> pair it with a positive control in the same call")
        print("Add a companion assertion, never a replacement: the original is not false,")
        print("only unsupported, and rewriting it loses the restraint claim it encodes.")
        # Thin is information; only UNPROTECTED is a failure. A sweep that nags on thin
        # coverage is one that gets run with its output ignored.
        return 1 if (unprotected or unscoreable) else 0
    if unscoreable:
        return 1
    print("Every producer above is noticed by at least two assertions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
