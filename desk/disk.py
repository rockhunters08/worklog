"""The Disk screen: free space, what fills the disk, and the safe cleanups.

Measured in the background every [disk] measure_minutes (30) and on Measure
now; a full pass walks ~/code, ~/.claude, the temp folders and the caches with
`du` (tens of seconds) and asks `docker system df`, which is slow and is why
nothing is measured live. Categories:

    docker   images, build cache, volumes, containers (from docker system df)
    claude   session worktrees, transcripts, the rest of ~/.claude
    code     node_modules, build outputs and the rest under [paths] code_root
    caches   npm, Homebrew, pip, Gradle, Maven, cargo, uv, other app caches
    temp     $TMPDIR and /tmp, with the items older than [disk] temp_days
    other    everything else: macOS, apps, your files

Cleanups each show the exact command, ask first, and are limited to what is
safe to lose: Docker's build cache and unused images (never volumes),
leftover session worktrees (no session, nothing uncommitted, nothing
unpushed), temp items older than temp_days that no process has open, and the
npm, Homebrew and pip caches. Transcripts are never offered: Claude Code
expires them itself (cleanupPeriodDays), and deleting them by hand would also
remove them from Sessions and search.

In fixture mode ([disk] fixture, demo and tests) a saved measurement stands
in and no cleanup runs.
"""
import datetime
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

from . import catalog
from . import config
from . import log

HOME = os.path.expanduser("~")
HISTORY = config.path("disk-history.json")
BUILD_DIRS = {"build", "target", ".terraform", "dist", ".next"}
MIN_ITEM = 1_000_000                              # temp items smaller than this are not listed
ITEMS_MAX = 20

_lock = threading.Lock()
_state = {"data": None, "at": 0.0, "running": False, "step": "", "error": "", "thread": None,
          "again": False,                      # a cleanup finished while a pass ran: measure once more
          "docker": None, "docker_at": 0.0}    # docker system df is slow and has its own interval

ACTIONS = {
    "docker-build": {"cat": "docker", "label": "Prune the build cache", "button": "Prune…",
                     "confirm": "Removes build cache that no current image uses. Your next builds take longer while it refills."},
    "docker-images": {"cat": "docker", "label": "Remove unused images", "button": "Remove…",
                      "confirm": "Removes the images no container uses. Docker pulls them again when something needs one."},
    "claude-leftovers": {"cat": "claude", "label": "Remove leftover worktrees", "button": "Remove…",
                         "confirm": "Removes worktrees that no session uses. None has uncommitted changes or unpushed commits."},
    "temp-old": {"cat": "temp", "label": "Delete old temp items", "button": "Delete…",
                 "confirm": "Deletes the items listed as old. No running program has them open."},
    "npm": {"cat": "caches", "label": "Clear the npm cache", "button": "Clear…",
            "confirm": "Clears npm's download cache. Installs download packages again as needed."},
    "brew": {"cat": "caches", "label": "Clean up Homebrew", "button": "Clean…",
             "confirm": "Removes old downloads and outdated versions Homebrew keeps around."},
    "pip": {"cat": "caches", "label": "Clear the pip cache", "button": "Clear…",
            "confirm": "Clears pip's download cache."},
}


def cfg():
    return config.get("disk")


def _fixture():
    f = cfg().get("fixture")
    return config.path(f) if f else ""


# ---------------------------------------------------------------- helpers

def free(path=None):
    """Free and total bytes of the disk holding `path` (the home dir)."""
    path = path or os.path.expanduser(cfg().get("path") or "~")
    try:
        du = shutil.disk_usage(path)
    except OSError as ex:
        return {"error": str(ex)[:120], "path": path}
    return {"free": du.free, "total": du.total, "pct": round(100.0 * du.free / du.total, 1) if du.total else 0.0,
            "path": path}


def free_for_nav():
    """Free bytes for the nav badge: the fixture's when one stands in."""
    if _fixture():
        with _lock:
            data = _state["data"]
        return ((data or {}).get("free") or {}).get("free", 0)
    return free().get("free", 0)


def _run(argv, timeout=120, **kw):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kw)
    except (OSError, subprocess.SubprocessError) as ex:
        return None, str(ex)[:200]
    return r, ""


def du(path, depth=None, timeout=600):
    """{path: bytes} from one `du -k` walk (one call, so a 60 GB tree is one
    pass); the path itself is included, files are not (macOS du cannot
    combine -a with -d). {} when it does not exist."""
    if not path or not os.path.exists(path):
        return {}
    argv = ["du", "-k"] + (["-d", str(depth)] if depth is not None else ["-s"]) + [path]
    r, err = _run(argv, timeout=timeout)
    if r is None:
        raise RuntimeError("du %s: %s" % (path, err))
    out = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].strip().isdigit():
            out[parts[1]] = int(parts[0]) * 1024
    if not out:                                   # nothing measured: a failure, not a size of zero
        raise RuntimeError("du %s: %s" % (path, (r.stderr.strip().splitlines() or ["exit %d" % r.returncode])[-1][:160]))
    if r.returncode != 0:                         # macOS du exits 1 when any folder was unreadable; the rest is right
        out["_partial"] = (r.stderr.strip().splitlines() or ["some folders could not be read"])[-1][:160]
    return out


