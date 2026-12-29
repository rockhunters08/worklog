"""The Issues screen: every open GitHub issue assigned to you, what to work on
next, and suggested project changes. Off unless [issues] enabled.

    read_issues() one paged GraphQL search through `gh` (read-only): your open
                  issues, their labels, parent and sub-issues, blockers, open
                  PRs and, when [issues] project is set, that project's Status
                  and due date; shape() turns them into records and matches
                  each to the open Claude Code sessions that mention it
    refresh()     read_issues(), then one headless `claude -p` call that picks
                  3-5 issues to work on next from the candidates; on Refresh and
                  when the cache is older than [issues] refresh_minutes
    state()       the cache shaped for the page: picks, issues with two
                  sessions, suggested changes with a button where the change
                  is a plain status move, and the per-theme tables
    apply_fix()   one Status move on the configured project (the only write;
                  confirmed on the page, refused in fixture mode)
    start_cwd()   where a "Start session" for an issue runs

The cache is issues-cache.json beside the sessions cache. In fixture mode
([issues] fixture, demo and tests) a saved snapshot stands in for GitHub.
"""
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

from . import agents
from . import catalog
from . import config
from . import log
from . import summarise

CACHE = os.path.join(os.path.dirname(config.CFG["paths"]["cache"]), "issues-cache.json")
NOT_ON_PROJECT = "not on the project"
SOON_DAYS = 7

PICK_SYSTEM = """Suggest 3 to 5 of the GitHub issues below for an engineer to pick up next.
Things that make an issue more pressing: a due date that is close or already gone, a label marked urgent,
other issues waiting on it, and work that is already under way (finishing something usually beats starting
something). An issue with only a task or two left is a good extra, but not ahead of the pressing ones.
Read the recent comments: if they show the issue is waiting on another person, a review, a release or a date,
leave it out and say so. When priorities are close, suggest issues from different themes.
For each suggestion give ref (copied exactly) and reason (one or two plain sentences). Output JSON only."""

PICK_SCHEMA = json.dumps({"type": "object", "properties": {"picks": {"type": "array", "minItems": 3, "maxItems": 5,
                          "items": {"type": "object", "properties": {
                              "ref": {"type": "string"}, "reason": {"type": "string"}},
                              "required": ["ref", "reason"]}}}, "required": ["picks"]})

_lock = threading.Lock()
_state = {"cache": None, "running": False, "step": "", "attempted": 0.0}
# Status moves made from the desk, with when: a refresh that started before a
# move re-applies it to the data it publishes
_moves = []
# issue ref -> the run id of the session Start session began, so every window
# shows it as starting or started until the next read knows the session
_starts = {}
RETRY_AFTER = 300


# ---------------------------------------------------------------- config

def cfg():
    return config.get("issues")


def enabled():
    return bool(cfg().get("enabled"))


def project():
    """(owner, number) of the configured GitHub Project, or None."""
    c = cfg()
    if c.get("project_owner") and int(c.get("project") or 0) > 0:
        return c["project_owner"], int(c["project"])
    return None


def statuses():
    """The project's status names this screen acts on, from [issues]."""
    c = cfg()
    return {"active": c.get("active_status") or "In Progress", "ready": c.get("ready_status") or "Todo",
            "blocked": c.get("blocked_status") or "",
            "parked": set(c.get("parked_statuses") or ["Done"]) | ({c["blocked_status"]} if c.get("blocked_status") else set())}


def start_prompt(rec):
    return (cfg().get("start_prompt") or "Look at GitHub issue {ref}: {title}").format(
        ref=rec["ref"], url=rec.get("url", ""), title=rec.get("title", ""))


def _fixture():
    f = cfg().get("fixture")
    return config.path(f) if f else ""


# ---------------------------------------------------------------- the cache

def _load():
    if _state["cache"] is None:
        try:
            with open(CACHE) as f:
                _state["cache"] = json.load(f)
        except (OSError, ValueError):
            _state["cache"] = {}
    return _state["cache"]


def _save(c):
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(c, f)
    os.replace(tmp, CACHE)


# ---------------------------------------------------------------- gathering

def _gh(argv, timeout=60):
    try:
        r = subprocess.run(["gh"] + argv, capture_output=True, text=True, timeout=timeout)
    except OSError as ex:                                   # gh missing
        raise RuntimeError("gh: %s" % ex)
    except subprocess.TimeoutExpired:
        raise RuntimeError("gh %s: no answer in %ds" % (argv[0], timeout))
    if r.returncode != 0:
        raise RuntimeError("gh %s: %s" % (argv[0], (r.stderr or r.stdout).strip()[:300]))
    return r.stdout


