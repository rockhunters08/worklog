import json
import os
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock
from http.server import ThreadingHTTPServer

from desk import agents, sessions
from desk import restart
from desk import server
from desk import auth
from desk import summarise
from desk import usage


class DeriveTest(unittest.TestCase):
    ROW = {"sid": "s", "outcome": "Shipped it."}

    def k(self, d=None, live=None, dg=None, done=None):
        return sessions.derive(self.ROW, d or {}, live, None, dg, done)[:2]

    def test_live_states(self):
        bash = {"tool": "Bash", "text": "make", "why": "Build it"}
        ask = {"tool": "AskUserQuestion", "questions": [{"question": "A or B?"}]}
        w = {"status": "waiting", "waitingFor": "permission prompt", "where": "Cursor"}
        self.assertEqual(self.k({"pending": bash}, w), ("permission", "Build it"))
        self.assertEqual(self.k({"pending": ask}, w), ("question", "A or B?"))
        self.assertEqual(self.k({}, dict(w, waitingFor="dialog open"))[0], "input")
        busy = {"status": "busy", "where": "Terminal"}
        self.assertEqual(self.k({"tail": [{"tool": "Bash", "text": "pytest"}]}, busy), ("working", "Bash pytest"))
        self.assertEqual(self.k({"tail": [{"tool": "Thinking", "text": "Nine hosts match; writing a dry run."}]}, busy),
                         ("working", "Nine hosts match; writing a dry run."))

    def test_a_working_reply_of_ours_says_its_latest_tool_or_thinking_update(self):
        run = agents.Run("abc12345-0000", "/tmp")
        run.client, run.status = object(), "working"
        self.assertEqual(sessions._run_activity(run), "Thinking")
        run.emit({"type": "tool", "tool": "Bash", "text": "pytest -q", "desc": "Run the unit tests"})
        self.assertEqual(sessions._run_activity(run), "Run the unit tests")
        run.emit({"type": "thinking", "text": ""})                        # redacted thinking: no change
        self.assertEqual(sessions._run_activity(run), "Run the unit tests")
        run.emit({"type": "thinking", "text": "Two tests fail on the new mapping; fixing the fixture."})
        self.assertEqual(sessions._run_activity(run), "Two tests fail on the new mapping; fixing the fixture.")
        run.emit({"type": "tool", "tool": "Read", "text": "~/x/conftest.py"})
        self.assertEqual(sessions._run_activity(run), "Read ~/x/conftest.py")
        run.emit({"type": "you", "text": "now the other thing"})           # a follow-up on the reused run: the earlier turn's activity is not its
        self.assertEqual(sessions._run_activity(run), "Thinking")
        run.emit({"type": "thinking", "text": "Starting on the other thing."})
        self.assertEqual(sessions._run_activity(run), "Starting on the other thing.")

    def test_idle_and_closed(self):
        d = {"last_assistant_ts": "T1", "last_text": "All done.", "last_user_ts": "T0"}
        idle = {"status": "idle", "where": "Cursor"}
        self.assertEqual(self.k(d, idle, {"at": "T1", "needs": "others", "waiting": "Waiting on Sam"}),
                         ("others", "Waiting on Sam"))
        self.assertEqual(self.k(d, idle, {"at": "OLD", "needs": "nothing", "waiting": "stale"})[0], "done")
        self.assertEqual(self.k(dict(d, last_text="Merge it now?"), idle, {"at": "OLD"})[0], "input")
        self.assertEqual(self.k(dict(d, last_text="Ship it, or wait for review?"), None),
                         ("input", "Ship it, or wait for review?"))
        self.assertEqual(self.k(dict(d, prs=[{"url": "https://github.com/o/r/pull/3", "ts": "T2"}]), None)[0], "review")
        self.assertEqual(self.k(d, None), ("done", "Shipped it."))
        self.assertEqual(self.k(d, idle, done="2026-11-20")[0], "done")

    def test_last_question(self):
        self.assertEqual(sessions.last_question("Did X. Then Y.\n\nShould I merge it? Or wait."), "Should I merge it?")
        self.assertEqual(sessions.last_question("No questions here."), "")
        self.assertEqual(sessions.last_question("Should I ship it?\n\nSources:\n- [Retry docs](https://x.example/q?id=1)"),
                         "Should I ship it?")
        self.assertEqual(sessions.last_question("**Config:** should I fix the `settings.json` line?"),
                         "should I fix the settings.json line?")
        self.assertEqual(sessions.last_question("Group them *by label*, or _by area_? See snake_case_name and 2 * 3 * 4?"),
                         "See snake_case_name and 2 * 3 * 4?")
        self.assertEqual(sessions.last_question("Should I group them *by label*, or by area?"),
                         "Should I group them by label, or by area?")
        busy = {"status": "busy", "where": "Cursor"}
        tail = [{"tool": "Bash", "text": "cd /tmp && pytest -q", "desc": "Run the unit tests"}]
        self.assertEqual(self.k({"tail": tail}, busy), ("working", "Run the unit tests"))


