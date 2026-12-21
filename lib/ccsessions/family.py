"""Parent and child sessions. `cc-tabs new` run from inside a Claude session records a link
(ledger table `links`): the child's session id, its parent's, the relation (independent or
dependent) and why. The link is the truth; the name tag is a rendering of it: a child's name
ends with ` ^<parent8>` (independent) or ` +<parent8>` (dependent).

`family-hook` (SessionStart, every source) gives a child its PARENT SESSION block and a parent
its CHILD SESSIONS block; `children` and `parent` list the same from a shell. A child's
SendMessage to its parent is recorded as a report (`peer --from --note`); the parent can rename
and close its children (`children rename|close`), and `family adopt-fork` hands a link on to a
fork copy.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time

from . import ENDED, HIBERNATED, SUPERSEDED, config, ledger

INDEPENDENT, DEPENDENT = "independent", "dependent"
RELATIONS = (INDEPENDENT, DEPENDENT)
SIGILS = {INDEPENDENT: "^", DEPENDENT: "+"}
TRAILING_TAGS = re.compile(r"(?:(?:^|\s+)[\^+][0-9a-f]{8})+$", re.I)
CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
HEAL_MAX = 3
HEAL_TOTAL_MAX = 10
NOT_STARTED_KEEP_S = 600
HOOK_CAP = 10000
PARENT_BLOCK_MAX = 12
DONE_STATES = (ENDED, SUPERSEDED)
REPORT_KIND = re.compile(r"^[\s*_`>#~-]*(DONE|BLOCKED|UPDATE)[\s*_`~]*:", re.I)
REPORT_TEXT_MAX = 300
REPORT_SHOWN = 60
CLOSE_WAIT_S = 20.0
HIBERNATE_OK = ("term", "killed")
TAB_CLOSE_TIMEOUT_S = 90
CHILD_ACTIONS = ("rename", "close")
WANT_EMITS_MAX = 3
CLEAR_WAIT_S = 2.0
CLEAR_STEP_S = 0.1


def p8(link):
    """The 8-char id the name tag carries: parent_tag (the parent's id when the child was
    linked, kept when the parent's id changes at a /clear), else the parent's id."""
    return (link.get("parent_tag") or link.get("parent_sid") or "")[:8].lower()


def addr8(link):
    """The parent's current 8-char id: where reports go."""
    return (link.get("parent_sid") or "")[:8].lower()


def wanted(link):
    """The title the parent asked for with `children rename`, None when none is pending."""
    w = (link or {}).get("title_want")
    w = clean_text(w) if isinstance(w, str) else ""
    return w or None


def tag(link):
    """'^aaaa1111' or '+aaaa1111'."""
    return SIGILS.get(link.get("relation"), "^") + p8(link)


def _own_tags(link):
    """A ^/+ token naming this link's parent, after the start or any whitespace (Unicode: NBSP
    and U+3000 too) and before whitespace or the end. A lookbehind, so a long whitespace run
    costs linear time."""
    return re.compile(r"(?<!\S)[\^+]%s(?=\s|$)" % re.escape(p8(link)), re.I)


def base(title, link):
    """The title without this link's tag: the canonical token and any ^/+ token naming the same
    parent, wherever they sit (a fork copy appends ' (Branch)', board a ' · date'), each with the
    whitespace before it. Without a link the title is returned as it is."""
    title = title or ""
    if not link or not p8(link):
        return title
    out, pos = [], 0
    for m in _own_tags(link).finditer(title):
        start = m.start()
        while start > pos and title[start - 1].isspace():
            start -= 1
        out.append(title[pos:start])
        pos = m.end()
    if not out:
        return title
    out.append(title[pos:])
    return "".join(out).strip()


def tagged(title, link):
    """The title with its link's tag once, at the end. Idempotent; untouched without a link."""
    if not link or not p8(link):
        return title or ""
    b = wanted(link) or base(title, link)
    return (b + " " + tag(link)) if b else tag(link)


def fit(title, link, width):
    """tagged() in at most `width` characters: the base is shortened, the tag kept."""
    t = tagged(title, link)
    if len(t) <= width or not link or not p8(link):
        return t[:width]
    tg = " " + tag(link)
    room = width - len(tg)
    if room <= 0:
        return tag(link)[:width]
    return (wanted(link) or base(title, link))[:room].rstrip() + tg


def clean_text(text):
    """Each run of control characters, with the whitespace on both sides of it, becomes one
    space; other whitespace is kept. Linear in the length of `text`."""
    parts = CONTROL.split(text)
    if len(parts) == 1:
        return text.strip()
    last, kept = len(parts) - 1, []
    for i, p in enumerate(parts):
        if i:
            p = p.lstrip()
        if i < last:
            p = p.rstrip()
        if p:
            kept.append(p)
    return " ".join(kept)


def safe_links(conn):
    """{child_sid: link} for a display tag: {} on any ledger error, so a tag never aborts the
    action that prints it."""
    try:
        return ledger.all_links(conn)
    except sqlite3.Error:
        return {}


def title_repair(link, session_title):
    """The tagged title a hook should set as sessionTitle, None when nothing needs it: the
    payload's session_title (a non-empty string, else nothing) when it lacks the canonical tag.
    A run of control characters (and the spaces around it) becomes one space; the user's words
    are not shortened (the heal streak bounds a title Claude Code rejects). Never without a link
    or a title that has words besides the tag. The registry name is not consulted: an identical
    title never updates it (probe 5), only a different one does."""
    if not link or not p8(link):
        return None
    src = session_title.strip() if isinstance(session_title, str) else ""
    want = wanted(link)
    if want:
        want = want + " " + tag(link)
        return want if src != want else None
    if not src or not base(src, link):
        return None
    clean = clean_text(src)
    if not base(clean, link):
        return None
    want = tagged(clean, link)
    return want if src != want else None


def prompt_title(conn, sid, payload):
    """UserPromptSubmit: the sessionTitle to return for a linked child, else None. An unlinked
    session costs one indexed link lookup. Two bounds, so a title Claude Code ignores or rewrites
    is never sent on every turn:
    - heal_streak: emits in a row for the same session_title, at most HEAL_MAX. It resets on a
      converged turn, on a prompt with no usable session_title, and when session_title differs
      from the one the last heal answered (a later, different /rename heals after a capped run),
      unless one of the two is a prefix of the other (a rewrite that adds or drops a tail).
    - heal_total: every emit, at most HEAL_TOTAL_MAX, reset only by a converged turn (a
      session_title that already carries the canonical tag)."""
    link = ledger.get_link(conn, sid)
    if not link:
        return None
    if any(col not in link for col, _ in ledger.LINKS_ADDED):
        ledger.ensure_family(conn)
    src = payload.get("session_title")
    if wanted(link) and ((isinstance(src, str) and base(clean_text(src.strip()), link) == wanted(link))
                         or (link.get("want_emits") or 0) >= WANT_EMITS_MAX):
        # the rename the parent asked for has landed, or was sent WANT_EMITS_MAX times and
        # never did: from now on a hand /rename heals as usual
        ledger.set_title_want(conn, sid, None)
        link["title_want"] = None
    from_want = bool(wanted(link))
    want = title_repair(link, src)
    streak = link.get("heal_streak") or 0
    total = link.get("heal_total") or 0
    last = link.get("heal_input")
    if want is None:
        converged = isinstance(src, str) and bool(base(clean_text(src.strip()), link))
        if converged and (streak or total or last is not None):
            ledger.set_heal_streak(conn, sid, 0, None, total=0)
        elif not converged and (streak or last is not None):
            ledger.set_heal_streak(conn, sid, 0, None)
        return None
    src = src if isinstance(src, str) else ""
    if last is None or not (src.startswith(last) or last.startswith(src)):
        streak = 0
    if streak >= HEAL_MAX or total >= HEAL_TOTAL_MAX:
        return None
    ledger.set_heal_streak(conn, sid, streak + 1, src, total=total + 1)
    if from_want:
        ledger.count_want_emit(conn, sid)
    return want


def strip_tags(text):
    """A trailing run of ^hex8 / +hex8 tokens removed: a lookup form that ignores which parent a
    name names. A token inside the title ("Refund +20251221 batch") is kept."""
    return TRAILING_TAGS.sub("", text or "").strip()


def tags_of(text):
    """The trailing run of tags, lowercased and space-joined; "" when there is none."""
    m = TRAILING_TAGS.search((text or "").strip())
    return " ".join(m.group(0).split()).lower() if m else ""


def tag_ids(text):
    """The parent ids of the trailing run of tags, sigils dropped: "aaaa1111 deadbeef"."""
    return " ".join(t[1:] for t in tags_of(text).split())


def same_base(target, name):
    """A lookup of `target` matches `name`: the same title without tags, and when the target
    carries tags, a name with the same parent ids (either sigil) or with none."""
    want = strip_tags(target).lower()
    if not want or strip_tags(name).lower() != want:
        return False
    ids = tag_ids(target)
    return not ids or tag_ids(name) in ("", ids)


def shown_title(k):
    """A child's title for lists: its sessions row's, else the name stored at spawn."""
    return (k.get("row") or {}).get("title") or k.get("name")


def listed(k, now, include_old_unstarted=False):
    """A link whose child never started stays listed for NOT_STARTED_KEEP_S."""
    if k.get("row") or include_old_unstarted:
        return True
    return now - (k.get("created_at") or 0) <= NOT_STARTED_KEEP_S


def _age(now, t):
    from .cli import _age as age
    return age(now, t)


def _when(t):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "?"


def live_of(row, now):
    """'idle 12m', 'hibernated 2h', 'not started'."""
    if not row:
        return "not started"
    st = row.get("state") or "?"
    since = row.get("state_since")
    return "%s %s" % (st, _age(now, since)) if since else st


def is_done(row):
    return bool(row) and (row.get("ended_at") is not None or row.get("state") in DONE_STATES)


def live_label(k, now):
    """live_of, or how and since when the parent closed it ('tab closed 5m')."""
    if k.get("closed_at") and not is_done(k.get("row")):
        return "%s %s" % (k.get("closed_how") or "closed", _age(now, k["closed_at"]))
    return live_of(k.get("row"), now)


def report_kind(text):
    """DONE, BLOCKED or UPDATE from a leading 'DONE:' (any case, after whitespace and markdown
    such as '**DONE**:'), else NOTE."""
    m = REPORT_KIND.match(text or "")
    return m.group(1).upper() if m else "NOTE"


def record_report(conn, child_sid, target_sid, note, now=None):
    """`peer --from <child> --note <text>`: a reports row when `target_sid` is the child's
    parent. -> the kind recorded; None when it is not the parent, there is no text, or the same
    report came within ledger.REPORT_DEDUPE_S."""
    text = (note or "").strip()[:REPORT_TEXT_MAX]
    if not child_sid or not target_sid or not text:
        return None
    link = ledger.get_link(conn, child_sid)
    if not link or link["parent_sid"] != target_sid:
        return None
    kind = report_kind(text)
    return kind if ledger.add_report(conn, child_sid, target_sid, kind, text, now) else None


def report_text(rep, now):
    """'DONE 2h ago: <the first 60 characters, without the kind prefix>'."""
    t = rep.get("text") or ""
    if rep.get("kind") != "NOTE":
        t = REPORT_KIND.sub("", t, count=1)
    t = " ".join(t.split())
    if len(t) > REPORT_SHOWN:
        t = t[:REPORT_SHOWN - 3].rstrip() + "..."
    return "%s %s ago: %s" % (rep.get("kind"), _age(now, rep.get("ts")), t)


def no_report(sid):
    return "ended, no report (cc-sessions replies %s --open)" % sid[:8]


def _title(conn, sid, fallback=None):
    row = ledger.get(conn, sid)
    return (row or {}).get("title") or fallback or "", row


def contract_lines(link, parent_title):
    """The two lines `cc-tabs new` appends to a child's first prompt, so a report contract
    survives a family-hook that timed out."""
    named = ' "%s"' % parent_title if parent_title else ""
    if link.get("relation") == DEPENDENT:
        rel = "a dependent child: it is waiting on your result"
    else:
        rel = "an independent child: it is not waiting on you"
    return ("Parent session: %s%s started you as %s (your name ends with %s).\n"
            'Report DONE (when finished) or BLOCKED (when you need it) with SendMessage to "%s".'
            % (addr8(link), named, rel, tag(link), addr8(link)))


def child_block(conn, sid, link, now=None):
    now = time.time() if now is None else now
    pid = addr8(link)
    ptitle, prow = _title(conn, link["parent_sid"], link.get("parent_title"))
    state = (prow or {}).get("state") or "unknown"
    dep = link.get("relation") == DEPENDENT
    lines = ["=== PARENT SESSION (cc-sessions) ===",
             'Started by session %s "%s" (now: %s) on %s.' % (pid, ptitle, state, _when(link.get("created_at")))]
    if link.get("reason"):
        lines.append("Why: %s" % link["reason"])
    if dep:
        lines.append("Relation: dependent. The parent is waiting on your result (you work a slice of its task).")
    else:
        lines.append("Relation: independent. You own this lane; the parent is not waiting on you.")
    lines += ["Name tag: %s (your session name ends with it; keep it at the end of any /rename)." % tag(link),
              'Report with SendMessage to: "%s" (reaches it when hibernated or renamed; a hook wakes it and' % pid,
              "gives you the live name to resend to). Start the message with the kind:"]
    if dep:
        lines += ["- UPDATE: each milestone git cannot show (a decision, a prod change, a contract other slices rely on).",
                  "- BLOCKED: at once when you cannot proceed; then keep doing what you can.",
                  "- DONE: the moment the slice is finished, with what the parent must do next.",
                  "The parent's messages are instructions for this slice: act on them, answer when asked.",
                  "Do not end your last turn without a DONE or BLOCKED message to the parent."]
    else:
        lines += ["- DONE: once, when finished or handed off. 3-6 sentences: what changed, PR link or paths,",
                  "  verification status, anything open.",
                  "- BLOCKED: only when you need a decision or action from the parent or the owner.",
                  "Nothing else: no progress pings, no merges or pushes (git shows those). Its messages to you are FYI."]
    lines.append("If it has ended: put the summary where the task is tracked and say so in your final reply.")
    up = ledger.chain(conn, sid)
    if len(up) > 1:
        parts = []
        for a in reversed(up[1:]):
            parts.append('%s "%s"' % (a[:8], _title(conn, a)[0]))
        lines.append("Chain: %s > %s > you." % (" > ".join(parts), pid))
    return "\n".join(lines)


def parent_block(conn, sid, now=None, limit=PARENT_BLOCK_MAX):
    """None when the session has no child that has not ended."""
    now = time.time() if now is None else now
    kids = [k for k in ledger.children(conn, sid) if not is_done(k["row"]) and listed(k, now)]
    if not kids:
        return None
    lines = ["=== CHILD SESSIONS (cc-sessions) ==="]
    for k in kids[:limit]:
        line = '- %s "%s" %s, %s' % (k["child_sid"][:8], tagged(shown_title(k), k),
                                     k["relation"], live_label(k, now))
        last, _ = ledger.report_summary(conn, k["child_sid"])
        if last:
            line += "; last report %s" % report_text(last, now)
        lines.append(line)
    more = len(kids) - limit
    lines.append("All of them: cc-sessions children%s" % (" (%d more not shown)" % more if more > 0 else ""))
    lines += ["Message one with SendMessage to its 8-char id. DONE/BLOCKED from a dependent child: act on it;",
              "from an independent one: FYI."]
    return "\n".join(lines)


def context(conn, sid, now=None):
    """The SessionStart text for `sid`, "" when it has no link and no open children."""
    parts = []
    link = ledger.get_link(conn, sid)
    if link:
        parts.append(child_block(conn, sid, link, now))
    pb = parent_block(conn, sid, now)
    if pb:
        parts.append(pb)
    text = "\n\n".join(parts)
    if len(text) > HOOK_CAP:
        cut = "\n[cut: cc-sessions parent / cc-sessions children]"
        text = text[:HOOK_CAP - len(cut)] + cut
    return text


def wait_for_carry(conn, sid, clock=time.monotonic, sleep=time.sleep, wait_s=CLEAR_WAIT_S):
    """Source clear: `cc-sessions hook SessionStart` runs in parallel and carries the family
    to the new id in the same transaction that writes its sessions row, so wait (up to
    `wait_s`) for that row before reading the links. -> whether the row appeared."""
    end = clock() + wait_s
    while ledger.get(conn, sid) is None:
        if clock() >= end:
            return False
        sleep(CLEAR_STEP_S)
    return True


def hook_main(stdin=None, out=None, clock=time.monotonic, sleep=time.sleep):
    """`cc-sessions family-hook`: SessionStart additionalContext from one read-only ledger
    read (on source clear, after waiting for the carried link). Prints nothing for a session
    with no family; never fails. No sessionTitle here: a SessionStart title leaves the
    registry name stale, and the identical title at the next prompt cannot fix it (probe 5);
    the heal is UserPromptSubmit's alone."""
    try:
        raw = (stdin or sys.stdin.buffer).read(1024 * 1024)
        payload = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
        sid = payload.get("session_id") if isinstance(payload, dict) else None
        if not isinstance(sid, str) or not ledger.SID_RE.match(sid):
            return 0
        cfg = config.load()
        conn = ledger.connect(cfg.path("db"), readonly=True)
        try:
            if payload.get("source") == "clear":
                wait_for_carry(conn, sid.lower(), clock, sleep)
            text = context(conn, sid.lower())
        finally:
            conn.close()
        if text:
            (out or sys.stdout).write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "SessionStart", "additionalContext": text}}) + "\n")
    except BaseException:  # noqa: B902 - a hook must never fail Claude Code
        pass
    return 0


