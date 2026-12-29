"""The Digest (digest.py), on the invented demo data. The demo's "Since you
left" is 14 hours ago (desk-state.json written by demo/make_desk_demo.py)."""
import datetime
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from desk import config
from desk import sessions
from desk import digest
from desk import github
from desk import server
from desk import auth

NOW = time.time()


def collect():
    for _ in range(100):
        payload, ctx = sessions._collect("")
        if payload["items"] and not payload["scanning"] and github.tracker().all():
            ctx["prs"] = {r["key"]: r for r in github.tracker().all()}
            return payload, ctx
        time.sleep(0.1)
    raise AssertionError("demo data never loaded")


def unseen(ctx):
    """The same context with nothing marked seen, so tests don't depend on order."""
    return dict(ctx, dd=dict(ctx["dd"], seen={}))


def keys(d, sec):
    return [it["key"] for s in d["sections"] if s["key"] == sec for it in s["items"]]


def titles(d, sec):
    return [it["title"] for s in d["sections"] if s["key"] == sec for it in s["items"]]


class ComposeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload, cls.ctx = collect()
        cls.items = cls.payload["items"]

    def compose(self, rng="away", **kw):
        return digest.compose(self.items, unseen(self.ctx), rng, kw.pop("now", None), **kw)

    def test_sections_since_you_left(self):
        d = self.compose()
        self.assertEqual(titles(d, "needs"), ["Nightly batch OOM", "Release notes generator",
                                              "Checkout p95 regression", "Node pool migration plan"])
        self.assertEqual(sorted(titles(d, "prs")), sorted([
            "#1288 Fix staging VPC drift", "#19 Node pool v2 migration runbook",
            "#77 Reindex on the v7 mapping with an alias swap", "#1279 Rotate API signing keys"]))
        self.assertEqual(titles(d, "done"), ["Staging VPC drift", "Rotate API signing keys"])
        self.assertEqual(titles(d, "failed"), ["Flaky deploy pipeline"])
        self.assertIn("2 sessions should start fresh", titles(d, "heads"))
        self.assertEqual(d["total"], sum(d["counts"].values()))

    def test_the_week_reaches_further_back(self):
        week = self.compose("week")
        if digest.window_start("week", time.time()) < time.time() - 30 * 3600:     # not on a Monday morning
            self.assertIn("Quarterly metrics for the board deck", titles(week, "done"))
        self.assertNotIn("Quarterly metrics for the board deck", titles(self.compose("day"), "done"))
        self.assertNotIn("Monthly cloud bill review", titles(week, "done"))       # 38 days ago and marked done

    def test_needs_you_ignores_the_window(self):
        later = self.compose(now=time.time() + 6 * 86400, with_jobs=False)
        self.assertEqual(len(titles(later, "needs")), 4)                         # still waiting is still news

    def test_pr_item_reads_like_a_sentence(self):
        d = self.compose()
        it = next(i for s in d["sections"] for i in s["items"] if i.get("pr") == "example-co/infra#1288")
        self.assertEqual(it["body"], "Opened. All 6 checks passed. Approved by dana-demo. "
                                     "dana-demo and priya-demo left 3 review comments. Ready to merge.")   # one in a resolved thread: still new
        self.assertEqual((it["cta"], it["href"]), ("Review and merge", "#prs/example-co/infra/1288"))
        self.assertEqual(it["sub"], "infra · from Staging VPC drift")
        self.assertEqual(it["extras"][0]["label"], "Send comments to the session")
        failing = next(i for s in d["sections"] for i in s["items"] if i.get("pr") == "example-co/search#77")
        self.assertEqual((failing["body"], failing["cta"]), ("Opened. 1 check failing: integration-tests.",
                                                            "See the failure"))

    def test_failed_session(self):
        it = next(i for s in self.compose()["sections"] for i in s["items"] if i["sec"] == "failed")
        self.assertEqual(it["body"], "Stopped on an API error (server_error, HTTP 529).")
        self.assertTrue(it["quote"].startswith("API Error: 529"))
        self.assertNotIn("state", it)
        self.assertNotIn("Flaky deploy pipeline", titles(self.compose(), "done"))

    def test_seen_hides_that_state_only(self):
        ctx = unseen(self.ctx)
        d = digest.compose(self.items, ctx, "away")
        k = keys(d, "prs")[0]
        ctx["dd"]["seen"] = {k: "now"}
        d2 = digest.compose(self.items, ctx, "away")
        self.assertNotIn(k, keys(d2, "prs"))
        self.assertEqual((d2["total"], d2["seen_hidden"]), (d["total"] - 1, 1))
        self.assertNotEqual(k.split("@")[1], "")                      # keyed on the PR's latest event

    def test_nothing_new(self):
        empty = {"dcat": {}, "prs": {}, "dd": {"done": {}, "seen": {}}, "usage": {"bars": []}}
        d = digest.compose([], empty, "day", with_jobs=False)
        self.assertEqual(d["total"], 0)
        self.assertEqual(d["sentence"], "In the last 24 hours: nothing new. Nothing failed.")

    def test_background_jobs_listed(self):
        names = [j["name"] for j in self.compose()["jobs"]]
        self.assertEqual(names, ["Sessions", "Live state", "GitHub", "Summaries", "Usage", "Disk", "Health log"])


