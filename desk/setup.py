"""The Setup screen: the MCP servers, skills and plugins Claude Code has on
this machine, with their health, in one place. Read-only: nothing here
installs, removes or authenticates anything.

    MCP servers   from the user config (~/.claude.json mcpServers, and its
                  per-project mcpServers), every session directory's
                  .mcp.json, and whatever `claude mcp list` reports besides
                  (claude.ai connectors, plugin servers). A server name is
                  only unique within its scope (the user config, or one
                  project directory), so rows are keyed by (name, scope).
                  The health column is `claude mcp list`'s: connected, needs
                  authentication, failed, pending approval. The command
                  resolves project servers for its working directory, so it
                  runs from the home directory and from each project
                  directory that has servers of its own (up to [setup]
                  max_project_checks). It takes seconds per run, so it runs
                  in the desk's background loop (due()) every [setup]
                  check_minutes and on Refresh; state() only reads the cache.
    Skills        every <dir>/<name>/SKILL.md under ~/.claude/skills (a symlink
                  into a git repo is shown as that repo, with its branch and
                  how far behind origin it is), [setup] skills_dirs, and each
                  installed plugin's skills/.
    Plugins       every installation in installed_plugins.json (a plugin can be
                  installed in more than one scope), known_marketplaces.json,
                  blocklist.json, and enabledPlugins in settings.json.

In fixture mode ([setup] fixture, demo and tests) a saved state stands in
and nothing is read or run.
"""
import json
import os
import re
import subprocess
import threading
import time

from . import config

_lock = threading.Lock()
_state = {"data": None, "measured": 0.0, "running": False, "error": "", "step": "", "partial": False}

STATUS_SYMBOLS = {"✔": "connected", "✓": "connected", "!": "auth", "✘": "failed", "✗": "failed", "×": "failed",
                  "⏸": "pending", "⏳": "pending"}
STATUS_LABELS = {"connected": "Connected", "auth": "Needs authentication", "failed": "Failed",
                 "pending": "Pending approval", "unchecked": "Not checked"}
STATUS_ORDER = {"failed": 0, "pending": 1, "auth": 2, "unchecked": 3, "connected": 4}


def cfg():
    return config.get("setup")


def _fixture():
    f = cfg().get("fixture")
    return config.path(f) if f else ""


def _claude_dir():
    return config.CFG["paths"]["claude_dir"]


def _is_stock_dir():
    return os.path.realpath(_claude_dir()) == os.path.realpath(os.path.expanduser("~/.claude"))


def _home_config_path():
    """~/.claude.json, or <CLAUDE_CONFIG_DIR>/.claude.json for another login's dir."""
    return os.path.expanduser("~/.claude.json") if _is_stock_dir() else os.path.join(_claude_dir(), ".claude.json")


def _json(path):
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _short(p):
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p and p.startswith(home) else p


def _spec(entry):
    """One line for how a server is reached: its URL, or command and args."""
    if not isinstance(entry, dict):
        return ""
    if entry.get("url"):
        return str(entry["url"])
    cmd = str(entry.get("command") or "")
    args = entry.get("args") or []
    return " ".join([cmd] + [str(a) for a in args if isinstance(a, (str, int))]).strip()


# ---------------------------------------------------------------- MCP servers

def parse_mcp_list(text):
    """`claude mcp list` output -> [{"name", "spec", "status", "detail"}].
    A line looks like `name: spec - ✔ Connected`; the symbol says the
    status, the text after it is kept as the detail."""
    out = []
    for line in (text or "").splitlines():
        line = line.rstrip()
        if ": " not in line or " - " not in line or line.startswith("Checking"):
            continue
        name, rest = line.split(": ", 1)
        spec, _, status = rest.rpartition(" - ")
        status = status.strip()
        sym = status[:1]
        kind = STATUS_SYMBOLS.get(sym, "unchecked")
        detail = status[1:].strip() if sym in STATUS_SYMBOLS else status
        out.append({"name": name.strip(), "spec": spec.strip(), "status": kind, "detail": detail})
    return out


def _row(name, scope, entry=None):
    return {"name": name, "scope": scope, "spec": _spec(entry), "sources": [], "where": [scope] if scope else [],
            "status": "unchecked", "detail": ""}


