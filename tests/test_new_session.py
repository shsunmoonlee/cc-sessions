"""A session started with a prompt is interactive (exact argv, not ps text), and `cc-tabs new`
opens one the way a person would: a new tab in the spawner's window, `claude -n` typed there."""
import asyncio
import contextlib
import io
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from helpers import REAL_PROC_ARGV, REPO, TempEnv, load_path

from ccsessions import cli, ledger, procs

T = load_path("cc_tabs_new", os.path.join(REPO, "bin", "cc-tabs"))

PROMPT = ("Stripe tax: research only.\n1. Claim it: `work add \"Stripe tax\" -l repo -p P1`\n"
          "2. --output-format stream-json is not a flag here; neither is --print=x or $HOME or `x`.")


def procargs2(argv, exec_path="/usr/local/bin/claude", env=("HOME=/x", "TERM=xterm")):
    body = exec_path.encode() + b"\0\0\0\0" + b"".join(a.encode() + b"\0" for a in argv)
    return struct.pack("i", len(argv)) + body + b"".join(e.encode() + b"\0" for e in env)


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Argv(unittest.TestCase):
    def test_procargs2_layout(self):
        argv = ["claude", "-n", "Stripe tax", PROMPT, "--worktree"]
        self.assertEqual(procs.parse_procargs2(procargs2(argv)), argv)
        self.assertIsNone(procs.parse_procargs2(b""))
        self.assertIsNone(procs.parse_procargs2(struct.pack("i", 0) + b"/bin/x\0"))
        self.assertIsNone(procs.parse_procargs2(struct.pack("i", 3) + b"/bin/x\0a\0"))

    def test_prompt_text_is_never_a_flag(self):
        self.assertTrue(procs.is_interactive_argv(["claude", "-n", "Stripe tax", PROMPT, "--worktree"]))
        self.assertTrue(procs.is_interactive_argv(["claude", "--", "-p"]))
        self.assertFalse(procs.is_interactive_command("claude a -- b -p"))
        self.assertTrue(procs.is_interactive_argv(["claude"]))
        self.assertTrue(procs.is_interactive_argv(None))
        self.assertFalse(procs.is_interactive_argv(["claude", "-p", "hello"]))
        self.assertFalse(procs.is_interactive_argv(["claude", "--print=x"]))
        self.assertFalse(procs.is_interactive_argv(["claude", "--output-format", "stream-json"]))
        self.assertFalse(procs.is_interactive_argv(["claude", "--input-format=stream-json"]))
        self.assertFalse(procs.is_interactive_argv(["claude", "--sdk-url", "ws://x"]))
        # the ps text of the same launch is what misread it before
        self.assertFalse(procs.is_interactive_command("claude -n Stripe tax " + PROMPT.replace("\n", " ")))

    @unittest.skipUnless(sys.platform == "darwin", "KERN_PROCARGS2 is macOS")
    def test_reads_this_process(self):
        argv = REAL_PROC_ARGV(os.getpid())
        self.assertTrue(argv and "python" in os.path.basename(argv[0]).lower(), argv)
        self.assertIsNone(REAL_PROC_ARGV(0x7FFFFFF0))

    def test_hook_uses_exact_argv_and_falls_back_to_ps(self):
        info = {"tty": "ttys113", "pid_start": 1000, "command": "claude -n x do -p P1 next"}
        with mock.patch.object(procs, "find_claude", return_value=74001), \
                mock.patch.object(procs, "ps_tree", return_value={}), \
                mock.patch.object(procs, "proc_info", return_value=info):
            with mock.patch.object(procs, "proc_argv", return_value=["claude", "-n", "x", "do -p P1 next"]):
                self.assertTrue(cli.find_proc(1)["interactive"])
            with mock.patch.object(procs, "proc_argv", return_value=None):
                self.assertFalse(cli.find_proc(1)["interactive"])
            with mock.patch.object(procs, "proc_argv", return_value=["claude", "-p", "x"]):
                self.assertFalse(cli.find_proc(1)["interactive"])
        # ps text that already says interactive is trusted: no extra sysctl on the hook's path
        plain = dict(info, command="claude --resume abc")
        with mock.patch.object(procs, "find_claude", return_value=74001), \
                mock.patch.object(procs, "ps_tree", return_value={}), \
                mock.patch.object(procs, "proc_info", return_value=plain), \
                mock.patch.object(procs, "proc_argv") as argv:
            self.assertTrue(cli.find_proc(1)["interactive"])
            argv.assert_not_called()


