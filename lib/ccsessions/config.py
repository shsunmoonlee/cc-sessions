"""Configuration: ~/.config/cc-sessions/config.json, every key optional.

CC_SESSIONS_CONFIG overrides the config path, CC_SESSIONS_DB overrides the db path,
CC_SESSIONS_LOG overrides the log path (the test suite sets it so nothing it runs, a hook
subprocess included, can ever write to the real log).
A config file that exists but does not parse forces dry_run on (fail closed): a typo in
the file must never turn a dry-run daemon live.
"""
import json
import os

DEFAULT_CONFIG_PATH = "~/.config/cc-sessions/config.json"

DEFAULTS = {
    "db": "~/.claude/state/cc-sessions.db",
    "low_free_pct": 20,
    "high_free_pct": 35,
    # swap used/total at or above this counts as memory pressure (0 = off)
    "swap_high_pct": 75,
    # hibernate any session idle this many minutes, regardless of memory (0 = off)
    "idle_hibernate_min": 0,
    "idle_hibernate_per_tick": 3,
    "idle_min": 10,
    "cooldown_min": 45,
    # `children close`: a parent closing its idle child skips the recency guards, but not a
    # focus newer than this
    "close_focus_min": 10,
    "max_evictions_per_day": 3,
    # most evictions one memory-pressure pass makes before the tick ends (0 = no cap)
    "max_evictions_per_pass": 10,
    "term_grace_s": 15,
    "tick_s": 30,
    # Child processes that do not count as work (MCP servers and their launchers).
    # `caffeinate` is deliberately NOT here: Claude Code runs it while a turn is busy.
    # Hook runners (bash ~/.claude/hooks/*.sh, plugin `/bin/sh -c export PATH=` launchers)
    # are always helpers; a Bash-tool/Monitor shell (shell-snapshots) is always work.
    # Language servers Claude Code's LSP tool starts live as long as the session and are no
    # work either; matched by their binary names, which no ordinary command contains.
    "helper_patterns": ["mcp", "npm exec ", "/.bin/", "-mcp",
                        "sourcekit-lsp", "typescript-language-server", "pyright-langserver",
                        "gopls", "rust-analyzer", "clangd", "vscode-json-language-server"],
    # a non-durable recurring CronCreate job keeps the session this many hours after creation
    "cron_recurring_block_h": 24,
    "on_evict": None,
    "daemon_python": "~/.claude/venvs/iterm2/bin/python",
    "claude_projects": "~/.claude/projects",
    "claude_sessions": "~/.claude/sessions",
    "claude_settings": "~/.claude/settings.json",
    "claude_tmp": "/private/tmp/claude-{uid}",
    "log": "~/Library/Logs/cc-sessions.log",
    "sock_dir": "/tmp/cc-socks",
    "dry_run": False,
    "hibernate_keep_days": 60,
    "session_age_days": 30,
    "stale_busy_min": 30,
    "resume_timeout_s": 120,
    "settle_s": 10,
    "backoff_min": 10,
    "restore_limit": 40,
    "wake_all_limit": 10,
    "restore_max_age_days": 7,
    "bootmark": "~/.cache/cc-sessions.bootmark",
    # null = cc-sessions-tabs beside the ledger (~/.claude/state/cc-sessions-tabs by default)
    "tab_snapshots_dir": None,
    # after losing iTerm2, how long the daemon waits before deciding it went down alone: a
    # logout or restart stops launchd agents within this, so no marker gets written
    "iterm_alone_check_s": 30,
    # null = cc-sessions-groups.json beside the ledger
    "groups_file": None,
    # "recent": the daemon keeps every window's tabs in cc-tabs' sort order (pinned, needs
    # you, then the rest by when you or Claude last used them), re-sorting after activity;
    # "off" = never by itself
    "tab_sort": "off",
    # a turn event (prompt, turn end) counts as of the start of its bucket this many seconds
    # wide, so Claude finishing turns moves a tab at most once per bucket (0 = raw time). A
    # tab you used counts at the exact time, so it lands ahead of the bucket's turn ends
    "tab_sort_bucket_s": 600,
    # a Working group (busy, subagents, background tasks) between needs you and the rest.
    # Off: those tabs sort by recency with the rest, so a turn starting moves nothing
    "tab_sort_working": False,
    # a tab you leave counts as used when it had focus at least this long, or you sent a
    # prompt in it meanwhile (0 = every focus counts, negative = a visit never counts)
    "tab_sort_focus_dwell_s": 3,
    # a click that wakes a hibernated tab counts as using it, at once
    "tab_sort_wake_counts": True,
    # an activity-driven sort pass looks at a window at most this often
    "tab_sort_min_interval_s": 2,
    # a window is not sorted this long after you switch tabs or move a tab in it
    "tab_sort_quiet_s": 3,
    # a sort pass this often even with no activity seen (ages, background work ending)
    "tab_sort_recheck_s": 600,
    # the sort and request loops wake on a ledger write or a tab switch; with neither they
    # still look this often (a pass this finds is logged trigger=safety)
    "wake_safety_s": 30,
    # every pane's tty is re-read over the API this often; in between only new tabs are
    "tty_refresh_s": 600,
    # how often the daemon ends non-interactive rows whose process is gone
    "ghost_reconcile_s": 600,
    # ... once they have had no hook event for this long
    "ghost_min_age_s": 600,
    # how often the daemon reopens ended rows a resume claimed whose SessionStart never landed
    "reopen_reconcile_s": 60,
    # ... once the resume claim is this old (a slow SessionStart hook can still land)
    "reopen_min_age_s": 30,
    # ... and only while that claim is at most this old
    "reopen_max_age_s": 86400,
    # What gets typed into a tab to resume a session. null = the cc-resume installed
    # next to this package (bin/cc-resume).
    "resume_command": None,
    # Worktree parking (cc-resume). {repo_key} = the repo path with the leading / dropped
    # and every / replaced by -.
    "worktree_marker": "/.claude/worktrees/",
    "park_archive_dir": "~/.claude/repos/{repo_key}/archive",
    "park_branch_prefix": "worktree/",
    "park_commit_subject": "wip(auto-park)",
    # One-time import sources (import-legacy).
    "legacy_manifests": "~/.claude/state/hibernate",
    "launchd_plist": "~/Library/LaunchAgents/com.cc-sessions.daemon.plist",
}

