"""Parent and child sessions: the link, the name tag rendered from it, the SessionStart blocks,
`children` / `parent`, and `cc-tabs new` recording the link before the tab opens."""
import argparse
import asyncio
import contextlib
import io
import json
import os
import sys
import time
from unittest import mock

from helpers import REPO, TempEnv, load_path

from ccsessions import cli, family, ledger

T = load_path("cc_tabs_family", os.path.join(REPO, "bin", "cc-tabs"))

P = "aaaa1111-1111-4222-8333-444444444444"
G = "dddd4444-1111-4222-8333-444444444444"
C = "bbbb2222-1111-4222-8333-444444444444"
C2 = "cccc3333-1111-4222-8333-444444444444"
IND = {"parent_sid": P, "relation": "independent"}
DEP = {"parent_sid": P, "relation": "dependent"}


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class Tags(TempEnv):
    def test_tag_and_tagged(self):
        self.assertEqual(family.tag(IND), "^aaaa1111")
        self.assertEqual(family.tag(DEP), "+aaaa1111")
        self.assertEqual(family.tagged("Bench run long", IND), "Bench run long ^aaaa1111")
        self.assertEqual(family.tagged("Slice one", DEP), "Slice one +aaaa1111")

    def test_idempotent(self):
        once = family.tagged("Bench run", IND)
        self.assertEqual(family.tagged(once, IND), once)
        self.assertEqual(family.tagged(family.tagged(once, IND), IND), once)
        self.assertEqual(family.base(once, IND), "Bench run")

    def test_suffixes(self):
        self.assertEqual(family.base("Bench run ^aaaa1111 (Branch)", IND), "Bench run (Branch)")
        self.assertEqual(family.tagged("Bench run ^aaaa1111 (Branch)", IND), "Bench run (Branch) ^aaaa1111")
        self.assertEqual(family.base("Bench run ^aaaa1111 · 11-14 17:06", IND), "Bench run · 11-14 17:06")
        self.assertEqual(family.tagged("Bench run ^aaaa1111 · 11-14 17:06", IND),
                         "Bench run · 11-14 17:06 ^aaaa1111")

    def test_tag_mid_string_and_at_start(self):
        self.assertEqual(family.tagged("Bench ^aaaa1111 run", IND), "Bench run ^aaaa1111")
        self.assertEqual(family.tagged("^aaaa1111 Bench run", IND), "Bench run ^aaaa1111")

    def test_stray_token_naming_the_parent_and_relation_change(self):
        self.assertEqual(family.tagged("Bench run +aaaa1111", IND), "Bench run ^aaaa1111")
        self.assertEqual(family.tagged("Bench run ^aaaa1111 +aaaa1111", DEP), "Bench run +aaaa1111")
        self.assertEqual(family.tagged("Bench run ^AAAA1111", IND), "Bench run ^aaaa1111")

    def test_unrelated_sigils_are_untouched(self):
        for t in ("C++ build ^ 2", "a+b ^c", "x ^deadbeef", "x+aaaa1111", "^aaaa11111 longer"):
            self.assertEqual(family.base(t, IND), t, t)
        self.assertEqual(family.tagged("x ^deadbeef", IND), "x ^deadbeef ^aaaa1111")

    def test_fork_copy_without_a_link_is_left_untouched(self):
        t = "Bench run ^aaaa1111 (Branch)"
        self.assertEqual(family.base(t, None), t)
        self.assertEqual(family.tagged(t, None), t)
        self.assertEqual(family.fit(t, None, 40), t)

    def test_empty_title(self):
        self.assertEqual(family.tagged(None, IND), "^aaaa1111")
        self.assertEqual(family.tagged("", None), "")

    def test_fit_keeps_the_tag(self):
        long = "A very long session title that runs on and on"
        got = family.fit(long, IND, 40)
        self.assertEqual(len(got), 40)
        self.assertTrue(got.endswith(" ^aaaa1111"), got)
        self.assertEqual(family.fit("short", IND, 40), "short ^aaaa1111")
        self.assertEqual(family.fit(long, None, 40), long[:40])
        self.assertEqual(family.fit(long, IND, 5), "^aaaa")

    def test_title_repair(self):
        self.assertEqual(family.title_repair(IND, "x"), "x ^aaaa1111")
        self.assertEqual(family.title_repair(DEP, "x ^aaaa1111"), "x +aaaa1111")
        self.assertIsNone(family.title_repair(IND, "x ^aaaa1111"))
        for bad in (None, "", "   ", 5, ["x"], "^aaaa1111"):
            self.assertIsNone(family.title_repair(IND, bad), bad)
        self.assertIsNone(family.title_repair(None, "x"))

    def test_title_repair_spaces_control_runs_and_keeps_every_word(self):
        self.assertEqual(family.title_repair(IND, "a\tb\x1b[31m c\x7f"), "a b [31m c ^aaaa1111")
        self.assertEqual(family.title_repair(IND, "a \x00\x01 \x02b"), "a b ^aaaa1111")
        self.assertEqual(family.title_repair(IND, "a\nb"), "a b ^aaaa1111")
        self.assertIsNone(family.title_repair(IND, "\x07"))
        long = "word " * 40
        got = family.title_repair(IND, long)
        self.assertEqual(got, long.strip() + " ^aaaa1111")
        self.assertIsNone(family.title_repair(IND, got))

    def test_title_repair_fixed_point(self):
        for t in ("Renamed", "Bench ^aaaa1111 (Branch)", "Run · 11-14 17:06", "x +aaaa1111", "a\x00b", "y" * 300):
            want = family.title_repair(IND, t)
            self.assertIsNotNone(want, t)
            self.assertIsNone(family.title_repair(IND, want), t)

    def test_any_unicode_whitespace_separates_the_tag(self):
        for sep in ("\u00a0", "\t", "\n", "\u3000", "  \u00a0 "):
            self.assertEqual(family.base("Bench" + sep + "^aaaa1111", IND), "Bench", repr(sep))
            self.assertEqual(family.tagged("Bench" + sep + "^aaaa1111", IND), "Bench ^aaaa1111", repr(sep))
            self.assertEqual(family.base("Bench" + sep + "^aaaa1111" + sep + "run", IND), "Bench" + sep + "run")
        self.assertEqual(family.base("Bench^aaaa1111", IND), "Bench^aaaa1111")

    def test_long_whitespace_runs_are_linear(self):
        start = time.time()
        for text in (" " * 20000, "a" + " " * 20000 + "b", "a" + " " * 20000 + "\x01" + " " * 20000 + "b",
                     "a" + "\t " * 20000 + "b"):
            family.clean_text(text)
            family.title_repair(IND, text)
            family.base(text, IND)
        self.assertLess(time.time() - start, 1.0)
        self.assertEqual(family.clean_text("a" + " " * 20000 + "\x01" + " " * 20000 + "b"), "a b")
        self.assertEqual(family.clean_text("a  b"), "a  b")
        self.assertIsNone(family.title_repair(IND, "a  b ^aaaa1111"))

    def test_tag_ids_drop_the_sigils(self):
        self.assertEqual(family.tag_ids("Bench run ^aaaa1111 +DEADBEEF"), "aaaa1111 deadbeef")
        self.assertEqual(family.tag_ids("Refund +20251221 batch"), "")

    def test_strip_tags_takes_only_a_trailing_run(self):
        self.assertEqual(family.strip_tags("Bench run ^aaaa1111"), "Bench run")
        self.assertEqual(family.strip_tags("Bench run ^aaaa1111 +DEADBEEF"), "Bench run")
        self.assertEqual(family.strip_tags("Refund +20251221 batch"), "Refund +20251221 batch")
        self.assertEqual(family.strip_tags("C++ ^ x"), "C++ ^ x")
        self.assertEqual(family.strip_tags("^aaaa1111"), "")
        self.assertEqual(family.tags_of("Bench run ^aaaa1111 +DEADBEEF"), "^aaaa1111 +deadbeef")
        self.assertEqual(family.tags_of("Refund +20251221 batch"), "")