def _configured(cat):
    """MCP servers from the config files: {(name, scope): row}. scope is ""
    for the user config and the project directory for project-level ones."""
    home = _json(_home_config_path())
    servers = {}

    def add(name, entry, source, scope=""):
        s = servers.setdefault((name, scope), _row(name, scope, entry))
        if source not in s["sources"]:
            s["sources"].append(source)
        if not s["spec"]:
            s["spec"] = _spec(entry)
        return s

    for name, entry in (home.get("mcpServers") or {}).items():
        add(str(name), entry, "user config")
    projects = home.get("projects") if isinstance(home.get("projects"), dict) else {}
    for path, p in projects.items():
        if isinstance(p, dict):
            for name, entry in (p.get("mcpServers") or {}).items():
                add(str(name), entry, "project config", path)
    cwds = sorted({e.get("cwd") for e in (cat or {}).values() if e.get("cwd")})
    for cwd in cwds:
        mcp = _json(os.path.join(cwd, ".mcp.json"))
        p = projects.get(cwd) if isinstance(projects.get(cwd), dict) else {}
        enabled, disabled = set(p.get("enabledMcpjsonServers") or []), set(p.get("disabledMcpjsonServers") or [])
        for name, entry in (mcp.get("mcpServers") or {}).items():
            s = add(str(name), entry, ".mcp.json", cwd)
            if name in disabled:
                s["detail"] = s["detail"] or "disabled for %s" % _short(cwd)
            elif name not in enabled and s["status"] == "unchecked":
                s["status"], s["detail"] = "pending", "not approved for %s yet" % _short(cwd)
    return servers


def _claude_argv():
    cli = config.get("desk").get("cli") or "claude"
    return [cli, "mcp", "list"]


def _mcp_health(timeout, cwd=None):
    """`claude mcp list` run from `cwd` (the home directory when None): the
    user and claude.ai servers, plus the project servers of that directory."""
    try:
        env = dict(os.environ)
        if _is_stock_dir():
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = _claude_dir()
        r = subprocess.run(_claude_argv(), capture_output=True, text=True, timeout=timeout, env=env,
                           cwd=cwd or os.path.expanduser("~"))
    except (OSError, subprocess.SubprocessError) as ex:
        return [], "claude mcp list%s: %s" % (" in " + _short(cwd) if cwd else "", str(ex)[:160] or type(ex).__name__)
    rows = parse_mcp_list(r.stdout)
    if not rows and r.returncode != 0:
        return [], "claude mcp list%s exited %d: %s" % (" in " + _short(cwd) if cwd else "", r.returncode,
                                                        (r.stderr or r.stdout).strip()[:200])
    return rows, ""


def _merge_mcp(servers, checks):
    """checks: [(directory or None, rows from `claude mcp list` there)]. A
    row from a project directory's run goes to that directory's server of
    that name; otherwise to the user-scope server, which the home run (None)
    also covers; a name nowhere in the config (claude.ai connectors, plugin
    servers) becomes a user-scope row."""
    for where, rows in checks:
        for h in rows:
            s = servers.get((h["name"], where)) if where else None
            if s is None:
                s = servers.get((h["name"], ""))
                if s is not None and where and s["status"] != "unchecked":
                    continue                      # the home run already said; a project run repeats user servers
            if s is None:
                s = servers.setdefault((h["name"], ""), _row(h["name"], ""))
                s["sources"].append("claude.ai connector" if h["name"].startswith("claude.ai ")
                                    else "plugin" if h["name"].startswith("plugin:") else "claude mcp list")
            s["spec"] = s["spec"] or h["spec"]
            s["status"], s["detail"] = h["status"], h["detail"]
    out = sorted(servers.values(), key=lambda s: (STATUS_ORDER.get(s["status"], 9), s["name"].lower(), s["scope"]))
    for s in out:
        s["source"] = ", ".join(s["sources"])
        s["label"] = STATUS_LABELS.get(s["status"], s["status"])
        s["where"] = [_short(w) for w in s["where"]]
        s["scope"] = _short(s["scope"])
    return out


def mcp_counts(rows):
    c = {k: 0 for k in STATUS_LABELS}
    for s in rows:
        c[s["status"]] = c.get(s["status"], 0) + 1
    c["total"] = len(rows)
    return c


# ---------------------------------------------------------------- skills

