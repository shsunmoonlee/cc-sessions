"""`cc-sessions peer`: the live name to message a session by, waking a hibernated one in the
background; and the daemon's background wake, which never moves the owner's selected tab."""
import argparse
import asyncio
import json
import os
import time
from unittest import mock

from helpers import TempEnv, load_daemon, load_path, REPO

from ccsessions import family, ledger, peer

D = load_daemon()
T = load_path("cc_tabs_peer", os.path.join(REPO, "bin", "cc-tabs"))


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Base(TempEnv):
    def setUp(self):
        super().setUp()
        self.sessions = os.path.join(self.tmp, "sessions")
        os.makedirs(self.sessions, exist_ok=True)
        self.tree = {1: (0, "launchd")}

    def entry(self, pid, sid, name, comm="claude", updated=1, raw=None, source=None):
        d = {"pid": pid, "sessionId": sid, "name": name, "updatedAt": updated, "kind": "interactive"}
        if source:
            d["nameSource"] = source
        with open(os.path.join(self.sessions, "%d.json" % pid), "w") as fh:
            fh.write(raw if raw is not None else json.dumps(d))
        self.tree[pid] = (1, comm)

    def reg(self):
        return peer.registry(self.sessions, tree=self.tree)


class Registry(Base):
    def test_only_running_claude_processes_with_a_name(self):
        self.entry(10, "sid-a", "Stripe tax")
        self.entry(11, "sid-b", "worktree-3f", comm="node")
        self.entry(12, "sid-c", "")
        self.entry(13, "sid-d", "x", raw="{not json")
        self.entry(14, "sid-a", "Stripe tax old", updated=0)
        self.entry(15, "sid-e", "gone")
        del self.tree[15]
        reg = self.reg()
        self.assertEqual(sorted(reg), ["sid-a"])
        self.assertEqual(reg["sid-a"]["name"], "Stripe tax")

    def test_strip_ref(self):
        self.assertEqual(peer.strip_ref("Stripe tax [fec9f9]"), "Stripe tax")
        self.assertEqual(peer.strip_ref("  parallel-sauteeing-whisper-a4 "), "parallel-sauteeing-whisper-a4")
        self.assertEqual(peer.strip_ref("[x]"), "[x]")


