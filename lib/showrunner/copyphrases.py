"""Copy phrases: `integrate` holds a leaf whose handback says it copied something.

A Crawler's handback often SAYS it copied: "stays card-local", "not shared yet", "mirrors X",
"copied from Y". A lead reads that as status and the copy merges. This reads the same words as a
question the lead has to answer before the branch lands: fix it, or accept it with a reason
(`integrate --accepts "<phrase>: <reason>"`).

WHAT IS READ: local text only — the leaf's close reason (the Crawler's handback) and the commit
messages on the branch being integrated (`base..branch`). No chat room is read, so integrate has
no chat-server dependency.

A PHRASE LIST IS A WEAK NET, and that is the honest description of this check. It catches the
words a Crawler uses when it knows it copied and says so. It does not catch a copy described in
other words, a copy nobody mentioned, or a copy in code with no prose at all. `add --matches`
is the structural check at close; this is the second net behind it. KNOWN_MISSES lists phrasings
known to walk past, so nobody mistakes a clean scan for "no copy".
"""

import re

from .util import git

# ONE LIST, IN ONE PLACE. (label, pattern). The label is what the output names and what an
# `--accepts` may cite; the matched text may be cited too. Every pattern is matched
# case-insensitively and wrapped in word boundaries, so "mirrors" hits and "mirrorset" does not.
# Extend it per project with the config key `copy_phrases.extra` (a list of patterns).
PHRASES = (
    ("stays local", r"(?:stays?|stayed|staying|kept|keeps?|keeping)\s+local"),
    ("X-local", r"\w+-local"),
    ("not shared yet", r"not\s+(?:yet\s+)?shared(?:\s+yet)?"),
    ("mirrors", r"mirror(?:s|ed|ing)"),
    ("copied from", r"copied\s+from"),
    ("copy of", r"cop(?:y|ies)\s+of"),
    ("duplicated", r"duplicat(?:ed|es|ing|ion)"),
    ("kept separate", r"(?:kept|keeps?|keeping|stays?|stayed)\s+separate"),
    ("inline copy", r"inlined?\s+copy"),
    ("local copy", r"local\s+copy"),
    ("copy-pasted", r"copy[- ]?past(?:e|ed|ing)"),
    ("forked from", r"forked\s+from"),
)

# STATED BESIDE THE LIST because a reader deciding whether a clean scan means "no copy" is
# standing here. Each of these describes a copy and matches nothing above.
KNOWN_MISSES = (
    "kept it self-contained",
    "its own version",
    "a parallel implementation",
    "re-implemented the same logic",
    "a copy described in code and never mentioned in prose",
)

CONFIG_KEY = "copy_phrases"


def compiled(extra=()):
    """[(label, regex)] for the list plus `extra`. An invalid extra pattern raises ValueError:
    a phrase silently dropped is a guard that is quietly a no-op."""
    out = []
    for label, pat in list(PHRASES) + [(p, p) for p in (extra or ())]:
        try:
            out.append((label, re.compile(r"\b(?:%s)\b" % pat, re.IGNORECASE)))
        except re.error as e:
            raise ValueError("copy_phrases.extra: %r is not a valid pattern: %s" % (pat, e))
    return out


def extra_from(cfg):
    """The configured extra patterns, or ()."""
    data = getattr(cfg, "data", None) or {}
    section = data.get(CONFIG_KEY) or {}
    extra = section.get("extra") if isinstance(section, dict) else None
    if extra is None:
        return ()
    if not isinstance(extra, list) or not all(isinstance(x, str) and x for x in extra):
        raise ValueError("copy_phrases.extra must be a list of non-empty pattern strings")
    return tuple(extra)


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n(?=\s*[-*]\s)")


def _sentence(text, start, end):
    """The sentence a match sits in: bounded by sentence punctuation, a blank line or a list
    bullet, and squeezed to one line."""
    lo, hi = 0, len(text)
    for m in _SENTENCE_END.finditer(text):
        if m.end() <= start:
            lo = m.end()
        elif m.start() >= end:
            hi = m.start()
            break
    return " ".join(text[lo:hi].split())


def scan(text, where, phrases):
    """[{phrase, label, sentence, where}] — one per match, in text order."""
    hits = []
    if not text:
        return hits
    for label, rx in phrases:
        for m in rx.finditer(text):
            hits.append({"phrase": m.group(0), "label": label,
                         "sentence": _sentence(text, m.start(), m.end()),
                         "where": where, "_at": m.start()})
    hits.sort(key=lambda h: h["_at"])
    for h in hits:
        del h["_at"]
    return hits


def commit_messages(base, branch, cwd):
    """[(sha, message)] on base..branch, or None when git could not answer."""
    rc, out, _ = git(["log", "--format=%H%x00%B%x1e", "%s..%s" % (base, branch)], cwd=cwd)
    if rc != 0:
        return None
    msgs = []
    for rec in out.split("\x1e"):
        rec = rec.strip("\n")
        if not rec:
            continue
        sha, _, body = rec.partition("\x00")
        msgs.append((sha.strip(), body))
    return msgs


def _handback(reason):
    """The Crawler's own words from a close reason: the tags close appends are showrunner's."""
    return re.split(r"\s\[premise: ", reason or "", maxsplit=1)[0]


def leaf_hits(leaf, branch, base, cwd, phrases):
    """(hits, error). `error` is a sentence when the commit messages could not be read: the
    caller holds the leaf, because "could not look" is not "clean"."""
    hits = scan(_handback((leaf or {}).get("close_reason")), "close reason", phrases)
    msgs = commit_messages(base, branch, cwd)
    if msgs is None:
        return hits, ("the commit messages on %s..%s could not be read, so whether they say a "
                      "copy was made is unknown" % (base, branch))
    for sha, body in msgs:
        hits.extend(scan(body, "commit %s" % sha[:10], phrases))
    return hits, None


def parse_accepts(values):
    """[(phrase, reason)] from `"<phrase>: <reason>"` values. Raises ValueError naming the bad one."""
    out = []
    for v in values or ():
        phrase, sep, reason = (v or "").partition(":")
        phrase, reason = phrase.strip(), reason.strip()
        if not sep or not phrase or not reason:
            raise ValueError("--accepts %r must read \"<phrase>: <reason>\", with both parts "
                             "non-empty" % v)
        out.append((phrase, reason))
    return out


def read_accepts_file(path):
    """The non-blank, non-comment lines of an --accepts-file."""
    with open(path) as fh:
        return [ln.strip() for ln in fh if ln.strip() and not ln.strip().startswith("#")]


def accepted_by(hit, phrase):
    """Does an accepts naming `phrase` cover this hit? Matched text or list label, any case."""
    p = " ".join(phrase.split()).lower()
    return p in (" ".join(hit["phrase"].split()).lower(), hit["label"].lower())
