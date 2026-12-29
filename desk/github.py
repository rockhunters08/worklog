"""Pull requests opened by your sessions: state, checks, reviews, review
threads, and merging.

Which PRs: every `pr-link` record in the transcripts (scan), linked within
[prs] track_days, keyed "owner/repo#123". The session that linked a PR first
is the one that opened it.

How they are read: the REST API with conditional requests. Each URL's ETag is
kept, and an unchanged resource answers 304, which does not count against the
rate limit when the request is authenticated
(docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api).
Per open PR and poll: the pull, the check runs and the combined status of its
head commit, its reviews and its review comments. Review threads (resolved or
not) only exist in GraphQL, which is asked only when the review comments
changed. Closed and merged PRs are re-checked every 6 hours. The token is
`gh auth token`, read at run time and kept in memory only.

Merging runs `gh pr merge` with --match-head-commit, from a directory that is
not a git repo (so --delete-branch can only touch the remote branch), and
never with --admin.
"""
import copy
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import config

API = "https://api.github.com"
PR_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)")
CACHE = os.path.join(os.path.dirname(config.CFG["paths"]["cache"]), "pr-cache.json")
CLOSED_EVERY = 6 * 3600
THREADS_EVERY = 300      # resolving a thread does not change the review comments' ETag
MAX_PAGES = 20

THREAD_FIELDS = """
  id isResolved isOutdated path line originalLine
  comments(first: 100) {
    pageInfo { hasNextPage endCursor }
    nodes { databaseId author { login } body createdAt url diffHunk }
  }"""

THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { %s }
      }
    }
  }
}""" % THREAD_FIELDS

MORE_COMMENTS_QUERY = """
query($id: ID!, $after: String) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { databaseId author { login } body createdAt url diffHunk }
      }
    }
  }
}"""


def key_of(url):
    m = PR_URL.match(url or "")
    return "%s/%s#%s" % (m.group(1), m.group(2), m.group(3)) if m else ""


def parse_key(key):
    repo, n = key.rsplit("#", 1)
    owner, name = repo.split("/", 1)
    return owner, name, int(n)


# ---------------------------------------------------------------- HTTP

def _next_link(header):
    """The rel="next" URL of a Link header, or None."""
    for part in (header or "").split(","):
        m = re.match(r'\s*<([^>]+)>\s*;\s*rel="next"', part)
        if m:
            return m.group(1)
    return None


def _gh_token():
    gh = shutil.which("gh")
    if not gh:
        raise RuntimeError("gh is not installed")
    r = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=15)
    tok = r.stdout.strip()
    if r.returncode or not tok:
        raise RuntimeError("gh is not logged in (gh auth login)")
    return tok


def urllib_transport(method, url, headers, body=None, timeout=30):
    """(status, headers, bytes) for one request."""
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as ex:
        return ex.code, dict(ex.headers or {}), ex.read() or b""


class Client:
    """REST with ETags, and GraphQL. transport and token are injectable for tests."""

    def __init__(self, transport=urllib_transport, token=_gh_token):
        self.transport, self.token_fn = transport, token
        self._token = None
        self.etags = {}                    # url -> {"etag", "body"}
        self.rate = {"remaining": None, "reset": None, "graphql_remaining": None}
        self.calls = {"200": 0, "304": 0, "error": 0}
        self.lock = threading.Lock()

    def _headers(self):
        if self._token is None:
            self._token = self.token_fn()
        return {"Authorization": "Bearer " + self._token, "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "worklog-desk"}

    def _note_rate(self, h, key="remaining"):
        low = {k.lower(): v for k, v in h.items()}
        if "x-ratelimit-remaining" in low:
            with self.lock:
                self.rate[key] = int(low["x-ratelimit-remaining"])
                self.rate["reset"] = int(low.get("x-ratelimit-reset") or 0)

    def get(self, path):
        """(body, changed). An unchanged resource comes back from the cache."""
        body, changed, _ = self.get_page(path)
        return body, changed

    def get_page(self, path, _retried=False):
        """(body, changed, next page url or None). The next link is cached with
        the body, so an unchanged page still knows where the next one is."""
        url = path if path.startswith("http") else API + path
        h = self._headers()
        cached = self.etags.get(url)
        if cached and cached.get("etag"):
            h["If-None-Match"] = cached["etag"]
        status, rh, data = self.transport("GET", url, h)
        if status == 401 and not _retried:                 # a rotated token: read it again, once
            self._token = None
            return self.get_page(path, _retried=True)
        self._note_rate(rh)
        if status == 304 and cached:
            with self.lock:
                self.calls["304"] += 1
            return cached["body"], False, cached.get("next")
        if status != 200:
            with self.lock:
                self.calls["error"] += 1
            raise RuntimeError("GET %s: HTTP %s %s" % (path, status, data[:200].decode("utf-8", "replace")))
        body = json.loads(data or b"null")
        low = {k.lower(): v for k, v in rh.items()}
        nxt = _next_link(low.get("link", ""))
        with self.lock:
            self.etags[url] = {"etag": low.get("etag"), "body": body, "next": nxt}
            self.calls["200"] += 1
        return body, True, nxt

    def get_all(self, path, key=None):
        """Every page of a list endpoint, following Link rel="next". Returns
        (items, changed): items is the concatenated list, or the concatenated
        `key` list for endpoints that wrap it ({"check_runs": [...]})."""
        items, changed, url = [], False, path
        for _ in range(MAX_PAGES):
            body, ch, nxt = self.get_page(url)
            changed = changed or ch
            items += (body or {}).get(key) or [] if key else body or []
            if not nxt:
                break
            url = nxt
        return items, changed

    def graphql(self, query, variables):
        h = dict(self._headers(), **{"Content-Type": "application/json"})
        status, rh, data = self.transport("POST", API + "/graphql", h,
                                          json.dumps({"query": query, "variables": variables}).encode())
        self._note_rate(rh, "graphql_remaining")
        if status != 200:
            raise RuntimeError("GraphQL: HTTP %s" % status)
        out = json.loads(data)
        if out.get("errors"):
            raise RuntimeError("GraphQL: %s" % out["errors"][0].get("message", "error"))
        return out["data"]


# ---------------------------------------------------------------- reading one PR

def _pull_summary(p):
    return {"title": p.get("title", ""), "state": p.get("state", ""), "merged": bool(p.get("merged")),
            "draft": bool(p.get("draft")), "head_sha": (p.get("head") or {}).get("sha", ""),
            "head_ref": (p.get("head") or {}).get("ref", ""), "base_ref": (p.get("base") or {}).get("ref", ""),
            "mergeable": p.get("mergeable"), "mergeable_state": p.get("mergeable_state") or "unknown",
            "additions": p.get("additions", 0), "deletions": p.get("deletions", 0),
            "changed_files": p.get("changed_files", 0), "created_at": p.get("created_at", ""),
            "updated_at": p.get("updated_at", ""), "merged_at": p.get("merged_at") or "",
            "closed_at": p.get("closed_at") or "", "author": (p.get("user") or {}).get("login", ""),
            "merged_by": (p.get("merged_by") or {}).get("login", ""),
            "comments": p.get("comments", 0), "review_comments": p.get("review_comments", 0),
            "url": p.get("html_url", ""), "auto_merge": bool(p.get("auto_merge")),
            "requested": [r.get("login", "") for r in p.get("requested_reviewers") or []]}


FAILED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "error"}


def summarise_checks(runs, status):
    """check runs + legacy commit statuses -> counts and names, plus when the
    last one finished and when the last failure finished (for the Digest)."""
    items = []
    for r in (runs or {}).get("check_runs") or []:
        at = r.get("completed_at") or ""
        if r.get("status") != "completed":
            items.append((r.get("name", ""), "pending", ""))
        elif r.get("conclusion") in FAILED:
            items.append((r.get("name", ""), "failed", at))
        else:
            items.append((r.get("name", ""), "passed", at))      # success, neutral, skipped
    for s in (status or {}).get("statuses") or []:
        st, at = s.get("state"), s.get("updated_at") or ""
        items.append((s.get("context", ""), "pending" if st == "pending" else "failed" if st in FAILED else "passed",
                      "" if st == "pending" else at))
    out = {"total": len(items), "passed": 0, "failed": 0, "pending": 0, "failed_names": [], "names": [],
           "completed_at": "", "failed_at": ""}
    for name, st, at in items:
        out[st] += 1
        out["names"].append(name)
        out["completed_at"] = max(out["completed_at"], at)
        if st == "failed":
            out["failed_names"].append(name)
            out["failed_at"] = max(out["failed_at"], at)
    return out


def summarise_reviews(reviews):
    """The latest decisive review per reviewer -> decision and who."""
    latest = {}
    for r in reviews or []:
        who, st = (r.get("user") or {}).get("login", ""), r.get("state", "")
        if st in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[who] = st
        elif st == "COMMENTED" and who not in latest:
            latest[who] = st
    changes = [w for w, s in latest.items() if s == "CHANGES_REQUESTED"]
    approved = [w for w, s in latest.items() if s == "APPROVED"]
    commented = [w for w, s in latest.items() if s == "COMMENTED"]
    decision = "changes" if changes else "approved" if approved else "commented" if commented else "none"
    events = sorted(({"who": (r.get("user") or {}).get("login", ""), "state": r.get("state", ""),
                      "at": r.get("submitted_at") or ""} for r in reviews or []
                     if r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED") and r.get("submitted_at")),
                    key=lambda e: e["at"])[-20:]
    return {"decision": decision, "changes": changes, "approved": approved, "commented": commented,
            "events": events}


def fetch_threads(client, owner, name, n):
    """Every review thread of a PR, every comment of each, through GraphQL
    cursors. Returns the summarised threads."""
    nodes, after = [], None
    for _ in range(MAX_PAGES):
        data = client.graphql(THREADS_QUERY, {"owner": owner, "name": name, "number": n, "after": after})
        conn = (((data or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        nodes += conn.get("nodes") or []
        page = conn.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    for t in nodes:
        comments = t.get("comments") or {}
        page = comments.get("pageInfo") or {}
        for _ in range(MAX_PAGES):
            if not page.get("hasNextPage") or not t.get("id"):
                break
            more = (client.graphql(MORE_COMMENTS_QUERY, {"id": t["id"], "after": page.get("endCursor")}) or {})
            more = ((more.get("node") or {}).get("comments")) or {}
            comments.setdefault("nodes", []).extend(more.get("nodes") or [])
            page = more.get("pageInfo") or {}
    return summarise_threads(nodes)


def summarise_threads(nodes):
    out = []
    for t in nodes or []:
        cs = [c for c in (t.get("comments") or {}).get("nodes") or []]
        if not cs:
            continue
        first = cs[0]
        out.append({"id": str(first.get("databaseId")), "resolved": bool(t.get("isResolved")),
                    "outdated": bool(t.get("isOutdated")), "path": t.get("path") or "",
                    "line": t.get("line") or t.get("originalLine"),
                    "author": ((first.get("author") or {}).get("login") or "ghost"),
                    "body": first.get("body", ""), "at": first.get("createdAt", ""), "url": first.get("url", ""),
                    "hunk": "\n".join((first.get("diffHunk") or "").splitlines()[-6:]),
                    "replies": [{"author": (c.get("author") or {}).get("login") or "ghost", "body": c.get("body", ""),
                                 "at": c.get("createdAt", "")}
                                for c in cs[1:]]})
    return out


def kind_of(rec):
    """One state per PR, in the order that decides what you do next."""
    p = rec.get("pull") or {}
    if p.get("merged"):
        return "merged"
    if p.get("state") == "closed":
        return "closed"
    if p.get("draft"):
        return "draft"
    c, rv = rec.get("checks") or {}, (rec.get("reviews") or {}).get("decision")
    if c.get("failed"):
        return "failing"
    if rv == "changes":
        return "changes"
    if p.get("mergeable_state") == "dirty":
        return "conflicts"
    if c.get("pending"):
        return "running"
    if p.get("mergeable_state") == "behind":
        return "behind"
    if p.get("mergeable_state") in ("clean", "has_hooks", "unstable"):
        return "ready"
    return "review"


KIND_LABELS = {"ready": "Ready to merge", "changes": "Changes requested", "failing": "Checks failing",
               "conflicts": "Has conflicts", "behind": "Behind base", "running": "Checks running",
               "review": "Waiting for review", "draft": "Draft", "merged": "Merged", "closed": "Closed",
               "error": "Couldn't read"}


def refresh_one(client, rec, force_threads=False, now=None):
    """A fresh copy of one PR record. The input is never changed, so readers
    never see a new head commit next to the old commit's checks; the tracker
    publishes the copy whole."""
    now = now or time.time()
    new = copy.deepcopy(rec)
    owner, name, n = parse_key(new["key"])
    base = "/repos/%s/%s" % (owner, name)
    pull, _ = client.get("%s/pulls/%d" % (base, n))
    new["pull"] = _pull_summary(pull)
    new["error"] = ""
    if new["pull"]["state"] == "open":
        sha = new["pull"]["head_sha"]
        runs, _ = client.get_all("%s/commits/%s/check-runs?per_page=100" % (base, sha), key="check_runs")
        statuses, _ = client.get_all("%s/commits/%s/status?per_page=100" % (base, sha), key="statuses")
        new["checks"] = summarise_checks({"check_runs": runs}, {"statuses": statuses})
        reviews, _ = client.get_all("%s/pulls/%d/reviews?per_page=100" % (base, n))
        new["reviews"] = summarise_reviews(reviews)
        _, comments_changed = client.get_all("%s/pulls/%d/comments?per_page=100" % (base, n))
        due = (force_threads or comments_changed or new.get("threads_stale") or "threads" not in new
               or now - new.get("threads_at", 0) >= THREADS_EVERY)
        if due:
            try:
                new["threads"] = fetch_threads(client, owner, name, n)
                new["threads_at"], new["threads_stale"] = now, False
            except RuntimeError as ex:                  # keep the old threads; retry next time
                new["threads_stale"] = True
                new["error"] = "review threads: %s" % str(ex)[:150]
    new["kind"] = kind_of(new)
    new["at"] = now
    return new


# ---------------------------------------------------------------- the tracker

class Tracker:
    """Keeps every tracked PR fresh in the background."""

    def __init__(self, client=None):
        self.client = client
        self.recs = {}
        self.lock = threading.Lock()
        self.thread = None
        self.checked = 0.0
        self.ok_at = 0.0                   # the last poll that read every PR it tried
        self.error = ""
        self._etags = {}
        self._key_locks = {}
        self._load()

    def _load(self):
        try:
            with open(CACHE) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return
        self.recs = d.get("prs", {})
        self._etags = d.get("etags", {})
        if self.client is not None:
            self.client.etags = self._etags

    def _client(self):
        """The REST client, created on first use with the saved ETags."""
        if self.client is None:
            self.client = Client()
            self.client.etags = self._etags
        return self.client

    def _save(self):
        """Write and publish under the lock, so two savers never share the .tmp file."""
        tmp = CACHE + ".tmp"
        etags = {}
        if self.client is not None:
            with self.client.lock:                     # get_page() adds to it under this lock
                etags = dict(self.client.etags)
        with self.lock:
            data = {"prs": self.recs, "etags": etags}
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, CACHE)

    def _lock_for(self, key):
        with self.lock:
            return self._key_locks.setdefault(key, threading.Lock())

    def _refresh_key(self, key, force_threads=False):
        """Refresh one PR on a copy and publish it whole. One refresh per PR at a time."""
        with self._lock_for(key):
            with self.lock:
                snapshot = copy.deepcopy(self.recs.get(key))
            if snapshot is None:
                raise KeyError("not a tracked pull request")
            try:
                new = refresh_one(self._client(), snapshot, force_threads=force_threads)
            except Exception as ex:                        # keep the last good state, note the error
                new = snapshot
                new["error"], new["at"] = str(ex)[:200], time.time()
            with self.lock:
                cur = self.recs.get(key) or {}
                for k in ("sessions", "opened_by", "linked_at"):     # tracking info may have moved on
                    if k in cur:
                        new[k] = cur[k]
                self.recs[key] = new
            return new

    def track(self, links):
        """links: {pr url: [(sid, ts), ...]} from the transcripts."""
        days = float(config.get("prs").get("track_days", 45))
        cut = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
        cut = cut.isoformat().replace("+00:00", "Z")
        by_key = {}                                    # a PR's URL variants (#discussion_r..) are one PR
        for url, seen in links.items():
            key = key_of(url)
            if key:
                by_key.setdefault(key, {"url": url, "seen": []})["seen"].extend(seen)
                if "#" not in url:
                    by_key[key]["url"] = url
        with self.lock:
            if by_key:                     # nothing scanned yet (first start-up scan) expires nothing
                for key in [k for k in self.recs if k not in by_key or
                            max((t or "" for _, t in by_key[k]["seen"]), default="") < cut]:
                    del self.recs[key]     # all its links are older than track_days, or gone
                    self._key_locks.pop(key, None)
            for key, v in by_key.items():
                url = v["url"]
                seen = sorted(v["seen"], key=lambda x: x[1] or "")
                rec = self.recs.get(key)
                if rec is None:
                    if (seen[-1][1] or "") < cut:
                        continue
                    rec = self.recs[key] = {"key": key, "url": url.split("#")[0], "at": 0}
                rec["sessions"] = [s for s, _ in seen]
                rec["opened_by"] = seen[0][0]
                rec["linked_at"] = seen[0][1]

    def due(self, now=None):
        now = now or time.time()
        every = float(config.get("prs").get("poll_seconds", 60))
        with self.lock:
            out = []
            for rec in self.recs.values():
                final = rec.get("kind") in ("merged", "closed")
                if now - rec.get("at", 0) >= (CLOSED_EVERY if final else every):
                    out.append(rec)
            return out

    def poll(self):
        todo = self.due()
        if not todo:
            return
        try:
            self._client()
        except RuntimeError as ex:                     # gh missing or logged out
            self.error = str(ex)
            return
        with ThreadPoolExecutor(max_workers=6) as ex:
            done = list(ex.map(lambda rec: self._refresh_key(rec["key"]), todo))
        self.checked = time.time()
        errors = [r.get("error") for r in done if r.get("error")]
        if not errors:
            self.ok_at = self.checked
        self.error = ("%d of %d pull requests could not be read: %s" % (len(errors), len(done), errors[0])
                      if errors else "")
        self._save()

    def refresh(self, key):
        """A manual refresh: also re-reads the review threads."""
        rec = self._refresh_key(key, force_threads=True)
        self._save()
        return rec

    def start(self):
        if self.thread is not None:
            return

        def loop():
            while True:
                try:
                    self.poll()
                except Exception as ex:
                    self.error = "%s: %s" % (type(ex).__name__, str(ex)[:200])
                time.sleep(max(15.0, float(config.get("prs").get("poll_seconds", 60)) / 2))
        self.thread = threading.Thread(target=loop, daemon=True, name="github")
        self.thread.start()

    def status(self):
        c = self.client
        return {"checked": self.checked, "ok_at": self.ok_at, "error": self.error, "tracked": len(self.recs),
                "rate": dict(c.rate) if c else {}, "calls": dict(c.calls) if c else {}}

    def get(self, key):
        with self.lock:
            return dict(self.recs[key]) if key in self.recs else None

    def all(self):
        with self.lock:
            return [dict(r) for r in self.recs.values()]


_tracker = {"t": None}
_tracker_lock = threading.Lock()


def tracker():
    with _tracker_lock:                    # one tracker, however many requests arrive at start-up
        return _make_tracker()


def _make_tracker():
    if _tracker["t"] is None:
        fixture = config.get("prs").get("fixture")
        t = Tracker(client=None)
        if fixture or config.get("desk").get("demo"):    # demo and tests: never call GitHub
            t.recs = {}
            if fixture:
                with open(config.path(fixture)) as f:
                    t.recs = json.load(f)
            t.checked = time.time()
            t.start = lambda: None
            t.poll = lambda: None
            t.refresh = lambda key: t.recs[key]
            t._save = lambda: None
        _tracker["t"] = t
    return _tracker["t"]


# ---------------------------------------------------------------- acting

def prompt_for(rec, ids, note=""):
    """The prompt that sends selected review threads to the session."""
    p = rec.get("pull") or {}
    threads = [t for t in rec.get("threads") or [] if t["id"] in ids and not t.get("resolved")]
    if not threads:
        raise ValueError("pick at least one open comment")
    out = ["Please address these review comments on %s (%s)." % (p.get("url") or rec["url"], p.get("title", "")), ""]
    for i, t in enumerate(threads, 1):
        where = "%s line %s" % (t["path"], t["line"]) if t.get("line") else t["path"]
        out.append("%d. @%s on %s:" % (i, t["author"], where))
        out += ["   " + line for line in t["body"].splitlines() or [""]]
        if t.get("hunk"):
            out += ["   ```", *("   " + line for line in t["hunk"].splitlines()), "   ```"]
        for r in t.get("replies") or []:
            out.append("   Reply from @%s: %s" % (r["author"], r["body"].replace("\n", " ")[:400]))
        out.append("   %s" % t["url"])
        out.append("")
    if note.strip():
        out += ["Also: " + note.strip(), ""]
    out.append("Push the fixes to the same branch when done.")
    return "\n".join(out)


def merge_argv(rec, method, head_sha, delete_branch=False, auto=False):
    """gh pr merge, pinned to the head commit that was on screen."""
    if method not in ("squash", "merge", "rebase"):
        raise ValueError("method is squash, merge or rebase")
    if not re.fullmatch(r"[0-9a-f]{40}", head_sha or ""):
        raise ValueError("the head commit is required")
    owner, name, n = parse_key(rec["key"])
    argv = ["gh", "pr", "merge", str(n), "-R", "%s/%s" % (owner, name), "--" + method,
            "--match-head-commit", head_sha]
    if delete_branch:
        argv.append("--delete-branch")
    if auto:
        argv.append("--auto")
    assert "--admin" not in argv
    return argv


def merge(rec, method, head_sha, delete_branch=False, auto=False, run=subprocess.run):
    """Run the merge. Refuses when the head moved since it was shown."""
    p = rec.get("pull") or {}
    if p.get("state") != "open":
        raise ValueError("the pull request is not open")
    if head_sha != p.get("head_sha"):
        raise ValueError("the branch moved since it was shown (now %s); reload and check again"
                         % (p.get("head_sha") or "?")[:7])
    argv = merge_argv(rec, method, head_sha, delete_branch, auto)
    argv[0] = shutil.which("gh") or "gh"
    cwd = os.path.join(tempfile.gettempdir(), "worklog-desk-gh")       # not a git repo
    os.makedirs(cwd, exist_ok=True)
    try:
        r = run(argv, capture_output=True, text=True, timeout=120, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise RuntimeError("gh pr merge did not finish within 120 s; refresh the pull request: "
                           "GitHub may have merged it anyway")
    except OSError as ex:
        raise RuntimeError("could not run gh: %s" % ex)
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    if r.returncode:
        raise RuntimeError(out[:500] or "gh pr merge failed")
    return {"ok": True, "output": out[:500], "command": " ".join(["gh"] + argv[1:])}