def size_of(path):
    try:
        return du(path).get(path, 0)
    except RuntimeError:
        return 0


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1000.0


_SIZE = re.compile(r"^\s*([\d.]+)\s*([kMGT]?i?B?)", re.I)
_MULT = {"": 1, "B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12, "KIB": 1024, "MIB": 1024 ** 2,
         "GIB": 1024 ** 3, "TIB": 1024 ** 4}


def parse_size(text):
    """'3.2GB', '1.5GB (46%)', '812kB', '0B' -> bytes (docker's human sizes)."""
    m = _SIZE.match(str(text or ""))
    if not m:
        return 0
    unit = m.group(2).upper()
    unit = unit if unit in _MULT else unit + "B" if unit + "B" in _MULT else ""
    return int(float(m.group(1)) * _MULT.get(unit, 1))


# ---------------------------------------------------------------- categories

def docker_df(run=_run):
    """docker system df: a row per type, sizes in bytes."""
    r, err = run(["docker", "system", "df", "--format", "json"], timeout=120)
    if r is None or r.returncode != 0:
        msg = (r.stderr.strip().splitlines() or ["docker system df failed"])[-1] if r else err
        if "Cannot connect" in msg or "daemon" in msg or "not found" in msg.lower() or "No such file" in msg:
            msg = "Docker isn't running" if r else "Docker isn't installed"
        return {"error": msg[:160], "rows": []}
    rows = []
    for line in r.stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict) or not d.get("Type"):
            continue
        rows.append({"type": d["Type"], "count": int(d.get("TotalCount") or 0), "active": int(d.get("Active") or 0),
                     "size": parse_size(d.get("Size")), "reclaimable": parse_size(d.get("Reclaimable"))})
    return {"error": "", "rows": rows}


def docker_category(df):
    by = {r["type"].lower(): r for r in df.get("rows") or []}
    img, bc, vol, ctr = by.get("images", {}), by.get("build cache", {}), by.get("local volumes", {}), by.get("containers", {})
    rows = []
    if df.get("error"):
        return {"id": "docker", "title": "Docker", "size": 0, "reclaim": 0, "error": df["error"],
                "source": "from docker system df · slow, so it runs every %d min" % int(cfg().get("docker_minutes") or 30),
                "rows": [], "items": [], "actions": []}
    rows.append({"name": "Build cache", "path": "", "size": bc.get("size", 0),
                 "note": "%s of it is used by no current image." % human(bc.get("reclaimable", 0)) if bc.get("reclaimable") else "Nothing to reclaim."})
    unused = img.get("count", 0) - img.get("active", 0)
    rows.append({"name": "Images", "path": "", "size": img.get("size", 0),
                 "note": "%d of %d images are not used by any container." % (unused, img.get("count", 0))})
    rows.append({"name": "Volumes", "path": "", "size": vol.get("size", 0),
                 "note": "%s is in volumes no container uses. Not offered here: volumes can hold databases you still want."
                 % human(vol.get("reclaimable", 0)) if vol.get("reclaimable") else "Not offered here: volumes can hold databases you still want."})
    rows.append({"name": "Containers", "path": "", "size": ctr.get("size", 0),
                 "note": "%d stopped." % (ctr.get("count", 0) - ctr.get("active", 0))})
    actions = []
    if bc.get("reclaimable"):
        actions.append(_action("docker-build", ["docker", "builder", "prune", "-f"], bc["reclaimable"]))
    if img.get("reclaimable"):
        actions.append(_action("docker-images", ["docker", "image", "prune", "-a", "-f"], img["reclaimable"],
                               confirm="Removes the %d images no container uses. Docker pulls them again when something needs one." % unused))
    size = sum(r["size"] for r in rows)
    return {"id": "docker", "title": "Docker", "size": size, "reclaim": sum(a["gain"] for a in actions), "error": "",
            "source": "from docker system df · slow, so it runs every %d min" % int(cfg().get("docker_minutes") or 30),
            "rows": rows, "items": [], "actions": actions}


def _action(id_, argv, gain, confirm=None, cmd=None):
    a = ACTIONS[id_]
    return {"id": id_, "label": a["label"], "button": a["button"], "confirm": confirm or a["confirm"],
            "cmd": cmd or " ".join(argv), "argv": argv, "gain": int(gain or 0)}


def _git(repo, *args, timeout=30):
    r, _ = _run(["git", "-C", repo] + list(args), timeout=timeout)
    return r.stdout if r is not None and r.returncode == 0 else None


def find_worktrees(code_root):
    """Session worktrees: <repo>/.claude/worktrees/<name> under code_root (two
    levels of repos: ~/code/<repo> and ~/code/<org>/<repo>) and ~/.claude/worktrees."""
    out = []
    roots = []
    try:
        for a in sorted(os.listdir(code_root)):
            pa = os.path.join(code_root, a)
            if not os.path.isdir(pa) or a.startswith("."):
                continue
            roots.append(pa)
            try:
                roots += [os.path.join(pa, b) for b in sorted(os.listdir(pa))
                          if os.path.isdir(os.path.join(pa, b)) and not b.startswith(".")]
            except OSError:
                pass
    except OSError:
        pass
    for repo in roots:
        wdir = os.path.join(repo, ".claude", "worktrees")
        if os.path.isdir(wdir):
            for n in sorted(os.listdir(wdir)):
                p = os.path.join(wdir, n)
                if os.path.isdir(p):
                    out.append({"path": p, "repo": repo})
    gdir = os.path.join(HOME, ".claude", "worktrees")
    if os.path.isdir(gdir):
        for n in sorted(os.listdir(gdir)):
            p = os.path.join(gdir, n)
            if os.path.isdir(p):
                top = _git(p, "rev-parse", "--path-format=absolute", "--git-common-dir")
                repo = os.path.dirname(top.strip()) if top and top.strip().endswith("/.git") else ""
                out.append({"path": p, "repo": repo})
    return out


