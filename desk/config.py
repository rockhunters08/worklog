"""Configuration: defaults overridden by worklog.toml at the repo root (or the
file named by WL_CONFIG). Every value that ties the tool to one person, team
or GitHub org lives here; the code reads it and never hard-codes them.

Two kinds of section:
  CFG            the catalog's sections ([paths], [accounts], [enrich], ...),
                 loaded once with derived paths; refresh() re-reads the editable
                 ones in place
  get(section)   the desk's sections ([desk], [health], [prs], [usage], [digest],
                 [issues], ...), re-read whenever the file's mtime changes, so
                 thresholds can be tuned without a restart
"""
import copy
import os
import sys
import threading

PKG = os.path.dirname(os.path.realpath(__file__))          # the desk package
HERE = os.path.dirname(PKG)                                 # the repo root: worklog.toml, caches, logs
PATH = os.environ.get("WL_CONFIG", os.path.join(HERE, "worklog.toml"))

DEFAULTS = {
    "paths": {
        # the default Claude Code config dir (its login is accounts.default)
        "claude_dir": "~/.claude",
        # where Claude Code keeps transcripts; one directory per project
        "projects": "~/.claude/projects",
        # sessions started under here are resumed without a `cd` prefix, and
        # the repo a session edited is the first path segment below it
        "code_root": "~/code",
        # the append-only event log; relative paths are taken from this directory
        "log": "worklog.jsonl",
        # the scanned-transcript cache, rebuilt on demand
        "cache": "sessions-cache.json",
    },
    "server": {"port": 8787},
    "launch": {
        # how "open in terminal" starts a session: "Terminal" (macOS Terminal.app),
        # "iTerm", or "command" to run `command` with {cmd} and {cwd} substituted
        "terminal": "Terminal",
        "command": "",
        # keep sessions inside tmux (when installed) so a closed window or tab
        # detaches instead of ending the conversation
        "tmux": True,
    },
    "accounts": {
        # the login in the default config dir (~/.claude); shown when a session
        # has no account recorded
        "default": "",
        # email -> CLAUDE_CONFIG_DIR for every other login, see `wl account add`
        "dirs": {},
    },
    "catalog": {
        # a session with activity inside this window shows as active
        "active_hours": 24,
    },
    "user": {
        # names and handles that should never appear in a session's people
        # list (yours, in every spelling the transcripts use)
        "names": [],
    },
    "github": {
        # PR links from this org are shown as `repo#123`; others as `owner/repo#123`
        "org": "",
    },
    "tickets": {
        # regexes for ticket ids worth pulling out of prompts
        "patterns": [r"\b[A-Z][A-Z0-9]{1,9}-\d{1,6}\b", r"\b[a-z][\w.-]{1,40}#\d{1,6}\b"],
    },
    "enrich": {
        # when true the server summarises new or grown sessions by itself
        "auto": False,
        "model": "haiku",
        "workers": 8,
        "max_budget_usd": 0.5,
        # the auto-tag vocabulary the summariser must pick from (1-4 per session)
        "tags": ["backend", "frontend", "mobile", "infra", "data", "security", "privacy",
                 "incident", "costs", "docs", "research", "tooling", "people", "support"],
    },
}


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=PATH):
    cfg = copy.deepcopy(DEFAULTS)
    if os.path.exists(path):
        try:
            import tomllib
        except ImportError:
            sys.exit("worklog: reading %s needs Python 3.11+ (tomllib)" % path)
        with open(path, "rb") as f:
            _merge(cfg, tomllib.load(f))
    p = cfg["paths"]
    p["claude_dir"] = os.path.expanduser(p["claude_dir"]).rstrip("/")
    p["projects"] = os.path.expanduser(p["projects"])
    p["code_root"] = os.path.expanduser(p["code_root"]).rstrip("/")
    p["log"] = os.environ.get("WL_LOG") or os.path.join(HERE, os.path.expanduser(p["log"]))
    p["cache"] = os.path.join(HERE, os.path.expanduser(p["cache"]))
    cfg["user"]["names"] = {n.strip().lower() for n in cfg["user"]["names"] if n.strip()}
    cfg["accounts"]["dirs"] = {k.lower(): os.path.expanduser(v) for k, v in cfg["accounts"]["dirs"].items()}
    cfg["accounts"]["default"] = cfg["accounts"]["default"].lower()
    return cfg