class Ledger(TempEnv):
    def test_fresh_ledger_has_the_table_and_no_version_bump(self):
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 3)
        names = [r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")]
        self.assertIn("links", names)
        self.assertIn("links_parent", names)

    def test_old_ledger_without_the_table(self):
        self.conn.execute("DROP TABLE links")
        self.assertIsNone(ledger.get_link(self.conn, C))
        self.assertEqual(ledger.children(self.conn, P), [])
        self.assertEqual(ledger.all_links(self.conn), {})
        self.assertEqual(ledger.chain(self.conn, C), [])
        ledger.remove_link(self.conn, C)
        ledger.add_link(self.conn, C, P, "independent", "why", "Parent")
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_link_children_chain(self):
        ledger.add_link(self.conn, P, G, "independent", now=1.0)
        ledger.add_link(self.conn, C, P, "independent", "bench", "Parent title", now=2.0)
        ledger.add_link(self.conn, C2, P, "dependent", now=3.0)
        self.insert(session_id=C, title="Bench run ^aaaa1111")
        link = ledger.get_link(self.conn, C)
        self.assertEqual((link["relation"], link["reason"], link["parent_title"]), ("independent", "bench", "Parent title"))
        kids = ledger.children(self.conn, P)
        self.assertEqual([k["child_sid"] for k in kids], [C2, C])
        self.assertIsNone(kids[0]["row"])
        self.assertEqual(kids[1]["row"]["title"], "Bench run ^aaaa1111")
        self.assertEqual(ledger.chain(self.conn, C), [P, G])
        self.assertEqual(ledger.chain(self.conn, G), [])
        ledger.remove_link(self.conn, C2)
        self.assertEqual(len(ledger.children(self.conn, P)), 1)

    def test_chain_cap_and_loop(self):
        ids = ["%08x-1111-4222-8333-444444444444" % i for i in range(1, 8)]
        for child, parent in zip(ids, ids[1:]):
            ledger.add_link(self.conn, child, parent, "independent")
        self.assertEqual(ledger.chain(self.conn, ids[0]), ids[1:5])
        ledger.add_link(self.conn, "a", "b", "independent")
        ledger.add_link(self.conn, "b", "a", "independent")
        self.assertEqual(ledger.chain(self.conn, "a"), ["b"])


class Blocks(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="hibernated")
        self.insert(session_id=G, title="Root task", state="idle")
        ledger.add_link(self.conn, P, G, "independent")

    def hook(self, sid, raw=None):
        out = io.StringIO()
        stdin = io.BytesIO(raw if raw is not None else json.dumps({"session_id": sid, "source": "startup"}).encode())
        self.assertEqual(family.hook_main(stdin, out), 0)
        return out.getvalue()

    def test_independent_child(self):
        ledger.add_link(self.conn, C, P, "independent", "run the long bench", "old title")
        d = json.loads(self.hook(C))
        self.assertEqual(list(d), ["hookSpecificOutput"])
        self.assertEqual(d["hookSpecificOutput"]["hookEventName"], "SessionStart")
        text = d["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(text.startswith("=== PARENT SESSION (cc-sessions) ===\n"
                                        'Started by session aaaa1111 "Parent task" (now: hibernated) on '))
        self.assertIn("Why: run the long bench", text)
        self.assertIn("Relation: independent. You own this lane", text)
        self.assertIn("Name tag: ^aaaa1111 (your session name", text)
        self.assertIn('Report with SendMessage to: "aaaa1111"', text)
        self.assertIn("- DONE: once", text)
        self.assertIn("Nothing else:", text)
        self.assertNotIn("UPDATE:", text)
        self.assertIn('Chain: dddd4444 "Root task" > aaaa1111 > you.', text)
        self.assertNotIn("CHILD SESSIONS", text)

    def test_dependent_child_and_parent_title_fallback(self):
        self.conn.execute("DELETE FROM sessions WHERE session_id=?", (P,))
        ledger.add_link(self.conn, C2, P, "dependent", None, "Recorded parent title")
        text = json.loads(self.hook(C2))["hookSpecificOutput"]["additionalContext"]
        self.assertIn('aaaa1111 "Recorded parent title" (now: unknown)', text)
        self.assertIn("Relation: dependent. The parent is waiting on your result", text)
        self.assertIn("Name tag: +aaaa1111", text)
        self.assertIn("- UPDATE:", text)
        self.assertIn("Do not end your last turn without a DONE or BLOCKED message to the parent.", text)
        self.assertNotIn("Nothing else:", text)
        self.assertNotIn("Why:", text)

    def test_parent_block_lists_children_that_have_not_ended(self):
        ledger.add_link(self.conn, C, P, "independent", now=time.time() - 60)
        ledger.add_link(self.conn, C2, P, "dependent", now=time.time() - 30)
        ended = "deadbeef-1111-4222-8333-444444444444"
        ledger.add_link(self.conn, ended, P, "independent")
        self.insert(session_id=C, title="Bench run long ^aaaa1111", state="idle",
                    state_since=time.time() - 720)
        self.insert(session_id=C2, title="Slice one", state="busy", state_since=time.time() - 5)
        self.insert(session_id=ended, title="Done one", state="ended", ended_at=time.time())
        text = json.loads(self.hook(P))["hookSpecificOutput"]["additionalContext"]
        parent = text.split("=== CHILD SESSIONS (cc-sessions) ===\n", 1)[1]
        self.assertTrue(text.startswith("=== PARENT SESSION"))
        self.assertEqual(parent.splitlines()[:3], [
            '- cccc3333 "Slice one +aaaa1111" dependent, busy 5s',
            '- bbbb2222 "Bench run long ^aaaa1111" independent, idle 12m',
            "All of them: cc-sessions children"])
        self.assertNotIn("deadbeef", text)
        self.assertIn("act on it;\nfrom an independent one: FYI.", text)

    def test_parent_block_newest_twelve(self):
        for i in range(15):
            ledger.add_link(self.conn, "%08x-0000-4000-8000-000000000000" % i, G, "independent",
                            now=time.time() - 100 + i)
        block = family.parent_block(self.conn, G)
        lines = [l for l in block.splitlines() if l.startswith("- ")]
        self.assertEqual(len(lines), 12)
        self.assertEqual([l[:10] for l in lines[:2]], ["- aaaa1111", "- 0000000e"])
        self.assertIn("All of them: cc-sessions children (4 more not shown)", block)
        self.assertNotIn("Chain:", json.loads(self.hook(P))["hookSpecificOutput"]["additionalContext"])

    def test_family_hook_never_sets_a_session_title(self):
        ledger.add_link(self.conn, C, P, "independent")
        for src in ("startup", "resume", "fork", "compact", "clear"):
            raw = json.dumps({"session_id": C, "source": src, "session_title": "Renamed (Branch)"}).encode()
            hso = json.loads(self.hook(C, raw))["hookSpecificOutput"]
            self.assertEqual(sorted(hso), ["additionalContext", "hookEventName"], src)

    def test_not_started_children(self):
        ledger.add_link(self.conn, C, P, "independent", now=time.time() - 60, name="Fresh one ^aaaa1111")
        ledger.add_link(self.conn, C2, P, "dependent", now=time.time() - 700, name="Stale one +aaaa1111")
        block = family.parent_block(self.conn, P)
        self.assertIn('- bbbb2222 "Fresh one ^aaaa1111" independent, not started', block)
        self.assertNotIn("cccc3333", block)
        self.assertEqual([r["session_id"] for r in family.children_data(self.conn, P)], [C])
        rows = family.children_data(self.conn, P, include_done=True)
        self.assertEqual([(r["session_id"], r["tagged_title"]) for r in rows],
                         [(C, "Fresh one ^aaaa1111"), (C2, "Stale one +aaaa1111")])
        ledger.remove_link(self.conn, C)
        self.assertIsNone(family.parent_block(self.conn, P))

    def test_cap(self):
        ledger.add_link(self.conn, C, P, "independent", "x" * 20000)
        text = json.loads(self.hook(C))["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(len(text), family.HOOK_CAP)
        self.assertTrue(text.endswith("[cut: cc-sessions parent / cc-sessions children]"))

    def test_nothing_for_a_session_without_family(self):
        self.assertEqual(self.hook("aaaaaaaa-1111-4222-8333-444444444444"), "")
        ledger.add_link(self.conn, C, "bbbbbbbb-1111-4222-8333-444444444444", "independent")
        self.insert(session_id=C, state="ended", ended_at=time.time())
        self.assertEqual(self.hook("bbbbbbbb-1111-4222-8333-444444444444"), "")

    def test_never_fails(self):
        for raw in (b"", b"not json", b"[1]", b'{"session_id": 5}', b'{"session_id": "../x"}', b"\xff"):
            self.assertEqual(self.hook(None, raw), "", raw)
        ledger.add_link(self.conn, C, P, "independent")
        self.conn.execute("DROP TABLE links")
        self.assertEqual(self.hook(C), "")
        os.environ["CC_SESSIONS_DB"] = os.path.join(self.tmp, "nope", "x.db")
        self.assertEqual(self.hook(C), "")
        with mock.patch.object(family, "context", side_effect=KeyboardInterrupt):
            os.environ["CC_SESSIONS_DB"] = self.db
            self.assertEqual(self.hook(C), "")


class Commands(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="idle")
        self.insert(session_id=G, title="Root task", state="idle")
        ledger.add_link(self.conn, P, G, "independent", "speed", "Root task", now=time.time() - 3600)
        ledger.add_link(self.conn, C, P, "independent", "bench", now=time.time() - 60)
        ledger.add_link(self.conn, C2, P, "dependent", now=time.time() - 30)
        self.insert(session_id=C, title="Bench run ^aaaa1111", state="idle", state_since=time.time() - 720)
        self.insert(session_id=C2, title="Slice 1", state="ended", ended_at=time.time())

    def call(self, fn, *argv, env=None):
        p = argparse.ArgumentParser()
        (family.add_children_arguments if fn is family.cmd_children else family.add_parent_arguments)(p)
        a = p.parse_args(list(argv))
        out, err = [], []
        with mock.patch.dict(os.environ, env or {"CLAUDE_CODE_SESSION_ID": ""}):
            rc = fn(self.cfg, self.conn, a, out=out.append, err=err.append)
        return rc, "\n".join(out), "\n".join(err)

    def test_children(self):
        rc, out, _ = self.call(family.cmd_children, env={"CLAUDE_CODE_SESSION_ID": P})
        self.assertEqual(rc, 0)
        lines = out.splitlines()
        self.assertEqual(lines[0], 'children of aaaa1111 "Parent task": 1 not ended, 1 ended without a report')
        self.assertEqual(lines[1], "cccc3333 dependent   ended 60m        Slice 1 +aaaa1111")
        self.assertEqual(lines[2], "         ended, no report (cc-sessions replies cccc3333 --open)")
        self.assertEqual(lines[3], "bbbb2222 independent idle 12m         Bench run ^aaaa1111")
        rc, out, _ = self.call(family.cmd_children, "aaaa1111", "--all")
        self.assertEqual(out.splitlines()[0], 'children of aaaa1111 "Parent task": 2')
        self.assertEqual(len(out.splitlines()), 4)
        self.assertIn("cccc3333 dependent   ended", out)
        self.assertIn("Slice 1 +aaaa1111", out)
        rc, out, _ = self.call(family.cmd_children, "parent task", "--json")
        d = json.loads(out)
        self.assertEqual([r["session_id"] for r in d], [C2, C])
        self.assertEqual(d[0]["note"], "ended, no report (cc-sessions replies cccc3333 --open)")
        self.assertEqual(d[1]["tagged_title"], "Bench run ^aaaa1111")
        self.assertEqual(d[1]["reason"], "bench")

    def test_children_by_tagged_or_base_title_and_errors(self):
        self.assertEqual(self.call(family.cmd_children, "Bench run")[0], 0)
        rc, _, err = self.call(family.cmd_children)
        self.assertEqual(rc, 2)
        self.assertIn("no session given", err)
        self.assertEqual(self.call(family.cmd_children, "nothing like it")[0], 2)

    def test_parent(self):
        rc, out, _ = self.call(family.cmd_parent, env={"CLAUDE_CODE_SESSION_ID": C})
        self.assertEqual(rc, 0)
        self.assertIn('parent:   aaaa1111 "Parent task" (idle)', out)
        self.assertIn("relation: independent (tag ^aaaa1111)", out)
        self.assertIn("why:      bench", out)
        self.assertIn('chain:    dddd4444 "Root task" > aaaa1111 "Parent task" > you', out)
        rc, out, _ = self.call(family.cmd_parent, G[:8])
        self.assertEqual((rc, out), (1, "dddd4444 has no parent recorded"))

    def test_status_keeps_the_tag(self):
        long = "A very long session title that runs on and on"
        self.conn.execute("UPDATE sessions SET title=? WHERE session_id=?", (long, C))
        out = io.StringIO()
        a = argparse.Namespace(json=False)
        with contextlib.redirect_stdout(out):
            cli.cmd_status(self.cfg, a)
        row = [l for l in out.getvalue().splitlines() if "bbbb2222" in l][0]
        self.assertTrue(row.endswith(" ^aaaa1111"), row)
        self.assertIn(long[:20], row)
        self.conn.execute("DROP TABLE links")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_status(self.cfg, a)
        row = [l for l in out.getvalue().splitlines() if "bbbb2222" in l][0]
        self.assertTrue(row.endswith(long[:40]), row)


class FakeSession(object):
    def __init__(self, tty="/dev/ttys200"):
        self.session_id, self.tty, self.sent = "NEW", tty, []

    async def async_get_variable(self, name):
        return self.tty


class Spawn(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="busy")
        self.typed = []
        self.uuid = "c0ffee00-1111-4222-8333-444444444444"
        self.start_row = True

    def made(self, app, line, guid):
        self.typed.append(line)
        self.link_at_type = ledger.get_link(self.conn, self.uuid)
        if self.start_row:
            self.insert(session_id=self.uuid, tty="ttys200", title=None, started_at=time.time())
        return FakeSession()

    def run_new(self, argv, env=None, made=None, with_app=None):
        a = T.build_parser().parse_args(["new"] + argv)
        out, err = io.StringIO(), io.StringIO()

        async def fake(app, line, guid, typed=None):
            return (made or self.made)(app, line, guid)
        with mock.patch.object(T, "iterm_running", return_value=True), \
                mock.patch.object(T, "new_in_app", fake), \
                mock.patch.object(T, "with_app", with_app or (lambda cfg, fn: arun(fn(None)))), \
                mock.patch.object(T, "NEW_WAIT_S", 0), \
                mock.patch.object(T.uuid, "uuid4", lambda: self.uuid), \
                mock.patch.dict(os.environ, env if env is not None else {"CLAUDE_CODE_SESSION_ID": P}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = T.cmd_new(self.cfg, self.conn, a)
        return rc, out.getvalue(), err.getvalue()

    def test_line_with_and_without_a_session_id(self):
        self.assertEqual(T.new_line("/r", "x y", "/p.txt"), "cd /r && claude -n 'x y' \"$(cat /p.txt)\"")
        self.assertEqual(T.new_line("/r", "x ^aaaa1111", "/p.txt", self.uuid),
                         "cd /r && claude -n 'x ^aaaa1111' --session-id %s \"$(cat /p.txt)\"" % self.uuid)
        self.assertEqual(T.new_line("/r", "x", None, self.uuid), "cd /r && claude -n x --session-id %s" % self.uuid)

    def test_spawner_session(self):
        self.assertEqual(T.spawner_session({"CLAUDE_CODE_SESSION_ID": P.upper()}), P)
        for v in ("", "abc", "aaaa1111", P + "x"):
            self.assertIsNone(T.spawner_session({"CLAUDE_CODE_SESSION_ID": v}), v)
        self.assertIsNone(T.spawner_session({}))

    def test_independent_spawn(self):
        pf = os.path.join(self.tmp, "brief.txt")
        with open(pf, "w") as fh:
            fh.write("Do the bench.\n")
        rc, out, err = self.run_new(["Bench run", "--prompt-file", pf, "--cwd", self.tmp])
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        [line] = self.typed
        self.assertIn(" && claude -n 'Bench run ^aaaa1111' --session-id %s \"$(cat " % self.uuid, line)
        self.assertNotIn(pf, line)
        self.assertEqual(self.link_at_type["parent_sid"], P)
        self.assertEqual(self.link_at_type["relation"], "independent")
        self.assertEqual(self.link_at_type["reason"], "Bench run")
        self.assertEqual(self.link_at_type["parent_title"], "Parent task")
        with open(pf) as fh:
            self.assertEqual(fh.read(), "Do the bench.\n")
        written = line.split('"$(cat ', 1)[1].rstrip(')"').strip("'")
        with open(written) as fh:
            self.assertEqual(fh.read(), "Do the bench.\n\n" + 'Parent session: aaaa1111 "Parent task" '
                             "started you as an independent child: it is not waiting on you (your name ends with "
                             '^aaaa1111).\nReport DONE (when finished) or BLOCKED (when you need it) with SendMessage '
                             'to "aaaa1111".\n')
        self.assertEqual(out, 'started %s "Bench run ^aaaa1111" in ttys200 (%s); child of aaaa1111 '
                              '"Parent task" (independent)\n' % (self.uuid, T.repo_root(self.tmp)))
        self.assertEqual(ledger.get(self.conn, self.uuid)["title"], "Bench run ^aaaa1111")

    def test_dependent_spawn_with_why_and_no_prompt(self):
        rc, out, err = self.run_new(["Slice 1", "--dependent", "--why", "part one", "--cwd", self.tmp])
        self.assertEqual(rc, 0, err)
        [line] = self.typed
        self.assertTrue(line.endswith("claude -n 'Slice 1 +aaaa1111' --session-id %s" % self.uuid), line)
        link = ledger.get_link(self.conn, self.uuid)
        self.assertEqual((link["relation"], link["reason"]), ("dependent", "part one"))
        self.assertIn("(dependent)", out)
        self.assertFalse(os.path.isdir(os.path.join(os.path.dirname(self.db), "new-prompts")))

    def test_no_parent_is_todays_line(self):
        rc, out, err = self.run_new(["Bench run", "--prompt", "hello", "--cwd", self.tmp],
                                    env={"CLAUDE_CODE_SESSION_ID": "not-a-uuid"},
                                    made=lambda app, line, guid: self.typed.append(line) or FakeSession())
        [line] = self.typed
        pf = line.split('"$(cat ', 1)[1].rstrip(')"').strip("'")
        self.assertEqual(line, T.new_line(T.repo_root(self.tmp), "Bench run", pf))
        with open(pf) as fh:
            self.assertEqual(fh.read(), "hello")
        self.assertEqual(ledger.all_links(self.conn), {})
        self.assertNotIn("child of", out + err)

    def test_wait_by_id_ignores_other_rows_on_the_tty(self):
        self.insert(session_id="other", tty="ttys200", started_at=time.time() + 5)
        self.start_row = False
        rc, _, err = self.run_new(["x", "--cwd", self.tmp])
        self.assertEqual(rc, 3)
        self.assertIn("saw no session start", err)
        self.assertIn("child of aaaa1111", err)
        self.assertIsNotNone(ledger.get_link(self.conn, self.uuid))
        self.insert(session_id=self.uuid, tty="ttys201")
        row, tty = arun(T.wait_for_row(self.conn, FakeSession(), time.time(), timeout=0, step=0, sid=self.uuid))
        self.assertEqual((row["session_id"], tty), (self.uuid, "ttys200"))
        row, tty = arun(T.wait_for_row(self.conn, FakeSession(None), time.time(), timeout=0, step=0, sid=self.uuid))
        self.assertEqual(tty, "ttys201")

    def test_no_window_drops_the_link(self):
        rc, _, err = self.run_new(["x", "--cwd", self.tmp], made=lambda app, line, guid: None)
        self.assertEqual(rc, 1)
        self.assertIsNone(ledger.get_link(self.conn, self.uuid))

    def test_a_cookie_refusal_exit_drops_the_link(self):
        def refuse(cfg, fn):
            self.assertIsNotNone(ledger.get_link(self.conn, self.uuid))
            sys.exit("cc-tabs: iTerm2 refused a cookie")
        with self.assertRaises(SystemExit):
            self.run_new(["x", "--cwd", self.tmp], with_app=refuse)
        self.assertIsNone(ledger.get_link(self.conn, self.uuid))

    def test_an_iterm2_error_before_typing_drops_the_link(self):
        def boom(app, line, guid):
            raise RuntimeError("async_create_tab failed")

        def swallowing(cfg, fn):
            try:
                return arun(fn(None))
            except Exception:
                return 1
        rc, _, _ = self.run_new(["x", "--cwd", self.tmp], made=boom, with_app=swallowing)
        self.assertEqual(rc, 1)
        self.assertIsNone(ledger.get_link(self.conn, self.uuid))
        self.assertEqual(self.typed, [])

    def test_a_typed_spawn_keeps_its_link_and_name(self):
        self.start_row = False
        rc, _, _ = self.run_new(["Bench run", "--cwd", self.tmp])
        self.assertEqual(rc, 3)
        self.assertEqual(ledger.get_link(self.conn, self.uuid)["name"], "Bench run ^aaaa1111")

    def test_warns_on_a_live_child_with_the_same_base(self):
        old = "0ld00000-1111-4222-8333-444444444444"
        ledger.add_link(self.conn, old, P, "dependent")
        self.insert(session_id=old, title="bench run +aaaa1111", state="hibernated")
        rc, _, err = self.run_new(["Bench run", "--cwd", self.tmp])
        self.assertEqual(rc, 0)
        self.assertIn('cc-tabs: warning: aaaa1111 already has a live child named "bench run +aaaa1111" '
                      "(0ld00000, hibernated)", err)

    def test_a_tag_only_name_without_a_parent_is_typed_as_before(self):
        rc, _, err = self.run_new(["+20251221", "--cwd", self.tmp], env={"CLAUDE_CODE_SESSION_ID": ""},
                                  made=lambda app, line, guid: self.typed.append(line) or FakeSession())
        self.assertNotIn("only a parent tag", err)
        [line] = self.typed
        self.assertEqual(line, T.new_line(T.repo_root(self.tmp), "+20251221", None))
        self.assertEqual(ledger.all_links(self.conn), {})

    def test_refusals_keep_working(self):
        rc, _, err = self.run_new(["x", "--prompt", "- step", "--cwd", self.tmp])
        self.assertEqual(rc, 2)
        rc, _, err = self.run_new(["x", "--why", "a\tb", "--cwd", self.tmp])
        self.assertEqual(rc, 2)
        rc, _, err = self.run_new(["x", "--why", "w" * 301, "--cwd", self.tmp])
        self.assertEqual(rc, 2)
        self.assertIn("300", err)
        for name in ("^aaaa1111", "+deadbeef ^aaaa1111"):
            rc, _, err = self.run_new([name, "--cwd", self.tmp])
            self.assertEqual(rc, 2, name)
            self.assertIn("only a parent tag", err)
        self.assertEqual(self.typed, [])
        self.assertEqual(ledger.all_links(self.conn), {})


class HealStreak(TempEnv):
    """dotclaude#539 B: the streak caps an identical title Claude Code ignores, and resets when
    session_title changes, on a converged turn, or with no usable session_title."""

    def setUp(self):
        super().setUp()
        ledger.add_link(self.conn, C, P, "independent")

    def heal(self, title):
        payload = {} if title is None else {"session_title": title}
        return family.prompt_title(self.conn, C, payload)

    def link(self):
        return ledger.get_link(self.conn, C)

    def test_a_different_rename_heals_after_a_capped_run(self):
        for _ in range(family.HEAL_MAX):
            self.assertEqual(self.heal("Stuck"), "Stuck ^aaaa1111")
        self.assertIsNone(self.heal("Stuck"))
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_input"]), (3, "Stuck"))
        self.assertEqual(self.heal("Other name"), "Other name ^aaaa1111")
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_input"]), (1, "Other name"))
        self.assertEqual(self.heal("Other name"), "Other name ^aaaa1111")
        self.assertEqual(self.heal("Other name"), "Other name ^aaaa1111")
        self.assertIsNone(self.heal("Other name"))

    def test_converged_and_no_title_reset(self):
        self.heal("Stuck")
        self.assertIsNone(self.heal("Stuck ^aaaa1111"))
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_input"]), (0, None))
        self.heal("Stuck")
        for bad in (None, "", "^aaaa1111"):
            self.heal("Stuck")
            self.assertIsNone(self.heal(bad))
            self.assertEqual((self.link()["heal_streak"], self.link()["heal_input"]), (0, None), bad)

    def test_a_links_table_from_1a_gets_the_column_once(self):
        self.conn.execute("DROP TABLE links")
        self.conn.execute("""CREATE TABLE links(child_sid TEXT PRIMARY KEY, parent_sid TEXT NOT NULL,
          relation TEXT NOT NULL, reason TEXT, created_at REAL, parent_title TEXT, title_want TEXT,
          closed_at REAL, closed_how TEXT, name TEXT, heal_streak INTEGER DEFAULT 0)""")
        self.conn.execute("INSERT INTO links(child_sid, parent_sid, relation, heal_streak) VALUES (?,?,?,3)",
                          (C, P, "independent"))
        self.assertNotIn("heal_input", self.link())
        self.assertEqual(self.heal("Renamed"), "Renamed ^aaaa1111")
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_input"]), (1, "Renamed"))
        ledger.ensure_family(self.conn)
        ledger.ensure_family(self.conn)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(links)")]
        self.assertEqual(cols.count("heal_input"), 1)

    def test_a_missing_links_table_is_silent(self):
        self.conn.execute("DROP TABLE links")
        self.assertIsNone(self.heal("Anything"))

    def simulate(self, first, rewrite, turns=40):
        """`turns` prompts where Claude Code applies each sessionTitle through `rewrite`."""
        title, emits = first, 0
        for _ in range(turns):
            want = self.heal(title)
            if want is not None:
                emits += 1
                title = rewrite(want)
        return emits

    def test_a_suffix_appending_rewrite_stops_within_the_total_cap(self):
        self.assertLessEqual(self.simulate("Bench", lambda w: w + " (Branch)"), family.HEAL_TOTAL_MAX)
        self.assertEqual(self.link()["heal_total"], family.HEAL_TOTAL_MAX)

    def test_a_prefix_adding_rewrite_stops_within_the_total_cap(self):
        self.assertLessEqual(self.simulate("Bench", lambda w: "x " + family.base(w, IND)), family.HEAL_TOTAL_MAX)
        self.assertEqual(self.link()["heal_total"], family.HEAL_TOTAL_MAX)

    def test_a_sigil_dropping_rewrite_stops_within_the_cap(self):
        self.assertLessEqual(self.simulate("Bench", lambda w: w.replace("^", "")), family.HEAL_MAX)

    def test_verbatim_apply_converges_in_one(self):
        self.assertEqual(self.simulate("Bench", lambda w: w), 1)
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_total"]), (0, 0))

    def test_a_converged_turn_lifts_the_total_cap(self):
        self.simulate("Bench", lambda w: w + " (Branch)")
        self.assertIsNone(self.heal("Fresh name"))
        self.assertIsNone(self.heal("Fresh name ^aaaa1111"))
        self.assertEqual(self.link()["heal_total"], 0)
        self.assertEqual(self.heal("Fresh name"), "Fresh name ^aaaa1111")

    def test_no_usable_title_keeps_the_total(self):
        self.heal("Bench")
        self.heal(None)
        self.assertEqual((self.link()["heal_streak"], self.link()["heal_total"]), (0, 1))

    def test_the_duplicate_column_race_is_harmless(self):
        conn = self.conn

        class Racing(object):
            """A second writer added the column between our table_info and our ALTER."""
            def execute(self, sql, *args):
                if sql.startswith("PRAGMA table_info"):
                    return [r for r in conn.execute(sql, *args) if r[1] != "heal_total"]
                return conn.execute(sql, *args)
        ledger.ensure_family(Racing())
        cols = [r[1] for r in conn.execute("PRAGMA table_info(links)")]
        self.assertEqual(cols.count("heal_total"), 1)

        class Broken(Racing):
            def execute(self, sql, *args):
                if sql.startswith("ALTER"):
                    raise ledger.sqlite3.OperationalError("database is locked")
                return Racing.execute(self, sql, *args)
        with self.assertRaises(ledger.sqlite3.OperationalError):
            ledger.ensure_family(Broken())


# ------------------------------------------------------------------ phase 2

from ccsessions import peer  # noqa: E402

P2 = "aaaa9999-1111-4222-8333-444444444444"
X = "eeee5555-1111-4222-8333-444444444444"
K = "ffff6666-1111-4222-8333-444444444444"
PROC_P = {"pid": 4100, "pid_start": 1700000000, "tty": "ttys041", "interactive": True}
PROC_C = {"pid": 4200, "pid_start": 1700000001, "tty": "ttys042", "interactive": True}


def start(conn, sid, source, proc, now=None, **kw):
    payload = {"session_id": sid, "source": source}
    payload.update(kw)
    return ledger.apply_event(conn, "SessionStart", payload, dict(proc), now)


class ReportKinds(TempEnv):
    def test_kinds_and_markdown_prefixes(self):
        cases = {"DONE: shipped": "DONE", "  done: shipped": "DONE", "**DONE**: shipped": "DONE",
                 "**Blocked:** need a key": "BLOCKED", "## UPDATE : contract": "UPDATE",
                 "- DONE: x": "DONE", "`BLOCKED`: y": "BLOCKED", "Finished. DONE: x": "NOTE",
                 "DONE without a colon": "NOTE", "DONEZO: x": "NOTE", "": "NOTE", "hello": "NOTE"}
        for text, kind in cases.items():
            self.assertEqual(family.report_kind(text), kind, text)

    def test_report_text_drops_the_prefix_and_cuts_at_60(self):
        now = 1000.0
        rep = {"kind": "DONE", "ts": now - 120, "text": "**DONE**: " + "word " * 30}
        t = family.report_text(rep, now)
        self.assertTrue(t.startswith("DONE 2m ago: word word"), t)
        self.assertTrue(t.endswith("..."), t)
        self.assertLessEqual(len(t.split(": ", 1)[1]), family.REPORT_SHOWN)
        self.assertEqual(family.report_text({"kind": "NOTE", "ts": now, "text": "plain\nnote"}, now),
                         "NOTE 0s ago: plain note")


class Reports(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="idle")
        self.insert(session_id=C, title="Bench run ^aaaa1111", state="busy")
        self.insert(session_id=C2, title="Other", state="idle")
        ledger.add_link(self.conn, C, P, "independent")
        self.found = P
        self.code, self.name = peer.FOUND, "Parent task"

    def rows(self):
        return [tuple(r) for r in self.conn.execute("SELECT child_sid, parent_sid, kind, text FROM reports ORDER BY id")]

    def peer_cmd(self, *argv, writer=None):
        p = argparse.ArgumentParser()
        peer.add_arguments(p)
        a = p.parse_args(list(argv))
        out, err = [], []
        found = (self.code, self.name, "live" if self.name else "gone", self.found, "T")
        with mock.patch.object(peer, "find", lambda *x, **kw: found):
            rc = peer.cmd(self.cfg, self.conn, a, out=out.append, err=err.append, writer=writer)
        return rc, out, err

    def test_a_child_to_its_parent_is_recorded_once(self):
        rc, out, err = self.peer_cmd("Parent task", "--from", C.upper(), "--note", "**DONE**: bench ran")
        self.assertEqual((rc, out, err), (peer.FOUND, ["Parent task"], []))
        self.assertEqual(self.rows(), [(C, P, "DONE", "**DONE**: bench ran")])
        self.peer_cmd("parent task [ab12cd]", "--from", C, "--note", "**DONE**: bench ran")
        self.assertEqual(len(self.rows()), 1)
        self.peer_cmd("Parent task", "--from", C, "--note", "UPDATE: half way")
        self.peer_cmd("Parent task", "--from", C, "--note", "just saying")
        self.assertEqual([r[2] for r in self.rows()], ["DONE", "UPDATE", "NOTE"])

    def test_only_a_send_that_goes_through_is_recorded(self):
        self.peer_cmd("aaaa1111", "--from", C, "--note", "DONE: x")
        self.assertEqual(self.rows(), [], "deny-and-resend: the live name differs from the target")
        for code in (peer.UNREACHABLE, peer.GONE_FOR_GOOD, peer.UNKNOWN):
            self.code, self.name = code, None
            self.peer_cmd("Parent task", "--from", C, "--note", "DONE: x")
        self.assertEqual(self.rows(), [])
        self.code, self.name = peer.FOUND, "Parent task"
        self.peer_cmd("Parent task", "--from", C, "--note", "DONE: x")
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(peer.goes_through(peer.FOUND, "Parent Task", "parent task [ab12cd]"))
        self.assertFalse(peer.goes_through(peer.FOUND, "Parent task", "aaaa1111"))

    def test_dedupe_window_and_text_cap(self):
        self.assertEqual(family.record_report(self.conn, C, P, "DONE: x", now=1000.0), "DONE")
        self.assertIsNone(family.record_report(self.conn, C, P, "DONE: x", now=1299.0))
        self.assertEqual(family.record_report(self.conn, C, P, "DONE: x", now=1301.0), "DONE")
        family.record_report(self.conn, C, P, "y" * 1000, now=2000.0)
        self.assertEqual(len(self.rows()[-1][3]), family.REPORT_TEXT_MAX)
        self.assertIsNone(family.record_report(self.conn, C, P, "   "))

    def test_nothing_for_a_target_that_is_not_the_parent(self):
        self.found, self.name = C2, "Other"
        self.peer_cmd("Other", "--from", C, "--note", "DONE: x")
        self.found, self.name = P, "Parent task"
        self.peer_cmd("Parent task", "--from", C2, "--note", "DONE: x")
        self.peer_cmd("Parent task", "--note", "DONE: x")
        self.found, self.code, self.name = None, peer.UNKNOWN, None
        self.peer_cmd("nobody", "--from", C, "--note", "DONE: x")
        self.assertEqual(self.rows(), [])

    def test_output_is_byte_identical_with_and_without_from(self):
        for target in ("Parent task", "aaaa1111"):
            for json_flag in ((), ("--json",)):
                plain = self.peer_cmd(target, *json_flag)
                noted = self.peer_cmd(target, *json_flag, "--from", C, "--note", "DONE: x")
                self.assertEqual(plain, noted)
        self.assertEqual(len(self.rows()), 1)

    def test_a_recording_error_is_swallowed_and_logged(self):
        def broken():
            raise ledger.sqlite3.OperationalError("database is locked")
        plain = self.peer_cmd("Parent task")
        self.assertEqual(self.peer_cmd("Parent task", "--from", C, "--note", "DONE: x", writer=broken), plain)
        with open(self.cfg.path("log")) as fh:
            self.assertIn("peer: report from bbbb2222 not recorded: OperationalError: database is locked", fh.read())
        with mock.patch.object(family, "record_report", side_effect=ValueError("boom")):
            self.assertEqual(self.peer_cmd("Parent task", "--from", C, "--note", "DONE: x"), plain)
        self.assertEqual(self.rows(), [])

    def test_a_ledger_without_the_reports_table(self):
        self.conn.execute("DROP TABLE reports")
        self.assertEqual(ledger.report_summary(self.conn, C), (None, False))
        self.assertEqual(family.children_data(self.conn, P)[0]["last_report"], None)
        self.assertEqual(family.record_report(self.conn, C, P, "BLOCKED: key"), "BLOCKED")
        self.assertEqual(ledger.report_summary(self.conn, C)[0]["kind"], "BLOCKED")


class ReportDisplay(TempEnv):
    def setUp(self):
        super().setUp()
        now = time.time()
        self.insert(session_id=P, title="Parent task", state="idle")
        ledger.add_link(self.conn, C, P, "independent", now=now - 300)
        ledger.add_link(self.conn, C2, P, "dependent", now=now - 200)
        ledger.add_link(self.conn, X, P, "independent", now=now - 100)
        self.insert(session_id=C, title="Bench run", state="idle", state_since=now - 60)
        self.insert(session_id=C2, title="Slice one", state="ended", ended_at=now, state_since=now - 30)
        self.insert(session_id=X, title="Finished one", state="ended", ended_at=now, state_since=now - 30)
        ledger.add_report(self.conn, C, P, "UPDATE", "UPDATE: half the bench is done", now - 3600)
        ledger.add_report(self.conn, C, P, "DONE", "DONE: the bench ran; numbers in the PR", now - 60)
        ledger.add_report(self.conn, X, P, "DONE", "DONE: all good", now - 50)

    def lines(self, *argv):
        p = argparse.ArgumentParser()
        family.add_children_arguments(p)
        out = []
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": P}):
            self.assertEqual(family.cmd_children(self.cfg, self.conn, p.parse_args(list(argv)), out=out.append), 0)
        return out

    def test_children_shows_the_last_report_and_ended_without_one(self):
        out = self.lines()
        self.assertEqual(out[0], 'children of aaaa1111 "Parent task": 1 not ended, 1 ended without a report')
        self.assertTrue(out[1].startswith("cccc3333 dependent   ended"), out)
        self.assertEqual(out[2], "         ended, no report (cc-sessions replies cccc3333 --open)")
        self.assertEqual(out[3], "bbbb2222 independent idle 60s         Bench run ^aaaa1111")
        self.assertEqual(out[4], "         DONE 60s ago: the bench ran; numbers in the PR")
        self.assertEqual(len(out), 5)
        self.assertNotIn("eeee5555", "\n".join(out))
        self.assertIn("eeee5555", "\n".join(self.lines("--all")))

    def test_parent_block_shows_each_childs_last_report_and_only_open_children(self):
        block = family.parent_block(self.conn, P)
        self.assertIn('- bbbb2222 "Bench run ^aaaa1111" independent, idle 60s; last report DONE 60s ago: '
                      "the bench ran; numbers in the PR", block)
        self.assertNotIn("cccc3333", block)
        self.assertNotIn("eeee5555", block)

    def test_json(self):
        rows = family.children_data(self.conn, P)
        kid = [r for r in rows if r["session_id"] == C][0]
        self.assertEqual(kid["last_report"]["kind"], "DONE")
        self.assertIsNone(kid["note"])


class Rename(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="idle")
        self.insert(session_id=C, title="Old name ^aaaa1111", state="idle")
        self.insert(session_id=C2, title="Other parent's", state="idle")
        ledger.add_link(self.conn, C, P, "independent")
        ledger.add_link(self.conn, C2, G, "dependent")

    def rename(self, child, title, caller=""):
        out, err = [], []
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller}):
            rc = family.action_main(self.cfg, "rename", [child, title], out=out.append, err=err.append)
        return rc, out, err

    def test_only_the_parent_or_the_owner(self):
        rc, out, err = self.rename("cccc3333", "Mine now", caller=P)
        self.assertEqual(rc, 1)
        self.assertIn("cccc3333 is not a child of this session (aaaa1111): only its parent dddd4444", err[0])
        rc, _, err = self.rename("bbbb2222", "X", caller=C2)
        self.assertEqual(rc, 1)
        self.assertIsNone(ledger.get_link(self.conn, C)["title_want"])
        self.assertEqual(self.rename("99999999", "X", caller=P)[0], 2)
        self.assertEqual(self.rename("not-an-id", "X", caller=P)[0], 2)
        rc, out, _ = self.rename("bbbb2222", "New name", caller=P)
        self.assertEqual(rc, 0)
        self.assertEqual(out, ['renamed bbbb2222 to "New name ^aaaa1111"',
                               "applied at the child's next turn; SendMessage it to apply now"])
        self.assertEqual(self.rename(C, "Owner's pick")[0], 0)
        self.assertEqual(ledger.get_link(self.conn, C)["title_want"], "Owner's pick")
        self.assertEqual(self.rename(C, "^aaaa1111", caller=P)[0], 2)

    def test_every_surface_shows_it_at_once(self):
        self.rename("bbbb2222", "New name ^aaaa1111", caller=P)
        link = ledger.get_link(self.conn, C)
        self.assertEqual(link["title_want"], "New name")
        self.assertEqual(family.children_data(self.conn, P)[0]["tagged_title"], "New name ^aaaa1111")
        self.assertIn('"New name ^aaaa1111"', family.parent_block(self.conn, P))
        self.assertEqual(family.fit("Old name ^aaaa1111", link, 14), "New ^aaaa1111")
        from helpers import load_daemon
        D = load_daemon()
        self.assertEqual(D.zz_title("Old name", link), "[zz] New name ^aaaa1111")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_status(self.cfg, argparse.Namespace(json=False))
        self.assertIn("New name ^aaaa1111", out.getvalue())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_a_hibernated_child_gets_a_title_request(self):
        self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id=?", (C,))
        rc, out, _ = self.rename("bbbb2222", "New name", caller=P)
        self.assertEqual(rc, 0)
        self.assertIn("its [zz] tab is re-titled by the daemon", out[1])
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT kind, session_id FROM requests")],
                         [("title", C)])

    def test_the_heal_emits_it_then_clears_it_and_a_later_hand_rename_heals(self):
        self.rename("bbbb2222", "New name", caller=P)
        heal = lambda t: family.prompt_title(self.conn, C, {"session_title": t})  # noqa: E731
        self.assertEqual(heal("Old name ^aaaa1111"), "New name ^aaaa1111")
        self.assertEqual(ledger.get_link(self.conn, C)["title_want"], "New name")
        self.assertIsNone(heal("New name ^aaaa1111"))
        self.assertIsNone(ledger.get_link(self.conn, C)["title_want"])
        self.assertEqual(heal("Mine"), "Mine ^aaaa1111")
        self.assertIsNone(heal("Mine ^aaaa1111"))

    def test_converged_base_without_the_tag_clears_and_heals_the_tag(self):
        self.rename("bbbb2222", "New name", caller=P)
        self.assertEqual(family.prompt_title(self.conn, C, {"session_title": "New name"}), "New name ^aaaa1111")
        self.assertIsNone(ledger.get_link(self.conn, C)["title_want"])

    def test_a_want_that_never_lands_expires_and_the_tag_heal_returns(self):
        self.rename("bbbb2222", "  New \t  name   here ", caller=P)
        self.assertEqual(ledger.get_link(self.conn, C)["title_want"], "New name here")
        heal = lambda t: family.prompt_title(self.conn, C, {"session_title": t})  # noqa: E731
        titles = ["Rewritten %d ^aaaa1111" % i for i in range(5)]
        self.assertEqual([heal(t) for t in titles[:3]], ["New name here ^aaaa1111"] * 3)
        self.assertEqual(ledger.get_link(self.conn, C)["want_emits"], family.WANT_EMITS_MAX)
        self.assertIsNone(heal(titles[3]))
        link = ledger.get_link(self.conn, C)
        self.assertEqual((link["title_want"], link["want_emits"]), (None, 0))
        self.assertEqual(family.tagged("Old name ^aaaa1111", link), "Old name ^aaaa1111")
        self.assertEqual(heal("By hand"), "By hand ^aaaa1111")

    def test_the_caps_hold(self):
        self.rename("bbbb2222", "New name", caller=P)
        heal = lambda: family.prompt_title(self.conn, C, {"session_title": "Old name ^aaaa1111"})  # noqa: E731
        self.assertEqual([heal() for _ in range(5)], ["New name ^aaaa1111"] * family.HEAL_MAX + [None, None])
        self.assertIsNone(family.prompt_title(self.conn, C, {}))


