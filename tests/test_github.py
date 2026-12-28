import datetime
import json
import os
import unittest
from unittest import mock

from desk import sessions
from desk import github

SHA = "ab" * 20


class FakeTransport:
    """Answers by path; remembers calls. ETag "e-<path>" on every 200; a 304 when
    the request carries that ETag and the path is not listed in `changed`."""

    def __init__(self, bodies, links=None, on_get=None):
        self.bodies, self.calls, self.changed = bodies, [], set()
        self.links, self.on_get = links or {}, on_get

    def __call__(self, method, url, headers, body=None):
        path = url.replace(github.API, "")
        self.calls.append((method, path, headers.get("If-None-Match")))
        if method == "POST":
            g = self.bodies["graphql"]
            data = g(json.loads(body)["variables"]) if callable(g) else g
            if isinstance(data, Exception):
                return 502, {}, b""
            return 200, {"X-RateLimit-Remaining": "4990"}, json.dumps(data).encode()
        if self.on_get:
            self.on_get(path)
        etag = "e-" + path
        if headers.get("If-None-Match") == etag and path not in self.changed:
            return 304, {"X-RateLimit-Remaining": "4999"}, b""
        if path not in self.bodies:
            return 404, {}, b'{"message":"Not Found"}'
        h = {"ETag": etag, "X-RateLimit-Remaining": "4998"}
        if path in self.links:
            h["Link"] = '<%s%s>; rel="next", <%s/last>; rel="last"' % (github.API, self.links[path], github.API)
        return 200, h, json.dumps(self.bodies[path]).encode()


def bodies(state="open", merged=False, mergeable_state="clean"):
    base = "/repos/o/r"
    return {
        base + "/pulls/7": {"title": "Fix it", "state": state, "merged": merged, "draft": False,
                            "head": {"sha": SHA, "ref": "fix"}, "base": {"ref": "main"},
                            "mergeable_state": mergeable_state, "html_url": "https://github.com/o/r/pull/7",
                            "user": {"login": "me"}, "created_at": "2026-11-20T10:00:00Z"},
        base + "/commits/%s/check-runs?per_page=100" % SHA: {"check_runs": [
            {"name": "lint", "status": "completed", "conclusion": "success"},
            {"name": "test", "status": "completed", "conclusion": "skipped"}]},
        base + "/commits/%s/status?per_page=100" % SHA: {"statuses": [{"context": "ci", "state": "success"}]},
        base + "/pulls/7/reviews?per_page=100": [{"user": {"login": "dana"}, "state": "APPROVED"}],
        base + "/pulls/7/comments?per_page=100": [{"id": 1}],
        "graphql": {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
            {"isResolved": False, "isOutdated": False, "path": "a.py", "line": 3, "comments": {"nodes": [
                {"databaseId": 11, "author": {"login": "dana"}, "body": "Rename this.", "createdAt": "2026-11-20T11:00:00Z",
                 "url": "https://github.com/o/r/pull/7#discussion_r11", "diffHunk": "@@\n-x = 1\n+y = 1"},
                {"databaseId": 12, "author": {"login": "me"}, "body": "Will do."}]}},
            {"isResolved": True, "isOutdated": False, "path": "b.py", "line": 9, "comments": {"nodes": [
                {"databaseId": 21, "author": None, "body": "Typo.", "createdAt": "", "url": "", "diffHunk": ""}]}},
        ]}}}}},
    }


