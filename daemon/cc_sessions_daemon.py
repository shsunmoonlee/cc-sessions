#!/usr/bin/env python3
"""cc-sessions daemon: pressure-driven, LRU-by-focus hibernation of idle Claude Code
sessions in iTerm2, with resume-on-focus.

    cc_sessions_daemon.py                    run forever (launchd KeepAlive supervises it)
    cc_sessions_daemon.py --once --dry-run   connect, print the candidate table, exit

Needs a python with the `iterm2` package. The policy (`choose_candidates`) and the
eviction sequence (`Evictor`) are plain Python, importable and testable without iterm2.

Loop: every tick_s read free memory; below low_free_pct evict the best candidate, let it
settle, re-read, and continue until high_free_pct or no candidate (swap at or above
swap_high_pct also starts this pass). With idle_hibernate_min > 0 each tick then also
hibernates up to idle_hibernate_per_tick sessions idle that long. Eviction is recorded
first (compare-and-set to 'evicting'), then SIGTERM, then SIGKILL after term_grace_s.
Focusing a hibernated tab types the resume command into it.
"""
import asyncio
import collections
import contextlib
import fcntl
import functools
import glob
import json
import logging
import logging.handlers
import os
import select
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time


def _libdir():
    here = os.path.dirname(os.path.realpath(__file__))
    for c in (here, os.path.join(here, "..", "lib")):
        if os.path.isdir(os.path.join(c, "ccsessions")):
            return os.path.normpath(c)
    return None


_LIB = _libdir()
if _LIB and _LIB not in sys.path:
    sys.path.insert(0, _LIB)

from ccsessions import (ENDED, EVICTING, HIBERNATED, IDLE, LIVE_STATES,  # noqa: E402
                        PARKED_STATES, RESUMING, activity, config, family, ledger, pending, procs,
                        resumecmd, tabgroups, tabsort)
from ccsessions import tabs as tab_snapshots  # noqa: E402

log = logging.getLogger("cc-sessions")

RESUME_DEBOUNCE_S = 20
# restore opens every tab in one burst, and each selected_tab_changed queues a focus event
# that is handled after the bind. The command is typed in the tab: Enter works meanwhile.
RESTORE_SETTLE_S = 60
# a tab restore just opened may still be starting its shell when its title request comes
TITLE_RETRY_S = 30
# `cc-sessions peer` waits under a minute for a wake it queued; older ones are expired, not run
WAKE_BACKGROUND_TTL_S = 120
CLOSE_REQUEST_TTL_S = 60
REQUEST_RETRY = object()  # do_request: leave the request queued for the next poll
SESSION_END_WAIT_S = 5
TAB_SHELL_WAIT_S = 20
REQUEST_POLL_S = 5
# a sort pass that stays incomplete (skipped panes, a restore running) is retried after
# this, doubling up to the cap; a completed pass resets it
SORT_BACKOFF_S = 5
SORT_BACKOFF_MAX_S = 60
REAP_EVERY_S = 3600
PRUNE_EVERY_S = 3600
ON_EVICT_TIMEOUT_S = 30
PROMPT_RECHECK_S = 0.3
# Evictions and hooks of THIS daemon are tracked in memory. The age covers a previous
# daemon's hook that may still run, which only happens outside launchd (launchd kills the
# old daemon's process group, hooks included). It counts from the eviction's start, which
# precedes the hook by recheck + term grace + SessionEnd wait + the tab wait.
HOOK_SWEEP_MIN_AGE_S = 180
MAX_ABORTS_PER_PASS = 3
ITERM_CALL_TIMEOUT_S = 5
APP_CONNECT_TIMEOUT_S = ITERM_CALL_TIMEOUT_S * 3
CANCEL_WAIT_S = 5
OUT_LOG_CAP = 5 * 1024 * 1024
RECENT_STARTS = 10
TITLE_CACHE_MAX = 256
TTY_RESET = ("\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l"
             "\x1b[?1004l\x1b[?2004l\x1b[?1049l\x1b[?25h\x1b[<u\x1b[?7h\x1b[0m\x1b>")
# written while zsh is at the prompt: no ?2004l (zsh owns bracketed paste) and no ?1049l
# (leaving an alt screen we are not in restores a saved cursor under ZLE)
FOCUS_RESET = ("\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1005l\x1b[?1006l\x1b[?1015l"
               "\x1b[?1004l\x1b[?25h\x1b[<u")
BANNER_WRITE_TIMEOUT_S = 4.0
FOCUS_WRITE_TIMEOUT_S = 1.0


# ------------------------------------------------------------------ pure policy

def _mins(s):
    return int(max(0, s) / 60)


def _pct(v):
    """A percentage for the log; "?" when it could not be read."""
    return "?" if v is None else "%s%%" % v


_as_analysis = activity.as_analysis
row_transcript = activity.row_transcript


def heal_transcripts(conn, rows, before):
    """Write back the transcript paths the resolver corrected in `rows` (before: {sid: the
    recorded path}). Best effort, skipped inside a transaction. -> [(sid, old, new)]."""
    healed = []
    if conn.in_transaction:
        return healed
    for r in rows:
        sid = r["session_id"]
        if sid not in before or r.get("transcript") == before[sid] or not r.get("transcript"):
            continue
        if ledger.heal_transcript(conn, sid, before[sid], r["transcript"]):
            healed.append((sid, before[sid], r["transcript"]))
            log.info("transcript of %s resolved to %s (recorded %s)", sid[:8], r["transcript"],
                     before[sid])
    return healed


def heal_titles(conn, rows, before):
    """Write back the transcript titles title_for put in `rows` (before: {sid: the
    recorded title}), compare-and-set on the old value. Best effort, skipped inside a
    transaction. -> [(sid, old, new)]."""
    healed = []
    if conn.in_transaction:
        return healed
    for r in rows:
        sid = r["session_id"]
        if sid not in before or r.get("title") == before[sid] or not r.get("title"):
            continue
        if ledger.heal_title(conn, sid, before[sid], r["title"]):
            healed.append((sid, before[sid], r["title"]))
            log.info("title of %s is %r (recorded %r)", sid[:8], r["title"], before[sid])
    return healed


class TitleCache(object):
    """pending.transcript_title per transcript path, rescanned only when the file's
    (size, mtime) changes; at most `cap` paths, least recently used dropped first.
    Thread safe: the policy pass reads it in an executor thread."""

    def __init__(self, cap=TITLE_CACHE_MAX):
        self.cap = cap
        self.lock = threading.Lock()
        self.items = collections.OrderedDict()

    def get(self, path):
        if not path:
            return None
        try:
            st = os.stat(path)
        except OSError:
            return None
        sig = (st.st_size, st.st_mtime_ns)
        with self.lock:
            hit = self.items.get(path)
            if hit is not None and hit[0] == sig:
                self.items.move_to_end(path)
                return hit[1]
        try:
            title = pending.transcript_title(path)
        except OSError:
            return None
        with self.lock:
            self.items[path] = (sig, title)
            self.items.move_to_end(path)
            while len(self.items) > self.cap:
                self.items.popitem(last=False)
        return title


TITLES = TitleCache()
TITLE_ERRORS = set()  # transcript paths whose title read raised, so each is logged once


def guard_reason(row, now, cfg, focus_state, pending_fn, children_fn, identity_fn=None,
                 activity_fn=None, evictions_today=None, hook_failed=None, explicit=False,
                 status_fn=None):
    """Why this row must be kept, or None when it may be evicted. Cheap checks first; the
    transcript, file-activity and process-tree checks run only for rows that got that far.
    explicit=True (a hibernate request) skips only the idle-state minimum. explicit="close" (a
    parent's `children close`) also skips the recency guards: the resume cooldown, the daily cap
    and, when Claude Code's own status is known (status_fn.known), file activity; it keeps a
    focus only for close_focus_min. Every work guard (state, subagents, background work, working
    children) and the visible tab still keep it. explicit="restart" (a `cc-sessions restart`)
    is the same mode. In it, with the status known (and so idle: any other status kept the row
    above), the children check uses children_fn.idle_turn when given, which ignores the timed
    caffeinate Claude Code leaves after a turn."""
    sid = row["session_id"]
    idle_s_min = float(cfg["idle_min"]) * 60
    closing = explicit in ("close", "restart")
    if row.get("source") != "hook":
        return "source=%s" % row.get("source")
    if row.get("interactive") == 0:
        return "non-interactive"
    if hook_failed and sid in hook_failed:
        return "a hook failed to record (marker)"
    st = row.get("state")
    in_state = now - (row.get("state_since") or now)
    stale_busy = activity.stale_busy(row, now, cfg)  # confirmed below from the transcript
    if not stale_busy and st != IDLE:
        return "state=%s" % st
    if not explicit and not stale_busy and in_state < idle_s_min:
        return "idle %dm" % _mins(in_state)
    why = activity.subagent_reason(row)
    if why:
        return why
    tty = row.get("tty")
    if not tty or tty not in (focus_state.get("tty_guid") or {}):
        return "no iTerm2 tab for %s" % (tty or "no tty")
    if tty in (focus_state.get("visible_ttys") or set()):
        return "visible tab"
    lf = row.get("last_focus_at")
    focus_s = float(cfg.get("close_focus_min", 10)) * 60 if closing else idle_s_min
    if lf and now - lf < focus_s:
        return "focused %dm ago" % _mins(now - lf)
    ra = row.get("resumed_at")
    if not closing and ra and now - ra < float(cfg["cooldown_min"]) * 60:
        return "cooldown (resumed %dm ago)" % _mins(now - ra)
    n = (evictions_today or {}).get(sid, 0)
    if not closing and n >= int(cfg["max_evictions_per_day"]):
        return "evicted %dx today" % n
    if identity_fn is not None:
        why = identity_fn(row)
        if why:
            return why
    if status_fn is not None:
        why = status_fn(row)
        if why:
            return why
    if not row_transcript(row, cfg):
        return "no transcript"
    status_known = getattr(status_fn, "known", None)
    idle_known = closing and status_known is not None and status_known(row)
    if activity_fn is not None and not idle_known:
        newest = activity_fn(row)
        if newest is None:
            return "activity unreadable"
        if now - newest < idle_s_min:
            return "active %dm ago (files)" % _mins(now - newest)
    a = _as_analysis(pending_fn(row))
    if not a.get("has_user"):
        return "no user message"
    kids_fn = (getattr(children_fn, "idle_turn", None) if idle_known else None) or children_fn
    return activity.background_reason(a, stale_busy) or activity.children_reason(kids_fn(row))


def order_key(row, rss):
    lf = row.get("last_focus_at")
    return (0 if lf is None else 1, lf or 0, -float((rss or {}).get(row["session_id"], 0)))


def choose_candidates(rows, now, cfg, focus_state, rss, pending_fn, children_fn,
                      identity_fn=None, activity_fn=None, evictions_today=None,
                      hook_failed=None, explicit=False, status_fn=None):
    """-> (candidates in eviction order, [(row, keep_reason)])."""
    cands, kept = [], []
    for r in rows:
        why = guard_reason(r, now, cfg, focus_state, pending_fn, children_fn, identity_fn,
                           activity_fn, evictions_today, hook_failed, explicit, status_fn)
        if why:
            kept.append((r, why))
        else:
            cands.append(r)
    cands.sort(key=lambda r: order_key(r, rss))
    return cands, kept


def resume_decision(row, guid, tty, now, last_fire, job, identity_alive):
    """Why a focused tab must NOT resume this hibernated row, or None to go ahead.
    Only a row whose recorded tab GUID is this tab resumes on focus; a row without a GUID
    (imported, or its tab was never seen) resumes only through `cc-sessions wake`."""
    if row.get("state") != HIBERNATED:
        return "state=%s" % row.get("state")
    if row.get("interactive") == 0:
        return "non-interactive"
    if now - last_fire.get(guid, 0) < RESUME_DEBOUNCE_S:
        return "debounce"
    if not row.get("iterm_guid"):
        return "no tab GUID recorded; use cc-sessions wake"
    if row["iterm_guid"] != guid:
        return "tab GUID changed (tty reused by another tab)"
    if row.get("restored_at") and now - row["restored_at"] < RESTORE_SETTLE_S:
        return "restored %ds ago; press Enter to resume" % (now - row["restored_at"])
    if job is not None and job not in procs.SHELL_JOBS:
        return "tab is running %s" % job
    if identity_alive(row):
        return "already running"
    return None


def tagged_clean(title, link, width=tab_snapshots.TITLE_MAX):
    """The printable title in at most `width` characters, a linked child's ending with its
    parent tag once. The tag comes off before clean_title, which would drop a non-printable
    separator (tab, NBSP, U+3000) and glue the old tag to the title; family.fit then shortens
    the title, never the tag. Without a link: clean_title(title)[:width]."""
    return family.fit(tab_snapshots.clean_title(family.base(title, link)), link, width)


def zz_title(title, link=None):
    """The name of a hibernated tab, the same for eviction and restore (fits TITLE_MAX whole,
    so set_name and the OSC title always carry the identical string)."""
    head = "[zz] "
    return head + tagged_clean(title, link, tab_snapshots.TITLE_MAX - len(head))


def link_of(conn, sid):
    """The parent link of `sid` (one primary-key lookup), None when it has none, the ledger
    has no links table, or the read fails: a tag is never worth a failed tab step."""
    try:
        return ledger.get_link(conn, sid)
    except sqlite3.Error as exc:
        log.warning("link of %s unreadable: %s", sid[:8], exc)
        return None


def osc_title(name):
    """OSC 0: the tab title as the terminal stream sets it. On iTerm2 3.7 an empty OSC title
    (a program clearing its title on exit) hides async_set_name's name; an OSC title wins."""
    return "\x1b]0;%s\x07" % tab_snapshots.clean_title(name)


def is_shell_job(job):
    return job in procs.SHELL_JOBS


async def settled_job(job, tty, run, recheck=None):
    """What holds the tab's terminal: the tty's foreground process group from ps when ps
    can tell, else iTerm2's jobName. jobName lags both ways: after claude exits it can keep
    naming the binary (named after its version) or a lingering MCP `node` child while the
    shell already has the terminal, and a stale shell name can hide a program that just
    started. Keystrokes go to the foreground group, so that is what decides. None (the
    tab is gone) stays None. `run(fn, *args)` runs ps off the loop. `recheck()`, when
    given, is awaited once before ps overrules a shell jobName: a prompt helper ($(...)
    in a prompt, direnv) holds the shell's foreground group for a moment."""
    if job is None or not tty:
        return job
    try:
        fg = await run(procs.foreground_job, tty)
    except Exception:
        return job
    if recheck is not None and is_shell_job(job) and fg is not None and not is_shell_job(fg):
        await recheck()
        try:
            again = await run(procs.foreground_job, tty)
        except Exception:
            again = None
        fg = again if again is not None else fg  # ps could not tell twice: keep its first answer
    return fg if fg is not None else job


async def _prompt_recheck():
    await asyncio.sleep(PROMPT_RECHECK_S)


class ConnectionLost(Exception):
    """The iTerm2 connection is gone or unresponsive: leave the loops and exit (launchd restarts)."""


async def iterm_call(aw, what):
    """Every iTerm2 await outside the focus snapshot goes through here: an unanswered call
    is a dead connection, not something to wait on forever."""
    try:
        return await asyncio.wait_for(aw, ITERM_CALL_TIMEOUT_S)
    except asyncio.TimeoutError:
        raise ConnectionLost("iTerm2 did not answer %s within %ss" % (what, ITERM_CALL_TIMEOUT_S))


def connection_alive(connection):
    ws = getattr(connection, "websocket", None)
    if ws is None:
        return False
    if getattr(ws, "closed", False) is True:
        return False
    state = getattr(ws, "state", None)
    if state is not None and getattr(state, "name", "") in ("CLOSING", "CLOSED"):
        return False
    return True


# ------------------------------------------------------------------ default fact sources

REGISTRY_UNREADABLE = object()


def read_registry(sessions_dir, pid):
    """Claude Code's own session file <sessions_dir>/<pid>.json: None when it does not
    exist, REGISTRY_UNREADABLE when it exists but is not a readable JSON object, else the
    dict (sessionId, status idle|busy|waiting|shell, statusUpdatedAt, ...)."""
    reg = os.path.join(sessions_dir, "%s.json" % pid)
    if not os.path.exists(reg):
        return None
    try:
        with open(reg) as fh:
            d = json.load(fh)
    except Exception:
        return REGISTRY_UNREADABLE
    return d if isinstance(d, dict) else REGISTRY_UNREADABLE