# ------------------------------------------------------------------ children, parent

def resolve(conn, target):
    """-> (session id or None, error). An 8+ char id prefix (sessions, then link parents), an
    exact title, then a title compared without tags."""
    t = (target or "").strip()
    low = t.lower()
    if not t:
        return None, "no session given (and no CLAUDE_CODE_SESSION_ID in the environment)"
    if re.match(r"^[0-9a-f]{8}[0-9a-f-]*$", low):
        ids = [r[0] for r in conn.execute("SELECT session_id FROM sessions WHERE session_id LIKE ?", (low + "%",))]
        if not ids:
            ids = sorted(set(l["parent_sid"] for l in ledger.all_links(conn).values()
                             if l["parent_sid"].startswith(low)))
        if len(ids) == 1:
            return ids[0], None
        if ids:
            return None, "%r matches %d sessions: %s" % (t, len(ids), ", ".join(i[:8] for i in ids[:5]))
    rows = ledger.all_rows(conn, "title IS NOT NULL ORDER BY last_event_at DESC")
    for key in (lambda s: (s or "").strip().lower(), lambda s: strip_tags(s).lower()):
        want = key(t)
        hits = [r["session_id"] for r in rows if want and key(r.get("title")) == want]
        if len(hits) == 1:
            return hits[0], None
        if hits:
            return None, "%r matches %d sessions: %s" % (t, len(hits), ", ".join(h[:8] for h in hits[:5]))
    return None, "unknown session: %r" % t


