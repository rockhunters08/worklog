"""The Setup screen (setup.py): parsing `claude mcp list`, SKILL.md front
matter, the config and plugin files, merging by (name, scope), the per-
project health runs, the fixture, due/state/summary, the route and the
Digest heads-up. Nothing here runs claude or git for real."""
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from desk import config
from desk import digest
from desk import setup

LIST = """Checking MCP server health…

claude.ai Claude Docs: https://api.anthropic.com/v1/pages/mcp - ✔ Connected
claude.ai Linear: https://mcp.linear.app/mcp - ! Needs authentication
sentry: npx -y @sentry/mcp-server@latest - ✔ Connected
broken: https://api.example.test/mcp - ✘ Failed to connect
local-tool: node ./tool.js --port 1234 - ⏸ Pending approval
odd: something - ? Unknown state
"""


class ParseTest(unittest.TestCase):
    def test_mcp_list_lines(self):
        rows = setup.parse_mcp_list(LIST)
        self.assertEqual([(r["name"], r["status"]) for r in rows],
                         [("claude.ai Claude Docs", "connected"), ("claude.ai Linear", "auth"), ("sentry", "connected"),
                          ("broken", "failed"), ("local-tool", "pending"), ("odd", "unchecked")])
        self.assertEqual(rows[3]["detail"], "Failed to connect")
        self.assertEqual(rows[4]["spec"], "node ./tool.js --port 1234")
        self.assertEqual(rows[5]["detail"], "? Unknown state")
        self.assertEqual(setup.parse_mcp_list(""), [])
        self.assertEqual(setup.parse_mcp_list("No MCP servers configured."), [])

    def test_frontmatter(self):
        fm = setup.frontmatter("---\nname: deploy\ndescription: >\n  Run the checks\n  before a deploy.\nother: 'x'\n---\n# Body\n")
        self.assertEqual(fm, {"name": "deploy", "description": "Run the checks before a deploy.", "other": "x"})
        self.assertEqual(setup.frontmatter("# no front matter\n"), {})
        self.assertEqual(setup.frontmatter("---\ndescription: one line\n---\n")["description"], "one line")
        self.assertEqual(setup.frontmatter("---\ndescription: |\n  a\n  b\n")["description"], "a b")   # unterminated: still read

    def test_spec(self):
        self.assertEqual(setup._spec({"url": "https://x/mcp"}), "https://x/mcp")
        self.assertEqual(setup._spec({"command": "npx", "args": ["-y", "pkg", 3]}), "npx -y pkg 3")
        self.assertEqual(setup._spec("nope"), "")


