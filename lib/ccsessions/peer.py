"""The name to message a session by, waking it first when it is hibernated.

Claude Code's SendMessage reaches only running sessions, by the name in their per-process
registry file (~/.claude/sessions/<pid>.json). A hibernated session has no process, and an
unnamed one comes back under a new derived name (worktree-xx) after every resume, so a name
copied into a brief goes stale. `peer` takes a live name, a stale derived name, an 8-char
session id or a title, wakes the session in the background when it is hibernated, waits for
its registry entry and prints the live name.
"""
import glob
import json
import os
import re
import time

from . import ENDED, EVICTING, HIBERNATED, LIVE_STATES, RESUMING, family, ledger, procs

FOUND, UNKNOWN, UNREACHABLE, GONE_FOR_GOOD, AMBIGUOUS = 0, 2, 3, 4, 5
WAKE_KIND = "wake-background"
REF = re.compile(r"^(.*\S)\s+\[[0-9a-f]{4,12}\]$")
DERIVED = re.compile(r"^(.+)-[0-9a-f]{2}$")
SID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f-]{1,28})?$")


WAKE_KINDS = ("wake", WAKE_KIND)
WAKE_REUSE_S = 120.0
NAME_SETTLE_S = 3.0


def registry(sessions_dir, tree=None):
    """{session_id: entry} for every running claude that has a messaging name, None when the
    process table cannot be read. One ps call: an entry counts only while its pid is a process
    named claude (a reused pid is not)."""
    if tree is None:
        try:
            tree = procs.ps_tree()
        except Exception:
            return None
    if not tree:
        return None
    out = {}
    for p in glob.glob(os.path.join(sessions_dir, "*.json")):
        try:
            with open(p) as fh:
                d = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        sid, pid, name = d.get("sessionId"), d.get("pid"), d.get("name")
        if not sid or not name or not isinstance(pid, int):
            continue
        if not procs.is_claude_comm((tree.get(pid) or (None, ""))[1]):
            continue
        if sid not in out or (d.get("updatedAt") or 0) > (out[sid].get("updatedAt") or 0):
            out[sid] = d
    return out


def strip_ref(target):
    """"Stripe tax [fec9f9]" (a ListAgents row with its ref) -> "Stripe tax"."""
    t = (target or "").strip()
    m = REF.match(t)
    return m.group(1) if m else t


def _rows(conn, where, args):
    return ledger.all_rows(conn, "ended_at IS NULL AND COALESCE(interactive, 1)<>0 AND " + where
                           + " ORDER BY last_event_at DESC", args)


def resolve(conn, target, reg):
    """-> (session ids, how): a live name, an 8-char id or longer id prefix, a title, then a
    stale derived name (its worktree directory). Several ids = ambiguous. A name several live
    sessions share resolves to nothing: SendMessage tells those apart by their [ref] itself.
    A stale name counts every session ever run in that worktree, ended ones too: the name may
    have been an ended one's, and waking its surviving sibling would misroute the message.
    Last, names and titles compared without their ^id/+id parent tags: one match resolves,
    several are returned as candidates (ambiguous)."""
    t = strip_ref(target)
    low = t.lower()
    if not t:
        return [], None
    live = [sid for sid, e in reg.items() if str(e.get("name", "")).lower() == low]
    if len(live) == 1:
        return live, "live name"
    if live:
        return [], None
    if SID.match(low):
        rows = ledger.all_rows(conn, "session_id LIKE ? AND COALESCE(interactive, 1)<>0", (low + "%",))
        if rows:
            return [r["session_id"] for r in rows], "session id"
    rows = _rows(conn, "lower(title)=?", (low,))
    if rows:
        return [r["session_id"] for r in rows], "title"
    m = DERIVED.match(t)
    if m:
        base = m.group(1)
        rows = [r for r in ledger.all_rows(conn, "COALESCE(interactive, 1)<>0 ORDER BY last_event_at DESC")
                if os.path.basename((r.get("launch_cwd") or r.get("cwd") or "").rstrip("/")) == base]
        if rows:
            return [r["session_id"] for r in rows], "worktree"
    return base_matches(conn, t, reg)