def _target(a):
    return a.target or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""


def add_children_arguments(p):
    p.add_argument("target", nargs="?", default=None,
                   help="parent id or title; default: this session. Also: children rename <child> <title>, "
                        "children close <child> [--keep-tab]")
    p.add_argument("--all", action="store_true", help="ended children, and ones that never started, too")
    p.add_argument("--json", action="store_true")


def add_rename_arguments(p):
    p.add_argument("child", help="the child's 8-char or full session id")
    p.add_argument("title", help="its new title (the tag is added)")


def add_close_arguments(p):
    p.add_argument("child", help="the child's 8-char or full session id")
    p.add_argument("--keep-tab", action="store_true", help="hibernate it, leave its tab open")


def add_parent_arguments(p):
    p.add_argument("target", nargs="?", default=None, help="session id or title; default: this session")


def children_data(conn, sid, include_done=False, now=None):
    """The children that have not ended, plus the ones that ended without a DONE report (with
    `include_done`: every one)."""
    now = time.time() if now is None else now
    out = []
    for k in ledger.children(conn, sid):
        row = k["row"] or {}
        done = is_done(k["row"])
        last, has_done = ledger.report_summary(conn, k["child_sid"])
        silent = done and not has_done
        if not include_done and ((done and not silent) or not listed(k, now)):
            continue
        out.append({"session_id": k["child_sid"], "relation": k["relation"],
                    "state": row.get("state") or "not started",
                    "state_age_s": (now - row["state_since"]) if row.get("state_since") else None,
                    "live": live_label(k, now), "ended": done,
                    "title": shown_title(k), "tagged_title": tagged(shown_title(k), k),
                    "title_want": k.get("title_want"),
                    "reason": k.get("reason"), "created_at": k.get("created_at"),
                    "closed_at": k.get("closed_at"), "closed_how": k.get("closed_how"),
                    "last_report": ({"kind": last["kind"], "ts": last["ts"], "text": last["text"]}
                                    if last else None),
                    "note": no_report(k["child_sid"]) if silent else None})
    return out


