"""`cc-sessions holds <path>`: does any session still need this directory?

Exit 0 = held, 1 = nobody holds it, 2 = ledger unreadable. Callers (a worktree sweeper)
must treat every exit other than 1 as "held".

A row matches W when its cwd or launch_cwd (both realpath'd) equals W or lies under
W + "/". A session in a PARENT of W does not hold W.
"""
import glob
import json
import os
import re
import time

from . import PARKED_STATES, config, procs
from .ledger import LedgerError, all_rows, connect

HELD, FREE, UNREADABLE = 0, 1, 2
GUIDS_TTL_S = 600


def encode_project_dir(path):
    return re.sub(r"[^a-zA-Z0-9]", "-", path)


def path_matches(row_path, w):
    if not row_path:
        return False
    rp = os.path.realpath(row_path)
    return rp == w or rp.startswith(w.rstrip("/") + "/")


def row_holds(row, now, cfg, alive_fn, guids_fn=lambda: None):
    """Reason string when this row holds its cwd, else None.

    A parked session whose iTerm2 tab still exists holds with no expiry: that tab will
    resume here whenever it is clicked, however long it sat. When iTerm2 cannot be asked
    (guids_fn() is None) a parked row with a known tab holds too (fail closed). Only a
    parked row whose tab is gone (or never recorded) falls back to hibernate_keep_days.
    """
    keep_s = float(cfg["hibernate_keep_days"]) * 86400
    age_s = float(cfg["session_age_days"]) * 86400
    if row.get("ended_at") is None and alive_fn(row):
        return "live session %s" % row["session_id"][:8]
    if row.get("state") in PARKED_STATES:
        ev = row.get("evicted_at")
        if ev is None or now - ev <= keep_s:
            return "hibernated session %s" % row["session_id"][:8]
        guid = row.get("iterm_guid")
        if guid:
            live = guids_fn()
            if live is None:
                return "hibernated session %s, iTerm2 tabs unreadable (fail closed)" % row["session_id"][:8]
            if guid in live:
                return "hibernated session %s, its tab is still open" % row["session_id"][:8]
    le = row.get("last_event_at")
    if le is not None and now - le <= age_s:
        return "session %s active within %sd" % (row["session_id"][:8], cfg["session_age_days"])
    return None


def transcript_recent(path, cfg, now):
    age_s = float(cfg["session_age_days"]) * 86400
    projects = cfg.path("claude_projects")
    for p in {os.path.abspath(path), os.path.realpath(path)}:
        for t in glob.glob(os.path.join(projects, encode_project_dir(p), "*.jsonl")):
            try:
                if now - os.path.getmtime(t) <= age_s:
                    return "transcript active within %sd" % cfg["session_age_days"]
            except OSError:
                continue
    return None


ROW_TIMES = ("evicted_at", "restored_at", "last_focus_at", "resumed_at", "state_since", "last_event_at")


def cached_guids(cfg, now, ask, instance_fn, not_before=0.0):
    """The open-tab GUIDs, asked at most once per GUIDS_TTL_S across `holds` runs.

    Asking iTerm2 takes seconds with a few hundred tabs, and a sweeper runs `holds` once per
    worktree. A stored list answers only when it is newer than `not_before`, the last change of
    any row it is asked about: restore binds a long parked row to a brand-new tab, and a list
    from before that would call its worktree free. A list that is a few minutes old can still
    name a tab that has closed since, which only holds a little longer.

    The list belongs to one iTerm2 process, and is not stored in that process's first
    GUIDS_TTL_S, while its windows may still be coming back. None ("cannot ask") and an empty
    list are never stored; any trouble with the file falls back to asking.
    """
    inst = instance_fn()
    if not inst:
        return ask()
    f = os.path.join(config.db_dir(cfg), "cc-sessions-open-tabs.json")
    try:
        with open(f) as fh:
            d = json.load(fh)
        guids = d["guids"]
        if d["iterm"] == inst and 0 <= now - d["at"] <= GUIDS_TTL_S and d["at"] > not_before \
                and isinstance(guids, list) and guids:
            return set(guids)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    live = ask()
    if live and now - inst["start"] > GUIDS_TTL_S and instance_fn() == inst:
        tmp = "%s.%d" % (f, os.getpid())
        try:
            with open(tmp, "w") as fh:
                json.dump({"at": now, "iterm": inst, "guids": sorted(live)}, fh)
            os.replace(tmp, f)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return live


def holds(path, cfg, now=None, alive_fn=None, guids_fn=None):
    """(code, reason)."""
    now = time.time() if now is None else now
    w = os.path.realpath(path)
    try:
        conn = connect(cfg.path("db"), readonly=True)
        rows = all_rows(conn)
        conn.close()
    except (LedgerError, Exception) as exc:
        return UNREADABLE, "ledger unreadable: %s" % exc
    rows = [r for r in rows if path_matches(r.get("cwd"), w) or path_matches(r.get("launch_cwd"), w)]
    changed = max([r.get(k) or 0.0 for r in rows for k in ROW_TIMES], default=0.0)
    if alive_fn is None:
        alive_fn = lambda r: procs.identity_alive(r.get("pid"), r.get("pid_start"))
    if guids_fn is None:
        from .restore import iterm_guids
        from .tabs import iterm_instance
        guids_fn = lambda: cached_guids(cfg, now, iterm_guids, iterm_instance, changed)
    cache = []

    def guids_once():
        if not cache:
            cache.append(guids_fn())
        return cache[0]

    for r in rows:
        why = row_holds(r, now, cfg, alive_fn, guids_once)
        if why:
            return HELD, why
    why = transcript_recent(path, cfg, now)
    if why:
        return HELD, why
    return FREE, "no session holds %s" % w