class Close(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=P, title="Parent task", state="idle")
        self.insert(session_id=C, title="Bench run", state="idle")
        self.insert(session_id=C2, title="Other parent's", state="idle")
        ledger.add_link(self.conn, C, P, "independent")
        ledger.add_link(self.conn, C2, G, "dependent")
        ledger.set_meta(self.conn, "heartbeat", time.time())
        self.answer = ("term", "hibernated")
        self.tab = (True, None)
        self.closed_tabs = []
        self.t = [1000.0]

    def daemon(self, s):
        """The fake daemon answers the newest open close request on the first poll."""
        self.t[0] += s
        if self.answer is None:
            return
        res, state = self.answer
        for rid, sid in self.conn.execute("SELECT id, session_id FROM requests WHERE done_at IS NULL").fetchall():
            self.conn.execute("UPDATE requests SET done_at=?, result=? WHERE id=?", (time.time(), res, rid))
            self.conn.execute("UPDATE sessions SET state=? WHERE session_id=?", (state, sid))

    def tab_closer(self, cfg, sid):
        self.closed_tabs.append(sid)
        return self.tab

    def close(self, child, caller=P, keep_tab=False):
        out, err = [], []
        a = argparse.Namespace(child=child, keep_tab=keep_tab)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": caller}):
            rc = family.cmd_close(self.cfg, self.conn, a, out=out.append, err=err.append,
                                  clock=lambda: self.t[0], sleep=self.daemon, tab_closer=self.tab_closer)
        return rc, out, err

    def link(self):
        return ledger.get_link(self.conn, C)

    def test_close_sends_the_close_request_kind(self):
        rc, _, _ = self.close("bbbb2222")
        self.assertEqual(rc, 0)
        self.assertEqual([tuple(r) for r in self.conn.execute("SELECT kind, session_id FROM requests")],
                         [("close", C)])

    def test_only_the_parent(self):
        rc, _, err = self.close("bbbb2222", caller=C2)
        self.assertEqual(rc, 1)
        self.assertIn("not a child of this session", err[0])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)

    def test_a_daemon_refusal_surfaces_its_reason(self):
        self.answer = ("kept: state=busy", "idle")
        rc, out, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertEqual(err, ["cc-sessions children close: not closed: the daemon kept bbbb2222: state=busy"])
        self.assertEqual(self.closed_tabs, [])
        self.assertIsNone(self.link()["closed_at"])

    def test_an_older_daemons_reason_comes_from_its_log(self):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + 1))
        with open(self.cfg.path("log"), "w") as fh:
            fh.write("garbage line\n%s,001 INFO free 40%%: no eviction candidate (aaaa1111 idle 3m; "
                     "bbbb2222 visible tab; cccc3333 state=busy)\n" % stamp)
        self.answer = ("kept (see log)", "idle")
        self.t[0] = time.time()
        rc, _, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertIn("the daemon kept bbbb2222: kept (see log) (visible tab)", err[0])
        with open(self.cfg.path("log"), "a") as fh:
            fh.write("%s,002 INFO keep bbbb2222: re-check: tab became visible (eviction rolled back)\n" % stamp)
        self.answer = ("aborted-recheck", "idle")
        self.assertIn("aborted-recheck (re-check: tab became visible (eviction rolled back))", self.close("bbbb2222")[2][0])

    def test_no_answer_cancels_the_request(self):
        self.answer = None
        rc, _, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertIn("did not answer within 20s; request #1 cancelled; if the daemon had already started, "
                      "the child may still hibernate; run close again", err[0])
        self.assertEqual(self.conn.execute("SELECT result FROM requests").fetchone()[0], "cancelled: no answer")

    def test_a_stale_daemon_is_refused_at_once(self):
        ledger.set_meta(self.conn, "heartbeat", time.time() - 3600)
        rc, _, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertIn("daemon is not running", err[0])

    def test_success_stamps_tab_closed_stays_listed_and_a_wake_clears_it(self):
        rc, out, _ = self.close("bbbb2222")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.closed_tabs, [C])
        self.assertTrue(out[0].startswith('closed bbbb2222 "Bench run ^aaaa1111": hibernated, tab closed.'))
        self.assertEqual(self.link()["closed_how"], "tab closed")
        rows = family.children_data(self.conn, P)
        self.assertEqual([r["session_id"] for r in rows], [C])
        self.assertTrue(rows[0]["live"].startswith("tab closed "), rows[0]["live"])
        self.assertIn("independent, tab closed ", family.parent_block(self.conn, P))
        start(self.conn, C, "resume", PROC_C)
        self.assertEqual((self.link()["closed_at"], self.link()["closed_how"]), (None, None))
        ledger.set_closed(self.conn, C, "tab closed")
        ledger.apply_event(self.conn, "UserPromptSubmit", {"session_id": C}, None)
        self.assertIsNone(self.link()["closed_at"])
        ledger.set_closed(self.conn, C, "tab closed")
        ledger.apply_event(self.conn, "Stop", {"session_id": C}, None)
        self.assertIsNotNone(self.link()["closed_at"])

    def test_no_open_tab_counts_as_closed(self):
        self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id=?", (C,))
        self.tab = (True, "no open tab")
        rc, out, _ = self.close("bbbb2222")
        self.assertEqual(rc, 0)
        self.assertIn("hibernated, it had no open tab.", out[0])
        self.assertEqual(self.link()["closed_how"], "tab closed")

    def test_a_cancel_that_loses_the_race_uses_the_daemons_result(self):
        self.answer = None
        with mock.patch.object(ledger, "cancel_request", return_value="term"):
            self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id=?", (C,))
            rc, out, err = self.close("bbbb2222")
        self.assertEqual((rc, err), (0, []))
        self.assertEqual(self.closed_tabs, [C])
        self.conn.execute("UPDATE sessions SET state='idle' WHERE session_id=?", (C,))
        with mock.patch.object(ledger, "cancel_request", return_value="kept: visible tab"):
            rc, _, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertIn("the daemon kept bbbb2222: visible tab", err[0])

    def test_cancel_request_both_orders(self):
        rid = ledger.add_request(self.conn, "hibernate", C)
        self.assertIsNone(ledger.cancel_request(self.conn, rid))
        self.assertEqual(self.conn.execute("SELECT result FROM requests WHERE id=?", (rid,)).fetchone()[0],
                         "cancelled: no answer")
        rid = ledger.add_request(self.conn, "hibernate", C)
        self.conn.execute("UPDATE requests SET done_at=1, result='term' WHERE id=?", (rid,))
        self.assertEqual(ledger.cancel_request(self.conn, rid), "term")
        self.assertEqual(self.conn.execute("SELECT result FROM requests WHERE id=?", (rid,)).fetchone()[0], "term")

    def test_a_tab_refusal_is_reported_and_nothing_is_stamped(self):
        self.tab = (False, "kept Bench run ^aaaa1111: current tab")
        rc, _, err = self.close("bbbb2222")
        self.assertEqual(rc, 1)
        self.assertIn("is hibernated, but its tab stays open: kept Bench run ^aaaa1111: current tab", err[0])
        self.assertIsNone(self.link()["closed_at"])

    def test_keep_tab_and_an_already_hibernated_child(self):
        self.conn.execute("UPDATE sessions SET state='hibernated' WHERE session_id=?", (C,))
        rc, out, _ = self.close("bbbb2222", keep_tab=True)
        self.assertEqual(rc, 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
        self.assertEqual(self.closed_tabs, [])
        self.assertEqual(self.link()["closed_how"], "hibernated, tab kept")
        rc, _, _ = self.close("bbbb2222")
        self.assertEqual((rc, self.closed_tabs), (0, [C]))

    def test_an_ended_or_unstarted_child_is_refused(self):
        self.conn.execute("UPDATE sessions SET state='ended', ended_at=1 WHERE session_id=?", (C,))
        self.assertIn("has ended", self.close("bbbb2222")[2][0])
        self.conn.execute("DELETE FROM sessions WHERE session_id=?", (C,))
        self.assertIn("has not started", self.close("bbbb2222")[2][0])

    def test_close_tab_reads_cc_tabs_output(self):
        def run(out, err=""):
            r = mock.Mock(stdout=out, stderr=err)
            with mock.patch.object(family.subprocess, "run", return_value=r) as m:
                got = family.close_tab(self.cfg, C)
            self.assertEqual(m.call_args[0][0][1:], ["close-idle", "--days", "0", "--only", C])
            return got
        self.assertEqual(run("closed 1 tabs\n"), (True, None))
        self.assertEqual(run("  no open tab for %s\nclosed 0 tabs\n" % C), (True, "no open tab"))
        self.assertFalse(run("  no open tab for %s\nclosed 0 tabs\n" % C2)[0])
        self.assertEqual(run("  kept Bench run: pinned\nclosed 0 tabs\n"), (False, "kept Bench run: pinned"))
        self.assertIn("cc-tabs closed no tab", run("closed 0 tabs\n")[1])
        self.assertTrue(os.path.isfile(family.cc_tabs_path()))


class ClearCarry(TempEnv):
    def setUp(self):
        super().setUp()
        start(self.conn, P, "startup", PROC_P, now=100.0)
        start(self.conn, C, "startup", PROC_C, now=101.0)
        ledger.add_link(self.conn, C, P, "independent", "bench", "Parent task")
        ledger.add_report(self.conn, C, P, "UPDATE", "UPDATE: x", now=102.0)

    def test_a_child_clear_moves_its_link_and_reports(self):
        start(self.conn, X, "clear", PROC_C, now=200.0)
        self.assertIsNone(ledger.get_link(self.conn, C))
        self.assertEqual(ledger.get_link(self.conn, X)["parent_sid"], P)
        self.assertEqual(ledger.report_summary(self.conn, X)[0]["text"], "UPDATE: x")
        self.assertEqual([k["child_sid"] for k in ledger.children(self.conn, P)], [X])

    def test_a_parent_clear_keeps_the_childs_tag(self):
        ledger.add_link(self.conn, K, C, "dependent")
        start(self.conn, P2, "clear", PROC_P, now=200.0)
        link = ledger.get_link(self.conn, C)
        self.assertEqual((link["parent_sid"], link["parent_tag"]), (P2, "aaaa1111"))
        self.assertEqual(family.tag(link), "^aaaa1111")
        self.assertEqual(family.tagged("Bench ^aaaa1111", link), "Bench ^aaaa1111")
        self.assertEqual(family.base("Bench ^aaaa1111", link), "Bench")
        self.assertIsNone(family.title_repair(link, "Bench ^aaaa1111"))
        self.assertEqual(family.title_repair(link, "Bench"), "Bench ^aaaa1111")
        self.assertEqual(ledger.report_summary(self.conn, C)[0]["parent_sid"], P2)
        block = family.child_block(self.conn, C, link)
        self.assertIn("Name tag: ^aaaa1111", block)
        self.assertIn('Report with SendMessage to: "aaaa9999"', block)
        self.assertIn("Parent session: aaaa9999", family.contract_lines(link, None))
        self.assertEqual([k["child_sid"] for k in ledger.children(self.conn, P2)], [C])
        self.assertIsNone(ledger.get_link(self.conn, K)["parent_tag"])
        start(self.conn, "aaaa7777-1111-4222-8333-444444444444", "clear", PROC_P, now=300.0)
        self.assertEqual(ledger.get_link(self.conn, C)["parent_tag"], "aaaa1111")

    def test_only_clear_carries(self):
        start(self.conn, P2, "resume", PROC_P, now=200.0)
        self.assertEqual(ledger.get(self.conn, P)["state"], "superseded")
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)

    def test_a_1b_ledger_without_parent_tag(self):
        self.conn.execute("DROP TABLE links")
        self.conn.execute("DROP TABLE reports")
        self.conn.execute("""CREATE TABLE links(child_sid TEXT PRIMARY KEY, parent_sid TEXT NOT NULL,
          relation TEXT NOT NULL, reason TEXT, created_at REAL, parent_title TEXT, title_want TEXT,
          closed_at REAL, closed_how TEXT, name TEXT, heal_streak INTEGER DEFAULT 0, heal_input TEXT,
          heal_total INTEGER DEFAULT 0)""")
        self.conn.execute("INSERT INTO links(child_sid, parent_sid, relation) VALUES (?,?,?)", (C, P, "independent"))
        link = ledger.get_link(self.conn, C)
        self.assertNotIn("parent_tag", link)
        self.assertEqual(family.tagged("Bench", link), "Bench ^aaaa1111")
        self.assertEqual(family.children_data(self.conn, P)[0]["tagged_title"], "^aaaa1111")
        start(self.conn, P2, "clear", PROC_P, now=200.0)
        self.assertEqual(ledger.get_link(self.conn, C)["parent_tag"], "aaaa1111")

    def test_no_links_table_is_left_alone(self):
        self.conn.execute("DROP TABLE links")
        start(self.conn, P2, "clear", PROC_P, now=200.0)
        self.assertEqual(ledger.get(self.conn, P2)["state"], "idle")
        self.assertNotIn("links", [r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")])

    def test_a_carry_failure_never_costs_the_event(self):
        with mock.patch.object(ledger, "move_family", side_effect=ledger.sqlite3.OperationalError("disk I/O")):
            start(self.conn, P2, "clear", PROC_P, now=200.0)
        self.assertEqual(ledger.get(self.conn, P2)["state"], "idle")
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)
        ev = self.conn.execute("SELECT session_id, detail FROM events WHERE event='carry_failed'").fetchall()
        self.assertEqual([(r[0], json.loads(r[1])) for r in ev], [(P2, {"from": P, "error": "disk I/O"})])

    def test_a_clear_onto_an_id_that_already_has_a_link(self):
        """The pre-assigned spawn case: the new id is already some parent's child. Its own link
        stays, the old id keeps its link, and the old id's children still move."""
        ledger.add_link(self.conn, X, G, "dependent")
        ledger.add_link(self.conn, K, C, "independent")
        start(self.conn, X, "clear", PROC_C, now=200.0)
        self.assertEqual(ledger.get_link(self.conn, X)["parent_sid"], G)
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)
        kid = ledger.get_link(self.conn, K)
        self.assertEqual((kid["parent_sid"], family.tag(kid)), (X, "^bbbb2222"))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events WHERE event='carry_failed'").fetchone()[0], 0)

    def test_successor_stops_at_the_cap_on_the_last_id_reached(self):
        ids = ["%08x-1111-4222-8333-444444444444" % (0xabc00000 + i) for i in range(4)]
        for i, sid in enumerate(ids):
            self.insert(session_id=sid, state="superseded" if i < 3 else "idle", ended_at=1.0 if i < 3 else None)
        for i in range(3):
            ledger.add_event(self.conn, ids[i], "superseded", {"by": ids[i + 1]}, 10.0 + i)
            ledger.add_event(self.conn, ids[i + 1], "SessionStart", {"source": "clear"}, 10.0 + i)
        self.assertEqual(ledger.successor(self.conn, ids[0]), ids[3])
        self.assertEqual(ledger.successor(self.conn, ids[0], cap=2), ids[2])


