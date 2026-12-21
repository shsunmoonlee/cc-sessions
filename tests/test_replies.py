import argparse
import contextlib
import io
import os
import stat
import time
from unittest import mock

from helpers import TempEnv, assistant, iso, user

from ccsessions import config, replies

SID = "11111111-2222-3333-4444-555555555555"
SID2 = "11111111-9999-3333-4444-555555555555"
SID3 = "33333333-2222-3333-4444-555555555555"


def human(text, t=None, **kw):
    return user(text, t, origin={"kind": "human"}, **kw)


def tool_use(tid="tu1"):
    return {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "ls"}}


def tool_result(tid="tu1", t=None):
    return {"type": "user", "timestamp": iso(t or time.time() - 40), "toolUseResult": {"stdout": "x"},
            "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "x"}]}}


def asst(text, mid, t=None, tools=()):
    d = assistant(text, t, tools)
    d["message"]["id"] = mid
    return d


def queued(prompt, kind="human", mode="prompt", t=None, **kw):
    a = {"type": "queued_command", "commandMode": mode, "prompt": prompt, "origin": {"kind": kind}}
    a.update(kw)
    return {"type": "attachment", "timestamp": iso(t or time.time() - 30), "attachment": a}


class Turns(TempEnv):
    def turns(self, records):
        return replies.turns(self.transcript(SID, records))

    def test_reply_is_last_assistant_text_after_tools(self):
        t0 = time.time() - 600
        got = self.turns([
            human("first question", t0),
            asst("let me look", "m1", t0 + 1, tools=[tool_use("a")]),
            tool_result("a", t0 + 2),
            asst("", "m2", t0 + 3, tools=[tool_use("b")]),
            tool_result("b", t0 + 4),
            asst("final answer", "m3", t0 + 5),
        ])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["prompt"], "first question")
        self.assertEqual(got[0]["reply"], "final answer")
        self.assertAlmostEqual(got[0]["prompt_at"], int(t0), delta=1)
        self.assertAlmostEqual(got[0]["reply_at"], int(t0 + 5), delta=1)

    def test_text_block_prompt_and_split_assistant_records_join(self):
        blocks = [{"type": "text", "text": "part one"}, {"type": "image", "source": {}},
                  {"type": "text", "text": "part two"}]
        got = self.turns([
            human(blocks),
            asst("para 1", "m1"),
            {"type": "assistant", "timestamp": iso(time.time() - 45),
             "message": {"id": "m1", "role": "assistant", "content": [tool_use("z")]}},
            asst("para 2", "m1"),
        ])
        self.assertEqual(got[0]["prompt"], "part one\n\npart two")
        self.assertEqual(got[0]["reply"], "para 1\n\npara 2")

    def test_noise_meta_peer_and_notification_are_not_prompts(self):
        got = self.turns([
            human("real prompt"),
            asst("working", "m1"),
            user("<command-name>/context</command-name>\n<command-message>context</command-message>\n"
                 "<command-args></command-args>"),
            user("<local-command-stdout>ctx</local-command-stdout>"),
            user("<system-reminder>x</system-reminder>", isMeta=True),
            user([{"type": "text", "text": "skill body"}], isMeta=True),
            user("Another Claude session sent a message: hi", isMeta=True,
                 origin={"kind": "peer", "from": "uds:/x"}),
            asst("peer answer", "m2"),
            user("<task-notification><task-id>a1</task-id><status>completed</status></task-notification>",
                 origin={"kind": "task-notification"}),
            queued("<task-notification>x</task-notification>", kind="task-notification",
                   mode="task-notification"),
            queued("peer again", kind="peer", isMeta=True),
            user("This session is being continued", isCompactSummary=True),
            user("side", isSidechain=True, origin={"kind": "human"}),
            asst("after notification", "m3"),
        ])
        self.assertEqual([t["prompt"] for t in got], ["real prompt"])
        self.assertEqual(got[0]["reply"], "after notification")

    def test_queued_prompt_and_skill_command_are_prompts(self):
        got = self.turns([
            human("one"),
            asst("a1", "m1"),
            queued("typed while busy"),
            asst("a2", "m2"),
            human("<command-message>wrap</command-message>\n<command-name>/wrap</command-name>\n"
                  "<command-args>auto</command-args>"),
            asst("wrapped", "m3"),
        ])
        self.assertEqual([t["prompt"] for t in got], ["one", "typed while busy", "/wrap auto"])
        self.assertEqual([t["reply"] for t in got], ["a1", "a2", "wrapped"])

    def test_no_reply_and_malformed_lines(self):
        got = self.turns([
            "not json", "[1, 2]", "",
            human("asked"),
            "{broken",
            human("asked again"),
            asst("answer", "m1"),
            human("last one"),
            '{"type": "assistant", "message": {"content": [{"type": "text", "text": "torn',
        ])
        self.assertEqual([(t["prompt"], t["reply"]) for t in got],
                         [("asked", None), ("asked again", "answer"), ("last one", None)])
        self.assertIsNone(got[0]["reply_at"])

    def test_api_error_only_when_nothing_else(self):
        err = asst("API Error: limit", "e1")
        err["isApiErrorMessage"] = True
        got = self.turns([human("a"), asst("real", "m1"), err, human("b"), err])
        self.assertEqual([t["reply"] for t in got], ["real", "API Error: limit"])

    def test_origin_less_transcript_heuristics(self):
        got = self.turns([
            user("old prompt"),
            asst("old answer", "m1"),
            user("<command-name>/model</command-name>\n<command-args></command-args>"),
            user("<local-command-stdout>Set model</local-command-stdout>"),
            user([{"type": "text", "text": "[Request interrupted by user]"}]),
            user("<bash-input>ls</bash-input>"),
            user("<command-message>go</command-message>\n<command-name>/go</command-name>"),
            asst("went", "m2"),
            {"type": "attachment", "timestamp": iso(time.time() - 20),
             "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "queued old"}},
            asst("queued answer", "m3"),
        ])
        self.assertEqual([(t["prompt"], t["reply"]) for t in got],
                         [("old prompt", "old answer"), ("/go", "went"), ("queued old", "queued answer")])

    def test_origin_less_records_are_noise_once_origin_seen(self):
        got = self.turns([
            human("new prompt"),
            asst("ans", "m1"),
            user("stray harness text"),
            asst("ans 2", "m2"),
        ])
        self.assertEqual([(t["prompt"], t["reply"]) for t in got], [("new prompt", "ans 2")])

    def test_unreadable_raises(self):
        with self.assertRaises(OSError):
            replies.turns(os.path.join(self.tmp, "missing.jsonl"))


class Render(TempEnv):
    def test_shape(self):
        now = time.time()
        old = now - 3 * 86400
        ts = [{"prompt": "short one\nsecond line\n\nthird", "prompt_at": old, "reply": "## Done\nok",
               "reply_at": old + 5},
              {"prompt": "x" * 200, "prompt_at": now, "reply": None, "reply_at": None}]
        md = replies.render(ts, "My Title", SID, now=now)
        lines = md.splitlines()
        self.assertEqual(lines[0], "# My Title (11111111)")
        self.assertIn("2 prompts, 1 with a reply", md)
        h1 = "## 1. short one (%s)" % time.strftime("%Y-%m-%d %H:%M", time.localtime(old))
        self.assertIn(h1, lines)
        self.assertIn("> short one\n> second line\n>\n> third", md)
        self.assertIn("#### Done\nok", md)
        h2 = [l for l in lines if l.startswith("## 2. ")][0]
        self.assertTrue(h2.endswith("... (%s)" % time.strftime("%H:%M", time.localtime(now))))
        self.assertLessEqual(len(h2.split(" (")[0]) - len("## 2. "), replies.HEADING_MAX)
        self.assertIn("_(no reply yet)_", md)

    def test_reply_headings_sit_below_the_turn_headings(self):
        reply = "# Top\n## Sub\n###### Deep\n#hashtag\n```\n# a comment in code\n```\ntext"
        self.assertEqual(replies.demote(reply),
                         "### Top\n#### Sub\n###### Deep\n#hashtag\n```\n# a comment in code\n```\ntext")

    def test_start_and_total(self):
        ts = [{"prompt": "p", "prompt_at": None, "reply": "r", "reply_at": None}]
        md = replies.render(ts, "T", SID, start=4, total=4)
        self.assertIn("## 4. p (?)", md)
        self.assertIn("(last 1 of 4)", md)


class Cmd(TempEnv):
    def setUp(self):
        super().setUp()
        self.path = self.transcript(SID, [human("q1"), asst("r1", "m1"), human("q2"), asst("r2", "m2"),
                                          human("q3"), asst("r3", "m3")])
        self.insert(session_id=SID, title="Alpha work", transcript=self.path)
        self.insert(session_id=SID2, title="beta", transcript=None)
        self.insert(session_id=SID3, title="Beta", transcript=None)

    def run_cmd(self, *argv):
        p = argparse.ArgumentParser()
        replies.add_arguments(p)
        a = p.parse_args(list(argv))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = replies.cmd(self.cfg, self.conn, a)
        return rc, out.getvalue(), err.getvalue()

    def test_prefix_writes_private_file(self):
        rc, out, _ = self.run_cmd("11111111-2222")
        self.assertEqual(rc, 0)
        want = os.path.join(config.db_dir(self.cfg), "replies", "11111111.md")
        self.assertEqual(out.strip(), want)
        self.assertEqual(stat.S_IMODE(os.stat(want).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(want)).st_mode), 0o700)
        with open(want) as fh:
            md = fh.read()
        self.assertTrue(md.startswith("# Alpha work (11111111)"))
        self.assertIn("## 3. q3", md)

    def test_title_case_insensitive_and_stdout_last(self):
        rc, out, _ = self.run_cmd("ALPHA WORK", "--stdout", "--last", "2")
        self.assertEqual(rc, 0)
        self.assertNotIn("q1", out)
        self.assertIn("## 2. q2", out)
        self.assertIn("## 3. q3", out)
        self.assertIn("(last 2 of 3)", out)
        self.assertFalse(os.path.exists(os.path.join(config.db_dir(self.cfg), "replies")))

    def test_ambiguous_prefix_and_title(self):
        rc, _, err = self.run_cmd("11111111")
        self.assertEqual(rc, 2)
        self.assertIn('11111111 "Alpha work"', err)
        self.assertIn('11111111 "beta"', err)
        rc, _, err = self.run_cmd("beta")
        self.assertEqual(rc, 2)
        self.assertIn("ambiguous", err)
        self.assertIn('33333333 "Beta"', err)

    def test_title_without_its_parent_tag(self):
        self.insert(session_id="77777777-2222-3333-4444-555555555555", title="Gamma bench ^aaaa1111",
                    transcript=self.path)
        for target in ("gamma bench", "Gamma bench ^aaaa1111", "Gamma bench +aaaa1111", "Gamma bench +AAAA1111"):
            rc, out, err = self.run_cmd(target, "--stdout")
            self.assertEqual(rc, 0, (target, err))
            self.assertTrue(out.startswith("# Gamma bench ^aaaa1111 (77777777)"), target)
        # a tag naming another parent never matches (the same filter as peer)
        rc, _, err = self.run_cmd("Gamma bench +deadbeef", "--stdout")
        self.assertEqual(rc, 2)
        self.assertIn("unknown session", err)
        self.insert(session_id="88888888-2222-3333-4444-555555555555", title="Gamma bench +0123abcd")
        rc, _, err = self.run_cmd("gamma bench")
        self.assertEqual(rc, 2)
        self.assertIn("ambiguous", err)
        self.assertEqual(self.run_cmd("^aaaa1111")[0], 2)

    def test_unknown_and_no_transcript(self):
        self.assertEqual(self.run_cmd("nope nope")[0], 2)
        self.assertEqual(self.run_cmd("deadbeef")[0], 2)
        rc, _, err = self.run_cmd(SID3)
        self.assertEqual(rc, 2)
        self.assertIn("no transcript", err)

    def test_transcript_found_by_search_and_title_fallbacks(self):
        sid = "44444444-2222-3333-4444-555555555555"
        self.transcript(sid, [{"type": "ai-title", "aiTitle": "From transcript"}, human("hey"),
                              asst("yo", "m1")], cwd_dir="other")
        self.insert(session_id=sid, title=None, transcript=None, cwd="/x/myrepo")
        rc, out, _ = self.run_cmd("44444444", "--stdout")
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("# From transcript (44444444)"))
        sid5 = "55555555-2222-3333-4444-555555555555"
        self.transcript(sid5, [human("hey")], cwd_dir="other")
        self.insert(session_id=sid5, title=None, transcript=None, cwd="/x/myrepo/")
        rc, out, _ = self.run_cmd(sid5, "--stdout")
        self.assertTrue(out.startswith("# myrepo (55555555)"))
        sid6 = "66666666-2222-3333-4444-555555555555"
        self.transcript(sid6, [human("unledgered")], cwd_dir="other")
        rc, out, _ = self.run_cmd(sid6.upper(), "--stdout")
        self.assertEqual(rc, 0)
        self.assertIn("unledgered", out)

    def test_default_target_from_env(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SID}):
            os.environ.pop("CLAUDE_SESSION_ID", None)
            rc, out, _ = self.run_cmd("--stdout")
        self.assertEqual(rc, 0)
        self.assertIn("Alpha work", out)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_SESSION_ID", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            self.assertEqual(self.run_cmd("--stdout")[0], 2)

    def test_open_runs_md_open_and_ignores_failure(self):
        calls = []
        with mock.patch.object(replies.shutil, "which", lambda n: "/bin/md-open"), \
                mock.patch.object(replies.subprocess, "call", lambda argv: calls.append(argv) or 1):
            rc, out, _ = self.run_cmd(SID, "--open")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["md-open", out.strip()]])
        with mock.patch.object(replies.shutil, "which", lambda n: None), \
                mock.patch.object(replies.subprocess, "call", lambda argv: calls.append(argv)):
            self.assertEqual(self.run_cmd(SID, "--open")[0], 0)
        self.assertEqual(len(calls), 1)
