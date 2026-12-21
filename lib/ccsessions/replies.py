"""`cc-sessions replies`: one markdown page per session with each prompt the person typed
and Claude's final reply for that turn, read straight from the transcript (no waking).

A prompt is a non-sidechain, non-meta user record with text content (no tool_result), or
a queued_command attachment (a prompt typed while Claude was busy). Records carrying an
`origin` count only when its kind is "human" (peer messages and task notifications are
not prompts); once any record carries `origin`, records without one are harness noise.
Older transcripts have no `origin`: there, slash-command/local-command/bash/notification
envelopes are skipped, and a slash command only becomes a turn when Claude answered it.
A turn's reply is the text of the last assistant message with text before the next prompt.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import config, family, ledger, pending

HEADING_MAX = 90
CANDIDATES_SHOWN = 5
NOISE_PREFIXES = ("<command-", "<local-command-", "<bash-", "<system-reminder>",
                  "<task-notification>", "<user-prompt-submit-hook>", "<cross-session-message",
                  "[Request interrupted", "Another Claude session sent a message",
                  "This session is being continued", "Caveat: The messages below")
COMMAND_NAME = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)


def _content_text(content):
    """(text, has_tool_result): string content, or the text blocks joined."""
    if isinstance(content, str):
        return content.strip(), False
    if not isinstance(content, list):
        return "", False
    parts, tool = [], False
    for c in content:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "tool_result":
            tool = True
        elif c.get("type") == "text" and isinstance(c.get("text"), str) and c["text"].strip():
            parts.append(c["text"].strip())
    return "\n\n".join(parts), tool


def _command(text):
    """'/name args' for a slash-command envelope, else None."""
    m = COMMAND_NAME.search(text)
    if not m or not text.lstrip().startswith(("<command-name>", "<command-message>")):
        return None
    name = m.group(1).strip()
    if not name.startswith("/"):
        name = "/" + name
    a = COMMAND_ARGS.search(text)
    args = a.group(1).strip() if a else ""
    return (name + " " + args).strip()


def _prompt_of(d, seen_origin):
    """(prompt text, provisional) for a record that is a human prompt, else None.
    provisional = an origin-less slash command, kept only when Claude replied to it."""
    if d.get("isSidechain") or d.get("isMeta") or d.get("isCompactSummary"):
        return None
    if d.get("type") == "attachment":
        a = d.get("attachment")
        if not isinstance(a, dict) or a.get("type") != "queued_command" or a.get("isMeta"):
            return None
        if a.get("commandMode") not in (None, "prompt"):
            return None
        origin, content = a.get("origin"), a.get("prompt")
        has_origin = origin is not None
    elif d.get("type") == "user":
        origin, content = d.get("origin"), (d.get("message") or {}).get("content")
        has_origin = origin is not None
    else:
        return None
    text, tool = _content_text(content)
    if tool or not text:
        return None
    if has_origin:
        if not isinstance(origin, dict) or origin.get("kind") != "human":
            return None
        return (_command(text) or text), False
    if seen_origin:
        return None
    cmd = _command(text)
    if cmd:
        return cmd, True
    if text.startswith(NOISE_PREFIXES):
        return None
    return text, False


def _has_origin(d):
    if d.get("type") == "attachment":
        a = d.get("attachment")
        return isinstance(a, dict) and a.get("type") == "queued_command" and a.get("origin") is not None
    return d.get("type") == "user" and d.get("origin") is not None


def turns(path):
    """[{prompt, prompt_at, reply, reply_at}] in transcript order. Malformed lines are
    skipped. Raises OSError when unreadable."""
    out = []
    cur = None
    cur_mid = None
    seen_origin = False

    def close():
        if cur is None:
            return
        err = cur.pop("_err", None)
        if cur["reply"] is None and err:
            cur["reply"], cur["reply_at"] = err
        if not (cur.pop("_cmd") and cur["reply"] is None):
            out.append(cur)

    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.strip():
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            typ = d.get("type")
            if typ in ("user", "attachment"):
                p = _prompt_of(d, seen_origin)
                if _has_origin(d):
                    seen_origin = True
                if p is None:
                    continue
                close()
                cur = {"prompt": p[0], "prompt_at": pending.ts_of(d, None), "reply": None,
                       "reply_at": None, "_cmd": p[1]}
                cur_mid = None
                continue
            if typ != "assistant" or cur is None or d.get("isSidechain"):
                continue
            msg = d.get("message") or {}
            text, _ = _content_text(msg.get("content") if isinstance(msg.get("content"), list) else [])
            if not text:
                continue
            at = pending.ts_of(d, None)
            if d.get("isApiErrorMessage"):
                cur["_err"] = (text, at)
                continue
            mid = msg.get("id")
            if mid and mid == cur_mid and cur["reply"] is not None:
                cur["reply"] = cur["reply"] + "\n\n" + text
            else:
                cur["reply"] = text
            cur["reply_at"] = at
            cur_mid = mid
    close()
    return out


def _when(t, now=None):
    if t is None:
        return "?"
    lt = time.localtime(t)
    if lt[:3] == time.localtime(time.time() if now is None else now)[:3]:
        return time.strftime("%H:%M", lt)
    return time.strftime("%Y-%m-%d %H:%M", lt)


def _headline(prompt):
    line = next((l.strip() for l in prompt.splitlines() if l.strip()), "")
    return line if len(line) <= HEADING_MAX else line[:HEADING_MAX - 3].rstrip() + "..."


def demote(reply):
    """Push the reply's own headings two levels down (outside code fences), so the per-turn
    `## n.` headings stay the page's outline."""
    out, fence = [], None
    for line in reply.splitlines():
        s = line.lstrip()
        if s.startswith("```") or s.startswith("~~~"):
            mark = s[:3]
            fence = None if fence == mark else (fence or mark)
        elif fence is None and line.startswith("#"):
            hashes = len(line) - len(line.lstrip("#"))
            if hashes <= 6 and line[hashes:hashes + 1] in (" ", ""):
                line = "#" * min(6, hashes + 2) + line[hashes:]
        out.append(line)
    return "\n".join(out)