class Resolve(Base):
    def setUp(self):
        super().setUp()
        self.insert(session_id="262ac83b-a9e1-4517-901e-54a1b966f008", title="Singapore accountant search on X",
                    state="hibernated", launch_cwd="/r/.claude/worktrees/parallel-sauteeing-whisper",
                    cwd="/r/.claude/worktrees/parallel-sauteeing-whisper")
        self.insert(session_id="647d9639-292e-4946-980b-29be2398e763", title="Stripe tax", state="idle",
                    launch_cwd="/r/.claude/worktrees/purrfect", cwd="/r/.claude/worktrees/purrfect")
        self.insert(session_id="00000000-old0-4000-8000-000000000000", title="Stripe tax", state="ended",
                    ended_at=time.time() - 60)
        self.entry(20, "647d9639-292e-4946-980b-29be2398e763", "Stripe tax")

    def test_each_way_of_naming_a_session(self):
        reg = self.reg()
        self.assertEqual(peer.resolve(self.conn, "Stripe tax [fec9f9]", reg),
                         (["647d9639-292e-4946-980b-29be2398e763"], "live name"))
        self.assertEqual(peer.resolve(self.conn, "262ac83b", reg),
                         (["262ac83b-a9e1-4517-901e-54a1b966f008"], "session id"))
        self.assertEqual(peer.resolve(self.conn, "singapore ACCOUNTANT search on x", reg),
                         (["262ac83b-a9e1-4517-901e-54a1b966f008"], "title"))
        self.assertEqual(peer.resolve(self.conn, "parallel-sauteeing-whisper-fe", reg),
                         (["262ac83b-a9e1-4517-901e-54a1b966f008"], "worktree"))
        self.assertEqual(peer.resolve(self.conn, "nothing-like-it", reg), ([], None))
        self.assertEqual(peer.resolve(self.conn, "", reg), ([], None))
        # a subagent id is 17 hex characters with no dash: never a session id prefix
        self.assertEqual(peer.resolve(self.conn, "a0801d070c7aa0487", reg), ([], None))

    def test_two_sessions_in_one_worktree_are_ambiguous(self):
        self.insert(session_id="99999999-aaaa-4000-8000-000000000000", title="Other", state="hibernated",
                    launch_cwd="/r/.claude/worktrees/parallel-sauteeing-whisper")
        code, name, msg = peer.find(self.conn, "parallel-sauteeing-whisper-77", self.sessions, reg_fn=self.reg)[:3]
        self.assertEqual((code, name), (peer.AMBIGUOUS, None))
        self.assertIn("262ac83b", msg)
        self.assertIn("99999999", msg)

    def test_an_ended_sibling_makes_a_stale_name_ambiguous(self):
        # the stale name may have been the ended session's: never wake the survivor for it
        self.insert(session_id="77777777-aaaa-4000-8000-000000000000", title="Old work", state="ended",
                    ended_at=time.time() - 86400, launch_cwd="/r/.claude/worktrees/purrfect")
        sids, how = peer.resolve(self.conn, "purrfect-0a", self.reg())
        self.assertEqual((sorted(s[:8] for s in sids), how), (["647d9639", "77777777"], "worktree"))
        code, _, msg = peer.find(self.conn, "purrfect-0a", self.sessions, reg_fn=self.reg)[:3]
        self.assertEqual(code, peer.AMBIGUOUS)
        self.assertIn("8-char id", msg)

    def test_a_name_two_live_sessions_share_is_left_to_sendmessage(self):
        self.entry(21, "262ac83b-a9e1-4517-901e-54a1b966f008", "Stripe tax")
        self.assertEqual(peer.resolve(self.conn, "Stripe tax [fec9f9]", self.reg()), ([], None))
        self.assertEqual(peer.find(self.conn, "Stripe tax", self.sessions, reg_fn=self.reg)[0], peer.UNKNOWN)


class BaseName(Base):
    """A child's name carries its parent tag (^id/+id): a name or title given without it, or with
    another, still finds it, after every exact pass."""
    KID = "bbbb2222-1111-4222-8333-444444444444"
    KID2 = "cccc3333-1111-4222-8333-444444444444"

    def setUp(self):
        super().setUp()
        self.insert(session_id=self.KID, title="Bench run ^aaaa1111", state="idle")
        self.entry(40, self.KID, "Bench run ^aaaa1111")

    def test_one_match_resolves(self):
        reg = self.reg()
        self.assertEqual(peer.resolve(self.conn, "bench run", reg), ([self.KID], "name without its tag"))
        self.assertEqual(peer.resolve(self.conn, "bench run ^AAAA1111", reg), ([self.KID], "live name"))
        self.assertEqual(peer.resolve(self.conn, "Bench run ^aaaa1111", reg), ([self.KID], "live name"))
        code, name = peer.find(self.conn, "Bench run", self.sessions, reg_fn=self.reg)[:2]
        self.assertEqual((code, name), (peer.FOUND, "Bench run ^aaaa1111"))

    def test_a_tagged_target_takes_the_same_tag_or_none(self):
        self.assertEqual(peer.resolve(self.conn, "Bench run +deadbeef", self.reg()), ([], None))
        self.assertEqual(peer.resolve(self.conn, "Bench run ^deadbeef", self.reg()), ([], None))
        sid = "eeee5555-1111-4222-8333-444444444444"
        self.insert(session_id=sid, title="Renamed child", state="hibernated")
        self.assertEqual(peer.resolve(self.conn, "Renamed child ^deadbeef", self.reg()), ([sid], "name without its tag"))

    def test_the_other_sigil_with_the_right_parent_matches(self):
        for target in ("Bench run +aaaa1111", "bench run +AAAA1111"):
            self.assertEqual(peer.resolve(self.conn, target, self.reg()), ([self.KID], "name without its tag"))
        self.assertTrue(family.same_base("Bench run +aaaa1111", "Bench run ^aaaa1111"))
        self.assertFalse(family.same_base("Bench run +deadbeef", "Bench run ^aaaa1111"))
        self.assertTrue(family.same_base("Bench run ^deadbeef", "Bench run"))
        self.assertTrue(family.same_base("Bench run", "Bench run +deadbeef"))
        self.assertFalse(family.same_base("^aaaa1111", "Bench run ^aaaa1111"))

    def test_a_hibernated_title_matches_too(self):
        sid = "aaaaaaaa-1111-4222-8333-444444444444"
        self.insert(session_id=sid, title="Slice two +aaaa1111", state="hibernated")
        self.assertEqual(peer.resolve(self.conn, "Slice two", self.reg()), ([sid], "name without its tag"))

    def test_several_matches_are_candidates(self):
        self.insert(session_id=self.KID2, title="Bench run +0123abcd", state="idle")
        self.entry(41, self.KID2, "Bench run +0123abcd")
        sids, how = peer.resolve(self.conn, "Bench run", self.reg())
        self.assertEqual((sorted(sids), how), (sorted([self.KID, self.KID2]), "name without its tag"))
        code, name, msg = peer.find(self.conn, "Bench run", self.sessions, reg_fn=self.reg)[:3]
        self.assertEqual((code, name), (peer.AMBIGUOUS, None))
        self.assertIn("bbbb2222", msg)
        self.assertIn("cccc3333", msg)

    def test_exact_passes_come_first(self):
        sid = "bbbbbbbb-1111-4222-8333-444444444444"
        self.insert(session_id=sid, title="Bench run", state="hibernated")
        self.assertEqual(peer.resolve(self.conn, "Bench run", self.reg()), ([sid], "title"))
        self.assertEqual(peer.resolve(self.conn, "^aaaa1111", self.reg()), ([], None))