def base_matches(conn, target, reg):
    """A target carrying a tag matches only names with the same parent id (either sigil) or none
    (family.same_base)."""
    if not family.strip_tags(target):
        return [], None

    def same(name):
        return family.same_base(target, name)
    sids = [sid for sid, e in reg.items() if same(str(e.get("name", "")))]
    for r in _rows(conn, "title IS NOT NULL", ()):
        if r["session_id"] not in sids and same(r["title"]):
            sids.append(r["session_id"])
    return (sids, "name without its tag") if sids else ([], None)


def pending_wake(conn, sid, now):
    """The id of a wake request for `sid` still queued from the last WAKE_REUSE_S, else None:
    a second sender waits on the first one's wake instead of queuing another."""
    r = conn.execute("SELECT id FROM requests WHERE session_id=? AND done_at IS NULL AND kind IN (?,?) "
                     "AND ts>=? ORDER BY id DESC LIMIT 1", (sid,) + WAKE_KINDS + (now - WAKE_REUSE_S,)).fetchone()
    return r[0] if r else None


def still_waking(result):
    """A wake request result that means "keep waiting": another sender's wake is in flight, or
    the session already runs and its registry entry is about to appear."""
    if result in ("state=%s" % ENDED, "state=superseded"):
        return False
    return result in ("resumed", "already resuming", "dry-run") or result.startswith("state=") \
        or result.startswith("already running")


def describe(row, reg):
    e = reg.get(row["session_id"])
    live = " (live name %s)" % e["name"] if e else ""
    return '%s "%s" %s%s' % (row["session_id"][:8], row.get("title") or "", row.get("state"), live)


def request_result(conn, rid):
    r = conn.execute("SELECT result FROM requests WHERE id=? AND done_at IS NOT NULL", (rid,)).fetchone()
    return r[0] if r else None


def settled_name(sid, entry, reg_fn, clock, sleep, step, settle=NAME_SETTLE_S, woke=True):
    """A starting claude registers under its derived name (worktree-xx) and switches to a
    user-set name (-n, /rename) a fraction of a second later (0.05-0.41 s measured 2026-12-07; a
    peer read landed in that window). Telling a sender the derived name sends it to a name that
    is gone, so a derived name is re-read until `settle` seconds after the entry's startedAt. An
    entry without startedAt waits the full `settle` after a wake, not at all when already live."""
    started = entry.get("startedAt")
    if isinstance(started, (int, float)):
        end = min(started / 1000.0 + settle, clock() + settle)
    else:
        end = clock() + (settle if woke else 0)
    while entry.get("nameSource") == "derived" and clock() < end:
        sleep(step)
        entry = (reg_fn() or {}).get(sid) or entry
    return entry["name"]


def daemon_verdict(conn):
    from . import cli
    return cli.daemon_freshness(conn)[0]


