"""Process, tty and memory facts (macOS `ps`, `memory_pressure`, `sysctl`, `lsof`).

Process identity is (pid, start time): a pid alone is reused by the OS, so every check
that asks "is this row's process still running" compares the stored `pid_start` too.
"""
import calendar
import fcntl
import os
import re
import select
import stat
import struct
import subprocess
import termios
import time

# LC_ALL=C fixes the lstart format; TZ=UTC0 makes it timezone-independent, so the parsed
# epoch is the same whatever zone the caller (hook, daemon, launchd) runs in.
PS_ENV = dict(os.environ, LC_ALL="C", LANG="C", TZ="UTC0")
CLAUDE_COMM = "claude"
# the native installer's binary is named after its version (~/.local/share/claude/versions/
# 2.1.348): a session started by that path, not through the `claude` link, has this comm
VERSION_COMM = re.compile(r"^\d+\.\d+\.\d+$")
SHELL_JOBS = ("zsh", "-zsh", "bash", "-bash", "fish", "-fish", "sh", "-sh", "login")

ALIVE, GONE, UNKNOWN = "alive", "gone", "unknown"


class ProcsError(Exception):
    """ps could not be run or timed out: the answer is unknown, not 'absent'."""


def _run_rc(args, timeout=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=PS_ENV)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProcsError(str(exc))
    return r.returncode, r.stdout


def _run(args, timeout=10):
    try:
        rc, out = _run_rc(args, timeout)
    except ProcsError:
        return None
    return out if rc == 0 else None


def norm_tty(tty):
    """'/dev/ttys004' | 'ttys004' | 's004' -> 'ttys004'; '??' / '' / None -> None."""
    if not tty:
        return None
    t = str(tty).strip()
    if t.startswith("/dev/"):
        t = t[5:]
    if not t or t.startswith("?") or t == "-":
        return None
    if re.match(r"^s\d+$", t):
        t = "tty" + t
    return t


# CAN then ST: ends whatever CSI/OSC/DCS a killed process left half-written, so the bytes
# after it are read as the reset they are
TTY_ABORT = "\x18\x1b\\"
_TTY_NAME = re.compile(r"^ttys\d+$")