class Find(Base):
    def setUp(self):
        super().setUp()
        self.sid = "262ac83b-a9e1-4517-901e-54a1b966f008"
        self.insert(session_id=self.sid, title="Singapore accountant search on X", state="hibernated")
        self.t = [0.0]

    def clock(self):
        return self.t[0]

    def sleep(self, s):
        self.t[0] += s

    def requests(self):
        return [tuple(r) for r in self.conn.execute("SELECT kind, session_id FROM requests ORDER BY id")]

    def find(self, target, **kw):
        kw.setdefault("verdict_fn", lambda conn: "fresh")
        return peer.find(self.conn, target, self.sessions, clock=self.clock, sleep=self.sleep,
                         reg_fn=kw.pop("reg_fn", self.reg), **kw)[:3]

    def test_live_session_needs_no_wake(self):
        self.entry(30, self.sid, "parallel-sauteeing-whisper-a4")
        self.assertEqual(self.find("262ac83b")[:2], (peer.FOUND, "parallel-sauteeing-whisper-a4"))
        self.assertEqual(self.requests(), [])

    def test_a_second_sender_waits_on_the_first_wake(self):
        polls = [0]

        def reg():
            polls[0] += 1
            if polls[0] == 2:  # the daemon answered the duplicate while the first wake runs
                self.conn.execute("UPDATE requests SET done_at=?, result=?", (time.time(), "state=resuming"))
            if polls[0] == 4:
                self.entry(33, self.sid, "parallel-sauteeing-whisper-db")
            return self.reg()
        self.assertEqual(self.find("262ac83b", reg_fn=reg)[:2], (peer.FOUND, "parallel-sauteeing-whisper-db"))

    def test_a_queued_wake_is_reused_not_repeated(self):
        self.find("262ac83b", timeout=0)
        self.find("262ac83b", timeout=0)
        self.assertEqual(self.requests(), [("wake-background", self.sid)])

    def test_a_woken_named_session_is_reported_by_its_user_name_not_the_first_derived_one(self):
        polls = [0]

        def reg():
            polls[0] += 1
            if polls[0] == 2:
                self.entry(40, self.sid, "seunghun-lee-60", source="derived")
            if polls[0] == 4:
                self.entry(40, self.sid, "peer wake smoke test", updated=2, source="user")
            return self.reg()
        self.assertEqual(self.find("262ac83b", reg_fn=reg)[:3], (peer.FOUND, "peer wake smoke test", "woke"))

    def test_an_unnamed_session_keeps_its_derived_name_after_the_settle_wait(self):
        polls = [0]

        def reg():
            polls[0] += 1
            if polls[0] >= 2:
                self.entry(41, self.sid, "parallel-sauteeing-whisper-c2", source="derived")
            return self.reg()
        started = self.t[0]
        self.assertEqual(self.find("262ac83b", reg_fn=reg)[:2], (peer.FOUND, "parallel-sauteeing-whisper-c2"))
        self.assertGreaterEqual(self.t[0] - started, peer.NAME_SETTLE_S)

    def test_settle_is_bounded_by_the_entrys_start_and_survives_a_torn_read(self):
        def entry(name, source, started_ms):
            return {"name": name, "nameSource": source, "startedAt": started_ms}
        seq = iter([None, {}, {self.sid: entry("peer wake smoke test", "user", 0)}])
        got = peer.settled_name(self.sid, entry("wt-60", "derived", 0), lambda: next(seq),
                                self.clock, self.sleep, 0.5)
        self.assertEqual(got, "peer wake smoke test")
        self.t[0] = 100.0
        old = entry("wt-61", "derived", 10_000)  # started 90 s before the fake clock: no wait
        self.assertEqual(peer.settled_name(self.sid, old, lambda: {}, self.clock, self.sleep, 0.5), "wt-61")
        self.assertEqual(self.t[0], 100.0)
        young = entry("wt-62", "derived", 99_000)  # 1 s old: waits at most until 2 s more
        self.assertEqual(peer.settled_name(self.sid, young, lambda: None, self.clock, self.sleep, 0.5), "wt-62")
        self.assertLessEqual(self.t[0], 102.5)
        self.assertGreaterEqual(self.t[0], 102.0)

    def test_an_already_live_derived_session_without_start_time_is_not_delayed(self):
        self.entry(42, self.sid, "parallel-sauteeing-whisper-c3", source="derived")
        self.assertEqual(self.find("262ac83b")[:2], (peer.FOUND, "parallel-sauteeing-whisper-c3"))
        self.assertEqual(self.t[0], 0.0)

    def test_which_wake_results_mean_keep_waiting(self):
        for res in ("resumed", "already resuming", "state=resuming", "state=idle",
                    "already running (or identity unknown)"):
            self.assertTrue(peer.still_waking(res), res)
        for res in ("state=ended", "state=superseded", "non-interactive", "tab is running vim", "expired",
                    "unknown request kind"):
            self.assertFalse(peer.still_waking(res), res)

    def test_an_old_queued_wake_is_not_reused(self):
        self.conn.execute("INSERT INTO requests(ts, kind, session_id) VALUES (?,?,?)",
                          (self.clock() - peer.WAKE_REUSE_S - 60, "wake-background", self.sid))
        self.find("262ac83b", timeout=0)
        self.assertEqual(len(self.requests()), 2)

    def test_a_session_caught_mid_eviction_is_woken_once_it_is_hibernated(self):
        self.conn.execute("UPDATE sessions SET state='evicting'")
        polls = [0]

        def reg():
            polls[0] += 1
            if polls[0] == 2:
                self.conn.execute("UPDATE sessions SET state='hibernated'")
            if polls[0] == 4:
                self.entry(34, self.sid, "parallel-sauteeing-whisper-c1")
            return self.reg()
        self.assertEqual(self.find("262ac83b", reg_fn=reg)[:2], (peer.FOUND, "parallel-sauteeing-whisper-c1"))
        self.assertEqual(self.requests(), [("wake-background", self.sid)])

    def test_ambiguous_with_a_live_candidate_the_registry_missed_passes(self):
        self.conn.execute("UPDATE sessions SET launch_cwd='/r/.claude/worktrees/wt', state='idle'")
        self.insert(session_id="88888888-aaaa-4000-8000-000000000000", title="Old", state="ended",
                    ended_at=time.time() - 60, launch_cwd="/r/.claude/worktrees/wt")
        self.assertEqual(self.find("wt-3c")[0], peer.UNKNOWN)
        self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id=?", (self.sid,))
        self.assertEqual(self.find("wt-3c")[0], peer.AMBIGUOUS)

    def test_no_daemon_no_wake_request(self):
        code, _, msg = self.find("262ac83b", verdict_fn=lambda conn: "stale")
        self.assertEqual(code, peer.UNREACHABLE)
        self.assertIn("daemon is not running", msg)
        self.assertEqual(self.requests(), [])

    def test_fails_open_when_it_cannot_see_processes(self):
        self.assertEqual(self.find("262ac83b", reg_fn=lambda: None)[0], peer.UNKNOWN)
        self.assertIsNone(peer.registry(self.sessions, tree={}))
        with mock.patch.object(peer.procs, "ps_tree", side_effect=OSError("ps")):
            self.assertIsNone(peer.registry(self.sessions))
        self.assertEqual(self.requests(), [])

    def test_writer_queues_while_conn_stays_read_only(self):
        opened = []

        def writer():
            opened.append(1)
            return self.conn
        self.find("262ac83b", timeout=0, writer=writer)
        self.assertEqual(opened, [1])
        self.assertEqual(len(self.requests()), 1)

    def test_hibernated_session_is_woken_in_the_background_and_its_new_name_returned(self):
        polls = [0]

        def reg():
            polls[0] += 1
            if polls[0] == 3:
                self.entry(31, self.sid, "parallel-sauteeing-whisper-db")
            return self.reg()
        code, name, msg = self.find("262ac83b", reg_fn=reg)
        self.assertEqual((code, name, msg), (peer.FOUND, "parallel-sauteeing-whisper-db", "woke"))
        self.assertEqual(self.requests(), [("wake-background", self.sid)])

    def test_a_refused_wake_reports_the_daemons_reason_at_once(self):
        def reg():
            self.conn.execute("UPDATE requests SET done_at=?, result=?", (time.time(), "tab is running vim"))
            return self.reg()
        code, name, msg = self.find("262ac83b", reg_fn=reg)
        self.assertEqual(code, peer.UNREACHABLE)
        self.assertIn("tab is running vim", msg)
        self.assertLess(self.t[0], 1.0)

    def test_timeout(self):
        code, _, msg = self.find("262ac83b", timeout=2, step=0.5)
        self.assertEqual(code, peer.UNREACHABLE)
        self.assertIn("not reachable after 2s", msg)
        self.assertGreaterEqual(self.t[0], 2)

    def test_no_wake_and_other_states(self):
        self.assertEqual(self.find("262ac83b", wake=False)[0], peer.UNREACHABLE)
        self.assertEqual(self.requests(), [])
        self.conn.execute("UPDATE sessions SET state='idle'")
        code, _, msg = self.find("262ac83b")
        self.assertEqual(code, peer.UNKNOWN)
        self.assertIn("left to SendMessage", msg)
        self.conn.execute("UPDATE sessions SET state='ended', ended_at=?", (time.time(),))
        code, _, msg = self.find(self.sid)
        self.assertEqual(code, peer.GONE_FOR_GOOD)
        self.assertIn("claude --resume %s" % self.sid, msg)
        self.assertEqual(self.find("nobody")[0], peer.UNKNOWN)

    def test_cmd_prints_only_the_name_on_stdout(self):
        self.entry(32, self.sid, "parallel-sauteeing-whisper-a4")
        out, err = [], []
        a = argparse.Namespace(target="Singapore accountant search on X", no_wake=False, timeout=1, json=False)
        cfg = mock.Mock()
        cfg.path = lambda k: self.sessions
        real = peer.registry
        with mock.patch.object(peer, "registry", lambda d: real(self.sessions, tree=self.tree)):
            self.assertEqual(peer.cmd(cfg, self.conn, a, out=out.append, err=err.append), 0)
            self.assertEqual(out, ["parallel-sauteeing-whisper-a4"])
            a.json, out[:] = True, []
            peer.cmd(cfg, self.conn, a, out=out.append, err=err.append)
            got = json.loads(out[0])
            self.assertEqual((got["name"], got["session_id"], got["title"]),
                             ("parallel-sauteeing-whisper-a4", self.sid, "Singapore accountant search on X"))