def frontmatter(text):
    """name and description from a SKILL.md's YAML front matter (inline or
    folded `>` / `|` values), without a YAML parser."""
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out, key, buf = {}, None, []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            if key:
                out[key] = " ".join(buf).strip()
            key, val = m.group(1), m.group(2).strip()
            buf = [] if val in (">", "|", ">-", "|-", "") else [val.strip("'\"")]
        elif key and (line.startswith(" ") or line.startswith("\t")):
            buf.append(line.strip())
    if key:
        out[key] = " ".join(buf).strip()
    return out


def _git_root(path):
    """The repo holding `path`; a `.git` file (worktree, submodule) counts."""
    p = os.path.realpath(path)
    while p and p != "/":
        if os.path.exists(os.path.join(p, ".git")):
            return p
        p = os.path.dirname(p)
    return ""


def _skill_dirs(plugins):
    """[(dir, source label, repo path or "")], each directory once."""
    dirs, seen = [], set()

    def add(d, label, repo):
        real = os.path.realpath(d)
        if real in seen or not os.path.isdir(d):
            return
        seen.add(real)
        dirs.append((d, label, repo))

    base = os.path.join(_claude_dir(), "skills")
    repo = _git_root(base) if os.path.isdir(base) else ""
    # ~/.claude/skills as a symlink into a git repo is a shared skills repo; a plain folder is personal
    add(base, "skills repo %s" % _short(repo) if repo and os.path.islink(base) else "personal", repo if os.path.islink(base) else "")
    for extra in cfg().get("skills_dirs") or []:
        p = os.path.expanduser(str(extra))
        add(p, _short(p), _git_root(p))
    for pl in plugins:
        if pl.get("path"):
            add(os.path.join(pl["path"], "skills"), "plugin %s" % pl["name"], "")
    return dirs


def _skills(dirs):
    out = []
    for d, source, _repo in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            md = os.path.join(d, name, "SKILL.md")
            if name.startswith(".") or not os.path.isfile(md):
                continue
            try:
                with open(md, encoding="utf-8", errors="replace") as f:
                    text = f.read(20000)
                mtime = os.path.getmtime(md)
            except OSError:
                continue
            fm = frontmatter(text)
            out.append({"name": fm.get("name") or name, "dir": name, "description": (fm.get("description") or "")[:400],
                        "source": source, "path": _short(os.path.join(d, name)), "modified": mtime})
    out.sort(key=lambda s: (s["source"] != "personal" and not s["source"].startswith("skills repo"), s["source"], s["name"].lower()))
    return out


def _git_run(repo, *args, timeout=20):
    """(ok, stdout, error text)"""
    try:
        r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as ex:
        return False, "", (str(ex)[:160] or type(ex).__name__)
    return r.returncode == 0, r.stdout.strip(), (r.stderr or r.stdout).strip()[:160]


def _git(repo, *args, timeout=20):
    ok, out, _ = _git_run(repo, *args, timeout=timeout)
    return out if ok else ""


def _repo_state(repo, fetch):
    """Branch, ahead/behind origin, dirty, last commit. A fetch that fails
    (offline, expired credentials) is reported: the counts then come from
    the tracking refs as they were, so they are marked stale."""
    if not repo:
        return None
    fetched, fetch_error = False, ""
    if fetch:
        fetched, _, err = _git_run(repo, "fetch", "-q", timeout=30)
        fetch_error = "" if fetched else ("fetch failed: %s" % (err or "no output"))
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    counts = _git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    ahead = behind = None
    if counts:
        parts = counts.split()
        if len(parts) == 2 and all(x.isdigit() for x in parts):
            ahead, behind = int(parts[0]), int(parts[1])
    dirty = bool(_git(repo, "status", "--porcelain"))
    last = _git(repo, "log", "-1", "--format=%ct")
    return {"path": _short(repo), "branch": branch, "ahead": ahead, "behind": behind, "dirty": dirty,
            "last_commit": int(last) if last.isdigit() else 0,
            "fetched": fetched, "fetch_error": fetch_error, "counts_stale": bool(fetch and not fetched)}


# ---------------------------------------------------------------- plugins

