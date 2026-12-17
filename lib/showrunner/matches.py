"""`--matches`: does a leaf's diff share code with the component it was told to match?

A leaf meant to make one component match another ("this card is the feed card with a different
body") can be closed on a lookalike copy, and nothing in the proof gate notices: the copy is a
real artifact, freshly written, with real tests. This makes the question impossible to skip at
close. It does not judge the design.

TEXT-LEVEL AND APPROXIMATE, by design and in the docs. It reads the leaf's diff as text and
looks for one of a few kinds of contact with each named value. It does not parse a language,
resolve an import or follow a call. A pass means the diff touches the component in one of the
ways below; it does not mean the code is shared well. A refusal means none of them were found,
and the waiver exists for the case where the sharing is real and these tests cannot see it.

A PATH value passes when
  changed   the diff changes that file (or a file under it, for a directory)
  imported  an added line names the path or its basename, or an import-shaped added line names
            its module name (the basename without extension) on a word boundary
  used      a symbol newly defined in the diff is referenced in that file at the branch tip,
            and that file does not define the name itself

A SYMBOL value passes when
  referenced  an added line references the symbol on a word boundary
  shared      the diff changes the file that defines it at the tip, and an added line in another
              file references a symbol defined in that file, or defined on a changed line of it

A definition is never a reference: `class FeedCard` or `def render` in a lookalike names the
original without using it, so a definition-shaped match is cut out of a line before it is read.

The range is the leaf's base to its branch tip, the same `base...branch` range `close` already
reads for the galley line: three dots, so a base merged into the branch since does not count as
the leaf's own work. Committed work only — an uncommitted edit is not on the branch.
"""

import os
import re

from .util import git, git_names

# A definition, in the handful of shapes most languages share. Approximate on purpose: the
# docstring says what this is, and a parser per language would be a different feature.
DEF_RE = re.compile(
    r"\b(?:def|class|function|func|fn|struct|enum|interface|trait|type|typedef|mixin|"
    r"extension|const|let|var|val|fun)\s+([A-Za-z_]\w*)")
IMPORT_RE = re.compile(r"^\s*(?:import|from|export|use|using|require|#\s*include|part)\b"
                       r"|\brequire\s*\(")

PATH_TESTS = ("changed", "imported", "used")
SYMBOL_TESTS = ("referenced", "shared")


def leaf_range(cfg, leaf_id):
    """(base, branch, cwd): the range `close` reads for a leaf. One definition, two readers."""
    from . import campaign, worktree
    return (campaign.base_branch(cfg), worktree.branch_for(leaf_id), campaign.trunk(cfg))


def read_diff(base, branch, cwd):
    """{"files": [...], "added": {file: [lines]}, "removed": {file: [lines]}}, or None.

    None when git could not answer — a missing branch, an unknown base. The caller REFUSES on
    None: a diff this could not read is not a diff that shares nothing, and it is not one that
    shares something either.
    """
    rng = "%s...%s" % (base, branch)
    rc, files = git_names(["diff", "--no-renames", "--name-only", "-z", rng], cwd=cwd)
    if rc != 0:
        return None
    rc, out, _err = git(["-c", "core.quotePath=false", "diff", "--no-renames", "--no-color",
                         "--no-ext-diff", "-U0", rng], cwd=cwd)
    if rc != 0:
        return None
    added, removed, cur = {}, {}, None
    for line in out.splitlines():
        if line.startswith("+++ "):
            cur = line[6:] if line.startswith("+++ b/") else None
            continue
        if line.startswith("--- ") or line.startswith("diff --git"):
            continue
        if cur is None:
            continue
        if line.startswith("+"):
            added.setdefault(cur, []).append(line[1:])
        elif line.startswith("-"):
            removed.setdefault(cur, []).append(line[1:])
    return {"files": list(files), "added": added, "removed": removed}


def _word(name):
    return re.compile(r"(?<![\w$])%s(?![\w$])" % re.escape(name))


def _definitions(lines):
    return {m.group(1) for line in lines for m in DEF_RE.finditer(line)}


def _uses(line):
    """The line with its definitions cut out. A definition is not a reference: a lookalike that
    declares `class FeedCard` or `def render` again names the original without using it."""
    return DEF_RE.sub(" ", line)


def _at_tip(branch, path, cwd):
    """The file's text at the branch tip, or None if it is not there."""
    rc, out, _err = git(["show", "%s:%s" % (branch, path)], cwd=cwd)
    return out if rc == 0 else None


