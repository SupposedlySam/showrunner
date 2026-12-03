"""`add` and `spawn`: name the merged PRs of every issue a leaf body cites (#124).

THE INCIDENT. A leaf was dispatched for an owner call on issue #308. PR #312 had shipped that call
the day before; the issue stayed open on purpose for a follow-up, so its comments still read as
owed, and the merged PR was visible only in the issue's timeline. A Crawler ran for minutes on
work that already existed.

PRINT, NEVER REFUSE. A deliberate follow-up on the same issue is legitimate, so this only says
what it found. Every cited issue gets a line, and each line is one of three answers:
  - the merged PRs, by number and title;
  - "checked, no merged PR" — the only answer silence would otherwise be mistaken for;
  - "could NOT check", with why. Offline, rate-limited, gh missing, a remote not on GitHub and
    the time budget running out all land here, and none of them reads as "none merged".

WHICH REPO. A bare `#N` means the repo of the campaign's base remote: the remote of
`spawn.default_base` when it names one, else origin (`prproof.base_remote`). `owner/repo#N` means
that repo. URLs are not parsed — a link is read by whoever follows it.

SOURCES. One GraphQL call per repo asks each cited number's timeline for closing,
cross-referencing and connected PRs with their merge state; a number that is itself a merged PR
counts as its own. When that call fails, and only for the base repo, `git log --grep` on the
remote's default branch says which commits mention `#N` — printed beside the failure, never in
place of it, because a squash merge titled `(#312)` names the PR, not the issue, so an empty log
proves nothing.

BOUNDED. At most CAP issues are looked up; the rest are listed as not checked. Each gh call has
CALL_TIMEOUT seconds, and no call starts after DEADLINE seconds have passed, so a body citing many
repos cannot hold `add` for more than about DEADLINE + CALL_TIMEOUT.
"""

import json
import re
import time

from . import prproof
from .util import git, run

CAP = 10
CALL_TIMEOUT = 15
DEADLINE = 30
TIMELINE = 100

# `#12` or `owner/repo#12`, not `&#39;`, a `path#12` anchor or `##12`.
_CITE = re.compile(r"(?<![\w&#/.-])(?:([A-Za-z0-9][\w.-]*)/([\w.-]+))?#(\d+)\b")

_PR = "... on PullRequest { number title merged repository { nameWithOwner } }"


def cited(body):
    """[(owner or None, repo or None, number)] in first-cited order, without repeats."""
    seen, out = set(), []
    for owner, repo, n in _CITE.findall(body or ""):
        key = ((owner or None), (repo or None), int(n))
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _query(owner, repo, numbers):
    items = "\n".join(
        'i%d: issueOrPullRequest(number: %d) { __typename %s '
        '... on Issue { timelineItems(first: %d, itemTypes: [CROSS_REFERENCED_EVENT, '
        'CONNECTED_EVENT, CLOSED_EVENT]) { nodes { __typename '
        '... on CrossReferencedEvent { source { %s } } '
        '... on ConnectedEvent { subject { %s } } '
        '... on ClosedEvent { closer { %s } } } } } }'
        % (n, n, _PR, TIMELINE, _PR, _PR, _PR) for n in numbers)
    return 'query { repository(owner: "%s", name: "%s") {\n%s\n} }' % (owner, repo, items)


def _merged(node):
    """Every merged PR in one issueOrPullRequest node: {number: (repo, title)}."""
    found = {}

    def take(pr):
        if isinstance(pr, dict) and pr.get("merged") and pr.get("number"):
            found[pr["number"]] = ((pr.get("repository") or {}).get("nameWithOwner") or "",
                                   pr.get("title") or "")
    if node.get("__typename") == "PullRequest":
        take(node)
    for ev in ((node.get("timelineItems") or {}).get("nodes") or []):
        if isinstance(ev, dict):
            take(ev.get("source") or ev.get("subject") or ev.get("closer"))
    return found


