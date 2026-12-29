"""The Digest: what happened while you were away, and what still needs you.

Windows ("Digest covers")
    away   since the end of your previous visit to the desk
    day    the last 24 hours
    week   since Monday 00:00, local time

A visit is time with the desk window focused: the page says so on its polls
(`here=1`), and a gap longer than [digest] away_minutes ends the visit. The app
stops the server when it quits, so the time away is exactly when nothing runs.
Visit times are therefore kept in desk-state.json, and every item is built from
times recorded elsewhere (transcripts, GitHub), never from events the server
would have had to witness.

Sections
    needs    sessions that need you now, whatever the window: they still wait
    prs      PRs from your sessions with something new in the window: opened,
             reviewed, commented on, checks finished, merged or closed
    done     sessions whose last turn ended in the window and that are not
             waiting on you (finished, ready for review, waiting on others)
    failed   sessions whose last turn ended on an API error, desk replies that
             failed, "start fresh" runs that failed
    heads    usage near a limit, low disk, sessions that should start fresh,
             background jobs that are failing

Each item's key names the state it reports (a PR's latest event, a session's
latest turn), so marking it seen hides that state and the same thing changing
again comes back. Seen keys are `dseen` ops in worklog.jsonl (ops).
"""
import datetime
import hashlib
import json
import os
import shutil
import threading
import time

from . import agents
from . import catalog
from . import config
from . import disk
from . import summarise
from . import scan
from . import github
from . import health
from . import usage

RANGES = (("away", "Since you left"), ("day", "Last 24 hours"), ("week", "This week"))
SECTIONS = (("needs", "Needs you"), ("prs", "Pull requests that moved"), ("done", "Finished"),
            ("failed", "Failed"), ("heads", "Heads up"))
DAY = 86400.0

_vlock = threading.Lock()
_v = {"loaded": False, "last_here": 0.0, "away_since": 0.0, "visit_start": 0.0, "saved_at": 0.0}
_catalog_ok = {"at": 0.0}


# ---------------------------------------------------------------- time helpers

