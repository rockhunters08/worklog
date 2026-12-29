"""Restarting the server in place, and the code it runs.

The app and desk.sh reuse a desk server that is already running, so after a
pull or a merge the page can be talking to older code than the checkout. The
server hashes its modules and page at start and every 10 s after; when they
differ the sidebar offers Restart server, which re-executes the same command
(same pid, so the app still stops it on quit). Starting work and deciding to
restart take the same lock, so a reply cannot slip in between the busy check
and the exec; the spawn token and the old process's children are handed to
the new process in the environment.
"""
import contextlib
import hashlib
import os
import subprocess
import sys
import threading
import time

from . import agents
from . import auth
from . import config

PKG = config.PKG                       # the package: what the code hash covers

# The app and desk.sh reuse a desk server that is already running, so after a
# pull or a merge the page can be talking to older code than the checkout
# (a screen the old server lacks then reads as "not found"). The page shows a banner when the code on disk differs from
# what this process loaded, with a button that re-executes the server in place:
# same pid, so the app still stops it on quit.

STARTED = time.time()
_code = {"key": None, "digest": "", "sha": "", "checked": 0.0, "started": None}
_code_lock = threading.Lock()
# Starting work and deciding to restart take the same lock, so a reply cannot
# slip in between the busy check and the exec.
_gate = threading.Lock()
_restart = {"pending": False, "error": "", "merging": 0}       # merging: gh pr merge calls in flight
# The spawn token survives the restart, so every open desk and catalog page
# keeps working: the old process hands it to the new one in the environment,
# and the new one removes it before starting anything.
TOKEN_ENV = "WORKLOG_TOKEN"
# The old process's children (terminal shells, idle reply clients, a summary
# call in flight) become the new process's children; it reaps exactly those.
CHILDREN_ENV = "WORKLOG_CHILDREN"


def _code_files():
    """The package's modules and its page, relative to the package."""
    try:
        names = sorted(os.listdir(PKG))
    except OSError:
        return []
    return [n for n in names if n.endswith(".py")] + ["web/desk.html", "web/index.html"]


def _git_head():
    try:
        r = subprocess.run(["git", "-C", PKG, "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def code_state(now=None, every=10.0):
    """{"stale", "loaded", "on_disk"}: whether the modules and page beside
    server.py differ from the ones this process started with. Contents are
    hashed (a checkout that touches files without changing them is not an
    update), and only when a file's size or mtime moved."""
    now = now or time.time()
    with _code_lock:
        if now - _code["checked"] >= every or _code["started"] is None:
            _code["checked"] = now
            files = _code_files()
            key = []
            for n in files:
                try:
                    st = os.stat(os.path.join(PKG, n))
                except OSError:
                    continue
                key.append((n, st.st_size, st.st_mtime_ns))
            key = tuple(key)
            if key != _code["key"]:
                h = hashlib.sha256()
                for n, _, _ in key:
                    try:
                        with open(os.path.join(PKG, n), "rb") as f:
                            h.update(n.encode() + b"\0" + f.read() + b"\0")
                    except OSError:
                        pass
                _code["key"], _code["digest"] = key, h.hexdigest()
                _code["sha"] = _git_head()
                if _code["started"] is None:
                    _code["started"] = {"digest": _code["digest"], "sha": _code["sha"]}
        start = _code["started"]
        return {"stale": _code["digest"] != start["digest"], "loaded": start["sha"],
                "on_disk": _code["sha"], "started": STARTED, "pid": os.getpid()}


def _busy_reasons():
    """What a restart would cut short: a reply mid-turn or waiting on you, or a
    "start fresh" in progress. Jobs are read before runs: a start fresh
    publishes its new session's run before it marks itself done, so either the
    job is still running here or its run is in the snapshot below."""
    out = []
    if _restart["merging"]:               # counted under _gate, which restart() holds here
        out.append("a GitHub write is running")
    from . import sessions                # (sessions imports this module)
    if sessions.fresh_running():
        out.append("a start fresh is running")
    for r in agents.runs_public():
        if r["status"] in ("starting", "working", "waiting") or r["pending"]:
            out.append("a reply is %s in %s" % (r["status"], r["sid"][:8] or "a new session"))
    return out


def _adopt_token():
    """In the new process: keep the token the pages already hold."""
    tok = os.environ.pop(TOKEN_ENV, "")
    if tok:
        auth.TOKEN = tok


def _children(pid=None):
    """Pids whose parent is this process."""
    pid = pid or os.getpid()
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    kids = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1] == str(pid):
            kids.append(int(parts[0]))
    return kids


def _close_on_exec():
    """Every fd from 3 up closes on exec. Python's own are already
    non-inheritable (PEP 446), but pty.fork() hands back an inheritable master
    (measured on 3.11.11): without this a Worklog terminal's master would stay
    open in the new process with nobody reading it."""
    try:
        fds = [int(n) for n in os.listdir("/dev/fd") if n.isdigit()]
    except OSError:
        return
    for fd in fds:
        if fd >= 3:
            try:
                os.set_inheritable(fd, False)
            except OSError:
                pass                              # the listing's own fd, already gone


def _adopt_children(poll=1.0, limit=3600):
    """In the new process: reap the old process's children by pid as they end
    (never waitpid(-1), which would take statuses subprocess is waiting for)."""
    pids = {int(p) for p in os.environ.pop(CHILDREN_ENV, "").split(",") if p.strip().isdigit()}
    if not pids:
        return None

    def loop():
        end = time.time() + limit
        while pids and time.time() < end:
            for p in list(pids):
                try:
                    done, _ = os.waitpid(p, os.WNOHANG)
                except ChildProcessError:
                    done = p                      # not ours (any more)
                if done:
                    pids.discard(p)
            time.sleep(poll)
    t = threading.Thread(target=loop, daemon=True, name="desk-reap")
    t.start()
    return t


@contextlib.contextmanager
def _starting():
    """Around anything that starts a reply or a session: refused once a
    restart has been accepted."""
    with _gate:
        if _restart["pending"]:
            raise agents.Refused("the desk server is restarting; try again in a few seconds")
        yield


def _exec_self():
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    os.environ[TOKEN_ENV] = auth.TOKEN
    os.environ[CHILDREN_ENV] = ",".join(str(p) for p in _children())
    _close_on_exec()
    # sys.orig_argv keeps interpreter flags; sys.executable keeps the venv.
    # Sockets and pipes are not inherited (PEP 446), so the port is free again
    # and HTTPServer's SO_REUSEADDR lets the new process bind it at once.
    os.execv(sys.executable, [sys.executable] + list(sys.orig_argv[1:]))


def restart(delay=0.4, execv=None):
    """Re-execute this server on the code now on disk. Refused while something
    would be cut short; idle replies just reconnect on the next message. Once
    accepted, nothing new starts until the exec (see _starting)."""
    with _gate:
        if not _restart["pending"]:
            busy = _busy_reasons()
            if busy:
                raise agents.Refused("not now: %s" % "; ".join(busy))
            _restart["pending"], _restart["error"] = True, ""
            run = execv or _exec_self

            def later():
                time.sleep(delay)                 # let the answer reach the page first
                try:
                    run()
                except Exception as ex:           # exec failed: this process carries on
                    with _gate:
                        _restart["pending"], _restart["error"] = False, "%s: %s" % (type(ex).__name__, ex)
            threading.Thread(target=later, daemon=True, name="desk-restart").start()
    return {"restarting": True, "pid": os.getpid(), "started": STARTED}


def boot():
    """At server start: record the code this process loaded, keep the token
    and the children a restart handed over."""
    code_state()
    _adopt_token()
    _adopt_children()