class AdoptFork(TempEnv):
    def setUp(self):
        super().setUp()
        self.insert(session_id=C, title="Original", state="idle")
        ledger.add_link(self.conn, C, P, "dependent", "slice", "Parent task")
        ledger.add_link(self.conn, K, C, "independent")
        ledger.add_report(self.conn, K, C, "DONE", "DONE: k")

    def adopt(self, copy=X, orig=C):
        return family.adopt_fork(self.conn, copy, orig)

    def test_ended_original_hands_over_link_and_children(self):
        self.conn.execute("UPDATE sessions SET state='ended', ended_at=1 WHERE session_id=?", (C,))
        self.assertEqual(self.adopt(), "adopt-fork: eeee5555 took over from ended bbbb2222: its parent link "
                                       "(+aaaa1111) and 1 child (tags kept)")
        self.assertIsNone(ledger.get_link(self.conn, C))
        self.assertEqual(ledger.get_link(self.conn, X)["relation"], "dependent")
        kid = ledger.get_link(self.conn, K)
        self.assertEqual((kid["parent_sid"], family.tag(kid)), (X, "^bbbb2222"))
        self.assertEqual(ledger.report_summary(self.conn, K)[0]["parent_sid"], X)
        self.assertEqual(self.adopt(), "adopt-fork: eeee5555: nothing to adopt from ended bbbb2222")

    def test_live_original_shares_only_its_parent_link(self):
        self.assertEqual(self.adopt(), "adopt-fork: eeee5555 got a copy of live bbbb2222's parent link "
                                       "(+aaaa1111); its children stay with bbbb2222")
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)
        copy = ledger.get_link(self.conn, X)
        self.assertEqual((copy["parent_sid"], copy["reason"], family.tag(copy)), (P, "slice", "+aaaa1111"))
        self.assertEqual(ledger.get_link(self.conn, K)["parent_sid"], C)
        self.assertIn("already has a parent link", self.adopt())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM links").fetchone()[0], 3)

    def test_no_sessions_row_counts_as_live(self):
        self.conn.execute("DELETE FROM sessions WHERE session_id=?", (C,))
        self.assertIn("got a copy of live bbbb2222's parent link", self.adopt())
        self.assertEqual(ledger.get_link(self.conn, K)["parent_sid"], C)
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)

    def test_live_then_ended(self):
        self.adopt()
        self.conn.execute("UPDATE sessions SET state='ended', ended_at=1 WHERE session_id=?", (C,))
        self.assertEqual(self.adopt(), "adopt-fork: eeee5555 took over from ended bbbb2222: 1 child (tags kept)")
        self.assertEqual(ledger.get_link(self.conn, X)["parent_sid"], P)
        self.assertEqual(ledger.get_link(self.conn, C)["parent_sid"], P)
        self.assertEqual(ledger.get_link(self.conn, K)["parent_sid"], X)
        self.assertEqual(self.adopt(), "adopt-fork: eeee5555: nothing to adopt from ended bbbb2222")

    def test_bad_input_and_family_main_always_exit_0(self):
        self.assertIn("nothing done", self.adopt("x", C))
        self.assertIn("nothing done", self.adopt(C, C))
        self.insert(session_id="abababab-1111-4222-8333-444444444444", state="idle")
        self.assertIn("has no parent link", self.adopt(X, "abababab-1111-4222-8333-444444444444"))
        out = []
        self.assertEqual(family.family_main(["adopt-fork", X, C], out=out.append), 0)
        self.assertEqual(len(out), 1)
        self.assertEqual(family.family_main(["adopt-fork"], out=out.append), 0)
        self.assertIn("usage", out[-1])
        with mock.patch.object(family, "adopt_fork", side_effect=KeyboardInterrupt):
            self.assertEqual(family.family_main(["adopt-fork", X, C], out=out.append), 0)
        self.assertIn("nothing done (KeyboardInterrupt", out[-1])
        os.environ["CC_SESSIONS_DB"] = os.path.join(self.tmp, "nope", "x", "y.db")
        with mock.patch.object(ledger, "connect", side_effect=ledger.LedgerError("no ledger")):
            self.assertEqual(family.family_main(["adopt-fork", X, C], out=out.append), 0)
        self.assertEqual(family.family_main(["nope"], err=out.append), 2)

    def test_cli_and_an_old_ledger(self):
        self.conn.execute("DROP TABLE links")
        self.conn.execute("DROP TABLE reports")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["family", "adopt-fork", X, C]), 0)
        self.assertEqual(out.getvalue(), "adopt-fork: eeee5555: live bbbb2222 has no parent link; nothing done\n")