class ClientTest(unittest.TestCase):
    def test_etag_reuse_and_rate(self):
        t = FakeTransport(bodies())
        c = github.Client(transport=t, token=lambda: "tok")
        body, changed = c.get("/repos/o/r/pulls/7")
        self.assertTrue(changed)
        body2, changed2 = c.get("/repos/o/r/pulls/7")
        self.assertEqual((body2, changed2), (body, False))
        self.assertEqual(t.calls[1][2], "e-/repos/o/r/pulls/7")
        self.assertEqual(c.calls, {"200": 1, "304": 1, "error": 0})
        self.assertEqual(c.rate["remaining"], 4999)

    def test_rotated_token_is_read_again_once(self):
        tokens = iter(["old", "new"])
        seen = []

        def transport(method, url, headers, body=None):
            seen.append(headers["Authorization"])
            return (401, {}, b"") if headers["Authorization"] == "Bearer old" else (200, {}, b"{}")
        c = github.Client(transport=transport, token=lambda: next(tokens))
        self.assertEqual(c.get("/x"), ({}, True))
        self.assertEqual(seen, ["Bearer old", "Bearer new"])

    def test_errors_raise(self):
        c = github.Client(transport=FakeTransport({}), token=lambda: "tok")
        with self.assertRaises(RuntimeError):
            c.get("/repos/o/r/pulls/404")