def tty_open(tty):
    """A write-only, non-blocking fd on /dev/ttysNNN that this user owns, or None. Never
    raises, and opens nothing for a name that is not a plain ttysNNN."""
    t = norm_tty(tty)
    if not t or not _TTY_NAME.match(t):
        return None
    try:
        fd = os.open("/dev/" + t, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        if stat.S_ISCHR(st.st_mode) and st.st_uid == os.getuid():
            return fd
    except OSError:
        pass
    _close(fd)
    return None


def _close(fd):
    try:
        os.close(fd)
    except OSError:
        pass


def tty_write_fd(fd, data, timeout_s):
    """Write data to fd, waiting up to timeout_s while the pty queue is full. -> bytes
    written (a partial count at the deadline or on an error). Never raises."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    view, done = memoryview(data), 0
    deadline = time.monotonic() + float(timeout_s)
    while done < len(data) and time.monotonic() < deadline:
        try:
            n = os.write(fd, view[done:])
        except BlockingIOError:
            n = 0
        except (OSError, ValueError):
            break
        if n > 0:
            done += n
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            select.select([], [fd], [], remaining)
        except (OSError, ValueError):
            break
    return done


def tty_outq_fd(fd):
    """Bytes queued on the tty that the terminal has not read yet (TIOCOUTQ), or None."""
    try:
        buf = fcntl.ioctl(fd, termios.TIOCOUTQ, struct.pack("i", 0))
        return struct.unpack("i", buf)[0]
    except (OSError, ValueError, AttributeError, struct.error):
        return None


def tty_outq(tty):
    fd = tty_open(tty)
    if fd is None:
        return None
    try:
        return tty_outq_fd(fd)
    finally:
        _close(fd)


def tty_write_close(fd, data, timeout_s):
    """tty_write_fd, then close fd whatever happened: the caller hands the fd over."""
    try:
        return tty_write_fd(fd, data, timeout_s)
    finally:
        _close(fd)


def write_tty(tty, data, timeout_s):
    """Open, write, close: -> bytes written (0 when the tty cannot be opened)."""
    fd = tty_open(tty)
    if fd is None:
        return 0
    return tty_write_close(fd, data, timeout_s)


def proc_stat(pid):
    """`ps -o stat=` of pid (R, S, T, U...), or None. Never raises."""
    out = _run(["ps", "-o", "stat=", "-p", str(pid)], timeout=2)
    return (out or "").strip() or None


def parse_foreground(out):
    """`ps -t TTY -o pid=,pgid=,tpgid=,comm=` -> the name of what holds the terminal: the
    foreground group's non-shell member if it has one (conservative), else its shell; None
    when nothing is in the foreground. Names are basenames ('-zsh', 'claude', 'node')."""
    fg = []
    for line in (out or "").splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, pgid, tpgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        if tpgid > 0 and pgid == tpgid:
            fg.append((pid, os.path.basename(parts[3].strip())))
    if not fg:
        return None
    others = [name for _, name in fg if name not in SHELL_JOBS]
    return others[0] if others else fg[0][1]


def foreground_job(tty):
    """What holds TTY's foreground, from ps (the kernel's view; iTerm2's jobName lags it
    after a process exits). None when ps fails or the tty has no foreground group."""
    t = norm_tty(tty)
    if not t:
        return None
    try:
        rc, out = _run_rc(["ps", "-t", t, "-o", "pid=,pgid=,tpgid=,comm="])
    except ProcsError:
        return None
    return parse_foreground(out) if rc == 0 else None


def parse_ps_tree(out):
    """Parse `ps -axo pid=,ppid=,comm=` into {pid: (ppid, comm)}."""
    tree = {}
    for line in (out or "").splitlines():
        p = line.split(None, 2)
        if len(p) < 3:
            continue
        try:
            tree[int(p[0])] = (int(p[1]), p[2].strip())
        except ValueError:
            continue
    return tree


def ps_tree():
    """One `ps -axo pid=,ppid=,comm=` call (~30 ms; asking for lstart for every process
    costs ~140 ms, so start times are read per pid instead)."""
    return parse_ps_tree(_run(["ps", "-axo", "pid=,ppid=,comm="]))


def is_claude_comm(comm):
    """'claude' (any directory), or a bare version or one in a `versions` directory: the
    native binary run by its own path. Missing it made a nested `<version> -p` run's hooks
    walk past it to the parent session's claude and supersede that session's row."""
    path = (comm or "").strip()
    base = os.path.basename(path)
    if base == CLAUDE_COMM:
        return True
    parent = os.path.dirname(path)
    return bool(VERSION_COMM.match(base)) and (not parent or os.path.basename(parent) == "versions")


def find_claude(start_pid, tree, max_steps=6):
    """Walk ppid from start_pid to the first claude process (is_claude_comm). Returns the
    pid or None."""
    pid, steps = start_pid, 0
    while pid and pid in tree and steps <= max_steps:
        ppid, comm = tree[pid]
        if is_claude_comm(comm):
            return pid
        pid, steps = ppid, steps + 1
    return None


def lstart_epoch(tokens):
    """Five `ps -o lstart=` tokens printed under TZ=UTC0 -> epoch seconds (int)."""
    try:
        return int(calendar.timegm(time.strptime(" ".join(tokens), "%a %b %d %H:%M:%S %Y")))
    except (ValueError, TypeError):
        return None


def parse_proc_info(out):
    """`ps -o lstart=,tty=,command= -p PID` (TZ=UTC0) -> {pid_start, tty, command} or None.
    pid_start is epoch seconds."""
    toks = (out or "").strip().split(None, 6)
    if len(toks) < 6:
        return None
    start = lstart_epoch(toks[:5])
    if start is None:
        return None
    return {"pid_start": start, "tty": norm_tty(toks[5]),
            "command": toks[6] if len(toks) > 6 else ""}


def proc_info(pid):
    return parse_proc_info(_run(["ps", "-o", "lstart=,tty=,command=", "-p", str(pid)]))


def parse_lstart_comm(out):
    toks = (out or "").strip().split(None, 5)
    if len(toks) < 6:
        return None
    start = lstart_epoch(toks[:5])
    return None if start is None else (start, toks[5])


def lstart_comm(pid):
    """(start epoch, comm) for a running pid; None when ps reports no such process.
    Raises ProcsError when ps itself failed."""
    rc, out = _run_rc(["ps", "-o", "lstart=,comm=", "-p", str(pid)])
    if rc != 0 and not out.strip():
        return None
    ent = parse_lstart_comm(out)
    if ent is None:
        raise ProcsError("unparseable ps output for pid %s" % pid)
    return ent


NON_INTERACTIVE_FLAGS = ("-p", "--print", "--sdk-url")


def _interactive_args(toks, exact=False):
    for i, tok in enumerate(toks):
        if exact and tok == "--":
            break
        name, _, val = tok.partition("=")
        if name in NON_INTERACTIVE_FLAGS:
            return False
        if name in ("--input-format", "--output-format"):
            v = val or (toks[i + 1] if i + 1 < len(toks) else "")
            if v == "stream-json":
                return False
    return True


def is_interactive_command(cmd):
    """False for headless runs: -p/--print, --sdk-url, or stream-json input/output. `cmd` is
    ps text, where a prompt argument's words look like flags: the fallback when
    is_interactive_argv cannot be used."""
    if not cmd:
        return True
    return _interactive_args(cmd.split()[1:])


def is_interactive_argv(argv):
    """is_interactive_command over an exact argv: a prompt is one argument, so a ' -p ' in its
    text is never read as --print."""
    return _interactive_args(list(argv or [])[1:], exact=True)


def interactive_of(pid, command):
    """Whether the process pid, whose ps command text is `command`, is interactive: the ps
    text first; when that says headless (a prompt's words look like flags, so it errs only
    that way) the exact argv decides, if it can be read."""
    interactive = is_interactive_command(command)
    if not interactive:
        argv = proc_argv(pid)
        if argv:
            interactive = is_interactive_argv(argv)
    return interactive


def parse_procargs2(buf):
    """sysctl KERN_PROCARGS2 bytes -> argv list, None when malformed. Layout: native int argc,
    the exec path, NUL padding, then argc NUL-terminated arguments (the environment follows)."""
    n = struct.calcsize("i")
    if len(buf) < n:
        return None
    argc = struct.unpack("i", buf[:n])[0]
    i = buf.find(b"\0", n)
    if argc < 1 or i < 0:
        return None
    while i < len(buf) and buf[i] == 0:
        i += 1
    argv = []
    while len(argv) < argc:
        j = buf.find(b"\0", i)
        if j < 0:
            return None
        argv.append(buf[i:j].decode("utf-8", "replace"))
        i = j + 1
    return argv


def proc_argv(pid):
    """The exact argv of a running pid from the kernel (macOS KERN_PROCARGS2), one element per
    argument. None when it cannot be read: another user's process, a gone pid, not macOS."""
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        sysctl = libc.sysctl
        sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                           ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
        sysctl.restype = ctypes.c_int
        argmax = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(argmax))
        mib = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
        if sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(size), None, 0) != 0 or argmax.value <= 0:
            return None
        buf = ctypes.create_string_buffer(argmax.value)
        size = ctypes.c_size_t(argmax.value)
        mib = (ctypes.c_int * 3)(1, 49, int(pid))  # CTL_KERN, KERN_PROCARGS2
        if sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
            return None
        return parse_procargs2(buf.raw[:size.value])
    except Exception:
        return None


