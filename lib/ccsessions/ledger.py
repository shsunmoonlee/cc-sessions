"""The session ledger: one SQLite file (WAL) written by hooks and the daemon.

One writer per fact: hooks write session state; the daemon writes focus, evictions,
requests and the heartbeat. Every write is a short BEGIN IMMEDIATE transaction.
"""
import contextlib
import glob
import json
import os
import re
import sqlite3
import time

from . import (BUSY, ENDED, EVICTING, HIBERNATED, IDLE, PARKED_STATES, RESUMING,
               SCHEMA_VERSION, SUPERSEDED, WAITING)

V1_COLUMNS = ("session_id, pid, interactive, tty, cwd, launch_cwd, transcript, title, state, "
              "state_since, last_event, last_event_at, subagents, started_at, ended_at, "
              "end_reason, source, iterm_guid, last_focus_at, resumed_at, evicted_at")

SESSIONS_TABLE = """
CREATE TABLE sessions(
  session_id TEXT PRIMARY KEY, pid INTEGER, pid_start INTEGER, interactive INTEGER DEFAULT 1,
  tty TEXT, cwd TEXT, launch_cwd TEXT, transcript TEXT, title TEXT,
  state TEXT, state_since REAL, last_event TEXT, last_event_at REAL,
  subagents INTEGER DEFAULT 0, started_at REAL, ended_at REAL, end_reason TEXT,
  source TEXT, iterm_guid TEXT, last_focus_at REAL, resumed_at REAL, evicted_at REAL,
  held_state TEXT, restored_at REAL)"""

SESSIONS_INDEX = "CREATE INDEX IF NOT EXISTS sessions_pid ON sessions(pid, pid_start)"

# parent and child sessions: additive, no user_version bump, so a rollback to code that does
# not know the table still opens the ledger. Writers call ensure_family; readers treat a
# missing table as no links.
LINKS_TABLE = """CREATE TABLE IF NOT EXISTS links(child_sid TEXT PRIMARY KEY, parent_sid TEXT NOT NULL,
  relation TEXT NOT NULL, reason TEXT, created_at REAL, parent_title TEXT, title_want TEXT,
  closed_at REAL, closed_how TEXT, name TEXT, heal_streak INTEGER DEFAULT 0, heal_input TEXT,
  heal_total INTEGER DEFAULT 0, parent_tag TEXT, want_emits INTEGER DEFAULT 0)"""
# columns added after the table first shipped: ensure_family adds each one a ledger lacks.
# parent_tag: the 8-char id the child's name tag carries, kept when its parent's id changes
# (a /clear in the parent); NULL means parent_sid[:8].
# want_emits: sessionTitle lines sent for the current title_want (a want that never lands expires)
LINKS_ADDED = (("heal_input", "TEXT"), ("heal_total", "INTEGER DEFAULT 0"), ("parent_tag", "TEXT"),
               ("want_emits", "INTEGER DEFAULT 0"))
LINKS_INDEX = "CREATE INDEX IF NOT EXISTS links_parent ON links(parent_sid)"
# what a child said to its parent through `cc-sessions peer --from --note` (DONE, BLOCKED,
# UPDATE or NOTE); additive like links
REPORTS_TABLE = """CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY, ts REAL, child_sid TEXT,
  parent_sid TEXT, kind TEXT, text TEXT)"""
REPORTS_INDEX = "CREATE INDEX IF NOT EXISTS reports_child ON reports(child_sid, ts)"
REPORT_DEDUPE_S = 300
CHAIN_MAX = 4

SCHEMA = SESSIONS_TABLE + ";\n" + SESSIONS_INDEX + """;
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, session_id TEXT,
  event TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS evictions(id INTEGER PRIMARY KEY, session_id TEXT, ts REAL,
  pid INTEGER, free_pct REAL, rss_mb REAL, signal TEXT, outcome TEXT, detail TEXT, hook_at REAL,
  hook_runs INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY, ts REAL, kind TEXT,
  session_id TEXT, done_at REAL, result TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
""" + LINKS_TABLE + ";\n" + LINKS_INDEX + ";\n" + REPORTS_TABLE + ";\n" + REPORTS_INDEX + ";\n"

# readers (state, holds, cc-resume) only read sessions columns that v2 already has: they
# must keep answering on a ledger the running daemon has not migrated yet, or the
# SessionEnd handoff reads "unknown" for a hibernating session and releases its claims
READ_COMPATIBLE_FROM = 2

# an eviction's on_evict hook is started at most this many times, across daemons: the
# original run plus one replay, or two replays when the original never started
MAX_HOOK_RUNS = 2
# a v2 daemon ran the hook up to ~35 s after finish_eviction (measured 10-14: median 12 s)
HOOK_SETTLE_S = 600

EVENTS_KEEP_S = 30 * 86400
# a usage-limit hold (StopFailure error=rate_limit) keeps a session busy at most this long:
# Claude Code's automatic resume waits for a reset up to 24 h out
LIMIT_HOLD_S = 26 * 3600
EVICTIONS_KEEP_S = 90 * 86400
SESSION_END_HIBERNATE_WINDOW_S = 60


SID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class LedgerError(Exception):
    pass


def resolve_transcript(projects, sid, recorded, stale_s=600, now=None):
    """The transcript file of session `sid`: `recorded` when it is a regular file modified
    within `stale_s`, else the newest by mtime of `recorded` (when a file) and every
    <projects>/*/<sid>.jsonl (a session resumed from another cwd is reported under the new
    cwd's project dir but keeps appending in the one it was created in), else None.
    Only a UUID-shaped sid is searched for, and only one directory level deep."""
    best, best_m = None, None
    if recorded and os.path.isfile(recorded):
        try:
            best_m = os.path.getmtime(recorded)
        except OSError:
            best_m = None
        if best_m is not None:
            best = recorded
            now = time.time() if now is None else now
            if now - best_m < float(stale_s):
                return recorded
    if not projects or not isinstance(sid, str) or not SID_RE.match(sid):
        return best
    for p in glob.glob(os.path.join(glob.escape(projects), "*", sid + ".jsonl")):
        try:
            if not os.path.isfile(p):
                continue
            m = os.path.getmtime(p)
        except OSError:
            continue
        if best_m is None or m > best_m:
            best, best_m = p, m
    return best