SEARCH = """query($q: String!, $after: String) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on Issue {
      number title url updatedAt body
      repository { nameWithOwner }
      issueType { name }
      labels(first: 20) { nodes { name } }
      parent { number title url repository { nameWithOwner } }
      subIssuesSummary { total completed }
      blockedBy(first: 10) { nodes { state number title repository { nameWithOwner } } }
      blocking(first: 1) { totalCount }
      closedByPullRequestsReferences(first: 5, includeClosedPrs: false) {
        nodes { number repository { nameWithOwner } } }
      %s
    } }
  }
}"""

PROJECT_ITEMS = """projectItems(first: 10) { nodes {
        project { number title owner { ... on Organization { login } ... on User { login } } }
        fieldValues(first: 30) { nodes {
          ... on ProjectV2ItemFieldSingleSelectValue { name field { ... on ProjectV2FieldCommon { name } } }
          ... on ProjectV2ItemFieldDateValue { date field { ... on ProjectV2FieldCommon { name } } } } } } }"""

MAX_PAGES = 8
_BOX = re.compile(r"^\s*[-*] \[( |x|X)\] (.+)$", re.M)


def read_issues(gh=None, now=None):
    """Your open issues as a snapshot for state(); read-only on GitHub."""
    fx = _fixture()
    if fx:
        with open(fx) as f:
            return json.load(f)
    gh = gh or _gh
    c = cfg()
    q = "is:open is:issue assignee:@me archived:false sort:updated-desc"
    q += "".join(" user:%s" % o for o in c.get("owners") or [])
    query = SEARCH % (PROJECT_ITEMS if project() else "")
    nodes, login, after, warnings = [], "", None, []
    for _ in range(MAX_PAGES):
        argv = ["api", "graphql", "-f", "query=" + query, "-f", "q=" + q]
        if after:
            argv += ["-f", "after=" + after]
        data = json.loads(gh(argv, timeout=120)).get("data") or {}
        login = login or ((data.get("viewer") or {}).get("login") or "")
        srch = data.get("search") or {}
        nodes += [n for n in srch.get("nodes") or [] if n]
        page = srch.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    else:
        warnings.append("only the %d most recently updated issues were read" % len(nodes))
    try:
        live = agents.snapshot()
        cat = catalog.ensure()[0]
    except Exception as ex:                       # the issues must not depend on the session read
        live, cat = {}, {}
        warnings.append("open sessions not read: %s" % str(ex)[:200])
    out = shape(nodes, live, cat, now=now)
    out.update(login=login, warnings=warnings + out["warnings"])
    return out


def _mentions(e, ref, url):
    """How a catalog session refers to an issue: 'main' (its name or first
    prompt), 'links' (a later prompt), or None."""
    repo, n = ref.rsplit("#", 1)
    keys = (ref.lower(), "%s#%s" % (repo.split("/", 1)[1].lower(), n), url.lower().rstrip("/"))
    lead = " ".join([e.get("first_prompt") or "", e.get("ai_title") or ""] + list(e.get("titles") or [])).lower() + " "
    rest = " ".join(e.get("prompts") or []).lower() + " "

    def hit(text):
        for k in keys:
            i = text.find(k)
            while i >= 0:
                end = i + len(k)
                if not text[end:end + 1].isdigit():
                    return True
                i = text.find(k, end)
        return False
    return "main" if hit(lead) else "links" if hit(rest) else None


def _sessions_for(ref, url, live, cat, now):
    out = []
    for sid, lv in live.items():
        e = cat.get(sid)
        if not e:
            continue
        how = _mentions(e, ref, url)
        if how:
            last = e.get("last") or ""
            try:
                t = datetime.datetime.fromisoformat(last.replace("Z", "+00:00")).timestamp()
            except ValueError:
                t = now
            out.append({"title": lv.get("name") or catalog.title_of(e), "sid": sid, "how": how,
                        "last": last[:16].replace("T", " "), "age": ago_text(t, now), "_t": t})
    out.sort(key=lambda s: (s["how"] != "main", -s["_t"]))
    for s in out:
        s.pop("_t")
    return out


