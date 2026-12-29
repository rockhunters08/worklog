"""Worklog: the state of every session, and acting on one.

What the list and the panel show (state rules in derive()),
replying through the Agent SDK, Start fresh, New session, and the pull request
glue. server.py routes the HTTP requests here.

"""
import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid as _uuid
from urllib.parse import parse_qs

from . import agents
from . import catalog
from . import config
from . import summarise
from . import digest
from . import disk
from . import scan
from . import setup
from . import log
from . import restart
from . import github
from . import health
from . import issues
from . import usage
from . import watchers


KINDS = {
    #            label                 needs  rank
    "permission": ("Needs permission", True, 0),
    "question": ("Has a question", True, 0),
    "input": ("Waiting on you", True, 0),
    "working": ("Working", False, 1),
    "waiting": ("Waiting on a watcher", False, 2),
    "review": ("Ready for review", False, 3),
    "others": ("Waiting on others", False, 4),
    "done": ("Done", False, 5),
}

# The catalog page rescans once a minute; the desk wants a session it
# just started to show up quickly. A rescan reads only appended bytes.
CATALOG_AGE = 10

_jobs = {}
_jobs_lock = threading.Lock()
_reaper = {"started": False}


# ---------------------------------------------------------------- helpers

def _ts(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def _short_path(p):
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p and p.startswith(home) else (p or "")


def _branch(b):
    """'HEAD' is what Claude Code records outside a branch (detached, or no repo)."""
    return "" if b in ("HEAD", "") else b


def repo_of(row, d):
    """'api', '.claude', ...: the directory the session last worked in."""
    cwd = (d or {}).get("cwd") or row.get("cwd") or ""
    code_root = catalog.CODE_ROOT
    if cwd and os.path.realpath(cwd) == os.path.realpath(code_root) and row.get("repos"):
        return row["repos"][0]
    return os.path.basename(cwd.rstrip("/")) or "?"


def name_of(row):
    """The catalog's order: your label, the summariser's, the /rename name, the AI title, the first prompt."""
    for k in ("label", "auto_label", "title", "ai_title"):
        if row.get(k):
            return row[k]
    fp = (row.get("first_prompt") or "").strip()
    return fp.splitlines()[0][:80] if fp else row["sid"][:8]


_SENT = re.compile(r"(?<=[.!?])\s+")
_MDLINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_EMPH = re.compile(r"(?<![\w*])[*_](?=[^\s*_])([^*_\n]*?[^\s*_])[*_](?![\w*])")
_URL = re.compile(r"https?://\S+")


def _plain(line):
    """A reply line without markdown links, URLs, emphasis or code ticks."""
    line = _MDLINK.sub(r"\1", line)
    line = _URL.sub("", line)
    line = line.replace("**", "").replace("__", "").replace("`", "")
    return _EMPH.sub(r"\1", line).strip()


def last_question(text):
    """The last sentence of a reply that asks something, else ''. Lines that
    are links (a Sources list, a citation) do not count."""
    tail = (text or "")[-700:]
    for raw in reversed([l.strip() for l in tail.splitlines() if l.strip()]):
        if raw.lstrip("-*0123456789. ").startswith("[") or raw.lower().startswith("sources"):
            continue
        line = _plain(raw)
        if "?" in line:
            parts = [p for p in _SENT.split(line) if "?" in p]
            q = (parts[-1] if parts else line).strip(" *_#>-:")
            if ":" in q[:40] and not q.endswith(":"):         # "Config: should I ...?"
                head, rest = q.split(":", 1)
                if len(head) < 40 and rest.strip():
                    q = rest.strip()
            return q[:160]
    return ""


def first_line(text, n=140):
    for line in (text or "").splitlines():
        line = line.strip(" *_#>-`")
        if len(line) > 3:
            return line[:n]
    return ""


def _pending_summary(p):
    if not p:
        return ""
    if p.get("tool") == "Bash":
        return p.get("why") or ("Wants to run %s" % p.get("text", ""))
    if p.get("tool") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        return "Wants to edit %s" % p.get("text", "")
    return "Wants to use %s: %s" % (p.get("tool"), p.get("text", ""))


# ---------------------------------------------------------------- state

def _activity(tail):
    """What a working session is doing: Claude's own description of the
    command when it gave one, else the tool and its argument; a thinking
    update (the model's summary of a long think) as it is."""
    if not tail:
        return "Working"
    t = tail[-1]
    if t.get("desc"):
        return t["desc"]
    if t.get("tool") == "Thinking":
        return t.get("text", "") or "Thinking"
    return "%s %s" % (t.get("tool", ""), t.get("text", ""))


def _run_activity(run):
    """The same for a reply of ours, from its events: the latest tool call or
    thinking update of the current turn, whichever came last (a reused run
    keeps the earlier turns' events; its "you" event starts the turn)."""
    last = None
    for e in reversed(run.events):
        if e["type"] == "you":
            break
        if e["type"] == "tool" or (e["type"] == "thinking" and e.get("text")):
            last = e
            break
    if last is None:
        return "Thinking"
    if last["type"] == "thinking":
        return last["text"]
    return _activity([{"tool": last["tool"], "text": last["text"], "desc": last.get("desc", "")}])


def pr_line(rec):
    """'api#12 · 6/6 checks · approved · 2 comments' for a tracked PR."""
    key = rec.get("key", "")
    short = catalog.short_pr(rec.get("url", "")) if rec.get("url") else key
    kind = rec.get("kind", "")
    if kind in ("merged", "closed"):
        return "%s %s" % (short, kind)
    parts = [short]
    c = rec.get("checks") or {}
    if c.get("total"):
        parts.append("%d/%d checks" % (c["passed"], c["total"]) if not c.get("failed")
                     else "%d failing" % c["failed"])
    rv = (rec.get("reviews") or {}).get("decision")
    parts.append({"approved": "approved", "changes": "changes requested", "commented": "commented"}.get(rv, "no review yet"))
    open_threads = [t for t in rec.get("threads") or [] if not t.get("resolved")]
    if open_threads:
        parts.append("%d open comment%s" % (len(open_threads), "" if len(open_threads) == 1 else "s"))
    return " · ".join(parts)


def _latest_pr(d, prs):
    """The tracked record of the PR this session linked last, once its state is
    known. An older PR never stands in for it: a merged earlier PR would make
    the session Done while its new PR still waits for review."""
    links = (d or {}).get("prs") or []
    if not links:
        return None
    rec = prs.get(github.key_of(links[-1].get("url", "")))
    return rec if rec and rec.get("kind") else None


def watcher_line(ws):
    """One line for a session parked on watchers: the first live one, or
    why the only ones left look stale."""
    live_ = [w for w in ws if not w["stale"]]
    w = (live_ or ws)[0]
    what = w["label"] + (": " + w["text"] if w["text"] else "")
    if not live_:
        return "Watcher looks stale: %s (%s)" % (what, w["stale"])
    more = " (+%d more)" % (len(ws) - 1) if len(ws) > 1 else ""
    return what + more


def derive(row, d, live, run, dg, done_at, prs=None, ws=None):
    """(kind, summary, since) for one session."""
    d = d or {}
    dg = dg or {}
    prs = prs or {}
    pend = d.get("pending")
    if run is not None and run.client is not None:
        for p in list(run.pending.values()):
            if p["kind"] == "question":
                qs = (p["input"] or {}).get("questions") or [{}]
                return "question", qs[0].get("question", ""), run.last_activity
            return "permission", _pending_summary({"tool": p["tool"], "text": scan.tool_text(p["tool"], p["input"]),
                                                   "why": (p["input"] or {}).get("description", "")}), run.last_activity
        if run.status in ("working", "starting"):
            return "working", _run_activity(run), run.last_activity
    if live:
        since = live.get("statusSince") or _ts(d.get("last_ts"))
        if live["status"] == "waiting":
            if pend and pend.get("tool") == "AskUserQuestion":
                qs = pend.get("questions") or [{}]
                return "question", qs[0].get("question", ""), since
            wf = live.get("waitingFor") or ""
            if wf == "permission prompt":
                return "permission", _pending_summary(pend) or "Waiting for a permission prompt in %s" % live["where"], since
            if wf == "input needed":
                return "question", "Waiting for input in %s" % live["where"], since
            return "input", "A %s is open in %s" % (wf or "dialog", live["where"]), since
        if live["status"] == "busy":
            return "working", _activity((d.get("tail") or [])[-1:]), _ts(d.get("last_user_ts")) or since
    last_ts = _ts(d.get("last_ts") or row.get("last"))
    if done_at:
        return "done", dg.get("waiting") or row.get("outcome") or first_line(d.get("last_text")), last_ts
    # Open, idle, and armed to wake itself (a background command, a Monitor,
    # a scheduled wakeup): parked, not finished. The watchers die with the
    # process, so only an open session can be waiting on one.
    if live and ws:
        return "waiting", watcher_line(ws), min(w["since"] for w in ws) or last_ts
    if pend and pend.get("tool") == "AskUserQuestion" and not live:
        qs = pend.get("questions") or [{}]
        return "input", "Asked: %s" % qs[0].get("question", ""), last_ts
    latest = _latest_pr(d, prs)
    fresh = dg and dg.get("at") and dg.get("at") == d.get("last_assistant_ts")
    if fresh:
        k = {"you": "input", "review": "review", "others": "others", "nothing": "done"}.get(dg.get("needs"), "")
        if k == "review" and latest and latest["kind"] in ("merged", "closed"):
            return "done", pr_line(latest), last_ts         # the summary predates the merge
        if k == "review" and latest:
            return "review", pr_line(latest), last_ts
        if k:
            return k, dg.get("waiting", ""), last_ts
    # no current summary: heuristics over the transcript
    links = d.get("prs") or []
    if links and links[-1].get("ts", "") >= (d.get("last_user_ts") or ""):
        if latest and latest["kind"] in ("merged", "closed"):
            return "done", pr_line(latest), last_ts
        if latest:
            return "review", pr_line(latest), _ts(links[-1].get("ts"))
        return "review", dg.get("waiting") or "PR %s is open" % catalog.short_pr(links[-1]["url"]), _ts(links[-1].get("ts"))
    q = last_question(d.get("last_text"))
    if q:
        return "input", q, last_ts
    # Idle with no question and no PR: most likely finished. Claude Code calls
    # every idle session "waiting for your input", but listing them all as
    # needing you hides the few that do.
    return "done", dg.get("waiting") or row.get("outcome") or first_line(d.get("last_text")) \
        or ("Idle in %s" % live["where"] if live else ""), last_ts


# ---------------------------------------------------------------- the list

def _scope(row, d, live, run, dd, now, recent):
    if live or (run is not None and run.client is not None):
        return "open"
    last = _ts((d or {}).get("last_ts") or row.get("last"))
    if now - last < recent:
        return "recent"
    if row["sid"] in dd["assign"] and row["sid"] not in dd["done"]:
        return "recent"
    return "older"


def build(q=""):
    """Everything the list needs, slim. Also schedules digests and logs health."""
    return _collect(q)[0]


def _collect(q=""):
    """(the list payload, the data it was built from) so the Digest reuses one pass."""
    _start_background()
    cat, scanning = catalog.ensure(max_age=CATALOG_AGE)
    meta = log.session_meta()
    rows = catalog.rows(cat, meta, {}, q)
    summarise.schedule_catalog(cat, meta, scanning)      # the catalog's own summaries ([enrich] auto)
    dcat, dscanning = scan.ensure()
    live = agents.snapshot()
    dd = log.desk_data()
    desk_cfg = config.get("desk")
    now = time.time()
    recent = float(desk_cfg.get("recent_days", 3)) * 86400
    tracker = github.tracker()
    procs = None if agents._demo() else watchers.process_table()
    detached = watchers.detached(procs, live) if procs else {}
    tracker.track(all_pr_links(dcat, live, procs, detached))
    prs = {r["key"]: r for r in tracker.all()}
    out, to_digest, to_log = [], [], []
    for r in rows:
        sid = r["sid"]
        d = dcat.get(sid) or {}
        lv = live.get(sid)
        run = agents.run_for(sid)
        dg = dd["digest"].get(sid) or {}
        scope = _scope(r, d, lv, run, dd, now, recent)
        if r.get("tiny") and scope == "older" and not q:
            continue
        ws = watchers.active(d, now, procs, lv.get("pid"), prs, (lv.get("startedAt") or 0) / 1000.0,
                             detached.get(sid)) if lv else []
        kind, summary, since = derive(r, d, lv, run, dg, dd["done"].get(sid), prs, ws)
        h = health.compute(d, dg) if d else None
        label, needs, rank = KINDS[kind]
        links = d.get("prs") or [{"url": u, "ts": ""} for u in r.get("prs", [])]
        out.append({
            "sid": sid, "short": sid[:6], "name": name_of(r), "kind": kind, "state": label,
            "needs": needs, "rank": rank, "summary": summary, "since": since,
            "last": d.get("last_ts") or r.get("last", ""), "created": r.get("created", ""),
            "month": (d.get("last_ts") or r.get("last") or "")[:7],
            "repo": repo_of(r, d), "branch": _branch(d.get("branch") or r.get("branch", "")),
            "prs": len(links), "labels": r.get("tags", []), "people": r.get("people", []),
            "group": dd["assign"].get(sid, ""), "scope": scope, "open_in": (lv or {}).get("where", ""),
            "health": {k: h[k] for k in ("level", "label", "reasons", "context_pct")} if h else None,
            "tokens": h["tokens"] if h else 0, "snippet": r.get("snippet", ""), "tiny": bool(r.get("tiny")),
            "next": dd["next"].get(sid, ""), "prev": dd["prev"].get(sid, ""),
            "run": run.id if run is not None and run.client is not None else "",
            "watchers": [{k: w[k] for k in ("id", "kind", "label", "text", "since", "wake", "expires", "stale")} for w in ws],
        })
        if d and scope in ("open", "recent"):
            busy = (lv or {}).get("status") == "busy" or (run is not None and run.status == "working")
            if not busy and d.get("last_assistant_ts") and dg.get("at") != d.get("last_assistant_ts") \
                    and sid not in dd["done"]:
                r["_prompts"] = (cat.get(sid) or {}).get("prompts", [])[:3]
                to_digest.append((sid, d["last_assistant_ts"], summarise.digest_text(r, d)))
            if h:
                to_log.append({"sid": sid, "health": h, "first_ts": d.get("first_ts"),
                               "last_ts": d.get("last_ts"), "alive": bool(lv)})
    if to_digest:
        summarise.schedule(to_digest)
    if to_log:
        try:
            health.log_daily(to_log)
        except OSError:
            pass
    runs = agents.runs_public()
    ctx = {"dcat": dcat, "prs": prs, "dd": dd, "runs": runs, "fresh_jobs": _fresh_jobs(),
           "setup": setup.summary()}                  # the Digest's MCP heads-up; no measurement is started here
    payload = {"items": out, "groups": dd["groups"], "q": q,
               "scanning": scanning or dscanning, "scan": catalog.status(), "desk_scan": scan.status(),
               "live": agents.source_status(), "enrich": summarise.status(),
               "sdk": agents.sdk_version(), "recent_days": desk_cfg.get("recent_days", 3),
               "runs": runs, "now": now, "server": restart.code_state(now),
               "prs_open": sum(1 for r in prs.values() if r.get("kind") not in (None, "merged", "closed"))}
    payload["disk_free"] = disk.free_for_nav()
    payload["setup"] = setup.summary()
    if issues.enabled():
        try:
            issues.due_refresh(now)
            payload["issues"] = {"enabled": True, "total": (issues._load().get("data") or {}).get("issues") and
                                 len(issues._load()["data"]["issues"]) or 0}
        except Exception as ex:                   # the list must not depend on the issues read
            payload["issues"] = {"enabled": True, "total": 0, "error": str(ex)[:200]}
    else:
        payload["issues"] = {"enabled": False, "total": 0}
    if not q:                                     # the nav badge: unseen items since you left
        try:
            dg_ = digest.compose(out, ctx, "away", now, with_jobs=False)
            payload["digest_new"], payload["visit"] = dg_["total"], dg_["visit"]
        except Exception as ex:                   # the list must not depend on the digest
            payload["digest_new"], payload["digest_error"] = 0, "%s: %s" % (type(ex).__name__, str(ex)[:200])
    return payload, ctx


def disk_low(free_bytes, total_bytes, cfg=None):
    """The Digest's rule: low under [digest] disk_free_pct, or under disk_free_gb."""
    cfg = cfg or config.get("digest")
    pct = float(cfg["disk_free_pct"]) if cfg.get("disk_free_pct") is not None else 10.0
    gb_ = float(cfg["disk_free_gb"]) if cfg.get("disk_free_gb") is not None else 20.0
    if not total_bytes:
        return False
    return 100.0 * free_bytes / total_bytes < pct or free_bytes < gb_ * 1e9


def popover():
    """What the menu-bar popover and the tray show: the sessions that need
    you (with the request a desk-driven run is waiting on, so it can be
    answered in place), PRs ready to merge, working sessions, the plan meters,
    free disk, and the Digest's unseen count."""
    payload = build()
    items = payload["items"]
    needs = []
    for it in sorted((i for i in items if i["needs"] and i["scope"] != "older"), key=lambda i: -(i.get("since") or 0)):
        run = agents.run_for(it["sid"])
        pend = None
        if run is not None and run.client is not None and run.pending:
            req, p = next(iter(run.pending.items()))
            pend = dict(scan._pending_from({"id": req, "name": p["tool"], "input": p["input"]}, ""), req=req, run=run.id)
        needs.append({"sid": it["sid"], "name": it["name"], "kind": it["kind"], "state": it["state"],
                      "summary": it["summary"], "since": it.get("since") or 0, "open_in": it.get("open_in", ""),
                      "pending": pend, "run": it.get("run", "")})
    ready = []
    for r in github.tracker().all():
        if r.get("kind") != "ready":
            continue
        p = r.get("pull") or {}
        owner, repo, n = github.parse_key(r["key"])
        c = r.get("checks") or {}
        rv = (r.get("reviews") or {}).get("decision", "none")
        open_threads = sum(1 for t in r.get("threads") or [] if not t.get("resolved"))
        line = " · ".join(x for x in ("%d/%d checks" % (c.get("passed", 0), c.get("total", 0)) if c.get("total") else "no checks",
                                      {"approved": "approved", "changes": "changes requested", "commented": "commented"}.get(rv, "review required"),
                                      "%d open comment%s" % (open_threads, "" if open_threads == 1 else "s") if open_threads else "") if x)
        ready.append({"key": r["key"], "repo": "%s/%s" % (owner, repo), "n": n, "title": p.get("title", ""), "line": line,
                      "head_sha": p.get("head_sha", ""), "url": p.get("url", ""), "at": _ts(p.get("updated_at"))})
    ready.sort(key=lambda r: -r["at"])
    working = [{"sid": i["sid"], "name": i["name"], "summary": i["summary"]} for i in items if i["kind"] == "working"]
    waiting = [{"sid": i["sid"], "name": i["name"], "summary": i["summary"], "watchers": i.get("watchers") or [],
                "stale": watchers.any_stale(i.get("watchers") or [])} for i in items if i["kind"] == "waiting"]
    u = usage.current()
    if disk._fixture():                           # demo and tests: the saved measurement's disk
        fr, total = disk.free_for_nav(), (disk.free().get("total") or 0)
        dk = {"free": fr, "total": total, "low": disk_low(fr, total), "path": ""}
    else:                                         # the Digest's reading: [digest] disk_path and both thresholds
        ds = digest.disk_state()
        dk = {"free": ds.get("free", 0), "total": ds.get("total", 0), "low": bool(ds.get("low")), "path": ds.get("path", ""),
              "error": ds.get("error", "")}
    return {"needs": needs[:8], "needs_total": len(needs), "needs_ids": [n["sid"] for n in needs],
            "ready": ready[:4], "ready_total": len(ready), "ready_ids": [r["key"] for r in ready],   # whole sets: the app diffs these
            "working": working[:6],
            "waiting": waiting[:6], "waiting_total": len(waiting),
            "usage": {"bars": u.get("bars", []), "link": u.get("link", ""), "stale": bool(u.get("stale")),
                      "error": u.get("error", ""), "read_at": u.get("read_at", 0), "loading": bool(u.get("loading"))},
            "disk": dk,
            "digest_new": payload.get("digest_new", 0), "now": payload["now"]}


def _fresh_jobs():
    with _jobs_lock:
        return [{"id": j["id"], "sid": j.get("sid", ""), "state": j.get("state"), "error": j.get("error", ""),
                 "at": (j.get("log") or [{}])[-1].get("at", 0)} for j in _jobs.values()]


def digest_view(rng="away"):
    payload, ctx = _collect("")
    out = digest.compose(payload["items"], ctx, rng, payload["now"])
    out["scanning"] = bool(payload["scanning"])   # sessions not all read yet: the page asks again soon
    return out


# ---------------------------------------------------------------- one session

def detail(sid):
    cat, _ = catalog.ensure(max_age=CATALOG_AGE)
    e = cat.get(sid)
    if not e:
        return None
    meta = log.session_meta()
    row = catalog.rows({sid: e}, meta, {})[0]
    dcat, _ = scan.ensure()
    d = dcat.get(sid) or {}
    live = agents.snapshot()
    lv = live.get(sid)
    run = agents.run_for(sid)
    dd = log.desk_data()
    dg = dd["digest"].get(sid) or {}
    prs = {r["key"]: r for r in github.tracker().all()}
    procs = None if agents._demo() else watchers.process_table()
    ws = watchers.active(d, time.time(), procs, lv.get("pid"), prs, (lv.get("startedAt") or 0) / 1000.0,
                         (watchers.detached(procs, [sid]) if procs else {}).get(sid)) if lv else []
    kind, summary, since = derive(row, d, lv, run, dg, dd["done"].get(sid), prs, ws)
    h = health.compute(d, dg) if d else None
    cdef = claude_defaults(e, model_for(sid, dd)["model"])      # the effort default is for the model a reply would use
    where = agents.conflict(sid, live)
    pend = d.get("pending")
    if run is not None and run.pending:
        req, p = next(iter(run.pending.items()))
        pend = dict(scan._pending_from({"id": req, "name": p["tool"], "input": p["input"]}, ""),
                    req=req, run=run.id, can_always=bool(p.get("suggestions")))
    labels_all = sorted({t for m in meta.values() for t in m.get("tags", [])})
    return {
        "sid": sid, "short": sid[:6], "name": name_of(row), "kind": kind, "state": KINDS[kind][0],
        "needs": KINDS[kind][1], "summary": summary, "since": since,
        "created": d.get("first_ts") or row.get("created", ""), "last": d.get("last_ts") or row.get("last", ""),
        "repo": repo_of(row, d), "branch": _branch(d.get("branch") or row.get("branch", "")),
        "cwd": _short_path(d.get("cwd") or row.get("cwd", "")), "start_cwd": _short_path(row.get("cwd", "")),
        "group": dd["assign"].get(sid, ""), "groups": dd["groups"], "done": bool(dd["done"].get(sid)),
        "labels": row.get("tags", []), "labels_all": labels_all, "auto_tags": row.get("auto_tags", []),
        "people": row.get("people", []),
        "prs": [dict(p, key=github.key_of(p["url"]), kind=(prs.get(github.key_of(p["url"])) or {}).get("kind", ""),
                     line=pr_line(prs[github.key_of(p["url"])]) if github.key_of(p["url"]) in prs else "")
                for p in (d.get("prs") or [{"url": u, "ts": ""} for u in row.get("prs", [])])],
        "pending": pend, "tail": list(reversed(d.get("tail") or [])), "last_text": (d.get("last_text") or "")[-1800:],
        "watchers": ws, "ps_error": watchers.ps_error() if lv else "",
        "summary_ai": row.get("summary_ai", ""), "outcome": row.get("outcome", ""),
        "first_prompt": (row.get("first_prompt") or "")[:600],
        "digest": dg, "health": h, "open_in": where, "live": lv,
        "resume_cmd": row.get("resume_uuid_cmd") or row.get("resume_cmd", ""), "resume_error": row.get("resume_error", ""),
        "account": row.get("account", ""),
        "run": run.public() if run is not None else None,
        "next": dd["next"].get(sid, ""), "prev": dd["prev"].get(sid, ""), "handoff": dd["handoff"].get(sid, ""),
        "can_reply": agents.sdk_available() and not where and not row.get("resume_error"),
        "sdk": agents.sdk_available(),
        "perm": dd["perm"].get(sid, ""), "perm_default": perm_for("", dd), "perm_modes": agents.MODES,
        "model": dd["model"].get(sid) or {}, "model_default": agents.default_model(), "claude_default": cdef,
        "model_choices": model_choices(cdef, (h or {}).get("model", "")), "efforts": agents.EFFORTS,
        "model_label": model_label((h or {}).get("model", "")),
    }


# ---------------------------------------------------------------- actions

def _account_env(e):
    """Env for driving a session under the login it ran with.

    catalog.config_env gives the stock ~/.claude login as CLAUDE_CONFIG_DIR="",
    but an empty value breaks --resume ("No conversation found" on
    2.1.228 and 2.1.332). The SDK can only add variables, not
    unset them, so for the stock login it must already be unset here."""
    env = catalog.config_env(catalog.config_dir_for(catalog.account_of(e)))
    if env.get("CLAUDE_CONFIG_DIR") == "":
        if "CLAUDE_CONFIG_DIR" in os.environ:
            if os.environ["CLAUDE_CONFIG_DIR"] == "":
                # exported but empty means the stock login too; children would
                # inherit the empty value, which breaks --resume, so drop it
                del os.environ["CLAUDE_CONFIG_DIR"]
            else:
                raise agents.Refused("Worklog was started with CLAUDE_CONFIG_DIR=%s; start it from a shell "
                                     "without it to reply to sessions of the default login"
                                     % os.environ["CLAUDE_CONFIG_DIR"])
        return {}
    return env


def _entry(sid):
    if not catalog.UUID.match(sid or ""):
        raise ValueError("sid must be a session uuid")
    cat, _ = catalog.ensure(max_age=CATALOG_AGE)
    e = cat.get(sid)
    if not e:
        raise KeyError("no such session")
    return e


def perm_for(sid, dd=None):
    """The permission mode a reply to this session runs with: its own setting,
    else [desk] permission_mode (auto unless the config says otherwise). A
    setting that is not an offered mode means ask. (A fork's inherited
    choice is saved under its own id when it gets one, so clearing it means
    the default, like any other session.)"""
    dd = dd or log.desk_data()
    mode = dd["perm"].get(sid)
    if not mode:
        return agents.default_mode()
    return mode if mode in agents.MODES else "default"


def model_for(sid, dd=None):
    """The model and effort a reply to this session runs with: its own
    setting, else [desk] model / effort, "" meaning Claude Code's own."""
    dd = dd or log.desk_data()
    own, base = dd["model"].get(sid) or {}, agents.default_model()
    model, effort = str(own.get("model") or ""), str(own.get("effort") or "")
    return {"model": model if agents.MODEL_RE.fullmatch(model) else base["model"],       # not an id: the default
            "effort": effort if effort in agents.EFFORTS else base["effort"]}


def model_label(mid):
    """claude-opus-5-5 -> Opus 5.5, claude-fable-5-1[1m] -> Fable 5.1 (1M),
    claude-haiku-4-5-20251001 -> Haiku 4.5 (20251001); an alias or anything
    else is shown as is."""
    mid = (mid or "").strip()
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?(?:-(\d{8}))?(\[(\w+)\])?", mid)
    if not m:
        return mid
    out = m.group(1).capitalize() + " " + m.group(2) + ("." + m.group(3) if m.group(3) else "")
    if m.group(4):
        out += " (%s)" % m.group(4)
    if m.group(6):
        out += " (%s)" % m.group(6).upper()
    return out


MODEL_ALIASES = (("fable", "Fable (latest)"), ("opus", "Opus (latest)"), ("sonnet", "Sonnet (latest)"), ("haiku", "Haiku (latest)"))


def _settings_json(path):
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return {}
    return s if isinstance(s, dict) else {}


def claude_defaults(e=None, model=""):
    """What Claude Code itself runs with for this session when the desk sends
    no model or effort: the `model`, `effortLevel` and `modelSettings` of its
    settings, read the way a reply sees them (the SDK keeps the user, project
    and local setting sources): the login's settings.json, then the reply
    directory's .claude/settings.json, then its .claude/settings.local.json,
    later ones winning key by key (modelSettings merged per model). The
    effort is the one for `model` (the model the reply would use; its own
    modelSettings entry first, then the global effortLevel); without `model`,
    for the settings' model. "" means Claude Code's built-in default. Not
    read: managed (enterprise) settings and ANTHROPIC_MODEL in the environment."""
    e = e or {}
    try:
        d = catalog.config_dir_for(catalog.account_of(e))
    except catalog.AccountError:
        d = catalog.CFG["paths"]["claude_dir"]
    files = [os.path.join(d, "settings.json")]
    if e.get("cwd"):
        files += [os.path.join(e["cwd"], ".claude", "settings.json"), os.path.join(e["cwd"], ".claude", "settings.local.json")]
    s, per_model = {}, {}
    for path in files:
        layer = _settings_json(path)
        for k in ("model", "effortLevel"):
            if layer.get(k):
                s[k] = layer[k]
        if isinstance(layer.get("modelSettings"), dict):
            for k, v in layer["modelSettings"].items():
                if isinstance(v, dict):
                    per_model[str(k)] = dict(per_model.get(str(k), {}), **v)
    login = str(s.get("model") or "")
    for_model = model or login                         # an alias has no modelSettings entry: the global level then
    per = per_model.get(for_model) if isinstance(per_model.get(for_model), dict) else {}
    effort = str(per.get("effortLevel") or s.get("effortLevel") or "")
    return {"model": login if agents.MODEL_RE.fullmatch(login) else "", "effort": effort if effort in agents.EFFORTS else "",
            "models": sorted(k for k in per_model if agents.MODEL_RE.fullmatch(str(k)))}


def model_choices(claude, current=""):
    """What the panel's Model select offers: Claude Code's setting, the ids in
    its modelSettings, [desk] models, the session's current model, then the
    aliases. Labels from model_label."""
    ids = []
    for m in [claude.get("model", "")] + list(claude.get("models") or []) \
            + [str(x) for x in (config.get("desk").get("models") or [])] + [current or ""]:
        if m and agents.MODEL_RE.fullmatch(m) and m not in ids:
            ids.append(m)
    return [{"id": m, "label": model_label(m)} for m in ids] + [{"id": a, "label": lb} for a, lb in MODEL_ALIASES]


_perm_locks, _perm_locks_lock = {}, threading.Lock()


def _perm_lock(sid):
    """One lock per session: a mode change (read, save, switch, roll back) and
    a reply's start never interleave, so what is saved is what runs."""
    with _perm_locks_lock:
        return _perm_locks.setdefault(sid, threading.Lock())


def _inherit_perm(run, old_sid):
    """agents' hook when a fork gets its own session id: the explicit choice
    the fork was started with (snapshotted by reply(), not the origin's
    current one, which may have changed meanwhile) is saved under the new
    id, so the panel, the live run and the next reply agree."""
    if not run.fork or not old_sid:
        return
    mode = getattr(run, "saved_mode", "") or ""
    if mode and not log.desk_data()["perm"].get(run.sid):
        log.set_perm(run.sid, mode)
    saved = getattr(run, "saved_model", None) or {}
    if (saved.get("model") or saved.get("effort")) and not log.desk_data()["model"].get(run.sid):
        log.set_model(run.sid, saved.get("model", ""), saved.get("effort", ""))


agents.on_new_sid = _inherit_perm


def set_perm(body):
    """Record a session's approval mode and apply it to its running reply, if any."""
    sid, mode = body.get("sid", ""), body.get("mode") or ""
    if not isinstance(mode, str):
        return {"ok": False, "error": "mode must be a string"}
    mode = mode.strip()
    _entry(sid)
    if mode and mode not in agents.MODES:
        return {"ok": False, "error": "unknown permission mode %r" % (mode,)}
    with _perm_lock(sid):
        previous = log.desk_data()["perm"].get(sid, "")
        log.set_perm(sid, mode)
        effective = perm_for(sid)
        run = agents.run_for(sid)
        if run is None or run.status == "closed":
            return {"ok": True, "mode": effective, "applied": False}
        try:
            agents.set_permission_mode(run.id, effective)      # a run still connecting takes it for its options
        except agents.Refused as ex:
            log.set_perm(sid, previous)                        # the saved choice must be the live one
            return {"ok": False, "mode": perm_for(sid), "applied": False, "error": str(ex)}
        return {"ok": True, "mode": effective, "applied": True}


def set_model(body):
    """Record a session's model and effort. The model switches a running reply
    now; an effort change applies when its next reply starts (the SDK has no
    live switch for effort, so agents.start replaces the idle client then)."""
    sid = body.get("sid", "")
    model, effort = body.get("model") or "", body.get("effort") or ""
    if not isinstance(model, str) or not isinstance(effort, str):
        return {"ok": False, "error": "model and effort must be strings"}
    model, effort = model.strip(), effort.strip()
    _entry(sid)
    if model and not agents.MODEL_RE.fullmatch(model):
        return {"ok": False, "error": "not a model id: %r" % (model,)}
    if effort and effort not in agents.EFFORTS:
        return {"ok": False, "error": "unknown effort %r" % (effort,)}
    with _perm_lock(sid):
        previous = dict(log.desk_data()["model"].get(sid) or {})
        log.set_model(sid, model, effort)
        effective = model_for(sid)
        run = agents.run_for(sid)
        if run is None or run.status == "closed":
            return dict(effective, ok=True, applied=False, effort_next=False)
        try:
            agents.set_model(run.id, effective["model"])     # a run still connecting takes it for its options
        except agents.Refused as ex:
            log.set_model(sid, previous.get("model", ""), previous.get("effort", ""))   # the saved choice must be the live one
            return dict(model_for(sid), ok=False, applied=False, effort_next=False, error=str(ex))
        return dict(effective, ok=True, applied=True, effort_next=run.effort != effective["effort"])


def reply(body):
    """agents.start reuses an idle reply of ours, or reserves the session for a new one."""
    sid, text = body.get("sid", ""), (body.get("text") or "").strip()
    e = _entry(sid)
    with _perm_lock(sid):                                      # not while its approvals are being changed
        dd = log.desk_data()
        mf = model_for(sid, dd)
        return agents.start(sid, text, e.get("cwd") or catalog.CODE_ROOT, fork=bool(body.get("fork")),
                            permission_mode=perm_for(sid, dd), saved_mode=dd["perm"].get(sid, ""),
                            model=mf["model"], effort=mf["effort"], saved_model=dd["model"].get(sid),
                            account_env=_account_env(e))


HANDOFF_PROMPT = """Worklog is about to start a fresh session to carry on this work, and needs a handoff note for it.
Write the note now from what you already know; do not use any tools. Use these sections, each a short
bulleted list, and be specific (paths, PR numbers, commands, names, ticket ids):

## What was done
## What's left
## Files touched
## Decisions made
## Open questions and risks

Reply with the note only."""

FRESH_PROMPT = """This session carries on from an earlier one, "{name}" (session {sid}), which grew long. Its handoff note is below.
Read it, check the current state where that is cheap (git status, the pull requests it names), then tell me in a few
lines where things stand and what you propose to do next. Wait for my go-ahead before changing anything.

{note}"""


def _job_update(job, **kw):
    with _jobs_lock:
        job.update(kw)
        job.setdefault("log", []).append({"at": time.time(), **{k: v for k, v in kw.items() if k in ("step", "error")}})


def _fresh_job(job, sid, overrides=None):
    try:
        e = _entry(sid)
        env = _account_env(e)
        dcat, _ = scan.ensure()
        d = dcat.get(sid) or {}
        mine = agents.run_for(sid)
        if mine is not None and mine.client is not None:       # a reply of ours lacks the no-tools hook
            if mine.status not in ("idle", "error"):
                raise agents.Refused("the session is working; start fresh when it is idle")
            agents.release(mine.id)
        where = agents.conflict(sid)
        _job_update(job, step="Asking the session for a handoff note" + (" (on a fork; it is open in %s)" % where if where else ""))
        run = agents.start(sid, HANDOFF_PROMPT, e.get("cwd") or catalog.CODE_ROOT, fork=bool(where),
                           account_env=env, purpose="handoff", deny_tools=True, overrides=overrides)
        job["run"] = run.id
        try:
            if not run.done.wait(600) or run.status == "error" or run.last_result_error or not run.result_text.strip():
                raise RuntimeError(run.error or "the session gave no handoff note")
            note = run.result_text.strip()
            hdir = config.path(config.get("desk").get("handoffs") or "handoffs")
            os.makedirs(hdir, exist_ok=True)
            path = os.path.join(hdir, "%s.md" % sid)
            meta = log.session_meta().get(sid, {})
            name = meta.get("label") or meta.get("auto_label") or catalog.title_of(e) or sid[:8]
            with open(path, "w") as f:
                f.write("# Handoff: %s\n\nFrom session %s, %s.\n\n%s\n" % (
                    name, sid, datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"), note))
        finally:
            try:
                agents.release(run.id)           # a stuck run would otherwise hold the session
            except agents.Refused:
                pass
        _job_update(job, step="Saved the note; starting the new session", note=note, path=path)
        if where:                                  # the fork that wrote the note is not a real session
            log.set_done(run.sid)
            log.set_labels(run.sid, ["handoff-fork"])
        cwd = d.get("cwd") if d.get("cwd") and os.path.isdir(d["cwd"]) else e.get("cwd") or catalog.CODE_ROOT
        new = agents.start("", FRESH_PROMPT.format(name=name, sid=sid, note=note), cwd, new=True,
                           account_env=env, purpose="fresh", overrides=overrides)
        deadline = time.time() + 120
        while not new.sid and time.time() < deadline and new.status != "error":
            time.sleep(0.5)
        if not new.sid:
            raise RuntimeError(new.error or "the new session did not start")
        log.link(sid, new.sid, path)
        dd = log.desk_data()
        if dd["assign"].get(sid):
            log.set_group(new.sid, dd["assign"][sid])
        if meta.get("tags"):
            log.set_labels(new.sid, meta["tags"])
        log.set_done(sid)
        _job_update(job, step="Done", state="done", new_sid=new.sid, new_run=new.id)
    except Exception as ex:
        _job_update(job, state="error", error="%s: %s" % (type(ex).__name__, str(ex)[:300]))


def fresh(body, overrides=None):
    """Start the "start fresh" job; overrides are for tools/probe_fresh.py only."""
    sid = body.get("sid", "")
    _entry(sid)
    if not agents.sdk_available():
        raise agents.Refused("Start fresh needs claude-agent-sdk")
    job = {"id": "f" + _uuid.uuid4().hex[:8], "sid": sid, "state": "running", "step": "Starting", "log": []}
    with _jobs_lock:
        if any(j.get("sid") == sid and j.get("state") == "running" for j in _jobs.values()):
            raise agents.Refused("this session is already being started fresh")
        _jobs[job["id"]] = job
    threading.Thread(target=_fresh_job, args=(job, sid, overrides), daemon=True, name="fresh-" + sid[:8]).start()
    return job


def new_session(body):
    cwd = os.path.expanduser((body.get("cwd") or "").strip())
    text = (body.get("text") or "").strip()
    if not cwd or not os.path.isdir(cwd):
        raise ValueError("no such directory: %s" % cwd)
    run = agents.start("", text, cwd, new=True, account_env=_account_env({}))
    if body.get("group"):
        def assign():
            deadline = time.time() + 120
            while not run.sid and time.time() < deadline:
                time.sleep(0.5)
            if run.sid:
                log.set_group(run.sid, body["group"])
        threading.Thread(target=assign, daemon=True).start()
    return run


def issue_start(body):
    """A new session whose first prompt is [issues] start_prompt, in the
    issue's repo checkout when there is one."""
    ref = (body.get("ref") or "").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+#\d+", ref):
        raise ValueError("ref is owner/repo#n")
    rec = next((r for r in (issues._load().get("data") or {}).get("issues") or [] if r["ref"] == ref), None)
    if rec is None:
        raise KeyError("not in the last read: %s" % ref)
    run = new_session({"cwd": issues.start_cwd(rec), "text": issues.start_prompt(rec)})
    issues.note_start(ref, run.id)                # every window sees it starting
    return run


def recent_dirs(limit=20):
    """Directories recent sessions ran in, for the New session picker."""
    dcat, _ = scan.ensure()
    seen = []
    for d in sorted(dcat.values(), key=lambda x: x.get("last_ts", ""), reverse=True):
        c = d.get("cwd")
        if c and c not in seen and os.path.isdir(c):
            seen.append(c)
        if len(seen) >= limit:
            break
    return [{"path": c, "short": _short_path(c)} for c in seen]


# ---------------------------------------------------------------- the Setup screen

def setup_state():
    return setup.state()                            # the cache only: a GET starts no process


def setup_partial():
    """(catalog, partial): partial while the FIRST scan is still running; a
    completed catalog, even an empty one being rescanned, is not partial."""
    cat, scanning = catalog.ensure(max_age=CATALOG_AGE)
    return cat, bool(scanning and not catalog.status().get("checked"))


def setup_refresh():
    cat, partial = setup_partial()
    return setup.refresh(cat, partial=partial)      # during the first scan the result is partial: due() measures again after it


# ---------------------------------------------------------------- pull requests

def pr_links(dcat):
    """{pr url: [(sid, ts), ...]} from every transcript's pr-link records."""
    out = {}
    for e in dcat.values():
        for p in e.get("prs") or []:
            out.setdefault(p["url"], []).append((e["sid"], p.get("ts", "")))
    return out


def all_pr_links(dcat, live=None, procs=None, detached=None):
    """Every PR the tracker should follow, in one snapshot: the ones sessions
    opened (pr-link records), the ones watchers wait on, and the ones named
    only on a live process's command line. Tracker.track() replaces its set
    with what it is given, so every caller must pass the whole thing."""
    links = pr_links(dcat)
    for more in (watchers.pr_links(dcat), watchers.process_pr_links(procs, live, detached)):
        for url, seen in more.items():
            links.setdefault(url, []).extend(seen)
    return links


def _session_names(sids):
    cat, _ = catalog.ensure(max_age=CATALOG_AGE)
    meta = log.session_meta()
    out = {}
    for sid in sids:
        e, m = cat.get(sid), meta.get(sid, {})
        if e:
            out[sid] = name_of({"sid": sid, "label": m.get("label"), "auto_label": m.get("auto_label"),
                                "title": catalog.title_of(e), "ai_title": e.get("ai_title"),
                                "first_prompt": e.get("first_prompt")})
    return out


def _pr_row(rec, names):
    p = rec.get("pull") or {}
    c = rec.get("checks") or {}
    owner, name, n = github.parse_key(rec["key"])
    sid = rec.get("opened_by", "")
    kind = rec.get("kind") or ("error" if rec.get("error") else "")
    return {"key": rec["key"], "url": p.get("url") or rec.get("url", ""), "repo": "%s/%s" % (owner, name),
            "n": n, "title": p.get("title", "") or rec["key"], "kind": kind,
            "label": github.KIND_LABELS.get(kind, ""),
            "checks": {k: c.get(k, 0) for k in ("passed", "failed", "pending", "total")},
            "review": (rec.get("reviews") or {}).get("decision", ""),
            "open_threads": sum(1 for t in rec.get("threads") or [] if not t.get("resolved")),
            "comments": p.get("comments", 0), "created": p.get("created_at", ""),
            "updated": p.get("updated_at", ""), "merged_at": p.get("merged_at", ""),
            "draft": p.get("draft", False), "auto_merge": p.get("auto_merge", False),
            "session": {"sid": sid, "name": names.get(sid, "")}, "error": rec.get("error", "")}


def pr_list():
    """Open PRs from your sessions, plus the ones merged or closed in the last 7 days."""
    _start_background()
    dcat, _ = scan.ensure()
    t = github.tracker()
    live = agents.snapshot()
    procs = None if agents._demo() else watchers.process_table()
    t.track(all_pr_links(dcat, live, procs, watchers.detached(procs, live) if procs else {}))
    recs = [r for r in t.all() if r.get("kind") or r.get("error")]     # a failed read shows, with why
    week = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).isoformat()
    keep = [r for r in recs if r.get("kind") not in ("merged", "closed")
            or ((r.get("pull") or {}).get("merged_at") or (r.get("pull") or {}).get("closed_at") or "") >= week[:19]]
    names = _session_names({r.get("opened_by", "") for r in keep})
    rows = [_pr_row(r, names) for r in keep]
    rows.sort(key=lambda r: r["updated"], reverse=True)
    pending = sum(1 for r in t.all() if not r.get("kind") and not r.get("error"))
    return {"items": rows, "github": t.status(), "pending": pending}


def pr_detail(key):
    rec = github.tracker().get(key)
    if not rec or not (rec.get("kind") or rec.get("error")):
        return None
    sid = rec.get("opened_by", "")
    names = _session_names({sid} | set(rec.get("sessions") or []))
    row = _pr_row(rec, names)
    p = rec.get("pull") or {}
    where = agents.conflict(sid) if sid else ""
    row.update({"pull": p, "checks_detail": rec.get("checks") or {}, "reviews": rec.get("reviews") or {},
                "threads": rec.get("threads") or [], "sessions": [{"sid": x, "name": names.get(x, "")}
                                                                    for x in rec.get("sessions") or []],
                "open_in": where, "sdk": agents.sdk_available(), "checked": rec.get("at", 0)})
    return row


def pr_send(body):
    """Send the picked review comments to the PR's session as its next prompt."""
    rec = github.tracker().get(body.get("key", ""))
    if not rec:
        raise KeyError("not a tracked pull request")
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        raise ValueError("ids must be a list")
    text = github.prompt_for(rec, [str(i) for i in ids], body.get("note", ""))
    if body.get("copy"):
        return {"prompt": text}
    sid = body.get("sid") or rec.get("opened_by", "")
    run = reply({"sid": sid, "text": text, "fork": bool(body.get("fork"))})
    return {"run": run.public(), "sid": sid, "prompt": text}


def pr_merge(body):
    if config.get("desk").get("demo") or config.get("prs").get("fixture"):
        raise agents.Refused("merging is off in demo mode: the PRs are invented")
    key = body.get("key", "")
    t = github.tracker()
    rec = t.get(key)
    if not rec:
        raise KeyError("not a tracked pull request")
    out = github.merge(rec, body.get("method", "squash"), body.get("head_sha", ""),
                       delete_branch=bool(body.get("delete_branch")), auto=bool(body.get("auto")))
    try:
        t.refresh(key)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- background

def _start_background():
    if _reaper["started"]:
        return
    _reaper["started"] = True
    agents.start_polling()
    github.tracker().start()

    def setup_due():
        try:
            cat, partial = setup_partial()        # only the first scan is partial, not a rescan of a known-empty catalog
            setup.due(cat, partial=partial)       # MCP health and the skills repo, on schedule, from the desk itself
        except Exception:
            pass

    def loop():
        setup_due()                               # the badge and the Digest know soon after start
        while True:
            time.sleep(60)
            try:
                agents.reap()
            except Exception:
                pass
            try:
                disk.due()                        # measured on schedule, whichever screen is open
            except Exception:
                pass
            setup_due()
    threading.Thread(target=loop, daemon=True, name="desk-reaper").start()


def fresh_running():
    with _jobs_lock:
        return any(j.get("state") == "running" for j in _jobs.values())
