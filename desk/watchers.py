"""Watchers: the things a session armed to wake itself up later, so an idle
session that is parked on one shows as "Waiting on a watcher" instead of
"Done".

Two sources, both Claude Code internals rather than an API (seen in
2.1.278-2.1.332; `tools/probe_watchers.py` re-checks them):

* The transcript. scan.py calls `armed()`, `on_result()`, `released()` and
  `on_prompt()` from its record loop and keeps the result under the entry's
  "watchers". What each kind looks like there:
    watch    Bash; the tool_result's toolUseResult carries backgroundTaskId
             when the command runs on in the background (asked for with
             run_in_background, or moved there after its timeout: the text
             says "Command running in background with ID: <id>" or "moved to
             the background (ID: <id>)"). Every Bash call is staged; one whose
             result has no task id finished in the foreground and is dropped.
    monitor  Monitor; toolUseResult {taskId, timeoutMs, persistent}.
    agent    Agent with run_in_background; toolUseResult {agentId, ...}.
    wakeup   ScheduleWakeup {delaySeconds, reason, stop}: no process while it
             sleeps, so the transcript is the only source. Open until the
             next prompt (the wake is that prompt) or a stop.
    cron     CronCreate {cron, prompt, recurring}; the result gives {id,
             nextFireAt (ms), recurring, durable}. CronDelete {id}.
  Nothing counts until its tool_result arrives without is_error: a failed
  CronCreate scheduled nothing, a failed TaskStop stopped nothing. A watcher
  ends with a <task-notification> naming its <task-id> (a user record when
  the session was idle; a queue-operation record plus a queued_command
  attachment when it landed mid-turn), a TaskStop of that id, or a
  CronDelete of its id.

* The process table, for what the transcript cannot say: how long a
  background command has run, when a `sleep N` under it wakes, and scripts
  the session started with nohup or & (re-parented to launchd; they tell
  nobody when they end). Children of the session's claude process, less the
  MCP servers and shells that every session has.

`active()` joins the two for one session and decides which watchers are
stale: expired without a notice, a wakeup that never came, a watch on a PR
that is already merged or closed. Process-bound watchers armed before the
live process started belong to an earlier run of the session (Claude was
quit and the session resumed): they are gone, not parked.
"""
import collections
import datetime
import re
import subprocess
import threading
import time

from . import config

KINDS = {
    "watch": "Background command",
    "monitor": "Monitor",
    "agent": "Background agent",
    "wakeup": "Scheduled wakeup",
    "cron": "Scheduled run",
    "detached": "Detached script",
}
PROCESS_BOUND = ("watch", "monitor", "agent", "wakeup")

_NOTICE = re.compile(r"<task-notification>.*?<task-id>\s*([^<\s]+)\s*</task-id>(.*?)</task-notification>", re.S)
_STATUS = re.compile(r"<status>\s*([^<\s]+)\s*</status>")
# the Bash tool's own sentences, at a line start: a command whose output
# merely quotes them (a probe, a log) must not become a watcher
_BG_ID = re.compile(r"^(?:Command running in background with ID: ?|Command did not complete within its \d+s timeout "
                    r"and was moved to the background \(ID: ?)([A-Za-z0-9_-]{4,})", re.M)
_PR_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
# the forms a watcher command names a PR in, without a URL
_PR_WATCH = re.compile(r"[\w.-]+\s+watch\s+([\w.-]+/[\w.-]+)\s+(\d+)\b")
_GH_PR = re.compile(r"\bgh\s+pr\s+\w+\s+(\d+)\b.*?(?:-R|--repo)\s+([\w.-]+/[\w.-]+)")
_SID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_WRAP = re.compile(r"(/bin/)?(zsh|bash|sh)\b|sleep \d|\S*python")


def _epoch(iso):
    try:
        return datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _text(inp, *keys, limit=200):
    for k in keys:
        v = (inp or {}).get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:limit]
    return ""


# ---------------------------------------------------------------- transcript side