def status_reason(d):
    """Keep reason from Claude Code's own status (d: read_registry), or None. A missing
    file (older Claude Code) or a file without a status changes nothing; a file that exists
    but does not parse keeps the session (fail closed); any status but idle keeps it (busy,
    waiting on a prompt or dialog, shell)."""
    if d is None:
        return None
    if d is REGISTRY_UNREADABLE:
        return "claude status file unreadable"
    status = d.get("status")
    if status is None or status == IDLE:
        return None
    return "claude status %s" % str(status)[:20]


def default_status(cfg):
    sessions_dir = cfg.path("claude_sessions")

    def check(row):
        if row.get("pid") is None:
            return None
        return status_reason(read_registry(sessions_dir, row["pid"]))

    def known(row):
        """True when the registry gives a status: then it, not the transcript's mtime, tells
        whether a turn is running (an older Claude Code writes no status)."""
        if row.get("pid") is None:
            return False
        d = read_registry(sessions_dir, row["pid"])
        return isinstance(d, dict) and d.get("status") is not None
    check.known = known
    return check


def default_children(facts):
    """facts.children, with .idle_turn: the variant guard_reason uses in the close and restart
    modes once Claude Code's status says idle."""
    def check(row):
        return facts.children(row)
    check.idle_turn = lambda row: facts.children(row, idle_turn=True)
    return check


def default_identity(cfg):
    sessions_dir = cfg.path("claude_sessions")

    def check(row):
        if row.get("pid_start") is None:
            return "no recorded process start time"
        st = procs.identity_probe(row.get("pid"), row["pid_start"])
        if st != procs.ALIVE:
            return "process gone or pid reused" if st == procs.GONE else "process identity unknown"
        d = read_registry(sessions_dir, row["pid"])
        if d is REGISTRY_UNREADABLE:
            return "registry file unreadable"
        if d is not None and d.get("sessionId") != row["session_id"]:
            return "registry names another session"
        return None
    return check


def default_activity(cfg):
    tmp = cfg.path("claude_tmp")

    def newest(row):
        sid, tr = row["session_id"], row_transcript(row, cfg)
        paths = []
        if tr:
            paths.append(tr)
            if tr.endswith(".jsonl"):
                paths += glob.glob(tr[:-6] + "/subagents/*.jsonl")
                paths += glob.glob(tr[:-6] + "/subagents/workflows/*/*.jsonl")
        paths += glob.glob(os.path.join(tmp, "*", sid, "tasks", "*"))
        best = None
        for p in paths:
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            best = m if best is None else max(best, m)
        return best
    return newest


def hook_failed_sids(cfg):
    try:
        return set(os.listdir(os.path.join(config.db_dir(cfg), "hook-failed")))
    except OSError:
        return set()


class Facts(activity.Facts):
    def __init__(self, cfg, now=None):
        super().__init__(cfg, time.time() if now is None else now)


def compute_policy(cfg, focus_state, rows, evictions_today, explicit=False, now=None):
    """The slow half of a policy pass (ps, transcripts, registry, file stats). Touches no
    SQLite, so the daemon runs it in an executor thread. -> (cands, kept, rss, titles)."""
    now = time.time() if now is None else now
    for r in rows:
        row_transcript(r, cfg)  # heal every row, not only those that reach that guard
    facts = Facts(cfg, now)
    rss = facts.rss(rows)
    cands, kept = choose_candidates(
        rows, now, cfg, focus_state, rss, facts.analysis, default_children(facts),
        identity_fn=default_identity(cfg), activity_fn=default_activity(cfg),
        evictions_today=evictions_today, hook_failed=hook_failed_sids(cfg), explicit=explicit,
        status_fn=default_status(cfg))
    # only the first candidate is named this pass; the rest heal when they come first
    titles = {cands[0]["session_id"]: title_for(cands[0], facts)} if cands else {}
    return cands, kept, rss, titles


def live_rows(conn):
    return ledger.all_rows(conn, "ended_at IS NULL AND state IN (?,?,?)", LIVE_STATES)


def policy_pass(conn, cfg, focus_state, rows=None, explicit=False, now=None):
    now = time.time() if now is None else now
    rows = live_rows(conn) if rows is None else rows
    before = {r["session_id"]: r.get("transcript") for r in rows}
    before_titles = {r["session_id"]: r.get("title") for r in rows}
    out = compute_policy(cfg, focus_state, rows, ledger.evictions_today(conn, now), explicit, now)
    heal_transcripts(conn, rows, before)
    heal_titles(conn, rows, before_titles)
    return out


def title_for(row, facts=None):
    """custom-title > ai-title (whole transcript, row["transcript"]) > the ledger title >
    basename(cwd) > sid[:8]. A transcript title that differs from row["title"] replaces it
    in this dict; the event loop writes it back (heal_titles). Reads files: off the loop.
    A transcript whose title read raises counts as having none (logged once per path)."""
    path = row.get("transcript")
    try:
        t = TITLES.get(path)
    except Exception:
        t = None
        if path not in TITLE_ERRORS:
            if len(TITLE_ERRORS) >= TITLE_CACHE_MAX:
                TITLE_ERRORS.clear()
            TITLE_ERRORS.add(path)
            log.exception("title of %s unreadable: %s", row["session_id"][:8], path)
    if t and t != row.get("title"):
        row["title"] = t
    return t or row.get("title") or os.path.basename(row.get("cwd") or "") or row["session_id"][:8]


def resolve_title(row, cfg):
    """title_for after resolving the row's transcript (row_transcript)."""
    row_transcript(row, cfg)
    return title_for(row)


# ------------------------------------------------------------------ eviction sequence

def _as_state(v):
    if v is True:
        return procs.ALIVE
    if v is False or v is None:
        return procs.GONE
    return v


class Evictor(object):
    """Compare-and-set to evicting, repeat every safety check, SIGTERM, SIGKILL after the
    grace period, and only once the exact process identity is confirmed gone: hibernated,
    tab prepared, on_evict run. An identity that cannot be confirmed leaves the row
    evicting (INCIDENT) for reconcile.

    identity(row) -> ALIVE | GONE | UNKNOWN (bools accepted); recheck(row) -> reason|None
    runs AFTER the CAS; children(row) -> [(pid, start, comm)] captured before any signal
    (2-tuples accepted); child_probe(pid, start) -> ALIVE | GONE | UNKNOWN; offload(fn,
    *args) runs blocking probes off the event loop. `tabs`: async job_name, tty, is_visible,
    inject, set_name, send_text (by GUID). The banner goes straight to the tty device
    (procs.tty_open / tty_write_fd), through iTerm2's inject only when nothing got out."""

    def __init__(self, conn, cfg, tabs, kill=os.kill, identity=None, clock=time.time,
                 sleep=asyncio.sleep, on_evict=None, children=None, child_probe=None, offload=None):
        self.conn, self.cfg, self.tabs = conn, cfg, tabs
        self.kill, self.clock, self.sleep = kill, clock, sleep
        self.identity = identity or (lambda r: procs.identity_probe(r.get("pid"), r.get("pid_start")))
        self.on_evict = on_evict
        self.children = children or (lambda r: procs.child_identities(r["pid"]))
        self.child_probe = child_probe or (lambda pid, start: procs.identity_probe(pid, start, want_claude=False))
        self.offload = offload
        # eviction ids this daemon is still evicting, whose hook is still running, or that
        # it already replayed once: the sweep never touches them (one daemon at a time)
        self.active, self.hooks_running, self.replayed = set(), set(), set()
        self.unstamped = set()  # hooks that ran but whose stamp failed: retried by the sweep
        self.tracking_checked = False

    async def _call(self, fn, *args):
        if self.offload is None:
            return fn(*args)
        return await self.offload(fn, *args)

    async def probe(self, row):
        try:
            return _as_state(await self._call(self.identity, row))
        except Exception:
            return procs.UNKNOWN

    def _abort(self, row, eid, why):
        ledger.rollback_eviction(self.conn, row["session_id"], row["state"], self.clock(),
                                 row.get("state_since"))
        ledger.finish_eviction(self.conn, eid, "aborted", detail=why[:200])
        log.info("keep %s: %s (eviction rolled back, no signal sent)", row["session_id"][:8], why)

    async def evict(self, row, free, rss_mb, recheck=None, title=None, reason=None):
        eid = ledger.begin_eviction(self.conn, row, free, rss_mb, self.clock())
        if eid is None:
            log.info("keep %s: row changed since the guards ran (compare-and-set lost)",
                     row["session_id"][:8])
            return "aborted-cas"
        self.active.add(eid)
        try:
            return await self._evict(row, eid, free, rss_mb, recheck, title, reason)
        finally:
            self.active.discard(eid)

    async def _evict(self, row, eid, free, rss_mb, recheck, title, reason):
        sid, pid = row["session_id"], int(row["pid"])
        if recheck is not None:
            try:
                why = recheck(row)
                if asyncio.iscoroutine(why):
                    why = await why
            except ConnectionLost as exc:
                self._abort(row, eid, "re-check: connection lost: %s" % exc)
                raise
            except Exception as exc:
                why = "re-check failed: %s" % exc
            if why:
                self._abort(row, eid, "re-check: %s" % why)
                return "aborted-recheck"
        p = await self.probe(row)
        if p != procs.ALIVE:
            self._abort(row, eid, "identity %s before signal" % p)
            return "aborted-identity"
        try:
            kids = list(await self._call(self.children, row) or [])
        except Exception:
            kids = []
        why = self.final_check(row)  # synchronous: nothing can interleave before the signal
        if why:
            self._abort(row, eid, why)
            return "aborted-final"
        try:
            self.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except OSError as exc:
            self._abort(row, eid, "SIGTERM failed: %s" % exc)
            return "aborted-signal"
        deadline = self.clock() + float(self.cfg["term_grace_s"])
        p = await self.probe(row)
        while p == procs.ALIVE and self.clock() < deadline:
            await self.sleep(0.5)
            p = await self.probe(row)
        outcome, sig = "term", "SIGTERM"
        if p == procs.ALIVE:
            log.error("INCIDENT evict %s: still alive %ss after SIGTERM, sending SIGKILL "
                      "(SessionEnd hooks will not run)", sid[:8], self.cfg["term_grace_s"])
            await self.log_hang(row, kids)
            try:
                self.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError as exc:
                log.error("INCIDENT evict %s: SIGKILL failed (%s); row left evicting for reconcile",
                          sid[:8], exc)
                ledger.finish_eviction(self.conn, eid, "kill-failed", "SIGKILL", str(exc)[:200])
                return "kill-failed"
            outcome, sig = "killed", "SIGKILL"
            await self.kill_children(sid, kids)
            waited = 0.0
            p = await self.probe(row)
            while p == procs.ALIVE and waited < SESSION_END_WAIT_S:
                await self.sleep(0.5)
                waited += 0.5
                p = await self.probe(row)
        if p != procs.GONE:
            log.error("INCIDENT evict %s: process identity %s after %s; row left evicting for "
                      "reconcile, tab untouched", sid[:8], p, sig)
            ledger.finish_eviction(self.conn, eid, "unknown", sig, "identity %s" % p)
            return "unknown"
        if outcome == "term":
            waited = 0.0
            while ledger.state_of(self.conn, sid) == EVICTING and waited < SESSION_END_WAIT_S:
                await self.sleep(0.5)
                waited += 0.5
        if ledger.mark_hibernated(self.conn, sid, self.clock()):
            log.info("evict %s: SessionEnd did not flip the row; daemon set hibernated", sid[:8])
        st = ledger.state_of(self.conn, sid)
        ledger.finish_eviction(self.conn, eid, outcome, signal=sig,
                               detail=None if st == HIBERNATED else "row ended as %s" % st)
        log.info("evicted %s (%s)%s free=%s rss=%.0fMB", sid[:8], outcome,
                 " reason=%s" % reason if reason else "", _pct(free), rss_mb or 0)
        title = title or row.get("title") or sid[:8]
        lost = None
        if st == HIBERNATED:
            try:
                await self.prepare_tab(row, title)
            except ConnectionLost as exc:
                lost = exc
                log.warning("evict %s: iTerm2 stopped answering while preparing the tab", sid[:8])
            except Exception:
                log.exception("evict %s: preparing the tab failed", sid[:8])
        self.run_on_evict(row, title, outcome, eid, reason)
        if lost is not None:
            raise lost
        return outcome

    def final_check(self, row):
        """Re-read the row and the registry immediately before SIGTERM. A focus or
        visibility stamp only writes last_focus_at, so it is compared too: a row whose
        last_focus_at moved after the guards read it was seen in the meantime."""
        sid = row["session_id"]
        fresh = ledger.get(self.conn, sid)
        if not fresh or fresh.get("state") != EVICTING:
            return "row is %s before signal" % (fresh or {}).get("state")
        if fresh.get("last_event_at") != row.get("last_event_at"):
            return "hook activity during the checks"
        if fresh.get("last_focus_at") != row.get("last_focus_at"):
            return "focused during the checks"
        if fresh.get("pid") != row.get("pid") or fresh.get("pid_start") != row.get("pid_start"):
            return "row identity changed"
        d = read_registry(self.cfg.path("claude_sessions"), row["pid"])
        if d is REGISTRY_UNREADABLE:
            return "registry file unreadable before signal"
        if d is not None and d.get("sessionId") != sid:
            return "registry names another session before signal"
        why = status_reason(d)
        if why:
            return why + " before signal"
        return None

    async def log_hang(self, row, kids):
        """Why SIGTERM did not end it: process state, the tty's unread output queue (a full
        one blocks the writer) and the children by command basename. Never raises."""
        sid = row["session_id"][:8]
        try:
            st = await self._call(procs.proc_stat, int(row["pid"]))
        except Exception:
            st = None
        try:
            outq = await self._call(procs.tty_outq, row.get("tty"))
        except Exception:
            outq = None
        try:
            names = ", ".join("%s %s" % (k[0], k[2] if len(k) > 2 else "?") for k in kids)
            log.error("INCIDENT evict %s: before SIGKILL stat=%s tty_outq=%s children=[%s]",
                      sid, st, outq, names)
        except Exception:
            log.exception("evict %s: hang diagnostics failed", sid)

    async def kill_children(self, sid, kids):
        for kid in kids:
            cpid, cstart = kid[0], kid[1]
            comm = kid[2] if len(kid) > 2 else "?"
            try:
                st = _as_state(await self._call(self.child_probe, cpid, cstart))
            except Exception:
                st = procs.UNKNOWN
            if st != procs.ALIVE:
                continue
            try:
                self.kill(int(cpid), signal.SIGKILL)
                log.warning("evict %s: SIGKILLed child %s (%s) of the killed session", sid[:8], cpid, comm)
            except OSError as exc:
                log.warning("evict %s: could not SIGKILL child %s: %s", sid[:8], cpid, exc)

    async def prepare_tab(self, row, title):
        sid = row["session_id"][:8]
        guid = row.get("iterm_guid_now") or row.get("iterm_guid")
        if not guid:
            log.warning("evict %s: no tab GUID; nothing typed", sid)
            return False
        # wall-clock bound: each job_name is an iTerm2 round trip that can itself be slow
        start = self.clock()
        deadline = start + TAB_SHELL_WAIT_S
        job = await settled_job(await self.tabs.job_name(guid), row.get("tty"), self._call)
        while job is not None and not is_shell_job(job) and self.clock() < deadline:
            await self.sleep(0.5)
            job = await settled_job(await self.tabs.job_name(guid), row.get("tty"), self._call)
        waited = self.clock() - start
        if job is None:
            log.warning("evict %s: tab is gone; nothing typed", sid)
            return False
        # opened before the tab's tty is re-checked, so that check also covers this node
        try:
            fd = await self._call(procs.tty_open, row.get("tty"))
        except Exception:
            fd = None
        held = [fd]  # write_banner takes it: the worker thread then owns (and closes) it
        try:
            return await self._prepare_open_tab(row, title, guid, job, waited, held)
        finally:
            if held[0] is not None:
                with contextlib.suppress(OSError):
                    os.close(held[0])

    async def _prepare_open_tab(self, row, title, guid, job, waited, held):
        sid = row["session_id"][:8]
        # the tab may have been reused or brought forward while we waited
        tty = procs.norm_tty(await self.tabs.tty(guid))
        if tty != row.get("tty"):
            log.warning("evict %s: tab tty is now %s (was %s); tab untouched", sid, tty, row.get("tty"))
            return False
        if await self.tabs.is_visible(guid):
            log.warning("evict %s: tab became visible; tab untouched", sid)
            return False
        # wake and focus do not take evict_lock, and every await yields to them: re-read the
        # row right before each write to the tab
        if not self._still_hibernated(row, "before naming"):
            return False
        # the name goes on whatever the tab reports: iTerm2's jobName lags the dead process
        # (the claude binary is named after its version; MCP children linger), and a tab left
        # unnamed shows "-zsh" instead of the hibernated title. Focus resumes it later, once
        # jobName reads as a shell (resume_decision refuses any other job).
        # set_name alone can lose to the dead process's own title reset (an empty OSC 0): the
        # name also goes through the tty, after everything that process wrote
        link = link_of(self.conn, row["session_id"])
        name = zz_title(title, link)
        await self.tabs.set_name(guid, name)
        if not is_shell_job(job):
            log.warning("evict %s: tab is not at a shell after %.0fs (%s); named, nothing typed",
                        sid, waited, job)
            # a program may own the terminal: the title only, no reset and no banner, and no
            # inject when the tty write fails (this path never puts anything in the tab itself)
            if not self._still_hibernated(row, "before the title"):
                return False
            await self.write_banner(sid, guid, row.get("tty"), held, osc_title(name), what="title",
                                    fallback=False)
            return False
        banner = "%s\r\n\x1b[2m[cc-sessions] %s: hibernated to free memory; transcript intact.\r\n" \
                 "  press Enter to resume here\x1b[0m\r\n" % (TTY_RESET, tagged_clean(title, link))
        if not self._still_hibernated(row, "before the banner"):
            return False
        await self.write_banner(sid, guid, row.get("tty"), held, banner + osc_title(name))
        if not self._still_hibernated(row, "before typing"):
            return False
        await self.tabs.send_text(guid, resumecmd.command(self.cfg, row["session_id"], row.get("cwd")))
        return True

    async def write_banner(self, sid, guid, tty, held, banner, what="banner", fallback=True):
        """Through the tty device: queued behind whatever the dead process wrote last, which
        iTerm2's inject is not. Falls back to inject only when no byte got out; a partial
        write is left as is (injecting would repeat or truncate it). The fd in held[0] is
        handed to the worker thread, which closes it even if this coroutine is cancelled."""
        payload = (procs.TTY_ABORT + banner).encode("utf-8")
        fd, held[0] = held[0], None
        n, outq = 0, None
        if fd is not None:
            try:
                n = await self._call(procs.tty_write_close, fd, payload, BANNER_WRITE_TIMEOUT_S) or 0
            except Exception:
                n = 0
        if n >= len(payload):
            return
        if n > 0:
            reset = len((procs.TTY_ABORT + TTY_RESET).encode("utf-8"))
            log.warning("evict %s: tty write got %d of %d bytes out; %s left partial%s",
                        sid, n, len(payload), what,
                        ", reset incomplete" if what == "banner" and n < reset else "")
            return
        if fd is not None:
            try:
                outq = await self._call(procs.tty_outq, tty)
            except Exception:
                outq = None
        if not fallback:
            log.warning("evict %s: tty write got 0 bytes out (outq=%s); %s not written", sid, outq, what)
            return
        log.warning("evict %s: tty write got 0 bytes out (outq=%s); %s injected through iTerm2",
                    sid, outq, what)
        await self.tabs.inject(guid, banner.encode("utf-8"))

    def _still_hibernated(self, row, when):
        st = ledger.state_of(self.conn, row["session_id"])
        if st != HIBERNATED:
            log.warning("evict %s: row is %s %s; tab left as is", row["session_id"][:8], st, when)
            return False
        return True

    def run_on_evict(self, row, title, outcome, eid=None, reason=None):
        """Run the on_evict hook; the eviction row's hook_at is stamped once it has run (or
        when none is configured). An eviction cancelled before this point, or a daemon that
        died while the hook ran, leaves hook_at empty: sweep_hooks replays it. A `restart`
        eviction skips the hook (the session is back seconds later, so a hook that parks or
        reports the session would be wrong); CC_EVICT_REASON tells the hook why otherwise."""
        def done():
            self.hooks_running.discard(eid)
            try:
                ledger.hook_done(self.conn, eid)
            except Exception:
                # it did run: never replay it here, retry the stamp on the next sweep
                if eid is not None:
                    self.replayed.add(eid)
                    self.unstamped.add(eid)
                log.exception("on_evict: could not stamp eviction %s as run", eid)
        exe = self.cfg.path("on_evict") if self.cfg.get("on_evict") else None
        if not exe or reason == "restart":
            done()
            return None
        try:
            ledger.hook_started(self.conn, eid)
        except Exception:
            log.exception("on_evict: could not count a start of eviction %s's hook", eid)
        env = dict(os.environ, CC_SESSION_ID=row["session_id"], CC_SESSION_CWD=row.get("cwd") or "",
                   CC_SESSION_TITLE=title or "", CC_EVICT_OUTCOME=outcome, CC_EVICT_REASON=reason or "")
        if self.on_evict is not None:
            out = self.on_evict(exe, env)
            done()
            return out
        if eid is not None:
            self.hooks_running.add(eid)
        try:
            return asyncio.ensure_future(_run_hook(exe, env, done))
        except RuntimeError:
            self.hooks_running.discard(eid)
            return None

    def sweep_hooks(self, now=None):
        """Replay on_evict for evictions that never ran it: a pass cancelled or a daemon
        that died anywhere between the signal and the hook ('started' rows included), or
        while the hook ran. Only a session still hibernated gets it; one still evicting or
        resuming waits for reconcile / expire_resuming; any other is stamped as not needed.
        Each eviction is replayed at most once per daemon. -> number replayed."""
        now = time.time() if now is None else now
        for eid in sorted(self.unstamped):
            try:
                ledger.hook_done(self.conn, eid, now)
            except Exception:
                log.warning("on_evict: stamp of eviction %s still failing", eid)
                break
            self.unstamped.discard(eid)
        if not self.tracking_checked:
            n = ledger.begin_hook_tracking(self.conn, now)
            if n:
                log.info("on_evict tracking starts: %d earlier eviction(s) count as run", n)
            self.tracking_checked = True
        n = 0
        for r in ledger.pending_hooks(self.conn, now - HOOK_SWEEP_MIN_AGE_S):
            eid = r.pop("eviction_id")
            outcome = r.pop("outcome")
            if eid in self.active or eid in self.hooks_running or eid in self.replayed:
                continue
            st = r.get("state")
            if st in (EVICTING, RESUMING):
                continue
            if st != HIBERNATED or not self.cfg.get("on_evict"):
                ledger.hook_done(self.conn, eid, now)
                continue
            if outcome == "started":
                outcome = "interrupted"
            log.warning("on_evict never ran for %s (eviction %s, %s); running it now",
                        r["session_id"][:8], eid, outcome)
            self.replayed.add(eid)
            self.run_on_evict(r, r.get("title") or r["session_id"][:8], outcome, eid)
            n += 1
        return n


