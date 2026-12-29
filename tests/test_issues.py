"""The Issues screen (issues.py) on the demo fixture: invented issues on
example-co's project, no gh, no claude."""
import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from desk import sessions
from desk import restart
from desk import issues
from desk import server
from desk import auth


def fresh():
    issues._state["cache"] = None
    return issues.refresh()


class StateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fresh()
        cls.st = issues.state()

    def test_picks_come_from_the_fixture_with_their_sessions(self):
        picks = self.st["picks"]
        self.assertEqual([p["short"] for p in picks], ["web#41", "infra#821", "api#877", "infra#418"])
        self.assertEqual([p["n"] for p in picks], [1, 2, 3, 4])
        self.assertTrue(picks[0]["session"] and picks[0]["session"]["sid"])         # continue there
        self.assertIsNone(picks[2]["session"])
        self.assertTrue(picks[2]["command"].startswith("Look at GitHub issue example-co/api#877 "))
        self.assertEqual([s["kind"] for s in picks[0]["signals"]], ["due", "plain"])
        self.assertEqual([s["kind"] for s in picks[2]["signals"]], ["security"])

    def test_two_sessions_on_one_issue(self):
        self.assertEqual([(d["short"], len(d["sessions"])) for d in self.st["dupes"]], [("infra#821", 2)])
        self.assertEqual(self.st["dupes"][0]["sessions"][0]["title"], "Node pool migration plan")   # newest first

    def test_project_changes_and_which_can_be_applied(self):
        fx = {f["short"]: f["action"] for f in self.st["fixes"]}
        self.assertEqual(fx["infra#822"], {"label": "Set to Blocked", "status": "Blocked"})
        self.assertEqual(fx["infra#391"], {"label": "Set to Todo", "status": "Todo"})
        self.assertIsNone(fx["web#41"])                                               # a date: yours to set
        self.assertIsNone(fx["api#640"])                                              # not on the project
        self.assertTrue(all(isinstance(f["fix"], str) for f in self.st["fixes"]))

    def test_themes_rows_and_counts(self):
        themes = {t["title"]: t for t in self.st["themes"]}
        self.assertEqual(list(themes), ["Node pool v2 migration", "example-co/infra", "example-co/api", "example-co/tools", "example-co/web"])
        rows = {r["short"]: r for t in self.st["themes"] for r in t["rows"]}
        self.assertTrue(rows["infra#790"]["epic"] and rows["infra#790"]["head"])
        self.assertTrue(rows["infra#822"]["waiting"])                                 # blocked
        self.assertTrue(rows["tools#146"]["waiting"])                                 # a parked status
        self.assertFalse(rows["infra#821"]["waiting"])
        self.assertTrue(rows["web#41"]["overdue"] and rows["infra#418"]["soon"])
        self.assertTrue(rows["infra#391"]["stale"])
        self.assertEqual(rows["api#640"]["status"], "not on the project")
        self.assertTrue(rows["infra#821"]["session"]["warn"])
        self.assertTrue(rows["infra#412"]["session"]["weak"])
        self.assertEqual(self.st["counts"]["total"], 11)
        self.assertEqual(self.st["counts"]["by_status"][0], {"label": "In Progress", "count": 5})

    def test_fix_action_comes_from_the_fix_target(self):
        self.assertEqual(issues._fix_action({"text": "t", "to": "Blocked"}, "Todo"), {"label": "Set to Blocked", "status": "Blocked"})
        self.assertIsNone(issues._fix_action({"text": "t", "to": "Blocked"}, "Blocked"))   # already there
        self.assertIsNone(issues._fix_action({"text": "a date to set"}, "Todo"))
        self.assertIsNone(issues._fix_action("an old plain-text fix", "Todo"))
        self.assertEqual(issues._fix_text("an old plain-text fix"), "an old plain-text fix")

    def test_start_cwd(self):
        from desk import catalog
        with mock.patch.object(catalog, "CODE_ROOT", os.path.dirname(os.path.realpath(__file__))):
            self.assertEqual(issues.start_cwd({"repo": "example-co/nonesuch"}), catalog.CODE_ROOT)
            here = os.path.basename(os.path.dirname(os.path.realpath(__file__)))
            with mock.patch.object(catalog, "CODE_ROOT", os.path.dirname(os.path.dirname(os.path.realpath(__file__)))):
                self.assertTrue(issues.start_cwd({"repo": "example-co/" + here}).endswith(here))
            repo_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))      # <root>/<owner>/<name>
            with mock.patch.object(catalog, "CODE_ROOT", os.path.dirname(os.path.dirname(repo_dir))):
                owner, name = os.path.basename(os.path.dirname(repo_dir)), os.path.basename(repo_dir)
                self.assertEqual(issues.start_cwd({"repo": "%s/%s" % (owner.upper(), name)}), repo_dir)

    def test_apply_is_refused_in_fixture_mode(self):
        with self.assertRaises(RuntimeError):
            issues.apply_fix("example-co/infra#822", "Blocked")