def shape(nodes, live=None, cat=None, now=None):
    """GraphQL issue nodes -> {issues, themes, candidates, sessions, today}."""
    c = cfg()
    now = now or time.time()
    today = datetime.date.fromtimestamp(now)
    proj = project()
    status_field = (c.get("status_field") or "Status").lower()
    due_field = (c.get("due_field") or "").lower()
    urgent = {x.lower() for x in c.get("urgent_labels") or []}
    stale_days = int(c.get("stale_days") or 14)
    st_names = statuses()
    live, cat = live or {}, cat or {}
    recs, with_session = [], 0
    for n in nodes:
        repo = (n.get("repository") or {}).get("nameWithOwner") or ""
        if not repo:
            continue
        ref = "%s#%d" % (repo, n["number"])
        labels = [x["name"] for x in (n.get("labels") or {}).get("nodes") or []]
        try:
            upd = datetime.datetime.fromisoformat(n.get("updatedAt", "").replace("Z", "+00:00"))
            updated_days = max(0, (datetime.datetime.now(datetime.timezone.utc) - upd).days)
        except ValueError:
            updated_days = 0
        boards, status, due = [], None, None
        for it in (n.get("projectItems") or {}).get("nodes") or []:
            pj = it.get("project") or {}
            owner = (pj.get("owner") or {}).get("login", "")
            main = bool(proj) and owner.lower() == proj[0].lower() and pj.get("number") == proj[1]
            st = dd = None
            for fv in (it.get("fieldValues") or {}).get("nodes") or []:
                fname = ((fv or {}).get("field") or {}).get("name", "").lower()
                if fname == status_field and fv.get("name"):
                    st = fv["name"]
                elif due_field and fname == due_field and fv.get("date"):
                    dd = fv["date"]
            boards.append({"number": pj.get("number"), "owner": owner, "title": pj.get("title", ""),
                           "status": st, "main": main, "target": dd})
            if main:
                status, due = st, dd
        on_main = any(b["main"] for b in boards)
        if not proj:
            status = "Open"
        due_days = None
        if due:
            try:
                due_days = (datetime.date.fromisoformat(due) - today).days
            except ValueError:
                due = None
        blockers = [{"ref": "%s#%d" % ((b.get("repository") or {}).get("nameWithOwner", repo), b["number"]),
                     "short": "#%d" % b["number"], "title": b.get("title", "")}
                    for b in (n.get("blockedBy") or {}).get("nodes") or [] if b and b.get("state") == "OPEN"]
        blocking = ((n.get("blocking") or {}).get("totalCount")) or 0
        subs = n.get("subIssuesSummary") or {}
        subs_total, subs_done = subs.get("total") or 0, subs.get("completed") or 0
        epic = subs_total > 0 or ((n.get("issueType") or {}).get("name") or "").lower() == "epic"
        boxes = _BOX.findall(n.get("body") or "")
        open_boxes = [t.strip() for x, t in boxes if x == " "]
        prs = ["%s#%d" % ((p.get("repository") or {}).get("nameWithOwner", ""), p["number"])
               for p in (n.get("closedByPullRequestsReferences") or {}).get("nodes") or [] if p]
        url = n.get("url", "")
        sessions = _sessions_for(ref, url, live, cat, now)
        if any(s["how"] == "main" for s in sessions):
            with_session += 1

        signals = []
        if due_days is not None and due_days < 0:
            signals.append("overdue %dd" % -due_days)
        elif due_days is not None and due_days <= 14:
            signals.append("due today" if due_days == 0 else "due in %dd" % due_days)
        signals += ["label %s" % x for x in labels if x.lower() in urgent]
        if blocking:
            signals.append("blocks %d" % blocking)
        if status == st_names["active"] and updated_days <= 1:
            signals.append("under way, updated " + ("today" if updated_days == 0 else "yesterday"))
        if len(boxes) >= 2 and 0 < len(open_boxes) <= 2 and len(open_boxes) < len(boxes):
            signals.append("nearly done: %d of %d tasks open" % (len(open_boxes), len(boxes)))

        if prs:
            nxt = "linked PR %s is open" % prs[0].split("/", 1)[-1]
        elif blockers:
            nxt = "blocked by %s (%s)" % (blockers[0]["short"], blockers[0]["title"])
        elif epic and subs_total:
            nxt = "%d of %d sub-issues closed" % (subs_done, subs_total)
        elif open_boxes:
            nxt = "next task: %s" % open_boxes[0][:120]
        else:
            nxt = "start from the description"

        fixes = []
        if proj:
            if not on_main:
                fixes.append({"text": "not on project #%d yet; add it, or close the issue if it no longer matters" % proj[1]})
            if blockers and st_names["blocked"] and status != st_names["blocked"]:
                fixes.append({"text": "blocked by %s, but its status is %s" % (blockers[0]["short"], status or "empty"),
                              "to": st_names["blocked"]})
            if status == st_names["active"] and updated_days >= stale_days:
                fixes.append({"text": "marked %s but quiet for %d days" % (status, updated_days), "to": st_names["ready"]})
            if due_days is not None and due_days < 0:
                fixes.append({"text": "its due date (%s) has gone by" % due})
        if epic and subs_total and subs_done == subs_total:
            fixes.append({"text": "all %d sub-issues are closed; the parent may be finished too" % subs_total})

        if epic and subs_total and subs_done < subs_total:
            inel = "has open sub-issues"
        elif blockers:
            inel = "blocked"
        elif status in st_names["parked"]:
            inel = status
        elif proj and not on_main:
            inel = NOT_ON_PROJECT
        else:
            inel = None
        parent = n.get("parent")
        if parent:
            parent = {"ref": "%s#%d" % ((parent.get("repository") or {}).get("nameWithOwner", repo), parent["number"]),
                      "title": parent.get("title", ""), "url": parent.get("url", "")}
        recs.append({
            "ref": ref, "short": ref.split("/", 1)[1], "repo": repo, "number": n["number"], "title": n.get("title", ""),
            "url": url, "type": "Epic" if epic else None, "labels": labels, "updated": n.get("updatedAt", ""),
            "updated_days": updated_days, "boards": boards, "on_main": on_main, "status_main": status,
            "status_text": status or (NOT_ON_PROJECT if proj else ""), "due": due, "due_days": due_days,
            "blocking": blocking, "blockers": blockers, "open_blockers": len(blockers), "open_prs": prs,
            "subs_total": subs_total, "subs_done": subs_done, "boxes_total": len(boxes),
            "boxes_open": len(open_boxes), "next_task": open_boxes[0] if open_boxes else None,
            "parent": parent, "via": None, "sessions": sessions, "signals": signals, "ineligible": inel,
            "next_action": nxt, "fixes": fixes})

    by_ref = {r["ref"]: r for r in recs}
    themes, placed = [], set()
    for r in recs:                                # an epic with its children, in the order read
        head = r["ref"] if r["type"] == "Epic" else (r["parent"] or {}).get("ref")
        if not head or "epic:" + head in placed:
            continue
        kids = [x["ref"] for x in recs if x["ref"] != head and (x["parent"] or {}).get("ref") == head]
        members = ([head] if head in by_ref else []) + kids
        if len(members) < 2 and head not in by_ref:
            continue
        title = by_ref[head]["title"] if head in by_ref else (r["parent"] or {}).get("title", head)
        themes.append({"key": "epic:" + head, "title": title, "kind": "epic", "ref": head, "issues": members})
        placed.add("epic:" + head)
    in_epic = {ref for t in themes for ref in t["issues"]}
    repos = {}
    for r in recs:
        if r["ref"] not in in_epic:
            repos.setdefault(r["repo"], []).append(r["ref"])
    for repo, refs in sorted(repos.items(), key=lambda kv: -len(kv[1])):
        themes.append({"key": "repo:" + repo, "title": repo, "kind": "repo", "ref": None, "issues": refs})

    eligible = [r for r in recs if not r["ineligible"]]
    eligible.sort(key=lambda r: (-len(r["signals"]), r["updated_days"]))
    cands = [r["ref"] for r in eligible]
    return {"today": today.isoformat(), "warnings": [], "issues": recs, "themes": themes, "candidates": cands,
            "sessions": {"checked": bool(live), "summary": "%d issues have an open session" % with_session}}