CFG = load()
_loaded_at = os.path.getmtime(PATH) if os.path.exists(PATH) else 0

# ---------------------------------------------------------------- the desk's sections

DESK_DEFAULTS = {
    "desk": {
        # how often the live state of open sessions is refreshed
        "poll_seconds": 5,
        # sessions with activity inside this many days are listed even when closed
        "recent_days": 3,
        # the claude binary for `claude agents --json`; "" = the one on PATH
        "cli": "",
        # the claude binary the Agent SDK drives; "" = the one bundled with the SDK
        "sdk_cli": "",
        # summarise "what is it waiting on" for open sessions with a headless claude call
        "summarise_waiting": True,
        "summary_model": "haiku",
        # where handoff notes from "Start fresh" are written; relative to the code dir
        "handoffs": "handoffs",
        # a session replied to from the desk is released (its claude process
        # ends) after this much quiet, so it can be resumed in a terminal or IDE
        "release_after_minutes": 15,
        # how a reply's tool calls are approved unless the session says otherwise:
        # "auto" is Claude Code's auto mode (commands run without a prompt;
        # questions and your deny rules still apply); "default" asks you for
        # each one; "acceptEdits" approves file edits only; "bypassPermissions"
        # never asks. Auto is the default: each session's panel can override it.
        "permission_mode": "auto",
        # the model and effort replies run with unless the session says otherwise;
        # "" = Claude Code's own setting (settings.json model / effortLevel, or
        # its built-in default). model: an alias (fable, opus, sonnet, haiku) or
        # a full id such as claude-opus-5-5; effort: low, medium, high, xhigh, max
        "model": "",
        "effort": "",
        # extra model ids to offer in a session's Model select, besides the
        # aliases and the ids in Claude Code's settings.json modelSettings
        "models": [],
    },
    "health": {
        # "Getting long" when any of these is crossed
        "suggest_context_pct": 60,
        "suggest_compactions": 3,
        "suggest_prompts": 150,
        "suggest_on_drift": True,
        # "Start fresh" when context is above this, or this many suggest reasons at once
        "flag_context_pct": 85,
        "start_fresh_reasons": 2,
        # context window in tokens when the model is not listed in [health.windows]
        "context_window": 1_000_000,
        "windows": {},
        # log every session's numbers once a day for this many days after first run
        "log_days": 7,
        "log": "health-log.jsonl",
    },
    "prs": {
        # open PRs from your sessions are re-read this often (unchanged ones cost nothing)
        "poll_seconds": 60,
        # PRs linked from a session within this many days are tracked
        "track_days": 45,
        # demo and tests: saved PR records instead of GitHub
        "fixture": "",
    },
    "usage": {
        # plan usage is fetched with a `get_usage` control request; this often
        "refresh_seconds": 300,
        "cli": "",
        "link": "https://claude.ai/settings/usage",
    },
    "issues": {
        # the Issues screen: open GitHub issues assigned to you, read with `gh`
        "enabled": False,
        # only issues in repos owned by these orgs or users; [] = every repo
        "owners": [],
        # an optional GitHub Project (v2) the screen reads Status and a due date
        # from, and can move an issue's Status on: its owner (org or user) and number
        "project_owner": "",
        "project": 0,
        "status_field": "Status",
        # the Status values this screen acts on (GitHub's defaults); blocked_status
        # "" = never suggest moving a blocked issue; parked = not offered as picks
        "active_status": "In Progress",
        "ready_status": "Todo",
        "blocked_status": "",
        "parked_statuses": ["Done"],
        # a date field on the project read as the due date; "" = none
        "due_field": "",
        # labels that put an issue at the front of the picks
        "urgent_labels": ["security", "incident", "outage"],
        # an issue in active_status with no update for this many days is flagged
        "stale_days": 14,
        # the first prompt of a session started on an issue: {ref} {url} {title}
        "start_prompt": "Look at GitHub issue {ref} ({url}): {title}. Read it and its comments "
                        "with gh, then say what you would do before changing anything.",
        "refresh_minutes": 60,
        # the suggested-next picks are one headless claude call over the candidates
        "picks_model": "sonnet",
        "picks_budget_usd": 0.5,
        "picks_candidates": 20,
        "comments_for": 8,
        # demo and tests: a saved snapshot instead of gh
        "fixture": "",
    },
    "disk": {
        # the Disk screen: a full measurement (du over code, ~/.claude, caches,
        # temp; docker system df) this often, and on Measure now
        "measure_minutes": 30,
        "docker_minutes": 30,
        # temp items older than this many days are offered for deletion
        "temp_days": 3,
        # the disk whose free space is shown; "" = the one holding your home
        "path": "",
        # demo and tests: a saved measurement instead of du and docker
        "fixture": "",
    },
    "setup": {
        # the Setup screen: `claude mcp list` (slow) and a git fetch of the skills
        # repo run this often, and on Refresh
        "check_minutes": 30,
        "check_timeout_seconds": 90,
        # `claude mcp list` only sees a project's own servers from that directory:
        # it also runs in up to this many project directories that have some
        "max_project_checks": 6,
        # more folders of <name>/SKILL.md to list besides ~/.claude/skills and the plugins'
        "skills_dirs": [],
        # demo and tests: a saved state instead of reading files and running claude
        "fixture": "",
    },
    "watchers": {
        # how often the process table is read for background commands and sleeps
        "ps_seconds": 10,
        # a Monitor past its expiry, or a scheduled wakeup past its time, with no
        # notice or prompt for this long is shown as stale
        "stale_after_minutes": 5,
        # a background agent older than this is taken as gone (its notice was lost)
        "agent_hours": 6,
    },
    "digest": {
        # no focused desk window for this long ends a visit; "Since you left" is
        # the end of the previous visit
        "away_minutes": 15,
        # heads-up thresholds
        "usage_pct": 80,
        "disk_free_pct": 10,
        "disk_free_gb": 20,
        # the disk whose free space is watched; "" = the one holding your home
        "disk_path": "",
        # visit times, so "Since you left" survives the app quitting
        "state": "desk-state.json",
    },
}

