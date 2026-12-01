"""Automatic tab order: the policy of the daemon's tab_sort pass and of `cc-tabs sort`.

The order: pinned, needs you, then every other Claude tab by recency (a group's members
together), then non-Claude tabs as they were. A Working group between needs you and the rest
only with tab_sort_working (work_fn). Recency is the newer of two times: when you last used
the tab (a committed focus, ledger.FOCUS_EVENT, exact) and its newest turn event floored to
the START of its tab_sort_bucket_s slot. Both are seconds on one scale, so a tab you used
lands first and stays ahead of turn ends in the same slot, while Claude finishing turns moves
a tab at most once per slot: the bar never dances on every hook event. Ties keep the current
order (both sorts are stable). Pure: callers do the iTerm2 I/O and the SQLite reads."""
from . import PARKED_STATES, activity, tabgroups

TRUE_WORDS = ("1", "true", "yes", "on")
BUCKET_DEFAULT_S = 600


def flag(cfg, key, default=False):
    """A boolean config knob: JSON true/false, or a word; anything else is `default`."""
    v = cfg.get(key, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in TRUE_WORDS
    return default


def bucket_s(cfg):
    """tab_sort_bucket_s as seconds; anything that is not a number is the default (600), as
    the daemon's other knobs, so a bad value never stops the sort or `cc-tabs sort`."""
    raw = cfg.get("tab_sort_bucket_s", BUCKET_DEFAULT_S)
    try:
        v = float(raw if raw is not None else 0)
        if v != v:
            raise ValueError(raw)
    except (TypeError, ValueError):
        return float(BUCKET_DEFAULT_S)
    return v


def slot_start(ts, bucket_s):
    """`ts` floored to the start of its bucket_s slot; bucket_s <= 0 keeps it raw."""
    if bucket_s <= 0:
        return ts
    return float(int(ts // bucket_s) * bucket_s)


def recency(rows, events, focus, bucket_s):
    """One tab's (recency, source): the newest over its panes' sessions of the exact focus
    time ("focus") and the turn time floored to its slot ("turn"; "start" when the session
    has no turn on record and its start time stands in). A focus wins a tie: it is exact."""
    best, src = 0.0, None
    for r in rows:
        sid = r["session_id"]
        turn = slot_start(activity.activity_time(r, events) or 0, bucket_s)
        if turn > best or src is None:
            best, src = turn, "turn" if events.get(sid) else "start"
        f = (focus or {}).get(sid) or 0
        if f and f >= best:
            best, src = f, "focus"
    return best, src


def infos(tab_rows, events, doc, work_fn, bucket_s, focus=None):
    """activity.tab_info for every tab (one list of ledger rows per tab, in current tab
    order), with "activity" replaced by recency and "source" saying where it came from."""
    out = []
    for rows in tab_rows:
        info = activity.tab_info(rows, events, lambda s: tabgroups.group_of(doc, s),
                                 lambda s: tabgroups.is_pinned(doc, s), work_fn)
        info["activity"], info["source"] = recency(rows, events, focus, bucket_s) if rows else (0, None)
        out.append(info)
    return out


def order(tab_rows, events, doc, work_fn, bucket_s, focus=None):
    """Indexes of `tab_rows` in the order the window should show. The identity order means
    nothing to move."""
    return activity.sort_order(infos(tab_rows, events, doc, work_fn, bucket_s, focus))


def work_fn(cfg, now, facts_fn):
    """The Working group's test, the same in the daemon and in `cc-tabs sort`. Off (the
    default, tab_sort_working false): no tab is Working, so a turn starting or a startup
    child never moves a tab in and out of a group. On: activity.work_reason minus its
    child-process fallback (a stuck shell kept tabs there for days), never a parked row, and
    never a row whose newest event is SessionStart (just started or woken). Hibernation's own
    guard_reason is not this function and still sees children. facts_fn builds the Facts
    (transcripts) on first use only, so the default never reads a transcript for it."""
    if not flag(cfg, "tab_sort_working"):
        return lambda row: None
    made = []

    def analysis(row):
        if not made:
            made.append(facts_fn())
        return made[0].analysis(row)

    def work(row):
        if row.get("state") in PARKED_STATES or row.get("last_event") == "SessionStart":
            return None
        return activity.work_reason(row, now, cfg, analysis, lambda r: [])
    return work


def window_plans(cfg, window_tab_rows, events, focus, doc, now, facts_fn):
    """Every window's (order, infos): the blocking half of a sort (transcripts for sessions
    with no turn event left), executor-safe, no SQLite. `events` (activity.newest_events)
    is filled in place from transcripts; `focus` is activity.focus_times."""
    rows = [r for trs in window_tab_rows for tab in trs for r in tab]
    activity.fill_transcript_activity(cfg, rows, events)
    work = work_fn(cfg, now, facts_fn)
    slot_s = bucket_s(cfg)
    out = []
    for trs in window_tab_rows:
        tab_infos = infos(trs, events, doc, work, slot_s, focus)
        out.append((activity.sort_order(tab_infos), tab_infos))
    return out


def hold_current(order, current):
    """`order` with the tab at index `current` put back at its own position, the others in
    policy order around it: the tab you are on never moves. current None = no hold."""
    if current is None or current not in order:
        return list(order)
    rest = [i for i in order if i != current]
    pos = min(current, len(rest))
    return rest[:pos] + [current] + rest[pos:]