class GatherTest(unittest.TestCase):
    """Config, .mcp.json, plugins and skills from a temporary claude dir."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.cdir = os.path.join(self.home, ".claude")
        os.makedirs(os.path.join(self.cdir, "plugins"))
        self.repo = os.path.join(self.home, "code", "repo")
        self.other = os.path.join(self.home, "code", "other")
        os.makedirs(os.path.join(self.repo, ".claude"))
        os.makedirs(self.other)
        with open(os.path.join(self.home, ".claude.json"), "w") as f:
            json.dump({"mcpServers": {"sentry": {"command": "npx", "args": ["-y", "@sentry/mcp-server@latest"]},
                                      "atlas": {"url": "https://mcp.atlassian.com/v1/mcp"},
                                      "db": {"url": "https://user-db/mcp"}},
                       "projects": {self.repo: {"mcpServers": {"proj-only": {"url": "https://p/mcp"}},
                                                "enabledMcpjsonServers": ["db"], "disabledMcpjsonServers": ["off"]},
                                    self.other: {"enabledMcpjsonServers": ["db"]}}}, f)
        with open(os.path.join(self.repo, ".mcp.json"), "w") as f:
            json.dump({"mcpServers": {"db": {"command": "pg-mcp"}, "off": {"command": "x"}, "new": {"url": "https://n/mcp"}}}, f)
        with open(os.path.join(self.other, ".mcp.json"), "w") as f:
            json.dump({"mcpServers": {"db": {"url": "https://other-db/mcp"}}}, f)
        # skills: a personal folder with two skills, one without SKILL.md
        for name, desc in (("deploy", "Deploy things."), ("review", "Review things.")):
            os.makedirs(os.path.join(self.cdir, "skills", name))
            with open(os.path.join(self.cdir, "skills", name, "SKILL.md"), "w") as f:
                f.write("---\nname: %s\ndescription: %s\n---\n" % (name, desc))
        os.makedirs(os.path.join(self.cdir, "skills", "notaskill"))
        # a plugin installed twice (user and project scope), sharing one cache dir with a skill
        pdir = os.path.join(self.cdir, "plugins", "cache", "m", "tool", "1.0")
        os.makedirs(os.path.join(pdir, "skills", "tool"))
        os.makedirs(os.path.join(pdir, ".claude-plugin"))
        with open(os.path.join(pdir, "skills", "tool", "SKILL.md"), "w") as f:
            f.write("---\nname: tool\ndescription: A plugin skill.\n---\n")
        with open(os.path.join(pdir, ".claude-plugin", "plugin.json"), "w") as f:
            json.dump({"name": "tool", "version": "1.0", "description": "A tool plugin."}, f)
        pdir2 = os.path.join(self.cdir, "plugins", "cache", "m", "tool", "2.0")
        os.makedirs(os.path.join(pdir2, "skills", "tool2"))
        with open(os.path.join(pdir2, "skills", "tool2", "SKILL.md"), "w") as f:
            f.write("---\nname: tool2\ndescription: A newer plugin skill.\n---\n")
        with open(os.path.join(self.cdir, "plugins", "installed_plugins.json"), "w") as f:
            json.dump({"version": 2, "plugins": {"tool@m": [
                {"scope": "user", "installPath": pdir, "version": "1.0", "installedAt": "2026-11-20T00:00:00Z"},
                {"scope": "project", "installPath": pdir2, "version": "2.0", "installedAt": "2026-11-25T00:00:00Z", "projectPath": self.repo},
                {"scope": "local", "installPath": pdir, "version": "1.0", "projectPath": self.other}]}}, f)
        # the user disables tool@m; repo's project settings enable it; other's local settings say nothing
        with open(os.path.join(self.repo, ".claude", "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"tool@m": True}}, f)        # same dir as the user install
        with open(os.path.join(self.cdir, "plugins", "known_marketplaces.json"), "w") as f:
            json.dump({"m": {"source": {"source": "github", "repo": "org/m"}, "installLocation": "/x", "lastUpdated": "2026-11-21T00:00:00Z"}}, f)
        with open(os.path.join(self.cdir, "plugins", "blocklist.json"), "w") as f:
            json.dump({"plugins": [{"plugin": "bad@m", "reason": "security", "text": "exfiltrates"}]}, f)
        with open(os.path.join(self.cdir, "settings.json"), "w") as f:
            json.dump({"enabledPlugins": {"tool@m": False}}, f)
        self.setup_cfg = {"skills_dirs": [], "check_minutes": 30, "check_timeout_seconds": 5, "max_project_checks": 6}
        self.patches = [mock.patch.dict(config.CFG["paths"], {"claude_dir": self.cdir}),
                        mock.patch.object(setup, "_home_config_path", return_value=os.path.join(self.home, ".claude.json")),
                        mock.patch.object(config, "get", side_effect=lambda s: {"setup": self.setup_cfg, "desk": {"cli": ""}}.get(s, {}))]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.cat = {"s1": {"cwd": self.repo}, "s2": {"cwd": self.other}, "s3": {"cwd": "/nowhere"}}

    def test_servers_are_scoped_by_name_and_directory(self):
        """A name is only unique within its scope. The user's
        `db` and two projects' `db` are three rows, each with its own spec."""
        servers = setup._configured(self.cat)
        self.assertEqual(sorted(servers), sorted([("atlas", ""), ("db", ""), ("db", self.repo), ("db", self.other), ("new", self.repo),
                                                  ("off", self.repo), ("proj-only", self.repo), ("sentry", "")]))
        self.assertEqual(servers[("db", "")]["spec"], "https://user-db/mcp")
        self.assertEqual(servers[("db", self.repo)]["spec"], "pg-mcp")
        self.assertEqual(servers[("db", self.other)]["spec"], "https://other-db/mcp")
        self.assertEqual(servers[("sentry", "")]["sources"], ["user config"])
        self.assertEqual(servers[("proj-only", self.repo)]["sources"], ["project config"])
        self.assertEqual(servers[("new", self.repo)]["status"], "pending")                  # in .mcp.json, not approved
        self.assertIn("disabled for", servers[("off", self.repo)]["detail"])
        self.assertEqual(servers[("db", self.repo)]["status"], "unchecked")                 # approved: the health check says

    def test_health_is_matched_to_the_configuration_it_checked(self):
        """A project run's rows go to that directory's servers;
        the home run's to the user scope; a project run repeating user
        servers does not override the home run; a name nowhere in the config
        becomes a user-scope row."""
        servers = setup._configured(self.cat)
        home = setup.parse_mcp_list("sentry: npx - ✔ Connected\ndb: https://user-db/mcp - ✘ Failed to connect\nclaude.ai Notion: https://mcp.notion.com/mcp - ! Needs authentication\n")
        repo = setup.parse_mcp_list("sentry: npx - ! Needs authentication\ndb: pg-mcp - ✔ Connected\nnew: https://n/mcp - ⏸ Pending approval\n")
        other = setup.parse_mcp_list("db: https://other-db/mcp - ✘ Failed to connect\n")
        rows = setup._merge_mcp(servers, [(None, home), (self.repo, repo), (self.other, other)])
        by = {(r["name"], r["scope"]): r for r in rows}
        short = lambda p: setup._short(p)
        self.assertEqual(by[("db", "")]["status"], "failed")                                # the user's db, from the home run
        self.assertEqual(by[("db", short(self.repo))]["status"], "connected")               # the repo's db, from its own run
        self.assertEqual(by[("db", short(self.other))]["status"], "failed")
        self.assertEqual(by[("sentry", "")]["status"], "connected")                        # the repo run's repeat did not override
        self.assertEqual(by[("new", short(self.repo))]["status"], "pending")
        self.assertEqual((by[("claude.ai Notion", "")]["source"], by[("claude.ai Notion", "")]["spec"]), ("claude.ai connector", "https://mcp.notion.com/mcp"))
        self.assertEqual([(r["name"], r["scope"]) for r in rows][:2], [("db", ""), ("db", short(self.other))])   # failed first
        c = setup.mcp_counts(rows)
        self.assertEqual((c["failed"], c["pending"], c["auth"], c["connected"], c["unchecked"], c["total"]), (2, 1, 1, 2, 3, 9))   # off, atlas, proj-only unchecked

    def test_gather_runs_the_health_check_per_project_directory(self):
        """`claude mcp list` resolves project servers for its
        working directory, so it runs there too, up to max_project_checks."""
        calls = []

        def fake_health(timeout, cwd=None):
            calls.append(cwd)
            return (setup.parse_mcp_list("db: x - ✔ Connected\n") if cwd else setup.parse_mcp_list("sentry: x - ✘ Failed\n")), ""
        with mock.patch.object(setup, "_mcp_health", side_effect=fake_health):
            d = setup.gather(self.cat, fetch_repo=False)
        self.assertEqual(calls, [None, self.other, self.repo])                             # home first, then each project dir
        by = {(r["name"], r["scope"]): r["status"] for r in d["mcp"]}
        self.assertEqual((by[("sentry", "")], by[("db", setup._short(self.repo))], by[("db", setup._short(self.other))], by[("db", "")]),
                         ("failed", "connected", "connected", "unchecked"))
        self.assertEqual(d["mcp_counts"]["failed"], 1)
        self.assertTrue(d["mcp_checked"])
        self.assertEqual(d["error"], "")
        self.setup_cfg["max_project_checks"] = 1
        calls.clear()
        with mock.patch.object(setup, "_mcp_health", side_effect=fake_health):
            d = setup.gather(self.cat, fetch_repo=False)
        self.assertEqual(calls, [None, self.other])
        self.assertIn("1 project directories not checked", d["error"])
        with mock.patch.object(setup, "_mcp_health", return_value=([], [])[0:1] + ("",)):
            d = setup.gather({"s": {"cwd": "/nowhere"}}, fetch_repo=False)      # a run that lists no servers is still a check
        self.assertTrue(d["mcp_checked"])
        with mock.patch.object(setup, "_mcp_health", return_value=([], "claude mcp list: not found")):
            d = setup.gather({}, fetch_repo=False)                               # home and the project-config dir both fail
        self.assertFalse(d["mcp_checked"])
        self.assertEqual(d["error"], "claude mcp list: not found; claude mcp list: not found")
        self.assertEqual({r["status"] for r in d["mcp"]}, {"unchecked"})

    def test_plugins_and_skills(self):
        """Every installation of a plugin is listed; skill
        directories shared between installations are read once."""
        plugins, markets, block = setup._plugins()
        # an installation's project settings overlay the user's enabledPlugins
        self.assertEqual([(p["scope"], p["version"], p["enabled"]) for p in plugins],
                         [("local", "1.0", False), ("project", "2.0", True), ("user", "1.0", False)])
        self.assertEqual(plugins[1]["project"], setup._short(self.repo))
        with open(os.path.join(self.repo, ".claude", "settings.local.json"), "w") as f:
            json.dump({"enabledPlugins": {"tool@m": False}}, f)                 # local wins over project
        self.assertEqual([p["enabled"] for p in setup._plugins()[0]], [False, False, False])
        self.assertEqual((plugins[2]["name"], plugins[2]["marketplace"], plugins[2]["has_skills"], plugins[2]["description"]),
                         ("tool", "m", True, "A tool plugin."))
        self.assertEqual(markets, [{"name": "m", "source": "org/m", "kind": "github", "updated": "2026-11-21T00:00:00Z", "path": "/x"}])
        self.assertEqual(block, [{"plugin": "bad@m", "reason": "security", "text": "exfiltrates"}])
        dirs = setup._skill_dirs(plugins)
        self.assertEqual([d[1] for d in dirs], ["personal", "plugin tool", "plugin tool"])   # 1.0's dir once, 2.0's once
        skills = setup._skills(dirs)
        self.assertEqual([(s["name"], s["source"]) for s in skills],
                         [("deploy", "personal"), ("review", "personal"), ("tool", "plugin tool"), ("tool2", "plugin tool")])
        self.assertEqual(skills[0]["description"], "Deploy things.")

    def test_a_git_file_marks_a_repo_too(self):
        """Worktrees and submodules have a .git file."""
        wt = os.path.join(self.home, "wt")
        os.makedirs(os.path.join(wt, "sub"))
        with open(os.path.join(wt, ".git"), "w") as f:
            f.write("gitdir: /elsewhere/.git/worktrees/wt\n")
        self.assertEqual(setup._git_root(os.path.join(wt, "sub")), os.path.realpath(wt))
        self.assertEqual(setup._git_root(self.other), "")

    def test_a_failed_fetch_is_reported_and_the_counts_marked_stale(self):
        """Offline or with expired credentials the
        fetch fails; the counts then come from old tracking refs."""
        import subprocess
        def run(argv, **kw):
            if "fetch" in argv:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: could not read from remote repository")
            out = {"rev-parse": "main", "rev-list": "0\t2", "status": "", "log": "1700000000"}[argv[3]]
            return subprocess.CompletedProcess(argv, 0, out + "\n", "")
        with mock.patch.object(setup.subprocess, "run", side_effect=run):
            r = setup._repo_state("/repo", fetch=True)
        self.assertEqual((r["branch"], r["ahead"], r["behind"], r["fetched"], r["counts_stale"]), ("main", 0, 2, False, True))
        self.assertIn("could not read from remote", r["fetch_error"])
        with mock.patch.object(setup.subprocess, "run", side_effect=run):
            r = setup._repo_state("/repo", fetch=False)                           # no fetch asked: nothing stale about it
        self.assertEqual((r["fetched"], r["fetch_error"], r["counts_stale"]), (False, "", False))
        with mock.patch.object(setup, "_mcp_health", return_value=([], "")), \
                mock.patch.object(setup, "_skill_dirs", return_value=[("/nowhere", "skills repo /repo", "/repo")]), \
                mock.patch.object(setup.subprocess, "run", side_effect=run):
            d = setup.gather({}, fetch_repo=True)
        self.assertIn("skills repo /repo: fetch failed", d["error"])
        self.assertIn("counts may be stale", d["error"])

    def test_health_failure_is_reported_not_raised(self):
        with mock.patch.object(setup.subprocess, "run", side_effect=OSError("no claude")):
            rows, err = setup._mcp_health(5)
        self.assertEqual(rows, [])
        self.assertIn("no claude", err)
        with mock.patch.object(setup.subprocess, "run", side_effect=OSError("no claude")):
            rows, err = setup._mcp_health(5, self.repo)
        self.assertIn("in " + setup._short(self.repo), err)