def render(turns, title, session_id, start=1, total=None, now=None):
    """Markdown page: title, a count line, then per turn a heading, the prompt as a
    blockquote and the reply verbatim. `start` numbers the first turn (for --last);
    `total` is the full turn count when only some are shown."""
    answered = sum(1 for t in turns if t.get("reply"))
    count = "%d prompt%s, %d with a reply" % (len(turns), "" if len(turns) == 1 else "s", answered)
    if total is not None and total != len(turns):
        count += " (last %d of %d)" % (len(turns), total)
    lines = ["# %s (%s)" % (title, (session_id or "")[:8]), "", count, ""]
    for i, t in enumerate(turns, start):
        lines.append("## %d. %s (%s)" % (i, _headline(t["prompt"]), _when(t.get("prompt_at"), now)))
        lines.append("")
        lines.extend(("> " + l) if l.strip() else ">" for l in t["prompt"].splitlines())
        lines.append("")
        lines.append(demote(t["reply"]) if t.get("reply") else "_(no reply yet)_")
        lines.append("")
    return "\n".join(lines)


def add_arguments(p):
    p.add_argument("target", nargs="?", default=None,
                   help="session id (8+ char prefix or full) or exact title (^id/+id tags optional); "
                        "default: this session")
    p.add_argument("--last", type=int, default=None, metavar="N", help="only the last N turns")
    p.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    p.add_argument("--open", action="store_true", help="open the written file with md-open")


def _resolve(conn, target):
    """(row or None, sid, error message or None)."""
    t = target.strip()
    rows = ledger.all_rows(conn)
    low = t.lower()
    found = []
    if len(t) >= 8:
        found = [r for r in rows if (r.get("session_id") or "").lower().startswith(low)]
    if not found:
        found = [r for r in rows if (r.get("title") or "").strip().lower() == low]
    if not found and family.strip_tags(t):
        want = family.strip_tags(t).lower()
        found = [r for r in rows if family.strip_tags(r.get("title")).lower() == want]
    by_sid = {}
    for r in found:
        by_sid.setdefault(r["session_id"], r)
    if len(by_sid) == 1:
        r = list(by_sid.values())[0]
        return r, r["session_id"], None
    if len(by_sid) > 1:
        shown = ["  %s \"%s\"" % (s[:8], r.get("title") or "") for s, r in
                 sorted(by_sid.items(), key=lambda kv: -(kv[1].get("started_at") or 0))[:CANDIDATES_SHOWN]]
        return None, None, "ambiguous: %r matches %d sessions:\n%s" % (t, len(by_sid), "\n".join(shown))
    if ledger.SID_RE.match(t):
        return None, low, None
    return None, None, "unknown session: %r" % t


def cmd(cfg, conn, a):
    target = a.target or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
    if not target:
        print("usage: cc-sessions replies <sid|title> (no CLAUDE_CODE_SESSION_ID in the environment)",
              file=sys.stderr)
        return 2
    row, sid, err = _resolve(conn, target)
    if err:
        print(err, file=sys.stderr)
        return 2
    row = row or {}
    path = ledger.resolve_transcript(cfg.path("claude_projects"), sid, row.get("transcript"))
    if not path:
        print("no transcript for %s" % sid[:8], file=sys.stderr)
        return 2
    try:
        all_turns = turns(path)
    except OSError as exc:
        print("cannot read %s: %s" % (path, exc), file=sys.stderr)
        return 2
    title = row.get("title")
    if not title:
        try:
            title = pending.transcript_title(path)
        except OSError:
            title = None
    title = title or os.path.basename((row.get("cwd") or "").rstrip("/")) or sid[:8]
    shown, start = all_turns, 1
    if a.last is not None and a.last >= 0:
        shown = all_turns[-a.last:] if a.last else []
        start = len(all_turns) - len(shown) + 1
    md = render(shown, title, sid, start=start, total=len(all_turns))
    if a.stdout:
        sys.stdout.write(md)
        return 0
    out_dir = os.path.join(config.db_dir(cfg), "replies")
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)
    out = os.path.join(out_dir, "%s.md" % sid[:8])
    tmp = out + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(md)
    os.replace(tmp, out)
    print(out)
    if a.open and shutil.which("md-open"):
        try:
            subprocess.call(["md-open", out])
        except OSError:
            pass
    return 0