def _under(cwd, path):
    cwd = os.path.realpath(cwd) if cwd else ""
    return cwd == path or cwd.startswith(path + "/")


def worktree_state(wt, sessions, live, git=_git):
    """tag, meta, removable for one worktree. sessions: {cwd: [catalog entries]},
    live: {sid: {"cwd": ...}} of the sessions open right now (the registry's
    own cwds, so a session the catalog has not scanned yet still protects it).
    A session anywhere under the worktree counts."""
    path, repo = os.path.realpath(wt["path"]), wt["repo"]
    tracked = False
    if repo:
        lst = git(repo, "worktree", "list", "--porcelain")
        tracked = any(line == "worktree " + path for line in (lst or "").splitlines())
    using = [e for cwd, es in sessions.items() if _under(cwd, path) for e in es]
    open_ = [e for e in using if e["sid"] in live] + \
            [{"sid": sid, "title": "open session"} for sid, lv in live.items()
             if _under(lv.get("cwd"), path) and sid not in {e["sid"] for e in using}]
    if open_:
        e = open_[0]
        return {"tag": "in use", "meta": "%s · open" % (catalog.title_of(e) if "cwd" in e else e["title"]),
                "removable": False, "tracked": tracked}
    if using:
        e = max(using, key=lambda x: x.get("last", ""))
        return {"tag": "finished", "meta": "%s · session finished" % catalog.title_of(e), "removable": False, "tracked": tracked}
    # the git checks must succeed, whether git still registers the worktree or
    # not; a folder whose state cannot be read is kept for a look by hand
    # a folder that lost its .git file would have git answer for the parent repo, clean or not
    top = git(path, "rev-parse", "--show-toplevel")
    if top is not None and os.path.realpath(top.strip()) != path:
        return {"tag": "leftover", "meta": ("Session deleted; git still tracks it" if tracked else "Git no longer tracks it")
                + ": it is not a git checkout of its own, look by hand", "removable": False, "tracked": tracked}
    status = git(path, "status", "--porcelain")
    ahead = git(path, "log", "--oneline", "HEAD", "--not", "--remotes")      # HEAD before --not, or it is excluded too
    if top is None or status is None or ahead is None:
        return {"tag": "leftover", "meta": ("Session deleted; git still tracks it" if tracked else "Git no longer tracks it")
                + ": its git state could not be read, look by hand", "removable": False, "tracked": tracked}
    why = []
    if status.strip():
        why.append("uncommitted changes")
    if ahead.strip():
        why.append("unpushed commits")
    meta = ("Session deleted; git still tracks it" if tracked else "Git no longer tracks it") + (": has %s" % " and ".join(why) if why else "")
    return {"tag": "leftover", "meta": meta, "removable": not why, "tracked": tracked}


