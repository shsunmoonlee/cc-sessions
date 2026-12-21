"""`cc-sessions restart`: the restart guard mode (the close mode without a link), the turn
caffeinate rule of both modes, the daemon's restart request and the CLI."""
import argparse
import json
import os
import time
from unittest import mock

from helpers import TempEnv, assistant, load_daemon, user
from test_idle_hibernate import IdleBase, arun

from ccsessions import ledger, procs, restart

D = load_daemon()
NOW = 2_000_000_000.0
S = "eeee5555-1111-4222-8333-444444444444"
S2 = "eeee5555-2222-4222-8333-444444444444"
OTHER = "ffff6666-1111-4222-8333-444444444444"


def focus(ttys=("ttys001",), visible=()):
    return {"tty_guid": {t: "G-" + t for t in ttys}, "visible_ttys": set(visible), "visible_guids": set()}


def status(known, reason=None):
    def check(r):
        return reason
    check.known = lambda r: known
    return check


class Guard(TempEnv):
    def setUp(self):
        super().setUp()
        self.tr = self.transcript("s1", [user("hello"), assistant("done")])
        self.hp = self.cfg["helper_patterns"]

    def row(self, **kw):
        r = {"session_id": "s1", "source": "hook", "interactive": 1, "state": "idle",
             "state_since": NOW - 3600, "subagents": 0, "tty": "ttys001", "last_focus_at": None,
             "resumed_at": None, "pid": 10, "pid_start": "x", "transcript": self.tr,
             "last_event_at": NOW - 3600}
        r.update(kw)
        return r

    def guard(self, row, **kw):
        args = dict(now=NOW, cfg=self.cfg, focus_state=focus(), pending_fn=lambda r: {"pending": [], "has_user": True},
                    children_fn=lambda r: [], identity_fn=lambda r: None, activity_fn=lambda r: NOW - 3600,
                    evictions_today={}, hook_failed=set(), explicit=False)
        args.update(kw)
        return D.guard_reason(row, **args)

    def children(self, table):
        def check(r):
            return procs.working_children(10, table, self.hp)
        check.idle_turn = lambda r: procs.working_children(10, table, self.hp, idle_turn=True)
        return check

    def test_restart_mode_equals_close_mode(self):
        just_done = dict(state_since=NOW - 5, resumed_at=NOW - 60, last_focus_at=NOW - 11 * 60)
        cases = [
            (self.row(**just_done), {"status_fn": status(True), "activity_fn": lambda r: NOW - 1,
                                     "evictions_today": {"s1": 9}}),
            (self.row(**just_done), {"status_fn": status(False), "activity_fn": lambda r: NOW - 1}),
            (self.row(last_focus_at=NOW - 60), {}),
            (self.row(), {"focus_state": focus(visible=("ttys001",))}),
            (self.row(state="busy", state_since=NOW - 60), {}),
            (self.row(state="waiting"), {}),
            (self.row(subagents=1), {}),
            (self.row(), {"children_fn": lambda r: ["make"]}),
            (self.row(), {"pending_fn": lambda r: {"pending": ["1 agent running"], "has_user": True}}),
            (self.row(), {"identity_fn": lambda r: "pid reused"}),
            (self.row(), {"status_fn": status(True, "claude status busy")}),
            (self.row(transcript=None), {}),
            (self.row(), {}),
        ]
        for row, kw in cases:
            self.assertEqual(self.guard(row, explicit="restart", **kw), self.guard(row, explicit="close", **kw),
                             (row, kw))
        self.assertIsNone(self.guard(self.row(**just_done), explicit="restart", **cases[0][1]))

    def test_turn_caffeinate_is_ignored_only_with_a_known_idle_status(self):
        table = {10: (1, 100, "claude"), 13: (10, 1, "caffeinate -i -t 300")}
        kids = self.children(table)
        for mode in ("close", "restart"):
            self.assertIsNone(self.guard(self.row(), explicit=mode, children_fn=kids, status_fn=status(True)))
            self.assertEqual(self.guard(self.row(), explicit=mode, children_fn=kids, status_fn=status(False)),
                             "running: caffeinate")
            self.assertEqual(self.guard(self.row(), explicit=mode, children_fn=kids), "running: caffeinate")
            self.assertEqual(self.guard(self.row(), explicit=mode, children_fn=kids,
                                        status_fn=status(True, "claude status busy")), "claude status busy")
        for mode in (False, True):
            self.assertEqual(self.guard(self.row(), explicit=mode, children_fn=kids, status_fn=status(True)),
                             "running: caffeinate")

    def test_only_the_direct_timed_form_is_ignored(self):
        for table in ({10: (1, 1, "claude"), 13: (10, 1, "caffeinate -i -s")},
                      {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -dimsu bash long-job.sh")},
                      {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -i -t 300 make")},
                      {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -t 300")},
                      {10: (1, 1, "claude"), 13: (10, 1, "/usr/bin/caffeinate -i -t 300")},
                      {10: (1, 1, "claude"), 14: (10, 1, "/bin/zsh -c source /x/shell-snapshots/s.sh && x"),
                       15: (14, 1, "caffeinate -i -t 300")}):
            got = self.guard(self.row(), explicit="restart", children_fn=self.children(table),
                             status_fn=status(True))
            self.assertIsNotNone(got, table)
            self.assertTrue(got.startswith("running: "), got)
        mixed = {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -i -t 300"), 16: (10, 1, "make")}
        self.assertEqual(self.guard(self.row(), explicit="restart", children_fn=self.children(mixed),
                                    status_fn=status(True)), "running: make")
        parent = {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -i -t 300"), 17: (13, 1, "sleep 100")}
        self.assertEqual(self.guard(self.row(), explicit="restart", children_fn=self.children(parent),
                                    status_fn=status(True)), "running: sleep")

    def test_working_children_default_is_unchanged(self):
        table = {10: (1, 1, "claude"), 13: (10, 1, "caffeinate -i -t 300")}
        self.assertEqual(procs.working_children(10, table, self.hp), ["caffeinate"])
        self.assertEqual(procs.working_children(10, table, self.hp, idle_turn=True), [])

    def test_default_children_exposes_the_idle_turn_variant(self):
        calls = []

        class Facts(object):
            def children(self, row, idle_turn=False):
                calls.append(idle_turn)
                return []
        fn = D.default_children(Facts())
        fn({"pid": 1})
        fn.idle_turn({"pid": 1})
        self.assertEqual(calls, [False, True])


class RestartRequest(IdleBase):
    def setUp(self):
        super().setUp()
        self.woken = []
        self.wake_result = "resumed"

    def daemon_for(self):
        d = self.daemon(["ttys001"])

        async def off(fn, *a):
            return 50 if fn is procs.free_pct else fn(*a)
        d.off = off

        async def wake(row, select=True):
            self.woken.append((row["session_id"], row["state"], select))
            return self.wake_result
        d.wake = wake
        return d

    def req(self, d, sid="r", ts=None):
        return arun(d.do_request({"kind": "restart", "session_id": sid, "ts": time.time() if ts is None else ts}))

    def test_an_idle_session_is_evicted_then_woken_in_the_background(self):
        self.add("r", "ttys001")
        d = self.daemon_for()
        self.assertEqual(self.req(d), "restarted")
        self.assertEqual(self.explicits, ["restart"])
        self.assertEqual(self.evicted, [("r", "restart")])
        self.assertEqual(self.woken, [("r", "hibernated", False)])

    def test_no_link_is_needed(self):
        self.add("r", "ttys001")
        self.assertIsNone(ledger.get_link(self.conn, "r"))
        self.assertEqual(self.req(self.daemon_for()), "restarted")

    def test_a_killed_eviction_also_wakes(self):
        self.add("r", "ttys001")
        self.outcome = "killed"
        self.assertEqual(self.req(self.daemon_for()), "restarted")
        self.assertEqual(len(self.woken), 1)

    def test_a_failed_wake_after_the_eviction(self):
        self.add("r", "ttys001")
        self.wake_result = "tab is running vim"
        self.assertEqual(self.req(self.daemon_for()), "hibernated; wake: tab is running vim")
        self.assertEqual(self.evicted, [("r", "restart")])

    def test_a_kept_session_is_neither_evicted_nor_woken(self):
        self.add("r", "ttys001", state="busy")
        d = self.daemon_for()
        self.assertEqual(self.req(d), "kept: state=busy")
        self.assertEqual((self.evicted, self.woken, d.kept_why), ([], [], {}))

    def test_an_aborted_eviction_is_not_woken(self):
        self.add("r", "ttys001")
        self.outcome = "aborted-recheck"
        self.assertEqual(self.req(self.daemon_for()), "aborted-recheck")
        self.assertEqual(self.woken, [])

    def test_a_hibernated_session_is_only_woken(self):
        self.add("r", "ttys001", state="hibernated")
        d = self.daemon_for()
        self.assertEqual(self.req(d), "woke")
        self.assertEqual((self.evicted, self.explicits), ([], []))
        self.assertEqual(self.woken, [("r", "hibernated", False)])
        self.wake_result = "already resuming"
        self.assertEqual(self.req(d), "already resuming")

    def test_unknown_session(self):
        self.assertEqual(self.req(self.daemon_for(), sid="nope"), "unknown session")

    def test_a_stale_restart_expires(self):
        self.add("r", "ttys001")
        d = self.daemon_for()
        for ts in (d.started_at - 1, time.time() - D.CLOSE_REQUEST_TTL_S - 5):
            self.assertEqual(self.req(d, ts=ts), "expired")
        self.assertEqual(arun(d.do_request({"kind": "restart", "session_id": "r", "ts": None})), "expired")
        self.assertEqual((self.evicted, self.woken), ([], []))


class RestartCli(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=S, title="Target", state="idle")
        self.insert(session_id=OTHER, title="Caller", state="idle")
        ledger.set_meta(self.conn, "heartbeat", time.time())
        self.answer = "restarted"
        self.t = [1000.0]

    def daemon(self, s):
        self.t[0] += s
        if self.answer is None:
            return
        for (rid,) in self.conn.execute("SELECT id FROM requests WHERE done_at IS NULL").fetchall():
            self.conn.execute("UPDATE requests SET done_at=?, result=? WHERE id=?", (time.time(), self.answer, rid))

    def run_cmd(self, sid="eeee5555", caller=OTHER, wait=30.0, as_json=False):
        out, err = [], []
        a = argparse.Namespace(sid=sid, wait=wait, json=as_json)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller}):
            rc = restart.cmd(self.cfg, self.conn, a, out=out.append, err=err.append,
                             clock=lambda: self.t[0], sleep=self.daemon)
        return rc, out, err

    def requests(self):
        return [tuple(r) for r in self.conn.execute("SELECT kind, session_id, result FROM requests")]

    def test_success(self):
        rc, out, err = self.run_cmd()
        self.assertEqual((rc, err), (0, []))
        self.assertTrue(out[0].startswith("restarted eeee5555"), out)
        self.assertEqual(self.requests(), [("restart", S, "restarted")])
        self.answer = "woke"
        rc, out, _ = self.run_cmd(sid=S)
        self.assertEqual(rc, 0)
        self.assertTrue(out[0].startswith("woke eeee5555"), out)

    def test_json(self):
        rc, out, _ = self.run_cmd(as_json=True)
        self.assertEqual((rc, json.loads(out[0])), (0, {"session_id": S, "result": "restarted"}))
        self.answer = "kept: visible tab"
        rc, out, err = self.run_cmd(as_json=True)
        self.assertEqual((rc, err), (1, []))
        self.assertEqual(json.loads(out[0]), {"session_id": S, "result": "kept: visible tab"})

    def test_kept(self):
        self.answer = "kept: visible tab"
        rc, out, err = self.run_cmd()
        self.assertEqual((rc, out), (1, []))
        self.assertEqual(err, ["cc-sessions restart: not restarted: the daemon kept eeee5555: visible tab"])

    def test_a_failed_wake_exits_1(self):
        self.answer = "hibernated; wake: tab is running vim"
        rc, _, err = self.run_cmd()
        self.assertEqual(rc, 1)
        self.assertIn("hibernated; wake: tab is running vim", err[0])

    def test_timeout_cancels_the_request(self):
        self.answer = None
        rc, _, err = self.run_cmd(wait=5)
        self.assertEqual(rc, 1)
        self.assertIn("did not answer within 5s; request #1 cancelled", err[0])
        self.assertEqual(self.requests(), [("restart", S, "cancelled: no answer")])

    def test_a_cancel_that_loses_the_race_uses_the_daemons_result(self):
        self.answer = None
        with mock.patch.object(ledger, "cancel_request", return_value="restarted"):
            rc, out, _ = self.run_cmd(wait=1)
        self.assertEqual(rc, 0)
        self.assertTrue(out[0].startswith("restarted "))

    def test_own_session_is_refused(self):
        rc, _, err = self.run_cmd(caller=S)
        self.assertEqual(rc, 1)
        self.assertIn("is this session", err[0])
        self.assertEqual(self.requests(), [])

    def test_an_older_daemon(self):
        self.answer = "unknown request kind"
        rc, _, err = self.run_cmd()
        self.assertEqual(rc, 1)
        self.assertIn("older than this command; restart it: launchctl kickstart -k", err[0])

    def test_a_stale_daemon_is_refused_at_once(self):
        ledger.set_meta(self.conn, "heartbeat", time.time() - 3600)
        rc, _, err = self.run_cmd()
        self.assertEqual(rc, 1)
        self.assertIn("daemon is not running", err[0])
        self.assertEqual(self.requests(), [])

    def test_bad_ambiguous_and_unknown_ids(self):
        self.insert(session_id=S2, title="Twin", state="idle")
        self.assertEqual(self.run_cmd(sid="eeee5555")[0], 2)
        self.assertEqual(self.run_cmd(sid="Target")[0], 2)
        rc, _, err = self.run_cmd(sid="abcdef01")
        self.assertEqual(rc, 1)
        self.assertIn("no session abcdef01", err[0])
        self.assertEqual(self.requests(), [])

    def test_parser_wires_the_command(self):
        from ccsessions import cli
        a = cli.build_parser().parse_args(["restart", "eeee5555", "--wait", "7", "--json"])
        self.assertEqual((a.cmd, a.sid, a.wait, a.json), ("restart", "eeee5555", 7.0, True))
        self.assertEqual(cli.build_parser().parse_args(["restart", "eeee5555"]).wait, 30.0)
        self.assertIs(cli.COMMANDS["restart"], cli.cmd_restart)