def _enabled_for(user_enabled, project_path):
    """enabledPlugins as an installation in `project_path` sees them: the
    user's settings, then the project's .claude/settings.json, then its
    .claude/settings.local.json, later ones winning per plugin."""
    merged = dict(user_enabled)
    if project_path:
        for name in ("settings.json", "settings.local.json"):
            layer = _json(os.path.join(project_path, ".claude", name)).get("enabledPlugins")
            if isinstance(layer, dict):
                merged.update(layer)
    return merged


def _plugins():
    """Every installation of every plugin (one plugin can be installed in
    more than one scope), the marketplaces and the blocklist."""
    pdir = os.path.join(_claude_dir(), "plugins")
    installed = _json(os.path.join(pdir, "installed_plugins.json"))
    user_enabled = _json(os.path.join(_claude_dir(), "settings.json")).get("enabledPlugins")
    user_enabled = user_enabled if isinstance(user_enabled, dict) else {}
    out = []
    plugins = installed.get("plugins") if isinstance(installed.get("plugins"), dict) else {}
    for key, entries in plugins.items():
        entries = entries if isinstance(entries, list) else [entries]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name, _, market = str(key).partition("@")
            path = entry.get("installPath") or ""
            manifest = _json(os.path.join(path, ".claude-plugin", "plugin.json")) if path else {}
            project = str(entry.get("projectPath") or "")
            enabled = _enabled_for(user_enabled, project)
            out.append({"key": str(key), "name": name, "marketplace": market, "version": str(entry.get("version") or manifest.get("version") or ""),
                        "scope": entry.get("scope") or "", "path": path, "short_path": _short(path), "project": _short(project),
                        "enabled": bool(enabled.get(key, True)), "installed_at": entry.get("installedAt") or "",
                        "description": str(manifest.get("description") or "")[:300],
                        "has_skills": os.path.isdir(os.path.join(path, "skills")) if path else False,
                        "has_mcp": os.path.isfile(os.path.join(path, ".mcp.json")) if path else False})
    out.sort(key=lambda p: (p["key"].lower(), p["scope"], p["version"]))
    markets = []
    for name, m in (_json(os.path.join(pdir, "known_marketplaces.json")) or {}).items():
        if isinstance(m, dict):
            src = m.get("source") if isinstance(m.get("source"), dict) else {}
            markets.append({"name": str(name), "source": src.get("repo") or _short(str(src.get("path") or "")) or str(src.get("source") or ""),
                            "kind": str(src.get("source") or ""), "updated": m.get("lastUpdated") or "",
                            "path": _short(str(m.get("installLocation") or ""))})
    block = []
    for b in (_json(os.path.join(pdir, "blocklist.json")).get("plugins") or []):
        if isinstance(b, dict):
            block.append({"plugin": str(b.get("plugin") or ""), "reason": str(b.get("reason") or ""), "text": str(b.get("text") or "")[:200]})
    return out, markets, block


# ---------------------------------------------------------------- state

def gather(cat=None, check_health=True, fetch_repo=True, step=None):
    """Everything the screen shows. check_health runs `claude mcp list` from
    the home directory and from each project directory with servers of its
    own (slow); fetch_repo runs `git fetch` on the skills repo."""
    note = step or (lambda s: None)
    note("reading config")
    servers = _configured(cat)
    checks, errors, home_checked = [], [], False
    if check_health:
        timeout = float(cfg().get("check_timeout_seconds") or 90)
        note("checking MCP servers")
        rows, err = _mcp_health(timeout)
        checks.append((None, rows))
        home_checked = not err                     # a run that listed nothing is still a completed check
        if err:
            errors.append(err)
        project_dirs = sorted({scope for (_, scope) in servers if scope and os.path.isdir(scope)})
        cap = int(cfg().get("max_project_checks") or 6)
        for d in project_dirs[:cap]:
            note("checking MCP servers in %s" % _short(d))
            rows, err = _mcp_health(timeout, d)
            checks.append((d, rows))
            if err:
                errors.append(err)
        if len(project_dirs) > cap:
            errors.append("%d project directories not checked ([setup] max_project_checks = %d)" % (len(project_dirs) - cap, cap))
    mcp = _merge_mcp(servers, checks)
    note("reading plugins and skills")
    plugins, markets, block = _plugins()
    dirs = _skill_dirs(plugins)
    skills = _skills(dirs)
    repos = [r for _, _, r in dirs if r]
    note("checking the skills repo")
    repo = _repo_state(repos[0], fetch_repo) if repos else None
    if repo and repo.get("fetch_error"):
        errors.append("skills repo %s: %s (ahead/behind counts may be stale)" % (repo["path"], repo["fetch_error"]))
    return {"mcp": mcp, "mcp_counts": mcp_counts(mcp), "mcp_checked": bool(check_health and home_checked),
            "skills": skills, "skills_dirs": [{"path": _short(d), "source": s} for d, s, _ in dirs], "skills_repo": repo,
            "plugins": plugins, "marketplaces": markets, "blocklist": block,
            "paths": {"config": _short(_home_config_path()), "claude_dir": _short(_claude_dir())},
            "error": "; ".join(errors)}