def _epoch(iso):
    """ISO 8601 (Z or offset) -> epoch seconds; 0 when empty or unreadable."""
    if not iso:
        return 0.0
    try:
        return datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _iso(t):
    """epoch -> the UTC form GitHub and transcripts use, for string comparison."""
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dur(seconds):
    s = max(0, int(seconds))
    if s < 3600:
        n, unit = max(1, s // 60), "minute"
    elif s < 2 * DAY:
        n, unit = s // 3600, "hour"
    else:
        n, unit = s // int(DAY), "day"
    return "%d %s%s" % (n, unit, "" if n == 1 else "s")


def _plural(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def _and(parts):
    parts = [p for p in parts if p]
    if len(parts) < 2:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _num(cfg, key, default):
    """A numeric setting; the default only when it is absent, so 0 means 0."""
    v = cfg.get(key)
    return float(default if v is None or v == "" else v)


def _hash(*parts):
    return hashlib.sha1("\0".join(str(p) for p in parts).encode()).hexdigest()[:12]


# ---------------------------------------------------------------- visits

def _state_path():
    return config.path(config.get("digest").get("state") or "desk-state.json")


def _load():
    if _v["loaded"]:
        return
    _v["loaded"] = True
    try:
        with open(_state_path()) as f:
            saved = json.load(f)
        for k in ("last_here", "away_since", "visit_start"):
            _v[k] = float(saved.get(k) or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def _save(now):
    path = _state_path()
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump({k: _v[k] for k in ("last_here", "away_since", "visit_start")}, f)
    os.replace(tmp, path)
    _v["saved_at"] = now


def _visit_public(now):
    return {"away_since": _v["away_since"] or now - DAY, "started": _v["visit_start"],
            "last_here": _v["last_here"]}


def here(now=None):
    """The desk window is in focus. A gap longer than away_minutes since the
    last time ends the previous visit and starts a new one."""
    now = now or time.time()
    gap = _num(config.get("digest"), "away_minutes", 15) * 60
    with _vlock:
        _load()
        new = now - _v["last_here"] > gap
        if new:
            _v["away_since"] = _v["last_here"] or now - DAY
            _v["visit_start"] = now
        _v["last_here"] = now
        if new or now - _v["saved_at"] >= 30:
            try:
                _save(now)
            except OSError:
                pass
        return _visit_public(now)


def visit(now=None):
    now = now or time.time()
    with _vlock:
        _load()
        return _visit_public(now)


def window_start(rng, now, vis=None):
    if rng == "day":
        return now - DAY
    if rng == "week":
        # naive local time, so timestamp() resolves Monday's own UTC offset
        # (an aware value would carry today's offset across a DST change)
        t = datetime.datetime.fromtimestamp(now)
        monday = (t - datetime.timedelta(days=t.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        return monday.timestamp()
    return (vis or visit(now))["away_since"]


# ---------------------------------------------------------------- sections

def _self_logins():
    return {n.lower() for n in (config.CFG.get("user") or {}).get("names") or ()}


def _who(login):
    login = (login or "").replace("[bot]", "")
    return "Copilot" if login.lower().startswith("copilot") else login


def _needs(items, dcat, now, runs=()):
    # A reply run from the desk asks through the run (can_use_tool), which may
    # be ahead of the transcript: its request id names the request
    # exactly. Sessions open elsewhere keep the transcript's anchor.
    asking = {r["sid"]: r["pending"][0]["req"] for r in runs or () if r.get("sid") and r.get("pending")}
    out = []
    for it in items:
        if not it.get("needs") or it.get("scope") == "older":
            continue
        sid, d = it["sid"], dcat.get(it["sid"]) or {}
        anchor = ("req:" + asking[sid]) if sid in asking else \
            (d.get("pending") or {}).get("ts") or d.get("last_assistant_ts") or str(int(it.get("since") or 0))
        at = it.get("since") or _epoch(d.get("last_ts"))
        where = " in %s" % it["open_in"] if it.get("open_in") else ""
        waited = " Waiting %s." % _dur(now - at) if at and now - at >= 3600 else ""
        kind = it["kind"]
        if kind == "question":
            body, cta = "Asked a question%s.%s" % (where, waited), "Answer"
        elif kind == "permission":
            body, cta = "Wants your OK to run a tool%s.%s" % (where, waited), "Review and approve"
        else:
            body, cta = "Waiting for your reply%s.%s" % (where, waited), "Reply"
        out.append({"key": "need:%s@%s" % (sid, anchor), "sec": "needs", "title": it["name"], "at": at,
                    "body": body, "quote": it.get("summary", ""), "cta": cta, "href": "#s/" + sid,
                    "sid": sid, "state": it.get("state", ""), "kind": kind})
    return out


def _pr_events(rec, since_iso, me):
    p = rec.get("pull") or {}
    ev = []
    if p.get("created_at", "") >= since_iso:
        ev.append((p["created_at"], "opened", "Opened"))
    by_state = {}
    for e in (rec.get("reviews") or {}).get("events") or []:
        if e.get("at", "") >= since_iso and (e.get("who") or "").lower() not in me:
            by_state.setdefault(e["state"], []).append(e)
    for st, verb in (("APPROVED", "Approved by %s"), ("CHANGES_REQUESTED", "Changes requested by %s")):
        if st in by_state:
            who = sorted({_who(e["who"]) for e in by_state[st]})
            ev.append((max(e["at"] for e in by_state[st]), st.lower(), verb % _and(who)))
    # every comment counts on its own: a reply in an old thread, or in one you
    # started, is news too
    fresh = []
    for t in rec.get("threads") or []:
        for c in [t] + list(t.get("replies") or []):
            if c.get("at", "") >= since_iso and (c.get("author") or "").lower() not in me:
                fresh.append(c)
    if fresh:
        who = sorted({_who(c.get("author")) for c in fresh})
        ev.append((max(c["at"] for c in fresh), "comments",
                   "%s left %s" % (_and(who), _plural(len(fresh), "review comment"))))
    # A COMMENTED review is already told by its own inline comments (same
    # author, submitted together); any other one is its own event, so a later
    # review without inline comments still shows and moves the key
    alone = [e for e in by_state.get("COMMENTED", [])
             if not any(c.get("author") == e["who"] and abs(_epoch(c["at"]) - _epoch(e["at"])) <= 600 for c in fresh)]
    if alone:
        who = sorted({_who(e["who"]) for e in alone})
        ev.append((max(e["at"] for e in alone), "commented", "%s reviewed it" % _and(who)))
    c = rec.get("checks") or {}
    if p.get("state") == "open":
        if c.get("failed") and c.get("failed_at", "") >= since_iso:
            names = ", ".join((c.get("failed_names") or [])[:3])
            ev.append((c["failed_at"], "failing", "%s failing%s" % (
                _plural(c["failed"], "check"), ": " + names if names else "")))
        elif c.get("total") and not c.get("failed") and not c.get("pending") \
                and c.get("completed_at", "") >= since_iso:
            ev.append((c["completed_at"], "passed", "All %s passed" % _plural(c["total"], "check")))
    if p.get("merged") and p.get("merged_at", "") >= since_iso:
        by = _who(p.get("merged_by"))
        ev.append((p["merged_at"], "merged", "Merged by %s" % by if by and by.lower() not in me else "Merged"))
    elif p.get("state") == "closed" and not p.get("merged") and p.get("closed_at", "") >= since_iso:
        ev.append((p["closed_at"], "closed", "Closed without merging"))
    return sorted(ev)


PR_CTA = {"ready": "Review and merge", "failing": "See the failure", "changes": "See the comments",
          "conflicts": "See the conflicts", "behind": "Open", "running": "Open", "review": "Open",
          "draft": "Open", "merged": "Open", "closed": "Open"}


def _prs(prs, names, since_iso, me):
    out = []
    for rec in prs.values():
        ev = _pr_events(rec, since_iso, me)
        if not ev:
            continue
        p = rec.get("pull") or {}
        owner, repo, n = github.parse_key(rec["key"])
        kind = rec.get("kind") or ""
        body = ". ".join(e[2] for e in ev) + "."
        if kind == "ready":
            body += " Ready to merge."
        sids = rec.get("sessions") or []
        sess = names.get(sids[0], "") if sids else ""
        open_threads = sum(1 for t in rec.get("threads") or [] if not t.get("resolved"))
        extras = []
        if open_threads and kind not in ("merged", "closed") and sids:
            extras.append({"label": "Send comments to the session", "href": "#prs/%s/%s/%d" % (owner, repo, n)})
        out.append({"key": "pr:%s@%s" % (rec["key"], ev[-1][0]), "sec": "prs",
                    "title": "#%d %s" % (n, p.get("title") or ""), "at": _epoch(ev[-1][0]),
                    "sub": "%s%s" % (repo, " · from " + sess if sess else ""), "body": body, "quote": "",
                    "cta": PR_CTA.get(kind, "Open"), "href": "#prs/%s/%s/%d" % (owner, repo, n),
                    "pr": rec["key"], "kind": kind, "events": [e[1] for e in ev], "extras": extras})
    return out


def _done(items, dcat, dd, since):
    out = []
    for it in items:
        if it.get("needs") or it.get("kind") in ("working", "waiting") or it.get("tiny"):
            continue                                     # a session parked on a watcher is not finished
        sid, d = it["sid"], dcat.get(it["sid"]) or {}
        turn = d.get("last_assistant_ts") or ""
        t = _epoch(turn)
        if not t or t < since:
            continue
        # last_assistant_ts moves on tool calls too: only a turn that ended
        # (end_turn, nothing left unanswered, no newer prompt) is finished.
        if d.get("last_stop") != "end_turn" or d.get("open_calls") or d.get("last_role") != "assistant":
            continue
        err = d.get("last_error")
        if err and err.get("ts") == turn:
            continue                                     # reported under Failed
        marked = _epoch(dd["done"].get(sid))
        if marked and marked >= t:
            continue                                     # you closed it after its last turn
        extras = [] if sid in dd["done"] else [{"label": "Mark done", "act": "digest-done", "v": sid}]
        out.append({"key": "done:%s@%s" % (sid, turn), "sec": "done", "title": it["name"], "at": t,
                    "body": it.get("summary") or "Its last turn ended.", "quote": "", "cta": "Open",
                    "href": "#s/" + sid, "sid": sid, "state": it.get("state", ""), "kind": it.get("kind", ""),
                    "extras": extras})
    return out


def _failed(items, dcat, names, runs, jobs, since):
    out = []
    for it in items:
        sid, d = it["sid"], dcat.get(it["sid"]) or {}
        err = d.get("last_error")
        t = _epoch((err or {}).get("ts"))
        if not err or t < since:
            continue
        code = err.get("code") or ""
        status = err.get("status")
        why = " (%s%s)" % (code, ", HTTP %s" % status if status else "") if code else ""
        out.append({"key": "fail:%s@%s" % (sid, err["ts"]), "sec": "failed", "title": it["name"], "at": t,
                    "body": "Stopped on an API error%s." % why, "quote": err.get("text", ""), "cta": "Open",
                    "href": "#s/" + sid, "sid": sid})      # no state chip: the list's guess would say Done
    for r in runs:
        if r.get("status") != "error" or not r.get("error") or (r.get("at") or 0) < since:
            continue
        sid = r.get("sid") or ""
        out.append({"key": "run:%s@%d" % (r["id"], int(r.get("at") or 0)), "sec": "failed",   # a reused run can fail again
                    "title": names.get(sid) or ("A new session" if r.get("new") else sid[:8] or "A reply"),
                    "at": r.get("at") or 0, "body": "A reply from the desk failed.", "quote": r["error"],
                    "cta": "Open" if sid else "", "href": "#s/" + sid if sid else "", "sid": sid})
    for j in jobs:
        if j.get("state") != "error" or (j.get("at") or 0) < since:
            continue
        sid = j.get("sid", "")
        out.append({"key": "fresh:%s" % j["id"], "sec": "failed", "title": names.get(sid) or sid[:8],
                    "at": j.get("at") or 0, "body": "Start fresh failed.", "quote": j.get("error", ""),
                    "cta": "Open", "href": "#s/" + sid, "sid": sid})
    return out


def disk_state(cfg=None):
    """Free space with the Digest's thresholds applied (the reading itself is disk.free())."""
    cfg = cfg or config.get("digest")
    fr = disk.free(os.path.expanduser(cfg["disk_path"]) if cfg.get("disk_path") else None)
    if fr.get("error"):
        return {"error": fr["error"]}
    low = fr["pct"] < _num(cfg, "disk_free_pct", 10) or fr["free"] < _num(cfg, "disk_free_gb", 20) * 1e9
    return dict(fr, low=low)


def _usage_items(u, cfg):
    """One card per meter at or over usage_pct, or forecast to run out before
    it resets. Each card's title, forecast, reset time and key are that one
    meter's (a forecast for one meter must not ride on
    another's card and key)."""
    u = u or {}
    out_kind = u.get("forecast_kind") or ""
    cards = []
    for b in u.get("bars") or []:
        if b.get("percent") is None:
            continue
        pct, runs_out = int(b["percent"]), b.get("kind") == out_kind and bool(out_kind)
        if pct < _num(cfg, "usage_pct", 80) and not runs_out:
            continue
        cards.append({"key": "usage:%s:%s:%d%s" % (b.get("kind"), b.get("resets_at"), pct // 10 * 10,
                                                   ":out" if runs_out else ""),
                      "sec": "heads", "title": "%s at %d%%" % (b["label"], pct), "at": u.get("read_at") or 0,
                      "body": u.get("forecast", "") if runs_out else "", "quote": "", "cta": "Manage usage",
                      "href": u.get("link") or "", "external": True, "resets_at": _epoch(b.get("resets_at")),
                      "pct": pct})
    cards.sort(key=lambda c: -c.pop("pct"))
    return cards


def _heads(items, now, cfg, u, disk, jobs_list, setup_sum=None):
    out = []
    out.extend(_usage_items(u, cfg))
    failed = (setup_sum or {}).get("failed") or []
    if failed:
        keys = (setup_sum or {}).get("failed_keys") or failed          # name@scope: project A's db and project B's db are two failures
        out.append({"key": "mcp:%s" % _hash(*sorted(keys)), "sec": "heads", "at": (setup_sum or {}).get("measured") or now,
                    "title": "%s can't connect" % _plural(len(failed), "MCP server"),
                    "line": _and(failed[:4]) + (" and %d more" % (len(failed) - 4) if len(failed) > 4 else "")
                    + "; a session that reaches for one of them gets an error. Details on the Setup screen.",
                    "extras": [{"label": "Open Setup", "href": "#setup"}]})
    if disk.get("low"):
        gb = lambda b: b / 1e9
        out.append({"key": "disk:%s:%d" % (datetime.date.fromtimestamp(now).isoformat(), int(disk["pct"])),
                    "sec": "heads", "title": "Disk is at %.1f%% free" % disk["pct"], "at": now,
                    "body": "%.0f GB free of %.0f GB on the disk holding %s." % (
                        gb(disk["free"]), gb(disk["total"]), disk["path"]), "quote": "", "cta": ""})
    restart = [it for it in items if (it.get("health") or {}).get("level") == "restart"
               and it.get("scope") in ("open", "recent") and it.get("kind") != "done"]
    if restart:
        restart.sort(key=lambda it: -(it.get("health") or {}).get("context_pct", 0))
        out.append({"key": "restart:%s" % _hash(*sorted(it["sid"] for it in restart)), "sec": "heads",
                    "title": "%s should start fresh" % _plural(len(restart), "session"), "at": now,
                    "body": "They have grown long enough that a new session with a handoff note would be "
                            "faster and stay on topic. Start fresh is a button on each one.",
                    "quote": "", "cta": "",
                    "extras": [{"label": it["name"][:40], "href": "#s/" + it["sid"]} for it in restart[:6]]})
    stale = [(it, w) for it in items for w in it.get("watchers") or [] if w.get("stale")]
    if stale:
        # keyed by the watcher instances (task or process ids), so a replacement
        # with the same description, or a process-only one with no text, is a
        # new item after the old one was marked seen
        out.append({"key": "watchers:%s" % _hash(*sorted("%s:%s" % (it["sid"], w.get("id") or w["text"]) for it, w in stale)),
                    "sec": "heads", "title": "%s look%s stale" % (_plural(len(stale), "watcher"), "s" if len(stale) == 1 else ""),
                    "at": now,
                    "body": "A session armed these to wake itself, but what they wait for is over: " +
                            _and(["%s in %s (%s)" % (w["label"].lower(), it["name"][:40], w["stale"]) for it, w in stale[:4]])
                            + ". The session will not report back on its own.",
                    "quote": "", "cta": "",
                    "extras": [{"label": it["name"][:40], "href": "#s/" + it["sid"]} for it, _ in stale[:6]]})
    for j in jobs_list:
        if j.get("error"):
            out.append({"key": "job:%s:%s" % (j["name"], _hash(j["error"])), "sec": "heads",
                        "title": "%s is failing" % j["name"], "at": j.get("failed_at") or now,
                        "body": "Its last good run was %s." % ("%s ago" % _dur(now - j["ok_at"]) if j.get("ok_at")
                                                              else "never, since the desk started"),
                        "quote": j["error"], "cta": ""})
    return out


# ---------------------------------------------------------------- background jobs

def jobs(now=None, u=None, disk=None):
    """The Background strip: each job, when it last succeeded, its error."""
    now = now or time.time()
    out = []
    cs, ds = catalog.status(), scan.status()
    # The catalog moves `checked` on failures too and keeps no success time,
    # so the last time it was seen without an error stands in for one.
    with _vlock:
        if not cs.get("error") and cs.get("checked"):
            _catalog_ok["at"] = cs["checked"]
        cat_ok = _catalog_ok["at"]
    out.append({"name": "Sessions", "ok_at": min(cat_ok, ds.get("ok_at") or 0),
                "error": cs.get("error") or ds.get("error") or "", "running": bool(cs.get("scanning") or ds.get("scanning"))})
    live = agents.source_status()
    out.append({"name": "Live state", "ok_at": live.get("cli_ok_at") or 0, "error": live.get("cli_error") or ""})
    gh = github.tracker().status()
    every = _num(config.get("prs"), "poll_seconds", 60)
    out.append({"name": "GitHub", "ok_at": gh.get("ok_at") or 0, "error": gh.get("error") or "",
                "next_at": (gh.get("checked") or now) + every})
    en = summarise.status()
    out.append({"name": "Summaries", "ok_at": en.get("ok_at") or 0,
                "error": en.get("last_error", "") if (en.get("failed_at") or 0) > (en.get("ok_at") or 0) else "",
                "failed_at": en.get("failed_at") or 0, "note": "" if en.get("enabled") else "off",
                "queued": en.get("queued", 0)})
    u = u if u is not None else usage.current()
    out.append({"name": "Usage", "ok_at": u.get("read_at") or 0, "error": (u.get("error") or "") if u.get("stale") else "",
                "next_at": (u.get("at") or now) + float(config.get("usage").get("refresh_seconds") or 300)})
    disk = disk if disk is not None else disk_state()
    out.append({"name": "Disk", "ok_at": now if not disk.get("error") else 0, "error": disk.get("error", ""),
                "note": "%.0f GB free" % (disk["free"] / 1e9) if disk.get("free") is not None else ""})
    out.append(dict({"name": "Health log"}, **health.log_status(now)))
    return out


# ---------------------------------------------------------------- the digest

def sentence(rng, sections):
    lead = {"away": "While you were away", "day": "In the last 24 hours", "week": "This week"}[rng]
    n = {k: len(v) for k, v in sections.items()}
    merged = sum(1 for it in sections["prs"] if "merged" in it.get("events", []))
    parts = []
    if n["done"]:
        parts.append("%s finished" % _plural(n["done"], "session"))
    if n["prs"]:
        parts.append("%s moved%s" % (_plural(n["prs"], "PR"), " (%d merged)" % merged if merged else ""))
    if n["needs"]:
        parts.append("%s %s you" % (_plural(n["needs"], "session"), "needs" if n["needs"] == 1 else "need"))
    out = "%s: %s." % (lead, _and(parts)) if parts else "%s: nothing new." % lead
    out += " Nothing failed." if not n["failed"] else " %s failed." % _plural(n["failed"], "thing")
    if n["heads"]:
        out += " Heads up: %s." % "; ".join(it["title"] for it in sections["heads"])
    return out


def compose(items, ctx, rng="away", now=None, with_jobs=True, vis=None):
    """The digest for one window. items: sessions.build()'s rows; ctx: dcat, prs,
    dd, runs, fresh_jobs, from the same pass."""
    now = now or time.time()
    rng = rng if rng in dict(RANGES) else "away"
    vis = vis or visit(now)
    since = window_start(rng, now, vis)
    since_iso = _iso(since)
    cfg = config.get("digest")
    dcat, prs, dd = ctx["dcat"], ctx["prs"], ctx["dd"]
    names = {it["sid"]: it["name"] for it in items}
    me = _self_logins()
    u = ctx.get("usage") or usage.current()
    disk = disk_state(cfg)
    jl = jobs(now, u, disk)                       # status reads only; the badge needs the failures too
    all_items = {
        "needs": _needs(items, dcat, now, ctx.get("runs") or ()),
        "prs": _prs(prs, names, since_iso, me),
        "done": _done(items, dcat, dd, since),
        "failed": _failed(items, dcat, names, ctx.get("runs") or [], ctx.get("fresh_jobs") or [], since),
        "heads": _heads(items, now, cfg, u, disk, jl, ctx.get("setup") or {}),     # _collect adds it; tests' bare ctx has none
    }
    seen = dd.get("seen") or {}
    shown, hidden = {}, 0
    for k, its in all_items.items():
        keep = [it for it in its if it["key"] not in seen]
        hidden += len(its) - len(keep)
        keep.sort(key=lambda it: -(it.get("at") or 0))
        shown[k] = keep
    total = sum(len(v) for v in shown.values())
    ranges = [{"key": k, "label": label, "since": window_start(k, now, vis)} for k, label in RANGES]
    return {"range": rng, "since": since, "ranges": ranges, "visit": vis, "now": now,
            "sections": [{"key": k, "title": title, "items": shown[k]} for k, title in SECTIONS],
            "counts": {k: len(v) for k, v in shown.items()}, "total": total, "seen_hidden": hidden,
            "sentence": sentence(rng, shown), "jobs": jl if with_jobs else [], "disk": disk,
            "watching": sum(1 for it in items if it.get("scope") == "open")}