class StateTest(unittest.TestCase):
    def setUp(self):
        with setup._lock:
            self.saved = dict(setup._state)
            setup._state.update({"data": None, "measured": 0.0, "running": False, "error": "", "step": ""})

    def tearDown(self):
        with setup._lock:
            setup._state.update(self.saved)

    def test_the_fixture_stands_in(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "setup.json")
        with open(path, "w") as f:
            json.dump({"mcp": [{"name": "a", "status": "failed"}, {"name": "b", "status": "auth"}], "mcp_counts": {}, "measured": 5}, f)
        with mock.patch.object(config, "get", side_effect=lambda s: {"setup": {"fixture": path, "check_minutes": 30}}.get(s, {})), \
                mock.patch.object(config, "path", side_effect=lambda p: p):
            st = setup.state()
            self.assertEqual((st["fixture"], st["running"], st["mcp"][0]["name"], st["measured"]), (True, False, "a", 5))
            self.assertEqual(setup.summary(), {"failed": ["a"], "failed_keys": ["a@"], "auth": 1, "total": 2, "measured": 5, "partial": False})
            self.assertFalse(setup.refresh())                                    # nothing is measured in fixture mode
            self.assertFalse(setup.due())

    def test_state_is_cache_only_and_due_measures(self):
        """A GET must not start claude or git; the desk's own
        loop (due) does, when nothing is fresh, whichever screen is open."""
        cfgs = lambda s: {"setup": {"fixture": "", "check_minutes": 30}}.get(s, {})
        with mock.patch.object(config, "get", side_effect=cfgs), mock.patch.object(setup.threading, "Thread") as th:
            self.assertEqual(setup.summary(), {"failed": [], "failed_keys": [], "auth": 0, "total": 0, "measured": 0.0, "partial": False})
            st = setup.state()
            th.assert_not_called()
            self.assertEqual((st["running"], st["mcp"], st["measured"]), (False, [], 0.0))
            self.assertTrue(setup.due({}))                                       # nothing measured yet: starts one
            th.assert_called_once()
            self.assertFalse(setup.due({}))                                      # one at a time
            self.assertFalse(setup.refresh({}))
            self.assertTrue(setup.state()["running"])
        with setup._lock:
            setup._state.update({"running": False, "data": {"mcp": [{"name": "x", "status": "failed"}]}, "measured": time.time()})
        with mock.patch.object(config, "get", side_effect=cfgs), mock.patch.object(setup.threading, "Thread") as th:
            self.assertFalse(setup.due({}))                                      # fresh enough
            th.assert_not_called()
            self.assertEqual(setup.state()["mcp"][0]["name"], "x")
            self.assertEqual(setup.summary()["failed"], ["x"])
        with setup._lock:
            setup._state["measured"] = time.time() - 31 * 60
        with mock.patch.object(config, "get", side_effect=cfgs), mock.patch.object(setup.threading, "Thread") as th:
            self.assertTrue(setup.due({}))                                       # stale: measured again
            th.assert_called_once()

    def test_a_measurement_during_the_catalog_scan_is_partial(self):
        """On a cold cache the catalog is empty while
        scanning, so a measurement then misses .mcp.json servers. due() waits
        for the scan; a manual Refresh meanwhile is kept but counts as stale,
        so due() measures again once the scan is done."""
        cfgs = lambda s: {"setup": {"fixture": "", "check_minutes": 30}}.get(s, {})
        with setup._lock:
            setup._state.update({"running": False, "data": None, "measured": 0.0, "partial": False})
        with mock.patch.object(config, "get", side_effect=cfgs), mock.patch.object(setup.threading, "Thread") as th:
            self.assertFalse(setup.due({}, partial=True))                         # scanning: wait
            th.assert_not_called()
            self.assertTrue(setup.refresh({}, partial=True))                     # Refresh during the scan runs anyway
            th.assert_called_once_with(target=setup._measure, args=({}, True), daemon=True, name="setup-measure")
        with mock.patch.object(setup, "gather", return_value={"mcp": [], "error": ""}):
            setup._measure({}, True)                                             # as the thread would
        with mock.patch.object(config, "get", side_effect=cfgs):                 # not the test run's demo fixture
            self.assertTrue(setup.state()["partial"])
            self.assertTrue(setup.summary()["partial"])
        with mock.patch.object(config, "get", side_effect=cfgs), mock.patch.object(setup.threading, "Thread") as th:
            self.assertTrue(setup.due({"s": {"cwd": "/x"}}, partial=False))      # the scan is done: measured again at once
            th.assert_called_once_with(target=setup._measure, args=({"s": {"cwd": "/x"}}, False), daemon=True, name="setup-measure")
        with mock.patch.object(setup, "gather", return_value={"mcp": [], "error": ""}):
            setup._measure({}, False)
        with mock.patch.object(config, "get", side_effect=cfgs):
            self.assertFalse(setup.state()["partial"])