def claude_category(cat_entries, live, disk_dev=None):
    """live: {sid: registry entry} of the sessions open right now. Worktrees
    on another disk than disk_dev are left out (they are not this disk's)."""
    cdir = os.path.join(HOME, ".claude")
    sizes = du(cdir, depth=1)
    partial = sizes.pop("_partial", "")
    total = sizes.get(cdir, 0)
    projects = sizes.get(os.path.join(cdir, "projects"), 0)
    by_cwd = {}
    for e in cat_entries.values():
        if e.get("cwd"):
            by_cwd.setdefault(e["cwd"], []).append(e)
    wts = [w for w in find_worktrees(catalog.CODE_ROOT) if disk_dev is None or _dev(w["path"]) == disk_dev]
    items, wt_total, leftovers = [], 0, []
    for wt in wts:
        st = worktree_state(wt, by_cwd, live)
        size = size_of(wt["path"])
        wt_total += size
        short = wt["path"].replace(HOME + "/", "~/")
        items.append({"path": short, "full": wt["path"], "repo": wt["repo"], "size": size, "tag": st["tag"],
                      "meta": st["meta"], "tracked": st["tracked"], "removable": st["removable"]})
        if st["removable"]:
            leftovers.append(items[-1])
    items.sort(key=lambda i: -i["size"])
    n_use = sum(1 for i in items if i["tag"] == "in use")
    n_fin = sum(1 for i in items if i["tag"] == "finished")
    n_left = sum(1 for i in items if i["tag"] == "leftover")
    rows = [
        {"name": "Session worktrees", "path": "<repo>/.claude/worktrees/", "size": wt_total,
         "note": "%d worktrees: %d in use, %d for finished sessions, %d leftovers." % (len(items), n_use, n_fin, n_left)
         if items else "No session worktrees."},
        {"name": "Transcripts", "path": "~/.claude/projects", "size": projects,
         "note": ("%d sessions. " % len(cat_entries) if cat_entries else "") + "Claude Code deletes old ones after your "
                 "cleanupPeriodDays setting. Deleting them by hand also removes them from Sessions and search."},
        {"name": "Everything else", "path": "~/.claude", "size": max(0, total - projects - sum(
            v for k, v in sizes.items() if k == os.path.join(cdir, "worktrees"))), "note": "Plugins, rewind snapshots, logs."},
    ]
    actions = []
    if leftovers:
        gain = sum(i["size"] for i in leftovers)
        tracked = [i for i in leftovers if i["tracked"]]
        untracked = [i for i in leftovers if not i["tracked"]]
        plan = [("git -C %s worktree remove %s" % (shlex.quote(i["repo"]), shlex.quote(i["full"])) if i["tracked"]
                 else "rm -r %s" % shlex.quote(i["full"])) + "  (%s)" % human(i["size"]) for i in leftovers]
        cmd = " · ".join(x for x in (
            "git worktree remove (%d)" % len(tracked) if tracked else "",
            "rm -r (%d)" % len(untracked) if untracked else "") if x)
        a = _action("claude-leftovers", [], gain, cmd=cmd,
                    confirm="Removes these %d worktrees. No session uses them, none has uncommitted changes or unpushed commits:"
                    % len(leftovers))
        a["label"] = "Remove %d leftover worktree%s" % (len(leftovers), "" if len(leftovers) == 1 else "s")
        a["targets"] = [{"path": i["full"], "repo": i["repo"]} for i in leftovers]
        a["plan"] = plan
        actions.append(a)
    outside = [i for i in items if not i["full"].startswith(cdir)]
    size = total + sum(i["size"] for i in outside)
    return {"id": "claude", "title": "Claude Code", "size": size, "reclaim": sum(a["gain"] for a in actions), "error": "",
            "warning": partial, "worktree_paths": [i["full"] for i in outside],       # Code must not count them again
            "source": "session worktrees and ~/.claude", "rows": rows, "items": items[:ITEMS_MAX], "items_title": "Worktrees",
            "more": ("%d finished sessions hold %s. Deleting a session removes its worktree." % (
                n_fin, human(sum(i["size"] for i in items if i["tag"] == "finished")))) if n_fin else "",
            "actions": actions}


def _disjoint(paths):
    """Drop every path that has an ancestor in the set, so inclusive du sizes
    are summed once."""
    out = []
    for p in sorted(paths):
        if not any(p == q or p.startswith(q + "/") for q in out):
            out.append(p)
    return out


def code_category(root=None, exclude=()):
    """exclude: paths counted elsewhere (session worktrees), left out here."""
    root = root or catalog.CODE_ROOT
    sizes = du(root, depth=3)
    partial = sizes.pop("_partial", "")
    total = sizes.get(root, 0)
    excluded = sum(size_of(p) for p in exclude if p.startswith(root + "/"))
    nm_paths = [p for p in sizes if p != root and os.path.basename(p) == "node_modules" and "/node_modules/" not in os.path.dirname(p)
                and not any(p.startswith(x + "/") for x in exclude)]
    build_paths = [p for p in sizes if p != root and os.path.basename(p) in BUILD_DIRS and "/node_modules/" not in p
                   and not any(p.startswith(x + "/") for x in exclude)]
    build_paths = _disjoint(build_paths)
    nm_paths = [p for p in _disjoint(nm_paths) if not any(p.startswith(b + "/") for b in build_paths)]   # a build's node_modules is the build's
    nm = sum(sizes[p] for p in nm_paths)
    build = sum(sizes[p] for p in build_paths)
    total = max(0, total - excluded)
    rows = [{"name": "node_modules", "path": "", "size": nm, "note": "In %d projects." % len(nm_paths) if nm_paths else "None found."},
            {"name": "Build outputs", "path": "", "size": build, "note": "build/, target/, dist/ and .terraform/ folders."},
            {"name": "Repositories", "path": "", "size": max(0, total - nm - build), "note": "Everything else under %s." % root.replace(HOME, "~")}]
    return {"id": "code", "title": "Code", "size": total, "reclaim": 0, "error": "", "warning": partial,
            "source": root.replace(HOME, "~"), "rows": rows, "items": [], "actions": []}


def _cmd_path(argv, fallback):
    r, _ = _run(argv, timeout=20)
    p = (r.stdout.strip() if r is not None and r.returncode == 0 else "") or fallback
    return os.path.expanduser(p)