class SummariseRetryTest(unittest.TestCase):
    def test_a_failed_summary_waits_unless_the_session_moves_on(self):
        with mock.patch.object(summarise, "waiting_ask", side_effect=RuntimeError("not logged in")), \
                mock.patch.object(summarise, "_log"), \
                mock.patch.object(summarise.config, "get", return_value={"summarise_waiting": True}), \
                mock.patch.dict(summarise._state, {"failures": {}, "queued": set()}):
            self.assertEqual(summarise.schedule([("sx", "t1", "text")]), 1)
            summarise._q.join()
            self.assertEqual(summarise.schedule([("sx", "t1", "text")]), 0)      # same turn: cooling down
            self.assertEqual(summarise.schedule([("sx", "t2", "text")]), 1)      # a new turn retries now
            summarise._q.join()
            summarise._state["failures"]["sx"] = ("t2", time.time() - summarise.RETRY_AFTER - 1)
            self.assertEqual(summarise.schedule([("sx", "t2", "text")]), 1)      # the cooldown is over
            summarise._q.join()


class AccountEnvTest(unittest.TestCase):
    def test_stock_login_leaves_the_variable_unset(self):
        from unittest import mock
        import os
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertEqual(sessions._account_env({}), {})
            os.environ["CLAUDE_CONFIG_DIR"] = "/Users/x/.claude-accounts/work"
            with self.assertRaises(sessions.agents.Refused):
                sessions._account_env({})
            os.environ["CLAUDE_CONFIG_DIR"] = ""                 # exported but empty: dropped, not inherited
            self.assertEqual(sessions._account_env({}), {})
            self.assertNotIn("CLAUDE_CONFIG_DIR", os.environ)