def fetch_comments(refs):
    """The last two comments of each issue, in one GraphQL call (read-only)."""
    if not refs:
        return {}
    parts, vars_, args = [], {}, []
    for i, ref in enumerate(refs):
        repo, n = ref.rsplit("#", 1)
        owner, name = repo.split("/", 1)
        parts.append('i%d: repository(owner: $o%d, name: $r%d) { issue(number: $n%d) { comments(last: 2) '
                     '{ totalCount nodes { author { login } createdAt body } } } }' % (i, i, i, i))
        vars_["o%d" % i], vars_["r%d" % i], vars_["n%d" % i] = owner, name, int(n)
        args += ["-f", "o%d=%s" % (i, owner), "-f", "r%d=%s" % (i, name), "-F", "n%d=%s" % (i, n)]
    decl = ", ".join("$o%d: String!, $r%d: String!, $n%d: Int!" % (i, i, i) for i in range(len(refs)))
    query = "query(%s) { %s }" % (decl, " ".join(parts))
    data = json.loads(_gh(["api", "graphql", "-f", "query=" + query] + args)).get("data") or {}
    out = {}
    for i, ref in enumerate(refs):
        cs = (((data.get("i%d" % i) or {}).get("issue") or {}).get("comments") or {})
        out[ref] = [{"who": (c.get("author") or {}).get("login", ""), "at": c.get("createdAt", ""),
                     "body": (c.get("body") or "")[:1200]} for c in cs.get("nodes") or []]
    return out