def armed(block, ts):
    """A tool_use block that may arm a watcher -> (key, watcher) or None. The
    key is the tool_use id until the result names the task. Nothing is
    active until `on_result` sees a successful result."""
    name, inp = block.get("name", ""), block.get("input") or {}
    if not isinstance(inp, dict):
        return None
    tid = block.get("id", "")
    base = {"ts": ts, "id": "", "tool_use_id": tid, "pending": True}
    if name == "Bash":
        return tid, dict(base, kind="watch", text=_text(inp, "description", "command"),
                         command=_text(inp, "command", limit=400))
    if name == "Monitor":
        return tid, dict(base, kind="monitor", text=_text(inp, "description", "command"),
                         command=_text(inp, "command", limit=400),
                         expires=(_epoch(ts) + float(inp.get("timeout_ms") or 0) / 1000.0) if inp.get("timeout_ms") else 0)
    if name == "Agent" and inp.get("run_in_background"):
        return tid, dict(base, kind="agent", text=_text(inp, "description", "prompt"))
    if name == "ScheduleWakeup":
        if inp.get("stop"):
            return tid, dict(base, kind="stop", id="", stops="wakeups")
        delay = float(inp.get("delaySeconds") or 0)
        return tid, dict(base, kind="wakeup", text=_text(inp, "reason", "prompt"),
                         wake=_epoch(ts) + max(60.0, min(3600.0, delay)) if delay else 0)
    if name == "CronCreate":
        return tid, dict(base, kind="cron", text=_text(inp, "prompt"),
                         cron=_text(inp, "cron", limit=60), recurring=bool(inp.get("recurring")))
    if name == "TaskStop":
        return tid, dict(base, kind="stop", id=str(inp.get("task_id") or ""))
    if name == "CronDelete":
        return tid, dict(base, kind="stop", id=str(inp.get("id") or inp.get("job_id") or ""))
    return None


def task_id(tool_use_result, text):
    """The task id a tool_result gave a background command, Monitor or agent."""
    r = tool_use_result if isinstance(tool_use_result, dict) else {}
    for k in ("backgroundTaskId", "taskId", "task_id", "agentId"):
        v = r.get(k)
        if isinstance(v, str) and v:
            return v
    if "stdout" in r:
        return ""                                     # a Bash result that names no task finished in the foreground
    m = _BG_ID.search(text or "")                     # no structured result (older builds): the tool's own sentence
    return m.group(1) if m else ""


def released(text):
    """Task ids a <task-notification> block ends: [(id, status)]."""
    out = []
    for m in _NOTICE.finditer(text or ""):
        st = _STATUS.search(m.group(2))
        out.append((m.group(1), st.group(1) if st else ""))
    return out


def _drop_id(ws, tid):
    for k in [k for k, w in ws.items() if k == tid or (w.get("id") == tid and not w.get("pending"))]:
        ws.pop(k, None)


def on_result(ws, tool_use_id, tool_use_result, text, is_error=False):
    """scan.py: the tool_result for a staged call. A successful result makes
    the watcher real (keyed by its task id) or applies the stop; an error
    result, or a Bash result without a task id, discards it."""
    w = ws.pop(tool_use_id, None)
    if w is None:
        return
    if is_error:
        return
    r = tool_use_result if isinstance(tool_use_result, dict) else {}
    kind = w["kind"]
    if kind == "stop":
        if w.get("stops") == "wakeups":
            for k in [k for k, w2 in ws.items() if w2.get("kind") == "wakeup"]:
                ws.pop(k, None)
        elif w.get("id"):
            _drop_id(ws, w["id"])
        return
    w["pending"] = False
    if kind == "wakeup":
        w["id"] = "wake:" + tool_use_id
    elif kind == "cron":
        # the result names the job (what CronDelete takes) and its first run;
        # a one-off fires once and deletes itself, a recurring one stays
        w["id"] = r["id"] if isinstance(r.get("id"), str) and r["id"] else "cron:" + tool_use_id
        if r.get("nextFireAt"):
            w["wake"] = float(r["nextFireAt"]) / 1000.0
        if "recurring" in r:
            w["recurring"] = bool(r["recurring"])
        w["durable"] = bool(r.get("durable"))
    else:
        tid = task_id(tool_use_result, text)
        if not tid:
            return                                # ran to completion in the foreground
        w["id"] = tid
        if kind == "monitor" and r.get("timeoutMs"):
            w["expires"] = _epoch(w["ts"]) + float(r["timeoutMs"]) / 1000.0
    ws[w["id"]] = w


