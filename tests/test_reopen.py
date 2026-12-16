"""Ended rows a resume claimed whose SessionStart never reached the ledger (2026-12-16: two
sessions restored during a daemon restart stayed ended for 85 minutes while they ran): the
daemon's reconcile_reopened moves them back to idle. Fakes only: no ps, no iTerm2."""
import asyncio
import json
import time
from unittest import mock

from helpers import TempEnv, load_daemon

from ccsessions import ledger, procs

D = load_daemon()

SID = "11111111-2222-3333-4444-555555555555"


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class App(object):
    terminal_windows = []

    def get_session_by_id(self, guid):
        return None


class Reopen(TempEnv):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.probes = {}
        self.infos = {}
        p = mock.patch.object(D, "probe_rows", lambda rows: {r["session_id"]: self.probes.get(r["session_id"], procs.UNKNOWN)
                                                              for r in rows})
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(procs, "proc_info", lambda pid: self.infos.get(pid))
        q.start()
        self.addCleanup(q.stop)

    def ended(self, sid=SID, pid=4000, ended_ago=600, resume_ago=300, alive=True, reason="other",
              state="ended", command=None, **kw):
        r = self.insert(session_id=sid, state=state, state_since=self.now - ended_ago,
                        ended_at=self.now - ended_ago, end_reason=reason, pid=pid, pid_start=1000,
                        tty="ttys001", last_event="SessionEnd", last_event_at=self.now - ended_ago,
                        subagents=2, held_state="busy", **kw)
        if resume_ago is not None:
            self.event(sid, "resuming", resume_ago, {"pid": pid})
        if alive:
            self.probes[sid] = procs.ALIVE
            self.infos[pid] = {"pid_start": 1000, "tty": "ttys009",
                               "command": command or "claude --resume %s" % sid}
        return r

    def event(self, sid, event, ago, detail=None):
        with ledger.tx(self.conn):
            ledger.add_event(self.conn, sid, event, detail, self.now - ago)

    def daemon(self, dry_run=False):
        return D.Daemon(self.cfg, self.conn, App(), None, dry_run)

    def reconcile(self, now=None, dry_run=False):
        d = self.daemon(dry_run)
        return d, arun(d.reconcile_reopened(self.now if now is None else now))

    def events(self, sid=SID):
        return [e[0] for e in self.conn.execute("SELECT event FROM events WHERE session_id=? ORDER BY id",
                                                (sid,))]

    def test_a_resumed_live_process_reopens_its_row(self):
        self.ended()
        with self.assertLogs("cc-sessions", "INFO") as logs:
            _, got = self.reconcile()
        self.assertEqual(got, [SID])
        r = ledger.get(self.conn, SID)
        self.assertEqual((r["state"], r["ended_at"], r["end_reason"], r["held_state"]), ("idle", None, None, None))
        self.assertEqual((r["tty"], r["interactive"], r["subagents"]), ("ttys009", 1, 0))
        self.assertEqual((r["state_since"], r["resumed_at"]), (self.now, self.now))
        self.assertEqual(self.events(), ["resuming", "reopened"])
        self.assertTrue(any("reconcile %s: resumed process 4000 alive, ended -> idle" % SID[:8] in m
                            for m in logs.output))
        self.assertEqual(self.reopened_detail(), {"pid": 4000, "state": "idle"})

    def test_a_headless_command_is_recorded_non_interactive(self):
        self.ended(command="claude -p --resume %s" % SID)
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.get(self.conn, SID)["interactive"], 0)

    def test_rows_that_must_stay_ended(self):
        self.ended("superseded-reason", pid=4001, reason="superseded")
        self.ended("superseded-state", pid=4002, state="superseded")
        self.ended("started", pid=4003)
        self.event("started", "SessionStart", 200)
        self.ended("young", pid=4004, resume_ago=10)
        self.ended("gone", pid=4005)
        self.probes["gone"] = procs.GONE
        self.ended("unknown", pid=4006)
        self.probes["unknown"] = procs.UNKNOWN
        self.ended("othercmd", pid=4007, command="claude --resume someone-else")
        self.ended("prefix", pid=4008, command="claude --resume prefix-and-more")
        self.ended("old", pid=4009, ended_ago=90000, resume_ago=89000)
        self.ended("noresume", pid=4010, resume_ago=None)
        self.ended("before", pid=4011, ended_ago=600, resume_ago=900)
        self.ended("nopid", pid=4012)
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET pid_start=NULL WHERE session_id='nopid'")
        self.ended("hibernated", pid=4013, state="hibernated")
        self.ended("evicting", pid=4014, state="evicting")
        self.ended("resuming", pid=4015, state="resuming")
        self.ended("same-ts", pid=4016)
        self.event("same-ts", "SessionStart", 300)  # the same instant as the claim: it landed
        self.ended("newer-claim", pid=4017)
        self.event("newer-claim", "resuming", 2)  # the newest claim decides the min age
        cands = sorted(r["session_id"] for r in ledger.reopen_candidates(self.conn, self.now, 30, 86400))
        self.assertEqual(cands, ["gone", "othercmd", "prefix", "unknown"])
        _, got = self.reconcile()
        self.assertEqual(got, [])
        for sid in ("superseded-reason", "superseded-state", "started", "young", "gone", "unknown",
                    "othercmd", "prefix", "old", "noresume", "before", "nopid", "hibernated", "evicting",
                    "resuming", "same-ts", "newer-claim"):
            self.assertIsNotNone(ledger.get(self.conn, sid)["ended_at"], sid)
            self.assertNotIn("reopened", self.events(sid), sid)

    def test_candidates(self):
        self.ended()
        self.ended("started", pid=4003)
        self.event("started", "SessionStart", 200)
        self.ended("restarted-earlier", pid=4004)
        self.event("restarted-earlier", "SessionStart", 400)  # before the resume claim: still a candidate
        got = sorted(r["session_id"] for r in ledger.reopen_candidates(self.conn, self.now, 30, 86400))
        self.assertEqual(got, sorted([SID, "restarted-earlier"]))

    def test_the_newest_claim_reopens_once_it_is_old_enough(self):
        self.ended()
        self.event(SID, "resuming", 2)
        self.assertEqual(self.reconcile()[1], [])
        self.assertEqual(self.reconcile(now=self.now + 60)[1], [SID])

    def test_a_session_start_after_an_older_claim_still_counts_for_the_newest(self):
        self.ended()
        self.event(SID, "SessionStart", 200)
        self.event(SID, "resuming", 100)  # a second claim after that SessionStart, none since
        got = [r["session_id"] for r in ledger.reopen_candidates(self.conn, self.now, 30, 86400)]
        self.assertEqual(got, [SID])

    def test_max_age_bounds_the_claim_not_the_end(self):
        self.ended(ended_ago=3 * 86400, resume_ago=300)  # off for days, then restored
        self.ended("stale-claim", pid=4001, ended_ago=3 * 86400, resume_ago=86400 + 60)
        got = [r["session_id"] for r in ledger.reopen_candidates(self.conn, self.now, 30, 86400)]
        self.assertEqual(got, [SID])
        self.assertEqual(self.reconcile()[1], [SID])

    def real_resume(self, *after):
        """SessionStart, SessionEnd(other), then cc-resume's claim and the hooks in `after`
        through the real ledger paths, with no SessionStart for the resume."""
        proc = {"pid": 4000, "pid_start": 1000, "tty": "ttys009", "interactive": True}
        ledger.apply_event(self.conn, "SessionStart", {"session_id": SID, "source": "startup"}, proc,
                           self.now - 3600)
        ledger.apply_event(self.conn, "SessionEnd", {"session_id": SID, "reason": "other"}, proc,
                           self.now - 600)
        ledger.claim_resume(self.conn, SID, 4000, 1000, self.now - 300)
        for i, (event, payload) in enumerate(after):
            ledger.apply_event(self.conn, event, dict(payload, session_id=SID), proc, self.now - 290 + i)
        self.probes[SID] = procs.ALIVE
        self.infos[4000] = {"pid_start": 1000, "tty": "ttys009", "command": "claude --resume %s" % SID}
        return ledger.get(self.conn, SID)

    def test_a_prompt_before_the_pass_keeps_its_busy_state(self):
        before = self.real_resume(("UserPromptSubmit", {}))
        self.assertEqual(before["state"], "busy")
        self.assertIsNotNone(before["ended_at"])
        with self.assertLogs("cc-sessions", "INFO") as logs:
            self.assertEqual(self.reconcile()[1], [SID])
        r = ledger.get(self.conn, SID)
        self.assertEqual((r["state"], r["ended_at"], r["end_reason"]), ("busy", None, None))
        self.assertEqual(r["state_since"], before["state_since"])
        self.assertEqual(r["resumed_at"], self.now)  # the resume cooldown applies to a kept state too
        self.assertTrue(any("alive, ended -> busy" in m for m in logs.output))
        self.assertEqual(self.reopened_detail(), {"pid": 4000, "state": "busy"})

    def reopened_detail(self, sid=SID):
        r = self.conn.execute("SELECT detail FROM events WHERE session_id=? AND event='reopened'",
                              (sid,)).fetchone()
        return json.loads(r[0])

    def test_a_prompt_between_the_read_and_the_write_wins(self):
        self.real_resume()
        row = ledger.reopen_candidates(self.conn, self.now, 30, 86400)[0]
        self.assertEqual(row["state"], "ended")
        ledger.apply_event(self.conn, "UserPromptSubmit", {"session_id": SID},
                           {"pid": 4000, "pid_start": 1000, "tty": "ttys009", "interactive": True}, self.now - 5)
        self.assertFalse(ledger.reopen_resumed(self.conn, row, "ttys009", True, self.now))
        r = ledger.get(self.conn, SID)
        self.assertEqual(r["state"], "busy")
        self.assertIsNotNone(r["ended_at"])
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.state_of(self.conn, SID), "busy")

    def test_a_kept_state_never_rolls_back_state_since(self):
        proc = {"pid": 4000, "pid_start": 1000, "tty": "ttys009", "interactive": True}
        self.real_resume(("UserPromptSubmit", {}), ("Stop", {}))
        row = ledger.reopen_candidates(self.conn, self.now, 30, 86400)[0]
        ledger.apply_event(self.conn, "UserPromptSubmit", {"session_id": SID}, proc, self.now - 20)
        ledger.apply_event(self.conn, "Stop", {"session_id": SID}, proc, self.now - 10)
        self.assertTrue(ledger.reopen_resumed(self.conn, row, "ttys009", True, self.now))
        r = ledger.get(self.conn, SID)
        self.assertEqual((r["state"], r["state_since"], r["ended_at"]), ("idle", self.now - 10, None))

    def test_a_stop_before_the_pass_keeps_idle(self):
        before = self.real_resume(("UserPromptSubmit", {}), ("Stop", {}))
        self.assertEqual((before["state"], before["ended_at"] is not None), ("idle", True))
        self.assertEqual(self.reconcile()[1], [SID])
        r = ledger.get(self.conn, SID)
        self.assertEqual((r["state"], r["ended_at"], r["state_since"]), ("idle", None, before["state_since"]))

    def test_a_waiting_row_stays_waiting(self):
        self.real_resume(("Notification", {"notification_type": "permission_prompt"}))
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.state_of(self.conn, SID), "waiting")

    def test_subagents_count_from_the_claim(self):
        self.real_resume(("SubagentStart", {"agent_id": "a"}), ("SubagentStart", {"agent_id": "b"}),
                         ("SubagentStop", {"agent_id": "a"}))
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET subagents=5 WHERE session_id=?", (SID,))
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.get(self.conn, SID)["subagents"], 1)

    def test_subagents_replay_stop_then_start(self):
        self.real_resume(("SubagentStop", {"agent_id": "a"}), ("SubagentStart", {"agent_id": "b"}))
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.get(self.conn, SID)["subagents"], 1)

    def test_subagents_replay_stop_then_two_starts(self):
        self.real_resume(("SubagentStop", {"agent_id": "a"}), ("SubagentStart", {"agent_id": "b"}),
                         ("SubagentStart", {"agent_id": "c"}))
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.get(self.conn, SID)["subagents"], 2)

    def test_subagent_events_before_the_claim_are_ignored(self):
        self.real_resume(("SubagentStart", {"agent_id": "b"}))
        self.event(SID, "SubagentStart", 400)  # after the end, before the claim
        self.event(SID, "SubagentStart", 900)  # before the end
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertEqual(ledger.get(self.conn, SID)["subagents"], 1)

    def test_restored_at_is_cleared(self):
        self.ended(restored_at=self.now - 400)
        self.assertEqual(self.reconcile()[1], [SID])
        self.assertIsNone(ledger.get(self.conn, SID)["restored_at"])

    def test_another_live_row_owning_the_process_wins(self):
        self.ended()
        self.insert(session_id="owner", state="idle", pid=4000, pid_start=1000)
        self.assertEqual(self.reconcile()[1], [])
        self.assertIsNotNone(ledger.get(self.conn, SID)["ended_at"])
        # an ended row on the same process does not block
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET state='ended', ended_at=? WHERE session_id='owner'",
                              (self.now - 50,))
        self.assertEqual(self.reconcile()[1], [SID])

    def test_a_row_that_changed_loses_the_compare_and_set(self):
        r = self.ended()
        ledger.claim_resume(self.conn, SID, 5000, 2000)
        self.assertFalse(ledger.reopen_resumed(self.conn, r, "ttys009", True, self.now))
        r2 = ledger.get(self.conn, SID)
        with ledger.tx(self.conn):
            self.conn.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (self.now - 5, SID))
        self.assertFalse(ledger.reopen_resumed(self.conn, r2, "ttys009", True, self.now))
        self.assertIsNotNone(ledger.get(self.conn, SID)["ended_at"])

    def test_no_tty_keeps_the_recorded_one(self):
        r = self.ended()
        self.assertTrue(ledger.reopen_resumed(self.conn, r, None, True, self.now))
        self.assertEqual(ledger.get(self.conn, SID)["tty"], "ttys001")

    def test_dry_run_changes_nothing(self):
        self.ended()
        with self.assertLogs("cc-sessions", "INFO") as logs:
            _, got = self.reconcile(dry_run=True)
        self.assertEqual(got, [])
        self.assertEqual(ledger.state_of(self.conn, SID), "ended")
        self.assertEqual(self.events(), ["resuming"])
        self.assertTrue(any("DRY RUN would reopen %s" % SID[:8] in m for m in logs.output))

    def test_the_rate_limit(self):
        self.ended()
        d = self.daemon()
        d.last_reopen = self.now - 10
        self.assertEqual(arun(d.reconcile_reopened(self.now)), [])
        self.assertEqual(arun(d.reconcile_reopened(self.now + 60)), [SID])

    def test_a_pass_sets_the_cadence(self):
        d = self.daemon()
        self.assertEqual(arun(d.reconcile_reopened(self.now)), [])
        self.assertEqual(d.last_reopen, self.now)
        self.ended()
        self.assertEqual(arun(d.reconcile_reopened(self.now + 59)), [])
        self.assertEqual(d.last_reopen, self.now)
        self.assertEqual(arun(d.reconcile_reopened(self.now + 60)), [SID])

    def test_bad_config_values_fall_back_to_the_defaults(self):
        self.ended()
        d = self.daemon()
        d.cfg = dict(self.cfg, reopen_reconcile_s="often", reopen_min_age_s=None, reopen_max_age_s=[1])
        self.assertEqual(arun(d.reconcile_reopened(self.now)), [SID])

    def test_zero_cadence_is_off(self):
        self.ended()
        d = self.daemon()
        d.cfg = dict(self.cfg, reopen_reconcile_s=0)
        self.assertEqual(arun(d.reconcile_reopened(self.now)), [])

    def test_a_failure_is_logged_not_raised(self):
        self.ended()
        with mock.patch.object(ledger, "reopen_candidates", side_effect=RuntimeError("boom")), \
                self.assertLogs("cc-sessions", "ERROR"):
            self.assertEqual(self.reconcile()[1], [])

    def test_the_reopened_row_moves_the_sort_inputs(self):
        self.ended()
        before = ledger.sort_inputs(self.conn)
        self.reconcile()
        after = ledger.sort_inputs(self.conn)
        self.assertNotEqual(before[0], after[0])
        self.assertNotEqual(before[1], after[1])

    def test_the_reopened_row_is_live_again(self):
        self.ended()
        live = lambda: [r["session_id"] for r in ledger.all_rows(self.conn, "ended_at IS NULL")]
        self.assertEqual(live(), [])
        self.reconcile()
        self.assertEqual(live(), [SID])

    def test_the_tick_runs_it(self):
        self.ended()
        d = self.daemon()
        d.last_prune = d.last_reap = time.time()
        with mock.patch.object(procs, "free_pct", lambda: None), \
                mock.patch.object(D.tab_snapshots, "iterm_instance", lambda: None):
            arun(d.tick())
        self.assertEqual(ledger.state_of(self.conn, SID), "idle")