def caches_category(disk_dev=None):
    """Caches on another disk than disk_dev are left out."""
    npm = _cmd_path(["npm", "config", "get", "cache"], "~/.npm")
    brew = _cmd_path(["brew", "--cache"], "~/Library/Caches/Homebrew")
    pip = _cmd_path(["pip3", "cache", "dir"], "~/Library/Caches/pip")
    lib = os.path.join(HOME, "Library", "Caches")
    paths = [("npm", npm, "npm"), ("Homebrew", brew, "brew"), ("pip", pip, "pip"),
             ("Gradle", os.path.join(HOME, ".gradle"), ""), ("Maven", os.path.join(HOME, ".m2"), ""),
             ("cargo", os.path.join(HOME, ".cargo", "registry"), ""), ("uv", os.path.join(HOME, ".cache", "uv"), "")]
    rows, actions, counted = [], [], 0
    for name, p, act in paths:
        if not os.path.exists(p) or (disk_dev is not None and _dev(p) != disk_dev):
            continue
        s = size_of(p)
        rows.append({"name": name, "path": p.replace(HOME, "~"), "size": s,
                     "note": {"Gradle": "No clean command. Gradle downloads what it needs again.",
                              "Maven": "Local repository; Maven downloads what it needs again."}.get(name, "")})
        if not p.startswith(lib + "/"):
            counted += s
        if act and s:
            argv = {"npm": ["npm", "cache", "clean", "--force"], "brew": ["brew", "cleanup"], "pip": ["pip3", "cache", "purge"]}[act]
            actions.append(_action(act, argv, s if act != "brew" else int(s * 0.6)))
    lib_total = size_of(lib)
    inside = sum(r["size"] for r in rows if os.path.expanduser(r["path"]).startswith(lib + "/"))
    other = max(0, lib_total - inside)
    rows.append({"name": "Other apps", "path": "~/Library/Caches", "size": other, "note": "Apps rebuild these themselves."})
    rows.sort(key=lambda r: -r["size"])
    return {"id": "caches", "title": "Caches", "size": counted + lib_total, "reclaim": sum(a["gain"] for a in actions), "error": "",
            "source": "tool caches in your home folder", "rows": rows, "items": [], "actions": actions}


def _open_by(path, timeout=15):
    """Names of processes holding `path` (or anything under it) open: [] when
    none, None when lsof could not say (timed out, failed, or warned about
    something it could not inspect, which must not read as "nothing open")."""
    argv = ["lsof", "-F", "c"] + (["+D", path] if os.path.isdir(path) and not os.path.islink(path) else [path])
    r, _ = _run(argv, timeout=timeout)
    if r is None or r.returncode not in (0, 1):            # 1 = nothing matched
        return None
    if r.stderr.strip():                                   # "Permission denied", "WARNING: ..."
        return None
    return sorted({l[1:] for l in r.stdout.splitlines() if l.startswith("c")})


def _newer_than(path, days, now=None):
    """True when `path` or anything under it changed within `days`; None when
    that could not be established (an unreadable subtree is kept)."""
    now = now or time.time()
    try:
        if (now - os.lstat(path).st_mtime) / 86400.0 < days:
            return True
    except OSError:
        return None
    if not os.path.isdir(path) or os.path.islink(path):
        return False
    since = datetime.datetime.fromtimestamp(now - days * 86400).strftime("%Y-%m-%d %H:%M:%S")
    r, _ = _run(["find", path, "-newermt", since, "-print", "-quit"], timeout=60)
    if r is None or r.returncode != 0 or r.stderr.strip():
        return None
    return bool(r.stdout.strip())


def temp_items(dirs, days, now=None, open_by=_open_by):
    """The largest items older than `days` in the temp dirs, with whether a
    process has them open."""
    now = now or time.time()
    cands = []
    for d in dirs:
        try:
            sizes = du(d, depth=1)                         # the folders, one call
        except RuntimeError:
            continue
        sizes.pop("_partial", None)
        try:
            with os.scandir(d) as it:                      # plus the files at the top level
                for ent in it:
                    if ent.is_file(follow_symlinks=False):
                        try:
                            st = ent.stat(follow_symlinks=False)
                            sizes[ent.path] = getattr(st, "st_blocks", 0) * 512 or st.st_size
                        except OSError:
                            pass
        except OSError:
            pass
        for p, s in sizes.items():
            if p == d or s < MIN_ITEM or os.path.dirname(p) != d:
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            age = (now - st.st_mtime) / 86400.0
            cands.append((p, s, age))
    cands.sort(key=lambda c: -c[1])
    items = []
    for p, s, age in cands[:ITEMS_MAX]:
        old = age >= days
        if old:                                            # a folder is as new as its newest file
            recent = _newer_than(p, days, now)
            if recent is None:
                old, unknown = False, True
            else:
                old, unknown = not recent, False
        else:
            unknown = False
        holders = open_by(p) if old else []
        if unknown:
            tag, meta = "in use", "could not read its contents"
        elif not old:
            tag, meta = "recent", ("Changed today" if age < 1 else "changed in the last %d days" % days)
        elif holders is None:
            tag, meta = "in use", "%d days old · could not tell whether it is open" % int(age)
        elif holders:
            tag, meta = "in use", "%d days old · open in %s" % (int(age), ", ".join(holders[:3]))
        else:
            tag, meta = "old", "%d days old" % int(age)
        items.append({"path": p.replace(HOME, "~"), "full": p, "size": s, "tag": tag, "meta": meta, "age_days": round(age, 1)})
    return items


