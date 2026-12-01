"""dotclaude#259 + #261: last-used tab order. A tab you used counts at the exact time (a
committed visit or a wake click, written as a `focus` event), turn events as of the start of
their slot; the Working group is out of the order by default; SubagentStop is not activity
and an unpaired one leaves the subagent counter alone; `cc-tabs sort --dry-run` shows the
daemon's order. Fakes only: no iTerm2, no real ledger."""
import os
import re
import time
from unittest import mock

from helpers import REPO, TempEnv, load_daemon, load_path

from ccsessions import activity, config, ledger, procs, tabgroups, tabsort

import test_activity_sort as tas
from test_daemon import FakeApp, FakeSession

D = load_daemon()
T = load_path("cc_tabs_order", os.path.join(REPO, "bin", "cc-tabs"))
arun = tas.arun
SLOT = 600.0


def row(sid, state="idle", **kw):
    d = {"session_id": sid, "state": state}
    d.update(kw)
    return d


def focus_rows(conn, sid=None):
    sql = "SELECT session_id, ts, detail FROM events WHERE event='focus'"
    args = ()
    if sid:
        sql += " AND session_id=?"
        args = (sid,)
    return [tuple(r) for r in conn.execute(sql + " ORDER BY id", args)]


# ------------------------------------------------------------------ the pure order

class Recency(TempEnv):
    def setUp(self):
        super().setUp()
        self.doc = tabgroups.empty()
        self.base = 1000 * SLOT  # a slot start

    def order(self, tab_rows, events, focus=None, work=None, bucket_s=SLOT):
        return tabsort.order(tab_rows, events, self.doc, work or (lambda r: None), bucket_s, focus)

    def test_two_turn_ends_in_one_slot_keep_the_current_order(self):
        tabs = [[row("a")], [row("b")]]
        events = {"a": self.base + 10, "b": self.base + 500}
        self.assertEqual(self.order(tabs, events), [0, 1])

    def test_an_exact_focus_in_that_slot_beats_them(self):
        tabs = [[row("a")], [row("b")], [row("c")]]
        events = {"a": self.base + 10, "b": self.base + 500, "c": self.base + 20}
        # c was used at +30: before b's turn end, but b counts as of the slot start
        self.assertEqual(self.order(tabs, events, focus={"c": self.base + 30}), [2, 0, 1])

    def test_a_turn_in_a_later_slot_beats_an_older_focus(self):
        tabs = [[row("a")], [row("b")]]
        events = {"a": self.base + SLOT + 5, "b": self.base}
        self.assertEqual(self.order(tabs, events, focus={"b": self.base + 500}), [0, 1])

    def test_pinned_and_needs_you_stay_ahead_of_a_focus(self):
        self.doc["sessions"]["p"] = {"group": None, "pinned": True, "at": 0}
        tabs = [[row("f")], [row("w", state="waiting")], [row("p")]]
        events = {"p": 1.0, "w": 1.0, "f": 1.0}
        self.assertEqual(self.order(tabs, events, focus={"f": self.base}), [2, 1, 0])

    def test_recency_source(self):
        self.assertEqual(tabsort.recency([row("a")], {"a": self.base + 7}, {}, SLOT), (self.base, "turn"))
        self.assertEqual(tabsort.recency([row("a")], {"a": self.base + 7}, {"a": self.base + 9}, SLOT),
                         (self.base + 9, "focus"))
        self.assertEqual(tabsort.recency([row("a", started_at=self.base + 3)], {}, {}, SLOT), (self.base, "start"))
        self.assertEqual(tabsort.recency([row("a")], {"a": self.base + 7}, {}, 0), (self.base + 7, "turn"))

    def test_slot_start_is_seconds_not_an_index(self):
        self.assertEqual(tabsort.slot_start(self.base + 599, SLOT), self.base)
        self.assertEqual(tabsort.slot_start(5.5, 0), 5.5)