_lock = threading.Lock()
_cache = {"mtime": None, "cfg": None}


def desk_load():
    """DESK_DEFAULTS overlaid with whatever worklog.toml says, re-read on change.
    A file that fails to parse keeps the last good settings; with none yet, the
    defaults apply but replies ask before every tool call, so a typo can never
    loosen approvals (permission_mode "default" silently becoming "auto")."""
    try:
        m = os.path.getmtime(PATH)
    except OSError:
        m = 0
    with _lock:
        if _cache["cfg"] is not None and _cache["mtime"] == m:
            return _cache["cfg"]
        cfg = copy.deepcopy(DESK_DEFAULTS)
        if m:
            import tomllib
            try:
                with open(PATH, "rb") as f:
                    data = tomllib.load(f)
            except (OSError, ValueError) as ex:
                print("worklog: %s is not valid TOML (%s); keeping the last good settings" % (PATH, ex),
                      file=sys.stderr)
                if _cache["cfg"] is None:
                    cfg["desk"]["permission_mode"] = "default"
                    _cache["cfg"] = cfg
                _cache["mtime"] = m
                return _cache["cfg"]
            for section in DESK_DEFAULTS:
                if isinstance(data.get(section), dict):
                    cfg.setdefault(section, {})
                    _merge(cfg[section], data[section])
        _cache["cfg"], _cache["mtime"] = cfg, m
        return cfg


def get(section):
    return desk_load().get(section, {})


def path(rel):
    """A config path relative to the repo root, ~ expanded."""
    rel = os.path.expanduser(rel)
    return rel if os.path.isabs(rel) else os.path.join(HERE, rel)


def refresh():
    """Re-read worklog.toml if it changed since it was loaded, updating CFG
    in place so every importer sees the new accounts, launch and summariser
    settings without a restart (`wl account add` edits the file while the
    server runs). Paths derived at import time are not re-derived."""
    global _loaded_at
    try:
        m = os.path.getmtime(PATH)
    except OSError:
        return False
    if m == _loaded_at:
        return False
    fresh = load()
    for k in ("accounts", "launch", "enrich", "catalog", "user", "github"):
        CFG[k] = fresh[k]
    _loaded_at = m
    return True