class ApplyTest(unittest.TestCase):
    """The one write, against a fake gh."""

    def gh(self, calls):
        def fake(argv, timeout=60):
            calls.append(argv)
            if argv[:2] == ["project", "view"]:
                self.assertEqual(argv[2:5], ["2", "--owner", "example-co"])
                return json.dumps({"id": "PVT_1", "title": "Example Co"})
            if argv[:2] == ["project", "field-list"]:
                return json.dumps({"fields": [
                    {"id": "F_other", "name": "Size", "options": []},
                    {"id": "F_status", "name": "Status", "options": [{"id": "o_todo", "name": "Todo"}, {"id": "o_blk", "name": "Blocked"}]}]})
            q = argv[argv.index("-f") + 1] if "-f" in argv else ""
            if "projectItems" in q:
                return json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": [
                    {"id": "I_other", "project": {"id": "PVT_9"}}, {"id": "I_2", "project": {"id": "PVT_1"}}]}}}}})
            if "mutation" in q:
                return json.dumps({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "I_2"}}}})
            raise AssertionError(q)
        return fake

    def setUp(self):
        fresh()
        issues._board.update(id="", field="", options={}, key=None)

    def test_moves_the_status_and_updates_the_cache(self):
        calls = []
        with mock.patch.object(issues, "_fixture", return_value=""), mock.patch.object(issues, "_save"):
            out = issues.apply_fix("example-co/infra#822", "Blocked", gh=self.gh(calls))
        self.assertEqual(out, {"ref": "example-co/infra#822", "from": "Todo", "to": "Blocked"})
        m = calls[-1]
        self.assertIn("i=I_2", m); self.assertIn("v=o_blk", m); self.assertIn("f=F_status", m); self.assertIn("p=PVT_1", m)
        st = issues.state()
        row = next(r for t in st["themes"] for r in t["rows"] if r["short"] == "infra#822")
        self.assertEqual(row["status"], "Blocked")
        self.assertNotIn("infra#822", [f["short"] for f in st["fixes"] if f["action"]])   # that fix is done
        with mock.patch.object(issues, "_fixture", return_value=""), mock.patch.object(issues, "_save"):
            issues.apply_fix("example-co/infra#391", "Todo", gh=self.gh(calls))
        self.assertEqual(sum(1 for c in calls if c[:2] == ["project", "view"]), 1)     # the board is read once

    def test_refuses_an_unknown_status_or_an_issue_off_the_board(self):
        calls = []
        with mock.patch.object(issues, "_fixture", return_value=""):
            with self.assertRaises(ValueError):
                issues.apply_fix("example-co/infra#822", "Shipped", gh=self.gh(calls))
            with self.assertRaises(KeyError):
                issues.apply_fix("example-co/infra#999", "Blocked", gh=self.gh(calls))

            def off_board(argv, timeout=60):
                q = argv[argv.index("-f") + 1] if "-f" in argv else ""
                if "projectItems" in q:
                    return json.dumps({"data": {"repository": {"issue": {"projectItems": {"nodes": []}}}}})
                return self.gh(calls)(argv)
            with self.assertRaises(RuntimeError) as cm:
                issues.apply_fix("example-co/infra#822", "Blocked", gh=off_board)
            self.assertIn("not on project example-co #2", str(cm.exception))