def pid_exists(pid):
    """True / False / None (unknown). EPERM means it exists (another user's process)."""
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, OverflowError):
        return None
    return True


def pid_alive(pid):
    return bool(pid_exists(pid))


def identity_probe(pid, pid_start, lookup=None, exists=None, want_claude=True):
    """ALIVE | GONE | UNKNOWN for the exact process (pid, start epoch).
    GONE only when the pid is absent (ESRCH) or now belongs to another process; a ps
    failure or a race is UNKNOWN. A row without a start time cannot be identified: UNKNOWN."""
    if not pid:
        return GONE
    if pid_start is None:
        return UNKNOWN
    pid = int(pid)
    exists = exists or pid_exists
    e = exists(pid)
    if e is False:
        return GONE
    if e is None:
        return UNKNOWN
    try:
        ent = (lookup or lstart_comm)(pid)
    except ProcsError:
        return UNKNOWN
    if ent is None:
        e2 = exists(pid)
        return GONE if e2 is False else UNKNOWN
    start, comm = ent
    if want_claude and not is_claude_comm(comm):
        return GONE
    try:
        same = int(start) == int(pid_start)
    except (TypeError, ValueError):
        return UNKNOWN
    return ALIVE if same else GONE


def identity_alive(pid, pid_start, lookup=None, exists=None):
    """True only when pid runs, is claude, and started at pid_start. A missing start time
    is never alive-for-row (R1)."""
    if not pid or pid_start is None:
        return False
    if lookup is not None and exists is None:
        exists = lambda p: True  # noqa: E731 - test lookups stand in for the process table
    return identity_probe(pid, pid_start, lookup=lookup, exists=exists) == ALIVE