class BackgroundWake(TempEnv):
    def test_new_tab_puts_the_selection_back_only_for_a_background_wake(self):
        class Session(object):
            def __init__(self, guid):
                self.session_id, self.sent = guid, []

            async def async_send_text(self, text):
                self.sent.append(text)

        class Tab(object):
            def __init__(self, tid, win):
                self.tab_id, self.win = tid, win
                self.sessions = [Session("G-" + tid)]
                self.current_session = None

            async def async_select(self, order_window_front=True):
                self.win.selected = self
                self.win.selects.append((self.tab_id, order_window_front))

        class Window(object):
            def __init__(self):
                self.selects = []
                self.selected = Tab("mine", self)

            @property
            def current_tab(self):
                return self.selected

            async def async_create_tab(self):
                self.selected = Tab("new%d" % len(self.selects), self)
                return self.selected

        class App(object):
            def __init__(self):
                self.current_terminal_window = Window()

        app = App()
        arun(D.ItermTabs(app, None).new_tab("resume\r", select=False))
        w = app.current_terminal_window
        self.assertEqual((w.selected.tab_id, w.selects), ("mine", [("mine", False)]))
        app2 = App()
        arun(D.ItermTabs(app2, None).new_tab("resume\r"))
        self.assertEqual(app2.current_terminal_window.selects, [])
        self.assertTrue(app2.current_terminal_window.selected.tab_id.startswith("new"))

    def test_wake_background_request_opens_its_tab_without_selecting_it(self):
        self.insert(session_id="hib", state="hibernated", iterm_guid=None, cwd="/w/x", title="T",
                    evicted_at=time.time() - 600)
        d = D.Daemon(self.cfg, self.conn, None, None, False)

        async def ident(r):
            return D.procs.GONE
        d.identity = ident
        opened = []

        class Tabs(object):
            async def new_tab(self, text, select=True):
                opened.append((text, select))
                return "G-new"
        d.tabs = Tabs()
        with mock.patch.object(D.procs, "free_pct", lambda: 50.0):
            res = arun(d.do_request({"id": 1, "kind": "wake-background", "session_id": "hib", "ts": time.time()}))
            self.assertEqual(res, "resumed")
            self.assertEqual(len(opened), 1)
            self.assertFalse(opened[0][1])
            ledger.mark_hibernated(self.conn, "hib", only_from=("resuming",))
            arun(d.do_request({"id": 2, "kind": "wake", "session_id": "hib", "ts": time.time()}))
            self.assertTrue(opened[1][1])
            ledger.mark_hibernated(self.conn, "hib", only_from=("resuming",))
            stale = {"id": 3, "kind": "wake-background", "session_id": "hib"}
            self.assertEqual(arun(d.do_request(dict(stale, ts=d.started_at - 1))), "expired")
            d.started_at = time.time() - 3600
            self.assertEqual(arun(d.do_request(dict(stale, ts=time.time() - D.WAKE_BACKGROUND_TTL_S - 1))),
                             "expired")
            self.assertEqual(len(opened), 2)