class WorkingGroup(TempEnv):
    def facts(self, kids=None):
        class F(object):
            def analysis(self, r):
                return {"pending": [], "has_user": True}

            def children(self, r):
                raise AssertionError("the sort never asks for children")
        return F()

    def test_off_by_default_no_tab_is_working(self):
        self.assertIs(config.DEFAULTS["tab_sort_working"], False)
        work = tabsort.work_fn(self.cfg, time.time(), lambda: self.fail("no Facts when off"))
        for r in (row("a", state="busy"), row("b", subagents=2), row("c", last_event="SessionStart")):
            self.assertIsNone(work(r))

    def test_on_a_just_started_or_woken_row_is_never_working(self):
        self.cfg["tab_sort_working"] = True
        work = tabsort.work_fn(self.cfg, time.time(), self.facts)
        self.assertIsNone(work(row("a", state="busy", last_event="SessionStart")))
        self.assertIsNone(work(row("b", state="resuming")))
        self.assertEqual(work(row("c", state="busy", last_event="UserPromptSubmit")), "state=busy")
        self.assertEqual(work(row("d", subagents=1, last_event="Stop")), "subagents=1")

    def test_on_a_child_process_alone_is_not_work(self):
        self.cfg["tab_sort_working"] = True
        tr = self.transcript("e", [])
        work = tabsort.work_fn(self.cfg, time.time(), self.facts)
        self.assertIsNone(work(row("e", last_event="Stop", transcript=tr, pid=5)))

    def test_hibernation_still_sees_children(self):
        r = row("e", last_event="SessionStart", transcript=None, pid=5)
        why = activity.work_reason(r, time.time(), self.cfg, lambda x: {}, lambda x: ["npm"])
        self.assertEqual(why, "running: npm")

    def test_a_bad_bucket_is_the_default_not_an_error(self):
        for raw, want in (("ten", 600.0), ([1], 600.0), (float("nan"), 600.0), (None, 0.0), ("30", 30.0), (0, 0.0)):
            self.assertEqual(tabsort.bucket_s({"tab_sort_bucket_s": raw}), want, raw)
        self.assertEqual(tabsort.bucket_s({}), 600.0)

    def test_flag_words(self):
        for v, want in ((True, True), (False, False), ("true", True), ("off", False), (1, True), (None, False)):
            self.assertEqual(tabsort.flag({"k": v}, "k"), want, v)
        self.assertTrue(tabsort.flag({}, "k", True))


# ------------------------------------------------------------------ the daemon's visits

