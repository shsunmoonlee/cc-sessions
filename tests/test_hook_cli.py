import io
import json
import os
import signal
import stat
import subprocess
import sys
import time

from helpers import REPO, TempEnv

from ccsessions import cli, ledger

BIN = os.path.join(REPO, "bin", "cc-sessions")
PROC = {"pid": 4242, "pid_start": "Mon Sep 28 10:00:00 2026", "tty": "ttys004", "interactive": True}


def payload(**kw):
    d = {"session_id": "abc-1", "cwd": "/w", "transcript_path": "/w/t.jsonl"}
    d.update(kw)
    return io.BytesIO(json.dumps(d).encode())


class HookCli(TempEnv):
    def run_bin(self, *args, stdin=b""):
        env = dict(os.environ, CC_SESSIONS_CONFIG=self.cfg_path, CC_SESSIONS_DB=self.db)
        return subprocess.run([sys.executable, BIN] + list(args), input=stdin,
                              capture_output=True, env=env, timeout=30)

    def test_hook_applies_event(self):
        self.assertEqual(cli.hook_main("UserPromptSubmit", payload(), lambda: dict(PROC)), 0)
        self.assertEqual(ledger.state_of(self.conn, "abc-1"), "busy")

    def test_known_process_skips_the_ps_lookup(self):
        calls = []

        def finder():
            calls.append(1)
            return dict(PROC, pid=os.getppid(), pid_start=1700000000)

        cli.hook_main("SessionStart", payload(source="startup"), finder)
        self.assertEqual(len(calls), 1)
        cli.hook_main("UserPromptSubmit", payload(), finder)
        self.assertEqual(len(calls), 1)  # same parent process: no lookup
        row = ledger.get(self.conn, "abc-1")
        self.assertEqual((row["pid"], row["pid_start"], row["tty"], row["interactive"], row["state"]),
                         (os.getppid(), 1700000000, "ttys004", 1, "busy"))
        cli.hook_main("Stop", payload(), finder)
        cli.hook_main("SessionStart", payload(source="resume"), finder)
        self.assertEqual(len(calls), 3)  # every other event looks
        m = cli.marker_path(self.cfg, "abc-1")
        os.makedirs(os.path.dirname(m), exist_ok=True)
        open(m, "w").close()
        cli.hook_main("UserPromptSubmit", payload(), finder)
        self.assertEqual(len(calls), 4)  # an earlier hook of this session failed: look again
        self.assertFalse(os.path.exists(m))

    def resume_with_lost_session_start(self, state=None):
        """cc-resume claims the row from another tab and the SessionStart hook never lands."""
        old = {"pid": 111, "pid_start": 1700000000, "tty": "ttys004", "interactive": False}
        new = {"pid": os.getppid(), "pid_start": 1700000500, "tty": "ttys009", "interactive": True}
        cli.hook_main("SessionStart", payload(source="startup"), lambda: dict(old))
        self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id='abc-1'")
        ledger.claim_resume(self.conn, "abc-1", new["pid"], new["pid_start"])
        if state:
            self.conn.execute("UPDATE sessions SET state=? WHERE session_id='abc-1'", (state,))
        self.seen = []
        for ev in ("UserPromptSubmit", "Stop"):
            cli.hook_main(ev, payload(), lambda: dict(new))
            row = ledger.get(self.conn, "abc-1")
            self.seen.append((ev, row["tty"], row["interactive"]))

    def test_claimed_resume_without_session_start_heals_at_the_prompt(self):
        self.resume_with_lost_session_start()
        self.assertEqual(self.seen, [("UserPromptSubmit", "ttys009", 1), ("Stop", "ttys009", 1)])

    def test_claimed_resume_already_expired_to_idle_heals_by_the_end_of_the_turn(self):
        self.resume_with_lost_session_start(state="idle")
        self.assertEqual(self.seen[-1], ("Stop", "ttys009", 1))

    def test_other_or_unknown_process_is_looked_up(self):
        row = {"pid": 7, "pid_start": 1, "ended_at": None, "state": "idle"}
        up = "UserPromptSubmit"
        self.assertTrue(cli.same_proc(row, up, ppid=7))
        for r, ev, ppid in ((row, up, 8), (row, "SessionStart", 7), (row, "Stop", 7), (None, up, 7),
                            (dict(row, pid_start=None), up, 7), (dict(row, ended_at=5), up, 7),
                            (dict(row, pid=None), up, 7), (dict(row, state="resuming"), up, 7)):
            self.assertFalse(cli.same_proc(r, ev, ppid=ppid), (r, ev, ppid))

    def test_hook_garbage_stdin_exits_zero_silently(self):
        for junk in (b"", b"not json", b"[1,2]", b'{"no_sid": 1}', b"\xff\xfe"):
            r = self.run_bin("hook", "Stop", stdin=junk)
            self.assertEqual(r.returncode, 0, junk)
            self.assertEqual(r.stdout, b"", junk)
            self.assertEqual(r.stderr, b"", junk)

    def test_hook_no_args_exits_zero(self):
        r = self.run_bin("hook")
        self.assertEqual(r.returncode, 0)

    def test_R3_unwritable_db_writes_marker_then_success_clears_it(self):
        self.conn.close()
        bad = os.path.join(self.tmp, "ro")
        os.makedirs(bad)
        os.chmod(bad, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, bad, stat.S_IRWXU)
        os.environ["CC_SESSIONS_DB"] = os.path.join(bad, "sub", "x.db")
        from ccsessions import config
        cfg = config.load()
        self.assertEqual(cli.hook_main("Stop", payload(), lambda: dict(PROC)), 0)
        # db dir unwritable: the marker (also under the db dir) cannot be written either,
        # but the hook still returns 0
        os.environ["CC_SESSIONS_DB"] = self.db
        # force a failure with a writable db dir: make the db path a directory
        os.makedirs(os.path.join(self.tmp, "state2", "cc.db"))
        os.environ["CC_SESSIONS_DB"] = os.path.join(self.tmp, "state2", "cc.db")
        self.assertEqual(cli.hook_main("Stop", payload(), lambda: dict(PROC)), 0)
        marker = os.path.join(self.tmp, "state2", "hook-failed", "abc-1")
        self.assertTrue(os.path.exists(marker))
        with open(os.path.join(self.tmp, "cc-sessions.log")) as fh:
            self.assertIn("Stop abc-1 failed", fh.read())
        # repoint to a good db in the same dir: success removes the marker
        os.environ["CC_SESSIONS_DB"] = os.path.join(self.tmp, "state2", "good.db")
        self.assertEqual(cli.hook_main("Stop", payload(), lambda: dict(PROC)), 0)
        self.assertFalse(os.path.exists(marker))
        del cfg

    def test_B3_sigterm_during_hook_writes_marker_and_log_line(self):
        # Claude Code SIGTERMs a hook that outlives its timeout: the kill must leave the
        # same marker and log line as any other failure, and the hook still returns 0
        prev = signal.getsignal(signal.SIGTERM)
        marker = cli.marker_path(self.cfg, "abc-1")

        def slow_finder():
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)  # the handler interrupts this; never reached in full
            return dict(PROC)

        t0 = time.time()
        self.assertEqual(cli.hook_main("SessionStart", payload(source="resume"), slow_finder), 0)
        self.assertLess(time.time() - t0, 4)
        self.assertTrue(os.path.exists(marker))
        with open(marker) as fh:
            self.assertIn("SessionStart", fh.read())
        with open(os.path.join(self.tmp, "cc-sessions.log")) as fh:
            self.assertIn("SessionStart abc-1 failed: HookTimeout", fh.read())
        self.assertIsNone(ledger.get(self.conn, "abc-1"))
        # the handler is the hook's only: the caller's one is back
        self.assertIs(signal.getsignal(signal.SIGTERM), prev)
        # the next good hook clears the marker as before
        self.assertEqual(cli.hook_main("Stop", payload(), lambda: dict(PROC)), 0)
        self.assertFalse(os.path.exists(marker))

    def test_B3_handler_is_one_shot(self):
        prev = cli._install_sigterm()
        try:
            with self.assertRaises(cli.HookTimeout):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
            self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        finally:
            cli._restore_sigterm(prev)

    KID = "bbbb2222-1111-4222-8333-444444444444"
    PARENT = "aaaa1111-1111-4222-8333-444444444444"

    def family_hook(self, sid=None, raw=None):
        r = self.run_bin("family-hook", stdin=raw if raw is not None else json.dumps(
            {"session_id": sid, "hook_event_name": "SessionStart", "source": "compact"}).encode())
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stderr, b"")
        return r.stdout

    def test_family_hook_child_context(self):
        ledger.add_link(self.conn, self.KID, self.PARENT, "dependent", "slice one", "Parent")
        d = json.loads(self.family_hook(self.KID))
        ctx = d["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(d["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn('Started by session aaaa1111 "Parent"', ctx)
        self.assertIn("Relation: dependent.", ctx)

    def test_family_hook_never_fails(self):
        for junk in (b"", b"not json", b"[1,2]", b'{"no_sid": 1}', b"\xff\xfe"):
            self.assertEqual(self.family_hook(raw=junk), b"", junk)
        self.assertEqual(self.family_hook("aaaaaaaa-1111-4222-8333-444444444444"), b"")
        ledger.add_link(self.conn, self.KID, self.PARENT, "independent")
        self.conn.execute("DROP TABLE links")
        self.assertEqual(self.family_hook(self.KID), b"")
        os.environ["CC_SESSIONS_DB"] = os.path.join(self.tmp, "missing", "x.db")
        self.assertEqual(self.family_hook(self.KID), b"")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "missing")))

    def test_family_hook_on_a_read_only_ledger(self):
        ledger.add_link(self.conn, self.KID, self.PARENT, "independent")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.conn.close()
        d = os.path.dirname(self.db)
        os.chmod(self.db, stat.S_IRUSR)
        os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, self.db, stat.S_IRUSR | stat.S_IWUSR)
        self.addCleanup(os.chmod, d, stat.S_IRWXU)
        out = self.family_hook(self.KID)
        if out:
            self.assertIn("aaaa1111", json.loads(out)["hookSpecificOutput"]["additionalContext"])

    def test_family_hook_wiring_survives_an_old_lib(self):
        r = self.run_bin("family-hook", stdin=b"{}")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"", b""))

    def test_marker_rejects_unsafe_sid(self):
        self.assertIsNone(cli.marker_path(self.cfg, "../../etc"))
        self.assertIsNotNone(cli.marker_path(self.cfg, "0f3a-9b"))

    def test_state_command(self):
        cli.hook_main("Stop", payload(), lambda: dict(PROC))
        r = self.run_bin("state", "abc-1")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, b"idle"))
        r = self.run_bin("state", "nope")
        self.assertEqual((r.returncode, r.stdout.strip()), (1, b"unknown"))

    def test_pending_command_unreadable(self):
        r = self.run_bin("pending", os.path.join(self.tmp, "missing.jsonl"))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout), {"pending": ["unreadable"], "last_text": ""})

    def test_hibernate_and_wake_queue_requests(self):
        cli.hook_main("Stop", payload(), lambda: dict(PROC))
        r = self.run_bin("hibernate", "abc")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_bin("wake", "--all")
        self.assertEqual(r.returncode, 0)
        kinds = [(k, s) for k, s in self.conn.execute("SELECT kind, session_id FROM requests ORDER BY id")]
        self.assertEqual(kinds, [("hibernate", "abc-1"), ("wake-all", None)])
        self.assertEqual(self.run_bin("hibernate").returncode, 2)

    def test_status_json(self):
        cli.hook_main("UserPromptSubmit", payload(), lambda: dict(PROC))
        r = self.run_bin("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertEqual([s["state"] for s in d["sessions"]], ["busy"])
        self.assertIn("free_pct", d["memory"])

    def test_doctor_reports_missing_hooks(self):
        with open(self.cfg["claude_settings"], "w") as fh:
            json.dump({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "cc-sessions hook Stop"}]}]}}, fh)
        checks = cli.doctor_checks(self.cfg)
        hooks = [c for c in checks if c[1] == "hooks"]
        self.assertEqual(hooks[0][0], "FAIL")
        self.assertIn("SessionStart", hooks[0][2])
        shapes = [c for c in checks if c[1] == "transcript shapes"][0]
        self.assertEqual(shapes[0], "PASS", shapes)

    def test_reap_removes_dead_sockets_only(self):
        sd = self.cfg.path("sock_dir")
        os.makedirs(sd)
        for n in ("111.sock", "222.sock", "notapid.sock"):
            open(os.path.join(sd, n), "w").close()
        alive = lambda pid: pid == 222
        removed, orphans = cli.reap(self.cfg, cmd_table={9: (1, 0, "node x"), 10: (5, 0, "y")},
                                    cwds={9: os.path.join(self.tmp, "gone"), 10: "/"}, alive=alive)
        self.assertEqual(removed, ["111.sock"])
        self.assertEqual(sorted(os.listdir(sd)), ["222.sock", "notapid.sock"])
        self.assertEqual([o[0] for o in orphans], [9])
        removed, _ = cli.reap(self.cfg, dry_run=True, cmd_table={}, cwds={}, alive=lambda p: False)
        self.assertEqual(removed, ["222.sock"])
        self.assertTrue(os.path.exists(os.path.join(sd, "222.sock")))