def on_notice(ws, text):
    for tid, _status in released(text):
        _drop_id(ws, tid)


def on_prompt(ws):
    """A new prompt: the wakeup, when one was scheduled; and every staged call
    that never got its result is over."""
    for k in [k for k, w in ws.items() if w.get("kind") == "wakeup" or w.get("pending")]:
        ws.pop(k, None)


# ---------------------------------------------------------------- process side

_ps = {"at": 0.0, "procs": {}, "error": "", "lock": threading.Lock()}


_NOISE_PREFIXES = ("npm exec", "caffeinate")
_EVAL = re.compile(r"""eval (['"])(.*)\1 < /dev/null""", re.S)


def _etime_seconds(et):
    """ps elapsed time, [[dd-]hh:]mm:ss (or bare ss), in seconds."""
    day_part, sep, clock = et.strip().partition("-")
    if not sep:
        day_part, clock = "0", day_part
    try:
        total = int(day_part) * 86400
        for unit, value in zip((1, 60, 3600), reversed(clock.split(":"))):
            total += unit * int(value)
    except ValueError:
        return 0
    return total


def is_noise(cmd):
    """Helpers that run under every session (MCP servers, node, npm exec,
    caffeinate), never a watcher."""
    return "mcp" in cmd or cmd.startswith(_NOISE_PREFIXES) or bool(re.match(r"\S*node\s", cmd))


def unwrap(cmd):
    """The command the Bash tool ran, without its `eval '...' < /dev/null`
    wrapper and its shell quoting."""
    m = _EVAL.search(cmd)
    inner = m.group(2) if m else cmd
    return inner.replace("'\"'\"'", "'").replace("\\012", " ⏎ ").strip()


def readable(cmd, width=200):
    """The real command for display, cut to its last `width` characters."""
    c = unwrap(cmd)
    return ("…" + c[-width:]) if len(c) > width else c


def parse_ps(out):
    """`ps -eo pid=,ppid=,etime=,command=` -> pid -> (ppid, etime, command)."""
    procs = {}
    for row in out.splitlines():
        cols = row.split(None, 3)
        if len(cols) == 4 and cols[0].isdigit() and cols[1].isdigit():
            procs[int(cols[0])] = (int(cols[1]), cols[2], cols[3].strip())
    return procs


def process_table(max_age=None):
    """pid -> (ppid, etime, command), cached for [watchers] ps_seconds."""
    max_age = float(config.get("watchers").get("ps_seconds", 10)) if max_age is None else max_age
    with _ps["lock"]:
        if time.time() - _ps["at"] < max_age:
            return _ps["procs"]
        try:
            out = subprocess.run(["ps", "-eo", "pid=,ppid=,etime=,command="],
                                 capture_output=True, text=True, timeout=10, check=True).stdout
            _ps["procs"], _ps["error"] = parse_ps(out), ""
        except (OSError, subprocess.SubprocessError) as ex:
            _ps["error"] = "%s: %s" % (type(ex).__name__, str(ex)[:120])
        _ps["at"] = time.time()
        return _ps["procs"]


def ps_error():
    return _ps["error"]


def children(procs, pid, now=None):
    """The work a session's claude process has running, one item per root
    (a direct child that is a shell, a script or a sleep; never an MCP
    server), with its elapsed time, its command, and the wake time of the
    earliest `sleep N` anywhere under it."""
    now = now or time.time()
    kids = collections.defaultdict(list)
    for p, row in procs.items():
        kids[row[0]].append(p)
    out = []
    for root in sorted(kids.get(pid, [])):
        pp, et, cmd = procs[root]
        if is_noise(cmd) or not (_WRAP.match(cmd) or "/scratchpad/" in cmd):
            continue
        item = {"pid": root, "elapsed": _etime_seconds(et), "command": readable(cmd), "full": unwrap(cmd), "wake": 0, "procs": 0}
        stack = [root]                                 # the root itself may be the sleep
        while stack:
            k = stack.pop()
            stack += kids.get(k, [])
            item["procs"] += 1
            m = re.match(r"sleep (\d+)$", procs[k][2].strip())
            if m:
                wake = now + max(int(m[1]) - _etime_seconds(procs[k][1]), 0)
                item["wake"] = min(item["wake"], wake) if item["wake"] else wake
        out.append(item)
    return out