class PrEventsTest(unittest.TestCase):
    SINCE = "2026-11-20T00:00:00Z"

    def rec(self, **kw):
        r = {"key": "o/r#5", "kind": "review", "sessions": [],
             "pull": {"title": "T", "state": "open", "created_at": "2026-11-19T10:00:00Z", "merged": False},
             "checks": {}, "reviews": {"events": []}, "threads": []}
        for k, v in kw.items():
            r[k] = dict(r[k], **v) if isinstance(v, dict) and isinstance(r.get(k), dict) else v
        return r

    def events(self, rec, me=()):
        return [(e[1], e[2]) for e in digest._pr_events(rec, self.SINCE, set(me))]

    def test_old_news_is_not_news(self):
        self.assertEqual(self.events(self.rec(checks={"total": 2, "passed": 2, "completed_at": "2026-11-19T11:00:00Z"})), [])

    def test_your_own_reviews_and_comments_are_skipped(self):
        rec = self.rec(reviews={"events": [{"who": "Alex", "state": "COMMENTED", "at": "2026-11-20T09:00:00Z"},
                                           {"who": "copilot-pull-request-reviewer[bot]", "state": "COMMENTED",
                                            "at": "2026-11-20T09:05:00Z"}]},
                       threads=[{"author": "alex", "at": "2026-11-20T09:01:00Z", "resolved": False}])
        self.assertEqual(self.events(rec, me=["alex"]), [("commented", "Copilot reviewed it")])

    def test_merge_and_checks(self):
        rec = self.rec(pull={"state": "closed", "merged": True, "merged_at": "2026-11-20T12:00:00Z", "merged_by": "alex"},
                       checks={"total": 3, "failed": 1, "failed_at": "2026-11-20T08:00:00Z", "failed_names": ["e2e"]})
        self.assertEqual(self.events(rec, me=["alex"]), [("merged", "Merged")])     # checks of a closed PR: old news
        self.assertEqual(self.events(rec), [("merged", "Merged by alex")])

    def test_closed_without_merging(self):
        rec = self.rec(pull={"state": "closed", "closed_at": "2026-11-20T12:00:00Z"})
        self.assertEqual(self.events(rec), [("closed", "Closed without merging")])