def child_identities(pid):
    """[(child pid, start epoch, comm basename)] for the direct children of pid, read
    before a kill."""
    out = _run(["ps", "-axo", "pid=,ppid="])
    kids = []
    for line in (out or "").splitlines():
        p = line.split()
        if len(p) == 2 and p[1] == str(pid):
            try:
                ent = lstart_comm(int(p[0]))
            except (ProcsError, ValueError):
                continue
            if ent:
                kids.append((int(p[0]), ent[0], os.path.basename(ent[1].strip())))
    return kids


def ps_commands():
    """{pid: (ppid, rss_kb, command)} for every process (one ps call)."""
    out = _run(["ps", "-axo", "pid=,ppid=,rss=,command="])
    table = {}
    for line in (out or "").splitlines():
        p = line.split(None, 3)
        if len(p) < 3:
            continue
        try:
            table[int(p[0])] = (int(p[1]), int(p[2]), p[3] if len(p) > 3 else "")
        except ValueError:
            continue
    return table


SHELL_SNAPSHOT = "/.claude/shell-snapshots/snapshot-"
HOOKS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "hooks") + os.sep


def is_hook_runner(cmd):
    """A Claude Code hook runner: `bash|sh|zsh ~/.claude/hooks/<script>`, or a plugin hook
    launched as `/bin/sh -c export PATH=... ${CLAUDE_PLUGIN_ROOT}...`."""
    toks = (cmd or "").split()
    if len(toks) >= 2 and os.path.basename(toks[0]) in ("bash", "sh", "zsh") \
            and toks[1].startswith(HOOKS_DIR):
        return True
    return cmd.startswith("/bin/sh -c export PATH=") and "CLAUDE_PLUGIN_ROOT" in cmd


CC_SUBPROCESS_WRAPPER = '/bin/sh -c exec 3<&0; "$@" &'


def is_git_fsmonitor(cmd):
    """Git's file-watch cache that Claude Code (2.1.345+) keeps per repo: `git ...
    fsmonitor--daemon run`, or Claude Code's `/bin/sh -c exec 3<&0; "$@" & ...` wrapper around
    it (its command line ends the same way). Restarted on demand, so never work. Code, not a
    helper_patterns default, so a user config with its own list cannot drop it."""
    c = (cmd or "").rstrip()
    if not c.endswith(" fsmonitor--daemon run"):
        return False
    return os.path.basename((c.split() or [""])[0]) == "git" or c.startswith(CC_SUBPROCESS_WRAPPER)


TURN_CAFFEINATE = re.compile(r"^caffeinate -i -t \d+$")


def is_turn_caffeinate(cmd):
    """The `caffeinate -i -t <seconds>` Claude Code starts on each turn; it lingers up to five
    minutes after the turn ends. Only this exact form: other flags are someone's job."""
    return bool(TURN_CAFFEINATE.match((cmd or "").strip()))