def _measure(cat, partial):
    def step(s):
        with _lock:
            _state["step"] = s
    try:
        data = gather(cat, step=step)
        with _lock:
            _state["data"], _state["measured"], _state["error"], _state["partial"] = data, time.time(), data.get("error", ""), partial
    except Exception as ex:  # noqa: BLE001 - a broken file must not kill the thread
        with _lock:
            _state["error"] = "%s: %s" % (type(ex).__name__, str(ex)[:200])
    finally:
        with _lock:
            _state["running"], _state["step"] = False, ""


def refresh(cat=None, partial=False):
    """Measure again in the background; a measurement already running is
    kept. Called from the desk's loop (due) and the token-guarded route.
    partial: the catalog was still being scanned, so session directories'
    .mcp.json servers may be missing; the result is not treated as fresh
    (due measures again once the scan is complete)."""
    if _fixture():
        return False
    with _lock:
        if _state["running"]:
            return False
        _state["running"] = True
    threading.Thread(target=_measure, args=(cat, bool(partial)), daemon=True, name="setup-measure").start()
    return True


def due(cat=None, partial=False):
    """From the desk's background loop: measure when nothing is fresh, so
    the badge and the Digest know without the screen being opened. Waits
    for the catalog scan to finish (partial): the loop asks again in a
    minute, and a partial measurement (a manual Refresh during the scan)
    counts as stale."""
    if _fixture() or partial:
        return False
    age = float(cfg().get("check_minutes") or 30) * 60
    with _lock:
        stale = _state["data"] is None or _state["partial"] or time.time() - _state["measured"] > age
        running = _state["running"]
    return refresh(cat) if stale and not running else False


def state():
    """What the screen shows: the cache only. No measurement starts here (an
    unauthenticated GET must not run claude or git); due() and the
    setup_refresh route do that."""
    if _fixture():
        d = _json(_fixture())
        return dict(d, measured=d.get("measured") or time.time(), running=False, fixture=True, step="",
                    check_minutes=int(cfg().get("check_minutes") or 30))
    with _lock:
        data, measured, running, error, step, partial = (_state["data"], _state["measured"], _state["running"], _state["error"],
                                                         _state["step"], _state["partial"])
    out = dict(data or {"mcp": [], "mcp_counts": mcp_counts([]), "skills": [], "skills_dirs": [], "skills_repo": None,
                        "plugins": [], "marketplaces": [], "blocklist": [], "paths": {}, "mcp_checked": False})
    out.update(measured=measured, running=running, error=error, step=step, fixture=False, partial=partial,
               check_minutes=int(cfg().get("check_minutes") or 30))
    return out


def _summary_of(rows, measured, partial=False):
    failed = [s for s in rows if s.get("status") == "failed"]
    return {"failed": [s["name"] for s in failed],                                    # readable, for display
            "failed_keys": ["%s@%s" % (s["name"], s.get("scope") or "") for s in failed],   # one per (name, scope), for the Digest's key
            "auth": sum(1 for s in rows if s.get("status") == "auth"), "total": len(rows), "measured": measured,
            "partial": partial}


def summary():
    """For the nav badge and the Digest: counts from the last measurement
    (no measurement is started here)."""
    if _fixture():
        d = _json(_fixture())
        return _summary_of(d.get("mcp") or [], d.get("measured") or 0)
    with _lock:
        data, measured, partial = _state["data"], _state["measured"], _state["partial"]
    return _summary_of((data or {}).get("mcp") or [], measured, partial)
