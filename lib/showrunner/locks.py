"""Named single-consumer resource locks — the one hard rule showrunner exists to enforce.

Lifted from `prototype/device_lane.sh`, which proved the primitive but hardcoded Drops
verbs, allowed exactly one lock, and defaulted its lock directory to a path relative to
the script's own location. Issue #3.

The primitive is unchanged, because it is right: an **atomic `mkdir`** whose holder is a
**live PID** — the consumer process itself, via `run`. A dead holder is stale and
reclaimable. That is what makes "one at a time" physically true across separate
processes and worktrees, rather than a wish in a prompt.

Three things changed:

* **Named resources.** `device` and `pg-port-5432` are separate locks, so unrelated work
  does not queue behind unrelated work.
* **One absolute lock root** for every worktree, validated at config load. A
  worktree-relative root gives N worktrees N sibling lock directories and the mutex
  silently does nothing — the worst available failure, because it looks like it works.
* **Boot token beside the PID.** PID reuse could otherwise hand the lane to the wrong
  holder; a claim from a previous boot cannot possibly still be running.

**What this does not cover** (INV6 — a guard that overstates its reach buys false
confidence): `guard` is a verb matcher, and a rogue raw command that does not match any
pattern escapes it. Routing and guarding are optimisations; the *lock* is the guarantee,
and it is only a guarantee where the consumer itself takes it (`run`). Belt and
suspenders — the guard catches the honest mistake, `run` catches everything else.
"""

import errno
import os
import re
import shutil
import time

from .util import (UNKNOWN_BOOT, Refused, boot_token, die, eprint, now, pid_alive,
                   pid_readable, same_boot, stamp, user_config_dir)

try:
    import fcntl
except ImportError:                                   # pragma: no cover - non-POSIX
    fcntl = None

FREE, HELD, STALE = "FREE", "HELD", "STALE"
# A fourth state, and the reason it exists is the whole point of this module. STALE means
# PROVED DEAD — a pid we read, that does not respond, recorded this boot — and `acquire`
# answers it by deleting the lock directory and taking the resource. An unreadable pid used to
# reach that same verdict: `pid_alive` catches ValueError and returns False, so binary or empty
# contents said "dead" when they meant "cannot tell". A partial write by a LIVE holder reads
# exactly like a holder that died, and the consequence is two Crawlers on a single-consumer
# resource with a note in the log saying the lock was reclaimed.
#
# 'could not tell' and 'proved dead' must never be the same answer — the same sentence the
# harness check uses, arriving in the mutex this project exists to enforce.
UNREADABLE = "UNREADABLE"


class Unwritable(Refused):
    """This process cannot create or remove a lock folder. Exit 2, naming the path and the reason.

    NOT "busy": waiting does not make a folder writable, so a caller that reported this as a held
    lock would send its reader to wait for something that never frees. A `Refused`, so the CLI
    prints it as a refusal rather than a traceback, and its own type, so a pool can try another
    slot and a SessionStart hook can say it and still exit 0.
    """

    def __init__(self, message, path, reason):
        super().__init__(message, code=2)
        self.path = path
        self.reason = reason


def _why(exc):
    return getattr(exc, "strerror", None) or str(exc)


def _same_holder(a, b):
    """One holder read twice: the fields a reclaim judged dead are the fields still on disk."""
    return all((a or {}).get(k) == (b or {}).get(k) for k in ("pid", "boot", "ts"))


# THE RECLAIM GATE'S FOLDER, under the lock's own root. Every `.showrunner/.gitignore` a
# consumer has carries a slash-less `locks/`, which git matches at any depth, so a gate here is
# ignored in every root inside the state dir with no installer run. Beside the lock it was not:
# `*.lock` ignores the lock folders and nothing ignored the gate, so taking over a dead role seat
# left `.showrunner/roles/.<seat>.reclaim` untracked. No reader lists `locks` as a lock or a
# seat: they all list names ending in `.lock`.
GATE_DIR = "locks"