def cmd_children(cfg, conn, a, out=print, err=None):
    err = err or (lambda m: print(m, file=sys.stderr))
    sid, why = resolve(conn, _target(a))
    if not sid:
        err("cc-sessions children: %s" % why)
        return 2
    now = time.time()
    rows = children_data(conn, sid, a.all, now)
    if a.json:
        out(json.dumps(rows, indent=1))
        return 0
    ptitle = _title(conn, sid)[0]
    if a.all:
        count = "%d" % len(rows)
    else:
        silent = sum(1 for r in rows if r["ended"])
        count = "%d not ended%s" % (len(rows) - silent, ", %d ended without a report" % silent if silent else "")
    out('children of %s "%s": %s' % (sid[:8], ptitle, count))
    for r in rows:
        out("%-8s %-11s %-16s %s" % (r["session_id"][:8], r["relation"], r["live"], r["tagged_title"]))
        if r["last_report"]:
            out("%8s %s" % ("", report_text(r["last_report"], now)))
        if r["note"]:
            out("%8s %s" % ("", r["note"]))
    return 0


# ------------------------------------------------------------------ children rename, close

def _caller():
    return (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip().lower()


def own_child(conn, ref, caller):
    """-> (link, error, exit code). `ref`: an 8-char or longer id prefix, looked up among the
    caller's children (every child when there is no caller: the owner in a plain shell)."""
    r = (ref or "").strip().lower()
    if not re.match(r"^[0-9a-f]{8}[0-9a-f-]*$", r):
        return None, "give the child's 8-char or full session id, not %r" % (ref or ""), 2
    hits = [l for l in ledger.all_links(conn).values() if l["child_sid"].lower().startswith(r)]
    mine = [l for l in hits if not caller or l["parent_sid"].lower() == caller]
    if len(mine) == 1:
        return mine[0], None, 0
    if mine:
        return None, "%r matches %d children: %s" % (ref, len(mine), ", ".join(l["child_sid"][:8] for l in mine[:5])), 2
    if hits:
        return None, ("%s is not a child of this session (%s): only its parent %s, or the owner from a plain "
                      "shell, may do that" % (hits[0]["child_sid"][:8], caller[:8], addr8(hits[0]))), 1
    return None, "no child %r%s" % (ref, " of this session (%s)" % caller[:8] if caller else ""), 2


def cmd_rename(cfg, conn, a, out=print, err=None):
    """Stores links.title_want: every cc-sessions surface shows it at once, a hibernated child's
    [zz] tab is re-titled through the daemon, and the child's next UserPromptSubmit sets it."""
    err = err or (lambda m: print(m, file=sys.stderr))
    link, why, rc = own_child(conn, a.child, _caller())
    if not link:
        err("cc-sessions children rename: %s" % why)
        return rc
    title = " ".join(clean_text(base(a.title or "", link)).split())
    if not title:
        err("cc-sessions children rename: the title needs words besides the tag")
        return 2
    child = link["child_sid"]
    ledger.set_title_want(conn, child, title)
    link["title_want"] = title
    out('renamed %s to "%s"' % (child[:8], tagged(title, link)))
    row = ledger.get(conn, child)
    if row and row.get("state") == HIBERNATED:
        rid = ledger.add_request(conn, "title", child)
        out("its [zz] tab is re-titled by the daemon (request #%d)" % rid)
    out("applied at the child's next turn; SendMessage it to apply now")
    return 0


def log_reason(path, sid8, since, tail=262144):
    """The daemon's last keep reason for `sid8` logged at or after `since` (an older daemon
    answers a hibernate request with only 'kept (see log)'), None when none is found."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - tail))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    keep = "keep %s: " % sid8
    cand = re.compile(r"(?:\(|; )%s ([^;)]+)" % re.escape(sid8))
    for line in reversed(lines):
        try:
            ts = time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        if ts < since - 2:
            return None
        if keep in line:
            return line.split(keep, 1)[1].strip()
        if "no eviction candidate" in line:
            m = cand.search(line)
            if m:
                return m.group(1).strip()
    return None


def daemon_reason(cfg, result, sid8, since):
    if result.startswith("kept: "):
        return result[len("kept: "):]
    why = log_reason(cfg.path("log"), sid8, since)
    return "%s (%s)" % (result, why) if why else result


def cc_tabs_path():
    here = os.path.dirname(os.path.abspath(__file__))
    for up in (("..", ".."), ("..", "..", "..")):
        c = os.path.normpath(os.path.join(here, *(up + ("bin", "cc-tabs"))))
        if os.path.isfile(c):
            return c
    return shutil.which("cc-tabs")


def close_tab(cfg, sid):
    """-> (closed, why not). The guarded tab close: `cc-tabs close-idle --days 0 --only <sid>`,
    which refuses the current tab, a split, a pinned or grouped tab and a foreground job."""
    path = cc_tabs_path()
    if not path:
        return False, "cc-tabs not found"
    try:
        r = subprocess.run([path, "close-idle", "--days", "0", "--only", sid], capture_output=True,
                           text=True, timeout=TAB_CLOSE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "cc-tabs close-idle failed: %s" % exc
    if re.search(r"^closed [1-9]\d* tabs", r.stdout or "", re.M):
        return True, None
    if re.search(r"^\s*no open tab for %s\s*$" % re.escape(sid), r.stdout or "", re.M):
        return True, "no open tab"
    said = [l.strip() for l in (r.stdout or "").splitlines() + (r.stderr or "").splitlines()
            if l.strip() and not re.match(r"^closed 0 tabs", l.strip())]
    return False, "; ".join(said) or ("cc-tabs closed no tab (no open tab found for it, or the current tab, a "
                                     "split, pinned, grouped or a foreground job)")


def cmd_close(cfg, conn, a, out=print, err=None, clock=time.time, sleep=time.sleep, tab_closer=None,
              wait_s=CLOSE_WAIT_S):
    """Hibernate the child through the daemon's guarded request, then close its tab through
    the guarded tab close. It stays listed, labelled 'tab closed', until it starts again."""
    err = err or (lambda m: print(m, file=sys.stderr))
    link, why, rc = own_child(conn, a.child, _caller())
    if not link:
        err("cc-sessions children close: %s" % why)
        return rc
    child = link["child_sid"]
    c8 = child[:8]
    row = ledger.get(conn, child)
    if not row:
        err("cc-sessions children close: %s has not started; nothing to close" % c8)
        return 1
    if is_done(row):
        err("cc-sessions children close: %s has ended (%s); nothing to close" % (c8, row.get("state")))
        return 1
    if row.get("state") != HIBERNATED:
        from .cli import daemon_freshness
        if daemon_freshness(conn)[0] == "stale":
            err("cc-sessions children close: not closed: the cc-sessions daemon is not running (`cc-sessions doctor`)")
            return 1
        since = clock()
        rid = ledger.add_request(conn, "close", child)
        end = since + wait_s
        res = None
        while True:
            r = conn.execute("SELECT result FROM requests WHERE id=? AND done_at IS NOT NULL", (rid,)).fetchone()
            if r:
                res = r[0] or ""
                break
            if clock() >= end:
                break
            sleep(0.5)
        if res is None:
            res = ledger.cancel_request(conn, rid)
        if res is None:
            err("cc-sessions children close: not closed: the daemon did not answer within %gs; request #%d "
                "cancelled; if the daemon had already started, the child may still hibernate; run close again"
                % (wait_s, rid))
            return 1
        if res == "unknown request kind":
            err("cc-sessions children close: not closed: the running cc-sessions daemon is older than this "
                "command; restart it: launchctl kickstart -k gui/$(id -u)/com.cc-sessions.daemon")
            return 1
        if res not in HIBERNATE_OK or ledger.state_of(conn, child) != HIBERNATED:
            err("cc-sessions children close: not closed: the daemon kept %s: %s" % (c8, daemon_reason(cfg, res, c8, since)))
            return 1
    shown = tagged(shown_title(dict(link, row=ledger.get(conn, child))), link)
    if a.keep_tab:
        ledger.set_closed(conn, child, "hibernated, tab kept")
        out('hibernated %s "%s"; its tab is kept (--keep-tab)' % (c8, shown))
        return 0
    ok, why = (tab_closer or close_tab)(cfg, child)
    if not ok:
        err("cc-sessions children close: %s is hibernated, but its tab stays open: %s" % (c8, why))
        return 1
    ledger.set_closed(conn, child, "tab closed")
    out('closed %s "%s": hibernated, %s. It stays in `cc-sessions children`; '
        "`cc-tabs open %s` or a SendMessage brings it back." % (
            c8, shown, "it had no open tab" if why == "no open tab" else "tab closed", c8))
    return 0


def action_main(cfg, action, argv, out=print, err=None):
    """`cc-sessions children rename|close ...` (read-write)."""
    import argparse
    p = argparse.ArgumentParser(prog="cc-sessions children %s" % action)
    (add_rename_arguments if action == "rename" else add_close_arguments)(p)
    a = p.parse_args(argv)
    conn = ledger.connect(cfg.path("db"))
    try:
        return (cmd_rename if action == "rename" else cmd_close)(cfg, conn, a, out=out, err=err)
    finally:
        conn.close()


# ------------------------------------------------------------------ family adopt-fork

def adopt_fork(conn, copy, orig, now=None):
    """A fork copy (an account switch) takes over for its original. Original ended: the copy
    takes its parent link, and its children are re-pointed to the copy (their tags unchanged).
    Original live, or with no sessions row: the copy gets a copy of its parent link only.
    Idempotent. -> one line."""
    now = time.time() if now is None else now
    copy, orig = (copy or "").strip().lower(), (orig or "").strip().lower()
    if not (ledger.SID_RE.match(copy) and ledger.SID_RE.match(orig)):
        return "adopt-fork: two full session ids are needed; nothing done"
    if copy == orig:
        return "adopt-fork: the copy is the original; nothing done"
    ledger.ensure_family(conn)
    orow = ledger.get(conn, orig)
    ended = is_done(orow)  # no row: nothing says it ended, so it counts as live
    with ledger.tx(conn):
        olink, clink = ledger.get_link(conn, orig), ledger.get_link(conn, copy)
        if ended:
            moved, kids = ledger.move_family(conn, orig, copy)
            done = []
            if moved:
                done.append("its parent link (%s)" % tag(olink))
            if kids:
                done.append("%d child%s (tags kept)" % (kids, "" if kids == 1 else "ren"))
            if not done:
                return "adopt-fork: %s: nothing to adopt from ended %s" % (copy[:8], orig[:8])
            return "adopt-fork: %s took over from ended %s: %s" % (copy[:8], orig[:8], " and ".join(done))
        if not olink:
            return "adopt-fork: %s: live %s has no parent link; nothing done" % (copy[:8], orig[:8])
        if clink:
            return "adopt-fork: %s already has a parent link (%s); nothing done" % (copy[:8], tag(clink))
        conn.execute("INSERT INTO links(child_sid, parent_sid, relation, reason, created_at, parent_title, name, "
                     "parent_tag) VALUES (?,?,?,?,?,?,?,?)",
                     (copy, olink["parent_sid"], olink["relation"], olink.get("reason"), now,
                      olink.get("parent_title"), olink.get("name"), p8(olink)))
        return "adopt-fork: %s got a copy of live %s's parent link (%s); its children stay with %s" % (
            copy[:8], orig[:8], tag(olink), orig[:8])


FAMILY_USAGE = "usage: cc-sessions family adopt-fork <copy_session_id> <original_session_id>"


def family_main(argv, out=None, err=None):
    """`cc-sessions family ...`. adopt-fork never raises and always exits 0 (a hook runs it)."""
    out = out or print
    err = err or (lambda m: print(m, file=sys.stderr))
    if not argv or argv[0] in ("-h", "--help"):
        out(FAMILY_USAGE)
        return 0 if argv else 2
    if argv[0] != "adopt-fork":
        err("cc-sessions family: unknown command %r; %s" % (argv[0], FAMILY_USAGE))
        return 2
    try:
        if len(argv) != 3:
            out("adopt-fork: %s; nothing done" % FAMILY_USAGE)
            return 0
        cfg = config.load()
        conn = ledger.connect(cfg.path("db"))
        try:
            out(adopt_fork(conn, argv[1], argv[2]))
        finally:
            conn.close()
    except BaseException as exc:  # noqa: B902 - a hook runs it: never fail
        try:
            out("adopt-fork: nothing done (%s: %s)" % (type(exc).__name__, exc))
        except BaseException:  # noqa: B902
            pass
    return 0


def cmd_parent(cfg, conn, a, out=print, err=None):
    err = err or (lambda m: print(m, file=sys.stderr))
    sid, why = resolve(conn, _target(a))
    if not sid:
        err("cc-sessions parent: %s" % why)
        return 2
    link = ledger.get_link(conn, sid)
    if not link:
        out("%s has no parent recorded" % sid[:8])
        return 1
    ptitle, prow = _title(conn, link["parent_sid"], link.get("parent_title"))
    out('parent:   %s "%s" (%s)' % (link["parent_sid"][:8], ptitle, (prow or {}).get("state") or "unknown"))
    out("relation: %s (tag %s)" % (link["relation"], tag(link)))
    out("why:      %s" % (link.get("reason") or "-"))
    out("since:    %s" % _when(link.get("created_at")))
    up = ledger.chain(conn, sid)
    out("chain:    %s > you" % " > ".join('%s "%s"' % (s[:8], _title(conn, s)[0]) for s in reversed(up)))
    return 0