class HeadsTest(unittest.TestCase):
    CFG = {"usage_pct": 80, "disk_free_pct": 10, "disk_free_gb": 20}

    def test_usage_threshold_and_forecast(self):
        bars = [{"kind": "session", "label": "Session (5hr)", "percent": 64, "resets_at": "2026-11-20T15:00:00+00:00"}]
        self.assertEqual(digest._usage_items({"bars": bars, "forecast": ""}, self.CFG), [])
        cards = digest._usage_items({"bars": bars, "forecast": "Session (5hr) runs out around 2:10pm at this pace.",
                                     "forecast_kind": "session"}, self.CFG)
        self.assertEqual([c["title"] for c in cards], ["Session (5hr) at 64%"])
        hi = digest._usage_items({"bars": [dict(bars[0], percent=91)], "forecast": ""}, self.CFG)[0]
        self.assertEqual(hi["key"], "usage:session:2026-11-20T15:00:00+00:00:90")   # 80% seen, 90% shows again

    def test_low_disk(self):
        low = {"free": 8e9, "total": 500e9, "pct": 1.6, "low": True, "path": "/Users/demo"}
        out = digest._heads([], NOW, self.CFG, {"bars": []}, low, [])
        self.assertEqual([i["title"] for i in out], ["Disk is at 1.6% free"])
        with mock.patch.object(digest.shutil, "disk_usage", return_value=mock.Mock(free=30e9, total=100e9)):
            self.assertFalse(digest.disk_state(dict(self.CFG, disk_path="/"))["low"])
        with mock.patch.object(digest.shutil, "disk_usage", return_value=mock.Mock(free=9e9, total=100e9)):
            self.assertTrue(digest.disk_state(dict(self.CFG, disk_path="/"))["low"])

    def test_failing_job(self):
        out = digest._heads([], NOW, self.CFG, {"bars": []}, {}, [{"name": "GitHub", "ok_at": NOW - 7200, "error": "HTTP 502"}])
        self.assertEqual((out[0]["title"], out[0]["body"]), ("GitHub is failing", "Its last good run was 2 hours ago."))


class VisitTest(unittest.TestCase):
    """"Since you left": the end of the previous visit, kept across restarts."""

    def setUp(self):
        self.path = digest._state_path()
        with open(self.path) as f:
            self.saved_file = f.read()
        self.saved = dict(digest._v)

    def tearDown(self):
        with open(self.path, "w") as f:
            f.write(self.saved_file)
        digest._v.clear()
        digest._v.update(self.saved)

    def fresh(self):
        digest._v.update(loaded=False, last_here=0.0, away_since=0.0, visit_start=0.0, saved_at=0.0)

    def test_a_gap_starts_a_new_visit(self):
        self.fresh()
        with open(self.path, "w") as f:
            json.dump({"last_here": 1000.0, "away_since": 500.0, "visit_start": 900.0}, f)
        v = digest.here(now=1000.0 + 16 * 60)                    # 16 min later: a new visit
        self.assertEqual((v["away_since"], v["started"]), (1000.0, 1000.0 + 16 * 60))
        v = digest.here(now=1000.0 + 20 * 60)                    # 4 min later: the same visit
        self.assertEqual(v["away_since"], 1000.0)
        self.fresh()                                             # a restart reads the file
        self.assertEqual(digest.visit(now=5000.0)["away_since"], 1000.0)

    def test_first_run_looks_back_a_day(self):
        self.fresh()
        os.remove(self.path)
        self.assertEqual(digest.visit(now=100000.0)["away_since"], 100000.0 - 86400)

    def test_week_starts_monday(self):
        wed = datetime.datetime(2026, 11, 25, 15, 30).astimezone().timestamp()
        mon = datetime.datetime.fromtimestamp(digest.window_start("week", wed))
        self.assertEqual((mon.weekday(), mon.hour, mon.minute, mon.day), (0, 0, 0, 23))


class SentenceTest(unittest.TestCase):
    def test_plurals(self):
        sec = {"needs": [{}], "prs": [{"events": ["merged"]}, {"events": []}], "done": [{}, {}, {}],
               "failed": [], "heads": [{"title": "Disk is at 8.3% free"}]}
        self.assertEqual(digest.sentence("away", sec),
                         "While you were away: 3 sessions finished, 2 PRs moved (1 merged) and 1 session needs you. "
                         "Nothing failed. Heads up: Disk is at 8.3% free.")


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        auth.PORT[0] = cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.port
        collect()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, path, body=None, origin=None):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        if origin:
            req.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def test_digest_and_seen(self):
        code, d = self.call("/api/desk/digest?range=day")
        self.assertEqual((code, d["range"]), (200, "day"))
        k = keys(d, "failed")[0]
        self.assertEqual(self.call("/api/desk/seen", {"keys": [k]}), (200, {"seen": [k]}))
        self.assertNotIn(k, keys(self.call("/api/desk/digest?range=day")[1], "failed"))
        self.assertEqual(self.call("/api/desk/seen", {"keys": "x"})[0], 400)
        self.assertEqual(self.call("/api/desk/seen", {"keys": [k]}, origin="https://evil.example")[0], 403)
        _, s = self.call("/api/desk/sessions")
        self.assertIn("digest_new", s)

    def test_here_is_same_origin_only(self):
        saved = dict(digest._v)
        with open(digest._state_path()) as f:
            saved_file = f.read()
        try:
            self.assertEqual(self.call("/api/desk/here", {}, origin="https://evil.example")[0], 403)
            code, body = self.call("/api/desk/here", {})
            self.assertEqual(code, 200)
            self.assertIn("away_since", body["visit"])
        finally:
            digest._v.update(saved)
            with open(digest._state_path(), "w") as f:
                f.write(saved_file)