def lookup(gh, owner, repo, numbers):
    """({number: answer}, None) or (None, why). One call for every number.

    An answer is {pr number: (repo, title)} of merged PRs (empty: checked, none), None when GitHub
    has no issue or PR with that number, or a string saying why that one number could not be
    read.

    A PARTIAL ANSWER IS STILL AN ANSWER. One unknown number makes gh exit 1 for the whole query
    while stdout carries every other alias, so the exit code alone would turn "#99999 does not
    exist" into "could not check" for the issues it was cited beside."""
    rc, out, err = run([gh, "api", "graphql", "-f", "query=" + _query(owner, repo, numbers)],
                       timeout=CALL_TIMEOUT)
    try:
        body = json.loads(out or "")
    except ValueError:
        body = None
    data = ((body.get("data") or {}).get("repository")
            if isinstance(body, dict) and isinstance(body.get("data"), dict) else None)
    if not isinstance(data, dict):
        errs = body.get("errors") if isinstance(body, dict) else None
        msg = (errs[0].get("message") if errs and isinstance(errs[0], dict) else None)
        first = msg or ((err or out or "").strip().splitlines() or ["no output"])[0]
        return None, "gh api failed (exit %d: %s)" % (rc, first[:160])
    errors = {}
    for e in (body.get("errors") or []):
        if isinstance(e, dict) and isinstance(e.get("path"), list) and len(e["path"]) > 1:
            errors[e["path"][1]] = e
    res = {}
    for n in numbers:
        alias = "i%d" % n
        node, e = data.get(alias), errors.get(alias)
        if isinstance(node, dict):
            res[n] = _merged(node)
        elif e and e.get("type") == "NOT_FOUND":
            res[n] = None
        else:
            res[n] = "gh api answered no data for it%s" % (
                " (%s)" % str(e.get("message"))[:160] if e else "")
    return res, None


def _default_branch(cfg, remote):
    rc, out, _ = git(["symbolic-ref", "--quiet", "--short", "refs/remotes/%s/HEAD" % remote],
                     cwd=cfg.root)
    if rc == 0 and out.strip():
        return out.strip()
    for b in ("main", "master"):
        if git(["rev-parse", "--verify", "--quiet", "refs/remotes/%s/%s" % (remote, b)],
               cwd=cfg.root)[0] == 0:
            return "%s/%s" % (remote, b)
    return None


def _git_mentions(cfg, ref, n):
    """[oneline] of commits on `ref` mentioning #n, or None when the log could not be read."""
    if not ref:
        return None
    rc, out, _ = git(["log", "--oneline", "-E", "--grep", "#%d([^0-9]|$)" % n, "-n", "5", ref],
                     cwd=cfg.root)
    return [l for l in out.splitlines() if l.strip()] if rc == 0 else None


def report(cfg, body):
    """The lines to print for every issue `body` cites — [] only when it cites none."""
    cites = cited(body)
    if not cites:
        return []
    remote = prproof.base_remote(cfg, (cfg.get("spawn") or {}).get("default_base")
                                 if hasattr(cfg, "get") else None)
    b_owner, b_repo, b_why = prproof.github_repo(cfg, remote)
    gh = prproof.gh_bin()
    by_repo = {}
    for owner, repo, n in cites[:CAP]:
        key = (owner, repo) if owner else (b_owner, b_repo)
        by_repo.setdefault(key, []).append(n)
    lines, start = [], time.monotonic()
    for (owner, repo), numbers in by_repo.items():
        base = (owner, repo) == (b_owner, b_repo) or owner is None
        name = "%s/%s" % (owner, repo) if owner else (remote or "this clone")
        if owner is None:
            res, why = None, b_why
        elif not gh:
            res, why = None, "gh is not installed (or SHOWRUNNER_GH names nothing executable)"
        elif time.monotonic() - start > DEADLINE:
            res, why = None, "the %ds lookup budget ran out before this repo" % DEADLINE
        else:
            res, why = lookup(gh, owner, repo, numbers)
        ref = _default_branch(cfg, remote) if (base and remote) else None
        for n in numbers:
            lines.extend(_lines(cfg, name, n, res, why, ref))
    if len(cites) > CAP:
        lines.append("cited issues past the first %d were NOT checked: %s" % (
            CAP, ", ".join(("%s/%s#%d" % (o, r, n)) if o else "#%d" % n
                           for o, r, n in cites[CAP:])))
    return lines


def _lines(cfg, name, n, res, why, ref):
    tag = "%s#%d" % (name, n)
    if not why and isinstance(res.get(n), str):
        why = res[n]
    if why:
        out = ["%s: could NOT check for a merged PR — %s. This is not \"none merged\"."
               % (tag, why)]
        seen = _git_mentions(cfg, ref, n) if ref else None
        if seen:
            out.append("  %s mentions #%d in: %s" % (ref, n, "; ".join(seen)))
        elif seen == []:
            out.append("  %s has no commit mentioning #%d (a squash merge names its PR, not the "
                       "issue, so that proves nothing)" % (ref, n))
        return out
    prs = res.get(n)
    if prs is None:
        return ["%s: GitHub has no issue or PR with that number" % tag]
    if not prs:
        return ["%s: checked — no merged PR closes or references it" % tag]
    return ["%s: MERGED PR %s — check this leaf is not work that already landed"
            % (tag, "; ".join("#%d %s%s" % (p, ("%s " % r) if r and r != name else "",
                                              json.dumps(t))
                              for p, (r, t) in sorted(prs.items())))]