def working_children(pid, table, helper_patterns, idle_turn=False):
    """Descendants of pid that count as work. A Bash-tool/Monitor shell (its command
    sources a shell snapshot) is always work, whatever helper_patterns say. A helper (MCP
    server, launcher, hook runner, git fsmonitor daemon) and its whole subtree are ignored;
    anything else (caffeinate, a dev server) is work. idle_turn=True (Claude Code says its
    turn is over) also ignores a DIRECT child that is Claude Code's own timed caffeinate
    (is_turn_caffeinate); its own children, if any, still count."""
    kids = {}
    for cpid, ent in table.items():
        kids.setdefault(ent[0], []).append(cpid)
    out, stack, seen = [], list(kids.get(pid, [])), set()
    while stack:
        c = stack.pop()
        if c in seen:
            continue
        seen.add(c)
        cmd = table[c][-1]
        if idle_turn and table[c][0] == pid and is_turn_caffeinate(cmd):
            stack.extend(kids.get(c, []))
            continue
        if SHELL_SNAPSHOT in cmd:
            out.append("shell task")
            stack.extend(kids.get(c, []))
            continue
        if is_hook_runner(cmd) or is_git_fsmonitor(cmd) or any(h in cmd for h in helper_patterns):
            continue
        first = (cmd.split() or ["?"])[0]
        if "shell-snapshots" in cmd or os.path.basename(first).lstrip("-") in ("zsh", "bash", "sh", "fish"):
            out.append("shell task")
        else:
            out.append(os.path.basename(first))
        stack.extend(kids.get(c, []))
    return out


def tree_rss_mb(pid, table):
    """RSS of pid plus all descendants, MB."""
    kids = {}
    for cpid, ent in table.items():
        kids.setdefault(ent[0], []).append(cpid)
    total, stack, seen = 0, [pid], set()
    while stack:
        c = stack.pop()
        if c in seen or c not in table:
            continue
        seen.add(c)
        total += table[c][1]
        stack.extend(kids.get(c, []))
    return total / 1024.0


def app_name(cmd):
    m = re.search(r"/([^/]+)\.app/", cmd or "")
    if m:
        return m.group(1)
    first = (cmd or "?").split() or ["?"]
    return os.path.basename(first[0]) or "?"


def top_apps(table, n=5):
    by = {}
    for _, (ppid, rss, cmd) in table.items():
        k = app_name(cmd)
        by[k] = by.get(k, 0) + rss
    return sorted(((k, v / 1024.0) for k, v in by.items()), key=lambda x: -x[1])[:n]


def parse_memory_pressure(out):
    m = re.search(r"free percentage:\s*(\d+)%", out or "")
    return int(m.group(1)) if m else None


def free_pct():
    """System-wide memory free percentage, or None when it cannot be read."""
    return parse_memory_pressure(_run(["memory_pressure"], timeout=15))


def swap_used_mb():
    out = _run(["sysctl", "-n", "vm.swapusage"])
    m = re.search(r"used\s*=\s*([\d.]+)M", out or "")
    return float(m.group(1)) if m else None


def parse_swapusage(out):
    """(total_mb, used_mb) from `sysctl vm.swapusage`, or None when it does not parse or
    there is no swap."""
    t = re.search(r"total\s*=\s*([\d.]+)M", out or "")
    u = re.search(r"used\s*=\s*([\d.]+)M", out or "")
    if not t or not u:
        return None
    try:
        total, used = float(t.group(1)), float(u.group(1))
    except ValueError:
        return None
    if total <= 0:
        return None
    return total, used


def swap_pct():
    """Swap used as a percentage of swap total, or None when it cannot be read."""
    tu = parse_swapusage(_run(["sysctl", "-n", "vm.swapusage"]))
    return None if tu is None else round(tu[1] * 100.0 / tu[0], 1)


def parse_boottime(out):
    m = re.search(r"sec\s*=\s*(\d+)", out or "")
    return int(m.group(1)) if m else None


def boot_time():
    return parse_boottime(_run(["sysctl", "-n", "kern.boottime"]))


def cwd_map():
    """{pid: cwd} for this user's processes (one lsof call); {} when unavailable."""
    out = _run(["lsof", "-n", "-a", "-d", "cwd", "-u", str(os.getuid()), "-Fpn"], timeout=25)
    m, pid = {}, None
    for line in (out or "").splitlines():
        if line[:1] == "p":
            try:
                pid = int(line[1:])
            except ValueError:
                pid = None
        elif line[:1] == "n" and pid:
            m[pid] = line[1:]
    return m