class EdgeCases1Test(unittest.TestCase):
    """Edge cases, set 1."""

    def item(self, sid="s1", **kw):
        it = {"sid": sid, "name": "N", "kind": "done", "state": "Done", "needs": False, "scope": "recent",
              "tiny": False, "summary": "Did it."}
        it.update(kw)
        return it

    def test_finished_needs_a_completed_turn(self):
        ts = digest._iso(NOW - 600)
        base = {"last_assistant_ts": ts, "last_stop": "end_turn", "last_role": "assistant", "open_calls": {}}
        dd = {"done": {}, "seen": {}}
        cases = {"ended": base,
                 "cut_off": dict(base, last_stop="tool_use", open_calls={"toolu_1": {"tool": "Bash"}}),
                 "unanswered": dict(base, last_role="user")}
        items = [self.item(k) for k in cases]
        got = [i["sid"] for i in digest._done(items, cases, dd, NOW - 3600)]
        self.assertEqual(got, ["ended"])

    def test_a_reused_run_failing_again_shows_again(self):
        run = {"id": "rabc123-4", "sid": "s1", "status": "error", "error": "boom", "new": False}
        k1 = digest._failed([], {}, {}, [dict(run, at=NOW - 60)], [], NOW - 3600)[0]["key"]
        k2 = digest._failed([], {}, {}, [dict(run, at=NOW - 5)], [], NOW - 3600)[0]["key"]
        self.assertNotEqual(k1, k2)

    def test_zero_thresholds_mean_zero(self):
        cfg = {"disk_free_pct": 0, "disk_free_gb": 0, "disk_path": "/"}
        with mock.patch.object(digest.shutil, "disk_usage", return_value=mock.Mock(free=1e9, total=500e9)):
            self.assertFalse(digest.disk_state(cfg)["low"])                 # the demo turns the warning off so
            self.assertTrue(digest.disk_state({"disk_path": "/"})["low"])   # absent: the defaults apply
        bars = [{"kind": "session", "label": "Session (5hr)", "percent": 3, "resets_at": "2026-11-20T15:00:00+00:00"}]
        self.assertTrue(digest._usage_items({"bars": bars, "forecast": ""}, {"usage_pct": 0}))

    def test_a_healthy_forecast_is_not_a_heads_up(self):
        bars = [{"kind": "session", "label": "Session (5hr)", "percent": 64, "resets_at": "2026-11-20T15:00:00+00:00"}]
        self.assertEqual(digest._usage_items({"bars": bars, "forecast": "Nothing runs out before it resets at this pace.",
                                              "forecast_kind": ""}, {"usage_pct": 80}), [])

    def test_background_jobs_report_the_last_success(self):
        """Producers move `checked` on failures too; the strip shows success times."""
        digest._catalog_ok["at"] = 0.0
        ok = {"scanning": False, "error": "", "checked": 1000.0}
        with mock.patch.object(digest.catalog, "status", return_value=ok), \
                mock.patch.object(digest.scan, "status", return_value={"error": "", "checked": 2000.0, "ok_at": 2000.0}), \
                mock.patch.object(digest.agents, "source_status", return_value={"cli_at": 3000.0, "cli_ok_at": 2500.0,
                                                                              "cli_error": "claude: not found"}), \
                mock.patch.object(github.tracker(), "status", return_value={"checked": 4000.0, "ok_at": 3500.0,
                                                                           "error": "1 of 9 pull requests could not be read"}):
            first = {j["name"]: j for j in digest.jobs(NOW, {"bars": []}, {"free": 1e9})}
            with mock.patch.object(digest.catalog, "status", return_value=dict(ok, error="OSError: x", checked=5000.0)):
                later = {j["name"]: j for j in digest.jobs(NOW, {"bars": []}, {"free": 1e9})}
        self.assertEqual(first["Sessions"]["ok_at"], 1000.0)
        self.assertEqual((later["Sessions"]["ok_at"], later["Sessions"]["error"]), (1000.0, "OSError: x"))
        self.assertEqual(first["Live state"]["ok_at"], 2500.0)
        self.assertEqual(first["GitHub"]["ok_at"], 3500.0)
        digest._catalog_ok["at"] = 0.0


