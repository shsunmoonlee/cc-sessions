"""`cc-sessions restart <session>`: a fresh claude process for an idle session. The daemon
hibernates it under the relaxed close guards, then resumes it in its tab in the background (a
resumed process re-pairs with a reconnected Claude in Chrome, for one). A hibernated session is
only woken."""
import json
import os
import re
import sys
import time

from . import ledger

WAIT_S = 30.0
OK = ("restarted", "woke")
DAEMON_RESTART = "launchctl kickstart -k gui/$(id -u)/com.cc-sessions.daemon"


def add_arguments(p):
    p.add_argument("sid", help="the session's 8-char or full id")
    p.add_argument("--wait", type=float, default=WAIT_S, metavar="SECONDS",
                   help="how long to wait for the daemon (default %g)" % WAIT_S)
    p.add_argument("--json", action="store_true", help='print {"session_id", "result"}')


def resolve(conn, ref):
    """-> (session id or None, error, exit code)."""
    r = (ref or "").strip().lower()
    if not re.match(r"^[0-9a-f]{8}[0-9a-f-]*$", r):
        return None, "give the session's 8-char or full id, not %r" % (ref or ""), 2
    ids = [x[0] for x in conn.execute("SELECT session_id FROM sessions WHERE session_id LIKE ?", (r + "%",))]
    if len(ids) == 1:
        return ids[0], None, 0
    if ids:
        return None, "%r matches %d sessions: %s" % (ref, len(ids), ", ".join(i[:8] for i in ids[:5])), 2
    return None, "no session %s in the ledger" % r[:8], 1


def wait_result(conn, rid, wait_s, clock, sleep):
    """-> the daemon's result, or None when it did not answer within wait_s (the request is
    then cancelled, unless the daemon finished in the meantime: its result wins)."""
    end = clock() + wait_s
    while True:
        r = conn.execute("SELECT result FROM requests WHERE id=? AND done_at IS NOT NULL", (rid,)).fetchone()
        if r:
            return r[0] or ""
        if clock() >= end:
            return ledger.cancel_request(conn, rid)
        sleep(0.5)


def cmd(cfg, conn, a, out=print, err=None, clock=time.time, sleep=time.sleep):
    err = err or (lambda m: print(m, file=sys.stderr))
    sid, why, rc = resolve(conn, a.sid)

    def done(result, ok, line):
        if a.json:
            out(json.dumps({"session_id": sid or (a.sid or ""), "result": result}))
        elif ok:
            out(line)
        else:
            err("cc-sessions restart: %s" % line)
        return 0 if ok else 1

    if not sid:
        done(why, False, why)
        return rc
    s8 = sid[:8]
    caller = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip().lower()
    if caller and caller == sid.lower():
        return done("refused: own session", False, "not restarted: %s is this session; restart another one" % s8)
    from .cli import daemon_freshness
    if daemon_freshness(conn)[0] == "stale":
        return done("daemon not running", False,
                    "not restarted: the cc-sessions daemon is not running (`cc-sessions doctor`)")
    rid = ledger.add_request(conn, "restart", sid)
    res = wait_result(conn, rid, a.wait, clock, sleep)
    if res is None:
        return done("timeout: request #%d cancelled" % rid, False,
                    "not restarted: the daemon did not answer within %gs; request #%d cancelled; if the daemon "
                    "had already started, %s may still restart" % (a.wait, rid, s8))
    if res == "unknown request kind":
        return done(res, False, "not restarted: the running cc-sessions daemon is older than this command; "
                    "restart it: %s" % DAEMON_RESTART)
    if res == "restarted":
        return done(res, True, "restarted %s: a fresh claude is resuming in its tab" % s8)
    if res == "woke":
        return done(res, True, "woke %s: it was hibernated; resuming in its tab" % s8)
    if res.startswith("kept: "):
        return done(res, False, "not restarted: the daemon kept %s: %s" % (s8, res[len("kept: "):]))
    return done(res, False, "not restarted %s: %s" % (s8, res))


def main(cfg, a):
    conn = ledger.connect(cfg.path("db"))
    try:
        return cmd(cfg, conn, a)
    finally:
        conn.close()