class VisitBase(tas.SortBase):
    extra_config = dict(tas.SortBase.extra_config, tab_sort_bucket_s=600, tab_sort_quiet_s=3,
                        tab_sort_min_interval_s=2)

    def setUp(self):
        super().setUp()
        # every turn in one old slot: only a focus can change the order
        self.slot = (int(self.t // SLOT) - 2) * SLOT
        for i in range(1, 4):
            self.insert(session_id="s%d" % i, tty="ttys%03d" % i, pid=100 + i, iterm_guid="G%d" % i,
                        last_event_at=self.slot)
            self.event("s%d" % i, self.slot + 10 * (4 - i))  # s1 newest, inside the slot
        self.win = tas.Window("W1", [tas.tab(1), tas.tab(2), tas.tab(3)], current=0)
        self.d = self.daemon([self.win])
        arun(self.d.snapshot())  # fills tty_cache, as the running daemon has
        self.d.clock = lambda: self.now
        self.now = self.t

    def switch(self, n, at):
        """You select tab n at `at` (focus_loop: stamp, then the visit)."""
        self.now = at
        self.win.current_tab = next(t for t in self.win.tabs if t.tab_id == "T%d" % n)
        self.d.stamp_focus("T%d" % n, at)
        return self.d.visit_focus("T%d" % n, at)


class Visits(VisitBase):
    def test_leaving_after_the_dwell_records_one_focus_at_the_leave_time(self):
        self.poll(self.d)
        self.assertEqual(ids(self.win), ["T1", "T2", "T3"])
        self.switch(3, self.t + 1)
        self.assertEqual(self.switch(1, self.t + 6), "dwell")
        self.assertEqual(focus_rows(self.conn), [("s3", self.t + 6, '{"why":"dwell"}')])
        # after the quiet period T3 leads (T1, the current tab, keeps its place)
        self.assertEqual(self.poll(self.d, 10), "sorted")
        self.assertEqual(ids(self.win), ["T1", "T3", "T2"])
        self.win.current_tab = None
        self.d.sort_sig = None
        self.poll(self.d, 20)
        self.assertEqual(ids(self.win)[0], "T3")

    def test_behind_pinned_and_needs_you(self):
        tabgroups.set_pinned(self.cfg, "s1", True)
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET state='waiting' WHERE session_id='s2'")
        self.win.tabs = list(reversed(self.win.tabs))
        self.win.current_tab = None
        self.switch(3, self.t + 1)
        self.switch(2, self.t + 9)
        self.win.current_tab = None
        self.poll(self.d, 20)
        self.assertEqual(ids(self.win), ["T1", "T2", "T3"])

    def test_five_switches_half_a_second_apart_record_and_move_nothing(self):
        self.poll(self.d)
        calls = len(self.win.set_tabs_calls)
        changes = self.conn.total_changes
        top = self.conn.execute("SELECT MAX(id) FROM events").fetchone()[0]
        for k, n in enumerate((2, 3, 2, 3, 1)):
            self.assertIsNone(self.switch(n, self.t + 1 + 0.5 * k))
        self.assertEqual(focus_rows(self.conn), [])
        self.assertEqual(self.conn.total_changes, changes)  # no write at all: no sort wake
        self.assertEqual(self.conn.execute("SELECT MAX(id) FROM events").fetchone()[0], top)
        # back on the tab it started on: nothing a sort reads has changed, or it is quiet
        self.assertIn(self.poll(self.d, 4), ("unchanged", "quiet"))
        self.poll(self.d, 10)
        self.assertEqual(len(self.win.set_tabs_calls), calls)
        self.assertEqual(ids(self.win), ["T1", "T2", "T3"])

    def test_a_prompt_during_a_short_visit_counts(self):
        self.switch(3, self.t + 1)
        with ledger.tx(self.conn):
            ledger.add_event(self.conn, "s3", "UserPromptSubmit", None, self.t + 1.5)
        self.assertEqual(self.switch(1, self.t + 2), "prompt")
        self.assertEqual(focus_rows(self.conn), [("s3", self.t + 2, '{"why":"prompt"}')])

    def test_a_prompt_before_the_visit_does_not(self):
        with ledger.tx(self.conn):
            ledger.add_event(self.conn, "s3", "UserPromptSubmit", None, self.t)
        self.switch(3, self.t + 1)
        self.assertIsNone(self.switch(1, self.t + 2))
        self.assertEqual(focus_rows(self.conn), [])

    def test_dwell_zero_counts_every_focus_and_negative_none(self):
        self.cfg["tab_sort_focus_dwell_s"] = 0
        self.switch(3, self.t + 1)
        self.assertEqual(self.switch(2, self.t + 1.1), "dwell")
        self.cfg["tab_sort_focus_dwell_s"] = -1
        self.assertIsNone(self.switch(1, self.t + 60))
        self.assertEqual([r[0] for r in focus_rows(self.conn)], ["s3"])

    def test_the_same_tab_again_is_one_visit(self):
        self.switch(3, self.t + 1)
        self.assertIsNone(self.d.visit_focus("T3", self.t + 10))
        self.assertEqual(self.d.visit[1], self.t + 1)

    def test_a_pane_or_window_change_names_the_tab_through_its_session(self):
        s3 = self.win.tabs[2].sessions[0]
        self.assertEqual(self.d.track_visit(None, s3, self.t + 1), "T3")
        self.assertEqual(self.d.visit[0], "T3")
        self.assertEqual(self.d.track_visit(None, self.win.tabs[0].sessions[0], self.t + 5), "T1")
        self.assertEqual([r[0] for r in focus_rows(self.conn)], ["s3"])

    def test_dwell_counts_from_when_the_focus_handler_returned(self):
        self.switch(3, self.t + 1)
        self.d.visit_settled("T3", self.t + 6)  # the handler (a tty walk, a wake) took 5 s
        self.assertIsNone(self.switch(1, self.t + 7))
        self.assertEqual(focus_rows(self.conn), [])
        self.d.visit_settled("T1", self.t + 7)
        self.assertEqual(self.switch(2, self.t + 10), "dwell")

    def test_a_same_tab_event_does_not_restart_the_visit(self):
        def event(tab_id, session, at):  # what focus_loop does around its handler
            v = self.d.track_visit(tab_id, session, at)
            if v is not None:
                self.d.visit_settled(v, at)
            return v
        self.assertEqual(event("T3", None, self.t + 1), "T3")
        # 10 min later a pane click or the window becoming key, on the same tab
        self.assertIsNone(event(None, self.win.tabs[2].sessions[0], self.t + 601))
        self.assertIsNone(event("T3", None, self.t + 601.5))
        self.assertEqual(self.d.visit[1], self.t + 1)
        event("T1", None, self.t + 602)
        self.assertEqual(focus_rows(self.conn), [("s3", self.t + 602, '{"why":"dwell"}')])

    def test_a_prompt_during_a_slow_handler_still_counts(self):
        self.switch(3, self.t + 1)
        with ledger.tx(self.conn):
            ledger.add_event(self.conn, "s3", "UserPromptSubmit", None, self.t + 2)
        self.d.visit_settled("T3", self.t + 6)
        self.assertEqual(self.switch(1, self.t + 7), "prompt")

    def test_a_settle_for_a_tab_already_left_changes_nothing(self):
        self.switch(3, self.t + 1)
        self.switch(2, self.t + 2)
        self.d.visit_settled("T3", self.t + 50)
        self.assertEqual(self.d.visit[:2], ("T2", self.t + 2))

    def test_a_tab_not_in_the_model_yet_is_resolved_when_left(self):
        t4 = tas.Tab("T4", [tas.Session("G3", "ttys003")])
        self.assertIsNone(self.d.visit_focus("T4", self.t + 1))  # iTerm2 has not shown it yet
        self.assertEqual(self.d.visit[0], "T4")
        self.assertIsNone(self.d.visit[2])
        self.win.tabs.append(t4)
        self.assertEqual(self.d.visit_focus("T1", self.t + 9), "dwell")
        self.assertEqual([r[0] for r in focus_rows(self.conn)], ["s3"])

    def test_a_split_tab_records_each_pane_session(self):
        split = tas.Tab("T9", [tas.Session("G1", "ttys001"), tas.Session("G2", "ttys002")])
        self.win.tabs = [split, tas.tab(3)]
        arun(self.d.snapshot())
        self.d.visit_focus("T9", self.t)
        self.d.visit_focus("T3", self.t + 5)
        self.assertEqual(sorted(r[0] for r in focus_rows(self.conn)), ["s1", "s2"])

    def test_a_tracking_bug_never_stops_the_focus_handler(self):
        with mock.patch.object(self.d, "visit_focus", side_effect=RuntimeError("bug")), \
                self.assertLogs("cc-sessions", "ERROR"):
            self.assertIsNone(self.d.track_visit("T1", None, self.t))


def ids(w):
    return [t.tab_id for t in w.tabs]


# ------------------------------------------------------------------ the wake click

class WakeClick(TempEnv):
    def daemon(self):
        d = D.Daemon(self.cfg, self.conn, FakeApp([]), None, False)

        async def ident(r):
            return procs.GONE
        d.identity = ident
        return d

    def hibernated(self, sid="hib"):
        self.insert(session_id=sid, tty="ttys002", state="hibernated", iterm_guid="G2",
                    evicted_at=time.time() - 600, pid=222, cwd="/w/x", title="T")

    def test_a_wake_click_records_a_focus_at_once(self):
        self.hibernated()
        before = time.time()
        arun(self.daemon().on_focus(FakeSession("G2", "ttys002")))
        rows = focus_rows(self.conn, "hib")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][2], '{"why":"wake"}')
        r = ledger.get(self.conn, "hib")
        self.assertGreaterEqual(rows[0][1], before)
        self.assertEqual(rows[0][1], r["state_since"])  # the click's own `now`

    def test_a_failing_focus_write_never_stops_the_resume(self):
        import sqlite3
        self.hibernated()
        s = FakeSession("G2", "ttys002")
        with mock.patch.object(ledger, "add_focus", side_effect=sqlite3.OperationalError("database is locked")), \
                self.assertLogs("cc-sessions", "WARNING") as logs:
            arun(self.daemon().on_focus(s))
        self.assertEqual(len(s.sent), 1)  # the resume command was typed
        self.assertEqual(ledger.state_of(self.conn, "hib"), "resuming")
        self.assertTrue(any("could not record the wake" in m for m in logs.output), logs.output)

    def test_not_with_wake_counts_off(self):
        self.cfg["tab_sort_wake_counts"] = False
        self.hibernated()
        arun(self.daemon().on_focus(FakeSession("G2", "ttys002")))
        self.assertEqual(ledger.state_of(self.conn, "hib"), "resuming")
        self.assertEqual(focus_rows(self.conn), [])

    def test_a_live_focus_writes_no_focus_event(self):
        self.insert(session_id="live", tty="ttys002", pid=222, pid_start=1)
        d = self.daemon()

        async def alive(r):
            return procs.ALIVE
        d.identity = alive
        arun(d.on_focus(FakeSession("G2", "ttys002")))
        self.assertEqual(focus_rows(self.conn), [])