class SpawnTitle(TempEnv):
    def test_cc_tabs_new_records_the_name_as_the_title(self):
        self.insert(session_id="new-sid", tty="ttys200", title=None, started_at=time.time() + 1)

        class S(object):
            session_id = "G"

            async def async_get_variable(self, name):
                return "/dev/ttys200"

        async def made(app, line, guid, typed=None):
            return S()
        a = T.build_parser().parse_args(["new", "Stripe tax", "--prompt", "hello", "--cwd", self.tmp])
        with mock.patch.object(T, "iterm_running", return_value=True), \
                mock.patch.object(T, "new_in_app", made), \
                mock.patch.object(T, "with_app", lambda cfg, fn: arun(fn(None))), \
                mock.patch.object(T, "NEW_WAIT_S", 0), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": ""}), \
                mock.patch("sys.stdout"):
            self.assertEqual(T.cmd_new(self.cfg, self.conn, a), 0)
        self.assertEqual(ledger.get(self.conn, "new-sid")["title"], "Stripe tax")


class FollowClear(Base):
    """A session /clear replaced is reached under its successor's id (dotclaude#535 phase 2)."""
    OLD = "aaaa1111-1111-4222-8333-444444444444"
    NEW = "aaaa9999-1111-4222-8333-444444444444"
    PROC = {"pid": 4100, "pid_start": 1700000000, "tty": "ttys041", "interactive": True}

    def start(self, sid, source, now):
        ledger.apply_event(self.conn, "SessionStart", {"session_id": sid, "source": source,
                                                       "session_title": "Parent task"}, dict(self.PROC), now)

    def find(self, target):
        return peer.find(self.conn, target, self.sessions, reg_fn=self.reg, verdict_fn=lambda c: "fresh",
                         clock=lambda: 0.0, sleep=lambda s: None)

    def test_an_old_id_reaches_the_live_successor(self):
        self.start(self.OLD, "startup", 100.0)
        self.start(self.NEW, "clear", 200.0)
        self.entry(4100, self.NEW, "Parent task")
        code, name, msg, sid, _ = self.find("aaaa1111")
        self.assertEqual((code, name, sid), (peer.FOUND, "Parent task", self.NEW))
        third = "aaaa7777-1111-4222-8333-444444444444"
        self.start(third, "clear", 300.0)
        self.entry(4100, third, "Parent task")
        self.assertEqual(self.find("aaaa1111")[3], third)
        self.assertEqual(ledger.successor(self.conn, self.OLD), third)

    def test_an_in_app_resume_is_not_followed(self):
        self.start(self.OLD, "startup", 100.0)
        self.start(self.NEW, "resume", 200.0)
        self.assertEqual(self.find("aaaa1111")[0], peer.GONE_FOR_GOOD)
        self.assertEqual(ledger.successor(self.conn, self.OLD), self.OLD)

    def test_a_loop_is_guarded(self):
        for sid in (self.OLD, self.NEW):
            self.insert(session_id=sid, state="superseded", ended_at=1.0, title="Looped")
        for sid, by, ts in ((self.OLD, self.NEW, 10.0), (self.NEW, self.OLD, 20.0)):
            ledger.add_event(self.conn, sid, "superseded", {"by": by}, ts)
            ledger.add_event(self.conn, by, "SessionStart", {"source": "clear"}, ts)
        self.assertEqual(ledger.successor(self.conn, self.OLD), self.OLD)
        self.assertEqual(self.find("aaaa1111")[0], peer.GONE_FOR_GOOD)

    def test_the_resend_after_an_old_id_reports_to_the_new_parent(self):
        self.start(self.OLD, "startup", 100.0)
        kid = "bbbb2222-1111-4222-8333-444444444444"
        ledger.add_link(self.conn, kid, self.OLD, "independent")
        self.start(self.NEW, "clear", 200.0)
        self.entry(4100, self.NEW, "Parent task")
        a = argparse.Namespace(target="aaaa1111", no_wake=False, timeout=1.0, json=False, from_sid=kid,
                               note="DONE: finished")
        out = []
        real = peer.registry
        with mock.patch.object(peer, "registry", lambda d: real(self.sessions, tree=self.tree)):
            self.assertEqual(peer.cmd(self.cfg, self.conn, a, out=out.append, err=out.append), peer.FOUND)
            self.assertEqual(ledger.report_summary(self.conn, kid), (None, False), "the hook denies; no send yet")
            a.target = "Parent task"
            self.assertEqual(peer.cmd(self.cfg, self.conn, a, out=out.append, err=out.append), peer.FOUND)
        self.assertEqual(out, ["Parent task", "Parent task"])
        rep, done = ledger.report_summary(self.conn, kid)
        self.assertEqual((rep["parent_sid"], rep["kind"], done), (self.NEW, "DONE", True))