class PromptTitleHeal(TempEnv):
    """D3: UserPromptSubmit returns sessionTitle for a linked child whose session_title lost its tag."""
    KID = "bbbb2222-1111-4222-8333-444444444444"
    PARENT = "aaaa1111-1111-4222-8333-444444444444"

    def setUp(self):
        super().setUp()
        ledger.add_link(self.conn, self.KID, self.PARENT, "independent")

    def prompt(self, title=None, sid=None, **kw):
        out = io.StringIO()
        kw["session_id"] = sid or self.KID
        if title is not None:
            kw["session_title"] = title
        self.assertEqual(cli.hook_main("UserPromptSubmit", payload(**kw), lambda: dict(PROC), out=out), 0)
        return out.getvalue()

    def emitted(self, text):
        self.assertEqual(text.count("\n"), 1, text)
        d = json.loads(text)
        self.assertEqual(list(d), ["hookSpecificOutput"])
        self.assertEqual(d["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        return d["hookSpecificOutput"]["sessionTitle"]

    def streak(self):
        return ledger.get_link(self.conn, self.KID)["heal_streak"]

    def test_emits_when_session_title_lacks_the_tag(self):
        self.assertEqual(self.emitted(self.prompt("Something else")), "Something else ^aaaa1111")
        self.assertEqual(ledger.get(self.conn, self.KID)["title"], "Something else")

    def test_fixed_point_and_converged_turns_are_silent(self):
        want = self.emitted(self.prompt("Something else"))
        for _ in range(3):
            self.assertEqual(self.prompt(want), "")
        self.assertEqual(self.streak(), 0)

    def test_canonical_session_title_is_silent_whatever_else_says(self):
        self.conn.execute("UPDATE sessions SET title='Old name' WHERE session_id=?", (self.KID,))
        sessions = self.cfg.path("claude_sessions")
        os.makedirs(sessions, exist_ok=True)
        with open(os.path.join(sessions, "%d.json" % PROC["pid"]), "w") as fh:
            json.dump({"pid": PROC["pid"], "sessionId": self.KID, "name": "Old name"}, fh)
        self.assertEqual(self.prompt("New ^aaaa1111"), "")

    def test_streak_caps_and_a_converged_turn_resets_it(self):
        for _ in range(3):
            self.assertEqual(self.emitted(self.prompt("Stuck")), "Stuck ^aaaa1111")
        self.assertEqual(self.streak(), 3)
        self.assertEqual(self.prompt("Stuck"), "")
        self.assertEqual(self.prompt("Stuck"), "")
        self.assertEqual(self.prompt("Stuck ^aaaa1111"), "")
        self.assertEqual(self.streak(), 0)
        # a /rename after a converged turn heals again (probe 2)
        self.assertEqual(self.emitted(self.prompt("Stuck")), "Stuck ^aaaa1111")
        self.assertEqual(self.streak(), 1)

    def test_suffixes_get_the_tag_once(self):
        self.assertEqual(self.emitted(self.prompt("Bench ^aaaa1111 (Branch)")), "Bench (Branch) ^aaaa1111")
        self.assertEqual(self.emitted(self.prompt("Bench · 11-14 17:06")), "Bench · 11-14 17:06 ^aaaa1111")
        self.assertEqual(self.emitted(self.prompt("Bench +aaaa1111")), "Bench ^aaaa1111")

    def test_control_characters_and_length(self):
        self.assertEqual(self.emitted(self.prompt("a\x1b]0;b\x07c")), "a ]0;b c ^aaaa1111")
        got = self.emitted(self.prompt("z" * 250))
        self.assertEqual(got, "z" * 250 + " ^aaaa1111")

    def test_unlinked_and_missing_table_are_silent(self):
        other = "cccc3333-1111-4222-8333-444444444444"
        self.assertEqual(self.prompt("Plain", sid=other), "")
        self.assertEqual(ledger.get(self.conn, other)["state"], "busy")
        self.conn.execute("DROP TABLE links")
        self.assertEqual(self.prompt("Something"), "")
        self.assertEqual(ledger.state_of(self.conn, self.KID), "busy")

    def test_no_usable_session_title_is_silent(self):
        self.conn.execute("INSERT INTO sessions(session_id, title, state) VALUES (?,?,?)",
                          (self.KID, "From ledger", "idle"))
        self.assertEqual(self.prompt(), "")
        for bad in ("", "   ", "^aaaa1111", 5, None):
            self.assertEqual(self.prompt(**{"session_title": bad}) if bad is not None else self.prompt(), "", bad)

    def test_other_events_never_emit(self):
        out = io.StringIO()
        cli.hook_main("Stop", payload(session_id=self.KID, session_title="x"), lambda: dict(PROC), out=out)
        self.assertEqual(out.getvalue(), "")

    def test_through_the_bin_stdout_is_one_json_line(self):
        env = dict(os.environ, CC_SESSIONS_CONFIG=self.cfg_path, CC_SESSIONS_DB=self.db)
        body = json.dumps({"session_id": self.KID, "session_title": "Renamed by hand", "cwd": "/w"}).encode()
        r = subprocess.run([sys.executable, BIN, "hook", "UserPromptSubmit"], input=body,
                           capture_output=True, env=env, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, b""))
        self.assertEqual(json.loads(r.stdout), {"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "sessionTitle": "Renamed by hand ^aaaa1111"}})
        self.assertEqual(r.stdout.count(b"\n"), 1)


class ParentRename(TempEnv):
    """`children rename` is applied by the child's next UserPromptSubmit, then cleared."""
    KID = "bbbb2222-1111-4222-8333-444444444444"
    PARENT = "aaaa1111-1111-4222-8333-444444444444"

    def setUp(self):
        super().setUp()
        ledger.add_link(self.conn, self.KID, self.PARENT, "independent")
        ledger.set_title_want(self.conn, self.KID, "Parent's pick")

    def prompt(self, title):
        out = io.StringIO()
        cli.hook_main("UserPromptSubmit", payload(session_id=self.KID, session_title=title), lambda: dict(PROC),
                      out=out)
        return out.getvalue()

    def test_emit_converge_then_a_hand_rename_heals(self):
        self.assertEqual(json.loads(self.prompt("Spawn name ^aaaa1111"))["hookSpecificOutput"]["sessionTitle"],
                         "Parent's pick ^aaaa1111")
        self.assertEqual(self.prompt("Parent's pick ^aaaa1111"), "")
        self.assertIsNone(ledger.get_link(self.conn, self.KID)["title_want"])
        self.assertEqual(json.loads(self.prompt("By hand"))["hookSpecificOutput"]["sessionTitle"], "By hand ^aaaa1111")

    def test_a_prompt_reopens_a_closed_child(self):
        ledger.set_closed(self.conn, self.KID, "tab closed")
        self.prompt("Parent's pick ^aaaa1111")
        self.assertIsNone(ledger.get_link(self.conn, self.KID)["closed_at"])
