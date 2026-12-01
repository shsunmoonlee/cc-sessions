"""dotclaude#258: a woken session the daemon re-hibernated minutes later. A resume whose
SessionStart never landed timed out alive without resumed_at (no cooldown), and the focus
wake never stamped last_focus_at. Plus language servers counted as work."""
import asyncio
import time

from helpers import TempEnv, load_daemon
from test_daemon import FakeApp, FakeSession

from ccsessions import ledger, procs

D = load_daemon()


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class ResumeTimeout(TempEnv):
    def guard(self, row, now):
        return D.guard_reason(row, now=now, cfg=self.cfg,
                              focus_state={"tty_guid": {"ttys001": "G1"}, "visible_ttys": set()},
                              pending_fn=lambda r: {"pending": [], "has_user": True},
                              children_fn=lambda r: [], identity_fn=lambda r: None,
                              activity_fn=lambda r: now - 3600, evictions_today={},
                              hook_failed=set(), explicit=False)

    def test_alive_timeout_goes_idle_with_resumed_at_now(self):
        now = time.time()
        self.insert(session_id="woke", state="resuming", state_since=now - 200, resumed_at=None,
                    last_focus_at=None, transcript=self.transcript("woke", []))
        out = D.expire_resuming(self.conn, self.cfg, now, {"woke": procs.ALIVE})
        self.assertEqual(out, [("woke", "idle")])
        r = ledger.get(self.conn, "woke")
        self.assertEqual((r["state"], r["state_since"], r["resumed_at"]), ("idle", now, now))
        # past the idle threshold but inside the cooldown: the idle pass must keep it
        later = now + (float(self.cfg["idle_min"]) + 1) * 60
        self.assertTrue(self.guard(r, later).startswith("cooldown (resumed"), self.guard(r, later))

    def test_gone_timeout_hibernates_and_unknown_waits(self):
        now = time.time()
        self.insert(session_id="gone", state="resuming", state_since=now - 200)
        self.insert(session_id="unk", state="resuming", state_since=now - 200)
        out = D.expire_resuming(self.conn, self.cfg, now, {"gone": procs.GONE, "unk": procs.UNKNOWN})
        self.assertEqual(out, [("gone", "hibernated")])
        self.assertEqual(ledger.state_of(self.conn, "gone"), "hibernated")
        self.assertIsNone(ledger.get(self.conn, "gone")["resumed_at"])
        self.assertEqual(ledger.state_of(self.conn, "unk"), "resuming")

    def test_timeout_line_names_each_session_and_outcome(self):
        line = D.expired_summary([("aaaa1111-1111", "idle"), ("bbbb2222-2222", "hibernated")])
        self.assertEqual(line, "2 resuming row(s) timed out: aaaa1111 -> idle, bbbb2222 -> hibernated")


class FocusWake(TempEnv):
    def daemon(self):
        d = D.Daemon(self.cfg, self.conn, FakeApp([]), None, False)

        async def ident(r):
            return procs.GONE
        d.identity = ident
        return d

    def test_focus_wake_stamps_last_focus_at(self):
        self.insert(session_id="hib", tty="ttys002", state="hibernated", iterm_guid="G2",
                    evicted_at=time.time() - 600, pid=222, cwd="/w/x", title="T",
                    last_focus_at=time.time() - 3 * 86400)
        before = time.time()
        s = FakeSession("G2", "ttys002")
        arun(self.daemon().on_focus(s))
        self.assertEqual(len(s.sent), 1)
        r = ledger.get(self.conn, "hib")
        self.assertEqual(r["state"], "resuming")
        self.assertGreaterEqual(r["last_focus_at"], before)
        self.assertEqual(r["last_focus_at"], r["state_since"])  # the same `now` as begin_resume
        self.assertEqual(r["iterm_guid"], "G2")

    def test_a_lost_resume_race_does_not_stamp(self):
        old = time.time() - 3 * 86400
        self.insert(session_id="hib", tty="ttys002", state="hibernated", iterm_guid="G2",
                    evicted_at=time.time() - 600, pid=222, cwd="/w/x", title="T", last_focus_at=old)
        d = self.daemon()
        conn = self.conn

        async def ident(r):
            ledger.begin_resume(conn, "hib")  # the wake path took it during this await
            return procs.GONE
        d.identity = ident
        arun(d.on_focus(FakeSession("G2", "ttys002")))
        self.assertEqual(ledger.get(self.conn, "hib")["last_focus_at"], old)


class LanguageServerHelpers(TempEnv):
    LSP = ["/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/sourcekit-lsp",
           "node /opt/homebrew/lib/node_modules/typescript-language-server/lib/cli.mjs --stdio",
           "node /usr/local/bin/pyright-langserver --stdio",
           "/opt/go/bin/gopls serve",
           "/opt/cargo/bin/rust-analyzer",
           "/opt/homebrew/opt/llvm/bin/clangd --background-index",
           "node /x/vscode-json-language-server --stdio"]
    WORK = ["python3 server.py", "rg foo", "go build ./...", "cargo run", "clang -c x.c",
            "node server.js", "make test"]

    def test_language_servers_are_helpers(self):
        for cmd in self.LSP:
            table = {10: (1, 1, "claude"), 11: (10, 1, cmd), 12: (11, 1, "child-of-the-server")}
            self.assertEqual(procs.working_children(10, table, self.cfg["helper_patterns"]), [], cmd)

    def test_ordinary_commands_stay_work(self):
        for cmd in self.WORK:
            table = {10: (1, 1, "claude"), 11: (10, 1, cmd)}
            self.assertEqual(procs.working_children(10, table, self.cfg["helper_patterns"]),
                             [cmd.split()[0]], cmd)