def _candidate_text(rec, theme, comments):
    out = ["### %s  %s" % (rec["ref"], rec["title"]),
           "theme: %s | status: %s | updated %d days ago | signals: %s" % (
               theme, rec.get("status_text") or "", rec.get("updated_days") or 0, ", ".join(rec.get("signals") or [])),
           "next step: %s" % rec.get("next_action", "")]
    if rec.get("open_prs"):
        out.append("open PRs: %s" % ", ".join(rec["open_prs"]))
    if rec.get("boxes_total"):
        out.append("task list: %d of %d open" % (rec.get("boxes_open") or 0, rec["boxes_total"]))
    mains = [s for s in rec.get("sessions") or [] if s.get("how") == "main"]
    if mains:
        out.append("open Claude Code session on it: %s (%s ago)" % (mains[0]["title"], mains[0].get("age", "")))
    for c in comments.get(rec["ref"]) or []:
        out.append("comment by %s at %s:\n%s" % (c["who"], c["at"][:10], c["body"].replace("\n", " ")[:600]))
    return "\n".join(out)


def pick(data, comments=None):
    """(picks, cost): the headless claude call over the candidates."""
    c = cfg()
    by_ref = {r["ref"]: r for r in data.get("issues") or []}
    theme_of = {ref: t["title"] for t in data.get("themes") or [] for ref in t.get("issues") or []}
    cands = [by_ref[r] for r in data.get("candidates") or [] if r in by_ref][:int(c.get("picks_candidates") or 20)]
    if not cands:
        return [], 0.0
    if comments is None:
        try:
            comments = fetch_comments([r["ref"] for r in cands[:int(c.get("comments_for") or 8)]])
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as ex:
            comments = {"_error": str(ex)[:200]}
    text = "Today is %s. Candidates:\n\n%s" % (data.get("today", ""), "\n\n".join(
        _candidate_text(r, theme_of.get(r["ref"], ""), comments) for r in cands))
    body, cost = summarise.run_claude(text, c.get("picks_model") or "sonnet", PICK_SCHEMA, PICK_SYSTEM,
                                      c.get("picks_budget_usd") or 0.5, timeout=300)
    picks = []
    for p in (body or {}).get("picks") or []:
        if p.get("ref") in by_ref and p.get("ref") not in {q["ref"] for q in picks}:
            picks.append({"ref": p["ref"], "reason": (p.get("reason") or "").strip()[:400]})
    return picks[:5], cost


def refresh(with_picks=True):
    """Read the issues (and ask for picks); blocking. Keeps the old picks when the
    new ones fail. Returns the cache."""
    with _lock:
        if _state["running"]:
            return _load()
        _state["running"], _state["step"], _state["attempted"] = True, "Reading your issues", time.time()
    started = time.time()
    try:
        c = dict(_load())
        try:
            data = read_issues()
            c.update(data=data, at=time.time(), error="")
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as ex:
            c["error"] = str(ex)[:300]
            with _lock:
                _save(c)
                _state["cache"] = c
            return c
        if with_picks:
            with _lock:
                _state["step"] = "Asking Claude what to work on next"
            c["picks_tried"] = time.time()
            try:
                if _fixture():
                    picks, cost = data.get("picks") or [], 0.0
                else:
                    picks, cost = pick(data)
                c.update(picks=picks, picks_at=time.time(), picks_error="", picks_cost=cost)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as ex:
                c["picks_error"] = str(ex)[:300]
        with _lock:
            for mv in _moves:                     # a fix applied while this read ran
                if mv["at"] >= started:
                    _apply_move(data, mv["ref"], mv["status"])
            _save(c)
            _state["cache"] = c
        return c
    finally:
        with _lock:
            _state["running"], _state["step"] = False, ""