class ClearBlock(TempEnv):
    """family-hook on source clear waits for the parallel SessionStart hook's carry."""

    def hook(self, sid, **kw):
        out = io.StringIO()
        stdin = io.BytesIO(json.dumps({"session_id": sid, "source": "clear"}).encode())
        self.assertEqual(family.hook_main(stdin, out, **kw), 0)
        return out.getvalue()

    def test_the_block_appears_when_the_carry_lands_late(self):
        import threading
        self.insert(session_id=P, title="Parent task", state="idle")
        ledger.add_link(self.conn, C, P, "independent")

        def carry():
            time.sleep(0.3)
            conn = ledger.connect(self.db)
            with ledger.tx(conn):
                conn.execute("INSERT INTO sessions(session_id, state, source) VALUES (?, 'idle', 'hook')", (X,))
                ledger.move_family(conn, C, X)
            conn.close()
        t = threading.Thread(target=carry)
        t.start()
        try:
            text = self.hook(X)
        finally:
            t.join()
        self.assertIn("=== PARENT SESSION (cc-sessions) ===", text)
        self.assertEqual(ledger.get_link(self.conn, X)["parent_sid"], P)

    def test_no_row_ever_is_silent_within_the_wait(self):
        clock = [0.0]
        self.assertEqual(self.hook(X, clock=lambda: clock[0],
                                   sleep=lambda s: clock.__setitem__(0, clock[0] + s)), "")
        self.assertGreaterEqual(clock[0], family.CLEAR_WAIT_S)
        self.assertLess(clock[0], family.CLEAR_WAIT_S + 0.5)
        t0 = time.time()
        self.assertEqual(self.hook(X), "")
        self.assertLess(time.time() - t0, family.CLEAR_WAIT_S + 1.0)

    def test_other_sources_do_not_wait(self):
        clock = [0.0]
        out = io.StringIO()
        stdin = io.BytesIO(json.dumps({"session_id": X, "source": "startup"}).encode())
        family.hook_main(stdin, out, clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        self.assertEqual((out.getvalue(), clock[0]), ("", 0.0))
