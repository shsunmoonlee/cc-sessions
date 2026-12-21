"""Parent and child sessions. `cc-tabs new` run from inside a Claude session records a link
(ledger table `links`): the child's session id, its parent's, the relation (independent or
dependent) and why. The link is the truth; the name tag is a rendering of it: a child's name
ends with ` ^<parent8>` (independent) or ` +<parent8>` (dependent).

`family-hook` (SessionStart, every source) gives a child its PARENT SESSION block and a parent
its CHILD SESSIONS block; `children` and `parent` list the same from a shell.
"""
import json
import os
import re
import sqlite3
import sys
import time

from . import ENDED, SUPERSEDED, config, ledger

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


def p8(link):
    return (link.get("parent_sid") or "")[:8].lower()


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
    b = base(title, link)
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
    return base(title, link)[:room].rstrip() + tg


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
    if last is None or not (src.startswith(last) or last.startswith(src)):
        streak = 0
    if streak >= HEAL_MAX or total >= HEAL_TOTAL_MAX:
        return None
    ledger.set_heal_streak(conn, sid, streak + 1, src, total=total + 1)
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
            % (p8(link), named, rel, tag(link), p8(link)))


def child_block(conn, sid, link, now=None):
    now = time.time() if now is None else now
    pid = p8(link)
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
        lines.append('- %s "%s" %s, %s' % (k["child_sid"][:8], tagged(shown_title(k), k),
                                           k["relation"], live_of(k["row"], now)))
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


def hook_main(stdin=None, out=None):
    """`cc-sessions family-hook`: SessionStart additionalContext from one read-only ledger
    read. Prints nothing for a session with no family; never fails. No sessionTitle here: a
    SessionStart title leaves the registry name stale, and the identical title at the next
    prompt cannot fix it (probe 5); the heal is UserPromptSubmit's alone."""
    try:
        raw = (stdin or sys.stdin.buffer).read(1024 * 1024)
        payload = json.loads(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
        sid = payload.get("session_id") if isinstance(payload, dict) else None
        if not isinstance(sid, str) or not ledger.SID_RE.match(sid):
            return 0
        cfg = config.load()
        conn = ledger.connect(cfg.path("db"), readonly=True)
        try:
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
    p.add_argument("target", nargs="?", default=None, help="parent id or title; default: this session")
    p.add_argument("--all", action="store_true", help="ended children, and ones that never started, too")
    p.add_argument("--json", action="store_true")


def add_parent_arguments(p):
    p.add_argument("target", nargs="?", default=None, help="session id or title; default: this session")


def children_data(conn, sid, include_done=False, now=None):
    now = time.time() if now is None else now
    out = []
    for k in ledger.children(conn, sid):
        row = k["row"] or {}
        if not include_done and (is_done(k["row"]) or not listed(k, now)):
            continue
        out.append({"session_id": k["child_sid"], "relation": k["relation"],
                    "state": row.get("state") or "not started",
                    "state_age_s": (now - row["state_since"]) if row.get("state_since") else None,
                    "title": shown_title(k), "tagged_title": tagged(shown_title(k), k),
                    "reason": k.get("reason"), "created_at": k.get("created_at")})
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
    out('children of %s "%s": %d%s' % (sid[:8], ptitle, len(rows), "" if a.all else " not ended"))
    for r in rows:
        live = r["state"] + (" " + _age(now, now - r["state_age_s"]) if r["state_age_s"] is not None else "")
        out("%-8s %-11s %-16s %s" % (r["session_id"][:8], r["relation"], live, r["tagged_title"]))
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