class EdgeCases1Test(unittest.TestCase):
    """Edge cases, set 1."""

    def test_a_persistent_401_is_retried_once(self):
        calls = []

        def transport(method, url, headers, body=None):
            calls.append(headers["Authorization"])
            return 401, {}, b""
        c = github.Client(transport=transport, token=lambda: "revoked")
        with self.assertRaises(RuntimeError):
            c.get("/x")
        self.assertEqual(len(calls), 2)

    def test_list_endpoints_follow_every_page(self):
        b = bodies()
        runs = "/repos/o/r/commits/%s/check-runs?per_page=100" % SHA
        reviews = "/repos/o/r/pulls/7/reviews?per_page=100"
        b[runs + "&page=2"] = {"check_runs": [{"name": "e2e", "status": "completed", "conclusion": "failure"}]}
        b[reviews] = [{"user": {"login": "dana"}, "state": "CHANGES_REQUESTED"}]
        b[reviews + "&page=2"] = [{"user": {"login": "dana"}, "state": "APPROVED"}]
        t = FakeTransport(b, links={runs: runs + "&page=2", reviews: reviews + "&page=2"})
        c = github.Client(transport=t, token=lambda: "tok")
        rec = github.refresh_one(c, {"key": "o/r#7", "url": ""})
        self.assertEqual((rec["checks"]["total"], rec["checks"]["failed_names"]), (4, ["e2e"]))   # 2 + 1 runs, 1 status
        self.assertEqual(rec["reviews"]["decision"], "approved")      # the later approval on page 2 wins
        self.assertEqual(rec["kind"], "failing")
        items, changed = c.get_all(reviews)                            # all 304 now, pages still followed
        self.assertEqual((len(items), changed), (2, False))

    def test_threads_and_comments_are_paginated(self):
        def node(i, resolved=False, more=False):
            return {"id": "T%d" % i, "isResolved": resolved, "path": "f.py", "line": i,
                    "comments": {"pageInfo": {"hasNextPage": more, "endCursor": "c%d" % i},
                                 "nodes": [{"databaseId": i, "author": {"login": "a"}, "body": "b%d" % i}]}}

        def graphql(v):
            if "id" in v:                                            # more comments of one thread
                return {"data": {"node": {"comments": {"pageInfo": {"hasNextPage": False},
                                                       "nodes": [{"databaseId": 99, "author": {"login": "z"}, "body": "late"}]}}}}
            if v.get("after") is None:
                return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "p1"}, "nodes": [node(1, resolved=True)]}}}}}
            return {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": False}, "nodes": [node(2, more=True)]}}}}}
        c = github.Client(transport=FakeTransport({"graphql": graphql}), token=lambda: "tok")
        threads = github.fetch_threads(c, "o", "r", 7)
        self.assertEqual([(t["id"], t["resolved"]) for t in threads], [("1", True), ("2", False)])
        self.assertEqual(threads[1]["replies"], [{"author": "z", "body": "late", "at": ""}])

    def test_threads_are_reread_when_due_and_after_a_failure(self):
        b = bodies()
        good = b["graphql"]
        t = FakeTransport(b)
        c = github.Client(transport=t, token=lambda: "tok")
        posts = lambda: sum(1 for m, _, _ in t.calls if m == "POST")
        rec = github.refresh_one(c, {"key": "o/r#7", "url": ""}, now=1000)
        self.assertEqual(posts(), 1)
        rec = github.refresh_one(c, rec, now=1000 + 60)                 # comments unchanged, not due
        self.assertEqual(posts(), 1)
        rec = github.refresh_one(c, rec, now=1000 + github.THREADS_EVERY)   # resolving changes no ETag: re-read
        self.assertEqual(posts(), 2)
        b["graphql"] = RuntimeError("boom")
        rec = github.refresh_one(c, rec, force_threads=True, now=2000)
        self.assertTrue(rec["threads_stale"])
        self.assertEqual(len(rec["threads"]), 2)                        # the old threads are kept
        b["graphql"] = good
        rec = github.refresh_one(c, rec, now=2010)                       # 304 comments, but still retried
        self.assertFalse(rec["threads_stale"])
        self.assertEqual(posts(), 4)

    def test_readers_never_see_a_half_refreshed_pr(self):
        old = {"key": "o/r#7", "url": "", "kind": "ready", "pull": {"head_sha": "old", "state": "open"},
               "checks": {"total": 1, "passed": 1}, "sessions": ["s"], "opened_by": "s"}
        seen = []
        tr = github.Tracker(client=None)
        t = FakeTransport(bodies(), on_get=lambda path: seen.append(tr.get("o/r#7")["pull"]["head_sha"])
                          if "check-runs" in path else None)
        tr.client = github.Client(transport=t, token=lambda: "tok")
        tr.recs = {"o/r#7": old}
        new = tr._refresh_key("o/r#7")
        self.assertEqual(seen, ["old"])                                  # mid-refresh: still the old snapshot
        self.assertEqual(tr.get("o/r#7")["pull"]["head_sha"], SHA)
        self.assertEqual(new["opened_by"], "s")
        self.assertEqual(old["pull"]["head_sha"], "old")                 # the input was not changed

    def test_concurrent_saves_and_one_tracker(self):
        import threading
        tr = github.Tracker(client=None)
        tr.recs = {"o/r#7": {"key": "o/r#7"}}
        errors = []

        def save():
            try:
                tr._save()
            except Exception as ex:
                errors.append(ex)
        ts = [threading.Thread(target=save) for _ in range(20)]
        [x.start() for x in ts]
        [x.join() for x in ts]
        self.assertEqual(errors, [])
        saved = github._tracker["t"]
        try:
            github._tracker["t"] = None
            got = []
            ts = [threading.Thread(target=lambda: got.append(github.tracker())) for _ in range(10)]
            [x.start() for x in ts]
            [x.join() for x in ts]
            self.assertEqual(len({id(x) for x in got}), 1)
        finally:
            github._tracker["t"] = saved


class EdgeCases2Test(unittest.TestCase):
    """Edge cases, set 2."""

    def test_resolved_threads_are_never_sent(self):
        rec = dict(REC, threads=[dict(REC["threads"][0], resolved=True), REC["threads"][1]])
        p = github.prompt_for(rec, ["11", "12"])
        self.assertNotIn("@dana", p)
        self.assertIn("@sam", p)
        with self.assertRaises(ValueError):
            github.prompt_for(rec, ["11"])

    def test_url_variants_count_as_one_pr(self):
        t = github.Tracker(client=None)
        t.recs = {}
        now = datetime.datetime.now(datetime.timezone.utc)
        iso = lambda h: (now - datetime.timedelta(hours=h)).isoformat().replace("+00:00", "Z")
        t.track({"https://github.com/o/r/pull/1": [("later", iso(1))],
                 "https://github.com/o/r/pull/1#discussion_r9": [("opener", iso(5))]})
        self.assertEqual(list(t.recs), ["o/r#1"])
        rec = t.recs["o/r#1"]
        self.assertEqual((rec["opened_by"], rec["sessions"]), ("opener", ["opener", "later"]))
        self.assertEqual(rec["url"], "https://github.com/o/r/pull/1")

    def test_saving_while_the_poller_adds_etags(self):
        import threading
        tr = github.Tracker(client=github.Client(transport=FakeTransport({}), token=lambda: "tok"))
        tr.recs = {"o/r#7": {"key": "o/r#7"}}
        # a large cache makes each dump long enough for the writer to change it mid-way
        tr.client.etags = {"p%d" % i: {"etag": "e", "body": [i], "next": None} for i in range(5000)}
        stop, errors = threading.Event(), []

        def writer():                                   # adds and removes, so the size keeps changing
            i = 0
            while not stop.is_set():
                with tr.client.lock:
                    k = "u%d" % (i % 300)
                    if k in tr.client.etags:
                        del tr.client.etags[k]
                    else:
                        tr.client.etags[k] = {"etag": "e", "body": [], "next": None}
                i += 1
        w = threading.Thread(target=writer)
        w.start()
        try:
            for _ in range(40):
                try:
                    tr._save()
                except Exception as ex:
                    errors.append(ex)
        finally:
            stop.set()
            w.join()
        self.assertEqual(errors, [])


class EdgeCases3Test(unittest.TestCase):
    """Edge cases, set 3."""

    def test_records_expire_after_the_tracking_window(self):
        t = github.Tracker(client=None)
        now = datetime.datetime.now(datetime.timezone.utc)
        iso = lambda days: (now - datetime.timedelta(days=days)).isoformat().replace("+00:00", "Z")
        t.recs = {"o/r#1": {"key": "o/r#1", "kind": "merged"}, "o/r#2": {"key": "o/r#2", "kind": "ready"},
                  "o/r#3": {"key": "o/r#3", "kind": "merged"}}
        t.track({})                                                     # first scan still running: keep all
        self.assertEqual(len(t.recs), 3)
        t.track({"https://github.com/o/r/pull/1": [("s", iso(400))],    # aged out
                 "https://github.com/o/r/pull/2": [("s", iso(400)), ("s", iso(1))]})   # one recent link: kept
        self.assertEqual(sorted(t.recs), ["o/r#2"])                     # #3 has no links left at all

    def test_a_partial_read_failure_is_reported(self):
        b = bodies()
        t = github.Tracker(client=github.Client(transport=FakeTransport(b), token=lambda: "tok"))
        t.recs = {"o/r#7": {"key": "o/r#7", "url": "", "at": 0}, "o/r#8": {"key": "o/r#8", "url": "", "at": 0}}
        with mock.patch.object(t, "_save"):
            t.poll()
        self.assertEqual(t.recs["o/r#7"]["kind"], "ready")
        self.assertIn("HTTP 404", t.recs["o/r#8"]["error"])
        self.assertTrue(t.status()["error"].startswith("1 of 2 pull requests could not be read"))
        row = sessions._pr_row(t.recs["o/r#8"], {})
        self.assertEqual((row["kind"], row["label"], row["title"]), ("error", "Couldn't read", "o/r#8"))
        self.assertEqual(t.status()["ok_at"], 0.0)                       # a partial failure is no success
        t.recs = {"o/r#7": dict(t.recs["o/r#7"], at=0)}
        with mock.patch.object(t, "_save"):
            t.poll()
        self.assertEqual((t.status()["error"], t.status()["ok_at"]), ("", t.status()["checked"]))

    def test_gh_that_cannot_start_or_times_out_is_an_error(self):
        import subprocess

        def missing(argv, **kw):
            raise FileNotFoundError("gh")

        def slow(argv, **kw):
            raise subprocess.TimeoutExpired(argv, 120)
        with self.assertRaises(RuntimeError) as cm:
            github.merge(REC, "squash", SHA, run=missing)
        self.assertIn("could not run gh", str(cm.exception))
        with self.assertRaises(RuntimeError) as cm:
            github.merge(REC, "squash", SHA, run=slow)
        self.assertIn("refresh", str(cm.exception))


class SummaryTest(unittest.TestCase):
    def test_checks(self):
        c = github.summarise_checks({"check_runs": [
            {"name": "a", "status": "in_progress"}, {"name": "b", "status": "completed", "conclusion": "failure"},
            {"name": "c", "status": "completed", "conclusion": "neutral"}]},
            {"statuses": [{"context": "ci", "state": "error"}, {"context": "cd", "state": "pending"}]})
        self.assertEqual((c["total"], c["passed"], c["failed"], c["pending"]), (5, 1, 2, 2))
        self.assertEqual(c["failed_names"], ["b", "ci"])

    def test_reviews_latest_decisive_per_reviewer(self):
        r = github.summarise_reviews([
            {"user": {"login": "a"}, "state": "CHANGES_REQUESTED"}, {"user": {"login": "a"}, "state": "APPROVED"},
            {"user": {"login": "a"}, "state": "COMMENTED"}, {"user": {"login": "b"}, "state": "COMMENTED"}])
        self.assertEqual((r["decision"], r["approved"], r["commented"]), ("approved", ["a"], ["b"]))
        r = github.summarise_reviews([{"user": {"login": "a"}, "state": "APPROVED"},
                                      {"user": {"login": "b"}, "state": "CHANGES_REQUESTED"}])
        self.assertEqual(r["decision"], "changes")
        self.assertEqual(github.summarise_reviews([])["decision"], "none")

    def test_kind_order(self):
        def k(**kw):
            pull = {"state": "open", "mergeable_state": kw.pop("ms", "clean"), "draft": kw.pop("draft", False),
                    "merged": kw.pop("merged", False)}
            if kw.pop("closed", False):
                pull["state"] = "closed"
            return github.kind_of({"pull": pull, "checks": kw.pop("checks", {}), "reviews": {"decision": kw.pop("rv", "none")}})
        self.assertEqual(k(), "ready")
        self.assertEqual(k(merged=True, closed=True), "merged")
        self.assertEqual(k(closed=True), "closed")
        self.assertEqual(k(draft=True, checks={"failed": 1}), "draft")
        self.assertEqual(k(checks={"failed": 1}, rv="changes"), "failing")
        self.assertEqual(k(rv="changes", ms="dirty"), "changes")
        self.assertEqual(k(ms="dirty"), "conflicts")
        self.assertEqual(k(checks={"pending": 2}), "running")
        self.assertEqual(k(ms="behind"), "behind")
        self.assertEqual(k(ms="blocked"), "review")


class RefreshTest(unittest.TestCase):
    def test_open_pr_and_threads_only_when_comments_change(self):
        t = FakeTransport(bodies())
        c = github.Client(transport=t, token=lambda: "tok")
        rec = github.refresh_one(c, {"key": "o/r#7", "url": "https://github.com/o/r/pull/7"})
        self.assertEqual(rec["kind"], "ready")
        self.assertEqual(rec["checks"]["passed"], 3)
        self.assertEqual(rec["reviews"]["decision"], "approved")
        self.assertEqual([(x["id"], x["resolved"], x["author"]) for x in rec["threads"]],
                         [("11", False, "dana"), ("21", True, "ghost")])
        self.assertEqual(rec["threads"][0]["replies"], [{"author": "me", "body": "Will do.", "at": ""}])
        posts = lambda: sum(1 for m, _, _ in t.calls if m == "POST")
        self.assertEqual(posts(), 1)
        github.refresh_one(c, rec)                                     # nothing changed: all 304, no GraphQL
        self.assertEqual(posts(), 1)
        t.changed.add("/repos/o/r/pulls/7/comments?per_page=100")
        github.refresh_one(c, rec)
        self.assertEqual(posts(), 2)

    def test_merged_pr_skips_the_rest(self):
        t = FakeTransport(bodies(state="closed", merged=True))
        rec = github.refresh_one(github.Client(transport=t, token=lambda: "tok"), {"key": "o/r#7", "url": ""})
        self.assertEqual(rec["kind"], "merged")
        self.assertEqual(len(t.calls), 1)


class TrackerTest(unittest.TestCase):
    def test_track_window_and_opener(self):
        t = github.Tracker(client=github.Client(transport=FakeTransport({}), token=lambda: "tok"))
        t.recs = {}
        now = datetime.datetime.now(datetime.timezone.utc)
        iso = lambda days: (now - datetime.timedelta(days=days)).isoformat().replace("+00:00", "Z")
        t.track({"https://github.com/o/r/pull/1": [("late", iso(1)), ("first", iso(2))],
                 "https://github.com/o/r/pull/2": [("old", iso(400))],
                 "https://example.com/not-a-pr": [("x", iso(1))]})
        self.assertEqual(list(t.recs), ["o/r#1"])
        self.assertEqual(t.recs["o/r#1"]["opened_by"], "first")
        self.assertEqual(t.recs["o/r#1"]["sessions"], ["first", "late"])
        self.assertEqual(github.key_of("https://github.com/o/r/pull/12#issuecomment-1"), "o/r#12")


REC = {"key": "o/r#7", "url": "https://github.com/o/r/pull/7",
       "pull": {"state": "open", "head_sha": SHA, "title": "Fix it", "url": "https://github.com/o/r/pull/7"},
       "threads": [{"id": "11", "author": "dana", "path": "a.py", "line": 3, "body": "Rename this.",
                    "hunk": "+y = 1", "url": "https://github.com/o/r/pull/7#discussion_r11", "replies": []},
                   {"id": "12", "author": "sam", "path": "b.py", "line": None, "body": "Why?", "hunk": "",
                    "url": "u", "replies": [{"author": "me", "body": "Because."}]}]}


class ActingTest(unittest.TestCase):
    def test_prompt(self):
        p = github.prompt_for(REC, ["11"], note="keep the old name as an alias")
        self.assertIn("review comments on https://github.com/o/r/pull/7 (Fix it)", p)
        self.assertIn("1. @dana on a.py line 3:", p)
        self.assertIn("Rename this.", p)
        self.assertIn("+y = 1", p)
        self.assertIn("Also: keep the old name as an alias", p)
        self.assertNotIn("@sam", p)
        self.assertIn("Reply from @me: Because.", github.prompt_for(REC, ["12"]))
        with self.assertRaises(ValueError):
            github.prompt_for(REC, [])

    def test_merge_argv(self):
        argv = github.merge_argv(REC, "squash", SHA, delete_branch=True, auto=True)
        self.assertEqual(argv, ["gh", "pr", "merge", "7", "-R", "o/r", "--squash", "--match-head-commit", SHA,
                                "--delete-branch", "--auto"])
        self.assertNotIn("--admin", argv)
        with self.assertRaises(ValueError):
            github.merge_argv(REC, "octopus", SHA)
        with self.assertRaises(ValueError):
            github.merge_argv(REC, "merge", "")

    def test_merge_refuses_a_moved_head_or_closed_pr_and_runs_outside_git(self):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw["cwd"]))
            return mock.Mock(returncode=0, stdout="Merged", stderr="")
        with self.assertRaises(ValueError):
            github.merge(REC, "squash", "cd" * 20, run=run)
        closed = dict(REC, pull=dict(REC["pull"], state="closed"))
        with self.assertRaises(ValueError):
            github.merge(closed, "squash", SHA, run=run)
        self.assertEqual(calls, [])
        out = github.merge(REC, "rebase", SHA, run=run)
        self.assertTrue(out["ok"])
        argv, cwd = calls[0]
        self.assertIn("--rebase", argv)
        self.assertFalse(os.path.exists(os.path.join(cwd, ".git")))

        def failing(argv, **kw):
            return mock.Mock(returncode=1, stdout="", stderr="Pull request is not mergeable")
        with self.assertRaises(RuntimeError) as cm:
            github.merge(REC, "squash", SHA, run=failing)
        self.assertIn("not mergeable", str(cm.exception))