class PartialTest(unittest.TestCase):
    def test_only_the_first_scan_is_partial(self):
        """An empty catalog that has been scanned once
        is rescanned on every stale call; that must not keep the health check
        waiting."""
        from desk import sessions
        with mock.patch.object(sessions.catalog, "ensure", return_value=({}, True)), \
                mock.patch.object(sessions.catalog, "status", return_value={"scanning": True, "checked": 0.0}):
            self.assertEqual(sessions.setup_partial(), ({}, True))               # the first scan: wait
        with mock.patch.object(sessions.catalog, "ensure", return_value=({}, True)), \
                mock.patch.object(sessions.catalog, "status", return_value={"scanning": True, "checked": 1700000000.0}):
            self.assertEqual(sessions.setup_partial(), ({}, False))              # a rescan of a known-empty catalog
        with mock.patch.object(sessions.catalog, "ensure", return_value=({"s": {"cwd": "/x"}}, False)), \
                mock.patch.object(sessions.catalog, "status", return_value={"scanning": False, "checked": 1700000000.0}):
            self.assertEqual(sessions.setup_partial(), ({"s": {"cwd": "/x"}}, False))
        with mock.patch.object(sessions.catalog, "ensure", return_value=({}, True)), \
                mock.patch.object(sessions.catalog, "status", return_value={"scanning": True, "checked": 1700000000.0}), \
                mock.patch.object(setup, "refresh", return_value=True) as rf:
            sessions.setup_refresh()
            rf.assert_called_once_with({}, partial=False)