async def _run_hook(exe, env, done=None):
    try:
        p = await asyncio.create_subprocess_exec(exe, env=env, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(p.communicate(), ON_EVICT_TIMEOUT_S)
        except asyncio.TimeoutError:
            p.kill()
            try:
                await asyncio.wait_for(p.wait(), 5)
            except asyncio.TimeoutError:
                pass
            log.warning("on_evict %s timed out after %ss", exe, ON_EVICT_TIMEOUT_S)
        else:
            log.info("on_evict %s exit %s: %s", exe, p.returncode,
                     (out or b"").decode("utf-8", "replace").strip()[:300])
    except Exception as exc:
        log.warning("on_evict %s failed: %s", exe, exc)
    # not on CancelledError (it propagates past this line): the next daemon replays it
    if done is not None:
        try:
            done()
        except Exception:
            log.exception("on_evict: could not stamp the eviction as run")


# ------------------------------------------------------------------ pressure loop (pure-ish)

async def _maybe_await(v):
    if asyncio.iscoroutine(v):
        return await v
    return v


class Pressure(object):
    """Hysteresis + global backoff. evict_fn(free) -> outcome or None (no candidate).
    free_fn and swap_fn may be sync or async. Two triggers: free < low_free_pct ("free"),
    else swap used >= swap_high_pct ("swap"). Every pass stops at high_free_pct; a
    swap-triggered pass also stops once swap is below swap_high_pct - 10. A pass also
    stops after max_evictions_per_pass evictions (0 = no cap); the next tick continues."""

    SWAP_HYSTERESIS = 10

    def __init__(self, cfg, free_fn, clock=time.time, sleep=asyncio.sleep, swap_fn=None):
        self.cfg, self.free_fn, self.clock, self.sleep = cfg, free_fn, clock, sleep
        self.swap_fn = swap_fn
        self.backoff_until = 0.0
        self.trigger = None

    def _trigger(self, free, swap):
        if free < float(self.cfg["low_free_pct"]):
            return "free"
        if free >= float(self.cfg["high_free_pct"]):
            return None  # every pass stops here: a swap pass must not start above it
        swap_high = float(self.cfg.get("swap_high_pct") or 0)
        if swap_high > 0 and swap is not None and swap >= swap_high:
            return "swap"
        return None

    async def relieve(self, free, evict_fn, swap=None):
        high = float(self.cfg["high_free_pct"])
        trigger = None if free is None else self._trigger(free, swap)
        if trigger is None:
            self.trigger = None
            return "comfortable"
        if self.clock() < self.backoff_until:
            return "backoff"
        if trigger != self.trigger:
            log.info("memory pressure: trigger=%s (free %s%%, evict below %s%%; swap %s%%, "
                     "evict at %s%%)", trigger, free, self.cfg["low_free_pct"],
                     "?" if swap is None else swap, self.cfg.get("swap_high_pct"))
        self.trigger = trigger
        swap_stop = float(self.cfg.get("swap_high_pct") or 0) - self.SWAP_HYSTERESIS
        cap = int(self.cfg.get("max_evictions_per_pass") or 0)
        misses = done = 0
        while True:
            outcome = await evict_fn(free)
            if outcome is None:
                return "no-candidate"
            if outcome not in ("term", "killed"):
                misses += 1
                if misses >= MAX_ABORTS_PER_PASS:
                    return "aborted"
                continue
            await self.sleep(float(self.cfg["settle_s"]))
            new = await _maybe_await(self.free_fn())
            if new is None:
                return "unreadable"
            new_swap = None
            if trigger == "swap":
                new_swap = await _maybe_await(self.swap_fn()) if self.swap_fn is not None else None
                if new_swap is None:
                    return "unreadable"
            gained = new - free >= 1 or (trigger == "swap" and swap - new_swap >= 1)
            if not gained:
                self.backoff_until = self.clock() + float(self.cfg["backoff_min"]) * 60
                if trigger == "swap":
                    log.warning("free %s -> %s%%, swap %s -> %s%% after an eviction: the memory "
                                "is elsewhere; no evictions for %s min", free, new, swap, new_swap,
                                self.cfg["backoff_min"])
                else:
                    log.warning("free memory rose %s -> %s%% after an eviction: the memory is "
                                "elsewhere; no evictions for %s min", free, new, self.cfg["backoff_min"])
                return "backoff"
            if new >= high:
                return "relieved"
            if trigger == "swap" and new_swap < swap_stop:
                return "relieved"
            done += 1
            if cap > 0 and done >= cap:
                log.info("memory pressure: %d evictions this pass (max_evictions_per_pass); "
                         "continuing next tick", done)
                return "capped"
            free, swap = new, new_swap


def reconcile(conn, probes, now=None, min_age_s=0.0):
    """Rows left evicting (daemon restart, crash, an eviction that could not confirm its
    kill). Resuming rows belong to expire_resuming. probes: {session_id: ALIVE|GONE|UNKNOWN}
    (bools accepted) or a callable(row). Alive -> the state a hook recorded (else idle) and
    evicted_at cleared, so a later SessionEnd(other) is an exit; gone -> hibernated;
    unknown -> left alone."""
    now = time.time() if now is None else now
    fixed = []
    for r in ledger.all_rows(conn, "state=? AND COALESCE(state_since, 0) <= ?",
                             (EVICTING, now - min_age_s)):
        st = _as_state(probes(r) if callable(probes) else probes.get(r["session_id"], procs.UNKNOWN))
        if st == procs.UNKNOWN:
            continue
        with ledger.tx(conn):
            if st == procs.ALIVE:
                conn.execute("UPDATE sessions SET state=COALESCE(held_state, ?), held_state=NULL, "
                             "evicted_at=NULL, state_since=? WHERE session_id=? AND state=?",
                             (IDLE, now, r["session_id"], r["state"]))
            else:
                conn.execute("UPDATE sessions SET state=?, held_state=NULL, state_since=? WHERE "
                             "session_id=? AND state=?", (HIBERNATED, now, r["session_id"], r["state"]))
        fixed.append((r["session_id"], r["state"], ledger.state_of(conn, r["session_id"])))
    return fixed


def startup_reconcile(conn, cfg, now=None, probes=None):
    """reconcile() at daemon start, with the same age floor as the tick: a row a killed
    daemon left evicting moments ago may hold a claude that is still exiting after SIGTERM.
    Read as alive, it would become idle with evicted_at cleared, and its SessionEnd would
    then count as a real exit (claims released, no hook). The tick settles young rows."""
    rows = ledger.all_rows(conn, "state=?", (EVICTING,))
    return reconcile(conn, probes if probes is not None else probe_rows(rows), now,
                     min_age_s=float(cfg["term_grace_s"]) + 60)


def startup_ledger(conn, cfg, now=None, probes=None):
    """main()'s ledger step before any loop runs: reconcile what a previous daemon left
    evicting (startup_reconcile), and start on_evict tracking, so no eviction this daemon
    makes can be mistaken for an older one. -> the reconciled rows."""
    fixed = startup_reconcile(conn, cfg, now, probes)
    n = ledger.begin_hook_tracking(conn, now)
    if n:
        log.info("on_evict tracking starts: %d earlier eviction(s) count as run", n)
    return fixed


def expire_resuming(conn, cfg, now=None, probes=None):
    """R10: a resuming row with no SessionStart after resume_timeout_s. With probes, a row
    whose (cc-resume-claimed) identity is alive becomes idle; unknown is left alone. An alive
    one was resumed even though its SessionStart never landed, so it gets resumed_at = now as
    SessionStart(resume) would have stamped it: without it the resume cooldown never applies
    and the idle pass hibernates a tab the owner just woke. -> [(session_id, new_state)]."""
    now = time.time() if now is None else now
    cutoff = now - float(cfg["resume_timeout_s"])
    out = []
    for r in ledger.all_rows(conn, "state=? AND state_since < ?", (RESUMING, cutoff)):
        st = _as_state(probes.get(r["session_id"], procs.GONE)) if probes is not None else procs.GONE
        if st == procs.UNKNOWN:
            continue
        with ledger.tx(conn):
            if st == procs.ALIVE:
                cur = conn.execute("UPDATE sessions SET state=?, state_since=?, resumed_at=? "
                                   "WHERE session_id=? AND state=?",
                                   (IDLE, now, now, r["session_id"], RESUMING))
            else:
                cur = conn.execute("UPDATE sessions SET state=?, state_since=? WHERE session_id=? "
                                   "AND state=?", (HIBERNATED, now, r["session_id"], RESUMING))
        if cur.rowcount:
            out.append((r["session_id"], IDLE if st == procs.ALIVE else HIBERNATED))
    return out


def expired_summary(expired):
    """The tick's log line for expire_resuming's result: each session and where it went."""
    return "%d resuming row(s) timed out: %s" % (
        len(expired), ", ".join("%s -> %s" % (sid[:8], st) for sid, st in expired))


def probe_rows(rows):
    """{session_id: ALIVE|GONE|UNKNOWN} (blocking; run it in an executor)."""
    return {r["session_id"]: procs.identity_probe(r.get("pid"), r.get("pid_start")) for r in rows}


def resumed_proc(pid, sid):
    """{tty, interactive} for pid when its command line has `sid` as a whole argument (cc-resume
    execs `claude --resume <sid>`), else None (blocking; run it in an executor). Interactive
    is read as cli.find_proc reads it (procs.interactive_of)."""
    info = procs.proc_info(pid)
    if not info or sid not in (info.get("command") or "").split():
        return None
    return {"tty": procs.norm_tty(info.get("tty")), "interactive": procs.interactive_of(pid, info["command"])}


def backoff_delays(start=5, cap=60):
    d = start
    while True:
        yield d
        d = min(cap, d * 2)


# ------------------------------------------------------------------ iTerm2 side

def iterm_running():
    try:
        r = subprocess.run(["osascript", "-e", 'application id "com.googlecode.iterm2" is running'],
                           capture_output=True, text=True, timeout=10)
    except subprocess.SubprocessError:
        return False
    return r.stdout.strip() == "true"


API_DISABLED_RETRY_S = 600
API_DISABLED_CHUNK_S = 60  # liveness is written before each chunk (doctor: DAEMON_FRESH_S 120)
ALONE_CHECK_CHUNK_S = 10


def api_disabled(exc):
    """True when a cookie request failed because iTerm2's Python API is switched off."""
    return "not enabled" in str(exc).lower()


def request_cookie():
    """ITERM2_COOKIE/ITERM2_KEY via AppleScript, 10 s timeout. Raises on failure."""
    r = subprocess.run(["osascript", "-e", 'tell application id "com.googlecode.iterm2" to '
                        'request cookie and key for app named "cc-sessions"'],
                       capture_output=True, text=True, timeout=10)
    parts = r.stdout.strip().split()
    if r.returncode != 0 or len(parts) != 2:
        raise RuntimeError("iTerm2 refused a cookie: %s" % (r.stderr.strip()[:160] or "empty reply"))
    os.environ["ITERM2_COOKIE"], os.environ["ITERM2_KEY"] = parts


class ItermTabs(object):
    def __init__(self, app, connection):
        self.app, self.connection = app, connection

    def _s(self, guid):
        return self.app.get_session_by_id(guid) if guid else None

    async def job_name(self, guid):
        s = self._s(guid)
        if s is None:
            return None
        return (await iterm_call(s.async_get_variable("jobName"), "jobName")) or ""

    async def tty(self, guid):
        s = self._s(guid)
        return (await iterm_call(s.async_get_variable("tty"), "tty")) if s is not None else None

    async def is_visible(self, guid):
        for w in self.app.terminal_windows:
            cur = w.current_tab
            if cur is not None and any(s.session_id == guid for s in cur.sessions):
                return True
        return False

    async def inject(self, guid, data):
        s = self._s(guid)
        if s is not None:
            await iterm_call(s.async_inject(data), "inject")

    async def set_name(self, guid, name):
        s = self._s(guid)
        if s is not None:
            await iterm_call(s.async_set_name(name), "set_name")

    async def send_text(self, guid, text):
        s = self._s(guid)
        if s is not None:
            await iterm_call(s.async_send_text(text), "send_text")

    async def new_tab(self, text, select=True):
        """select=False (a wake another session asked for) puts the window's selected tab
        back, so the new tab never lands under the owner's keystrokes."""
        w = self.app.current_terminal_window
        before = None
        if w is None:
            import iterm2
            w = await iterm_call(iterm2.Window.async_create(self.connection), "create window")
            t = w.current_tab
        else:
            before = None if select else w.current_tab
            t = await iterm_call(w.async_create_tab(), "create tab")
        # a tab fresh from async_create_tab has no active session id yet: current_session is None
        s = t.current_session or t.sessions[0]
        if not select and before is not None and before.tab_id != t.tab_id:
            try:  # before typing: the shorter the new tab stays selected, the fewer stray keys reach it
                await iterm_call(before.async_select(order_window_front=False), "select tab")
            except Exception as exc:
                log.warning("background wake: could not reselect tab %s: %s", before.tab_id, exc)
        await iterm_call(s.async_send_text(text), "send_text")
        return s.session_id


class _NoRPCException(Exception):
    """Stands in for iterm2.rpc.RPCException when the iterm2 package is not loaded."""


def _rpc_exception():
    """From the already-loaded package (main() imports iterm2 before any snapshot); never
    imports it, so this module stays importable and testable without iterm2."""
    return getattr(sys.modules.get("iterm2.rpc"), "RPCException", None) or _NoRPCException


_last_skipped = frozenset()


async def _session_tty(s, rpc_exc, skipped=None):
    """A session closed between listing and asking answers with an RPCException: skip it
    (recorded in `skipped` as {guid: reason}; focus_snapshot logs the set when it changes)."""
    try:
        return procs.norm_tty(await s.async_get_variable("tty"))
    except rpc_exc as exc:
        if skipped is not None:
            skipped[getattr(s, "session_id", "?")] = str(exc)
        return None


def _log_skipped(skipped):
    global _last_skipped
    now = frozenset(skipped)
    if now != _last_skipped:
        if now:
            log.info("focus snapshot: skipping %d session(s): %s", len(now),
                     ", ".join("%s (%s)" % (g, skipped[g]) for g in sorted(now)))
        else:
            log.info("focus snapshot: no sessions skipped")
        _last_skipped = now


async def focus_snapshot(app, cache=None, fresh=True):
    """{tty_guid: {tty: guid}, visible_ttys: set, visible_guids: set, panes: int,
    skipped: int, reads: int}. Visible = every pane of each window's current tab. The tty
    reads run concurrently; `skipped` counts panes whose tty read raised an RPCException.
    `cache` ({guid: tty}, updated in place): unless `fresh`, only GUIDs it lacks, or that
    share a tty with another GUID, are read; it keeps exactly the panes now in the model
    whose tty is known (a failed or empty read is never cached). So on a cached walk
    `skipped` counts failures among the panes actually read: a pane whose read keeps failing
    is never cached and is read and counted on every walk, and blindness stays visible."""
    rpc_exc = _rpc_exception()
    panes = []
    for w in app.terminal_windows:
        cur = w.current_tab
        for t in w.tabs:
            shown = cur is not None and t.tab_id == cur.tab_id
            for s in t.sessions:
                panes.append((s, shown))
    known = {} if cache is None or fresh else dict(cache)
    shared = collections.defaultdict(list)
    for s, _ in panes:
        if known.get(s.session_id):
            shared[known[s.session_id]].append(s.session_id)
    dup = {g for gs in shared.values() if len(gs) > 1 for g in gs}
    todo = [i for i, (s, _) in enumerate(panes) if s.session_id not in known or s.session_id in dup]
    # return_exceptions: every read finishes (none left running or unretrieved) before the
    # first non-RPCException failure, in pane order, propagates.
    skipped = {}
    got = await asyncio.gather(*[_session_tty(panes[i][0], rpc_exc, skipped) for i in todo],
                               return_exceptions=True)
    for tty in got:
        if isinstance(tty, BaseException) and not isinstance(tty, rpc_exc):
            raise tty
    _log_skipped(skipped)
    ttys = [known.get(s.session_id) for s, _ in panes]
    for i, tty in zip(todo, got):
        ttys[i] = None if isinstance(tty, BaseException) else tty
    if cache is not None:
        cache.clear()
        cache.update((s.session_id, tty) for (s, _), tty in zip(panes, ttys) if tty)
    tty_guid, visible, vguids = {}, set(), set()
    for (s, shown), tty in zip(panes, ttys):
        if tty:
            tty_guid[tty] = s.session_id
        if shown:
            vguids.add(s.session_id)
            if tty:
                visible.add(tty)
    return {"tty_guid": tty_guid, "visible_ttys": visible, "visible_guids": vguids,
            "panes": len(panes), "skipped": len(skipped), "reads": len(todo)}


def _current_tab_id(w):
    cur = w.current_tab
    return cur.tab_id if cur is not None else None


def _moved_tabs(order):
    """The fewest tabs that, picked up and put back, turn the old order into `order` (the
    old indexes at their new positions): every tab outside one longest run already in
    order. -> their old indexes."""
    best, back = [1] * len(order), [-1] * len(order)
    for j in range(len(order)):
        for i in range(j):
            if order[i] < order[j] and best[i] + 1 > best[j]:
                best[j], back[j] = best[i] + 1, i
    keep = set()
    j = max(range(len(order)), key=best.__getitem__) if order else -1
    while j >= 0:
        keep.add(order[j])
        j = back[j]
    return [i for i in order if i not in keep]


class Wake(object):
    """Ends one loop's wait early: a ledger write, a tab switch, a deadline. The first
    reason since the loop last woke is the trigger. The future is made inside wait, on the
    running loop, never at construction."""

    def __init__(self):
        self.why = None
        self.fut = None

    def set(self, why):
        if self.why is None:
            self.why = why
        if self.fut is not None and not self.fut.done():
            self.fut.set_result(None)

    async def wait(self, timeout):
        """-> the trigger, or None when the timeout ran out first."""
        if self.why is None:
            self.fut = asyncio.get_running_loop().create_future()
            try:
                await asyncio.wait_for(self.fut, timeout)
            except asyncio.TimeoutError:
                pass
            finally:
                self.fut = None
        why, self.why = self.why, None
        return why


class LedgerWatch(object):
    """kqueue on the ledger's -wal file: every writer (hooks, the CLI, this daemon) appends
    to it and a reader never does, so a write wakes the loops in well under a second. The
    daemon's own writes wake it too; the loop finds nothing and waits again. A burst of
    writes is one wake DEBOUNCE_S after its first. The -wal file can be missing (no writer
    yet) or replaced: ensure() arms it again. Any error removes the reader for good, never
    a hot loop on a readable fd, and the loops live on their safety timeout."""

    DEBOUNCE_S = 0.3

    def __init__(self, path, on_write):
        self.path, self.on_write = path, on_write
        self.loop = self.kq = self.fd = self.timer = None
        self.first = None
        self.again = False  # an event came while the debounce timer was pending
        self.dead = False

    def start(self, loop):
        """-> True when the reader is on the loop."""
        if not hasattr(select, "kqueue"):
            self.dead = True
            return False
        try:
            self.loop, self.kq = loop, select.kqueue()
            loop.add_reader(self.kq.fileno(), self._ready)
        except Exception as exc:
            self._fail(exc)
            return False
        self.ensure()
        return True

    def ensure(self):
        """Watch the -wal file when nothing is watched (missing at start, or replaced)."""
        if self.dead or self.kq is None or self.fd is not None:
            return
        try:
            fd = os.open(self.path, getattr(os, "O_EVTONLY", os.O_RDONLY))
        except OSError:
            return
        try:
            self.kq.control([select.kevent(
                fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_DELETE |
                select.KQ_NOTE_RENAME)], 0, 0)
        except Exception as exc:
            os.close(fd)
            self._fail(exc)
            return
        self.fd = fd

    def _ready(self):
        try:
            evs = self.kq.control(None, 16, 0)
            if any(e.fflags & (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME) for e in evs):
                self._close_fd()
                self.ensure()
            if evs and self.timer is not None:
                self.again = True
            elif evs:
                self.first = time.time()
                self.timer = self.loop.call_later(self.DEBOUNCE_S, self._fire)
        except Exception as exc:
            self._fail(exc)

    def _fire(self):
        """NOTE_WRITE can come before the commit is visible: a write that landed while the
        timer was pending gets one more wake after this one."""
        self.timer = None
        try:
            self.on_write(self.first)
        except Exception as exc:
            self._fail(exc)
            return
        if self.again:
            self.again = False
            self.first = time.time()
            self.timer = self.loop.call_later(self.DEBOUNCE_S, self._fire)

    def _close_fd(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _fail(self, exc):
        if not self.dead:
            log.warning("ledger watch failed (%s); the loops fall back to their safety poll", exc)
        self.dead = True
        self.stop()

    def stop(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.kq is not None:
            with contextlib.suppress(Exception):
                self.loop.remove_reader(self.kq.fileno())
            self.kq.close()
            self.kq = None
        self._close_fd()


def tab_layout(app, tty_guid):
    """The ordered windows, tabs and panes for a tab snapshot, from what the app already
    knows plus focus_snapshot's tty_guid inverted: no RPC."""
    guid_tty = {g: t for t, g in tty_guid.items()}
    return [{"window_id": w.window_id,
             "tabs": [{"tab_id": t.tab_id,
                       "sessions": [{"guid": s.session_id, "tty": guid_tty.get(s.session_id)}
                                    for s in t.sessions]} for t in w.tabs]}
            for w in app.terminal_windows]


class Daemon(object):
    MAX_TICK_FAILURES = 3
    SNAPSHOT_TIMEOUT_S = 15

    def __init__(self, cfg, conn, app, connection, dry_run):
        self.cfg, self.conn, self.app, self.connection = cfg, conn, app, connection
        self.dry_run = dry_run
        self.tabs = ItermTabs(app, connection)
        self.evictor = Evictor(conn, cfg, self.tabs, offload=self.off)
        self.prompt_recheck = _prompt_recheck
        self.pressure = Pressure(cfg, lambda: self.off(procs.free_pct),
                                 swap_fn=lambda: self.off(procs.swap_pct))
        self.evict_lock = asyncio.Lock()
        self.pass_lock = asyncio.Lock()  # one pressure or idle pass at a time
        self.sort_lock = asyncio.Lock()  # one tab-sort pass at a time (sort loop + request)
        self.started_at = time.time()
        self.last_fire = {}
        self.last_reap = self.last_prune = 0.0
        self.last_said = None
        self.busy_depth = 0
        self.pass_marked = False
        self.idle_disabled_said = False
        self.visible = {}  # tty -> guid shown right now
        self.blind_since = None
        self.last_blind_meta = None
        self.instance = None  # this daemon's iTerm2: it exits on any connection loss
        self.gui = None  # loginwindow and WindowServer identities, written into the snapshot
        self.tty_cache = {}  # guid -> tty: a pane's tty never changes, so it is read once
        self.tty_full_at = None  # last snapshot that re-read every pane
        self.walking = None  # future of the full walk running now, if any
        self.last_ghosts = 0.0
        self.last_reopen = 0.0
        # activity-driven tab sort (sort_loop)
        self.sort_sig = None  # signature of the inputs of the last completed pass
        self.sorted_at = {}  # window id -> start of the last pass that sorted it
        self.win_seen = {}  # window id -> (tab ids, current tab id) at the previous poll
        self.quiet_until = {}  # window id -> no sort before this (you just switched or moved tabs)
        self.focus_tab = {}  # window id -> the tab its last focus event selected (quiet stamped)
        # the tab that has focus now, across windows: (tab id, receipt time, pane guids). Kept
        # in memory only; leaving it writes one focus event when the visit counts (visit_focus)
        self.visit = None
        self.clock = time.time
        self.sleep = asyncio.sleep
        self.sort_last_pass = 0.0  # start of the last pass (the floor when no window gates)
        self.request_hold = {}  # request id -> not before this (a REQUEST_RETRY waits its turn)
        self.kept_why = {}  # session id -> why an explicit pick kept it (the hibernate request's result)
        self.said = set()  # one-time warnings already logged
        self.sort_wake, self.request_wake = Wake(), Wake()
        self.watch = None  # LedgerWatch, started by run_loops
        self.sort_due = None  # when the sort loop must look again (a deadline a poll asked for)
        self.sort_changed_at = None  # the first change no completed pass has covered yet (lag)
        self.sort_backoff = 0.0
        self.sort_retry_at = 0.0  # no pass before this after an incomplete one
        self.sort_failed = False  # the last pass was cut short (not just quiet windows left)
        self.sort_defer = None  # earliest end of a quiet period the last pass waited out
        self.sort_moved = []  # tab ids the last pass moved
        # window id -> (tab ids before, tab ids asked for) of the last set_tabs, while the
        # model still shows the order from before it
        self.sort_expected = {}
        self.sort_set = {}  # window id -> tab ids the last pass set

    async def off(self, fn, *args):
        """Blocking work (ps, transcript reads, stats) in an executor; SQLite stays here."""
        return await asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *args))

    async def identity(self, row):
        return _as_state(await self.off(procs.identity_probe, row.get("pid"), row.get("pid_start")))

    async def snapshot(self, fresh=False):
        """A slow snapshot on a live connection is a plain TimeoutError, so tick_loop's
        consecutive-failure rule decides; only a closed websocket is ConnectionLost. Panes'
        ttys come from tty_cache except on the first snapshot, every tty_refresh_s, and with
        fresh=True, which re-read every pane. One full walk at a time: a snapshot asked for
        while one runs waits for it, then reads from the cache it left."""
        waited = False
        while self.walking is not None:
            waited = True
            await asyncio.shield(self.walking)
        now = time.time()
        full = (fresh and not waited) or self.tty_full_at is None or \
            now - self.tty_full_at >= float(self.cfg.get("tty_refresh_s") or 0)
        done = None
        if full:
            done = self.walking = asyncio.get_running_loop().create_future()
        try:
            focus = await asyncio.wait_for(focus_snapshot(self.app, self.tty_cache, full),
                                           self.SNAPSHOT_TIMEOUT_S)
        except asyncio.TimeoutError:
            what = "iTerm2 did not answer a focus snapshot in %ss" % self.SNAPSHOT_TIMEOUT_S
            if not connection_alive(self.connection):
                raise ConnectionLost(what)
            raise TimeoutError(what)
        finally:
            if done is not None:
                self.walking = None
                done.set_result(None)
        if full:
            self.tty_full_at = now
        self.record_blindness(focus)
        return focus

    def record_blindness(self, focus, now=None):
        """meta `skipped_sessions` = panes the last snapshot could not read; `blind_since` =
        when every pane (of at least one) started being skipped, "" once any pane reads.
        Written only on change; doctor warns on a long blind spell."""
        panes, skipped = focus.get("panes", 0), focus.get("skipped", 0)
        blind = panes > 0 and skipped == panes
        if blind and self.blind_since is None:
            self.blind_since = time.time() if now is None else now
        elif not blind:
            self.blind_since = None
        state = (skipped, self.blind_since)
        if state == self.last_blind_meta:
            return
        values = {"skipped_sessions": skipped,
                  "blind_since": "" if self.blind_since is None else self.blind_since}
        try:
            if self.conn.in_transaction:
                for k, v in values.items():
                    ledger.set_meta(self.conn, k, v)
            else:
                with ledger.tx(self.conn):
                    for k, v in values.items():
                        ledger.set_meta(self.conn, k, v)
            self.last_blind_meta = state
        except Exception:
            log.exception("could not record snapshot blindness")

    def stamp_visibility(self, focus, now=None):
        """last_focus_at = now for rows shown now AND rows that were shown until now."""
        new = {t: focus["tty_guid"][t] for t in focus["visible_ttys"] if t in focus["tty_guid"]}
        both = dict(self.visible)
        both.update(new)
        ledger.stamp_visible(self.conn, both, now)
        self.visible = new

    async def write_tab_snapshot(self, focus, now=None):
        """The ordered tab list, to the file `restore` reads. A failure is logged and never
        fails the tick. A snapshot whose every tty read failed is not written: it would
        replace a good file with one where no tab has a session. -> write_snapshot's word."""
        try:
            panes = focus.get("panes", 0)
            if panes and focus.get("skipped", 0) == panes:
                return None
            windows = tab_layout(self.app, focus["tty_guid"])
            if not windows:
                return None
            if self.instance is None:
                self.instance = await self.off(tab_snapshots.iterm_instance)
                if self.instance is None:
                    return None
            if self.gui is None:
                self.gui = await self.off(tab_snapshots.gui_session)
            states = LIVE_STATES + PARKED_STATES
            rows = ledger.all_rows(self.conn, "ended_at IS NULL AND state IN (%s)" %
                                   ",".join("?" * len(states)), states)
            snap = tab_snapshots.build_snapshot(self.instance, windows, rows, now, self.gui)
            return await self.off(tab_snapshots.write_snapshot, self.cfg, snap)
        except Exception:
            log.exception("tab snapshot failed")
            return None

    def sort_mode(self):
        return str(self.cfg.get("tab_sort") or "off").strip().lower()

    async def sort_tabs(self, focus, force=False):
        """Keep every window's tabs in cc-tabs' sort order (tabsort: pinned, needs you, the
        rest by recency, non-Claude tabs after), where a tab you used counts at the exact
        time and a turn event as of the start of its tab_sort_bucket_s slot. sort_loop
        runs it after activity when tab_sort is "recent"; force (the tab-sort request) sorts
        once whatever the config, every tab, with no current-tab hold or quiet period.
        Reordering moves tabs without selecting one, so no focus event wakes anything.
        -> a result word for the request log."""
        word, _ = await self.sort_pass(focus, force)
        return word

    async def sort_pass(self, focus, force=False, now=None):
        """sort_tabs -> (word, complete). complete: every window was sorted or needed
        nothing, so the inputs it ran on need no further pass."""
        if not force and self.sort_mode() != "recent":
            return "tab_sort is %s" % self.sort_mode(), True
        async with self.sort_lock:
            return await self._sort_tabs(focus, force, now)

    async def _sort_tabs(self, focus, force=False, now=None):
        self.sort_failed, self.sort_defer, self.sort_moved = True, None, []
        if await self.off(tab_snapshots.restore_running, self.cfg):
            return "a restore is running", False
        # any skipped pane would read as a non-Claude tab and get shoved to the back
        if focus.get("skipped", 0):
            return "snapshot skipped %d pane(s)" % focus["skipped"], False
        self.sort_failed = False
        now = time.time() if now is None else now
        states = LIVE_STATES + PARKED_STATES
        rows = ledger.all_rows(self.conn, "ended_at IS NULL AND state IN (%s)" %
                               ",".join("?" * len(states)), states)
        times = activity.newest_events(self.conn)  # the file half runs in the executor
        focus_at = activity.focus_times(self.conn)
        doc, err = tabgroups.read(self.cfg)
        if err:
            log.warning("tab sort: %s; sorting with no groups or pins", err)
        live, parked = tab_snapshots.session_index(rows)
        guid_tty = {g: t for t, g in focus["tty_guid"].items()}
        wins, complete = [], True
        self.sort_set = {}
        for w in self.app.terminal_windows:
            tabs = list(w.tabs)
            if len(tabs) < 2:
                continue
            quiet = self.quiet_until.get(w.window_id, 0)
            if not force and now < quiet:
                complete = False
                self.sort_defer = quiet if self.sort_defer is None else min(self.sort_defer, quiet)
                continue
            self.sorted_at[w.window_id] = now
            cur = None if force else _current_tab_id(w)
            tab_rows = []
            for t in tabs:
                matched = [tab_snapshots.pane_row(
                    {"guid": s.session_id, "tty": guid_tty.get(s.session_id)}, live, parked)
                    for s in t.sessions]
                tab_rows.append([r for r in matched if r])
            wins.append((w, tabs, tab_rows, cur))
        if not wins:
            return "moved 0 tab(s)", complete
        orders = await self.off(self._tab_orders, [trs for _, _, trs, _ in wins],
                                times, focus_at, doc, now)
        moved = 0
        for (w, tabs, _, cur), order in zip(wins, orders):
            ids = [t.tab_id for t in tabs]
            if cur is not None and cur in ids:
                order = tabsort.hold_current(order, ids.index(cur))
            if order == list(range(len(tabs))):
                continue
            want = [ids[i] for i in order]
            # set_tabs went out and the model still shows the order from before it: nothing to
            # do again. A forced sort never trusts that (a notification may have been lost).
            if not force and self.sort_expected.get(w.window_id) == (ids, want):
                continue
            moving = [ids[i] for i in _moved_tabs(order)]
            n = len(moving)
            if self.dry_run:
                log.info("DRY RUN would move %d tab(s) in window %s", n, w.window_id)
                continue
            # the executor pass took time: a window the user changed meanwhile is skipped,
            # or async_set_tabs would move a torn-off tab back (and close its new window)
            if [t.tab_id for t in w.tabs] != ids:
                log.info("tab sort: window %s changed during the pass; skipped", w.window_id)
                complete = False
                self._defer_user(w.window_id, now)
                continue
            if not force and _current_tab_id(w) != cur:
                log.info("tab sort: window %s switched tabs during the pass; skipped", w.window_id)
                complete = False
                self._defer_user(w.window_id, now)
                continue
            await iterm_call(w.async_set_tabs([tabs[i] for i in order]), "set_tabs")
            self.sort_set[w.window_id] = want
            if [t.tab_id for t in w.tabs] == want:
                # the model shows it already: the next poll compares against this order
                self.sort_expected.pop(w.window_id, None)
                self.win_seen[w.window_id] = (want, _current_tab_id(w))
            else:
                self.sort_expected[w.window_id] = (ids, want)
            moved += n
            self.sort_moved += moving
        if moved and force:
            log.info("tab sort moved %d tab(s): %s", moved, " ".join(map(str, self.sort_moved)))
        return "moved %d tab(s)" % moved, complete

    def _defer_user(self, wid, now):
        """A window you changed during the pass: no doubling backoff (that is for skipped
        panes and a running restore), a flat retry at its quiet end, else SORT_BACKOFF_S."""
        until = self.quiet_until.get(wid, 0)
        until = until if until > now else now + SORT_BACKOFF_S
        self.sort_defer = until if self.sort_defer is None else min(self.sort_defer, until)

    def _tab_orders(self, window_tab_rows, times, focus_at, doc, now):
        """The blocking half of a sort, one pass for every window (the activity fallback and,
        with tab_sort_working, the Working test read transcripts): executor work, no SQLite.
        tabsort.window_plans is also what `cc-tabs sort` runs, so both give one order."""
        return [order for order, _ in tabsort.window_plans(
            self.cfg, window_tab_rows, times, focus_at, doc, now, lambda: Facts(self.cfg, now))]

    def observe_windows(self, now):
        """Once per sort poll: a window whose current tab changed since the previous poll, or
        whose tab order changed in a way set_tabs did not ask for (a drag, a new or closed
        tab), is quiet for tab_sort_quiet_s. A switch to the tab a focus event already stamped
        (stamp_focus, at receipt) is not stamped again here. An expectation ends once the model
        shows anything but the order from before set_tabs: the order asked for, or whatever
        you made it."""
        quiet_s = float(self.cfg.get("tab_sort_quiet_s") or 0)
        seen = {}
        for w in self.app.terminal_windows:
            wid, ids, cur = w.window_id, [t.tab_id for t in w.tabs], _current_tab_id(w)
            exp = self.sort_expected.get(wid)
            want = exp[1] if exp else None
            if exp and ids != exp[0]:
                del self.sort_expected[wid]
            prev = self.win_seen.get(wid)
            if prev is not None:
                moved = ids != prev[0] and ids != want
                switched = cur != prev[1] and cur != self.focus_tab.get(wid)
                if (moved or switched) and quiet_s > 0:
                    self.quiet_until[wid] = now + quiet_s
            if cur is not None and cur == self.focus_tab.get(wid):
                del self.focus_tab[wid]  # seen: a later switch back to it is a new switch
            seen[wid] = (ids, cur)
        self.win_seen = seen
        for table in (self.quiet_until, self.sorted_at, self.focus_tab):
            for wid in [k for k in table if k not in seen]:
                del table[wid]
        for wid in [k for k in self.sort_expected if k not in seen]:
            del self.sort_expected[wid]

    def _shown_ids(self, wid, ids):
        """The window's tab ids, or the order set_tabs asked for while the model still shows
        the order from before it."""
        exp = self.sort_expected.get(wid)
        return list(exp[1]) if exp and ids == exp[0] else ids

    def sort_signature(self, now):
        """Everything a sort pass reads, cheaply and with no iTerm2 RPC: the newest event id
        and the un-ended rows' (state, subagents), the groups file's mtime and size, every
        window's tab order (the order set_tabs asked for while the model lags) and current
        tab, and a slot of tab_sort_recheck_s for what no signature can see (background work
        ending, stale_busy, activity crossing a bucket)."""
        top, rows = ledger.sort_inputs(self.conn)
        try:
            st = os.stat(tabgroups.path(self.cfg))
            groups = (st.st_mtime_ns, st.st_size)
        except OSError:
            groups = None
        wins = tuple((w.window_id, tuple(self._shown_ids(w.window_id, [t.tab_id for t in w.tabs])),
                      _current_tab_id(w)) for w in self.app.terminal_windows)
        every = float(self.cfg.get("tab_sort_recheck_s") or 0)
        return (top, rows, groups, wins, int(now // every) if every > 0 else 0)

    def stamp_focus(self, tab_id, now=None):
        """A tab switch, at the moment its focus event arrives: the window is quiet from
        now, not from the next poll that notices, and the sort loop wakes to schedule the
        end of it. -> the window id, or None for a tab in no terminal window."""
        now = self.clock() if now is None else now
        for w in self.app.terminal_windows or ():
            if any(t.tab_id == tab_id for t in w.tabs):
                self.focus_tab[w.window_id] = tab_id
                quiet_s = float(self.cfg.get("tab_sort_quiet_s") or 0)
                if quiet_s > 0:
                    self.quiet_until[w.window_id] = now + quiet_s
                if self.sort_changed_at is None:
                    self.sort_changed_at = now
                self.sort_wake.set("focus")
                return w.window_id
        return None

    def _tab_by_id(self, tab_id):
        get = getattr(self.app, "get_tab_by_id", None)
        if get is not None:
            return get(tab_id)
        for w in self.app.terminal_windows or ():
            for t in w.tabs:
                if t.tab_id == tab_id:
                    return t
        return None

    def _tab_of_session(self, session):
        guid = getattr(session, "session_id", None)
        for w in self.app.terminal_windows or ():
            for t in w.tabs:
                if any(s.session_id == guid for s in t.sessions):
                    return t
        return None

    def track_visit(self, tab_id, session, now=None):
        """focus_loop's call into visit_focus: the tab of the update (a pane or window change
        names a session, whose tab is looked up). A bug here is logged and never keeps the
        focus handler from waking a tab. -> the tab id of a visit that just started (for
        visit_settled), None for an event on the tab already visited or no tab."""
        try:
            if tab_id is None and session is not None:
                tab = self._tab_of_session(session)
                tab_id = tab.tab_id if tab is not None else None
            if tab_id is not None:
                if self.visit is not None and self.visit[0] == tab_id:
                    return None  # the same visit (a pane click, the window became key): no restart
                self.visit_focus(tab_id, now)
                return tab_id
        except Exception:
            log.exception("focus: visit tracking failed")
        return None

    def visit_focus(self, tab_id, now=None):
        """A focus event for tab `tab_id`, at receipt: the global visit moves to it. The
        visit it ends (another tab) counts as using that tab when it lasted at least
        tab_sort_focus_dwell_s, or a prompt went to one of its sessions meanwhile; only then
        is one focus event written for its sessions, at the leave time. Flicking through tabs
        writes nothing, so it wakes no sort. In memory and O(1) on the notification path; a
        visit that ends does one small read (and the write when it counts).
        self.visit = (tab id, dwell start, pane guids or None, receipt): the dwell start moves
        to when the focus handler returned (visit_settled), the prompt window keeps the
        receipt. Guids None = a tab not in the app model yet, resolved when it is left.
        -> the "why" written, or None."""
        now = self.clock() if now is None else now
        dwell = self.knob_s("tab_sort_focus_dwell_s", 3, -1.0, 86400.0)
        prev = self.visit
        if prev is not None and prev[0] == tab_id:
            return None
        self.visit = (tab_id, now, self._tab_guids(tab_id), now)
        if prev is None or dwell < 0:
            return None
        why = "dwell" if now - prev[1] >= dwell else None
        guids = prev[2] if prev[2] is not None else self._tab_guids(prev[0])
        try:
            sids = self._visit_sessions(guids)
            if why is None and ledger.prompted_since(self.conn, sids, prev[3]):
                why = "prompt"
            if why is None or not ledger.add_focus(self.conn, sids, now, why):
                return None
        except sqlite3.Error as exc:
            log.warning("focus: could not record a visit to tab %s: %s", prev[0], exc)
            return None
        log.debug("focus: tab %s used (%s, %.1fs): %s", prev[0], why, now - prev[1],
                  " ".join(s[:8] for s in sids))
        return why

    def visit_settled(self, tab_id, now=None):
        """focus_loop, after the focus handler for `tab_id` returned: the visit's dwell counts
        from now. The handler can take seconds (a tty walk, a wake); counting that time would
        commit a visit you never made. A later event that already moved the visit is left."""
        v = self.visit
        if v is not None and v[0] == tab_id:
            self.visit = (v[0], self.clock() if now is None else now, v[2], v[3])

    def _tab_guids(self, tab_id):
        tab = self._tab_by_id(tab_id) if tab_id is not None else None
        return tuple(s.session_id for s in tab.sessions) if tab is not None else None

    def _visit_sessions(self, guids):
        """The session ids of a tab's panes, matched as the sort matches them (the live row on
        the pane's tty, else a parked row bound to its guid). ttys come from tty_cache, never
        an RPC: the focus handler's snapshot reads a new pane's tty before the visit can end."""
        if not guids:
            return []
        ttys = [t for t in (self.tty_cache.get(g) for g in guids) if t]
        states = LIVE_STATES + PARKED_STATES
        where = "ended_at IS NULL AND state IN (%s) AND (iterm_guid IN (%s)" % (
            ",".join("?" * len(states)), ",".join("?" * len(guids)))
        args = list(states) + list(guids)
        if ttys:
            where += " OR tty IN (%s)" % ",".join("?" * len(ttys))
            args += ttys
        live, parked = tab_snapshots.session_index(ledger.all_rows(self.conn, where + ")", args))
        out = []
        for g in guids:
            r = tab_snapshots.pane_row({"guid": g, "tty": self.tty_cache.get(g)}, live, parked)
            if r and r["session_id"] not in out:
                out.append(r["session_id"])
        return out

    def on_ledger_write(self, at):
        """LedgerWatch: a write landed in the ledger at `at`; both loops look."""
        if self.sort_changed_at is None:
            self.sort_changed_at = at
        self.sort_wake.set("event")
        self.request_wake.set("event")

    def say_once(self, key, msg, *args):
        if key not in self.said:
            self.said.add(key)
            log.warning(msg, *args)

    def knob_s(self, key, default, lo, hi):
        """A seconds knob within lo..hi; anything that is not a number is the default."""
        raw = self.cfg.get(key, default)
        try:
            v = float(raw)
            if v != v:
                raise ValueError(raw)
        except (TypeError, ValueError):
            self.say_once(key, "%s %r is not a number; using %s", key, raw, default)
            return float(default)
        return min(max(v, lo), hi)

    def safety_s(self):
        return self.knob_s("wake_safety_s", 30, 5.0, 300.0)

    async def sort_poll(self, now=None, trigger=None):
        """One sort_loop step. The signature is taken before the pass reads anything, so
        activity during a pass makes another; it is kept only when the pass completed (not
        when a restore ran, panes were skipped, or a window was deferred or changed).
        Every outcome that waits ("too soon", "quiet", "backoff", "incomplete") sets
        sort_due to the moment it ends, else nothing wakes the loop until the safety poll.
        tab_sort_min_interval_s is per window: a pass over one window never holds back
        another whose quiet period just ended. -> a word for tests."""
        self.sort_due = None
        if self.sort_mode() != "recent":
            return "off"
        now = self.clock() if now is None else now
        every = float(self.cfg.get("tab_sort_recheck_s") or 0)
        slot_end = (int(now // every) + 1) * every if every > 0 else None
        self.observe_windows(now)
        sig = self.sort_signature(now)
        if sig == self.sort_sig:
            self.sort_changed_at, self.sort_backoff = None, 0.0
            self.sort_due = slot_end
            return "unchanged"
        if now < self.sort_retry_at:
            self.sort_due = self.sort_retry_at
            return "backoff"
        # at least 1 s: 0 would be a pass on every debounced write
        min_s = self.knob_s("tab_sort_min_interval_s", 2, 1.0, 3600.0)
        sortable = [w.window_id for w in self.app.terminal_windows if len(w.tabs) >= 2]
        opens = [max(self.quiet_until.get(wid, 0), self.sorted_at.get(wid, 0) + min_s)
                 for wid in sortable]
        if not opens:
            # no window to gate on: every write would otherwise be a snapshot and a pass
            opens = [self.sort_last_pass + min_s]
        if now < min(opens):
            self.sort_due = min(opens)
            if sortable and all(now < self.quiet_until.get(wid, 0) for wid in sortable):
                return "quiet"
            return "too soon"
        self.sort_last_pass = now
        lag = now - self.sort_changed_at if self.sort_changed_at is not None else None
        t0 = time.monotonic()
        _, complete = await self.sort_pass(await self.snapshot(), now=now)
        took = time.monotonic() - t0
        if complete:
            top, rows, groups, wins, slot = sig
            self.sort_sig = (top, rows, groups, tuple(
                (wid, tuple(self.sort_set.get(wid) or self._shown_ids(wid, list(ids))), cur)
                for wid, ids, cur in wins), slot)
            self.sort_backoff, self.sort_retry_at, self.sort_changed_at = 0.0, 0.0, None
            self.sort_due = slot_end
        elif self.sort_failed:
            self.sort_backoff = min(max(self.sort_backoff * 2, SORT_BACKOFF_S), SORT_BACKOFF_MAX_S)
            self.sort_retry_at = self.sort_due = now + self.sort_backoff
        else:
            self.sort_due = self.sort_defer if self.sort_defer is not None else now + SORT_BACKOFF_S
        moved = self.sort_moved
        log.log(logging.INFO if moved or trigger == "safety" else logging.DEBUG,
                "tab sort pass: trigger=%s lag=%s took=%.2fs moved %d tab(s)%s%s",
                trigger, "-" if lag is None else "%.1fs" % lag, took, len(moved),
                "".join(" %s" % t for t in moved), "" if complete else " (incomplete)")
        return "sorted" if complete else "incomplete"

    async def sort_loop(self):
        """The activity-driven tab sort. It waits for a ledger write, a tab switch, the
        deadline its last poll asked for, or else wake_safety_s; a pass the safety timeout
        found is logged with trigger=safety (the event path missed it). A sort bug is logged
        and never ends the daemon; only a lost iTerm2 connection does."""
        why = "start"
        while True:
            try:
                await self.sort_poll(trigger=why)
            except ConnectionLost:
                raise
            except Exception:
                log.exception("tab sort failed")
                await self.sleep(REQUEST_POLL_S)  # a bug is not retried on every write
                why = "deadline"
                continue
            why = await self.wait_wake(self.sort_wake, self.sort_due)

    async def wait_wake(self, wake, due):
        """Wait for `wake` until the deadline `due` (wall clock, None = none) or the safety
        timeout. -> the trigger: the wake's own, else "deadline" or "safety"."""
        now, safety = self.clock(), self.safety_s()
        if self.watch is not None and self.watch.fd is None:
            # no ledger watch (not armed yet, or failed): poll as often as before it existed
            self.say_once("unarmed", "ledger watch is not armed; the loops poll every %ss",
                          REQUEST_POLL_S)
            safety = min(safety, REQUEST_POLL_S)
        wait = safety if due is None else min(max(due - now, 0.01), safety)
        why = await wake.wait(wait)
        if why is None:
            # A Mac that sleeps mid-wait wakes with the wall clock past a deadline that was minutes
            # away when the wait began (the 600 s recency slot): that pass is "resume", neither the
            # deadline's own nor one the event path missed (dotclaude#360: 11 of 13 safety lines).
            if due is not None and due - now <= safety:
                why = "deadline"
            elif due is not None and self.clock() >= due:
                why = "resume"
            else:
                why = "safety"
            if self.watch is not None:
                try:
                    self.watch.ensure()
                except Exception as exc:
                    self.say_once("ensure", "ledger watch re-arm failed: %s", exc)
        return why

    def heartbeat(self):
        now = time.time()
        with ledger.tx(self.conn):
            ledger.set_meta(self.conn, "heartbeat", now)
            ledger.set_meta(self.conn, "dry_run", int(self.dry_run))
        p = os.path.join(config.db_dir(self.cfg), "cc-sessions.heartbeat")
        with open(p, "a"):
            os.utime(p, None)

    async def policy(self, focus, rows=None, explicit=False, exclude=(), cfg=None):
        now = time.time()
        rows = live_rows(self.conn) if rows is None else rows
        rows = [r for r in rows if r["session_id"] not in exclude]
        ev = ledger.evictions_today(self.conn, now)
        before = {r["session_id"]: r.get("transcript") for r in rows}
        before_titles = {r["session_id"]: r.get("title") for r in rows}
        out = await self.off(compute_policy, cfg or self.cfg, focus, rows, ev, explicit, now)
        heal_transcripts(self.conn, rows, before)
        heal_titles(self.conn, rows, before_titles)
        return out

    async def resume_title(self, row, link=False):
        """The tab name for a resumed session: resolve_title off the loop, then the healed
        transcript path and title written back here. A linked child's name carries its parent
        tag once (`link`: the row's link when the caller has read it, else read here)."""
        sid = row["session_id"]
        if link is False:
            link = link_of(self.conn, sid)
        before, before_title = {sid: row.get("transcript")}, {sid: row.get("title")}
        try:
            title = await self.off(resolve_title, row, self.cfg)
        except Exception:
            log.exception("title of %s unreadable", sid[:8])
            return family.tagged(row.get("title") or sid[:8], link)
        heal_transcripts(self.conn, [row], before)
        heal_titles(self.conn, [row], before_title)
        return family.tagged(title, link)

    async def pick(self, free, rows=None, explicit=False, exclude=(), policy_cfg=None, reason=None):
        """-> (outcome, session_id picked). Outcome None = nothing evicted (no candidate, or
        dry run); the session id is per call, so concurrent picks never mix them up.
        policy_cfg: the config the guards (and the post-CAS re-check) run with; the idle
        pass swaps idle_min. reason: str, or callable(row) -> str, for the eviction log."""
        async with self.evict_lock:
            return await self._pick_and_evict(free, rows, explicit, exclude, policy_cfg, reason)

    async def pick_and_evict(self, free, rows=None, explicit=False, exclude=(), policy_cfg=None,
                             reason=None):
        """pick() without the session id -> outcome."""
        out, _ = await self.pick(free, rows, explicit, exclude, policy_cfg, reason)
        return out

    async def _pick_and_evict(self, free, rows, explicit, exclude, policy_cfg=None, reason=None):
        focus = await self.snapshot()
        self.stamp_visibility(focus)
        cands, kept, rss, titles = await self.policy(focus, rows, explicit, exclude, cfg=policy_cfg)
        if explicit:
            for r, w in kept:
                self.kept_why[r["session_id"]] = w
        if not cands:
            said = ("none", tuple(sorted((r["session_id"][:8], w) for r, w in kept)))
            # the idle pass finds nothing on most ticks: only the pressure pass logs keeps
            if policy_cfg is None and said != self.last_said:
                log.info("free %s: no eviction candidate (%s)", _pct(free),
                         "; ".join("%s %s" % (r["session_id"][:8], w) for r, w in kept[:12]))
                self.last_said = said
            return None, None
        row = cands[0]
        row["iterm_guid_now"] = focus["tty_guid"].get(row["tty"])
        title = titles.get(row["session_id"]) or row["session_id"][:8]
        if self.dry_run:
            said = ("would", row["session_id"])
            if said != self.last_said:
                log.info("DRY RUN would evict %s %s (free %s, %.0f MB)", row["session_id"][:8],
                         title[:40], _pct(free), rss.get(row["session_id"], 0))
                self.last_said = said
            return None, row["session_id"]

        async def recheck(r):
            # runs AFTER the compare-and-set: the row is ours, re-verify everything
            fresh = ledger.get(self.conn, r["session_id"])
            if not fresh or fresh.get("state") != EVICTING:
                return "row is %s" % (fresh or {}).get("state")
            if fresh.get("last_event_at") != r.get("last_event_at"):
                return "hook activity after the guards ran"
            focus2 = await self.snapshot()
            if focus2["tty_guid"].get(fresh.get("tty")) != r["iterm_guid_now"]:
                return "tab changed"
            check = dict(fresh, state=r["state"], state_since=r.get("state_since"))
            _, k2, _, _ = await self.policy(focus2, rows=[check], explicit=explicit, cfg=policy_cfg)
            if k2:
                return k2[0][1]
            # the snapshot's ttys are cached: ask this one tab now, right before the signal. A
            # stall or error here keeps the session (the tick decides about the connection).
            guid = r["iterm_guid_now"]
            try:
                raw = await asyncio.wait_for(self.evictor.tabs.tty(guid), ITERM_CALL_TIMEOUT_S)
            except Exception as exc:  # a timeout, an RPC error or ConnectionLost
                log.warning("evict %s: tab tty unreadable at the re-check: %s", r["session_id"][:8],
                            str(exc) or type(exc).__name__)
                return "tab tty unreadable"
            now_tty = procs.norm_tty(raw)
            if now_tty != fresh.get("tty"):
                return "tab tty is now %s" % now_tty
            if await self.evictor.tabs.is_visible(guid):
                return "tab became visible"
            return None

        with ledger.tx(self.conn):
            if row["iterm_guid_now"]:
                # no time stamped here: holds.cached_guids relies on the evicted_at that follows
                self.conn.execute("UPDATE sessions SET iterm_guid=? WHERE session_id=?",
                                  (row["iterm_guid_now"], row["session_id"]))
        why = reason(row) if callable(reason) else reason
        self.mark_pass()
        out = await self.evictor.evict(row, free, rss.get(row["session_id"], 0), recheck=recheck,
                                       title=title, reason=why)
        return out, row["session_id"]

    async def evict_pass(self, free, rows=None, explicit=False, limit=50, reason=None):
        """Repeated picks that never re-pick a session that aborted in this pass."""
        aborted, outcomes = set(), []

        async def one(f):
            kw = {"reason": reason} if reason is not None else {}
            out, sid = await self.pick(f, rows=rows, explicit=explicit, exclude=aborted, **kw)
            if out is not None and out not in ("term", "killed") and sid:
                aborted.add(sid)
            if out is not None:
                outcomes.append(out)
                self.alive()
            return out
        return one, outcomes

    def alive(self):
        """liveness after each eviction attempt: a long pass delays the heartbeat (written
        once per completed tick), and doctor must not read that as a hung daemon."""
        record_meta(self.conn, liveness=time.time())

    def mark_pass(self):
        """meta pass_started_at (with liveness, same instant) on the first eviction attempt
        inside busy(), so ticks that evict nothing write no meta."""
        if self.busy_depth > 0 and not self.pass_marked:
            now = time.time()
            record_meta(self.conn, pass_started_at=now, liveness=now)
            self.pass_marked = True

    @contextlib.contextmanager
    def busy(self):
        """An eviction pass is running (the outermost entry starts it). pass_started_at is
        written lazily by mark_pass and cleared when the last pass ends, only if it was
        written; record_start clears a value a dead process left. doctor reads a stale
        heartbeat as busy, not hung, only while liveness is fresh and no older than it."""
        if self.busy_depth == 0:
            self.pass_marked = False
        self.busy_depth += 1
        try:
            yield
        finally:
            self.busy_depth -= 1
            if self.busy_depth == 0 and self.pass_marked:
                record_meta(self.conn, pass_started_at="")
                self.pass_marked = False

    async def tick(self):
        if self.connection is not None and not connection_alive(self.connection):
            raise ConnectionLost("iTerm2 websocket closed")
        now = time.time()
        if now - self.last_prune > PRUNE_EVERY_S:
            ledger.prune(self.conn, now)
            self.last_prune = now
        stuck = ledger.all_rows(self.conn, "state IN (?,?)", (EVICTING, RESUMING))
        if stuck:
            probes = await self.off(probe_rows, stuck)
            for sid, old, new in reconcile(self.conn, probes, now,
                                           min_age_s=float(self.cfg["term_grace_s"]) + 60):
                log.info("reconcile: %s %s -> %s", sid[:8], old, new)
            expired = expire_resuming(self.conn, self.cfg, now, probes)
            if expired:
                log.info("%s", expired_summary(expired))
        if not self.dry_run:
            try:
                self.evictor.sweep_hooks(now)
            except Exception:
                log.exception("on_evict sweep failed; retried next tick")
        await self.reconcile_ghosts(now)
        await self.reconcile_reopened(now)
        focus = await self.snapshot()
        await self.write_tab_snapshot(focus, now)
        self.stamp_visibility(focus, now)
        if now - self.last_reap > REAP_EVERY_S:
            from ccsessions import cli
            removed, _ = await self.off(functools.partial(cli.reap, self.cfg, dry_run=self.dry_run,
                                                          cmd_table={}, cwds={}))
            if removed:
                log.info("reaped %d dead sockets", len(removed))
            self.last_reap = now
        free = await self.off(procs.free_pct)
        with self.busy():
            if free is None:
                log.warning("memory_pressure unreadable; not evicting")
            else:
                swap = await self.off(procs.swap_pct)
                async with self.pass_lock:
                    one, _ = await self.evict_pass(free, reason=lambda r: self.pressure.trigger)
                    await self.pressure.relieve(free, one, swap=swap)
            await self.idle_pass(free)
        self.heartbeat()  # only after a tick that completed

    async def reconcile_ghosts(self, now=None):
        """Every ghost_reconcile_s: a non-interactive row still idle, busy or waiting with no
        hook event for ghost_min_age_s whose exact process is GONE is ended (a headless run
        that died without SessionEnd). UNKNOWN, a row without an identity, and every
        interactive row (restore owns those) are left alone. Best effort. -> ended sids."""
        now = time.time() if now is None else now
        every = float(self.cfg.get("ghost_reconcile_s") or 0)
        if every <= 0 or now - self.last_ghosts < every:
            return []
        self.last_ghosts = now
        ended = []
        try:
            rows = ledger.ghost_candidates(self.conn, now - float(self.cfg.get("ghost_min_age_s") or 0))
            if not rows:
                return ended
            probes = await self.off(probe_rows, rows)
            for r in rows:
                if _as_state(probes.get(r["session_id"], procs.UNKNOWN)) != procs.GONE:
                    continue
                if self.dry_run:
                    log.info("DRY RUN would end %s: process gone, %s", r["session_id"][:8], r["state"])
                    continue
                if ledger.end_ghost(self.conn, r, now):
                    ended.append(r["session_id"])
                    log.info("reconcile %s: process gone, %s -> ended", r["session_id"][:8], r["state"])
        except Exception:
            log.exception("ghost reconcile failed; retried in %ss", every)
        return ended

    async def reconcile_reopened(self, now=None):
        """Every reopen_reconcile_s: a row left ended (ended_at set) that a resume claimed after
        it ended, whose SessionStart never reached the ledger (seen 2026-12-16 during a daemon
        restart), is reopened when its exact process is ALIVE and runs `--resume <sid>`: ended
        becomes idle, a state a later hook set is kept (ledger.reopen_resumed).
        Otherwise it stays ended, invisible to the tab sort, hibernation and restore, while
        the session runs. GONE, UNKNOWN and a command without the sid are left alone. Best
        effort. -> reopened sids."""
        now = time.time() if now is None else now
        every = self.knob_s("reopen_reconcile_s", 60, 0.0, 86400.0)
        if every <= 0 or now - self.last_reopen < every:
            return []
        self.last_reopen = now
        reopened = []
        try:
            rows = ledger.reopen_candidates(self.conn, now, self.knob_s("reopen_min_age_s", 30, 0.0, 3600.0),
                                            self.knob_s("reopen_max_age_s", 86400, 0.0, 30 * 86400.0))
            if not rows:
                return reopened
            probes = await self.off(probe_rows, rows)
            for r in rows:
                sid = r["session_id"]
                if _as_state(probes.get(sid, procs.UNKNOWN)) != procs.ALIVE:
                    continue
                info = await self.off(resumed_proc, r["pid"], sid)
                if info is None:
                    continue
                if self.dry_run:
                    log.info("DRY RUN would reopen %s: resumed process %s alive", sid[:8], r["pid"])
                    continue
                if ledger.reopen_resumed(self.conn, r, info["tty"], info["interactive"], now):
                    reopened.append(sid)
                    log.info("reconcile %s: resumed process %s alive, ended -> %s", sid[:8], r["pid"],
                             IDLE if r["state"] == ENDED else r["state"])
        except Exception:
            log.exception("reopen reconcile failed; retried in %ss", every)
        return reopened

    async def idle_pass(self, free):
        """Hibernate sessions in state idle for idle_hibernate_min, whatever the memory: the
        same guards (idle_hibernate_min standing in for idle_min, for idle time, focus and
        file activity) and the same Evictor as the pressure pass. At most
        idle_hibernate_per_tick evictions; not subject to the pressure backoff (that is
        about memory relief); serialized with the pressure pass. -> [outcome]."""
        mins = float(self.cfg.get("idle_hibernate_min") or 0)
        if mins <= 0:
            return []
        cap = int(self.cfg.get("idle_hibernate_per_tick") or 0)
        if cap <= 0:
            if not self.idle_disabled_said:
                log.info("idle pass disabled (per_tick %s)", self.cfg.get("idle_hibernate_per_tick"))
                self.idle_disabled_said = True
            return []
        pcfg = config.Config(self.cfg)
        pcfg["idle_min"] = mins
        aborted, outcomes, done, misses = set(), [], 0, 0

        def why(r):
            return "idle %dm" % _mins(time.time() - (r.get("state_since") or time.time()))
        async with self.pass_lock:
            while done < cap:
                if self.connection is not None and not connection_alive(self.connection):
                    raise ConnectionLost("iTerm2 websocket closed")
                rows = [r for r in live_rows(self.conn) if r.get("state") == IDLE]
                out, sid = await self.pick(free, rows=rows, exclude=aborted, policy_cfg=pcfg,
                                           reason=why)
                if out is None:
                    break
                outcomes.append(out)
                self.alive()
                if out in ("term", "killed"):
                    done += 1
                    continue
                if sid:
                    aborted.add(sid)
                misses += 1
                if misses >= MAX_ABORTS_PER_PASS:
                    break
        return outcomes

    async def tick_loop(self):
        failures = 0
        while True:
            try:
                await self.tick()
                failures = 0
            except ConnectionLost:
                raise
            except Exception:
                failures += 1
                log.exception("tick failed (%d in a row)", failures)
                if failures >= self.MAX_TICK_FAILURES:
                    raise ConnectionLost("%d consecutive tick failures" % failures)
            await asyncio.sleep(float(self.cfg["tick_s"]))

    async def handle_requests(self, hold=None):
        """-> (requests done, requests left queued for a retry). hold (request_loop's): request
        id -> not before; a REQUEST_RETRY is held REQUEST_POLL_S, so a wake from any ledger
        write runs new requests at once and never retries one early."""
        rows = self.conn.execute("SELECT * FROM requests WHERE done_at IS NULL ORDER BY id").fetchall()
        done = retry = 0
        if hold is not None:
            pending = {r["id"] for r in rows}
            for rid in [k for k in hold if k not in pending]:
                del hold[rid]
        for req in rows:
            req = dict(req)
            if hold is not None:
                now = self.clock()
                # a hold further out than one retry means the clock stepped back: expired
                if now < hold.get(req["id"], 0) <= now + REQUEST_POLL_S:
                    retry += 1
                    continue
            # the rows were read before earlier requests awaited: one may have been cancelled
            # since (`children close` gives up after its wait)
            if self.conn.execute("SELECT done_at FROM requests WHERE id=?", (req["id"],)).fetchone()[0] is not None:
                if hold is not None:
                    hold.pop(req["id"], None)
                continue
            try:
                result = await self.do_request(req)
            except ConnectionLost:
                raise
            except Exception as exc:
                log.exception("request %s failed", req["id"])
                result = "error: %s" % exc
            if result is REQUEST_RETRY:
                retry += 1
                if hold is not None:
                    hold[req["id"]] = self.clock() + REQUEST_POLL_S
                continue
            with ledger.tx(self.conn):
                self.conn.execute("UPDATE requests SET done_at=?, result=? WHERE id=? AND done_at IS NULL",
                                  (time.time(), result, req["id"]))
            if hold is not None:
                hold.pop(req["id"], None)
            done += 1
        return done, retry

    async def do_request(self, req):
        kind, sid = req["kind"], req.get("session_id")
        if kind == "tab-sort":
            # queued while no daemon ran: a surprise reorder at daemon start helps nobody
            if (req.get("ts") or 0) < self.started_at:
                return "expired"
            return await self.sort_tabs(await self.snapshot(fresh=True), force=True)
        if kind == "wake-background":
            # another session's SendMessage waited at most a minute for this: a wake that runs
            # later (the daemon was down) is a surprise process nobody is waiting on
            ts = req.get("ts") or 0
            if ts < self.started_at or time.time() - ts > WAKE_BACKGROUND_TTL_S:
                return "expired"
        if kind == "title":  # first: a restore queues one per typed tab, none needs free memory
            row = ledger.get(self.conn, sid)
            return await self.title_tab(row, req.get("ts")) if row else "unknown session"
        free = await self.off(procs.free_pct)
        if kind in ("close", "restart"):
            # `children close` and `restart` wait CLOSE_REQUEST_TTL_S at most and cancel after
            # that: one that runs later (the CLI was killed, the daemon was down) ends a session
            # nobody is waiting on
            ts = req.get("ts") or 0
            if ts < self.started_at or time.time() - ts > CLOSE_REQUEST_TTL_S:
                return "expired"
        if kind == "restart":
            return await self.restart(sid, free)
        if kind in ("hibernate", "close"):
            row = ledger.get(self.conn, sid)
            if not row:
                return "unknown session"
            self.kept_why.pop(sid, None)
            closing = kind == "close" and link_of(self.conn, sid) is not None
            out = await self.pick_and_evict(free, rows=[row], explicit="close" if closing else True,
                                            reason="close" if closing else None)
            why = self.kept_why.pop(sid, None)
            return out or ("kept: %s" % why if why else "kept (see log)")
        if kind == "hibernate-all-idle":
            one, outcomes = await self.evict_pass(free)
            with self.busy():
                for _ in range(50):
                    if await one(free) is None:
                        break
            return "evicted %d" % len([d for d in outcomes if d in ("term", "killed")])
        if kind in ("wake", "wake-background"):
            row = ledger.get(self.conn, sid)
            return await self.wake(row, select=kind == "wake") if row else "unknown session"
        if kind == "wake-all":
            limit = int(self.cfg.get("wake_all_limit", 10))
            rows = ledger.all_rows(self.conn, "state=? AND COALESCE(interactive, 1)<>0 ORDER BY "
                                   "evicted_at DESC LIMIT ?", (HIBERNATED, limit))
            res = [await self.wake(r) for r in rows]
            return "woke %d (limit %d)" % (res.count("resumed"), limit)
        return "unknown request kind"

    async def restart(self, sid, free):
        """A fresh claude process for an idle session: hibernate it under the close guards (no
        link needed), then wake it in the background. A hibernated one is only woken."""
        row = ledger.get(self.conn, sid)
        if not row:
            return "unknown session"
        if row.get("state") == HIBERNATED:
            res = await self.wake(row, select=False)
            return "woke" if res == "resumed" else res
        self.kept_why.pop(sid, None)
        out = await self.pick_and_evict(free, rows=[row], explicit="restart", reason="restart")
        why = self.kept_why.pop(sid, None)
        if out not in ("term", "killed"):
            return out or ("kept: %s" % why if why else "kept (see log)")
        row = ledger.get(self.conn, sid)
        res = await self.wake(row, select=False) if row else "unknown session"
        return "restarted" if res == "resumed" else "hibernated; wake: %s" % res

    async def title_tab(self, row, requested_at=None):
        """Name a restored typed tab "[zz] <title>" while its row is hibernated and the tab
        is at a shell. On a fresh tab async_set_name only changes session.autoName and the
        tab still shows -zsh, so the visible title goes through OSC 0 (probed 2026-11-02);
        inject writes to the display, never to the typed command."""
        if row.get("state") != HIBERNATED:
            return "state=%s" % row.get("state")
        guid = row.get("iterm_guid")
        if not guid:
            return "no tab GUID"
        job = await self.tabs.job_name(guid)
        if job is None:
            return "tab is gone"
        job = await settled_job(job, procs.norm_tty(await self.tabs.tty(guid)), self.off,
                                self.prompt_recheck)
        if not is_shell_job(job):
            if requested_at and time.time() - requested_at < TITLE_RETRY_S:
                return REQUEST_RETRY
            return "tab is running %s" % job
        link = link_of(self.conn, row["session_id"])
        name = zz_title(await self.resume_title(row, link), link)
        if self.dry_run:
            log.info("DRY RUN would title %s %r", row["session_id"][:8], name)
            return "dry-run"
        await self.tabs.inject(guid, osc_title(name).encode("utf-8"))
        await self.tabs.set_name(guid, name)
        return "titled"

    async def wake(self, row, select=True):
        if row.get("state") != HIBERNATED:
            return "state=%s" % row.get("state")
        if row.get("interactive") == 0:
            return "non-interactive"
        if await self.identity(row) != procs.GONE:
            return "already running (or identity unknown)"
        cmd = resumecmd.command(self.cfg, row["session_id"], row.get("cwd"))
        if self.dry_run:
            log.info("DRY RUN would wake %s", row["session_id"][:8])
            return "dry-run"
        guid = row.get("iterm_guid")
        job = await self.tabs.job_name(guid) if guid else None
        if job is not None:
            job = await settled_job(job, procs.norm_tty(await self.tabs.tty(guid)), self.off,
                                    self.prompt_recheck)
        if not ledger.begin_resume(self.conn, row["session_id"]):
            return "already resuming"
        if job is None:
            await self.tabs.new_tab(cmd + "\r", select=select)
            return "resumed"
        if not is_shell_job(job):
            ledger.mark_hibernated(self.conn, row["session_id"], only_from=(RESUMING,))
            return "tab is running %s" % job
        await self.tabs.send_text(guid, "\x15" + cmd + "\r")
        await self.tabs.set_name(guid, await self.resume_title(row))
        return "resumed"

    async def request_loop(self):
        """Requests run when a ledger write wakes the loop (the CLI's insert is one), else
        every wake_safety_s, logged with trigger=safety when that found one. A request left
        queued for a retry (REQUEST_RETRY) waits REQUEST_POLL_S whatever wakes the loop; a
        failed poll sleeps REQUEST_POLL_S, ignoring wakes."""
        failures, why = 0, "start"
        while True:
            try:
                done, _ = await self.handle_requests(self.request_hold)
                failures = 0
                if done and why == "safety":
                    log.info("requests: trigger=safety handled %d", done)
            except ConnectionLost:
                raise
            except Exception:
                failures += 1
                log.exception("request poll failed (%d in a row)", failures)
                if failures >= self.MAX_TICK_FAILURES:
                    raise ConnectionLost("%d consecutive request-poll failures" % failures)
                await self.sleep(REQUEST_POLL_S)
                why = "deadline"
                continue
            due = min(self.request_hold.values()) if self.request_hold else None
            why = await self.wait_wake(self.request_wake, due)

    async def on_focus_change(self, session):
        focus = await self.snapshot()
        self.stamp_visibility(focus)
        await self.on_focus(session)

    async def on_focus(self, session):
        if session is None:
            return
        guid = session.session_id
        tty = procs.norm_tty(await iterm_call(session.async_get_variable("tty"), "tty"))
        if not tty:
            return
        now = time.time()
        rows = [r for r in ledger.all_rows(self.conn, "ended_at IS NULL AND (tty=? OR iterm_guid=?) "
                                           "ORDER BY last_event_at DESC", (tty, guid))
                if r.get("interactive") != 0]
        live = []
        for r in rows:
            if r["state"] in LIVE_STATES and r.get("tty") == tty and await self.identity(r) == procs.ALIVE:
                live.append(r)
        if live:
            ledger.set_focus(self.conn, live[0]["session_id"], guid, now)
            return
        hib = [r for r in rows if r["state"] == HIBERNATED and r.get("iterm_guid") == guid]
        if not hib:
            return
        hib.sort(key=lambda r: r.get("evicted_at") or 0, reverse=True)
        row = hib[0]
        job = (await iterm_call(session.async_get_variable("jobName"), "jobName")) or ""
        job = await settled_job(job, tty, self.off, self.prompt_recheck)
        if is_shell_job(job) and not self.dry_run:
            await self.reset_modes(tty, row)
        gone = await self.identity(row) == procs.GONE
        why = resume_decision(row, guid, tty, now, self.last_fire, job, lambda r: not gone)
        if why:
            if why != "debounce":
                log.info("focus %s: not resuming %s: %s", tty, row["session_id"][:8], why)
            self.last_fire[guid] = now
            return
        # focus_loop drains its queue serially, a full snapshot per event: a queued event for
        # a tab flipped past (or one of restore's burst) arrives long after the selection
        # moved on. Not debounced: a click back on this tab must still resume it. No window
        # list at all means there is nothing to compare against.
        if getattr(self.app, "terminal_windows", None) and not await self.tabs.is_visible(guid):
            log.info("focus %s: not resuming %s: no longer selected", tty, row["session_id"][:8])
            return
        self.last_fire[guid] = now
        if self.dry_run:
            log.info("DRY RUN would resume %s on focus", row["session_id"][:8])
            return
        if not ledger.begin_resume(self.conn, row["session_id"], now):
            log.info("focus %s: %s is already resuming", tty, row["session_id"][:8])
            return
        # the owner just looked at this session: the live branch above stamps it, the wake
        # must too, or the idle pass sees a focus days old once the resume lands
        ledger.set_focus(self.conn, row["session_id"], guid, now)
        await iterm_call(session.async_send_text(
            "\x15" + resumecmd.command(self.cfg, row["session_id"], row.get("cwd")) + "\r"), "send_text")
        if tabsort.flag(self.cfg, "tab_sort_wake_counts", True):
            # waking is a deliberate act: the tab counts as used at the click, no dwell. A
            # burst of wakes lands those tabs first, newest click first, once the quiet ends.
            # After the resume is typed and best effort: a busy ledger never costs the wake
            try:
                ledger.add_focus(self.conn, [row["session_id"]], now, "wake")
            except sqlite3.Error as exc:
                log.warning("focus %s: could not record the wake of %s: %s", tty, row["session_id"][:8], exc)
        await iterm_call(session.async_set_name(await self.resume_title(row)), "set_name")
        log.info("resumed %s on focus (%s)", row["session_id"][:8], tty)

    async def reset_modes(self, tty, row):
        """A hibernated tab at a shell: turn off the mouse/focus reporting a killed Claude
        may have left on (the eviction banner can lose that race). Straight to the tty, no
        iTerm2 call; best effort."""
        try:
            payload = (procs.TTY_ABORT + FOCUS_RESET).encode("utf-8")
            n = await self.off(procs.write_tty, tty, payload, FOCUS_WRITE_TIMEOUT_S)
            log.log(logging.DEBUG if n == len(payload) else logging.INFO,
                    "focus %s: terminal mode reset for %s (%s of %d bytes)",
                    tty, row["session_id"][:8], n, len(payload))
        except Exception as exc:
            log.warning("focus %s: terminal mode reset failed for %s: %s", tty, row["session_id"][:8], exc)

    async def focus_loop(self):
        import iterm2
        app = self.app
        async with iterm2.FocusMonitor(self.connection) as mon:
            while True:
                update = await mon.async_get_next_update()
                try:
                    s, tab_id = None, None
                    if update.selected_tab_changed:
                        tab_id = update.selected_tab_changed.tab_id
                        self.stamp_focus(tab_id)
                        tab = app.get_tab_by_id(tab_id)
                        s = tab.current_session if tab else None
                    elif update.active_session_changed:
                        s = app.get_session_by_id(update.active_session_changed.session_id)
                    elif update.window_changed and update.window_changed.event == \
                            iterm2.FocusUpdateWindowChanged.Reason.TERMINAL_WINDOW_BECAME_KEY:
                        w = app.get_window_by_id(update.window_changed.window_id)
                        s = w.current_tab.current_session if w and w.current_tab else None
                    visited = self.track_visit(tab_id, s)
                    try:
                        await self.on_focus_change(s)
                    finally:
                        if visited is not None:
                            self.visit_settled(visited)
                except ConnectionLost:
                    raise
                except Exception:
                    log.exception("focus handler failed")

    async def run_loops(self, loops=None):
        """Run the focus, tick, request and sort loops; the first one to fail cancels the others and
        its exception propagates, so main() exits for a clean restart instead of hanging."""
        if loops is None:
            # SQLite puts -wal beside the real file, not beside a symlink to it
            self.watch = LedgerWatch(os.path.realpath(self.cfg.path("db")) + "-wal",
                                     self.on_ledger_write)
            self.watch.start(asyncio.get_running_loop())
        coros = loops or (self.focus_loop(), self.tick_loop(), self.request_loop(), self.sort_loop())
        tasks = [asyncio.ensure_future(c) for c in coros]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            # bounded: FocusMonitor's unsubscribe can wait forever on a dead dispatcher
            await asyncio.wait(tasks, timeout=CANCEL_WAIT_S)
            if self.watch is not None:
                self.watch.stop()
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                raise t.exception()
        stuck = [t for t in tasks if not t.done()]
        if stuck:
            log.warning("%d loop(s) did not finish cancelling within %ss; exiting anyway",
                        len(stuck), CANCEL_WAIT_S)
        raise ConnectionLost("daemon loops ended")


# ------------------------------------------------------------------ entry points

def setup_logging(cfg, stderr=False):
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    if stderr:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(fmt)
        log.addHandler(h)
        return
    path = cfg.path("log")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    h = logging.handlers.RotatingFileHandler(path, maxBytes=1000000, backupCount=3)
    h.setFormatter(fmt)
    log.addHandler(h)


def trim_stdio(cap=OUT_LOG_CAP, fds=(1, 2)):
    """launchd points stdout/stderr at one never-rotated file, and the iterm2 package prints
    tracebacks there. Truncate it at startup when it is over `cap`. Works on the inherited
    descriptors (no path needed); pipes and ttys are left alone. -> bytes dropped."""
    seen, dropped = set(), 0
    for fd in fds:
        try:
            st = os.fstat(fd)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) in seen:
            continue
        seen.add((st.st_dev, st.st_ino))
        if st.st_size <= cap:
            continue
        try:
            os.ftruncate(fd, 0)
            os.write(fd, ("%s cc-sessions: truncated %d bytes of daemon output at startup\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), st.st_size)).encode())
            dropped += st.st_size
        except OSError:
            pass
    return dropped


def record_meta(conn, **values):
    """Best effort: a ledger write must never stop the daemon from starting or exiting."""
    try:
        with ledger.tx(conn):
            for k, v in values.items():
                ledger.set_meta(conn, k, v)
    except Exception:
        log.exception("could not record %s in the ledger", ", ".join(sorted(values)))


def sleep_alive(conn, total, chunk):
    """Sleep `total` seconds in `chunk`-second pieces, writing liveness before each, so a
    long pre-connect wait never reads as an unresponsive daemon."""
    left = total
    while left > 0:
        step = min(chunk, left)
        record_meta(conn, liveness=time.time())
        time.sleep(step)
        left -= step


def record_start(conn, now=None):
    """starts += 1, pid, recent_starts (last RECENT_STARTS start times, for doctor's
    restart-loop warning), liveness. Clears blind_since / skipped_sessions / pass_started_at:
    a value left by an earlier process must not drive doctor's blind-snapshot warning or
    read as a pass in progress."""
    now = time.time() if now is None else now
    try:
        n = int(ledger.get_meta(conn, "starts") or 0)
    except (ValueError, TypeError):
        n = 0
    try:
        recent = [float(t) for t in json.loads(ledger.get_meta(conn, "recent_starts") or "[]")]
    except (ValueError, TypeError):
        recent = []
    recent = (recent + [now])[-RECENT_STARTS:]
    record_meta(conn, starts=n + 1, pid=os.getpid(), recent_starts=json.dumps(recent), liveness=now,
                blind_since="", skipped_sessions=0, pass_started_at="")


async def run_connected(connection, cfg, conn, dry_run, get_app, failure=None):
    """The coroutine handed to iterm2.run_until_complete. A dead connection from an earlier
    run in this process can leave the library's App singleton (and its notification
    handlers) behind; never run on top of it. The library turns any exception into a
    printed traceback + sys.exit(1), so the reason is kept in `failure["error"]`.
    Getting the App is bounded: iTerm2 can accept the websocket and never answer.
    A good connect records `connected_at` and clears `last_error`: whatever the error was,
    it is resolved now, and any later failure records a fresh one on exit."""
    try:
        try:
            app = await asyncio.wait_for(get_app(connection), APP_CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise ConnectionLost("iTerm2 did not answer the App setup within %ss" % APP_CONNECT_TIMEOUT_S)
        if getattr(app, "connection", None) is not connection:
            raise ConnectionLost("stale App singleton")
        d = Daemon(cfg, conn, app, connection, dry_run)
        if failure is not None:
            failure["daemon"] = d
        log.info("connected to iTerm2")
        record_meta(conn, connected_at=time.time(), last_error="")
        await d.run_loops()
    except Exception as exc:
        if failure is not None:
            failure["error"] = "%s: %s" % (type(exc).__name__, exc)
        raise


def alone_check(cfg, instance, sleep=time.sleep):
    """After losing iTerm2: did it go down by itself, with the GUI session still up? If so its
    snapshot gets <snapshot>.ended_alone, and --auto leaves it for a click. The wait is for a
    logout or a chosen restart, where apps quit first and launchd then stops this agent: the
    default SIGTERM action kills the process during the sleep (nothing here or in the iterm2
    package installs a handler), so no marker. loginwindow and WindowServer restart in a crash,
    and this daemon can outlive iTerm2 by a while then, so a wait alone would not tell. Every
    "cannot tell" means no marker, which means restoring. -> what it found, for the log."""
    if not instance:
        return "no snapshot yet"
    path = tab_snapshots.snapshot_path(cfg, instance)
    snap = tab_snapshots.read_snapshot(path)
    recorded = (snap or {}).get("gui_session")
    if not recorded:
        return "snapshot has no gui_session"
    sleep(float(cfg.get("iterm_alone_check_s", 30)))
    # a connection can drop with iTerm2 still up; it answers only now, since a quitting
    # iTerm2 outlives its websocket
    if tab_snapshots.same_instance(snap, tab_snapshots.iterm_instance()):
        return "iTerm2 still running"
    now = tab_snapshots.gui_session()
    if now is None:
        return "GUI session unreadable"
    if now != recorded:
        return "GUI session changed"
    tab_snapshots.set_flag(path, tab_snapshots.ENDED_ALONE_SUFFIX)
    return "went down alone"


def after_connection_loss(cfg, conn, instance, reason):
    """Record why, run the alone check, record the real exit time. The first write comes before
    the wait because launchd's SIGTERM during it ends the process with nothing further."""
    record_meta(conn, last_error=reason[:500], last_exit_at=time.time(), liveness=time.time(),
                pass_started_at="")
    try:
        log.info("iTerm2 alone check: %s",
                 alone_check(cfg, instance, sleep=lambda s: sleep_alive(conn, s, ALONE_CHECK_CHUNK_S)))
    except Exception:
        log.exception("iTerm2 alone check failed")
    record_meta(conn, last_exit_at=time.time(), liveness=time.time())


def take_lock(cfg):
    d = config.db_dir(cfg)
    os.makedirs(d, exist_ok=True)
    fh = open(os.path.join(d, "cc-sessions.daemon.lock"), "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def once_table(cfg, conn, focus, dry_run, out=print):
    now = time.time()
    rows = ledger.all_rows(conn, "ended_at IS NULL AND state IN (?,?,?)", LIVE_STATES)
    cands, kept, rss, facts = policy_pass(conn, cfg, focus, rows=rows, now=now)
    free = procs.free_pct()
    out("free %s%% (evict below %s%%, stop at %s%%)   dry_run=%s   iTerm2 sessions seen: %d" % (
        free, cfg["low_free_pct"], cfg["high_free_pct"], "on" if dry_run else "off",
        len(focus["tty_guid"])))
    out("%-3s %-8s %-8s %-7s %6s  %s" % ("#", "SID", "TTY", "STATE", "RSS", "VERDICT"))
    for i, r in enumerate(cands, 1):
        out("%-3d %-8s %-8s %-7s %5.0fM  CANDIDATE" % (i, r["session_id"][:8], r.get("tty") or "-",
                                                      r["state"], rss.get(r["session_id"], 0)))
    for r, why in kept:
        out("%-3s %-8s %-8s %-7s %5.0fM  keep: %s" % ("-", r["session_id"][:8], r.get("tty") or "-",
                                                     r["state"], rss.get(r["session_id"], 0), why))
    if not rows:
        out("(no live sessions in the ledger at %s)" % cfg.path("db"))
    return cands, kept


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="cc-sessions daemon")
    ap.add_argument("--once", action="store_true", help="print the candidate table and exit")
    ap.add_argument("--dry-run", action="store_true", help="never signal, type or resume")
    a = ap.parse_args(argv)
    cfg = config.load()
    dry_run = bool(a.dry_run or cfg.get("dry_run"))
    setup_logging(cfg, stderr=a.once)
    if cfg.error:
        log.error("config error, dry_run forced: %s", cfg.error)
    try:
        import iterm2
    except ImportError:
        log.error("the iterm2 package is missing from %s (pip install iterm2)", sys.executable)
        if a.once:
            return 1
        time.sleep(60)  # launchd restarts us; do not spin
        return 1

    if a.once:
        if not iterm_running():
            print("iTerm2 is not running", file=sys.stderr)
            return 1
        if not os.environ.get("ITERM2_COOKIE"):
            request_cookie()
        conn = ledger.connect(cfg.path("db"))
        result = {}

        async def once(connection):
            app = await iterm2.async_get_app(connection)
            result["focus"] = await focus_snapshot(app)
        iterm2.run_until_complete(once, retry=False)
        once_table(cfg, conn, result["focus"], dry_run)
        return 0

    lock = take_lock(cfg)
    if lock is None:
        log.info("another daemon holds the lock; exiting")
        return 0
    dropped = trim_stdio()
    if dropped:
        log.warning("daemon output file was %d bytes; truncated", dropped)
    conn = ledger.connect(cfg.path("db"))
    record_start(conn)
    for sid, old, new in startup_ledger(conn, cfg):
        log.info("startup: %s %s -> %s", sid[:8], old, new)
    log.info("daemon start (dry_run=%s, pid %d)", dry_run, os.getpid())
    # Before the first connection attempt no iterm2 library state exists, so waiting here
    # for iTerm2 (or for its cookie) is safe. Once run_until_complete has been entered the
    # library keeps process-global state (the App singleton, notification handlers) that a
    # lost connection leaves dirty, so any end of the connection exits and launchd
    # (KeepAlive) starts a clean process.
    delays = backoff_delays()
    use_env_cookie = bool(os.environ.get("ITERM2_COOKIE"))
    while True:
        record_meta(conn, liveness=time.time())
        try:
            if not iterm_running():
                raise RuntimeError("iTerm2 is not running")
            if not use_env_cookie:
                os.environ.pop("ITERM2_COOKIE", None)
                os.environ.pop("ITERM2_KEY", None)
                request_cookie()
            break
        except Exception as exc:
            use_env_cookie = False
            if api_disabled(exc):
                # each cookie request pops iTerm2's enable-the-API alert: ask rarely
                log.warning("iTerm2's Python API is not enabled; retrying in %ds: %s",
                            API_DISABLED_RETRY_S, exc)
                record_meta(conn, last_error="iTerm2 Python API not enabled (Settings > General > "
                            "Magic > Enable Python API); retrying every %ds: %s" % (API_DISABLED_RETRY_S, exc))
                sleep_alive(conn, API_DISABLED_RETRY_S, API_DISABLED_CHUNK_S)
                continue
            log.warning("waiting for iTerm2: %s", exc)
            record_meta(conn, last_error="waiting for iTerm2: %s" % exc)
            time.sleep(next(delays))
    record_meta(conn, liveness=time.time())
    failure = {}
    try:
        iterm2.run_until_complete(
            functools.partial(run_connected, cfg=cfg, conn=conn, dry_run=dry_run,
                              get_app=iterm2.async_get_app, failure=failure), retry=False)
        reason = "iTerm2 connection ended"
    except (Exception, SystemExit) as exc:  # the iterm2 package sys.exit()s on errors
        if isinstance(exc, SystemExit):
            reason = "iTerm2 connection lost (library exit %s)" % exc.code
        else:
            reason = "iTerm2 connection lost: %s: %s" % (type(exc).__name__, exc)
        if failure.get("error"):
            reason += ": %s" % failure["error"]
    log.warning("%s; exiting so launchd starts a clean process", reason)
    after_connection_loss(cfg, conn, getattr(failure.get("daemon"), "instance", None), reason)
    return 1


if __name__ == "__main__":
    sys.exit(main())
