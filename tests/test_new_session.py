"""A session started with a prompt is interactive (exact argv, not ps text), and `cc-tabs new`
opens one the way a person would: a new tab in the spawner's window, `claude -n` typed there."""
import asyncio
import json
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

    def test_repo_root_is_the_main_checkout(self):
        ok = lambda out: (lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
        self.assertEqual(T.repo_root("/r/.claude/worktrees/w", run=ok("/r/.git\n")), "/r")
        self.assertEqual(T.repo_root("/x", run=ok("/srv/bare.git\n")), "/x")
        self.assertEqual(T.repo_root("/x", run=lambda *a, **k: subprocess.CompletedProcess(a, 128, "", "no")), "/x")

        def boom(*a, **k):
            raise OSError("no git")
        self.assertEqual(T.repo_root("/x", run=boom), "/x")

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
        self.win.selected = self
        self.win.select_calls.append((self.tab_id, order_window_front))


class FakeWindow(object):
    def __init__(self, guids, current=0):
        self.tabs = [FakeTab("t-%s" % g, [FakeSession(g)], self) for g in guids]
        self.selected = self.tabs[current] if self.tabs else None
        self.select_calls = []

    @property
    def current_tab(self):
        return self.selected

    async def async_create_tab(self):
        t = FakeTab("t-new%d" % len(self.tabs), [FakeSession("NEW%d" % len(self.tabs), "/dev/ttys200")], self)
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
        tty, guid = arun(T.new_in_app(app, "cd /r && claude -n x", "ME"))
        self.assertEqual((tty, guid), ("ttys200", "NEW3"))
        self.assertEqual(mine.tabs[-1].sessions[0].sent, ["cd /r && claude -n x\r"])
        self.assertEqual(mine.selected.tab_id, "t-ME")
        self.assertEqual(mine.select_calls, [("t-ME", False)])
        self.assertEqual(len(front.tabs), 1)

    def test_no_window(self):
        self.assertIsNone(arun(T.new_in_app(FakeApp([]), "x", None)))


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
        self._row("old-on-tty", "ttys200", now - 3600)
        self._row("other-tty", "ttys201", now)
        self.assertIsNone(arun(T.wait_for_row(self.conn, "ttys200", now, timeout=0, step=0)))
        self._row("new-one", "ttys200", now + 1)
        self.assertEqual(arun(T.wait_for_row(self.conn, "ttys200", now, timeout=0, step=0))["session_id"], "new-one")
        self.assertIsNone(arun(T.wait_for_row(self.conn, None, now, timeout=0, step=0)))


if __name__ == "__main__":
    unittest.main()