class DigestTest(unittest.TestCase):
    def test_failed_servers_are_a_heads_up(self):
        cfg = config.get("digest")
        out = digest._heads([], time.time(), cfg, {}, {}, [], {"failed": ["sentry", "warehouse"], "measured": 7})
        mcp = [o for o in out if o["key"].startswith("mcp:")]
        self.assertEqual(len(mcp), 1)
        self.assertEqual(mcp[0]["title"], "2 MCP servers can't connect")
        self.assertIn("sentry and warehouse", mcp[0]["line"])
        self.assertEqual(mcp[0]["extras"], [{"label": "Open Setup", "href": "#setup"}])
        self.assertEqual([o for o in digest._heads([], time.time(), cfg, {}, {}, [], {"failed": []}) if o["key"].startswith("mcp:")], [])
        # project A's db and project B's db are different failures with the same name
        key = lambda sm: [o for o in digest._heads([], time.time(), cfg, {}, {}, [], sm) if o["key"].startswith("mcp:")][0]["key"]
        a = key({"failed": ["db"], "failed_keys": ["db@/code/a"], "measured": 7})
        b = key({"failed": ["db"], "failed_keys": ["db@/code/b"], "measured": 7})
        self.assertNotEqual(a, b)
        self.assertEqual(a, key({"failed": ["db"], "failed_keys": ["db@/code/a"], "measured": 9}))   # the time does not change the key
        rows = [{"name": "db", "scope": "/code/a", "status": "failed"}, {"name": "db", "scope": "", "status": "failed"}, {"name": "x", "status": "auth"}]
        sm = setup._summary_of(rows, 3)
        self.assertEqual((sm["failed"], sm["failed_keys"], sm["auth"], sm["total"]), (["db", "db"], ["db@/code/a", "db@"], 1, 3))


class RouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import ThreadingHTTPServer
        from desk import auth, server
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        auth.PORT[0] = cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_setup_routes_on_the_demo_fixture(self):
        import urllib.error
        import urllib.request
        from desk import auth
        with mock.patch.object(setup, "refresh") as rf:
            with urllib.request.urlopen(self.base + "/api/desk/setup", timeout=20) as r:
                d = json.loads(r.read())
            rf.assert_not_called()                                               # a GET starts nothing
        self.assertTrue(d["fixture"])
        self.assertEqual(d["mcp_counts"]["failed"], 3)
        self.assertEqual([(s["name"], s["scope"]) for s in d["mcp"]][:3], [("plugin:data:warehouse", ""), ("postgres-staging", "~/code/pipelines"), ("sentry", "")])
        self.assertEqual(len(d["skills"]), 4)
        req = urllib.request.Request(self.base + "/api/desk/setup_refresh", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Origin": self.base})
        with self.assertRaises(urllib.error.HTTPError) as cm:                   # spawns a process: the token is required
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 403)
        req.add_header("X-WL-Token", auth.TOKEN)
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read()), {"started": False})           # fixture: nothing runs
        with urllib.request.urlopen(self.base + "/api/desk/sessions", timeout=20) as r:
            meta = json.loads(r.read())
        self.assertEqual(meta["setup"]["failed"], ["plugin:data:warehouse", "postgres-staging", "sentry"])


if __name__ == "__main__":
    unittest.main()