class ServerCodeTest(unittest.TestCase):
    """The banner that says the running server is older than the checkout."""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="desk-code-")
        os.mkdir(os.path.join(self.dir, "web"))
        for name, text in (("a.py", "x = 1\n"), ("web/desk.html", "<p>hi</p>"), ("notes.md", "not code")):
            with open(os.path.join(self.dir, name), "w") as f:
                f.write(text)
        self.saved = (restart.PKG, dict(restart._code))
        restart.PKG = self.dir
        restart._code.update(key=None, digest="", sha="", checked=0.0, started=None)
        restart._restart.update(pending=False, error="")

    def tearDown(self):
        import shutil
        restart._restart.update(pending=False, error="")
        restart.PKG = self.saved[0]
        restart._code.clear()
        restart._code.update(self.saved[1])
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, text, mtime):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(text)
        os.utime(path, (mtime, mtime))

    def test_only_changed_contents_count(self):
        self.assertFalse(restart.code_state(now=100)["stale"])
        self.write("a.py", "x = 1\n", 5_000_000)               # touched, same bytes: a checkout round trip
        self.assertFalse(restart.code_state(now=200)["stale"])
        self.write("notes.md", "edited", 5_000_100)             # not code
        self.assertFalse(restart.code_state(now=300)["stale"])
        self.write("web/desk.html", "<p>new</p>", 5_000_200)
        self.assertFalse(restart.code_state(now=305)["stale"])      # checked at most every 10 s
        self.assertTrue(restart.code_state(now=400)["stale"])
        self.write("web/desk.html", "<p>hi</p>", 5_000_300)          # back to what was loaded
        self.assertFalse(restart.code_state(now=500)["stale"])

    def test_restart_is_refused_while_something_would_be_cut_short(self):
        from unittest import mock
        from desk import agents
        working = [{"status": "working", "pending": [], "sid": "abc12345-0000"}]
        with mock.patch.object(agents, "runs_public", return_value=working):
            with self.assertRaises(agents.Refused) as cm:
                restart.restart(execv=mock.Mock())
        self.assertIn("working", str(cm.exception))
        asking = [{"status": "idle", "pending": [{"req": "r1"}], "sid": "abc12345-0000"}]
        with mock.patch.object(agents, "runs_public", return_value=asking):
            self.assertRaises(agents.Refused, restart.restart, execv=mock.Mock())
        with sessions._jobs_lock:
            sessions._jobs["ftest"] = {"id": "ftest", "state": "running"}
        try:
            with mock.patch.object(agents, "runs_public", return_value=[]):
                self.assertRaises(agents.Refused, restart.restart, execv=mock.Mock())
        finally:
            with sessions._jobs_lock:
                sessions._jobs.pop("ftest", None)

    def test_new_work_is_refused_once_a_restart_is_accepted(self):
        """A reply accepted between the busy check and the exec."""
        from unittest import mock
        from desk import agents
        go = threading.Event()
        with mock.patch.object(agents, "runs_public", return_value=[]):
            restart.restart(delay=5, execv=go.set)
        with self.assertRaises(agents.Refused) as cm:
            with restart._starting():
                self.fail("work started during a restart")
        self.assertIn("restarting", str(cm.exception))
        with mock.patch.object(agents, "runs_public", return_value=[]):
            restart.restart(delay=5, execv=go.set)            # a second click: still one exec scheduled
        self.assertEqual(sum(1 for t in threading.enumerate() if t.name == "desk-restart"), 1)

    def test_a_start_fresh_finishing_mid_check_still_blocks(self):
        """The job finishes (its new run already
        published) between the two reads. Reading runs first saw neither."""
        from unittest import mock
        from desk import agents
        job = {"id": "frace", "state": "running"}
        with sessions._jobs_lock:
            sessions._jobs["frace"] = job

        def snapshot():                          # taken just before the worker publishes its run,
            job["state"] = "done"                # which then marks the job done before jobs are read
            return []
        try:
            with mock.patch.object(agents, "runs_public", side_effect=snapshot):
                self.assertTrue(restart._busy_reasons())
        finally:
            with sessions._jobs_lock:
                sessions._jobs.pop("frace", None)

    def test_one_start_fresh_per_session_at_a_time(self):
        from desk import agents
        sid = "0b7e4c1a-0000-4000-8000-000000000001"
        with sessions._jobs_lock:
            sessions._jobs["fbusy"] = {"id": "fbusy", "sid": sid, "state": "running"}
        try:
            with mock.patch.object(agents, "sdk_available", return_value=True), \
                    mock.patch.object(sessions, "_entry", return_value={"cwd": "/tmp"}), \
                    mock.patch.object(sessions.threading, "Thread") as thread:
                with self.assertRaises(agents.Refused):
                    sessions.fresh({"sid": sid})
                thread.assert_not_called()
        finally:
            with sessions._jobs_lock:
                sessions._jobs.pop("fbusy", None)

    def test_a_handoff_that_never_answers_is_released(self):
        from desk import agents
        sid = "0b7e4c1a-0000-4000-8000-000000000001"
        run = agents.Run(sid, "/tmp")
        run.done.wait = lambda timeout=None: False                  # the 600 s wait times out
        job = {"id": "fstuck", "sid": sid, "state": "running"}
        with mock.patch.object(sessions, "_entry", return_value={"cwd": "/tmp"}), \
                mock.patch.object(sessions, "_account_env", return_value={}), \
                mock.patch.object(agents, "run_for", return_value=None), \
                mock.patch.object(agents, "conflict", return_value=""), \
                mock.patch.object(agents, "start", return_value=run), \
                mock.patch.object(agents, "release") as release:
            sessions._fresh_job(job, sid)
        release.assert_called_once_with(run.id)
        self.assertEqual(job["state"], "error")

    def test_a_merge_in_flight_blocks_a_restart(self):
        """Gh pr merge runs for up to 120 s."""
        from unittest import mock
        from desk import agents
        restart._restart["merging"] = 1
        try:
            with mock.patch.object(agents, "runs_public", return_value=[]):
                self.assertIn("a GitHub write is running", restart._busy_reasons())
        finally:
            restart._restart["merging"] = 0

    def test_a_failed_exec_lets_work_start_again(self):
        from unittest import mock
        from desk import agents

        def boom():
            raise OSError("exec failed")
        with mock.patch.object(agents, "runs_public", return_value=[]):
            restart.restart(delay=0.01, execv=boom)
        for _ in range(100):
            if not restart._restart["pending"]:
                break
            time.sleep(0.01)
        self.assertFalse(restart._restart["pending"])
        self.assertIn("exec failed", restart._restart["error"])
        with restart._starting():
            pass

    def test_the_token_survives_the_restart(self):
        """Other open pages must keep a valid token."""
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(auth, "TOKEN", "tok-old"), \
                mock.patch.object(restart.os, "execv") as ex:
            restart._exec_self()
            self.assertTrue(ex.called)
            self.assertEqual(os.environ[restart.TOKEN_ENV], "tok-old")
            auth.TOKEN = "tok-new-process"                       # what the new process mints
            restart._adopt_token()                               # what boot() does in the new process
            self.assertEqual(auth.TOKEN, "tok-old")
            self.assertNotIn(restart.TOKEN_ENV, os.environ)      # not passed on to anything it starts
        with mock.patch.object(auth, "TOKEN", "minted"):
            restart._adopt_token()                               # an ordinary start keeps its own
            self.assertEqual(auth.TOKEN, "minted")

    def test_run_ids_are_unique_across_restarts(self):
        """A page holding "r1" from before a restart must
        not reach a different run that reused the number."""
        from desk import agents
        r = agents.Run("s9", "/tmp")
        self.assertTrue(r.id.startswith("r%s-" % agents._INSTANCE))
        self.assertEqual(len(agents._INSTANCE), 6)

    def test_terminal_masters_close_on_exec(self):
        """Pty.fork() returns an inheritable master."""
        rd, wr = os.pipe()
        os.set_inheritable(rd, True)
        try:
            restart._close_on_exec()
            self.assertFalse(os.get_inheritable(rd))
        finally:
            os.close(rd)
            os.close(wr)

    def test_children_are_handed_over_and_reaped(self):
        from unittest import mock
        import types
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(restart, "_children", return_value=[111, 222]), \
                mock.patch.object(sessions.os, "execv"):
            restart._exec_self()
            self.assertEqual(os.environ[restart.CHILDREN_ENV], "111,222")
        pid = os.posix_spawn("/usr/bin/true", ["true"], dict(os.environ))   # ends at once: a zombie until reaped
        with mock.patch.dict(os.environ, {restart.CHILDREN_ENV: "%d,999999" % pid}, clear=False):
            t = restart._adopt_children(poll=0.05, limit=5)
            self.assertNotIn(restart.CHILDREN_ENV, os.environ)
        t.join(5)
        self.assertFalse(t.is_alive())
        with self.assertRaises(ChildProcessError):                       # already reaped by the thread
            os.waitpid(pid, os.WNOHANG)
        self.assertIsNone(restart._adopt_children())                        # an ordinary start: nothing to do

    def test_restart_runs_after_answering(self):
        from unittest import mock
        from desk import agents
        done = threading.Event()
        idle = [{"status": "idle", "pending": [], "sid": "abc12345-0000"}]
        with mock.patch.object(agents, "runs_public", return_value=idle):
            out = restart.restart(delay=0.01, execv=done.set)
        self.assertTrue(out["restarting"])
        self.assertTrue(done.wait(2))


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        auth.PORT[0] = cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=20) as r:
            body = r.read().decode()
            return json.loads(body) if r.headers.get_content_type() == "application/json" else body

    def post(self, path, body, token=None, origin=None):
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        if token:
            req.add_header("X-WL-Token", token)
        if origin:
            req.add_header("Origin", origin)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def sessions(self):
        for _ in range(50):
            d = self.get("/api/desk/sessions")
            if d["items"] and not d["scanning"]:
                return d
            time.sleep(0.2)
        self.fail("catalog never loaded")

    def test_desk_and_catalog_pages(self):
        html = self.get("/desk")
        self.assertIn('<meta name="wl-token" content="%s">' % auth.TOKEN, html)
        self.assertIn("<title>Worklog</title>", html)
        self.assertIn('<meta name="wl-dir" content="%s">' % server.HERE, html)
        cat = self.get("/")
        self.assertIn("<title>Worklog</title>", cat)
        self.assertIn('<meta name="wl-token" content="%s">' % auth.TOKEN, cat)
        self.assertIn("xterm", self.get("/static/xterm.css"))
        with self.assertRaises(urllib.error.HTTPError):
            self.get("/static/../server.py")
        d = self.get("/api/sessions")
        self.assertTrue({"items", "unsummarised", "enriching", "terminal_app"} <= set(d))

    def test_threads_through_the_catalog_routes(self):
        code, d = self.post("/api/event", {"op": "add", "title": "a thread", "prio": "P1"})
        self.assertEqual(code, 200)
        tid = next(i["id"] for i in d["items"] if i["title"] == "a thread")
        code, d = self.post("/api/event", {"op": "note", "id": tid, "text": "progress"})
        self.assertEqual(code, 200)
        self.assertIn("a thread", self.get("/api/handoff?id=" + tid)["text"])
        self.assertEqual(self.post("/api/event", {"op": "add", "title": "x"}, origin="http://evil.example")[0], 403)
        self.assertEqual(self.post("/api/event", {"op": "enrich"})[0], 403)          # spawns claude: token
        self.assertEqual(self.post("/api/event", {"op": "launch", "sid": "x"})[0], 403)
        self.assertNotIn(tid, str(self.get("/api/desk/sessions")["groups"]))       # desk ops ignore threads

    def test_list_states(self):
        d = self.sessions()
        kinds = {i["name"]: i["kind"] for i in d["items"]}
        self.assertEqual(kinds["Checkout p95 regression"], "permission")
        self.assertEqual(kinds["Nightly batch OOM"], "question")
        self.assertEqual(kinds["Node pool migration plan"], "input")
        self.assertEqual(kinds["Search index rebuild"], "working")
        self.assertEqual(kinds["Staging VPC drift"], "review")
        self.assertEqual(kinds["Onboarding checklist for Sam"], "others")
        self.assertEqual(kinds["Rotate API signing keys"], "done")
        self.assertEqual(d["groups"][:4], ["Incidents", "Migrations", "Infra", "Tooling"])   # other tests add more
        search = {i["name"]: i for i in d["items"]}["Search index rebuild"]
        self.assertEqual(search["health"]["level"], "restart")
        self.assertEqual(search["open_in"], "Terminal")

    def test_detail_and_organising(self):
        d = self.sessions()
        it = next(i for i in d["items"] if i["name"] == "Checkout p95 regression")
        det = self.get("/api/desk/session?sid=" + it["sid"])
        self.assertEqual(det["pending"]["command"], "kubectl -n checkout rollout restart deploy/api")
        self.assertEqual(det["open_in"], "Cursor")
        self.assertFalse(det["can_reply"])
        self.assertEqual(self.post("/api/desk/labels", {"sid": it["sid"], "labels": ["prod", "p1"]})[0], 200)
        self.assertEqual(self.post("/api/desk/group", {"sid": it["sid"], "group": "Hot"})[0], 200)
        det = self.get("/api/desk/session?sid=" + it["sid"])
        self.assertEqual((det["labels"], det["group"]), (["prod", "p1"], "Hot"))
        self.assertIn("Hot", det["groups"])
        self.assertEqual(self.post("/api/desk/group", {"sid": "not-a-uuid", "group": "x"})[0], 400)
        self.assertEqual(self.post("/api/desk/group_def", {"action": "rename", "name": "Hot", "to": "Hotter"})[0], 200)

    def test_spawning_routes_need_the_token_and_same_origin(self):
        d = self.sessions()
        sid = d["items"][0]["sid"]
        self.assertEqual(self.post("/api/desk/reply", {"sid": sid, "text": "hi"})[0], 403)
        self.assertEqual(self.post("/api/desk/reply", {"sid": sid, "text": "hi"}, token="wrong")[0], 403)
        self.assertEqual(self.post("/api/desk/reply", {"sid": sid, "text": "hi"}, token=auth.TOKEN,
                                   origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/api/desk/group", {"sid": sid, "group": "x"}, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/api/desk/answer", {"run": "r0", "req": "q0", "decision": "once"},
                                   token=auth.TOKEN)[0], 409)
        code, body = self.post("/api/desk/answer", {"run": "r0", "decision": "yolo"}, token=auth.TOKEN)
        self.assertEqual(code, 400)

    def test_pull_requests(self):
        self.sessions()
        prs = {p["key"]: p for p in self.get("/api/desk/prs")["items"]}
        self.assertEqual({k: p["kind"] for k, p in prs.items()},
                         {"example-co/infra#1288": "ready", "example-co/infra#1279": "merged",
                          "example-co/runbooks#19": "changes", "example-co/search#77": "failing"})
        self.assertEqual(prs["example-co/infra#1288"]["session"]["name"], "Staging VPC drift")
        det = self.get("/api/desk/pr?key=" + urllib.request.quote("example-co/infra#1288"))
        self.assertEqual([t["id"] for t in det["threads"] if not t["resolved"]], ["9001", "9002"])
        code, body = self.post("/api/desk/pr_prompt", {"key": "example-co/infra#1288", "ids": ["9001"]})
        self.assertEqual(code, 200)
        self.assertIn("@priya-demo on modules/vpc/main.tf line 41", body["prompt"])
        sha = det["pull"]["head_sha"]
        self.assertEqual(self.post("/api/desk/pr_send", {"key": "example-co/infra#1288", "ids": ["9001"]})[0], 403)
        self.assertEqual(self.post("/api/desk/pr_merge", {"key": "example-co/infra#1288", "method": "squash",
                                                          "head_sha": sha})[0], 403)
        from unittest import mock
        from desk import github
        with mock.patch.object(github, "merge") as m:                  # demo mode: never reaches GitHub
            code, body = self.post("/api/desk/pr_merge", {"key": "example-co/infra#1288", "method": "squash",
                                                          "head_sha": sha}, token=auth.TOKEN)
        self.assertEqual(code, 409)
        self.assertIn("demo", body["error"])
        m.assert_not_called()
        real = lambda sec: {} if sec == "prs" else dict(sessions.config.DEFAULTS.get(sec, {}), demo=False)
        with mock.patch.object(sessions.config, "get", side_effect=real), \
                mock.patch.object(github, "merge", return_value={"ok": True, "output": "merged", "command": "gh"}) as m:
            out = sessions.pr_merge({"key": "example-co/infra#1288", "method": "squash", "head_sha": sha,
                                 "delete_branch": True})
        self.assertTrue(out["ok"])
        self.assertEqual(m.call_args.args[1:], ("squash", sha))
        self.assertEqual(m.call_args.kwargs, {"delete_branch": True, "auto": False})
        self.assertEqual(self.get("/api/desk/sessions")["prs_open"], 3)

    def test_a_failed_first_read_does_not_hide_the_list(self):
        from desk import github
        t = github.tracker()
        self.sessions()
        saved = t.recs["example-co/runbooks#19"]
        t.recs["example-co/runbooks#19"] = {"key": "example-co/runbooks#19", "url": saved["url"],
                                            "error": "GET /repos/...: HTTP 404", "at": 1}   # never read: no kind
        try:
            items = {p["key"]: p for p in self.get("/api/desk/prs")["items"]}
        finally:
            t.recs["example-co/runbooks#19"] = saved
        self.assertEqual(items["example-co/runbooks#19"]["kind"], "error")
        self.assertEqual(items["example-co/infra#1288"]["kind"], "ready")      # the rest still listed

    def test_restart_needs_the_token_and_reports_the_code(self):
        from unittest import mock
        self.assertFalse(self.sessions()["server"]["stale"])
        self.assertEqual(self.post("/api/desk/restart", {})[0], 403)
        sid = self.sessions()["items"][0]["sid"]
        try:
            with mock.patch.object(restart, "_exec_self") as ex:
                code, body = self.post("/api/desk/restart", {}, token=auth.TOKEN)
                self.assertEqual(code, 200, body)
                for _ in range(40):
                    if ex.called:
                        break
                    time.sleep(0.05)
                self.assertTrue(ex.called)
            code, body = self.post("/api/desk/reply", {"sid": sid, "text": "hi"}, token=auth.TOKEN)
            self.assertEqual((code, "restarting" in body.get("error", "")), (409, True))
        finally:
            restart._restart.update(pending=False, error="")

    def test_merges_are_counted_and_gated(self):
        from unittest import mock
        seen = {}

        def slow_merge(body):
            seen["merging"] = restart._restart["merging"]
            raise RuntimeError("gh said no")
        with mock.patch.object(sessions, "pr_merge", side_effect=slow_merge):
            code, _ = self.post("/api/desk/pr_merge", {"key": "o/r#1"}, token=auth.TOKEN)
        self.assertEqual((code, seen["merging"], restart._restart["merging"]), (502, 1, 0))   # counted, then released
        restart._restart["pending"] = True
        try:
            with mock.patch.object(sessions, "pr_merge") as m:
                code, body = self.post("/api/desk/pr_merge", {"key": "o/r#1"}, token=auth.TOKEN)
            self.assertEqual((code, m.called), (409, False))
            self.assertIn("restarting", body["error"])
        finally:
            restart._restart["pending"] = False

    def test_the_desk_poll_schedules_catalog_enrichment(self):
        """With the catalog page gone, [enrich] auto must still
        run from the desk's own poll."""
        from unittest import mock
        with mock.patch.object(summarise, "schedule_catalog", return_value=(0, False)) as sch:
            self.sessions()
        self.assertTrue(sch.called)
        cat, meta, scanning = sch.call_args.args
        self.assertTrue(cat and isinstance(meta, dict) and scanning is False)

    def test_disk_low_follows_both_digest_thresholds(self):
        cfg = {"disk_free_pct": 10, "disk_free_gb": 20}
        self.assertFalse(sessions.disk_low(50e9, 100e9, cfg))
        self.assertTrue(sessions.disk_low(15e9, 100e9, cfg))                   # 15% but under 20 GB
        self.assertTrue(sessions.disk_low(5e9, 100e9, cfg))
        self.assertFalse(sessions.disk_low(5e9, 0, cfg))
        self.assertFalse(sessions.disk_low(1e9, 100e9, {"disk_free_pct": 0, "disk_free_gb": 0}))   # the demo turns it off

    def test_popover_disk_follows_the_digests_watched_volume(self):
        from unittest import mock
        from desk import digest
        with mock.patch.object(sessions.disk, "_fixture", return_value=""), \
                mock.patch.object(digest, "disk_state", return_value={"free": 3e9, "total": 500e9, "pct": 0.6, "low": True, "path": "/Volumes/ext"}):
            p = sessions.popover()
        self.assertEqual((p["disk"]["low"], p["disk"]["path"]), (True, "/Volumes/ext"))
        self.assertIn("stale", p["usage"])

    def test_popover_page_and_payload(self):
        html = self.get("/popover")
        self.assertIn('<meta name="wl-token" content="%s">' % auth.TOKEN, html)
        self.assertIn("Needs you", html)
        self.sessions()
        for _ in range(50):                                     # the demo's disk measurement runs in the background
            if self.get("/api/desk/disk")["measured"]:
                break
            time.sleep(0.1)
        p = self.get("/api/desk/popover")
        self.assertEqual(sorted(p), ["digest_new", "disk", "needs", "needs_ids", "needs_total", "now", "ready", "ready_ids", "ready_total", "usage", "waiting", "waiting_total", "working"])
        self.assertEqual(len(p["needs_ids"]), p["needs_total"])                 # the whole set, for the app's diffs
        self.assertEqual([n["name"] for n in p["needs"]][:2], ["Nightly batch OOM", "Release notes generator"])
        self.assertTrue(all(n["pending"] is None for n in p["needs"]))          # none is a desk-driven run
        self.assertEqual([r["key"] for r in p["ready"]], ["example-co/infra#1288"])
        self.assertEqual(p["ready"][0]["line"], "6/6 checks · approved · 2 open comments")
        self.assertEqual([w["name"] for w in p["working"]], ["Search index rebuild"])
        self.assertEqual(p["disk"]["free"], 41_200_000_000)

    def test_usage_from_fixture(self):
        for _ in range(50):
            u = self.get("/api/desk/usage")
            if u["bars"]:
                break
            time.sleep(0.1)
        self.assertEqual([b["label"] for b in u["bars"]], ["Session (5hr)", "Week · all models", "Week · Fable"])
        self.assertEqual(u["plan"], "max")

    def test_a_rebound_hostname_is_refused(self):
        for method, data in (("GET", None), ("POST", b"{}")):
            for path in ("/desk", "/api/desk/sessions", "/"):
                req = urllib.request.Request(self.base + path, data=data, method=method,
                                             headers={"Host": "evil.example:%d" % self.port})
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(req, timeout=10)
                self.assertEqual(cm.exception.code, 403, (method, path))
        req = urllib.request.Request(self.base + "/desk", headers={"Host": "localhost:%d" % self.port})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)

    def test_a_forced_usage_refresh_needs_the_token(self):
        with mock.patch.object(usage, "current", return_value={"bars": []}) as cur:
            self.get("/api/desk/usage?refresh=1")
            self.assertEqual(cur.call_args.kwargs, {"force": False})


if __name__ == "__main__":
    unittest.main()