def detached(procs, sids):
    """sid -> processes tied to a session by its id on the command line but
    not under any session's process (nohup, &): nobody hears when they end."""
    out = {}
    live = set(sids)
    for p, (pp, et, cmd) in procs.items():
        if pp != 1 or is_noise(cmd) or "native-binary/claude" in cmd or re.search(r"(^|/)claude(\s|$)", cmd):
            continue
        if not re.match(r"(/bin/)?(bash|sh|zsh)\b|\S*python", cmd):
            continue
        for sid in _SID.findall(cmd):
            if sid in live:
                out.setdefault(sid, []).append({"pid": p, "elapsed": _etime_seconds(et), "command": readable(cmd), "full": unwrap(cmd)})
                break
    return out


# ---------------------------------------------------------------- the join

def pr_of(w):
    """The PR a watcher waits on, as owner/repo#N, or ""."""
    for s in (w.get("command") or "", w.get("text") or ""):
        m = _PR_URL.search(s)
        if m:
            return "%s/%s#%s" % (m.group(1), m.group(2), m.group(3))
    cmd = w.get("command") or ""
    m = _PR_WATCH.search(cmd)
    if m:
        return "%s#%s" % (m.group(1), m.group(2))
    m = _GH_PR.search(cmd)
    return "%s#%s" % (m.group(2), m.group(1)) if m else ""


def pr_links(dcat):
    """{pr url: [(sid, ts)]} for the PRs that open watchers wait on, so the
    tracker follows them even when no session opened them (then the merge
    or close is what makes the watcher stale)."""
    out = {}
    for e in dcat.values():
        for w in (e.get("watchers") or {}).values():
            if w.get("pending") or w.get("kind") != "watch":
                continue
            key = pr_of(w)
            if key:
                out.setdefault(pr_url(key), []).append((e["sid"], w.get("ts", "")))
    return out


def process_pr_links(procs, live, detached_by_sid=None, now=None):
    """{pr url: [(sid, iso)]} for PRs named only on a live session's process
    command lines (an unowned root, a detached script), dated by the
    process's start so the tracker keeps them."""
    now = now or time.time()
    out = {}
    if not procs:
        return out

    def iso(t):
        return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    for sid, lv in (live or {}).items():
        roots = children(procs, lv.get("pid"), now) if lv.get("pid") else []
        for c in roots + list((detached_by_sid or {}).get(sid) or []):
            key = pr_of({"command": c.get("full") or c["command"]})
            if key:
                out.setdefault(pr_url(key), []).append((sid, iso(now - c["elapsed"])))
    return out


def _owns(w, root_full):
    """Does a process root run this watcher's command? The root carries the
    Bash tool's wrapper around the exact command text, so the command's
    stored first line (whole, not a prefix: two commands can share one) is
    in it."""
    want = re.sub(r"\s+", " ", (w.get("command") or "")).strip()
    return bool(want) and want in re.sub(r"\s+", " ", root_full)


def _proc_item(c, kind, now):
    """A watcher made from a process alone (unowned root, detached script)."""
    return {"id": "pid:%d" % c["pid"], "kind": kind, "label": KINDS[kind], "text": "", "command": c["command"],
            "since": now - c["elapsed"], "wake": c.get("wake", 0), "expires": 0, "elapsed": c["elapsed"],
            "stale": "", "pr": pr_of({"command": c.get("full") or c["command"]})}


def any_stale(ws):
    """The popover's flag: at least one watcher needs attention."""
    return any(w.get("stale") for w in ws)