def _node(repo, n, title, updated, **kw):
    node = {"number": n, "title": title, "url": "https://github.com/%s/issues/%d" % (repo, n), "updatedAt": updated,
            "body": "", "repository": {"nameWithOwner": repo}, "issueType": None, "labels": {"nodes": []},
            "parent": None, "subIssuesSummary": {"total": 0, "completed": 0}, "blockedBy": {"nodes": []},
            "blocking": {"totalCount": 0}, "closedByPullRequestsReferences": {"nodes": []}}
    node.update(kw)
    return node


def _item(owner, number, status=None, due=None):
    vals = []
    if status:
        vals.append({"name": status, "field": {"name": "Status"}})
    if due:
        vals.append({"date": due, "field": {"name": "Due"}})
    return {"project": {"number": number, "title": "P", "owner": {"login": owner}}, "fieldValues": {"nodes": vals}}


class ShapeTest(unittest.TestCase):
    """Read_issues() and shape() on canned GraphQL answers: the generic gatherer."""
    NOW = 1_800_000_000.0                                   # 2027-01-15

    def cfg(self, **kw):
        c = {"project_owner": "acme", "project": 3, "status_field": "Status", "due_field": "Due",
             "urgent_labels": ["security"], "stale_days": 14, "owners": [], "blocked_status": "Blocked"}
        c.update(kw)
        return mock.patch.object(issues.config, "get", return_value=c)

    def nodes(self):
        today = issues.datetime.date.fromtimestamp(self.NOW)
        iso = lambda d: (today + issues.datetime.timedelta(days=d)).isoformat()
        fresh, old = "2099-01-01T00:00:00Z", "2020-01-01T00:00:00Z"
        return [
            _node("acme/api", 1, "Epic: billing v2", fresh, subIssuesSummary={"total": 3, "completed": 1},
                  projectItems={"nodes": [_item("acme", 3, "In Progress")]}),
            _node("acme/api", 2, "Invoice export", fresh, parent={"number": 1, "title": "Epic: billing v2",
                  "url": "u", "repository": {"nameWithOwner": "acme/api"}},
                  body="- [x] schema\n- [ ] endpoint\n- [x] docs",
                  projectItems={"nodes": [_item("acme", 3, "In Progress", due=iso(-2))]}),
            _node("acme/api", 3, "Rotate the leaked key", fresh, labels={"nodes": [{"name": "Security"}]},
                  body="- [ ] revoke\n- [ ] reissue",
                  blocking={"totalCount": 2}, projectItems={"nodes": [_item("acme", 3, "Todo"), _item("other", 1, "Done")]}),
            _node("acme/web", 4, "Cutover", old, blockedBy={"nodes": [{"state": "OPEN", "number": 3, "title": "Rotate",
                  "repository": {"nameWithOwner": "acme/api"}}, {"state": "CLOSED", "number": 9, "title": "x",
                  "repository": {"nameWithOwner": "acme/api"}}]},
                  projectItems={"nodes": [_item("acme", 3, "Todo")]}),
            _node("acme/web", 5, "Stale work", old, projectItems={"nodes": [_item("acme", 3, "In Progress")]},
                  closedByPullRequestsReferences={"nodes": [{"number": 77, "repository": {"nameWithOwner": "acme/web"}}]}),
            _node("acme/web", 6, "Leftover", fresh, projectItems={"nodes": []}),
        ]

    def test_records_signals_fixes_and_eligibility(self):
        with self.cfg():
            d = issues.shape(self.nodes(), now=self.NOW)
        r = {x["short"]: x for x in d["issues"]}
        self.assertEqual(r["api#1"]["ineligible"], "has open sub-issues")
        self.assertEqual(r["api#1"]["next_action"], "1 of 3 sub-issues closed")
        self.assertEqual(r["api#2"]["signals"], ["overdue 2d", "under way, updated today", "nearly done: 1 of 3 tasks open"])
        self.assertEqual(r["api#2"]["next_action"], "next task: endpoint")
        self.assertTrue(any("due date" in f["text"] and "to" not in f for f in r["api#2"]["fixes"]))
        self.assertEqual(r["api#3"]["signals"], ["label Security", "blocks 2"])
        self.assertEqual(r["api#3"]["status_main"], "Todo")                       # the configured project, not the other
        self.assertEqual([b["main"] for b in r["api#3"]["boards"]], [True, False])
        self.assertEqual(r["web#4"]["open_blockers"], 1)                          # the closed blocker does not count
        self.assertEqual(r["web#4"]["ineligible"], "blocked")
        self.assertIn({"text": "blocked by #3, but its status is Todo", "to": "Blocked"}, r["web#4"]["fixes"])
        self.assertEqual(r["web#5"]["next_action"], "linked PR web#77 is open")
        stale = [f for f in r["web#5"]["fixes"] if f.get("to") == "Todo"]
        self.assertTrue(stale and stale[0]["text"].startswith("marked In Progress but quiet for"))
        self.assertEqual(r["web#6"]["ineligible"], "not on the project")
        self.assertEqual(d["candidates"][0], "acme/api#2")                        # most signals first
        self.assertNotIn("acme/web#4", d["candidates"])

    def test_themes_put_children_under_their_epic_then_group_by_repo(self):
        with self.cfg():
            d = issues.shape(self.nodes(), now=self.NOW)
        self.assertEqual([(t["kind"], t["title"], len(t["issues"])) for t in d["themes"]],
                         [("epic", "Epic: billing v2", 2), ("repo", "acme/web", 3), ("repo", "acme/api", 1)])

    def test_without_a_project_every_issue_is_open_and_nothing_is_a_status_change(self):
        with self.cfg(project_owner="", project=0):
            d = issues.shape(self.nodes(), now=self.NOW)
        self.assertEqual({x["status_main"] for x in d["issues"]}, {"Open"})
        self.assertFalse([f for x in d["issues"] for f in x["fixes"] if f.get("to") or "project" in f["text"]])
        self.assertIn("acme/web#6", d["candidates"])

    def test_no_blocked_status_means_no_move_for_a_blocked_issue(self):
        with self.cfg(blocked_status=""):
            d = issues.shape(self.nodes(), now=self.NOW)
        r = {x["short"]: x for x in d["issues"]}
        self.assertEqual(r["web#4"]["ineligible"], "blocked")
        self.assertFalse([f for f in r["web#4"]["fixes"] if "to" in f or f["text"].startswith("blocked by")])

    def test_sessions_that_mention_an_issue(self):
        cat = {"s1": {"first_prompt": "pick up acme/api#3 please", "prompts": [], "titles": [], "last": "2026-12-01T10:00:00Z"},
               "s2": {"first_prompt": "something else", "prompts": ["also see api#3 later"], "titles": [], "last": ""},
               "s3": {"first_prompt": "acme/api#30 is different", "prompts": [], "titles": [], "last": ""},
               "s4": {"first_prompt": "https://github.com/acme/api/issues/3", "prompts": [], "titles": [], "last": ""},
               "s5": {"first_prompt": "see https://github.com/acme/api/issues/3", "prompts": [], "titles": [], "last": ""},
               "s6": {"first_prompt": "see https://github.com/acme/api/issues/30", "prompts": [], "titles": [], "last": ""}}
        live = {k: {"name": k} for k in ("s1", "s2", "s3", "s5", "s6")}         # s4 is closed
        with self.cfg():
            d = issues.shape(self.nodes(), live=live, cat=cat, now=self.NOW)
        ss = next(x for x in d["issues"] if x["short"] == "api#3")["sessions"]
        self.assertEqual(sorted((s["sid"], s["how"]) for s in ss), [("s1", "main"), ("s2", "links"), ("s5", "main")])

    def test_read_pages_through_the_search_and_skips_project_fields_without_a_project(self):
        calls = []
        pages = [{"data": {"viewer": {"login": "me"}, "search": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                                                                 "nodes": self.nodes()[:3]}}},
                 {"data": {"viewer": {"login": "me"}, "search": {"pageInfo": {"hasNextPage": False},
                                                                 "nodes": self.nodes()[3:] + [{}]}}}]

        def gh(argv, timeout=60):
            calls.append(argv)
            return json.dumps(pages[len(calls) - 1])
        with self.cfg(project_owner="", project=0, owners=["acme", "acme-labs"]), \
                mock.patch.object(issues, "_fixture", return_value=""), \
                mock.patch.object(issues.agents, "snapshot", return_value={}), \
                mock.patch.object(issues.catalog, "ensure", return_value=({}, False)):
            d = issues.read_issues(gh=gh, now=self.NOW)
        self.assertEqual((d["login"], len(d["issues"])), ("me", 6))
        self.assertIn("after=c1", calls[1])
        q = next(a for a in calls[0] if a.startswith("q="))
        self.assertTrue(q.endswith("user:acme user:acme-labs") and "assignee:@me" in q)
        self.assertNotIn("projectItems", next(a for a in calls[0] if a.startswith("query=")))