def refresh_in_background(with_picks=True):
    with _lock:
        if _state["running"]:
            return False
    threading.Thread(target=refresh, args=(with_picks,), daemon=True, name="issues").start()
    return True


def due_refresh(now=None):
    """Called from the page's poll: re-read the issues (not the picks) when the
    cache is older than refresh_minutes; the picks only on Refresh."""
    if not enabled():
        return
    now = now or time.time()
    c = _load()
    every = float(cfg().get("refresh_minutes") or 60) * 60
    if now - float(c.get("at") or 0) > every and now - _state["attempted"] > RETRY_AFTER:
        refresh_in_background(with_picks=not c.get("picks_tried") and not c.get("picks"))   # paid: once, then only on Refresh


# ---------------------------------------------------------------- shaping for the page

def _signal_kind(text):
    if text.startswith(("overdue", "due ")):
        return "due"
    if text.startswith("label "):
        return "security"
    return "plain"


def _session_cell(rec):
    ss = rec.get("sessions") or []
    mains = [s for s in ss if s.get("how") == "main"]
    if len(mains) > 1:
        return {"text": "\u26a0 %d sessions: %s (%s) +%d" % (len(mains), mains[0]["title"][:40], mains[0].get("age", ""),
                                                          len(mains) - 1), "warn": True, "sid": mains[0]["sid"]}
    if mains:
        return {"text": "%s (%s)" % (mains[0]["title"][:60], mains[0].get("age", "")), "warn": False, "sid": mains[0]["sid"]}
    links = [s for s in ss if s.get("how") == "links"]
    if links:
        return {"text": "mentioned in: %s" % links[0]["title"][:40], "warn": False, "sid": links[0]["sid"], "weak": True}
    return None


def _fix_action(fix, status_main):
    to = fix.get("to") if isinstance(fix, dict) else None
    if to and to != status_main:
        return {"label": "Set to %s" % to, "status": to}
    return None


def _fix_text(fix):
    return fix.get("text", "") if isinstance(fix, dict) else str(fix)


def _row(rec, epic_ref):
    status = rec.get("status_main") or ((rec.get("boards") or [{}])[0].get("status") if rec.get("boards") else None)
    due = rec.get("due_days")
    return {"ref": rec["ref"], "short": rec.get("short") or rec["ref"], "url": rec.get("url", ""),
            "title": rec.get("title", ""), "epic": rec.get("type") == "Epic", "head": rec["ref"] == epic_ref,
            "via": rec.get("via"), "status": status or (NOT_ON_PROJECT if not rec.get("on_main", rec.get("boards")) else "no status"),
            "status_text": rec.get("status_text", ""), "session": _session_cell(rec),
            "target": rec.get("due") or "", "overdue": due is not None and due < 0,
            "soon": due is not None and 0 <= due <= SOON_DAYS, "blocks": rec.get("blocking") or 0,
            "updated_days": rec.get("updated_days") or 0,
            "stale": any(isinstance(f, dict) and f.get("to") == statuses()["ready"] for f in rec.get("fixes") or []),
            "next": rec.get("next_action", ""),
            "waiting": status in statuses()["parked"] or bool(rec.get("open_blockers")) or bool(rec.get("ineligible")),
            "signals": rec.get("signals") or []}


def note_start(ref, run_id):
    with _lock:
        _starts[ref] = run_id


def claim_start(ref):
    """Reserve the start for this issue: raises Refused while a run started
    for it is alive and has not failed, so two windows cannot start two
    agents on one issue. The caller holds the restart gate."""
    live = _run_of(ref)
    if live and live["status"] != "error":
        raise agents.Refused("a session is already %s for %s" % ("starting" if not live["sid"] else "open", ref))
    with _lock:
        _starts[ref] = "pending"           # a placeholder until the run exists


def release_start(ref):
    """The start failed before a run existed: free the issue."""
    with _lock:
        if _starts.get(ref) == "pending":
            _starts.pop(ref, None)


def _run_of(ref):
    """The run Start session began for this issue, while it is alive."""
    with _lock:
        rid = _starts.get(ref)
    if rid == "pending":
        return {"id": "", "sid": "", "status": "starting", "error": ""}
    if not rid:
        return None
    run = agents.get_run(rid)
    if run is None or run.status == "closed":
        with _lock:
            _starts.pop(ref, None)
        return None
    return {"id": run.id, "sid": run.sid or "", "status": run.status, "error": run.error or ""}