def _is_path(value, branch, cwd):
    """A value with a slash, or one that names a file or directory at the tip, is a path."""
    if "/" in value:
        return True
    rc, _o, _e = git(["cat-file", "-e", "%s:%s" % (branch, value)], cwd=cwd)
    return rc == 0


def _norm(path):
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/")


def check_path(value, diff, branch, cwd):
    """The name of the test that passed for a path value, or None."""
    path = _norm(value)
    if any(f == path or f.startswith(path + "/") for f in diff["files"]):
        return "changed"
    base = os.path.basename(path)
    stem = os.path.splitext(base)[0]
    mod = _word(stem)
    for lines in diff["added"].values():
        for line in lines:
            if path in line or base in line:
                return "imported"
            if stem and IMPORT_RE.search(line) and mod.search(line):
                return "imported"
    new = set()
    for lines in diff["added"].values():
        new |= _definitions(lines)
    text = _at_tip(branch, path, cwd)
    if text:
        # A name the file defines for itself is its own, not the diff's.
        tip = text.splitlines()
        uses = "\n".join(_uses(line) for line in tip)
        if any(_word(name).search(uses) for name in new - _definitions(tip)):
            return "used"
    return None


def _defining_files(symbol, branch, cwd):
    """Files at the tip with a definition-shaped line for `symbol`. [] if none or unreadable."""
    rc, out, _err = git(["grep", "-l", "-I", "-E",
                         r"(def|class|function|func|fn|struct|enum|interface|trait|type|typedef|"
                         r"mixin|extension|const|let|var|val|fun)[[:space:]]+%s([^A-Za-z0-9_]|$)"
                         % re.escape(symbol), branch, "--"], cwd=cwd)
    if rc != 0:
        return []
    prefix = branch + ":"
    return [l[len(prefix):] if l.startswith(prefix) else l for l in out.splitlines() if l]


def check_symbol(value, diff, branch, cwd):
    """The name of the test that passed for a symbol value, or None."""
    sym = value.strip()
    pat = _word(sym)
    for lines in diff["added"].values():
        if any(pat.search(_uses(line)) for line in lines):
            return "referenced"
    for home in _defining_files(sym, branch, cwd):
        if home not in diff["files"]:
            continue
        names = _definitions((_at_tip(branch, home, cwd) or "").splitlines())
        names |= _definitions(diff["added"].get(home, []) + diff["removed"].get(home, []))
        pats = [_word(n) for n in names]
        for f, lines in diff["added"].items():
            if f == home:
                continue
            if any(p.search(_uses(line)) for line in lines for p in pats):
                return "shared"
    return None


def check(values, base, branch, cwd):
    """{"passed": {value: (kind, test)}, "failed": {value: kind}, "files": [...], "range": str}

    or None when the diff could not be read at all.
    """
    diff = read_diff(base, branch, cwd)
    if diff is None:
        return None
    passed, failed = {}, {}
    for v in values:
        kind = "path" if _is_path(v, branch, cwd) else "symbol"
        test = (check_path if kind == "path" else check_symbol)(v, diff, branch, cwd)
        if test:
            passed[v] = (kind, test)
        else:
            failed[v] = kind
    return {"passed": passed, "failed": failed, "files": diff["files"],
            "range": "%s...%s" % (base, branch)}


def refusal(leaf_id, result):
    """The text of a refusal: each value that found nothing, and everything that was looked at."""
    lines = ["REFUSED to close %s: the diff shares no code with %d --matches value(s):"
             % (leaf_id, len(result["failed"]))]
    for v, kind in result["failed"].items():
        tried = PATH_TESTS if kind == "path" else SYMBOL_TESTS
        lines.append("  %s  (read as a %s; tried: %s)" % (v, kind, ", ".join(tried)))
    for v, (kind, test) in result["passed"].items():
        lines.append("  ok  %s  (%s: %s)" % (v, kind, test))
    files = result["files"]
    lines.append("Looked at %s: %d file(s)%s" % (
        result["range"], len(files),
        (" — " + ", ".join(files[:20]) + (", ..." if len(files) > 20 else "")) if files else
        " — the branch has no committed change against its base"))
    return "\n".join(lines)


HINT = ("The leaf was added with --matches: it is meant to share code with that component, not "
        "to build a lookalike. Make the new code use it (import it, call it, extract the shared "
        "part into it), commit, and close again. Uncommitted work is not on the branch.\n"
        "This check is text-level and approximate. If the code IS shared in a way it cannot see, "
        "say how:\n"
        "  --matches-waived \"<how the code is shared, or why it must not be>\"\n"
        "It is recorded on the close and printed.")