class DeskWithPrsTest(unittest.TestCase):
    def test_session_state_follows_the_pr(self):
        d = {"last_assistant_ts": "T1", "last_text": "Opened the PR.", "last_user_ts": "T0",
             "prs": [{"url": "https://github.com/o/r/pull/7", "ts": "T2"}]}
        merged = {"o/r#7": {"key": "o/r#7", "url": "https://github.com/o/r/pull/7", "kind": "merged"}}
        self.assertEqual(sessions.derive({"sid": "s"}, d, None, None, {}, None, merged)[:2], ("done", "o/r#7 merged"))
        ready = {"o/r#7": {"key": "o/r#7", "url": "https://github.com/o/r/pull/7", "kind": "ready",
                           "checks": {"total": 2, "passed": 2, "failed": 0}, "reviews": {"decision": "approved"},
                           "threads": [{"resolved": False}]}}
        kind, line, _ = sessions.derive({"sid": "s"}, d, None, None, {}, None, ready)
        self.assertEqual((kind, line), ("review", "o/r#7 · 2/2 checks · approved · 1 open comment"))
        stale = {"at": "T1", "needs": "review", "waiting": "PR is open"}
        self.assertEqual(sessions.derive({"sid": "s"}, d, None, None, stale, None, merged)[0], "done")

    def test_only_the_last_linked_pr_counts(self):
        d = {"last_assistant_ts": "T1", "last_text": "Opened another PR.", "last_user_ts": "T0",
             "prs": [{"url": "https://github.com/o/r/pull/7", "ts": "T0"}, {"url": "https://github.com/o/r/pull/8", "ts": "T2"}]}
        older_merged = {"o/r#7": {"key": "o/r#7", "url": "https://github.com/o/r/pull/7", "kind": "merged"}}
        kind, summary, _ = sessions.derive({"sid": "s"}, d, None, None, {}, None, older_merged)
        self.assertEqual((kind, summary), ("review", "PR o/r#8 is open"))    # #8 not read yet: no stand-in