def start_cwd(rec):
    """Where a session on this issue runs: the repo's checkout under code_root
    when there is one, else code_root."""
    root = catalog.CODE_ROOT
    owner, _, name = (rec.get("repo") or "").partition("/")
    for cand in ((os.path.join(root, owner.lower(), name), os.path.join(root, name)) if name else ()):
        if os.path.isdir(cand):
            return cand
    return root


def state():
    c = _load()
    data = c.get("data") or {}
    with _lock:
        running, step = _state["running"], _state["step"]
    out = {"enabled": enabled(), "running": running, "step": step, "checked": c.get("at") or 0,
           "picks_at": c.get("picks_at") or 0, "error": c.get("error", ""), "picks_error": c.get("picks_error", ""),
           "picks_cost": c.get("picks_cost") or 0, "fixture": bool(_fixture()),
           "login": data.get("login", ""), "today": data.get("today", ""), "warnings": data.get("warnings") or [],
           "sessions": data.get("sessions") or {}, "picks": [], "dupes": [], "fixes": [], "themes": [],
           "counts": {"total": 0, "by_status": []},
           "project": "%s #%d" % project() if project() else ""}
    if not data:
        return out
    recs = data.get("issues") or []
    by_ref = {r["ref"]: r for r in recs}
    themes = []
    for t in data.get("themes") or []:
        rows = [_row(by_ref[ref], t.get("ref")) for ref in t.get("issues") or [] if ref in by_ref]
        themes.append({"key": t["key"], "title": t["title"], "kind": t["kind"], "ref": t.get("ref"),
                       "url": (by_ref.get(t.get("ref")) or {}).get("url", ""), "rows": rows})
    out["themes"] = themes
    counts = {}
    for r in recs:
        row_status = _row(r, None)["status"]
        counts[row_status] = counts.get(row_status, 0) + 1
    names = statuses()
    order = {s: i for i, s in enumerate([names["active"], names["ready"], "Open", names["blocked"]]
                                        + sorted(names["parked"]) + [NOT_ON_PROJECT])}
    out["counts"] = {"total": len(recs), "by_status": [{"label": k, "count": v} for k, v in
                     sorted(counts.items(), key=lambda kv: (order.get(kv[0], 99), kv[0]))]}
    done = log.desk_data()["done"]
    for p in c.get("picks") or []:
        r = by_ref.get(p["ref"])
        if not r or r.get("ineligible"):              # the latest read excludes it
            continue
        mains = [s for s in r.get("sessions") or [] if s.get("how") == "main"]
        out["picks"].append({"n": len(out["picks"]) + 1, "ref": r["ref"], "short": r.get("short", r["ref"]),
                             "url": r.get("url", ""), "title": r.get("title", ""), "reason": p.get("reason", ""),
                             "signals": [{"text": s, "kind": _signal_kind(s)} for s in r.get("signals") or []],
                             "session": {"title": mains[0]["title"], "sid": mains[0]["sid"], "age": mains[0].get("age", "")}
                             if mains else None,
                             "command": start_prompt(r), "cwd": start_cwd(r),
                             "run": _run_of(r["ref"])})
    for r in recs:
        mains = [s for s in r.get("sessions") or [] if s.get("how") == "main"]
        if len(mains) > 1:
            out["dupes"].append({"ref": r["ref"], "short": r.get("short", r["ref"]), "title": r.get("title", ""),
                                 "url": r.get("url", ""),
                                 "sessions": [{"title": s["title"], "sid": s["sid"], "age": s.get("age", ""),
                                               "last": s.get("last", ""), "done": s["sid"] in done} for s in mains]})
        for fx in r.get("fixes") or []:
            out["fixes"].append({"ref": r["ref"], "short": r.get("short", r["ref"]), "title": r.get("title", ""),
                                 "url": r.get("url", ""), "fix": _fix_text(fx), "action": _fix_action(fx, r.get("status_main"))})
    return out


# ---------------------------------------------------------------- the one write

_board = {"id": "", "field": "", "options": {}, "key": None}


