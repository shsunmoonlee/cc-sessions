"""dotclaude#166: a hibernated tab's "[zz] <title>" also goes through the tty as OSC 0. On
iTerm2 3.7 an empty OSC title (the exiting Claude clearing its title) hides the name
async_set_name gave, and only an OSC title written after it wins. Eviction and restore build
the name with the same helper. Fakes and pipes only: no real tty, no iTerm2."""
import asyncio
import time
from unittest import mock

from helpers import TempEnv, load_daemon

from ccsessions import ledger, procs
from ccsessions import tabs as tabfile

from test_daemon import Clock, FakeTabs
from test_tty_reset import Pipe

D = load_daemon()
NOW = 2_000_000_000.0
DIRTY = "Fix \x1b]0;evil\x07 bug\nnext\tline\x9b31m\x7fend"


def arun(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def osc(name):
    return ("\x1b]0;%s\x07" % name).encode()


class Base(TempEnv):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.alive = True
        self.pipe = Pipe(self)
        self.writes = []
        self.wrote = None  # None: every byte gets out
        for name, fn in (("tty_open", lambda tty: self.pipe.w), ("tty_write_fd", self.writer)):
            p = mock.patch.object(procs, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def writer(self, fd, data, timeout_s):
        self.writes.append(data)
        return len(data) if self.wrote is None else self.wrote

    def evict(self, jobs, title="Title"):
        row = self.insert(session_id="s1", state="idle", last_event_at=NOW - 3600, iterm_guid="G1",
                          cwd="/w", title=title)
        tabs = FakeTabs(jobs)

        def kill(pid, sig):
            self.alive = False
        ev = D.Evictor(self.conn, self.cfg, tabs, kill=kill, identity=lambda r: self.alive,
                       clock=self.clock, sleep=self.clock.sleep, children=lambda r: [],
                       child_probe=lambda p, s: "gone")
        arun(ev.evict(row, 12, 1.0, title=title))
        return tabs

    def names(self, tabs):
        return [c[2] for c in tabs.calls if c[0] == "name"]

    def injected(self, tabs):
        return [c[2] for c in tabs.calls if c[0] == "inject"]


class AtAShell(Base):
    def test_the_title_follows_the_banner_in_the_one_write(self):
        tabs = self.evict(["zsh"])
        self.assertEqual(len(self.writes), 1)
        data = self.writes[0]
        self.assertTrue(data.startswith((procs.TTY_ABORT + D.TTY_RESET).encode()))
        self.assertTrue(data.endswith(osc("[zz] Title")), data[-40:])
        self.assertLess(data.index(b"hibernated to free memory"), data.rindex(b"\x1b]0;"))
        self.assertEqual(self.names(tabs), ["[zz] Title"])
        self.assertEqual(self.injected(tabs), [])
        self.assertTrue(self.pipe.write_end_closed())

    def test_zero_bytes_out_injects_the_same_title(self):
        self.wrote = 0
        tabs = self.evict(["zsh"])
        inj = self.injected(tabs)
        self.assertEqual(len(inj), 1)
        self.assertTrue(inj[0].endswith(osc("[zz] Title")))
        self.assertEqual(inj[0], self.writes[0][len(procs.TTY_ABORT):])
        self.assertEqual(self.names(tabs), ["[zz] Title"])


class NotAtAShell(Base):
    def test_only_the_title_goes_through_the_tty(self):
        tabs = self.evict(["vim"])
        self.assertEqual(self.writes, [procs.TTY_ABORT.encode() + osc("[zz] Title")])
        self.assertNotIn(D.TTY_RESET.encode(), self.writes[0])
        self.assertEqual(self.names(tabs), ["[zz] Title"])
        self.assertEqual([c[0] for c in tabs.calls if c[0] != "job"], ["name"])
        self.assertTrue(self.pipe.write_end_closed())

    def test_zero_bytes_out_puts_nothing_in_the_tab(self):
        self.wrote = 0
        with self.assertLogs("cc-sessions", "WARNING") as logs:
            tabs = self.evict(["vim"])
        self.assertEqual(self.injected(tabs), [])
        self.assertTrue(any("title not written" in m for m in logs.output), logs.output)

    def test_no_tty_writes_nothing_and_still_names(self):
        with mock.patch.object(procs, "tty_open", lambda tty: None):
            tabs = self.evict(["vim"])
        self.assertEqual((self.writes, self.injected(tabs)), ([], []))
        self.assertEqual(self.names(tabs), ["[zz] Title"])


class DirtyTitles(Base):
    def assert_clean(self, payload):
        start = payload.rindex(b"\x1b]0;") + 4
        self.assertTrue(payload.endswith(b"\x07"))
        body = payload[start:-1].decode("utf-8")
        self.assertFalse([c for c in body if ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f], body)
        return body

    def clean_case(self, jobs):
        tabs = self.evict(jobs, title=DIRTY)
        body = self.assert_clean(self.writes[0])
        self.assertEqual(body, "[zz] Fix ]0;evil bugnextline31mend")
        self.assertEqual(self.names(tabs), [body])

    def test_control_characters_never_reach_the_osc_payload_at_a_shell(self):
        self.clean_case(["zsh"])

    def test_control_characters_never_reach_the_osc_payload_not_at_a_shell(self):
        self.clean_case(["vim"])

    def test_the_banner_text_is_cleaned_too(self):
        self.evict(["zsh"], title=DIRTY)
        banner = self.writes[0][:self.writes[0].rindex(b"\x1b]0;")]
        self.assertNotIn(b"\x1b]0;evil", banner)
        self.assertIn(b"Fix ]0;evil bugnextline31mend: hibernated", banner)

    def test_clean_title_is_bounded(self):
        self.assertEqual(len(tabfile.clean_title("x" * 5000)), tabfile.TITLE_MAX)
        self.assertEqual(len(D.osc_title("y" * 5000)), len("\x1b]0;\x07") + tabfile.TITLE_MAX)


class SameNameAsRestore(Base):
    def test_title_tab_and_eviction_build_the_same_name(self):
        tabs = self.evict(["zsh"], title=DIRTY)
        evicted = self.names(tabs)[0]
        row = ledger.get(self.conn, "s1")
        d = D.Daemon(self.cfg, self.conn, None, None, False)
        rt = FakeTabs(["zsh"])
        rt.tty_now = "ttys001"
        d.tabs = rt

        async def title(r, link=False):
            return DIRTY
        d.resume_title = title
        self.assertEqual(arun(d.title_tab(row, time.time())), "titled")
        self.assertEqual(self.names(rt), [evicted])
        self.assertEqual(self.injected(rt), [osc(evicted)])
        self.assertEqual(evicted, D.zz_title(DIRTY))


PARENT = "aaaa1111-1111-4222-8333-444444444444"


class FamilyTags(Base):
    """A linked child's [zz] name and banner carry its parent tag once; an unlinked one is
    exactly as before."""

    def link(self, relation="independent"):
        ledger.add_link(self.conn, "s1", PARENT, relation)

    def test_unlinked_zz_title_is_unchanged(self):
        for t in ("Title", DIRTY, "x" * 5000, "Bench ^aaaa1111", ""):
            self.assertEqual(D.zz_title(t), ("[zz] " + tabfile.clean_title(t))[:tabfile.TITLE_MAX], t)
        tabs = self.evict(["zsh"])
        self.assertEqual(self.names(tabs), ["[zz] Title"])
        self.assertTrue(self.writes[0].endswith(osc("[zz] Title")))

    def test_linked_child_is_tagged_through_osc_and_set_name(self):
        self.link()
        tabs = self.evict(["zsh"], title="Bench run")
        self.assertEqual(self.names(tabs), ["[zz] Bench run ^aaaa1111"])
        self.assertTrue(self.writes[0].endswith(osc("[zz] Bench run ^aaaa1111")))
        self.assertIn(b"Bench run ^aaaa1111: hibernated", self.writes[0])

    def test_not_at_a_shell_the_title_is_tagged_too(self):
        self.link("dependent")
        tabs = self.evict(["vim"], title="Slice one")
        self.assertEqual(self.names(tabs), ["[zz] Slice one +aaaa1111"])
        self.assertEqual(self.writes, [procs.TTY_ABORT.encode() + osc("[zz] Slice one +aaaa1111")])

    def test_an_already_tagged_title_is_not_doubled(self):
        self.link()
        tabs = self.evict(["zsh"], title="Bench run ^aaaa1111")
        self.assertEqual(self.names(tabs), ["[zz] Bench run ^aaaa1111"])
        self.assertEqual(D.zz_title("Bench ^aaaa1111 run", {"parent_sid": PARENT, "relation": "independent"}),
                         "[zz] Bench run ^aaaa1111")

    def test_a_long_title_keeps_the_tag_within_the_cap(self):
        name = D.zz_title("y" * 5000, {"parent_sid": PARENT, "relation": "independent"})
        self.assertEqual(len(name), tabfile.TITLE_MAX)
        self.assertTrue(name.startswith("[zz] y") and name.endswith("y ^aaaa1111"), name)

    def test_a_missing_links_table_means_no_tag_and_no_error(self):
        self.conn.execute("DROP TABLE links")
        tabs = self.evict(["zsh"], title="Bench run")
        self.assertEqual(self.names(tabs), ["[zz] Bench run"])
        self.assertIsNone(D.link_of(self.conn, "s1"))

    def test_title_tab_is_tagged_like_the_eviction(self):
        self.link()
        tabs = self.evict(["zsh"], title="Bench run")
        evicted = self.names(tabs)[0]
        row = ledger.get(self.conn, "s1")
        d = D.Daemon(self.cfg, self.conn, None, None, False)
        rt = FakeTabs(["zsh"])
        rt.tty_now = "ttys001"
        d.tabs = rt
        self.assertEqual(arun(d.title_tab(row, time.time())), "titled")
        self.assertEqual(self.names(rt), [evicted])
        self.assertEqual(self.injected(rt), [osc("[zz] Bench run ^aaaa1111")])
        self.assertEqual(ledger.get(self.conn, "s1")["title"], "Bench run")

    def title_tab_name(self, row):
        d = D.Daemon(self.cfg, self.conn, None, None, False)
        rt = FakeTabs(["zsh"])
        rt.tty_now = "ttys001"
        d.tabs = rt
        self.assertEqual(arun(d.title_tab(row, time.time())), "titled")
        return self.names(rt)[0]

    def separator_case(self, sep):
        """Eviction and title_tab give the identical single-tag name for a title whose
        separator before the tag is not printable."""
        self.link()
        title = "Bench" + sep + "^aaaa1111"
        tabs = self.evict(["zsh"], title=title)
        self.assertEqual(self.names(tabs), ["[zz] Bench ^aaaa1111"])
        self.assertIn(b"Bench ^aaaa1111: hibernated", self.writes[0])
        row = ledger.get(self.conn, "s1")
        row["title"] = title
        self.assertEqual(self.title_tab_name(row), "[zz] Bench ^aaaa1111")
        self.assertEqual(D.zz_title(title, ledger.get_link(self.conn, "s1")), "[zz] Bench ^aaaa1111")

    def test_nbsp_separator(self):
        self.separator_case("\u00a0")

    def test_tab_separator(self):
        self.separator_case("\t")

    def test_newline_separator(self):
        self.separator_case("\n")

    def test_ideographic_space_separator(self):
        self.separator_case("\u3000")

    def test_the_banner_keeps_the_tag_on_a_long_title(self):
        self.link()
        self.evict(["zsh"], title="w" * 5000)
        banner = self.writes[0][:self.writes[0].rindex(b"\x1b]0;")]
        line = [l for l in banner.split(b"\r\n") if b"hibernated to free memory" in l][0]
        self.assertIn(b"w ^aaaa1111: hibernated", line)
        self.assertEqual(D.tagged_clean("w" * 5000, None), "w" * tabfile.TITLE_MAX)

    def test_a_locked_ledger_on_the_link_read_still_prepares_the_tab(self):
        self.link()
        with mock.patch.object(ledger, "get_link", side_effect=D.sqlite3.OperationalError("database is locked")), \
                self.assertLogs("cc-sessions", "WARNING") as logs:
            tabs = self.evict(["zsh"], title="Bench run")
        self.assertEqual(self.names(tabs), ["[zz] Bench run"])
        self.assertTrue(self.writes[0].endswith(osc("[zz] Bench run")))
        self.assertTrue(any("link of s1 unreadable" in m for m in logs.output), logs.output)
        with mock.patch.object(ledger, "get_link", side_effect=D.sqlite3.DatabaseError("file is not a database")):
            self.assertIsNone(D.link_of(self.conn, "s1"))