class Line(unittest.TestCase):
    def test_typed_line_passes_name_and_prompt_whole(self):
        d = tempfile.mkdtemp(prefix="ccs-new-")
        self.addCleanup(subprocess.run, ["rm", "-rf", d])
        root = os.path.join(d, "my repo's dir")
        os.makedirs(root)
        pf = os.path.join(d, "brief $x.txt")
        with open(pf, "w") as fh:
            fh.write(PROMPT + "\n")
        name = "Stripe tax \"it's\" $(no)"
        line = T.new_line(root, name, pf)
        script = ('claude() { printf "%%s\\n" "$PWD" "$#"; for a in "$@"; do printf "%%s\\0" "$a"; done; }; %s'
                  % line)
        out = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=10).stdout
        pwd, argc, rest = out.split("\n", 2)
        self.assertEqual(os.path.realpath(pwd), os.path.realpath(root))
        self.assertEqual(int(argc), 3)
        self.assertEqual(rest.split("\0")[:3], ["-n", name, PROMPT])

    def test_no_prompt(self):
        self.assertEqual(T.new_line("/r", "x y", None), "cd /r && claude -n 'x y'")

    def test_typed_line_with_a_session_id_and_a_tag(self):
        d = tempfile.mkdtemp(prefix="ccs-new-")
        self.addCleanup(subprocess.run, ["rm", "-rf", d])
        pf = os.path.join(d, "brief.txt")
        with open(pf, "w") as fh:
            fh.write(PROMPT + "\n")
        sid = "c0ffee00-1111-4222-8333-444444444444"
        line = T.new_line(d, "Bench run +aaaa1111", pf, sid)
        self.assertIn("claude -n 'Bench run +aaaa1111' --session-id %s \"$(cat " % sid, line)
        script = 'claude() { for a in "$@"; do printf "%%s\\0" "$a"; done; }; %s' % line
        out = subprocess.run(["/bin/bash", "-c", script], capture_output=True, text=True, timeout=10).stdout
        self.assertEqual(out.split("\0")[:5], ["-n", "Bench run +aaaa1111", "--session-id", sid, PROMPT])
        self.assertEqual(T.new_line("/r", "x y", None, None), T.new_line("/r", "x y", None))

    def test_repo_root_is_the_main_checkout(self):
        ok = lambda out: (lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
        self.assertEqual(T.repo_root("/r/.claude/worktrees/w", run=ok("/r/.git\n")), "/r")
        self.assertEqual(T.repo_root("/x", run=ok("/srv/bare.git\n")), "/x")
        self.assertEqual(T.repo_root("/x", run=lambda *a, **k: subprocess.CompletedProcess(a, 128, "", "no")), "/x")

        def boom(*a, **k):
            raise OSError("no git")
        self.assertEqual(T.repo_root("/x", run=boom), "/x")

    def test_refusals(self):
        ok = T.new_refusal("Stripe tax", "/r", "/r/p.txt", PROMPT)
        self.assertIsNone(ok)
        self.assertIsNone(T.new_refusal("x", "/r", None, None))
        self.assertIn("empty", T.new_refusal("", "/r", None, None))
        self.assertIn("control", T.new_refusal("a\tb", "/r", None, None))
        self.assertIn("control", T.new_refusal("a", "/r\x03", None, None))
        self.assertIn("control", T.new_refusal("a", "/r", "/p\n.txt", "hi"))
        self.assertIn("empty", T.new_refusal("a", "/r", None, " \n"))
        self.assertIn("'-'", T.new_refusal("a", "/r", None, "- step one"))
        self.assertIn("'-'", T.new_refusal("a", "/r", None, "---\nfront: matter\n---\n"))
        self.assertIsNone(T.new_refusal("a", "/r", None, " - indented is a word to claude"))

    def test_spawner_guid(self):
        self.assertEqual(T.spawner_guid({"ITERM_SESSION_ID": "w1t107p0:ABC-1"}), "ABC-1")
        self.assertIsNone(T.spawner_guid({}))
        self.assertIsNone(T.spawner_guid({"ITERM_SESSION_ID": "garbage"}))


class FakeSession(object):
    def __init__(self, guid, tty=None):
        self.session_id, self.tty, self.sent = guid, tty, []

    async def async_get_variable(self, name):
        return self.tty if name == "tty" else None

    async def async_send_text(self, text):
        self.sent.append(text)


class FakeTab(object):
    def __init__(self, tab_id, sessions, win):
        self.tab_id, self.sessions, self.win = tab_id, sessions, win
        self.current_session = sessions[0]

    async def async_select(self, order_window_front=True):
        self.win.select_calls.append((self.tab_id, order_window_front))
        if self.win.select_error:
            raise self.win.select_error
        self.win.selected = self


class FakeWindow(object):
    def __init__(self, guids, current=0):
        self.tabs = [FakeTab("t-%s" % g, [FakeSession(g)], self) for g in guids]
        self.selected = self.tabs[current] if self.tabs else None
        self.select_calls = []
        self.select_error = None
        self.new_tty = "/dev/ttys200"

    @property
    def current_tab(self):
        return self.selected

    async def async_create_tab(self):
        t = FakeTab("t-new%d" % len(self.tabs), [FakeSession("NEW%d" % len(self.tabs), self.new_tty)], self)
        self.tabs.append(t)
        self.selected = t
        return t


class FakeApp(object):
    def __init__(self, windows):
        self.terminal_windows = windows

    @property
    def current_terminal_window(self):
        return self.terminal_windows[0] if self.terminal_windows else None


class NewTab(unittest.TestCase):
    def test_opens_in_the_spawners_window_and_keeps_its_selection(self):
        front, mine = FakeWindow(["A"]), FakeWindow(["B", "ME", "C"], current=1)
        app = FakeApp([front, mine])
        self.assertIs(T.target_window(app, "ME"), mine)
        self.assertIs(T.target_window(app, "nope"), front)
        self.assertIs(T.target_window(app, None), front)
        s = arun(T.new_in_app(app, "cd /r && claude -n x", "ME"))
        self.assertEqual(s.session_id, "NEW3")
        self.assertEqual(mine.tabs[-1].sessions[0].sent, ["cd /r && claude -n x\r"])
        self.assertEqual(mine.selected.tab_id, "t-ME")
        self.assertEqual(mine.select_calls, [("t-ME", False)])
        self.assertEqual(len(front.tabs), 1)

    def test_a_failed_reselect_still_reports_the_started_session(self):
        mine = FakeWindow(["ME"])
        mine.select_error = RuntimeError("iTerm2 said no")
        s = arun(T.new_in_app(FakeApp([mine]), "line", "ME"))
        self.assertEqual(s.sent, ["line\r"])

    def test_no_window(self):
        self.assertIsNone(arun(T.new_in_app(FakeApp([]), "x", None)))

    def test_typed_is_set_the_moment_the_line_is_sent(self):
        mine = FakeWindow(["ME"])
        mine.select_error = asyncio.CancelledError()
        typed = []
        with self.assertRaises(asyncio.CancelledError):
            arun(T.new_in_app(FakeApp([mine]), "line", "ME", typed))
        self.assertEqual([s.sent for s in typed], [["line\r"]])
        typed = []
        self.assertIsNone(arun(T.new_in_app(FakeApp([]), "x", None, typed)))
        self.assertEqual(typed, [])


class PromptsAndWait(TempEnv):
    def test_saved_prompt_is_private_and_old_ones_are_swept(self):
        now = time.time()
        old = T.save_prompt(self.cfg, "old", now=now - 8 * 86400)
        os.utime(old, (now - 8 * 86400, now - 8 * 86400))
        p = T.save_prompt(self.cfg, PROMPT, now=now)
        self.assertFalse(os.path.exists(old))
        with open(p) as fh:
            self.assertEqual(fh.read(), PROMPT)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def _row(self, sid, tty, started):
        self.conn.execute("INSERT INTO sessions(session_id, state, tty, started_at) VALUES (?,?,?,?)",
                          (sid, "idle", tty, started))

    def test_wait_finds_the_new_row_on_the_tty(self):
        now = time.time()
        s = FakeSession("NEW", "/dev/ttys200")
        self._row("old-on-tty", "ttys200", now - 3600)
        self._row("other-tty", "ttys201", now)
        self.assertEqual(arun(T.wait_for_row(self.conn, s, now, timeout=0, step=0)), (None, "ttys200"))
        self._row("new-one", "ttys200", now + 1)
        row, tty = arun(T.wait_for_row(self.conn, s, now, timeout=0, step=0))
        self.assertEqual((row["session_id"], tty), ("new-one", "ttys200"))

    def test_wait_asks_for_a_late_tty_again(self):
        now = time.time()
        self._row("new-one", "ttys200", now + 1)
        s = FakeSession("NEW", None)
        ticks = iter(range(100))

        async def late():
            s.tty = "/dev/ttys200"
        orig = T.asyncio.sleep

        async def sleep(step):
            await late()
            await orig(0)
        with mock.patch.object(T.asyncio, "sleep", sleep):
            row, tty = arun(T.wait_for_row(self.conn, s, now, timeout=5, step=0, clock=lambda: next(ticks)))
        self.assertEqual((row["session_id"], tty), ("new-one", "ttys200"))
        self.assertEqual(arun(T.wait_for_row(self.conn, FakeSession("X", None), now, timeout=0, step=0)), (None, None))

    def _run_new(self, app, argv, env):
        out, err = io.StringIO(), io.StringIO()
        a = T.build_parser().parse_args(["new"] + argv)
        env = dict({"CLAUDE_CODE_SESSION_ID": ""}, **env)
        with mock.patch.object(T, "iterm_running", return_value=True), \
                mock.patch.object(T, "with_app", lambda cfg, fn: arun(fn(app))), \
                mock.patch.dict(os.environ, env), \
                mock.patch.object(T, "NEW_WAIT_S", 0), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = T.cmd_new(self.cfg, self.conn, a)
        return rc, out.getvalue(), err.getvalue()

    def test_cmd_new_end_to_end_with_fake_iterm(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", repo], check=True)
        pf = os.path.join(self.tmp, "brief.txt")
        with open(pf, "w") as fh:
            fh.write(PROMPT)
        front, mine = FakeWindow(["A"]), FakeWindow(["B", "ME"], current=1)
        self._row("sid-new", "ttys200", time.time() + 1)
        rc, out, err = self._run_new(FakeApp([front, mine]), ["Stripe tax", "--prompt-file", pf, "--cwd", repo],
                                     {"ITERM_SESSION_ID": "w1t1p0:ME"})
        self.assertEqual(rc, 0, err)
        self.assertIn('started sid-new "Stripe tax" in ttys200', out)
        sent = mine.tabs[-1].sessions[0].sent
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("cd %s && claude -n 'Stripe tax' \"$(cat " % os.path.realpath(repo))
                        or sent[0].startswith("cd %s && claude -n 'Stripe tax' \"$(cat " % repo), sent[0])
        self.assertEqual(len(front.tabs), 1)
        self.assertEqual(mine.selected.tab_id, "t-ME")

    def test_cmd_new_without_a_parent_types_todays_line(self):
        pf = os.path.join(self.tmp, "brief.txt")
        with open(pf, "w") as fh:
            fh.write(PROMPT)
        mine = FakeWindow(["ME"])
        self._row("sid-new", "ttys200", time.time() + 1)
        rc, out, _ = self._run_new(FakeApp([mine]), ["Stripe tax", "--prompt-file", pf, "--cwd", self.tmp], {})
        self.assertEqual(rc, 0)
        self.assertEqual(mine.tabs[-1].sessions[0].sent, [T.new_line(T.repo_root(self.tmp), "Stripe tax", pf) + "\r"])
        self.assertEqual(out, 'started sid-new "Stripe tax" in ttys200 (%s)\n' % T.repo_root(self.tmp))
        self.assertEqual(ledger.all_links(self.conn), {})

    def test_a_cancel_after_typing_keeps_the_link(self):
        mine = FakeWindow(["ME"])
        mine.select_error = asyncio.CancelledError()
        parent = "aaaa1111-1111-4222-8333-444444444444"
        with self.assertRaises(asyncio.CancelledError):
            self._run_new(FakeApp([mine]), ["Bench run", "--cwd", self.tmp],
                          {"CLAUDE_CODE_SESSION_ID": parent, "ITERM_SESSION_ID": "w0t0p0:ME"})
        self.assertEqual(len(mine.tabs[-1].sessions[0].sent), 1)
        [link] = ledger.all_links(self.conn).values()
        self.assertEqual((link["parent_sid"], link["name"]), (parent, "Bench run ^aaaa1111"))

    def test_a_cancel_before_typing_drops_the_link(self):
        mine = FakeWindow(["ME"])

        async def cancelled():
            raise asyncio.CancelledError()
        mine.async_create_tab = cancelled
        with self.assertRaises(asyncio.CancelledError):
            self._run_new(FakeApp([mine]), ["Bench run", "--cwd", self.tmp],
                          {"CLAUDE_CODE_SESSION_ID": "aaaa1111-1111-4222-8333-444444444444"})
        self.assertEqual(ledger.all_links(self.conn), {})

    def test_cmd_new_refuses_before_opening_a_tab_and_reports_no_start(self):
        mine = FakeWindow(["ME"])
        rc, _, err = self._run_new(FakeApp([mine]), ["x", "--prompt", "- step one", "--cwd", self.tmp], {})
        self.assertEqual(rc, 2)
        self.assertEqual(len(mine.tabs), 1)
        mine.new_tty = "/dev/ttys999"
        rc, _, err = self._run_new(FakeApp([mine]), ["x", "--prompt", "hello", "--cwd", self.tmp], {})
        self.assertEqual(rc, 3)
        self.assertIn("saw no session start", err)


if __name__ == "__main__":
    unittest.main()
