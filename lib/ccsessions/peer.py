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

from . import ENDED, EVICTING, HIBERNATED, RESUMING, ledger, procs

FOUND, UNKNOWN, UNREACHABLE, GONE_FOR_GOOD, AMBIGUOUS = 0, 2, 3, 4, 5
WAKE_KIND = "wake-background"
REF = re.compile(r"^(.*\S)\s+\[[0-9a-f]{4,12}\]$")
DERIVED = re.compile(r"^(.+)-[0-9a-f]{2}$")
SID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f-]{1,28})?$")


def registry(sessions_dir, tree=None):
    """{session_id: entry} for every running claude that has a messaging name. One ps call:
    an entry counts only while its pid is a process named claude (a reused pid is not)."""
    tree = procs.ps_tree() if tree is None else tree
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
    stale derived name (its worktree directory). Several ids = ambiguous."""
    t = strip_ref(target)
    low = t.lower()
    if not t:
        return [], None
    live = [sid for sid, e in reg.items() if str(e.get("name", "")).lower() == low]
    if live:
        return live, "live name"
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
        rows = [r for r in _rows(conn, "1=1", ())
                if os.path.basename((r.get("launch_cwd") or r.get("cwd") or "").rstrip("/")) == base]
        if rows:
            return [r["session_id"] for r in rows], "worktree"
    return [], None


def describe(row, reg):
    e = reg.get(row["session_id"])
    live = " (live name %s)" % e["name"] if e else ""
    return '%s "%s" %s%s' % (row["session_id"][:8], row.get("title") or "", row.get("state"), live)


def request_result(conn, rid):
    r = conn.execute("SELECT result FROM requests WHERE id=? AND done_at IS NOT NULL", (rid,)).fetchone()
    return r[0] if r else None


def find(conn, target, sessions_dir, wake=True, timeout=20.0, step=0.5, clock=time.time,
         sleep=time.sleep, reg_fn=None):
    """-> (exit code, name or None, message). Wakes a hibernated session in the background
    (no tab is selected) and waits up to `timeout` for its registry entry."""
    reg_fn = reg_fn or (lambda: registry(sessions_dir))
    reg = reg_fn()
    sids, how = resolve(conn, target, reg)
    if not sids:
        return UNKNOWN, None, "no session matches %r" % target
    if len(sids) > 1:
        rows = [ledger.get(conn, s) or {"session_id": s} for s in sids[:5]]
        return AMBIGUOUS, None, "%r matches %d sessions by %s: %s" % (
            target, len(sids), how, "; ".join(describe(r, reg) for r in rows))
    sid = sids[0]
    if sid in reg:
        return FOUND, reg[sid]["name"], "live"
    row = ledger.get(conn, sid)
    if not row:
        return UNKNOWN, None, "no session matches %r" % target
    title = row.get("title") or sid[:8]
    if row.get("ended_at") is not None or row.get("state") == ENDED:
        return GONE_FOR_GOOD, None, '%s "%s" has ended; resume it with `claude --resume %s`' % (
            sid[:8], title, sid)
    if row.get("state") not in (HIBERNATED, EVICTING, RESUMING):
        return UNREACHABLE, None, '%s "%s" is %s but has no messaging entry (an old claude, or it is starting)' % (
            sid[:8], title, row.get("state"))
    if not wake:
        return UNREACHABLE, None, '%s "%s" is hibernated' % (sid[:8], title)
    rid = ledger.add_request(conn, WAKE_KIND, sid) if row.get("state") == HIBERNATED else None
    end = clock() + timeout
    while True:
        reg = reg_fn()
        if sid in reg:
            return FOUND, reg[sid]["name"], "woke"
        res = request_result(conn, rid) if rid else None
        if res is not None and res not in ("resumed", "already resuming", "dry-run"):
            return UNREACHABLE, None, '%s "%s" could not be woken: %s' % (sid[:8], title, res)
        if clock() >= end:
            return UNREACHABLE, None, '%s "%s" was asked to wake but is not reachable after %gs' % (
                sid[:8], title, timeout)
        sleep(step)


def add_arguments(p):
    p.add_argument("target", help="a live or stale session name, an 8-char session id, or a title")
    p.add_argument("--no-wake", action="store_true", help="report a hibernated session, do not wake it")
    p.add_argument("--timeout", type=float, default=20.0, help="seconds to wait for a woken session")
    p.add_argument("--json", action="store_true")


def cmd(cfg, conn, a, out=print, err=None):
    import sys
    err = err or (lambda m: print(m, file=sys.stderr))
    code, name, msg = find(conn, a.target, cfg.path("claude_sessions"), wake=not a.no_wake, timeout=a.timeout)
    if a.json:
        out(json.dumps({"code": code, "name": name, "message": msg}))
    elif name:
        out(name)
        if msg == "woke":
            err("woke it; message it as: %s" % name)
    else:
        err("cc-sessions peer: %s" % msg)
    return code