def temp_category(now=None):
    tmp = (os.environ.get("TMPDIR") or "/tmp").rstrip("/")
    dirs = [tmp] + (["/private/tmp"] if os.path.realpath(tmp) != os.path.realpath("/private/tmp") and os.path.isdir("/private/tmp") else [])
    sizes = {d: size_of(d) for d in dirs}
    days = int(cfg().get("temp_days") or 3)
    items = temp_items(dirs, days, now)
    rows = [{"name": "$TMPDIR" if d == tmp else "/tmp", "path": d.replace(HOME, "~") if d == tmp else "/private/tmp",
             "size": sizes[d], "note": "Your own temp folder. Most programs write here, not /tmp." if d == tmp else ""} for d in dirs]
    old = [i for i in items if i["tag"] == "old"]
    actions = []
    if old:
        a = _action("temp-old", [], sum(i["size"] for i in old),
                    cmd="rm -r " + " ".join(shlex.quote(i["full"]) for i in old[:2]) + (" … (%d in all)" % len(old) if len(old) > 2 else ""),
                    confirm="Deletes these %d items, none open in any program, none changed in the last %d days:" % (len(old), days))
        a["label"] = "Delete %d item%s older than %d days" % (len(old), "" if len(old) == 1 else "s", days)
        a["targets"] = [{"path": i["full"]} for i in old]
        a["plan"] = ["rm -r %s  (%s)" % (shlex.quote(i["full"]), human(i["size"])) for i in old]
        actions.append(a)
    return {"id": "temp", "title": "Temp files", "size": sum(sizes.values()), "reclaim": sum(a["gain"] for a in actions),
            "error": "", "source": "/tmp and your own $TMPDIR", "rows": rows, "items": items, "items_title": "Largest items",
            "actions": actions}


# ---------------------------------------------------------------- measuring

def _dev(path):
    try:
        return os.stat(path).st_dev if path else None
    except (OSError, TypeError):
        return None


def _history_note(cats, fr, now):
    """'Since yesterday: +3.0 GB used, mostly Docker (+2.0 GB) and Temp (+1.0 GB).'"""
    today = {c["id"]: c["size"] for c in cats}
    today["used"] = fr.get("total", 0) - fr.get("free", 0)
    hist = []
    try:
        with open(HISTORY) as f:
            hist = json.load(f)
    except (OSError, ValueError):
        pass
    hist = [h for h in hist if isinstance(h, dict) and now - h.get("at", 0) < 14 * 86400]
    base = next((h for h in reversed(hist) if now - h["at"] >= 20 * 3600), None)
    if not hist or now - hist[-1]["at"] >= 20 * 3600:
        hist.append({"at": now, "sizes": today})
        try:
            with open(HISTORY + ".tmp", "w") as f:
                json.dump(hist, f)
            os.replace(HISTORY + ".tmp", HISTORY)
        except OSError:
            pass
    if not base:
        return ""
    delta = today["used"] - base["sizes"].get("used", 0)
    if abs(delta) < 500e6:
        return "Since %s: about the same." % _when(base["at"], now)
    sign = 1 if delta > 0 else -1
    moves = sorted(((today.get(k, 0) - base["sizes"].get(k, 0), k) for k in today if k != "used"),
                   key=lambda m: -m[0] * sign)                 # the biggest moves in the delta's direction first
    titles = {c["id"]: c["title"] for c in cats}
    big = ["%s (%s%s)" % (titles.get(k, k), "+" if d > 0 else "-", human(abs(d))) for d, k in moves[:2]
           if d * sign > 0 and abs(d) >= 200e6]
    return "Since %s: %s%s %s%s." % (_when(base["at"], now), "+" if delta > 0 else "-", human(abs(delta)),
                                      "used" if delta > 0 else "freed", ", mostly " + " and ".join(big) if big else "")


def _when(t, now):
    d = int((now - t) / 86400)
    return "yesterday" if d < 2 else "%d days ago" % d


def measure(now=None):
    """One full pass. Blocking; run through refresh_in_background."""
    now = now or time.time()
    fx = _fixture()
    if fx:
        with open(fx) as f:
            data = json.load(f)
        data["at"] = now
        return data
    fr = free()
    cat_entries, scanning = catalog.ensure()
    incomplete = scanning or bool(catalog.status().get("error"))     # an empty, error-free catalog is complete
    from . import agents
    live = agents.snapshot()
    cats = []
    disk_dev = _dev(fr.get("path"))

    def on_disk(fn, *roots):
        """Run a category measurer only when its folders are on the measured disk."""
        off = [r for r in roots if r and disk_dev is not None and os.path.exists(r) and _dev(r) != disk_dev]
        if off:
            raise RuntimeError("on another disk than %s: %s" % (fr.get("path"), ", ".join(p.replace(HOME, "~") for p in off)))
        return fn()

    def docker_step():
        every = float(cfg().get("docker_minutes") or 30) * 60
        with _lock:
            cached, at = _state["docker"], _state["docker_at"]
        if cached is None or now - at >= every:
            cached = docker_df()
            with _lock:
                _state["docker"], _state["docker_at"] = cached, now
        return docker_category(cached)

    def claude_step():
        c = on_disk(lambda: claude_category(cat_entries, live, disk_dev), os.path.join(HOME, ".claude"))
        if incomplete:                           # the catalog is not complete: nothing is removable yet
            for a in c["actions"]:
                a["targets"], a["plan"] = [], ["the session catalog is still being read; measure again in a minute"]
            c["actions"] = [a for a in c["actions"] if a["id"] != "claude-leftovers"]
            c["reclaim"] = sum(a["gain"] for a in c["actions"])
        return c

    tmp = (os.environ.get("TMPDIR") or "/tmp").rstrip("/")
    for id_, title, step, fn in (
            ("docker", "Docker", "Asking Docker", docker_step),
            ("claude", "Claude Code", "Measuring Claude Code", claude_step),
            ("code", "Code", "Measuring code", lambda: on_disk(lambda: code_category(
                exclude=next((c.get("worktree_paths") or [] for c in cats if c["id"] == "claude"), [])), catalog.CODE_ROOT)),
            ("caches", "Caches", "Measuring caches", lambda: on_disk(lambda: caches_category(disk_dev), HOME)),
            ("temp", "Temp files", "Measuring temp files", lambda: on_disk(lambda: temp_category(now), tmp, "/private/tmp"))):
        with _lock:
            _state["step"] = step
        try:
            cats.append(fn())
        except Exception as ex:                       # one category must not sink the pass
            cats.append({"id": id_, "title": title, "size": 0, "reclaim": 0,
                         "error": "%s: %s" % (type(ex).__name__, str(ex)[:160]), "rows": [], "items": [], "actions": []})
    other = max(0, fr.get("total", 0) - fr.get("free", 0) - sum(c["size"] for c in cats))
    return {"at": now, "free": fr, "categories": cats, "other": other, "note": _history_note(cats, fr, now),
            "temp_days": int(cfg().get("temp_days") or 3)}