class EdgeCases2Test(unittest.TestCase):
    """Edge cases, set 2."""

    def test_each_meter_keeps_its_own_forecast_reset_and_key(self):
        u = {"bars": [{"kind": "session", "label": "Session (5hr)", "percent": 85, "resets_at": "2026-11-20T15:00:00+00:00"},
                      {"kind": "weekly_scoped", "label": "Week · Fable", "percent": 60, "resets_at": "2026-11-23T08:00:00+00:00"}],
             "forecast": "Week · Fable runs out around Fri 3:10pm at this pace.", "forecast_kind": "weekly_scoped"}
        cards = {c["title"]: c for c in digest._usage_items(u, {"usage_pct": 80})}
        self.assertEqual(sorted(cards), ["Session (5hr) at 85%", "Week · Fable at 60%"])
        s, f = cards["Session (5hr) at 85%"], cards["Week · Fable at 60%"]
        self.assertEqual((s["body"], s["key"]), ("", "usage:session:2026-11-20T15:00:00+00:00:80"))
        self.assertEqual((f["body"], f["key"]), (u["forecast"], "usage:weekly_scoped:2026-11-23T08:00:00+00:00:60:out"))
        self.assertEqual(f["resets_at"], digest._epoch("2026-11-23T08:00:00+00:00"))

    def test_a_desk_reply_is_keyed_by_its_request(self):
        it = {"sid": "s1", "name": "N", "kind": "permission", "state": "Needs permission", "needs": True,
              "scope": "open", "since": NOW - 60, "summary": "Run it"}
        d = {"s1": {"pending": {"ts": "2026-11-20T10:00:00Z"}, "last_assistant_ts": "2026-11-20T10:00:00Z"}}
        run = lambda req: [{"sid": "s1", "pending": [{"req": req, "kind": "permission", "tool": "Bash"}]}]
        k1 = digest._needs([it], d, NOW, run("qabc-7"))[0]["key"]
        k2 = digest._needs([it], d, NOW, run("qabc-8"))[0]["key"]     # the next request, transcript not yet moved
        self.assertEqual(k1, "need:s1@req:qabc-7")
        self.assertNotEqual(k1, k2)
        self.assertEqual(digest._needs([it], d, NOW)[0]["key"], "need:s1@2026-11-20T10:00:00Z")   # open elsewhere

    def test_an_inline_scan_records_its_success(self):
        from desk import scan
        with mock.patch.dict(scan._state, {"cat": {"x": {}}, "checked": 0.0, "ok_at": 0.0, "scanning": False}), \
                mock.patch.object(scan, "scan", return_value={"x": {}}):
            scan.ensure(max_age=0)
            self.assertGreater(scan._state["ok_at"], 0)
            with mock.patch.object(scan, "scan", side_effect=OSError("disk")):
                ok = scan._state["ok_at"]
                scan.ensure(max_age=0, force=True)
                self.assertEqual((scan._state["ok_at"], scan._state["error"]), (ok, "OSError: disk"))