PATH_KEYS = ("db", "daemon_python", "claude_projects", "claude_sessions", "claude_settings",
             "claude_tmp", "log", "sock_dir", "bootmark", "legacy_manifests", "launchd_plist",
             "on_evict", "tab_snapshots_dir", "groups_file")


def expand(p):
    if p is None:
        return None
    return os.path.expanduser(str(p).replace("{uid}", str(os.getuid())))


class Config(dict):
    error = None
    source = None

    def path(self, key):
        return expand(self.get(key))


def config_path():
    return expand(os.environ.get("CC_SESSIONS_CONFIG") or DEFAULT_CONFIG_PATH)


def load(path=None):
    cfg = Config(DEFAULTS)
    path = path or config_path()
    cfg.source = path
    try:
        with open(path) as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("config root is not an object")
        cfg.update(data)
    except FileNotFoundError:
        pass
    except Exception as exc:  # unreadable or bad JSON: defaults, but never live
        cfg.error = "%s: %s" % (path, exc)
        cfg["dry_run"] = True
    if os.environ.get("CC_SESSIONS_DB"):
        cfg["db"] = os.environ["CC_SESSIONS_DB"]
    if os.environ.get("CC_SESSIONS_LOG"):
        cfg["log"] = os.environ["CC_SESSIONS_LOG"]
    return cfg


def log_path():
    """The log path when no config could be loaded (CC_SESSIONS_LOG, else the default)."""
    return expand(os.environ.get("CC_SESSIONS_LOG") or DEFAULTS["log"])


def db_dir(cfg):
    return os.path.dirname(cfg.path("db")) or "."