def _measure_bg():
    while True:
        try:
            data = measure()
            with _lock:
                _state["data"], _state["at"], _state["error"] = data, data["at"], ""
        except Exception as ex:
            with _lock:
                _state["error"] = "%s: %s" % (type(ex).__name__, str(ex)[:200])
        with _lock:
            if _state["again"]:                  # a cleanup ran meanwhile: this pass may predate it
                _state["again"] = False
                continue
            _state["running"], _state["step"], _state["thread"] = False, "", None
            return


def refresh_in_background():
    """Start a pass, or have the running one go again when it is done."""
    with _lock:
        if _state["running"]:
            _state["again"] = True
            return False
        _state["running"], _state["step"] = True, "Starting"
        _state["thread"] = threading.Thread(target=_measure_bg, daemon=True, name="disk")
        _state["thread"].start()
        return True


def due(now=None):
    now = now or time.time()
    every = float(cfg().get("measure_minutes") or 30) * 60
    with _lock:
        stale = now - _state["at"] > every and not _state["running"]
    if stale:
        refresh_in_background()


def state(now=None):
    """What the page shows: the last measurement (or none yet), with live free
    space on top, since that is cheap."""
    now = now or time.time()
    due(now)
    with _lock:
        data, running, step, error = _state["data"], _state["running"], _state["step"], _state["error"]
    fr = free() if not _fixture() else (data or {}).get("free") or free()
    cfg_ = cfg()
    dcfg = config.get("digest")
    low_pct = float(dcfg.get("disk_free_pct") if dcfg.get("disk_free_pct") is not None else 10)
    out = {"measured": (data or {}).get("at", 0), "running": running, "step": step, "error": error,
           "free": fr, "low": bool(fr.get("total")) and fr.get("pct", 100) < low_pct, "low_pct": low_pct,
           "measure_minutes": int(cfg_.get("measure_minutes") or 30), "fixture": bool(_fixture()),
           "categories": [], "other": 0, "note": "", "segments": []}
    if data:
        cats = [dict(c, actions=[dict({k: v for k, v in a.items() if k not in ("argv", "targets")}, plan_id=data["at"])
                                 for a in c.get("actions") or []]) for c in data["categories"]]
        out.update(categories=cats, other=data.get("other", 0), note=data.get("note", ""), plan_id=data["at"])
        snap = data.get("free") or fr               # the bar is one snapshot, so its parts add up
        total = snap.get("total") or 1
        colors = {"docker": "var(--blue)", "claude": "var(--amber)", "code": "var(--green)", "caches": "#c9a3e6", "temp": "var(--red)"}
        out["segments"] = [{"name": c["title"], "size": c["size"], "pct": 100.0 * c["size"] / total, "color": colors.get(c["id"], "var(--gray)")}
                           for c in cats] + [
            {"name": "macOS, apps, everything else", "size": data.get("other", 0), "pct": 100.0 * data.get("other", 0) / total, "color": "#5a5044"},
            {"name": "Free", "size": snap.get("free", 0), "pct": 100.0 * snap.get("free", 0) / total, "color": "var(--panel)", "free": True}]
    return out


# ---------------------------------------------------------------- cleanups

def _transcript_sids():
    """Every session transcript on disk, by uuid. Raises when the transcripts
    directory cannot be listed."""
    if not os.path.isdir(catalog.PROJECTS):
        return set()
    out = set()
    for d in os.listdir(catalog.PROJECTS):                 # raises OSError when unlistable
        pd = os.path.join(catalog.PROJECTS, d)
        if not os.path.isdir(pd):
            continue
        for n in os.listdir(pd):
            if n.endswith(".jsonl") and catalog.UUID.match(n[:-6]):
                out.add(n[:-6])
    return out