def heal_transcript(conn, sid, old, new):
    """Best effort: point the row at the transcript the resolver found, unless a hook
    changed the column meanwhile. -> rows updated (0 on any SQLite error)."""
    try:
        with tx(conn):
            cur = conn.execute("UPDATE sessions SET transcript=? WHERE session_id=? AND "
                               "transcript IS ?", (new, sid, old))
            return cur.rowcount
    except sqlite3.Error:
        return 0


def heal_title(conn, sid, old, new):
    """Best effort: record the transcript's title, unless the column changed meanwhile.
    -> rows updated (0 on any SQLite error)."""
    try:
        with tx(conn):
            cur = conn.execute("UPDATE sessions SET title=? WHERE session_id=? AND title IS ?",
                               (new, sid, old))
            return cur.rowcount
    except sqlite3.Error:
        return 0


def connect(path, readonly=False):
    if readonly:
        if not os.path.exists(path):
            raise LedgerError("no ledger at %s" % path)
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=3.0,
                               isolation_level=None)
    else:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        conn = sqlite3.connect(path, timeout=3.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=3000")
    if readonly:
        v = conn.execute("PRAGMA user_version").fetchone()[0]
        if not READ_COMPATIBLE_FROM <= v <= SCHEMA_VERSION:
            raise LedgerError("schema version %s, expected %s..%s"
                              % (v, READ_COMPATIBLE_FROM, SCHEMA_VERSION))
        return conn
    if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        conn.execute("PRAGMA journal_mode=WAL")
        with tx(conn):
            v = conn.execute("PRAGMA user_version").fetchone()[0]
            if v == 0:
                for stmt in SCHEMA.strip().split(";"):
                    if stmt.strip():
                        conn.execute(stmt)
            elif v in (1, 2):
                if v == 1:
                    migrate_v1_to_v2(conn)
                migrate_v2_to_v3(conn)
            elif v != SCHEMA_VERSION:
                raise LedgerError("ledger schema %s is newer than this code (%s)" % (v, SCHEMA_VERSION))
            conn.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
    return conn


def migrate_v1_to_v2(conn):
    """v1 -> v2 inside the caller's transaction: add held_state + restored_at and give
    pid_start INTEGER affinity (a table rebuild: ALTER cannot change a column's type).
    A pid_start that is not a plain integer (v1 stored the ps lstart text) becomes NULL,
    which makes the row's identity 'unknown': never evicted, never treated as alive."""
    conn.execute("ALTER TABLE sessions RENAME TO sessions_v1")
    conn.execute(SESSIONS_TABLE)
    conn.execute("INSERT INTO sessions(%s, pid_start) SELECT %s, CASE "
                 "WHEN typeof(pid_start)='integer' THEN pid_start "
                 "WHEN typeof(pid_start)='text' AND pid_start<>'' AND pid_start NOT GLOB '*[^0-9]*' "
                 "THEN CAST(pid_start AS INTEGER) ELSE NULL END FROM sessions_v1"
                 % (V1_COLUMNS, V1_COLUMNS))
    conn.execute("DROP TABLE sessions_v1")
    conn.execute(SESSIONS_INDEX)


def migrate_v2_to_v3(conn):
    """v2 -> v3 inside the caller's transaction: evictions.hook_at, stamped when the
    on_evict hook has run for that eviction, and hook_runs, the times it was started.
    See count_settled_hooks_as_run for which earlier rows count as run."""
    conn.execute("ALTER TABLE evictions ADD COLUMN hook_at REAL")
    conn.execute("ALTER TABLE evictions ADD COLUMN hook_runs INTEGER DEFAULT 0")
    count_settled_hooks_as_run(conn, time.time())


def count_settled_hooks_as_run(conn, now):
    """Mark evictions an older daemon must already have hooked: 'term' or 'killed' (v2 ran
    the hook only for those, after the tab step) and older than HOOK_SETTLE_S, so a v2
    daemon killed between finish_eviction and its hook leaves the row open. 'started',
    'unknown' and 'kill-failed' never got a hook from v2 and stay open. A young finished
    row may be hooked twice (README: the hook must be safe to run twice). -> rows marked."""
    return conn.execute("UPDATE evictions SET hook_at=ts WHERE hook_at IS NULL "
                        "AND outcome IN ('term', 'killed') AND ts < ?",
                        (now - HOOK_SETTLE_S,)).rowcount


@contextlib.contextmanager
def tx(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def row_dict(r):
    return dict(r) if r is not None else None


def get(conn, sid):
    return row_dict(conn.execute("SELECT * FROM sessions WHERE session_id=?", (sid,)).fetchone())


def all_rows(conn, where="1=1", args=()):
    return [dict(r) for r in conn.execute("SELECT * FROM sessions WHERE " + where, args)]


def add_event(conn, sid, event, detail, now):
    conn.execute("INSERT INTO events(ts, session_id, event, detail) VALUES (?,?,?,?)",
                 (now, sid, event, json.dumps(detail, separators=(",", ":")) if detail else None))


def limit_hold(conn, sid, now):
    """True while the session's newest turn boundary is a usage-limit StopFailure younger
    than LIMIT_HOLD_S: an automatic resume is pending, the session only looks idle."""
    r = conn.execute(
        "SELECT ts, event, detail FROM events WHERE session_id=? AND event IN "
        "('StopFailure', 'Stop', 'UserPromptSubmit', 'SessionStart') AND "
        "NOT (event='StopFailure' AND COALESCE(detail, '') LIKE '%\"agent\":1%') "
        "ORDER BY ts DESC, id DESC LIMIT 1",
        (sid,)).fetchone()
    if r is None or r["event"] != "StopFailure" or now - r["ts"] > LIMIT_HOLD_S:
        return False
    try:
        return (json.loads(r["detail"] or "{}").get("hold")) == "limit"
    except ValueError:
        return False


def subagent_stop_pairs(conn, sid, agent_id):
    """Whether a SubagentStop pairs with a recorded SubagentStart, for the event's detail only
    (`"unpaired":1`); the counter is decremented either way (see apply_event). About half of
    them have no SubagentStart (dotclaude#261: SubagentStop fires for any query with an agent
    id, e.g. the away summary). Unpaired means: the stop names an agent, this session's
    starts are known to name theirs (at least one recorded start carries an agent_id), and
    no start names this one."""
    if not agent_id:
        return True
    like = '%%"agent_id":%s%%' % json.dumps(agent_id)
    starts = conn.execute(
        "SELECT SUM(COALESCE(detail, '') LIKE ?), SUM(COALESCE(detail, '') LIKE '%\"agent_id\":%') "
        "FROM events WHERE session_id=? AND event='SubagentStart'", (like, sid)).fetchone()
    matched, named = (starts[0] or 0), (starts[1] or 0)
    return bool(matched) or not named


def _set_state(fields, row, new_state, now):
    if row is None or row.get("state") != new_state:
        fields["state"] = new_state
        fields["state_since"] = now


def apply_event(conn, event, payload, proc, now=None, projects=None):
    """Apply one hook event. `proc` is {pid, pid_start, tty, interactive} for the claude
    process that fired the hook, or None when it could not be found. `projects` is the
    Claude Code projects dir the transcript is looked up in when the payload's
    transcript_path does not exist (default: that path's grandparent). Returns the new row."""
    now = time.time() if now is None else now
    sid = payload.get("session_id")
    if not sid or not isinstance(sid, str):
        raise ValueError("hook payload has no session_id")
    tpath = payload.get("transcript_path")
    if tpath and isinstance(tpath, str):
        if projects is None:
            projects = os.path.dirname(os.path.dirname(tpath))
        # a brand-new session has no file yet: keep the payload path, later events re-resolve
        tpath = resolve_transcript(projects, sid, tpath) or tpath
    with tx(conn):
        row = get(conn, sid)
        fields = {"last_event": event, "last_event_at": now, "source": "hook"}
        if row is None:
            conn.execute("INSERT INTO sessions(session_id, state, state_since, started_at, "
                         "subagents, launch_cwd) VALUES (?,?,?,?,0,?)",
                         (sid, IDLE, now, now, payload.get("cwd")))
            row = get(conn, sid)
            new = True
        else:
            new = False
        if payload.get("cwd"):
            fields["cwd"] = payload["cwd"]
            if not row.get("launch_cwd"):
                fields["launch_cwd"] = payload["cwd"]
        if tpath:
            fields["transcript"] = tpath
        st = payload.get("session_title")
        if isinstance(st, str) and st.strip():
            fields["title"] = st.strip()
        if proc:
            fields["pid"] = proc.get("pid")
            fields["pid_start"] = proc.get("pid_start")
            if proc.get("tty"):
                fields["tty"] = proc["tty"]
            if proc.get("interactive") is not None:
                fields["interactive"] = 1 if proc["interactive"] else 0
        state = row.get("state")
        detail = {}
        if event == "SessionStart":
            src = payload.get("source") or "startup"
            detail["source"] = src
            fields["ended_at"] = None
            fields["end_reason"] = None
            fields["restored_at"] = None
            if src in ("startup", "clear", "resume"):
                fields["subagents"] = 0
            if src in ("startup", "clear"):
                _set_state(fields, row, IDLE, now)
                if not new:
                    fields["started_at"] = now
            elif src == "resume":
                if state in PARKED_STATES:
                    fields["resumed_at"] = now
                _set_state(fields, row, IDLE, now)
            elif src == "compact":
                if state in (ENDED, SUPERSEDED, HIBERNATED, EVICTING, RESUMING, None):
                    _set_state(fields, row, IDLE, now)
            else:
                _set_state(fields, row, IDLE, now)
            if proc and proc.get("pid") and proc.get("pid_start") is not None:
                # every other live-looking row of this exact process, evicting included:
                # /clear and in-app /resume change the session id inside one process
                others = conn.execute(
                    "SELECT session_id FROM sessions WHERE pid=? AND pid_start=? AND "
                    "session_id<>? AND ended_at IS NULL AND state<>?",
                    (proc["pid"], proc["pid_start"], sid, SUPERSEDED)).fetchall()
                for o in others:
                    conn.execute("UPDATE sessions SET state=?, state_since=?, ended_at=?, "
                                 "end_reason='superseded' WHERE session_id=?",
                                 (SUPERSEDED, now, now, o[0]))
                    add_event(conn, o[0], "superseded", {"by": sid}, now)
                    if src == "clear":
                        carry_family(conn, o[0], sid, now)
        elif event == "UserPromptSubmit":
            _set_state(fields, row, BUSY, now)
        elif event == "Stop":
            _set_state(fields, row, IDLE, now)
        elif event == "StopFailure":
            # runs INSTEAD of Stop when the turn ended on an API error. error=rate_limit is the
            # account's usage limit: Claude Code arms an automatic resume for the reset (up to
            # 24 h out), so the session is paused, not finished. It stays busy so the idle pass
            # cannot hibernate it and lose that resume; the hold ends when the task goes on
            # (UserPromptSubmit / quota_auto_resume_fired), when Claude Code gives up on the
            # resume (quota_auto_resume_stale / _disabled -> idle), or after LIMIT_HOLD_S.
            err = payload.get("error") or "unknown"
            detail["error"] = err
            if payload.get("agent_id"):
                # it also fires inside subagents: their failure says nothing about the main
                # thread, which reads the agent's error and carries on (or hits the limit
                # itself and fires its own StopFailure)
                detail["agent"] = 1
            elif err == "rate_limit":
                detail["hold"] = "limit"
            else:
                _set_state(fields, row, IDLE, now)
        elif event == "SubagentStart":
            if payload.get("agent_id"):
                detail["agent_id"] = str(payload["agent_id"])
            fields["subagents"] = (row.get("subagents") or 0) + 1
        elif event == "SubagentStop":
            if payload.get("agent_id"):
                detail["agent_id"] = str(payload["agent_id"])
            if not subagent_stop_pairs(conn, sid, detail.get("agent_id")):
                detail["unpaired"] = 1  # data only: the counter below is not gated on it
            # always one off, clamped: SubagentStop fires for any query with an agent id, not
            # only Agent-tool launches, and an unpaired stop also mops up a +1 that leaked (a
            # start from before agent ids were recorded, a subagent that died on StopFailure
            # with no SubagentStop). A stuck counter would refuse hibernation until /clear.
            fields["subagents"] = max(0, (row.get("subagents") or 0) - 1)
        elif event == "Notification":
            nt = payload.get("notification_type") or ""
            detail["type"] = nt
            if nt in ("permission_prompt", "elicitation_dialog"):
                _set_state(fields, row, WAITING, now)
            elif nt == "idle_prompt":
                # only busy -> idle (Stop does not fire on Esc); waiting stays waiting; a
                # usage-limit hold (see StopFailure) stays busy
                subs = fields.get("subagents", row.get("subagents") or 0)
                if subs == 0 and state == BUSY and not limit_hold(conn, sid, now):
                    _set_state(fields, row, IDLE, now)
            elif nt == "quota_auto_resume_fired":
                # the limit reset and Claude Code continued the task by itself
                _set_state(fields, row, BUSY, now)
            elif nt in ("quota_auto_resume_stale", "quota_auto_resume_disabled"):
                # the task will not resume on its own: nothing left to protect
                if state == BUSY:
                    _set_state(fields, row, IDLE, now)
        elif event == "SessionEnd":
            reason = payload.get("reason") or "other"
            detail["reason"] = reason
            fields["end_reason"] = reason
            if is_eviction_end(row, reason, now):
                _set_state(fields, row, HIBERNATED, now)
                fields["held_state"] = None
            else:
                _set_state(fields, row, ENDED, now)
                fields["ended_at"] = now
                fields["held_state"] = None
        if state == EVICTING and event not in ("SessionEnd", "SessionStart") and "state" in fields:
            # the daemon owns an evicting row's state; keep what the hook would have set so
            # a rolled-back eviction restores it, and last_event_at tells the daemon's
            # post-CAS re-check that the session moved
            fields["held_state"] = fields.pop("state")
            fields.pop("state_since", None)
        elif event == "SessionStart":
            fields["held_state"] = None
        if event in ("SessionStart", "UserPromptSubmit"):
            reopen_link(conn, sid)
        cols = sorted(fields)
        conn.execute("UPDATE sessions SET %s WHERE session_id=?" % ", ".join("%s=?" % c for c in cols),
                     [fields[c] for c in cols] + [sid])
        add_event(conn, sid, event, detail, now)
        return get(conn, sid)


def is_eviction_end(row, reason, now):
    """A SessionEnd is the end of OUR eviction only with reason 'other' (what SIGTERM
    produces) while evicting, or right after one that no resume has followed."""
    if reason != "other":
        return False
    if row.get("state") == EVICTING:
        return True
    ev, ra = row.get("evicted_at"), row.get("resumed_at")
    return bool(ev and now - ev <= SESSION_END_HIBERNATE_WINDOW_S and (ra is None or ra < ev))


def state_of(conn, sid):
    r = conn.execute("SELECT state FROM sessions WHERE session_id=?", (sid,)).fetchone()
    return r[0] if r else None


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value", (key, str(value)))


def get_meta(conn, key):
    r = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def prune(conn, now=None):
    now = time.time() if now is None else now
    with tx(conn):
        conn.execute("DELETE FROM events WHERE ts < ?", (now - EVENTS_KEEP_S,))
        conn.execute("DELETE FROM evictions WHERE ts < ?", (now - EVICTIONS_KEEP_S,))
        conn.execute("DELETE FROM requests WHERE done_at IS NOT NULL AND done_at < ?",
                     (now - EVENTS_KEEP_S,))


def add_request(conn, kind, sid, now=None):
    now = time.time() if now is None else now
    with tx(conn):
        cur = conn.execute("INSERT INTO requests(ts, kind, session_id) VALUES (?,?,?)",
                           (now, kind, sid))
        return cur.lastrowid


def evictions_today(conn, now=None):
    now = time.time() if now is None else now
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    out = {}
    for r in conn.execute("SELECT session_id, COUNT(*) FROM evictions WHERE ts >= ? AND "
                          "outcome NOT IN ('aborted', 'started') GROUP BY session_id", (midnight,)):
        out[r[0]] = r[1]
    return out


def begin_eviction(conn, row, free, rss, now=None):
    """Compare-and-set: flip the row to evicting only if its state and last_event_at are
    exactly what the guards saw. Returns the evictions row id, or None when the row moved."""
    now = time.time() if now is None else now
    with tx(conn):
        cur = conn.execute(
            "UPDATE sessions SET state=?, state_since=?, evicted_at=?, restored_at=NULL WHERE "
            "session_id=? AND state=? AND last_event_at IS ?",
            (EVICTING, now, now, row["session_id"], row["state"], row["last_event_at"]))
        if cur.rowcount != 1:
            return None
        cur = conn.execute("INSERT INTO evictions(session_id, ts, pid, free_pct, rss_mb, signal, "
                           "outcome) VALUES (?,?,?,?,?,?,?)",
                           (row["session_id"], now, row["pid"], free, rss, "SIGTERM", "started"))
        add_event(conn, row["session_id"], "evict", {"free": free}, now)
        return cur.lastrowid


def finish_eviction(conn, eviction_id, outcome, signal=None, detail=None):
    with tx(conn):
        if signal:
            conn.execute("UPDATE evictions SET outcome=?, signal=?, detail=? WHERE id=?",
                         (outcome, signal, detail, eviction_id))
        else:
            conn.execute("UPDATE evictions SET outcome=?, detail=? WHERE id=?",
                         (outcome, detail, eviction_id))


def hook_done(conn, eviction_id, now=None):
    """Stamp an eviction's on_evict hook as run (or as not needed)."""
    if eviction_id is None:
        return
    now = time.time() if now is None else now
    with tx(conn):
        conn.execute("UPDATE evictions SET hook_at=? WHERE id=? AND hook_at IS NULL",
                     (now, eviction_id))


def pending_hooks(conn, older_than, max_runs=MAX_HOOK_RUNS):
    """Evictions whose on_evict hook never finished, begun before `older_than`, started
    fewer than `max_runs` times, including ones still 'started' (cut off between the
    signal and the hook). Aborted ones never signalled. Only each session's newest
    eviction counts: a newer one means it resumed."""
    return [row_dict(r) for r in conn.execute(
        "SELECT e.id AS eviction_id, e.outcome, s.* FROM evictions e "
        "JOIN sessions s ON s.session_id = e.session_id "
        "WHERE e.hook_at IS NULL AND e.outcome <> 'aborted' AND e.ts < ? "
        "AND COALESCE(e.hook_runs, 0) < ? "
        "AND e.id = (SELECT MAX(id) FROM evictions WHERE session_id = e.session_id) "
        "ORDER BY e.id", (older_than, max_runs))]


def hook_started(conn, eviction_id):
    """Count a start of the eviction's on_evict hook (the cap survives daemon restarts)."""
    if eviction_id is None:
        return
    with tx(conn):
        conn.execute("UPDATE evictions SET hook_runs=COALESCE(hook_runs, 0)+1 WHERE id=?",
                     (eviction_id,))


def begin_hook_tracking(conn, now=None):
    """Once per ledger, the first daemon that stamps hooks: a pre-v3 daemon still running
    after the migration wrote its evictions unstamped and ran their hooks, so the ones it
    must have hooked count as run (count_settled_hooks_as_run). -> rows stamped."""
    now = time.time() if now is None else now
    with tx(conn):
        if conn.execute("SELECT 1 FROM meta WHERE key='hooks_tracked_since'").fetchone():
            return 0
        n = count_settled_hooks_as_run(conn, now)
        conn.execute("INSERT INTO meta(key, value) VALUES ('hooks_tracked_since', ?)", (repr(now),))
        return n


def rollback_eviction(conn, sid, prev_state, now=None, prev_since=None):
    """Undo an evicting flip when no signal was sent. A state a hook recorded meanwhile
    (held_state) wins over the state the guards saw."""
    now = time.time() if now is None else now
    with tx(conn):
        conn.execute("UPDATE sessions SET state=COALESCE(held_state, ?), state_since=CASE WHEN "
                     "held_state IS NULL THEN COALESCE(?, ?) ELSE ? END, held_state=NULL, "
                     "evicted_at=NULL WHERE session_id=? AND state=?",
                     (prev_state, prev_since, now, now, sid, EVICTING))
        add_event(conn, sid, "evict-rollback", None, now)


def mark_hibernated(conn, sid, now=None, only_from=(EVICTING,)):
    now = time.time() if now is None else now
    with tx(conn):
        q = ",".join("?" * len(only_from))
        cur = conn.execute("UPDATE sessions SET state=?, state_since=?, held_state=NULL WHERE "
                           "session_id=? AND state IN (%s)" % q, (HIBERNATED, now, sid) + tuple(only_from))
        return cur.rowcount


def mark_resuming(conn, sid, now=None):
    now = time.time() if now is None else now
    with tx(conn):
        cur = conn.execute("UPDATE sessions SET state=?, state_since=? WHERE session_id=? AND "
                           "state IN (?,?,?)", (RESUMING, now, sid, HIBERNATED, EVICTING, RESUMING))
        if cur.rowcount:
            add_event(conn, sid, "resuming", None, now)
        return cur.rowcount


def begin_resume(conn, sid, now=None):
    """The daemon's focus and wake paths: hibernated -> resuming only. False when another
    path already took it, so only one of them types the resume command."""
    now = time.time() if now is None else now
    with tx(conn):
        cur = conn.execute("UPDATE sessions SET state=?, state_since=? WHERE session_id=? AND "
                           "state=?", (RESUMING, now, sid, HIBERNATED))
        if cur.rowcount:
            add_event(conn, sid, "resuming", None, now)
        return cur.rowcount == 1


def claim_resume(conn, sid, pid, pid_start, now=None):
    """cc-resume, just before it execs claude in its own process: the row takes this
    process's identity (exec keeps pid and start time), so SessionStart's supersede applies
    if the resume comes up under a new session id. Parked rows move to resuming."""
    now = time.time() if now is None else now
    with tx(conn):
        cur = conn.execute("UPDATE sessions SET pid=?, pid_start=?, state=CASE WHEN state IN (?,?,?) "
                           "THEN ? ELSE state END, state_since=? WHERE session_id=?",
                           (pid, pid_start, HIBERNATED, EVICTING, RESUMING, RESUMING, now, sid))
        if cur.rowcount:
            add_event(conn, sid, "resuming", {"pid": pid}, now)
        return cur.rowcount


def set_focus(conn, sid, guid, now=None):
    now = time.time() if now is None else now
    with tx(conn):
        conn.execute("UPDATE sessions SET iterm_guid=?, last_focus_at=? WHERE session_id=?",
                     (guid, now, sid))


# a tab you used (the daemon's committed focus, see Daemon.visit_focus): a row in events
# that no hook writes, read only by the tab sort (activity.focus_times). Every other reader
# of events names the hook events it wants, so this one changes no state, guard or replay.
FOCUS_EVENT = "focus"


def add_focus(conn, sids, ts, why):
    """One FOCUS_EVENT row per session of a tab you used, at `ts`; `why`: "dwell", "prompt"
    or "wake". One transaction (one ledger write, so one sort wake). -> rows written."""
    sids = [s for s in sids if s]
    if not sids:
        return 0
    with tx(conn):
        for sid in sids:
            add_event(conn, sid, FOCUS_EVENT, {"why": why}, ts)
    return len(sids)


def prompted_since(conn, sids, since):
    """True when one of `sids` recorded a UserPromptSubmit at or after `since` (events_ts
    narrows the read to that window, so a short visit costs one small query)."""
    sids = [s for s in sids if s]
    if not sids:
        return False
    marks = ",".join("?" * len(sids))
    return conn.execute("SELECT 1 FROM events WHERE ts >= ? AND event='UserPromptSubmit' AND "
                        "session_id IN (%s) LIMIT 1" % marks, [since] + sids).fetchone() is not None


def stamp_visible(conn, tty_guid, now=None):
    """last_focus_at = now for every live row whose tty is shown right now (all panes of
    each window's current tab), so it records the last time a session was SEEN. Evicting
    rows too: the daemon's last check before SIGTERM aborts when last_focus_at moved. An
    evicting row keeps its iterm_guid: a tty reused by another pane mid-eviction must not
    rebind the row to that pane's tab."""
    now = time.time() if now is None else now
    if not tty_guid:
        return 0
    n = 0
    with tx(conn):
        for tty, guid in tty_guid.items():
            cur = conn.execute("UPDATE sessions SET last_focus_at=?, iterm_guid=CASE WHEN "
                               "state=? THEN iterm_guid ELSE ? END WHERE tty=? AND "
                               "ended_at IS NULL AND state IN (?,?,?,?)",
                               (now, EVICTING, guid, tty, BUSY, IDLE, WAITING, EVICTING))
            n += cur.rowcount
    return n


def mark_restored(conn, sid, guid, tty=None, now=None, seen=None):
    """Bind a parked row to the tab restore typed its resume command into: that tab's GUID
    and tty (None when iTerm2 gave none; the old tty belongs to another tab by now). `seen`
    is the (state, state_since) restore picked the row with; a row that moved since (a
    SessionStart from another tab, a resume claim, expire_resuming) is left as it is."""
    now = time.time() if now is None else now
    sql = ("UPDATE sessions SET restored_at=?, iterm_guid=COALESCE(?, iterm_guid), tty=? "
           "WHERE session_id=?")
    args = [now, guid, tty, sid]
    if seen is not None:
        sql += " AND state=? AND state_since IS ?"
        args += list(seen)
    with tx(conn):
        return conn.execute(sql, args).rowcount


GHOST_STATES = (IDLE, BUSY, WAITING)


def ghost_candidates(conn, older_than):
    """Non-interactive live rows with a process identity and no hook event since
    `older_than`: the rows reconcile_ghosts probes. NULL interactive counts as interactive."""
    q = ",".join("?" * len(GHOST_STATES))
    return all_rows(conn, "ended_at IS NULL AND interactive = 0 AND state IN (%s) AND pid IS NOT NULL "
                    "AND pid_start IS NOT NULL AND COALESCE(last_event_at, 0) < ?" % q,
                    GHOST_STATES + (older_than,))


def end_ghost(conn, row, now=None):
    """A non-interactive row whose process is gone -> ended (end_reason 'gone'), only if the
    row still has the state, last event and process identity it was read with. -> bool."""
    now = time.time() if now is None else now
    sid = row["session_id"]
    with tx(conn):
        cur = conn.execute("UPDATE sessions SET state=?, state_since=?, ended_at=?, end_reason='gone' "
                           "WHERE session_id=? AND ended_at IS NULL AND interactive = 0 AND state=? "
                           "AND last_event_at IS ? AND pid IS ? AND pid_start IS ?",
                           (ENDED, now, now, sid, row.get("state"), row.get("last_event_at"),
                            row.get("pid"), row.get("pid_start")))
        if cur.rowcount:
            add_event(conn, sid, "ghost-ended", {"state": row.get("state")}, now)
        return cur.rowcount == 1


REOPEN_STATES = (ENDED, IDLE, BUSY, WAITING)


def reopen_candidates(conn, now, min_age_s, max_age_s):
    """Rows still marked ended (ended_at set) that a resume claimed after they ended, whose
    SessionStart never reached the ledger: the rows reconcile_reopened probes. Only
    SessionStart clears ended_at, so a prompt, Stop or Notification from the resumed session
    moves such a row to busy, idle or waiting and leaves it ended: those states count too.
    The claim is the NEWEST 'resuming' event: later than ended_at, at least min_age_s old (a
    slow SessionStart hook can still land), at most max_age_s old, and no SessionStart at or
    after it. Superseded and parked rows and rows without a process identity are not
    candidates. Each row carries `claim_ts`."""
    q = ",".join("?" * len(REOPEN_STATES))
    rows = conn.execute(
        "SELECT * FROM (SELECT sessions.*, (SELECT MAX(r.ts) FROM events r WHERE r.ts >= ? AND "
        "r.session_id=sessions.session_id AND r.event='resuming') AS claim_ts FROM sessions "
        "WHERE state IN (%s) AND ended_at IS NOT NULL AND COALESCE(end_reason, '')<>'superseded' "
        "AND pid IS NOT NULL AND pid_start IS NOT NULL AND session_id IN (SELECT session_id FROM "
        "events WHERE ts >= ? AND event='resuming')) c WHERE c.claim_ts > c.ended_at AND "
        "c.claim_ts <= ? AND NOT EXISTS (SELECT 1 FROM events s WHERE s.ts >= c.claim_ts AND "
        "s.session_id=c.session_id AND s.event='SessionStart') ORDER BY c.session_id" % q,
        (now - max_age_s,) + REOPEN_STATES + (now - max_age_s, now - min_age_s)).fetchall()
    return [dict(r) for r in rows]


def reopen_resumed(conn, row, tty, interactive, now=None):
    """A row left ended whose resumed process is alive -> ended_at cleared, as SessionStart
    would have: an `ended` state becomes idle (state_since now); a live state a hook set since
    the claim (idle, busy, waiting) is kept and its state_since is not written, so a hook that
    moved it after the read is not rolled back. Only if the row still has the state, ended_at
    and process identity it was read with, and no other live row holds that process (an
    in-app /resume or a resume under a new session id owns it then). The subagent count
    restarts at the claim, as SessionStart(resume) resets it, and replays the SubagentStart /
    SubagentStop events recorded since in order, as apply_event counts them. resumed_at = now
    as SessionStart(resume) would have stamped it: the resume cooldown then keeps a kept idle
    row, whose state_since and last_focus_at can be old, from being hibernated in the same
    tick. -> bool."""
    now = time.time() if now is None else now
    sid, state = row["session_id"], row.get("state")
    pid, pid_start = row.get("pid"), row.get("pid_start")
    new_state = IDLE if state == ENDED else state
    claim = row.get("claim_ts")
    with tx(conn):
        subs = 0
        if claim is not None:
            for (event,) in conn.execute("SELECT event FROM events WHERE ts >= ? AND session_id=? AND "
                                         "event IN ('SubagentStart', 'SubagentStop') ORDER BY id",
                                         (claim, sid)):
                subs = subs + 1 if event == "SubagentStart" else max(0, subs - 1)
        sets = ("ended_at=NULL, end_reason=NULL, held_state=NULL, restored_at=NULL, subagents=?, "
                "tty=COALESCE(?, tty), interactive=?, resumed_at=?")
        args = [subs, tty, 1 if interactive else 0, now]
        if new_state != state:
            sets = "state=?, state_since=?, " + sets
            args = [new_state, now] + args
        cur = conn.execute(
            "UPDATE sessions SET " + sets + " WHERE session_id=? AND state=? AND ended_at IS ? AND "
            "pid IS ? AND pid_start IS ? AND NOT EXISTS (SELECT 1 FROM sessions o WHERE o.pid=? AND "
            "o.pid_start=? AND o.session_id<>? AND o.ended_at IS NULL)",
            args + [sid, state, row.get("ended_at"), pid, pid_start, pid, pid_start, sid])
        if cur.rowcount:
            add_event(conn, sid, "reopened", {"pid": pid, "state": new_state}, now)
        return cur.rowcount == 1


def sort_inputs(conn):
    """(newest events.id, a fingerprint of (session_id, state, subagents) over un-ended rows):
    the ledger half of the tab sort's signature. Daemon state changes that write no event
    (mark_hibernated, reconcile, expire_resuming) move the fingerprint."""
    top = conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
    rows = conn.execute("SELECT session_id, state, subagents FROM sessions WHERE ended_at IS NULL "
                        "ORDER BY session_id").fetchall()
    return top, hash(tuple(tuple(r) for r in rows))


def set_guid(conn, sid, guid):
    with tx(conn):
        conn.execute("UPDATE sessions SET iterm_guid=? WHERE session_id=? AND "
                     "(iterm_guid IS NULL OR iterm_guid<>?)", (guid, sid, guid))


# ------------------------------------------------------------------ parent and child links

def ensure_family(conn):
    """Create the links table when missing (a ledger made before it existed), and add the
    columns a table made by older code lacks. Idempotent; a concurrent add is harmless."""
    conn.execute(LINKS_TABLE)
    conn.execute(LINKS_INDEX)
    conn.execute(REPORTS_TABLE)
    conn.execute(REPORTS_INDEX)
    have = {r[1] for r in conn.execute("PRAGMA table_info(links)")}
    for col, kind in LINKS_ADDED:
        if col not in have:
            try:
                conn.execute("ALTER TABLE links ADD COLUMN %s %s" % (col, kind))
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):
                    raise


def _no_table(exc):
    return "no such table" in str(exc)


def add_link(conn, child_sid, parent_sid, relation, reason=None, parent_title=None, now=None, name=None):
    """`name`: the name the child was spawned with, shown until its sessions row exists."""
    now = time.time() if now is None else now
    ensure_family(conn)
    with tx(conn):
        conn.execute("INSERT INTO links(child_sid, parent_sid, relation, reason, created_at, parent_title, name) "
                     "VALUES (?,?,?,?,?,?,?)", (child_sid, parent_sid, relation, reason, now, parent_title, name))


def set_heal_streak(conn, child_sid, n, heal_input=None, total=None):
    """`heal_input`: the session_title the last heal answered (None after a reset); `total`:
    heal_total, left as it is when None."""
    with tx(conn):
        if total is None:
            conn.execute("UPDATE links SET heal_streak=?, heal_input=? WHERE child_sid=?",
                         (n, heal_input, child_sid))
        else:
            conn.execute("UPDATE links SET heal_streak=?, heal_input=?, heal_total=? WHERE child_sid=?",
                         (n, heal_input, total, child_sid))


def remove_link(conn, child_sid):
    """For a spawn that never opened its tab."""
    try:
        with tx(conn):
            conn.execute("DELETE FROM links WHERE child_sid=?", (child_sid,))
    except sqlite3.OperationalError as exc:
        if not _no_table(exc):
            raise


def get_link(conn, child_sid):
    """The link of `child_sid` (a dict), None when it has none."""
    try:
        return row_dict(conn.execute("SELECT * FROM links WHERE child_sid=?", (child_sid,)).fetchone())
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return None
        raise


def all_links(conn):
    """{child_sid: link} for every link."""
    try:
        return {r["child_sid"]: dict(r) for r in conn.execute("SELECT * FROM links")}
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return {}
        raise


def children(conn, parent_sid):
    """The parent's links, newest first, each with its child's sessions row under "row" (None
    before the child's first hook)."""
    try:
        links = [dict(r) for r in conn.execute("SELECT * FROM links WHERE parent_sid=? "
                                               "ORDER BY created_at DESC", (parent_sid,))]
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return []
        raise
    for link in links:
        link["row"] = get(conn, link["child_sid"])
    return links


def chain(conn, sid, cap=CHAIN_MAX):
    """[parent, grandparent, ...] session ids above `sid`, at most `cap`, stopping at a loop."""
    out, seen = [], {sid}
    while len(out) < cap:
        link = get_link(conn, sid)
        if not link or link["parent_sid"] in seen:
            break
        sid = link["parent_sid"]
        seen.add(sid)
        out.append(sid)
    return out


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def move_family(conn, old, new, child=True, parent=True):
    """Inside the caller's transaction: `old`'s link as a child becomes `new`'s (unless `new`
    already has one), and `old`'s children are re-pointed to `new`, each keeping the tag it
    was named with (parent_tag). Reports follow both ways. -> (child link moved, children
    re-pointed). A ledger without the links table has nothing to move."""
    if not old or not new or old == new or not _has_table(conn, "links"):
        return False, 0
    ensure_family(conn)
    moved, kids = False, 0
    if child and conn.execute("SELECT 1 FROM links WHERE child_sid=?", (new,)).fetchone() is None:
        moved = conn.execute("UPDATE links SET child_sid=? WHERE child_sid=?", (new, old)).rowcount == 1
        if moved:
            conn.execute("UPDATE reports SET child_sid=? WHERE child_sid=?", (new, old))
    if parent:
        kids = conn.execute("UPDATE links SET parent_tag=COALESCE(parent_tag, lower(substr(parent_sid, 1, 8))), "
                            "parent_sid=? WHERE parent_sid=?", (new, old)).rowcount
        if kids:
            conn.execute("UPDATE reports SET parent_sid=? WHERE parent_sid=?", (new, old))
    return moved, kids


def carry_family(conn, old, new, now=None):
    """SessionStart(clear) superseded `old` by `new` in one process (/clear, /new): the links
    and reports move with it, in the same transaction. A failure is undone alone (a savepoint)
    and leaves a `carry_failed` event on `new`, so it never costs the hook its event."""
    conn.execute("SAVEPOINT carry_family")
    try:
        move_family(conn, old, new)
    except sqlite3.Error as exc:
        conn.execute("ROLLBACK TO carry_family")
        try:
            add_event(conn, new, "carry_failed", {"from": old, "error": str(exc)[:200]},
                      time.time() if now is None else now)
        except sqlite3.Error:
            pass
    conn.execute("RELEASE carry_family")


def reopen_link(conn, sid):
    """A closed child that starts or takes a prompt again is no longer closed."""
    try:
        conn.execute("UPDATE links SET closed_at=NULL, closed_how=NULL WHERE child_sid=? AND "
                     "closed_at IS NOT NULL", (sid,))
    except sqlite3.OperationalError:
        pass


def set_title_want(conn, child_sid, title):
    ensure_family(conn)
    with tx(conn):
        return conn.execute("UPDATE links SET title_want=?, want_emits=0 WHERE child_sid=?",
                            (title, child_sid)).rowcount


def count_want_emit(conn, child_sid):
    with tx(conn):
        conn.execute("UPDATE links SET want_emits=COALESCE(want_emits, 0)+1 WHERE child_sid=?", (child_sid,))


def cancel_request(conn, rid, why="cancelled: no answer", now=None):
    """Close a request nobody answered. -> None when this cancelled it, else the result the
    daemon wrote first (it finished in the meantime)."""
    now = time.time() if now is None else now
    with tx(conn):
        if conn.execute("UPDATE requests SET done_at=?, result=? WHERE id=? AND done_at IS NULL",
                        (now, why, rid)).rowcount:
            return None
        r = conn.execute("SELECT result FROM requests WHERE id=?", (rid,)).fetchone()
        return (r[0] or "") if r else ""


def set_closed(conn, child_sid, how, now=None):
    now = time.time() if now is None else now
    ensure_family(conn)
    with tx(conn):
        return conn.execute("UPDATE links SET closed_at=?, closed_how=? WHERE child_sid=?",
                            (now, how, child_sid)).rowcount


def add_report(conn, child_sid, parent_sid, kind, text, now=None, dedupe_s=REPORT_DEDUPE_S):
    """-> the new row id, None when the same child sent the same kind and text within
    `dedupe_s` (the SendMessage hook's deny-and-resend calls peer twice for one message)."""
    now = time.time() if now is None else now
    ensure_family(conn)
    with tx(conn):
        if conn.execute("SELECT 1 FROM reports WHERE child_sid=? AND kind=? AND text=? AND ts>=?",
                        (child_sid, kind, text, now - dedupe_s)).fetchone():
            return None
        return conn.execute("INSERT INTO reports(ts, child_sid, parent_sid, kind, text) VALUES (?,?,?,?,?)",
                            (now, child_sid, parent_sid, kind, text)).lastrowid


def report_summary(conn, child_sid):
    """-> (newest report as a dict or None, whether any DONE exists). Nothing without the table."""
    try:
        last = row_dict(conn.execute("SELECT * FROM reports WHERE child_sid=? ORDER BY ts DESC, id DESC "
                                     "LIMIT 1", (child_sid,)).fetchone())
        done = conn.execute("SELECT 1 FROM reports WHERE child_sid=? AND kind='DONE' LIMIT 1",
                            (child_sid,)).fetchone() is not None
    except sqlite3.OperationalError as exc:
        if _no_table(exc):
            return None, False
        raise
    return last, done


def successor(conn, sid, cap=CHAIN_MAX * 4):
    """The live session a /clear (or /new) chain from `sid` leads to: each step is a
    `superseded {"by"}` event whose successor started with SessionStart source clear in that
    same write. `sid` itself when it was not superseded that way, and on a loop."""
    cur, seen = sid, {sid}
    while len(seen) <= cap:
        row = get(conn, cur)
        if not row or row.get("state") != SUPERSEDED:
            return cur
        r = conn.execute("SELECT ts, detail FROM events WHERE session_id=? AND event='superseded' "
                         "ORDER BY id DESC LIMIT 1", (cur,)).fetchone()
        try:
            nxt = json.loads(r["detail"] or "{}").get("by") if r else None
        except ValueError:
            nxt = None
        if not isinstance(nxt, str) or not nxt:
            return cur
        if nxt in seen:
            return sid
        if conn.execute("SELECT 1 FROM events WHERE session_id=? AND event='SessionStart' AND ts=? AND "
                        "detail LIKE '%\"source\":\"clear\"%'", (nxt, r["ts"])).fetchone() is None:
            return cur
        seen.add(nxt)
        cur = nxt
    return cur