def find(conn, target, sessions_dir, wake=True, timeout=20.0, step=0.5, clock=time.time,
         sleep=time.sleep, reg_fn=None, writer=None, verdict_fn=daemon_verdict):
    """-> (exit code, name or None, message, session id or None, title or None). Wakes a
    hibernated session in the background (no tab is selected) and waits up to `timeout` for
    its registry entry. Fails open: anything this cannot judge is UNKNOWN, never UNREACHABLE.
    `writer()` opens the read-write connection that queues the wake; `conn` may be read-only."""
    reg_fn = reg_fn or (lambda: registry(sessions_dir))
    reg = reg_fn()
    if reg is None:
        return UNKNOWN, None, "the process table could not be read", None, None
    sids, how = resolve(conn, target, reg)
    if not sids:
        return UNKNOWN, None, "no session matches %r" % target, None, None
    if len(sids) > 1:
        rows = [ledger.get(conn, s) or {"session_id": s} for s in sids]
        if any(r.get("state") in LIVE_STATES and r["session_id"] not in reg for r in rows):
            # a live candidate the registry read missed may be the one meant: let SendMessage try
            return UNKNOWN, None, "%r: a live candidate has no registry entry, left to SendMessage" % target, None, None
        rows = rows[:5]
        return AMBIGUOUS, None, "%r matches %d sessions by %s: %s. Send to one by its 8-char id." % (
            target, len(sids), how, "; ".join(describe(r, reg) for r in rows)), None, None
    # a session /clear replaced lives on under its successor's id (ledger.successor)
    sid = ledger.successor(conn, sids[0])
    row = ledger.get(conn, sid) or {"session_id": sid}
    title = row.get("title") or sid[:8]
    if sid in reg:
        return FOUND, settled_name(sid, reg[sid], reg_fn, clock, sleep, step, woke=False), "live", sid, title
    if row.get("ended_at") is not None or row.get("state") == ENDED:
        return GONE_FOR_GOOD, None, '%s "%s" has ended; resume it with `claude --resume %s`' % (
            sid[:8], title, sid), sid, title
    if row.get("state") not in (HIBERNATED, EVICTING, RESUMING):
        return UNKNOWN, None, '%s "%s" is %s; no registry entry seen, left to SendMessage' % (
            sid[:8], title, row.get("state")), sid, title
    if not wake:
        return UNREACHABLE, None, '%s "%s" is hibernated' % (sid[:8], title), sid, title
    if row.get("state") == HIBERNATED and verdict_fn(conn) == "stale":
        return UNREACHABLE, None, ('%s "%s" is hibernated and the cc-sessions daemon is not running, so '
                                   'nothing can wake it (`cc-sessions doctor`)' % (sid[:8], title)), sid, title
    rid, w = None, None
    end = clock() + timeout
    while True:
        if rid is None and (ledger.get(conn, sid) or {}).get("state") == HIBERNATED:
            # at once for a hibernated row; for one caught mid-eviction, once the eviction ends
            w = w or (writer() if writer else conn)
            rid = pending_wake(w, sid, clock()) or ledger.add_request(w, WAKE_KIND, sid)
        reg = reg_fn() or {}
        if sid in reg:
            return FOUND, settled_name(sid, reg[sid], reg_fn, clock, sleep, step), "woke", sid, title
        res = request_result(conn, rid) if rid else None
        if res is not None and not still_waking(res):
            return UNREACHABLE, None, '%s "%s" could not be woken: %s' % (sid[:8], title, res), sid, title
        if clock() >= end:
            return UNREACHABLE, None, '%s "%s" was asked to wake but is not reachable after %gs' % (
                sid[:8], title, timeout), sid, title
        sleep(step)


def add_arguments(p):
    p.add_argument("target", help="a live or stale session name, an 8-char session id, or a title")
    p.add_argument("--no-wake", action="store_true", help="report a hibernated session, do not wake it")
    p.add_argument("--timeout", type=float, default=20.0, help="seconds to wait for a woken session")
    p.add_argument("--json", action="store_true")
    p.add_argument("--from", dest="from_sid", metavar="SESSION_ID",
                   help="the sending session: a message from a child to its parent is recorded as a report")
    p.add_argument("--note", metavar="TEXT", help="with --from: the message (its first 300 characters are kept)")


def send_base(name):
    """The form the SendMessage hook compares names in: a trailing ' [ref]' dropped,
    lowercased (dotclaude hooks/pre-tool-sendmessage.py `base`)."""
    return strip_ref(name).lower()


def goes_through(code, name, target):
    """The SendMessage hook lets this send through as it is: found live under the very name
    it was sent to. A deny-and-resend, an unreachable or an ended session is not a send."""
    return code == FOUND and bool(name) and send_base(name) == send_base(target)


def record(cfg, a, sid, writer, code=FOUND, name=None):
    """With --from: a report row when the send goes through (goes_through) and the resolved
    session is the sender's parent (family.record_report). Never prints and never raises: a
    failure is only logged."""
    try:
        if not getattr(a, "from_sid", None) or not sid or not getattr(a, "note", None):
            return None
        if not goes_through(code, name, a.target):
            return None
        return family.record_report(writer(), a.from_sid.strip().lower(), sid, a.note)
    except Exception as exc:
        try:
            from . import cli
            cli.log_line(cfg, "peer: report from %s not recorded: %s: %s" % (
                str(a.from_sid)[:8], type(exc).__name__, exc))
        except Exception:
            pass
        return None


def cmd(cfg, conn, a, out=print, err=None, writer=None):
    import sys
    err = err or (lambda m: print(m, file=sys.stderr))
    code, name, msg, sid, title = find(conn, a.target, cfg.path("claude_sessions"), wake=not a.no_wake,
                                       timeout=a.timeout, writer=writer)
    record(cfg, a, sid, writer or (lambda: conn), code, name)
    if a.json:
        out(json.dumps({"code": code, "name": name, "message": msg, "session_id": sid, "title": title}))
    elif name:
        out(name)
        if msg == "woke":
            err("woke it; message it as: %s" % name)
    else:
        err("cc-sessions peer: %s" % msg)
    return code