class DigestFieldsTest(unittest.TestCase):
    """The times the Digest needs: when checks finished, when each review came."""

    def test_check_times(self):
        runs = {"check_runs": [
            {"name": "lint", "status": "completed", "conclusion": "success", "completed_at": "2026-11-20T10:05:00Z"},
            {"name": "tests", "status": "completed", "conclusion": "failure", "completed_at": "2026-11-20T10:09:00Z"},
            {"name": "e2e", "status": "in_progress", "completed_at": None}]}
        status = {"statuses": [{"context": "ci/legacy", "state": "success", "updated_at": "2026-11-20T10:07:00Z"}]}
        c = github.summarise_checks(runs, status)
        self.assertEqual((c["completed_at"], c["failed_at"]), ("2026-11-20T10:09:00Z", "2026-11-20T10:09:00Z"))
        self.assertEqual((c["passed"], c["failed"], c["pending"]), (2, 1, 1))
        self.assertEqual(github.summarise_checks({"check_runs": []}, {})["completed_at"], "")

    def test_review_events_in_order(self):
        reviews = [
            {"user": {"login": "lena"}, "state": "CHANGES_REQUESTED", "submitted_at": "2026-11-20T09:00:00Z"},
            {"user": {"login": "copilot-pull-request-reviewer[bot]"}, "state": "COMMENTED",
             "submitted_at": "2026-11-20T08:00:00Z"},
            {"user": {"login": "lena"}, "state": "APPROVED", "submitted_at": "2026-11-20T11:00:00Z"},
            {"user": {"login": "sam"}, "state": "PENDING"}]
        r = github.summarise_reviews(reviews)
        self.assertEqual([(e["who"], e["state"]) for e in r["events"]],
                         [("copilot-pull-request-reviewer[bot]", "COMMENTED"), ("lena", "CHANGES_REQUESTED"),
                          ("lena", "APPROVED")])
        self.assertEqual(r["decision"], "approved")

    def test_merged_by(self):
        p = github._pull_summary({"merged": True, "merged_by": {"login": "sam"}, "merged_at": "2026-11-20T12:00:00Z"})
        self.assertEqual((p["merged_by"], p["merged_at"]), ("sam", "2026-11-20T12:00:00Z"))
        self.assertEqual(github._pull_summary({"merged_by": None})["merged_by"], "")


if __name__ == "__main__":
    unittest.main()