def _fresh_catalog():
    """The catalog read right now, synchronously and completely, for a
    destructive cleanup. catalog.ensure() would start a background scan for
    an empty catalog and report it as still being read; catalog.scan() skips a
    transcript it cannot read, so the result is checked against the files on
    disk: any transcript missing from it refuses the cleanup. Runs under the
    catalog's lock, like its own inline scans, so two scans never write the
    cache at once."""
    try:
        expected = _transcript_sids()
    except OSError as ex:
        raise RuntimeError("could not list the session transcripts: %s" % str(ex)[:160])
    with catalog._lock:
        if catalog._state["scanning"]:
            raise RuntimeError("the session catalog is still being read; try again in a minute")
        try:
            cat = catalog.scan()
        except Exception as ex:
            raise RuntimeError("could not read the session catalog: %s" % str(ex)[:160])
    missing = expected - set(cat)
    if missing:
        raise RuntimeError("%d session transcript%s could not be read; nothing is removed until every session is known"
                           % (len(missing), "" if len(missing) == 1 else "s"))
    return cat


def run_action(id_, plan_id=None, run=_run, now=None):
    """Run one cleanup from the measurement the user confirmed (plan_id = its
    time; a newer measurement is refused so the plan can be read again),
    re-checking what it would remove. Returns {id, freed, output}; the disk is
    measured again afterwards, and every run is logged, failed ones too."""
    if id_ not in ACTIONS:
        raise KeyError("no such cleanup: %s" % id_)
    if _fixture():
        raise RuntimeError("fixture mode: nothing is removed")
    with _lock:
        data = _state["data"]                     # one snapshot: the plan check and the targets agree
    if plan_id is not None and (not data or abs(float(plan_id) - data["at"]) > 0.001):
        raise RuntimeError("the disk was measured again since you read this; look at the new list and confirm again")
    a = next((a for c in (data or {}).get("categories") or [] for a in c.get("actions") or [] if a["id"] == id_), None)
    if a is None:
        raise KeyError("no such cleanup in the last measurement: %s" % id_)
    now = now or time.time()
    before = free().get("free", 0)
    outputs, error = [], ""
    try:
        if id_ in ("docker-build", "docker-images", "npm", "brew", "pip"):
            r, err = run(a["argv"], timeout=900)
            if r is None:
                raise RuntimeError(err)
            outputs.append((r.stdout + r.stderr).strip()[-2000:])
            if r.returncode != 0:
                raise RuntimeError("%s exited %d: %s" % (a["cmd"], r.returncode, outputs[-1][-300:]))
        elif id_ == "claude-leftovers":
            from . import agents
            for t in a.get("targets") or []:
                # fresh for every target: a session may have started in a later
                # worktree while an earlier one was being removed
                cat_entries = _fresh_catalog()
                by_cwd = {}
                for e in cat_entries.values():
                    if e.get("cwd"):
                        by_cwd.setdefault(e["cwd"], []).append(e)
                live = agents.snapshot()
                st = worktree_state({"path": t["path"], "repo": t["repo"]}, by_cwd, live)
                if not st["removable"]:
                    outputs.append("kept %s: %s" % (t["path"], st["meta"]))
                    continue
                if st["tracked"]:                            # as git sees it now, not at measure time
                    r, err = run(["git", "-C", t["repo"], "worktree", "remove", t["path"]], timeout=120)
                    if r is None or r.returncode != 0:
                        outputs.append("could not remove %s: %s" % (t["path"], (r.stderr.strip() if r else err)[-200:]))
                        continue
                else:
                    try:
                        shutil.rmtree(t["path"])
                    except OSError as ex:
                        outputs.append("could not remove %s: %s" % (t["path"], str(ex)[-200:]))
                        continue
                outputs.append("removed " + t["path"])
        elif id_ == "temp-old":
            days = int(cfg().get("temp_days") or 3)
            for t in a.get("targets") or []:
                p = t["path"]
                if not os.path.lexists(p):
                    continue                                  # already gone
                recent = _newer_than(p, days, now)
                if recent:
                    outputs.append("kept %s: changed in the last %d days" % (p, days))
                    continue
                if recent is None:
                    outputs.append("kept %s: could not read its contents" % p)
                    continue
                holders = _open_by(p)
                if holders:
                    outputs.append("kept %s: open in %s" % (p, ", ".join(holders[:3])))
                    continue
                if holders is None:
                    outputs.append("kept %s: could not tell whether it is open" % p)
                    continue
                try:
                    if os.path.isdir(p) and not os.path.islink(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                    outputs.append("deleted " + p)
                except OSError as ex:
                    outputs.append("could not delete %s: %s" % (p, ex))
    except Exception as ex:
        error = "%s: %s" % (type(ex).__name__, str(ex)[:300])
        raise
    finally:
        freed = max(0, free().get("free", 0) - before)
        log.append({"op": "disk", "action": id_, "freed": freed, "error": error, "output": "\n".join(outputs)[-1000:]})
        if id_.startswith("docker-"):
            with _lock:                                       # the cached docker system df is wrong now
                _state["docker"], _state["docker_at"] = None, 0.0
        refresh_in_background()                               # the sizes changed, or may have
    return {"id": id_, "freed": freed, "output": "\n".join(outputs)[-3000:], "cmd": a["cmd"]}