class RefreshTest(unittest.TestCase):
    def test_a_failed_read_keeps_the_old_data(self):
        fresh()
        before = issues.state()["counts"]["total"]
        with mock.patch.object(issues, "read_issues", side_effect=RuntimeError("gh: not logged in")):
            c = issues.refresh()
        self.assertEqual(c["error"], "gh: not logged in")
        self.assertEqual(issues.state()["counts"]["total"], before)
        fresh()
        self.assertEqual(issues.state()["error"], "")

    def test_candidate_text_and_pick_parsing(self):
        fresh()
        data = issues._load()["data"]
        rec = next(r for r in data["issues"] if r["short"] == "infra#821")
        t = issues._candidate_text(rec, "Node pool v2 migration", {rec["ref"]: [{"who": "dana", "at": "2026-11-20T10:00:00Z", "body": "LGTM"}]})
        self.assertIn("### example-co/infra#821", t); self.assertIn("signals: due in 9d, blocks 2", t)
        self.assertIn("open Claude Code session on it: Node pool migration plan", t); self.assertIn("comment by dana", t)
        fake = json.dumps({"is_error": False, "total_cost_usd": 0.07, "structured_output":
                           {"picks": [{"ref": "example-co/infra#821", "reason": "r1"},
                                      {"ref": "example-co/nonesuch#1", "reason": "x"},
                                      {"ref": "example-co/infra#821", "reason": "dup"},
                                      {"ref": "example-co/api#877", "reason": "r2"}]}})
        with mock.patch.object(issues.subprocess, "run", return_value=mock.Mock(stdout=fake, stderr="", returncode=0)):
            picks, cost = issues.pick(data, comments={})
        self.assertEqual([(p["ref"], p["reason"]) for p in picks], [("example-co/infra#821", "r1"), ("example-co/api#877", "r2")])
        self.assertEqual(cost, 0.07)

    def test_comments_query_shape(self):
        seen = {}

        def fake(argv, timeout=60):
            seen["argv"] = argv
            return json.dumps({"data": {"i0": {"issue": {"comments": {"nodes": [{"author": {"login": "a"}, "createdAt": "T", "body": "hi"}]}}},
                                        "i1": {"issue": None}}})
        with mock.patch.object(issues, "_gh", fake):
            out = issues.fetch_comments(["example-co/infra#821", "example-co/api#877"])
        self.assertEqual(out["example-co/infra#821"], [{"who": "a", "at": "T", "body": "hi"}])
        self.assertEqual(out["example-co/api#877"], [])
        self.assertIn("n1=877", seen["argv"]); self.assertIn("r0=infra", seen["argv"])
        self.assertEqual(issues.fetch_comments([]), {})

    def test_due_refresh_runs_the_script_without_picks(self):
        fresh()
        with mock.patch.object(issues, "refresh_in_background") as bg:
            issues.due_refresh(now=time.time())
            bg.assert_not_called()
            issues.due_refresh(now=time.time() + 2 * 3600)
            bg.assert_called_once_with(with_picks=False)

    def test_an_empty_or_failed_pick_is_not_paid_for_again_by_the_hourly_refresh(self):
        fresh()
        c = issues._load()
        saved = dict(c)
        try:
            c.update(picks=[], at=0)                                   # the last ask found nothing (or failed)
            with mock.patch.object(issues, "refresh_in_background") as bg, \
                    mock.patch.dict(issues._state, {"attempted": 0.0}):
                issues.due_refresh(now=time.time())
                bg.assert_called_once_with(with_picks=False)
                bg.reset_mock()
                c.pop("picks_tried")                                   # never asked: the first refresh asks once
                issues._state["attempted"] = 0.0
                issues.due_refresh(now=time.time())
                bg.assert_called_once_with(with_picks=True)
        finally:
            c.clear()
            c.update(saved)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        auth.PORT[0] = cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.port
        fresh()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        if token:
            req.add_header("X-WL-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def test_routes(self):
        code, st = self.call("/api/desk/issues")
        self.assertEqual((code, st["enabled"], len(st["picks"])), (200, True, 4))
        self.assertEqual(self.call("/api/desk/issue_fix", {"ref": "example-co/infra#822", "status": "Blocked"})[0], 403)
        code, body = self.call("/api/desk/issue_fix", {"ref": "example-co/infra#822", "status": "Blocked"}, token=auth.TOKEN)
        self.assertEqual((code, "fixture" in body["error"]), (502, True))
        self.assertEqual(self.call("/api/desk/issue_fix", {"ref": "x", "status": "Done"}, token=auth.TOKEN)[0], 400)
        restart._restart["pending"] = True
        try:
            code, body = self.call("/api/desk/issue_fix", {"ref": "example-co/infra#822", "status": "Blocked"}, token=auth.TOKEN)
            self.assertEqual((code, "restarting" in body.get("error", "")), (409, True))
        finally:
            restart._restart["pending"] = False
        self.assertEqual(restart._restart["merging"], 0)
        self.assertEqual(self.call("/api/desk/issue_start", {"ref": "nope"}, token=auth.TOKEN)[0], 400)
        self.assertEqual(self.call("/api/desk/issue_start", {"ref": "example-co/x#9"}, token=auth.TOKEN)[0], 404)
        with mock.patch.object(sessions, "new_session") as ns:
            ns.return_value = mock.Mock(cwd="/tmp", id="rX", public=lambda: {"id": "rX", "sid": ""})
            code, body = self.call("/api/desk/issue_start", {"ref": "example-co/api#877"}, token=auth.TOKEN)
            self.assertEqual(code, 200)
            self.assertIn("example-co/api#877", ns.call_args.args[0]["text"])
            self.assertEqual(issues._starts.get("example-co/api#877"), "rX")
        issues._starts["example-co/api#877"] = "pending"                              # another window is starting it
        code, body = self.call("/api/desk/issue_start", {"ref": " example-co/api#877 "}, token=auth.TOKEN)
        self.assertEqual((code, "already starting" in body["error"]), (409, True))      # padding is no second key
        self.assertNotIn(" example-co/api#877 ", issues._starts)
        try:
            code, body = self.call("/api/desk/issue_start", {"ref": "example-co/api#877"}, token=auth.TOKEN)
            self.assertEqual((code, "already starting" in body["error"]), (409, True))
        finally:
            issues._starts.clear()
        with mock.patch.object(sessions, "new_session", side_effect=ValueError("no such directory")):
            self.assertEqual(self.call("/api/desk/issue_start", {"ref": "example-co/api#877"}, token=auth.TOKEN)[0], 400)
        self.assertNotIn("example-co/api#877", issues._starts)                        # freed after the failure
        restart._restart["pending"] = True                                               # a restart accepted: no start, no claim
        try:
            with mock.patch.object(sessions, "new_session") as ns:
                code, body = self.call("/api/desk/issue_start", {"ref": "example-co/api#877"}, token=auth.TOKEN)
            self.assertEqual((code, "restarting" in body["error"], ns.called), (409, True, False))
            self.assertNotIn("example-co/api#877", issues._starts)
        finally:
            restart._restart["pending"] = False
        seen = {}
        with mock.patch.object(sessions, "new_session", side_effect=lambda b: seen.update(locked=restart._gate.locked()) or mock.Mock(cwd="/tmp", id="rY", public=lambda: {"id": "rY", "sid": ""})):
            self.call("/api/desk/issue_start", {"ref": "example-co/api#877"}, token=auth.TOKEN)
        self.assertTrue(seen["locked"])                                                # the session is created inside the gate
        issues._starts.clear()
        with mock.patch.object(issues, "refresh_in_background", return_value=True) as bg:
            self.assertEqual(self.call("/api/desk/issues_refresh", {}, token=auth.TOKEN), (200, {"started": True}))
            bg.assert_called_once_with(with_picks=True)
        _, s = self.call("/api/desk/sessions")
        self.assertEqual(s["issues"], {"enabled": True, "total": 11})

    def test_off_unless_enabled(self):
        with mock.patch.object(issues, "enabled", return_value=False):
            self.assertEqual(self.call("/api/desk/issues")[0], 404)
            self.assertEqual(self.call("/api/desk/issue_fix", {"ref": "x", "status": "Todo"}, token=auth.TOKEN)[0], 404)
            self.assertEqual(self.call("/api/desk/sessions")[1]["issues"], {"enabled": False, "total": 0})


class EdgeCases1Test(unittest.TestCase):
    """Refreshes racing moves, backoff, eligibility and starts."""

    def setUp(self):
        fresh()
        issues._board.update(id="", field="", options={}, key=None)
        del issues._moves[:]

    def test_a_fix_applied_during_a_refresh_survives_it(self):
        calls = []
        gh = ApplyTest().gh(calls)
        snapshot = json.loads(json.dumps(issues._load()["data"]))      # what the read returns, taken before the move

        def slow_read():
            with mock.patch.object(issues, "_fixture", return_value=""), mock.patch.object(issues, "_save"):
                issues.apply_fix("example-co/infra#822", "Blocked", gh=gh)   # the user clicks while the read runs
            return snapshot
        with mock.patch.object(issues, "read_issues", side_effect=slow_read), mock.patch.object(issues, "_save"):
            issues.refresh(with_picks=False)
        st = issues.state()
        row = next(r for t in st["themes"] for r in t["rows"] if r["short"] == "infra#822")
        self.assertEqual(row["status"], "Blocked")
        self.assertNotIn("infra#822", [f["short"] for f in st["fixes"] if f["action"]])

    def test_failed_reads_back_off(self):
        with mock.patch.object(issues, "read_issues", side_effect=RuntimeError("gh: expired")), \
                mock.patch.object(issues, "refresh_in_background", side_effect=lambda with_picks: issues.refresh(with_picks)) as bg:
            issues._load()["at"] = 0                                 # the last good read is old
            issues._state["attempted"] = 0.0
            now = time.time()
            issues.due_refresh(now=now); issues.due_refresh(now=now + 4); issues.due_refresh(now=now + 8)
            self.assertEqual(bg.call_count, 1)                       # not every poll
            issues._state["attempted"] -= issues.RETRY_AFTER + 1
            issues.due_refresh(now=now + 12)
            self.assertEqual(bg.call_count, 2)

    def test_retained_picks_drop_issues_the_latest_read_excludes(self):
        c = issues._load()
        for r in c["data"]["issues"]:
            if r["ref"] == "example-co/api#877":
                r["ineligible"] = "blocked"
        self.assertNotIn("api#877", [p["short"] for p in issues.state()["picks"]])

    def test_done_marks_come_back_with_the_sessions(self):
        from desk import log
        sid = issues.state()["dupes"][0]["sessions"][1]["sid"]
        with mock.patch.object(log, "desk_data", return_value={"done": {sid: "now"}}):
            ss = issues.state()["dupes"][0]["sessions"]
        self.assertEqual([s["done"] for s in ss], [False, True])

    def test_eligibility_follows_a_status_move(self):
        data = issues._load()["data"]
        with mock.patch.object(issues, "_fixture", return_value=""), mock.patch.object(issues, "_save"):
            issues._apply_move(data, "example-co/infra#418", "Blocked")
            self.assertEqual(next(r for r in data["issues"] if r["short"] == "infra#418")["ineligible"], "Blocked")
            issues._apply_move(data, "example-co/infra#418", "Todo")
            self.assertIsNone(next(r for r in data["issues"] if r["short"] == "infra#418")["ineligible"])
            issues._apply_move(data, "example-co/infra#822", "Blocked")          # still blocked
            issues._apply_move(data, "example-co/infra#822", "Todo")
            self.assertEqual(next(r for r in data["issues"] if r["short"] == "infra#822")["ineligible"], "blocked")
            issues._apply_move(data, "example-co/infra#790", "Todo")             # open sub-issues stay a reason
            self.assertEqual(next(r for r in data["issues"] if r["short"] == "infra#790")["ineligible"], "has open sub-issues")

    def test_gh_failures_become_runtime_errors(self):
        with mock.patch.object(issues.subprocess, "run", side_effect=FileNotFoundError("gh")):
            self.assertRaises(RuntimeError, issues._gh, ["api", "x"])
        with mock.patch.object(issues.subprocess, "run", side_effect=issues.subprocess.TimeoutExpired("gh", 60)):
            self.assertRaises(RuntimeError, issues._gh, ["api", "x"])

    def test_start_prompt_and_project_come_from_config(self):
        rec = {"ref": "o/r#5", "url": "https://github.com/o/r/issues/5", "title": "T"}
        with mock.patch.object(issues.config, "get", return_value={"start_prompt": "{ref} {title} {url}"}):
            self.assertEqual(issues.start_prompt(rec), "o/r#5 T https://github.com/o/r/issues/5")
            self.assertIsNone(issues.project())

    def test_a_move_to_another_board_than_the_snapshot_s_is_refused(self):
        calls = []
        with mock.patch.object(issues, "_fixture", return_value=""), \
                mock.patch.object(issues, "project", return_value=("example-co", 7)):
            with self.assertRaises(ValueError) as cm:
                issues.apply_fix("example-co/infra#822", "Blocked", gh=ApplyTest().gh(calls))
        self.assertIn("the issue's project in the last read is example-co #2", str(cm.exception))
        self.assertEqual(calls, [])                                     # nothing was written

    def test_a_started_run_shows_in_every_window(self):
        from desk import agents
        run = agents.Run("", "/tmp")
        run.status = "starting"
        with agents._runs_lock:
            agents._runs[run.id] = run
        try:
            issues.note_start("example-co/api#877", run.id)
            p = next(p for p in issues.state()["picks"] if p["short"] == "api#877")
            self.assertEqual((p["run"]["id"], p["run"]["sid"], p["run"]["status"]), (run.id, "", "starting"))
            run.sid, run.status = "abcd1234-0000", "idle"
            self.assertEqual(issues.state()["picks"][2]["run"]["sid"], "abcd1234-0000")
            run.status = "closed"
            self.assertIsNone(issues.state()["picks"][2]["run"])       # gone once the run is released
            self.assertNotIn("example-co/api#877", issues._starts)
        finally:
            with agents._runs_lock:
                agents._runs.pop(run.id, None)

    def test_two_starts_on_one_issue_are_refused(self):
        from desk import agents
        issues.claim_start("example-co/api#877")
        self.assertEqual(issues._run_of("example-co/api#877")["status"], "starting")   # shown as starting at once
        with self.assertRaises(agents.Refused):
            issues.claim_start("example-co/api#877")
        issues.release_start("example-co/api#877")                                     # the start failed
        issues.claim_start("example-co/api#877")
        run = agents.Run("", "/tmp"); run.status = "error"; run.error = "boom"
        with agents._runs_lock:
            agents._runs[run.id] = run
        try:
            issues.note_start("example-co/api#877", run.id)
            issues.claim_start("example-co/api#877")                                   # a failed run may be retried
        finally:
            with agents._runs_lock:
                agents._runs.pop(run.id, None)
            issues._starts.clear()

    def test_issue_fix_is_a_counted_github_write(self):
        from desk import agents
        restart._restart["merging"] = 1
        try:
            with mock.patch.object(agents, "runs_public", return_value=[]):
                self.assertIn("a GitHub write is running", restart._busy_reasons())
        finally:
            restart._restart["merging"] = 0


if __name__ == "__main__":
    unittest.main()