class EdgeCases3Test(unittest.TestCase):
    """Edge cases, set 3."""

    def test_week_starts_at_midnight_across_a_dst_change(self):
        import os as _os
        saved = _os.environ.get("TZ")
        _os.environ["TZ"] = "Europe/London"
        time.tzset()
        try:
            noon = datetime.datetime(2026, 10, 25, 12, 0).timestamp()        # DST ended at 2am that day
            mon = datetime.datetime.fromtimestamp(digest.window_start("week", noon))
            self.assertEqual((mon.month, mon.day, mon.hour, mon.minute, mon.weekday()), (10, 19, 0, 0, 0))
        finally:
            if saved is None:
                del _os.environ["TZ"]
            else:
                _os.environ["TZ"] = saved
            time.tzset()

    def test_a_reply_in_an_old_thread_is_news(self):
        since = "2026-11-20T00:00:00Z"
        rec = {"key": "o/r#5", "kind": "review", "sessions": [],
               "pull": {"title": "T", "state": "open", "created_at": "2026-11-10T10:00:00Z", "merged": False},
               "checks": {}, "reviews": {"events": []},
               "threads": [{"author": "alex", "at": "2026-11-10T11:00:00Z", "resolved": False,
                            "replies": [{"author": "dana", "at": "2026-11-20T09:00:00Z", "body": "still wrong"}]}]}
        ev = digest._pr_events(rec, since, {"alex"})
        self.assertEqual([(e[1], e[2]) for e in ev], [("comments", "dana left 1 review comment")])
        self.assertEqual(ev[0][0], "2026-11-20T09:00:00Z")                   # the key's time is the reply's

    def test_summarised_threads_keep_reply_times(self):
        nodes = [{"id": "T1", "isResolved": False, "comments": {"nodes": [
            {"databaseId": 1, "author": {"login": "a"}, "body": "x", "createdAt": "2026-11-20T08:00:00Z"},
            {"databaseId": 2, "author": {"login": "b"}, "body": "y", "createdAt": "2026-11-20T09:00:00Z"}]}}]
        self.assertEqual(github.summarise_threads(nodes)[0]["replies"],
                         [{"author": "b", "body": "y", "at": "2026-11-20T09:00:00Z"}])

    def test_the_badge_counts_failing_jobs(self):
        empty = {"dcat": {}, "prs": {}, "dd": {"done": {}, "seen": {}}, "usage": {"bars": []}}
        with mock.patch.object(digest, "jobs", return_value=[{"name": "GitHub", "ok_at": 0, "error": "HTTP 502"}]):
            badge = digest.compose([], empty, "away", with_jobs=False)
            full = digest.compose([], empty, "away", with_jobs=True)
        self.assertEqual((badge["total"], full["total"]), (1, 1))
        self.assertEqual((badge["jobs"], len(full["jobs"])), ([], 1))

    def test_a_usage_failure_with_no_data_is_reported(self):
        from desk import usage
        with mock.patch.dict(usage._state, {"data": None, "stale": False, "error": "", "samples": [], "running": True}), \
                mock.patch.object(usage.config, "get", return_value={"fixture": "/nonexistent/usage.json"}):
            usage._refresh()
            cur = usage.current()                                   # what the Digest reads
            self.assertTrue(cur["stale"])
            jobs = {j["name"]: j for j in digest.jobs(NOW, cur, {"free": 1e9})}
            self.assertIn("usage.json", jobs["Usage"]["error"])


class EdgeCases4Test(unittest.TestCase):
    """Edge cases, set 4."""

    def test_a_later_review_without_inline_comments_still_shows(self):
        since = "2026-11-20T00:00:00Z"
        rec = {"key": "o/r#5", "kind": "review", "sessions": [],
               "pull": {"title": "T", "state": "open", "created_at": "2026-11-10T10:00:00Z", "merged": False},
               "checks": {},
               "reviews": {"events": [{"who": "dana", "state": "COMMENTED", "at": "2026-11-20T09:00:00Z"},
                                      {"who": "sam", "state": "COMMENTED", "at": "2026-11-20T10:00:00Z"}]},
               "threads": [{"author": "dana", "at": "2026-11-20T09:00:05Z", "resolved": False, "replies": []}]}
        ev = digest._pr_events(rec, since, set())
        self.assertEqual([(e[1], e[2]) for e in ev],
                         [("comments", "dana left 1 review comment"), ("commented", "sam reviewed it")])
        self.assertEqual(ev[-1][0], "2026-11-20T10:00:00Z")      # the key moves to sam's review


if __name__ == "__main__":
    unittest.main()