class Lock:
    def __init__(self, root, name):
        self.name = name
        self.root = root
        self.dir = os.path.join(root, "%s.lock" % name)
        self.gate = os.path.join(root, GATE_DIR, ".%s.reclaim" % name)
        # Where older versions flock the gate. Taken too when it exists; see `_hold_legacy_gate`.
        self.legacy_gate = os.path.join(root, ".%s.reclaim" % name)

    # -- introspection -----------------------------------------------------
    def _read(self, key):
        try:
            with open(os.path.join(self.dir, key)) as fh:
                return fh.read().strip()
        except OSError:
            return ""

    # The five this module OWNS and computes liveness from. Everything else in the directory
    # was put there by a caller through `acquire(extra=...)` and is returned untouched.
    _OWN = ("pid", "boot", "holder", "session", "ts")

    def holder(self):
        """Who holds it, including whatever the caller recorded alongside.

        EXTRAS ARE READ BACK HERE, and that is a fix rather than a feature. `acquire` grew an
        `extra` parameter so a caller could record why its pid means what it does — the worktree
        lease needs it, since its pid comes from walking a hook's ancestry and can rest on a
        weaker fact. But only the WRITE side was added: this returned the five fixed fields, so
        the lease had to reach through `Lock._read` to get its own value back.

        An interface that lets a caller write a field and not read it forces exactly that, and
        reaching past an interface into another module's privates is the coupling this project
        deleted `DEFAULT_RULE_FILES` to end. The asymmetry was the defect; the reach was the
        symptom.

        Extras are returned and never interpreted. The four states are still computed from `pid`
        and `boot` alone, so no caller can widen or weaken the liveness rule by passing a field.
        """
        if not os.path.isdir(self.dir):
            return None
        h = {
            "pid": self._read("pid"),
            "boot": self._read("boot"),
            "who": self._read("holder") or "?",
            "session": self._read("session"),
            "ts": self._read("ts"),
        }
        try:
            for name in sorted(os.listdir(self.dir)):
                if name not in self._OWN and os.path.isfile(os.path.join(self.dir, name)):
                    h[name] = self._read(name)
        except OSError:
            pass
        return h

    def state(self):
        h = self.holder()
        if not h:
            return FREE, None
        if not pid_readable(h.get("pid")):
            return UNREADABLE, h
        return (HELD if self._live(h) else STALE), h

    def settled_state(self, grace=1.0, poll=0.05):
        """`state()`, but UNREADABLE has to still be true a moment later to count.

        THE WRITE IS NOT ATOMIC AND NEVER WAS: `acquire` creates the lock directory and then
        writes `pid` as a separate file, so for a few hundred microseconds a concurrent reader
        sees a directory with no pid in it — which `state()` correctly calls UNREADABLE, and
        which every adjudicating caller correctly treats as "a human has to clear this". Two
        sessions starting in the same tree is the ordinary fan-out shape, and it could produce a
        hard refusal, exit 2, over a lock that was valid a millisecond later.

        UNREADABLE means "cannot tell", and the honest way to answer a question you cannot tell
        yet is to look again — not to promote the transient case (someone is mid-acquire) or to
        demote the real one (a torn write by a process that died). A torn write does not repair
        itself, so anything still unreadable after the grace is the state the refusal was
        written for and gets it, unchanged.

        Only for callers that ACT on the answer. Reporting readers keep `state()`: a report that
        blocks for a second per lock is a report nobody runs.
        """
        state, h = self.state()
        if state != UNREADABLE:
            return state, h
        deadline = time.time() + max(0, grace)
        while time.time() < deadline:
            time.sleep(poll)
            state, h = self.state()
            if state != UNREADABLE:
                return state, h
        return UNREADABLE, h

    @staticmethod
    def _live(h):
        """Alive means: the PID responds AND it was recorded during this boot.

        A BOOT TOKEN NOBODY COULD READ IS NOT A DIFFERENT BOOT. `boot_token` degrades to
        `<host>:unknown` when the boot time is not discoverable — a `sysctl` that failed, a
        container with no `/proc/stat` — and comparing that against a real recorded token makes
        every holder on the machine read as "recorded during a previous boot", i.e. PROVED DEAD.
        A live session's lease would then be reclaimed out from under it by the next `acquire`,
        which is the single worst outcome this module has, produced by a transient failure to
        read an unrelated number.

        So an unknown token on either side drops back to plain PID semantics — exactly what
        `boot_token`'s docstring says the fallback degrades to, honoured here rather than only
        promised there. That is weaker (a PID reused across a reboot could read as alive) and it
        is the right direction: this module's whole posture is that 'could not tell' must never
        become 'proved dead'.
        """
        # ONE COMPARISON, shared with `graph.stale_claims`. Both implemented "a different token
        # means the process cannot still be running", which is two statements of one policy and
        # free to disagree — and both inherited the same defect: on darwin the boot SECONDS are
        # recomputed from the clock, so an NTP adjustment of one second made a live holder read
        # as proved dead. `same_boot` also answers None across two token SCHEMES, so changing
        # the format cannot itself manufacture the verdict this module is most careful about.
        verdict = same_boot(h.get("boot"), boot_token())
        if verdict is False:
            return False
        return pid_alive(h.get("pid"))

    # -- mutation ----------------------------------------------------------
    def _write_owner(self, pid, who, session, extra=None):
        fields = [("pid", pid), ("boot", boot_token()), ("holder", who),
                  ("session", session or ""), ("ts", now())]
        # `extra` exists so a CALLER can record why its pid means what it does, without this
        # module growing a vocabulary for every kind of holder. The worktree lease needs it:
        # its pid comes from walking a hook's ancestry, which can fail, and a lease whose
        # liveness rests on a weaker fact has to say so where the reader stands. Written just
        # before the pid and never read by anything here — the four states above are computed
        # from pid and boot alone, so a caller cannot widen or weaken the liveness rule by
        # passing a field.
        for key, val in list(extra.items() if extra else []):
            if key not in dict(fields):
                fields.append((key, val))
        # PID LAST. The files are written one at a time, so a reader can land between any two.
        # A slot without a readable pid is UNREADABLE, which every acting reader already looks
        # at again (`settled_state`). A slot WITH a pid is HELD and read as complete, so the pid
        # must not appear before the fields that describe it. Written first, a waiter could read
        # the new pid with a missing `holder` and announce "held by ?" for a holder
        # change that was still landing.
        fields.append(fields.pop(0))
        for key, val in fields:
            with open(os.path.join(self.dir, key), "w") as fh:
                fh.write("%s\n" % val)

    def relabel(self, who):
        """Change the recorded `who` of a lock that is already held, in place. Returns bool.

        The caller decides whether it may: this only rewrites the one display field, never the
        pid, boot or session, so it cannot move a lock between holders and no liveness answer
        changes. Written through a temporary file and a rename so a reader never sees a torn
        name. False when the lock is not held at all.
        """
        if not os.path.isdir(self.dir):
            return False
        path = os.path.join(self.dir, "holder")
        tmp = path + ".relabel.%d" % os.getpid()
        with open(tmp, "w") as fh:
            fh.write("%s\n" % who)
        os.replace(tmp, path)
        return True

    def acquire(self, pid, who, session=None, wait=0, poll=1.0, extra=None, quiet_stale=False):
        """Take the lock, or return False. `wait` seconds of polling is NOT fair —
        there is no queue, so a starved waiter can lose repeatedly. Said out loud
        because a fairness property nobody stated is one somebody will assume.

        Raises `Unwritable` when the lock folder cannot be created, or a stale one cannot be
        removed: waiting cannot fix either, so neither is reported as a busy lock.

        `quiet_stale` drops the "reclaimed stale lock" note, for the one caller that already
        says what happened in its own words: a role re-seat after a window reload, where the
        stale holder is the same session and the note read as an alarm about somebody else."""
        deadline = time.time() + max(0, wait)
        # ONE PASS WITHOUT A PAUSE, earned by removing a stale holder: that changed the disk, so
        # the mkdir that follows can succeed at once. Every other pass, a lost race included,
        # goes through the deadline and the poll — a pass that skipped both used to spin a core
        # for ever on a stale lock it could not delete.
        free_pass = True
        while True:
            if self._create(pid, who, session, extra):
                return True

            # SETTLED, because this caller ACTS on the answer — it reclaims, or it refuses a
            # human out to a manual repair. The unsettled read makes another session's own
            # acquire, mid-write, look like corruption.
            state, h = self.settled_state()
            if state == STALE:
                if self._reclaim(h):
                    if not quiet_stale:
                        eprint("note: reclaimed stale lock %r (holder pid %s, boot %s — not alive)"
                               % (self.name, h.get("pid"), h.get("boot")))
                    if free_pass:
                        free_pass = False
                        continue

            elif state == UNREADABLE:
                # Refuse rather than reclaim, and refuse rather than poll: waiting would spin
                # to the deadline and then return False, which is indistinguishable from a
                # busy resource and leaves the corruption in place for the next caller to
                # rediscover. A human clears this, because only a human can find out whether
                # the holder is still running.
                self.refuse_unreadable(h)

            if time.time() >= deadline:
                return False
            time.sleep(poll)

    def _create(self, pid, who, session, extra):
        """mkdir the lock and write its owner. True when taken, False when the folder exists.

        Any other failure is `Unwritable`. A folder this call made whose owner files could not be
        written (a full disk) is removed again before refusing: left behind it has no pid, which
        reads UNREADABLE, and only a person can clear that.
        """
        try:
            os.makedirs(self.root, exist_ok=True)
        except OSError as exc:
            raise self._unwritable("cannot create its lock root %s" % self.root, exc)
        try:
            os.mkdir(self.dir)
        except FileExistsError:
            return False
        except OSError as exc:
            raise self._unwritable("cannot create %s" % self.dir, exc)
        try:
            self._write_owner(pid, who, session, extra)
        except OSError as exc:
            left = ""
            try:
                shutil.rmtree(self.dir)
            except OSError as rm_exc:
                left = (" The half-made folder could not be removed either (%s), so it reads "
                        "UNREADABLE until somebody deletes %s." % (_why(rm_exc), self.dir))
            raise self._unwritable("cannot write its owner into %s" % self.dir, exc, left)
        return True

    def _unwritable(self, what, exc, more=""):
        return Unwritable(
            "cannot take lock %r: %s: %s. Waiting will not help — the lock root %s has to be "
            "writable by whoever takes this lock.%s" % (self.name, what, _why(exc), self.root, more),
            self.dir, _why(exc))

    def _reclaim(self, h):
        """Remove the stale lock `h` describes. True when this call removed it.

        False is a lost race: another reclaimer holds the gate, or the lock no longer holds the
        holder that was judged dead. Raises `Unwritable` when the folder cannot be removed — it
        is then left exactly as it was, still STALE.

        RECLAIMERS ARE SERIALISED by a flock on a hidden file, `self.gate`, in the `locks/`
        folder under the lock's root (see GATE_DIR), and the state is read again INSIDE it. Two
        acquirers that both read STALE would otherwise both delete: the second one's delete lands
        on the lock the first has just made. With the gate, the second finds a holder that is not
        the one it judged and leaves it alone, so nothing is ever renamed back.

        The folder is made here, and `exist_ok` lets two reclaimers make it at once. A root or a
        `locks/` folder that cannot be written raises `Unwritable`, as an unopenable gate always
        has: waiting cannot fix it, so it is never reported as a lost race.

        The gate file is never removed. Unlinking a file that others flock lets the next opener
        create a new one and lock that, and then two processes are inside "the" gate at once.
        """
        gate = self.gate
        try:
            os.makedirs(os.path.dirname(gate), exist_ok=True)
            fd = os.open(gate, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as exc:
            raise self._unremovable(h, exc)
        try:
            legacy = None
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                        return False
                    # A filesystem without flock serialises nothing, which is what this did
                    # before the gate existed; refusing every reclaim there would wedge it.
            taken, legacy = self._hold_legacy_gate(h)
            if not taken:
                return False
            state, now_h = self.state()
            if state != STALE or not _same_holder(now_h, h):
                return False
            try:
                return self._remove("reclaimed")
            except OSError as exc:
                raise self._unremovable(h, exc)
        finally:
            if legacy is not None:
                os.close(legacy)
            os.close(fd)

    def _hold_legacy_gate(self, h):
        """Also flock the gate older versions use, beside the lock, when that file exists.

        Returns (taken, fd): (True, None) when there is no such file, (True, fd) when it is held,
        (False, None) when another process holds it — a lost race, as for the gate itself.

        TWO VERSIONS AT ONCE. An older session flocks `self.legacy_gate`; on separate gates the
        two would not serialise, and the re-read inside the gate does not cover that: it is a
        read followed later by a rename, so a reclaimer whose read came before the other's
        rename goes on to rename the lock the other has just made. Every root where an older
        version ever reclaimed keeps that file (nothing removes it), so there both versions lock
        one inode.

        WHAT THIS DOES NOT COVER: where the file does not exist yet, an older version can create
        it after this looked. That needs an older and a newer reclaimer on one lock, judging one
        dead holder, at the same moment, on a lock no older version had reclaimed before. Closing
        it would mean creating the file here, which is the stray this gate moved to avoid.

        A file that exists and cannot be opened raises `Unwritable`, as an older version does on
        that same file: going ahead could put two reclaimers inside, and waiting cannot fix it.
        """
        try:
            fd = os.open(self.legacy_gate, os.O_RDWR)
        except FileNotFoundError:
            return True, None
        except OSError as exc:
            raise self._unremovable(h, exc)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                    os.close(fd)
                    return False, None
        return True, fd

    def _unremovable(self, h, exc):
        return Unwritable(
            "lock %r is held by pid %s, which is not alive, but this process cannot remove %s: "
            "%s. Waiting will not help, and nothing was taken. Run this where %s is writable, or "
            "remove that folder as a user who can."
            % (self.name, (h or {}).get("pid"), self.dir, _why(exc), self.root),
            self.dir, _why(exc))

    def _remove(self, verb):
        """Take the lock folder away. True when removed, False when it was already gone.

        RENAMED FIRST, then deleted. A rename either happens or leaves the folder untouched, so
        a failure raises the OSError with the lock exactly as it was; deleting in place could
        empty it and stop at the folder itself, leaving a lock with no pid — UNREADABLE, for a
        person to clear. Once renamed, the lock name is free whatever the delete does, and a
        tombstone that will not delete is named once and holds no lock.
        """
        tomb = os.path.join(self.root, ".%s.lock.gone-%d-%d" % (self.name, os.getpid(),
                                                                 time.time_ns()))
        try:
            os.rename(self.dir, tomb)
        except FileNotFoundError:
            return False
        try:
            shutil.rmtree(tomb)
        except OSError as exc:
            eprint("note: %s lock %r, but its old folder %s could not be deleted (%s); it holds "
                   "no lock and can be removed by hand" % (verb, self.name, tomb, _why(exc)))
        return True

    def refuse_unreadable(self, h):
        """Exit 2 naming the holder and the manual repair. One wording for a single lock and
        for any slot of a pool, so the refusal a human reads does not depend on capacity."""
        die("lock %r holds an UNREADABLE pid (%r) — it cannot be proved dead, so it "
            "will not be reclaimed. A partial write by a LIVE holder looks exactly "
            "like this. Find out whether %s is still running, then "
            "`showrunner lock release %s --force` if it is not."
            % (self.name, ((h or {}).get("pid") or "")[:40], (h or {}).get("who") or "the holder",
               self.name), code=2)

    def remove_if_stale(self, h):
        """Remove this lock only if it still holds the dead holder `h` the caller read.

        For a caller that read STALE and then acts on that reading later. `release(force=True)`
        would remove whatever holds the lock BY THEN, including a live acquirer that reclaimed
        it in between, which leaves two processes each believing they hold it. This goes through
        the same gate and re-read as an acquirer's reclaim, so the lock is removed only while it
        is still `h`'s.

        Returns (verdict, holder now):
          "removed"   — it was still h's, and it is gone;
          "retaken"   — another process holds it now, and it was left alone;
          "gone"      — another process removed it first, and nothing is left to remove;
          "contended" — another process is reclaiming it at this moment; it was left to that one.
        Raises `Unwritable` when it is still h's and cannot be removed.
        """
        if self._reclaim(h):
            return "removed", None
        # Read again for the WORDING only: whether to remove was decided inside the gate.
        state, now = self.state()
        if state == FREE:
            return "gone", None
        if state == STALE and _same_holder(now, h):
            return "contended", now
        return "retaken", now

    def left_alone(self, verdict, now):
        """The words for a lock `remove_if_stale` did not remove because it lost the race."""
        if verdict == "retaken":
            return ("left alone — taken by %s (pid %s) after it was read as stale"
                    % ((now or {}).get("who") or "another process", (now or {}).get("pid")))
        if verdict == "gone":
            return "left alone — another process removed it after it was read as stale"
        return "left alone — another process is reclaiming it now"

    def release(self, pid=None, force=False):
        h = self.holder()
        if not h:
            return False
        if not force and str(h.get("pid")) != str(pid):
            die("not the lock owner (holder pid %s, you are %s); pass --force only if you "
                "know the holder is gone" % (h.get("pid"), pid), code=2)
        # NOT "released" over a folder that is still there: a delete that failed quietly used to
        # return True here, and `lock release` printed that it had let go.
        try:
            return self._remove("released")
        except OSError as exc:
            raise Unwritable("cannot release lock %r: %s could not be removed: %s. It is still "
                             "held as before." % (self.name, self.dir, _why(exc)),
                             self.dir, _why(exc))


# ------------------------------------------------------------------ capacity and scope
#
# A RESOURCE MAY HAVE N HOLDERS. Each slot is the primitive above, unchanged — its own mkdir, pid,
# boot token and proof-of-death — so capacity adds no new liveness rule, only more doors. Slot 1
# is `<name>.lock`, exactly the directory a single-holder lock has always used, and slots 2..N
# are `<name>.2.lock`, ...; a capacity-1 resource is therefore byte-for-byte what it was, and
# `reap`, `on_disk` and every older reader see nothing new.
#
# SCOPE SAYS WHOSE MACHINE-SHARE IT IS. "repo" (the default) keeps slots under the repo's own lock
# root. "machine" puts them under one per-user root every repo on this machine shares, because a
# test suite heavy enough to hurt the machine hurts it whichever repo started it — two repos each
# holding "their" one slot is the per-repo mutex that serialises nothing that matters.

REPO, MACHINE = "repo", "machine"
SCOPES = (REPO, MACHINE)

# BUILT IN, so a verify.yaml can name it in a repo that configures nothing. It has no `match`
# patterns, on purpose: it is taken by the consumer (`lock run suite -- ...`) and never inferred
# from a command line, so it cannot route a leaf, block a guard or serialise a lane in a repo
# that never mentions it. Capacity is computed (see `default_capacity`).
BUILTIN = {"suite": {"scope": MACHINE}}


def _cpu_count():
    """Logical CPUs. A seam so the suite can measure both sides of the threshold."""
    return os.cpu_count() or 1


def default_capacity(name):
    """`suite` runs two at once on a machine with 12+ logical CPUs and one below that. Every
    other resource holds one: a single-consumer resource is the reason this module exists."""
    if name == "suite":
        return 2 if _cpu_count() >= 12 else 1
    return 1


def machine_lock_root():
    """The ONE per-user root machine-scoped slots live under. Beside the user-level config, via
    the same helper, so the suite's XDG isolation covers it and two repos cannot disagree about
    where "machine" is. Absolute by construction and never inside a worktree."""
    return os.path.join(user_config_dir(), "locks")


def _waited(seconds):
    seconds = int(round(seconds))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % divmod(seconds, 60)
    h, rest = divmod(seconds, 3600)
    return "%dh%02dm" % (h, rest // 60)


# CAPACITY FROM A FILE (#127). An outside policy — memory pressure, someone at the keyboard —
# rewrites one file holding one whole number, and the pool reads it EACH TIME a slot is
# considered: every attempt of `lock run` (each poll of `--wait` included), every guard check,
# every `lock status`. showrunner keeps the mutex and the queue; the policy is not in here.
#
# A file that is missing, unreadable, or not a whole number from 1 to CAPACITY_FROM_MAX answers
# the capacity the pool would have without it — a policy that is down never blocks work and
# never invents a count. The minimum is therefore 1: a policy can narrow a pool to one consumer,
# never stop it. The upper bound exists because each slot is a Lock object a status prints.
CAPACITY_FROM_MAX = 256


def read_capacity(path, fallback):
    """(count, source) for a `capacity_from` file: the file's whole number and "from <path>", or
    `fallback` and "fallback: <why>"."""
    try:
        with open(path) as fh:
            raw = fh.read(4096)
    except FileNotFoundError:
        return fallback, "fallback: %s is missing" % path
    except (OSError, UnicodeDecodeError) as exc:
        return fallback, "fallback: cannot read %s (%s)" % (path, getattr(exc, "strerror", None)
                                                            or exc)
    text = raw.strip()
    if not re.fullmatch(r"[0-9]+", text) or not 1 <= int(text) <= CAPACITY_FROM_MAX:
        return fallback, ("fallback: %s holds %r, not a whole number from 1 to %d"
                          % (path, text[:40], CAPACITY_FROM_MAX))
    return int(text), "from %s" % path


class Pool:
    """N slots of one resource. Acquire takes any FREE slot, or reclaims a PROVED-DEAD one.

    N is `capacity`, or — with `capacity_from` — whatever that file says at each `refresh`.
    `slots` are the indices a NEW take may use (0..N-1). `extra` are slots at N or above that
    exist on disk, left by a larger count: they stay held, show as held and count against N,
    and are released normally, but no new take ever lands on one.
    """

    def __init__(self, root, name, capacity=1, scope=REPO, record=None, capacity_from=None,
                 source="configured"):
        self.root = root
        self.name = name
        self.scope = scope
        self.static_capacity = max(1, int(capacity))
        self.static_source = source
        self.capacity_from = capacity_from
        # Written into every slot this pool takes, beside the caller's own extras. A machine-scoped
        # pool records the repo it was taken from, so a waiter in ANOTHER repo can say which one.
        self.record = dict(record or {})
        self.refresh()

    def refresh(self):
        """Re-read the count, and rebuild the slots a new take may use. Called per attempt."""
        if self.capacity_from:
            self.capacity, self.capacity_source = read_capacity(self.capacity_from,
                                                                self.static_capacity)
            if self.capacity_source.startswith("fallback"):
                self.capacity_source += "; %s capacity %d" % (self.static_source,
                                                              self.static_capacity)
        else:
            self.capacity, self.capacity_source = self.static_capacity, self.static_source
        self.slots = [Lock(self.root, slot_name(self.name, i)) for i in range(self.capacity)]
        self.extra = self._beyond()
        return self.capacity

    def _beyond(self):
        """Slots on disk at an index at or above the current count, found by prefix."""
        try:
            present = os.listdir(self.root)
        except OSError:
            return []
        pat = re.compile(r"^%s\.(\d+)\.lock$" % re.escape(self.name))
        idx = sorted(int(m.group(1)) for m in (pat.match(d) for d in present) if m)
        return [Lock(self.root, slot_name(self.name, i - 1)) for i in idx if i - 1 >= self.capacity]

    def states(self):
        return [(lock,) + lock.state() for lock in self.slots + self.extra]

    def holders(self):
        """Every holder a refusal names: each slot somebody holds (HELD or STALE), in slot order."""
        return [h for _, state, h in self.states() if state != FREE and h]

    def _open_slots(self, rows):
        """The slots a new take may try now: FREE or STALE, below the current count, and none at
        all while the slots held (or UNREADABLE, which cannot be proved dead) reach the count."""
        occupied = sum(1 for _, state, _ in rows if state in (HELD, UNREADABLE))
        if occupied >= self.capacity:
            return []
        usable = {lock.name for lock in self.slots}
        return [lock for lock, state, _ in rows if state in (FREE, STALE) and lock.name in usable]

    def blocked(self, holders=None):
        """What a BLOCKED line says after the colon, naming EVERY holder of the pool.

        Capacity 1 keeps the single-lock wording, `'x' held by pid N (who)`. Above 1 it states
        the capacity and lists each holder — pid, who, and the repo for a machine-scoped pool —
        because naming one holder of a full pool reads as "one consumer at a time", which is
        false there, and sends the reader to wait on the one pid that may not free first. A pool
        with `capacity_from` always says the current count and where it came from, since the
        count it refused at is not the one in any config.
        """
        hs = self.holders() if holders is None else holders
        if self.capacity == 1 and not self.capacity_from:
            h = hs[0] if hs else {}
            return "%r held by pid %s (%s)" % (self.name, h.get("pid"), h.get("who"))
        parts = []
        for h in hs:
            extra = ", %s" % (h.get("repo") or "?") if self.scope == MACHINE else ""
            parts.append("pid %s (%s%s)" % (h.get("pid"), h.get("who"), extra))
        if self.capacity_from:
            return "%r: %d held at a current capacity of %d (%s), by %s" % (
                self.name, len(hs), self.capacity, self.capacity_source,
                "; ".join(parts) or "nobody readable")
        return "%r: all %d slots held, by %s" % (self.name, self.capacity,
                                                 "; ".join(parts) or "nobody readable")

    def _holder_line(self, rows):
        parts = []
        for lock, _, h in rows:
            parts.append("%s (pid %s, %s, since %s)"
                         % (h.get("who") or "?", h.get("pid") or "?",
                            h.get("repo") or ("this repo" if self.scope == REPO else "?"),
                            stamp(h.get("ts"))))
        return "; ".join(parts)

    def acquire(self, pid, who, session=None, wait=0, poll=1.0, extra=None, announce=None):
        """The slot taken (a `Lock`), or None when every slot stayed HELD to the deadline.

        `wait` is seconds, and `float("inf")` has no deadline. UNREADABLE is never reclaimed and
        never waited on: a slot in that state is skipped while another slot can be taken, and
        refuses (exit 2, the single-lock wording) when none can — polling would spin to the
        deadline and hand back a False that reads exactly like a busy resource.

        `announce`, when given, is called with ONE line when the wait starts, again only when
        the set of holders changes, and once more on acquiring after a wait. Never per poll.
        """
        start = time.time()
        deadline = start + max(0, wait)
        shown = None
        while True:
            # THE COUNT IS READ PER ATTEMPT, so a queued `--wait` follows a policy that raises or
            # lowers it without being restarted.
            self.refresh()
            unreadable = None
            rows = []
            for lock in self.slots + self.extra:
                state, h = lock.state()
                if state == UNREADABLE:
                    state, h = lock.settled_state()
                if state == UNREADABLE:
                    unreadable = unreadable or (lock, h)
                rows.append((lock, state, h))
            held = [r for r in rows if r[1] == HELD]
            refused = None
            for lock in self._open_slots(rows):
                # FREE or STALE: the primitive takes it, or reclaims it by proof of death. It can
                # still lose a race to another acquirer, which just means look at the next slot.
                # A slot this process cannot write is skipped like an UNREADABLE one, and refuses
                # only when no other slot could be taken.
                try:
                    got = lock.acquire(pid, who, session=session, wait=0,
                                       extra=dict(self.record, **(extra or {})) or None)
                except Unwritable as exc:
                    refused = refused or exc
                    continue
                if got:
                    if announce and shown is not None:
                        announce("acquired %s lock (%s) after waiting %s"
                                 % (self.name, lock.name, _waited(time.time() - start)))
                    return lock
            if refused:
                raise refused
            if unreadable:
                unreadable[0].refuse_unreadable(unreadable[1])
            if time.time() >= deadline:
                return None
            if announce:
                key = sorted((lock.name, str(h.get("pid")), str(h.get("ts"))) for lock, _, h in held)
                if key != shown:
                    announce("waiting for %s lock held by %s%s"
                             % (self.name, self._holder_line(held),
                                " (capacity %d, %s)" % (self.capacity, self.capacity_source)
                                if self.capacity_from else ""))
                    shown = key
            time.sleep(poll)


def spec_problem(spec):
    """Why a resource's capacity or scope is unusable, or None. Shared by `Config.validate` and
    `LockSet.spec`, so the doctor's finding and the refusal at acquire time cannot disagree."""
    if spec.get("scope") not in SCOPES:
        return ("resource %r has scope %r — it must be one of %s"
                % (spec.get("name"), spec.get("scope"), ", ".join(SCOPES)))
    cap = spec.get("capacity")
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        return ("resource %r has capacity %r — it must be a whole number of 1 or more"
                % (spec.get("name"), cap))
    src = spec.get("capacity_from")
    if src is not None and (not isinstance(src, str)
                            or not os.path.isabs(os.path.expanduser(src))):
        return ("resource %r has capacity_from %r — it must be an absolute path or start with ~"
                % (spec.get("name"), src))
    return None


def slot_name(name, index):
    """Slot 0 IS the resource's own name — the single-lock directory, unchanged."""
    return name if index == 0 else "%s.%d" % (name, index + 1)


# SAID WHERE STALE IS PRINTED (#108). A lead read STALE as "something has to release this" and
# ran `release --force` by hand before resuming — but `acquire` already reclaims a proved-dead
# holder itself, so the remedy was the next acquire, not a manual repair.
STALE_NOTE = "holder proved dead — the next `lock acquire` reclaims it, no release needed"


class LockSet:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = cfg.lock_root
        # CONFIGURED resources only. Lanes, `guard` matching and the single-resource lane default
        # read this, and a built-in must not reach any of them in a repo that never names it.
        self.resources = cfg.get("resources") or []

    def names(self):
        """The CONFIGURED resources. Built-ins are in `all_names`."""
        return [r["name"] for r in self.resources if r.get("name")]

    def all_names(self):
        """Configured resources, then every built-in this repo has not configured itself."""
        names = self.names()
        return names + [n for n in BUILTIN if n not in names]

    def spec(self, name):
        """{name, capacity, scope, source} for a configured or built-in resource, else None.

        `source` is where the static capacity came from ("configured" or "default"). With
        `capacity_from` set, the spec also carries that path, `~` expanded; the pool reads it.

        A config entry overrides the built-in's fields one by one, under the normal config
        precedence, so `{"name": "suite", "capacity": 3}` keeps the machine scope.
        """
        conf = self.cfg.resource(name)
        base = BUILTIN.get(name)
        if conf is None and base is None:
            return None
        out = {"name": name, "scope": REPO, "capacity": default_capacity(name),
               "source": "default"}
        out.update(base or {})
        for key in ("scope", "capacity", "capacity_from"):
            if (conf or {}).get(key) is not None:
                out[key] = conf[key]
        if (conf or {}).get("capacity") is not None:
            out["source"] = "configured"
        problem = spec_problem(out)
        if problem:
            die(problem, code=2)
        out["capacity"] = int(out["capacity"])
        if out.get("capacity_from"):
            out["capacity_from"] = os.path.expanduser(out["capacity_from"])
        return out

    def root_for(self, spec):
        return machine_lock_root() if spec["scope"] == MACHINE else self.root

    def pool(self, name):
        spec = self.spec(name)
        if spec is None:
            die("no resource named %r in config (known: %s)"
                % (name, ", ".join(self.all_names()) or "<none>"), code=2)
        record = {"repo": self.cfg.root} if spec["scope"] == MACHINE else None
        return Pool(self.root_for(spec), name, spec["capacity"], spec["scope"], record=record,
                    capacity_from=spec.get("capacity_from"),
                    source=spec.get("source", "configured"))

    def lock(self, name):
        """Slot 1 of a resource — for a capacity-1 resource, THE lock."""
        return self.pool(name).slots[0]

    def slot_locks(self, name):
        """Every slot a view lists: those below the current count, then any held above it."""
        pool = self.pool(name)
        return pool.slots + pool.extra

    def on_disk(self):
        """Every lock directory under the root, configured or not.

        A root that CANNOT BE LISTED answers [] — the same answer as a machine holding no locks
        — so the failure is recorded on the instance instead of being inferred from an empty
        list. `reap` reads this to find the locks a dead Crawler left behind, and its own
        comment says that loop exists to end the "silently absorbed" case; an unreadable root
        silently absorbing every stale lock is that failure wearing the loop's own clothes.

        [] is still the return, because every caller wants a list and a raise here would take
        out `reap` entirely — losing the other actions it had already found.
        """
        self.on_disk_error = None
        try:
            return sorted(d[:-len(".lock")] for d in os.listdir(self.root)
                          if d.endswith(".lock"))
        except OSError as e:
            # A root that does not EXIST is not a failure to look — no lock has ever been taken
            # here, and that is an answer. Only a root that is there and cannot be listed is a
            # blindness worth reporting. Recording both identically would make every fresh repo
            # cry wolf, and a check that cries wolf stops being read.
            if os.path.isdir(self.root):
                self.on_disk_error = str(e)
            return []

    def stale_held_by(self, names):
        """Configured locks that are STALE and whose holder or session is one of `names`.

        PROVED DEAD only: an UNREADABLE lock is never in this list, for the reason the module
        header gives — a partial write by a live holder reads exactly like a dead one.
        """
        names = {n for n in names if n}
        out = []
        for name in self.all_names():
            for lock in self.slot_locks(name):
                state, h = lock.state()
                if state == STALE and ({h.get("who"), h.get("session")} & names):
                    out.append((lock, h))
        return out

    def every_lock(self):
        """Every lock `reap` should look at: the repo root's directories, every configured slot,
        and the slots of this repo's machine-scoped resources under the machine root.

        Machine slots are listed by PREFIX on disk, not by today's capacity, so a slot left by a
        larger capacity than the one now configured is still found.
        """
        seen = {}
        names = set(self.on_disk())
        for name in self.names():
            if self.spec(name)["scope"] == REPO:
                names.update(l.name for l in self.slot_locks(name))
        for name in sorted(names):
            seen[os.path.join(self.root, name)] = Lock(self.root, name)
        machine = [n for n in self.all_names() if self.spec(n)["scope"] == MACHINE]
        if machine:
            mroot = machine_lock_root()
            try:
                present = [d[:-len(".lock")] for d in os.listdir(mroot) if d.endswith(".lock")]
            except OSError:
                present = []
            for d in sorted(present):
                if any(d == n or re.match(r"^%s\.\d+$" % re.escape(n), d) for n in machine):
                    seen[os.path.join(mroot, d)] = Lock(mroot, d)
        return [seen[k] for k in sorted(seen)]

    def existing(self, name, pid=None):
        """A lock to RELEASE. Configured, or merely present — releasing is the remedial path.

        `lock()` resolves configured resources only, which is right for taking a lock: a typo
        must not mint a new one. It is wrong for giving one back, and the gap was reachable
        through a printed remedy. The UNREADABLE refusal says

            showrunner lock release <name> --force

        and the worktree lease names its locks `worktree:<tree>`, which is not a configured
        resource and never will be — so the one escape hatch offered to a human staring at a
        wedged lock answered "no resource named 'worktree:victim' in config" and exited 2.

        A lock that physically exists can be released by name. Refusing to name something that
        is really there is refusing to repair a real state.
        """
        base = re.sub(r"\.\d+$", "", name)
        for cand in (name, base):
            spec = self.spec(cand)
            if spec is None:
                continue
            root = self.root_for(spec)
            if cand == name:
                slots = self.slot_locks(name)
                # A POOL RELEASED BY ITS NAME gives back the caller's own slot when it holds one,
                # else the first one held — never a free slot while a held one is named.
                mine = [l for l in slots if pid is not None
                        and str((l.holder() or {}).get("pid")) == str(pid)]
                held = [l for l in slots if os.path.isdir(l.dir)]
                return (mine or held or slots)[0]
            if os.path.isdir(os.path.join(root, "%s.lock" % name)):
                return Lock(root, name)
        if os.path.isdir(os.path.join(self.root, "%s.lock" % name)):
            return Lock(self.root, name)
        known = sorted(set(self.all_names()) | set(self.on_disk()))
        die("no lock named %r — nothing configured under that name and nothing held under it "
            "on disk (known: %s)" % (name, ", ".join(known) or "<none>"), code=2)

    def matching(self, command):
        """Every configured resource whose match patterns fire on this command line."""
        hits = []
        for res in self.resources:
            for pat in res.get("match") or []:
                try:
                    if re.search(pat, command, re.IGNORECASE):
                        hits.append((res["name"], pat))
                        break
                except re.error as exc:
                    die("resource %r has an invalid match pattern %r: %s"
                        % (res.get("name"), pat, exc), code=2)
        return hits

    def guard(self, command, session=None):
        """PreToolUse shape: return (allow: bool, message: str).

        Allows when the holder is *us* — a guard that blocks its own holder from doing
        the very work it acquired the lock for is a guard that gets switched off (INV5).
        """
        hits = self.matching(command)
        if not hits:
            return True, "allow (matches no single-consumer resource): %s" % command
        for name, pat in hits:
            # BLOCKED ONLY WHEN EVERY SLOT IS HELD BY SOMEBODY ELSE. A capacity-1 resource has
            # one slot, so this is the single-lock rule unchanged.
            # Slots held above a lowered count still count; the count is read now, per check.
            pool = self.pool(name)
            rows = pool.states()
            if sum(1 for _, state, _ in rows if state == HELD) < pool.capacity:
                continue
            if session and any(h.get("session") == session for _, state, h in rows
                               if state == HELD):
                continue  # we hold it
            held = [h for _, state, h in rows if state == HELD]
            if pool.capacity == 1 and not pool.capacity_from:
                h = held[0]
                head = "%r is held by pid %s (%s)" % (name, h.get("pid"), h.get("who"))
                rule = "This is a single-consumer resource: one Crawler in the boss room at a time."
            else:
                head = pool.blocked(held)
                rule = ("This resource admits %d consumers at a time%s, and every slot is taken."
                        % (pool.capacity, " right now (%s)" % pool.capacity_source
                           if pool.capacity_from else ""))
            return False, (
                "BLOCKED: %s. Matched pattern %r.\n"
                "  Command: %s\n"
                "  %s\n"
                "  Wait, or run it through: `showrunner lock run %s --holder <who> -- <cmd>`"
                % (head, pat, command, rule, name))
        return True, "allow (%s free): %s" % (", ".join(n for n, _ in hits), command)