def active(d, now=None, procs=None, pid=None, prs=None, started=0, detached_procs=None):
    """The watchers an open session is parked on, from its scan entry and
    the process table, each with `stale` when it looks dead: expired without
    a notice, a wakeup time that passed without a prompt, a watch on a PR
    that is merged or closed. `started` is when the live claude process
    began: process-bound watchers armed before that are from an earlier run
    of the session and are gone. Only called for live sessions: a harness
    watcher dies with its process."""
    now = now or time.time()
    cfg = config.get("watchers")
    grace = float(cfg.get("stale_after_minutes", 5)) * 60
    prs = prs or {}
    out = []
    for w in (d or {}).get("watchers", {}).values():
        if w.get("pending") or w.get("kind") == "stop" or not w.get("id"):
            continue
        since = _epoch(w.get("ts"))
        if started and since and since < started and (w["kind"] in PROCESS_BOUND or (w["kind"] == "cron" and not w.get("durable"))):
            continue                                   # armed by a process that has since exited
        item = {"id": w["id"], "kind": w["kind"], "label": KINDS.get(w["kind"], w["kind"]), "text": w.get("text", ""),
                "command": w.get("command", ""), "since": since, "wake": 0, "expires": 0, "elapsed": 0,
                "stale": "", "pr": pr_of(w)}
        if w["kind"] == "wakeup":
            item["wake"] = w.get("wake") or 0
            if item["wake"] and now > item["wake"] + grace:
                item["stale"] = "its wake time passed %s ago and no prompt followed" % _dur(now - item["wake"])
        elif w["kind"] == "monitor":
            item["expires"] = w.get("expires") or 0
            if item["expires"] and now > item["expires"] + grace:
                item["stale"] = "expired %s ago without a notice" % _dur(now - item["expires"])
        elif w["kind"] == "cron":
            item["cron"] = w.get("cron", "")
            item["recurring"] = bool(w.get("recurring"))
            fired = (now > w["wake"] + 60) if w.get("wake") else _cron_passed(w.get("cron", ""), since, now)
            if not item["recurring"] and fired:
                continue                               # a one-off fires once and deletes itself
            if w.get("wake") and not fired:
                item["wake"] = w["wake"]
        elif w["kind"] == "agent":
            # A background agent's notice carries its agentId as the task id
            # (not always; some are lost with their session). None runs for
            # hours: an old one is gone, not parked.
            if now - since > float(cfg.get("agent_hours", 6)) * 3600:
                continue
        out.append(item)
    if procs is not None and pid:
        staged = [w for w in (d or {}).get("watchers", {}).values() if w.get("pending") and w.get("kind") in ("watch", "monitor")]
        for c in children(procs, pid, now):
            if any(_owns(w, c["full"]) for w in staged):
                continue                               # the foreground command still running: the session is busy, not parked
            owner = next((it for it in out if it["kind"] in ("watch", "monitor") and _owns(it, c["full"])), None)
            if owner is not None:                      # the process that runs this watcher: its sleep is the wake time
                owner["elapsed"] = c["elapsed"]
                if c["wake"] and not owner["wake"]:
                    owner["wake"] = c["wake"]
            else:                                      # nothing in the transcript claims it: show the process itself
                out.append(_proc_item(c, "watch", now))
    for c in detached_procs or []:
        out.append(_proc_item(c, "detached", now))
    for item in out:                                   # the PR check applies to every kind, process-only ones too
        if item["pr"] and (prs.get(item["pr"]) or {}).get("kind") in ("merged", "closed"):
            item["stale"] = "%s is already %s" % (item["pr"], prs[item["pr"]]["kind"])
    out.sort(key=lambda it: it["since"])
    return out


def pr_url(key):
    repo, n = key.rsplit("#", 1)
    return "https://github.com/%s/pull/%s" % (repo, n)


def _dur(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return "%ds" % seconds
    if seconds < 5400:
        return "%dm" % round(seconds / 60)
    if seconds < 172800:
        return "%.0fh" % (seconds / 3600)
    return "%dd" % round(seconds / 86400)


def _cron_passed(expr, armed_at, now):
    """A one-off cron `M H D Mo *` (what CronCreate writes for a single run;
    in local time, not UTC) has
    passed when its minute is behind `now`. Anything else: unknown, keep."""
    m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+\*\s*$", expr or "")
    if not m or not armed_at:
        return False
    minute, hour, day, month = (int(x) for x in m.groups())
    base = datetime.datetime.fromtimestamp(armed_at)          # local, like the cron
    for year in (base.year, base.year + 1):
        try:
            when = datetime.datetime(year, month, day, hour, minute)
        except ValueError:
            return False
        if when >= base - datetime.timedelta(hours=1):
            return now > when.timestamp() + 60
    return False