class WakeBurst(tas.SortBase):
    """26 tabs woken in 16 s on 12-01: each landed in Working 1-5 s after its SessionStart
    (startup children) and fell back out. Now they land at the front in reverse click order
    and stay there."""
    extra_config = dict(tas.SortBase.extra_config, tab_sort_bucket_s=600)

    def setUp(self):
        super().setUp()
        old = (int(self.t // SLOT) - 3) * SLOT
        for i in range(1, 5):
            self.insert(session_id="s%d" % i, tty="ttys%03d" % i, pid=100 + i, last_event_at=old)
            self.event("s%d" % i, old + 5 * i)  # s4 newest turn
        # s1 and s2 just woke: SessionStart, startup children, focus at each click
        with ledger.tx(self.conn):
            for sid, at in (("s1", self.t - 20), ("s2", self.t - 19)):
                self.conn.execute("UPDATE sessions SET last_event='SessionStart', last_event_at=? "
                                  "WHERE session_id=?", (at + 3, sid))
                ledger.add_event(self.conn, sid, "SessionStart", {"source": "resume"}, at + 3)
        ledger.add_focus(self.conn, ["s1"], self.t - 20, "wake")
        ledger.add_focus(self.conn, ["s2"], self.t - 19, "wake")
        tas.FakeFacts.kids = {"s1": ["npm exec mcp"], "s2": ["node"], "s3": ["rg"]}

    def test_default_no_working_group_reverse_click_order(self):
        w = tas.Window("W1", [tas.tab(n) for n in (1, 2, 3, 4)])
        self.poll(self.daemon([w]))
        self.assertEqual(ids(w), ["T2", "T1", "T3", "T4"])

    def test_working_on_a_just_woken_row_is_not_working(self):
        self.cfg["tab_sort_working"] = True
        w = tas.Window("W1", [tas.tab(n) for n in (1, 2, 3, 4)])
        self.poll(self.daemon([w]))
        self.assertEqual(ids(w), ["T2", "T1", "T3", "T4"])


# ------------------------------------------------------------------ subagents

class Subagents(TempEnv):
    def ev(self, event, now, **payload):
        payload.setdefault("session_id", "s")
        return ledger.apply_event(self.conn, event, payload, None, now=now)

    def test_subagent_stop_is_not_activity(self):
        self.ev("Stop", 100.0)
        self.ev("SubagentStop", 900.0)
        self.assertEqual(activity.newest_events(self.conn)["s"], 100.0)

    def stop_details(self):
        return [r[0] for r in self.conn.execute("SELECT detail FROM events WHERE event='SubagentStop' ORDER BY id")]

    def test_an_unpaired_stop_is_marked_and_still_decrements(self):
        self.ev("SubagentStart", 1.0, agent_id="a1")
        r = self.ev("SubagentStop", 2.0, agent_id="away-summary")
        self.assertEqual(r["subagents"], 0)
        self.assertEqual(self.stop_details(), ['{"agent_id":"away-summary","unpaired":1}'])
        self.assertEqual(self.ev("SubagentStop", 3.0, agent_id="a1")["subagents"], 0)
        self.assertEqual(self.stop_details()[1], '{"agent_id":"a1"}')

    def test_a_start_from_before_the_upgrade_does_not_leak(self):
        # old code recorded start A with no id; new start B; both stop: nothing runs
        ledger.apply_event(self.conn, "SubagentStart", {"session_id": "s"}, None, now=1.0)
        self.ev("SubagentStart", 2.0, agent_id="B")
        self.assertEqual(self.ev("SubagentStop", 3.0, agent_id="A")["subagents"], 1)
        self.assertEqual(self.ev("SubagentStop", 4.0, agent_id="B")["subagents"], 0)

    def test_a_subagent_that_died_on_an_api_error_is_mopped_up(self):
        # StopFailure inside the subagent and no SubagentStop for it: the next unpaired stop
        # (any query with an agent id) takes the leaked +1 off
        self.ev("SubagentStart", 1.0, agent_id="dead")
        self.ev("StopFailure", 2.0, agent_id="dead", error="server_error")
        self.assertEqual(ledger.get(self.conn, "s")["subagents"], 1)
        self.assertEqual(self.ev("SubagentStop", 3.0, agent_id="away-summary")["subagents"], 0)

    def test_the_counter_never_goes_negative(self):
        for k in range(3):
            self.assertEqual(self.ev("SubagentStop", 1.0 + k)["subagents"], 0)
        self.ev("SubagentStart", 5.0, agent_id="a1")
        for k in range(3):
            self.assertEqual(self.ev("SubagentStop", 6.0 + k, agent_id="a1")["subagents"], 0)

    def test_without_agent_ids_a_stop_counts_as_before(self):
        self.ev("SubagentStart", 1.0)
        self.assertEqual(self.ev("SubagentStop", 2.0, agent_id="x")["subagents"], 0)
        self.ev("SubagentStart", 3.0)
        self.assertEqual(self.ev("SubagentStop", 4.0)["subagents"], 0)


# ------------------------------------------------------------------ focus rows are inert

class FocusIsInert(TempEnv):
    def test_no_hook_reader_sees_a_focus_row(self):
        now = time.time()
        ledger.apply_event(self.conn, "UserPromptSubmit", {"session_id": "s"}, None, now=now - 10)
        ledger.apply_event(self.conn, "StopFailure", {"session_id": "s", "error": "rate_limit"}, None, now=now - 5)
        before = ledger.get(self.conn, "s")
        self.assertTrue(ledger.limit_hold(self.conn, "s", now))
        ledger.add_focus(self.conn, ["s"], now - 1, "dwell")
        # the usage-limit hold still reads the StopFailure as the newest turn boundary
        self.assertTrue(ledger.limit_hold(self.conn, "s", now))
        # no state, last_event or last_event_at change: an eviction's compare-and-set holds
        self.assertEqual(ledger.get(self.conn, "s"), before)
        self.assertEqual(activity.newest_events(self.conn)["s"], now - 5)
        self.assertEqual(activity.activity_times(self.conn, self.cfg, [before])["s"], now - 5)
        self.assertEqual(activity.focus_times(self.conn), {"s": now - 1})
        # an idle_prompt still sees the hold, so the session stays busy
        r = ledger.apply_event(self.conn, "Notification", {"session_id": "s", "notification_type": "idle_prompt"},
                               None, now=now)
        self.assertEqual(r["state"], "busy")

    def test_guard_reason_is_unchanged(self):
        now = time.time()
        r = self.insert(session_id="g", tty="ttys001", state="idle", state_since=now - 7200, last_focus_at=None)
        fs = {"tty_guid": {"ttys001": "G1"}, "visible_ttys": set()}

        def guard():
            return D.guard_reason(ledger.get(self.conn, "g"), now=now, cfg=self.cfg, focus_state=fs,
                                  pending_fn=lambda x: {"pending": [], "has_user": True},
                                  children_fn=lambda x: [], identity_fn=lambda x: None,
                                  activity_fn=lambda x: now - 7200, evictions_today={}, hook_failed=set())
        want = guard()
        ledger.add_focus(self.conn, [r["session_id"]], now - 1, "dwell")
        self.assertEqual(guard(), want)

    def test_pruned_like_any_event(self):
        ledger.add_focus(self.conn, ["s"], 1.0, "dwell")
        ledger.prune(self.conn, now=ledger.EVENTS_KEEP_S + 10.0)
        self.assertEqual(focus_rows(self.conn), [])


# ------------------------------------------------------------------ dry run == daemon

class DryRunMatchesTheDaemon(tas.SortBase):
    extra_config = dict(tas.SortBase.extra_config, tab_sort_bucket_s=600)

    def setUp(self):
        super().setUp()
        p = mock.patch.object(procs, "identity_probe", lambda pid, start, **kw: procs.ALIVE)
        p.start()
        self.addCleanup(p.stop)
        slot = (int(self.t // SLOT) - 2) * SLOT
        turns = {"s1": slot - 900, "s2": slot + 30, "s3": slot + 500, "s4": slot + 5, "s5": slot - 2000}
        for i in range(1, 6):
            sid = "s%d" % i
            self.insert(session_id=sid, tty="ttys%03d" % i, pid=100 + i, pid_start=1, title=sid,
                        last_event_at=slot)
            self.event(sid, turns[sid])
        ledger.add_focus(self.conn, ["s5"], slot + 40, "dwell")
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET state='waiting' WHERE session_id='s1'")

    def dry_order(self, current):
        w = tas.Window("WD", [tas.tab(n) for n in range(1, 7)], current=current)
        lines = []
        arun(T.sort_window(self.cfg, self.conn, w, tabgroups.load(self.cfg), True, lines.append))
        got = []
        for line in lines:
            m = re.search(r"\b(s\d)\b", line)
            got.append("T%s" % m.group(1)[1:] if m else "T6")
        return got, lines

    def test_the_same_order_with_and_without_a_current_tab(self):
        for current in (None, 2):
            w = tas.Window("W1", [tas.tab(n) for n in range(1, 7)], current=current)
            self.poll(self.daemon([w]))
            got, lines = self.dry_order(current)
            self.assertEqual(got, ids(w), (current, lines))
        self.assertEqual(ids(w), ["T1", "T5", "T3", "T2", "T4", "T6"])

    def test_the_dry_run_prints_group_and_source(self):
        _, lines = self.dry_order(None)
        self.assertIn("needs you", lines[0])
        self.assertIn("focus ", lines[1])
        self.assertIn("rest", lines[1])
        self.assertIn("turn ", lines[2])
        self.assertTrue(lines[-1].rstrip().endswith("(no session)"), lines[-1])
        _, lines = self.dry_order(2)
        self.assertIn("(current, held)", lines[2])

    def test_a_non_numeric_bucket_does_not_break_cc_tabs_sort(self):
        self.cfg["tab_sort_bucket_s"] = "ten minutes"
        got, lines = self.dry_order(None)
        self.assertEqual(got, ["T1", "T5", "T2", "T3", "T4", "T6"], lines)