def _board_fields(owner, number, gh=_gh):
    """The project's id, its status field id and option ids (read once).
    `gh project` resolves the owner as a user or an org."""
    key = (owner.lower(), number, cfg().get("status_field") or "Status")
    if _board["id"] and _board["key"] == key:
        return _board
    view = json.loads(gh(["project", "view", str(number), "--owner", owner, "--format", "json"]))
    if not view.get("id"):
        raise RuntimeError("project %s #%d not readable (gh auth refresh -s project?)" % (owner, number))
    fields = json.loads(gh(["project", "field-list", str(number), "--owner", owner, "--format", "json"]))
    status = next((f for f in fields.get("fields") or [] if f.get("name") == key[2] and f.get("options")), None)
    if not status:
        raise RuntimeError("project %s #%d has no single-select field %r" % (owner, number, key[2]))
    _board.update(id=view["id"], field=status["id"], key=key,
                  options={o["name"]: o["id"] for o in status.get("options") or []})
    return _board


def apply_fix(ref, status, gh=_gh):
    """Move one issue's Status on the configured project. Returns {ref, from, to}."""
    if _fixture():
        raise RuntimeError("fixture mode: nothing is written")
    proj = project()
    if not proj:
        raise ValueError("no project is set ([issues] project_owner and project)")
    owner, number = proj
    data = (_load().get("data") or {})
    rec = next((r for r in data.get("issues") or [] if r["ref"] == ref), None)
    if not rec:
        raise KeyError("no such issue in the last read: %s" % ref)
    main = next((bd for bd in rec.get("boards") or [] if bd.get("main")), None)
    if not main or main.get("number") != number or (main.get("owner") or "").lower() != owner.lower():
        raise ValueError("the configured project is %s #%d but the issue's project in the last read is %s"
                         % (owner, number, "%s #%s" % (main.get("owner"), main["number"]) if main else "none"))
    b = _board_fields(owner, number, gh)
    if status not in b["options"]:
        raise ValueError("project %s #%d has no Status %r" % (owner, number, status))
    repo, n = ref.rsplit("#", 1)
    o, name = repo.split("/", 1)
    q = ('query($o: String!, $r: String!, $n: Int!) { repository(owner: $o, name: $r) { issue(number: $n) { '
         'projectItems(first: 20) { nodes { id project { id } } } } } }')
    data = json.loads(gh(["api", "graphql", "-f", "query=" + q, "-f", "o=" + o, "-f", "r=" + name,
                          "-F", "n=" + n])).get("data") or {}
    items = (((data.get("repository") or {}).get("issue") or {}).get("projectItems") or {}).get("nodes") or []
    item = next((i for i in items if (i.get("project") or {}).get("id") == b["id"]), None)
    if not item:
        raise RuntimeError("%s is not on project %s #%d" % (ref, owner, number))
    m = ('mutation($p: ID!, $i: ID!, $f: ID!, $v: String!) { updateProjectV2ItemFieldValue(input: '
         '{projectId: $p, itemId: $i, fieldId: $f, value: {singleSelectOptionId: $v}}) { projectV2Item { id } } }')
    gh(["api", "graphql", "-f", "query=" + m, "-f", "p=" + b["id"], "-f", "i=" + item["id"], "-f", "f=" + b["field"],
        "-f", "v=" + b["options"][status]])
    before = rec.get("status_main")
    with _lock:                                   # show the move at once; the next read confirms it
        c = _load()
        _apply_move(c.get("data") or {}, ref, status)
        _moves.append({"ref": ref, "status": status, "at": time.time()})
        del _moves[:-50]
        try:
            _save(c)
        except OSError:
            pass
    return {"ref": ref, "from": before, "to": status}


def _apply_move(data, ref, status):
    """Reflect a Status move in a snapshot (caller holds _lock)."""
    for r in data.get("issues") or []:
        if r["ref"] != ref:
            continue
        before = r.get("status_main")
        r["status_main"] = status
        r["fixes"] = [f for f in r.get("fixes") or [] if not _fix_action(f, before)
                      or _fix_action(f, before)["status"] != status]
        parked = statuses()["parked"]
        for bd in r.get("boards") or []:
            if bd.get("main"):
                bd["status"] = status
        # eligibility that came from the project's status follows the move;
        # other reasons (a blocker, open sub-issues) stay
        if r.get("ineligible") in parked or r.get("ineligible") is None:
            r["ineligible"] = status if status in parked else ("blocked" if r.get("open_blockers") else None)


def ago_text(t, now=None):
    now = now or time.time()
    s = max(0, int(now - t))
    return "%dm" % max(1, s // 60) if s < 3600 else "%dh" % (s // 3600) if s < 86400 else "%dd" % (s // 86400)


def iso_day(t):
    return datetime.date.fromtimestamp(t).isoformat()
