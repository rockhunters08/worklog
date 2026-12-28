"""Approvals: how a reply's tool calls are approved (the SDK permission mode)."""
import unittest

from desk import agents
from desk import config
from desk import log
from desk import sessions


class ModesTest(unittest.TestCase):
    def test_the_offered_modes_and_the_default(self):
        self.assertEqual(list(agents.MODES), ["default", "auto", "acceptEdits", "bypassPermissions"])
        self.assertEqual(config.DESK_DEFAULTS["desk"]["permission_mode"], "auto")
        self.assertEqual(agents.default_mode(), "auto")
        self.assertEqual(sessions.perm_for("nobody", {"perm": {}}), "auto")

    def test_the_config_default_is_used_when_it_is_an_offered_mode(self):
        from unittest import mock
        for cfg, want in (("acceptEdits", "acceptEdits"), ("", "auto"), ("plan", "default"), ("nonsense", "default")):
            with mock.patch.object(config, "get", return_value={"permission_mode": cfg}):
                self.assertEqual(agents.default_mode(), want, cfg)
                self.assertEqual(sessions.perm_for("nobody", {"perm": {}}), want, cfg)
                r = agents.Run("s", "/tmp")
                self.assertEqual(r.permission_mode, "default")                  # before start(): the SDK's own
        with mock.patch.object(config, "get", return_value={"permission_mode": "bypassPermissions"}):
            # a fresh session started from the desk without a setting gets the configured default too
            self.assertEqual(agents.default_mode(), "bypassPermissions")

    def test_the_log_keeps_a_sessions_mode_until_cleared(self):
        d = log._empty()
        log._apply(d, {"op": "sperm", "sid": "s1", "mode": "auto"})
        self.assertEqual(d["perm"], {"s1": "auto"})
        log._apply(d, {"op": "sperm", "sid": "s1", "mode": ""})
        self.assertEqual(d["perm"], {})
        self.assertIn("perm", log.desk_data())

    def test_a_sessions_setting_wins_over_the_config_default(self):
        dd = {"perm": {"s1": "acceptEdits", "s2": "plan"}}
        self.assertEqual(sessions.perm_for("s1", dd), "acceptEdits")
        self.assertEqual(sessions.perm_for("s2", dd), "default")        # not an offered mode: back to asking
        self.assertEqual(sessions.perm_for("s3", dd), "auto")           # no setting: the desk default

    def test_start_without_a_mode_uses_the_desk_default(self):
        """Start() itself, not just default_mode(). Start fresh
        and a new session from the desk pass no mode: the configured default is
        what their run gets; an explicit mode still wins over it."""
        import tempfile
        from unittest import mock
        cwd = tempfile.mkdtemp()
        cases = (({"permission_mode": "auto"}, None, "auto"),              # the code default
                 ({"permission_mode": "acceptEdits"}, None, "acceptEdits"),  # a configured override
                 ({"permission_mode": "nonsense"}, None, "default"),         # not an offered mode: ask
                 ({"permission_mode": "auto"}, "bypassPermissions", "bypassPermissions"))   # explicit wins
        for cfg, explicit, want in cases:
            with agents._runs_lock:
                agents._runs.clear()
                agents._by_sid.clear()
            with mock.patch.object(config, "get", return_value=cfg), \
                    mock.patch.object(agents, "sdk_available", return_value=True), \
                    mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
                run = agents.start("", "hello", cwd, new=True, permission_mode=explicit)
                self.assertEqual(run.permission_mode, want, (cfg, explicit))
            sched.call_args.args[0].close()                               # the coroutine that never ran
            with agents._runs_lock:
                agents._runs.clear()
                agents._by_sid.clear()

    def test_a_run_carries_its_mode(self):
        r = agents.Run("s", "/tmp")
        self.assertEqual(r.permission_mode, "default")
        self.assertEqual(r.public()["permission_mode"], "default")
        with self.assertRaises(agents.Refused):
            agents.set_permission_mode("r-none", "auto")
        with self.assertRaises(agents.Refused):
            agents.set_permission_mode("r-none", "plan")


class FakeClient:
    """Stands in for ClaudeSDKClient: records switches, can be slow or refuse."""

    def __init__(self, delay=0.0, fail=None):
        self.calls, self.delay, self.fail = [], delay, fail

    async def set_permission_mode(self, mode):
        import asyncio
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError(self.fail)
        self.calls.append(mode)


class SwitchTest(unittest.TestCase):
    """Switches while connecting, timed out, refused, concurrent."""

    def run_with(self, client):
        r = agents.Run("s-%d" % id(client), "/tmp")
        r.client = client
        r.status = "idle"
        with agents._runs_lock:
            agents._runs[r.id] = r
        self.addCleanup(lambda: agents._runs.pop(r.id, None))
        return r

    def test_a_switch_while_connecting_is_taken_for_the_options(self):
        r = self.run_with(None)
        agents.set_permission_mode(r.id, "auto")
        self.assertEqual(r.permission_mode, "auto")
        self.assertEqual(r.events[-1]["type"], "mode")

    def test_a_connected_run_is_switched_once_per_change(self):
        c = FakeClient()
        r = self.run_with(c)
        agents.set_permission_mode(r.id, "auto")
        agents.set_permission_mode(r.id, "auto")
        agents.set_permission_mode(r.id, "default")
        self.assertEqual(c.calls, ["auto", "default"])
        self.assertEqual(r.permission_mode, "default")

    def test_a_refusal_leaves_the_recorded_mode_alone(self):
        c = FakeClient(fail="Cannot set permission mode to auto: auto mode unavailable for this model")
        r = self.run_with(c)
        with self.assertRaises(agents.Refused) as cm:
            agents.set_permission_mode(r.id, "auto")
        self.assertIn("unavailable", str(cm.exception))
        self.assertEqual(r.permission_mode, "default")

    def test_a_timed_out_switch_makes_the_live_mode_unknown_until_the_answer_comes(self):
        import time
        c = FakeClient(delay=0.5)
        r = self.run_with(c)
        old = agents.SWITCH_TIMEOUT
        agents.SWITCH_TIMEOUT = 0.1
        try:
            with self.assertRaises(agents.Refused):
                agents.set_permission_mode(r.id, "auto")
            self.assertIsNone(r.permission_mode)
            self.assertIsNone(r.public()["permission_mode"])
            for _ in range(50):                        # the late answer is recorded when it lands
                if r.permission_mode == "auto":
                    break
                time.sleep(0.05)
            self.assertEqual(r.permission_mode, "auto")
            self.assertTrue(any(e.get("late") for e in r.events if e["type"] == "mode"))
        finally:
            agents.SWITCH_TIMEOUT = old

    def test_a_new_switch_waits_behind_an_outstanding_one(self):
        """A late answer must not overtake a newer switch."""
        import time
        c = FakeClient(delay=0.4)
        r = self.run_with(c)
        old = agents.SWITCH_TIMEOUT
        agents.SWITCH_TIMEOUT = 0.1
        try:
            with self.assertRaises(agents.Refused):        # auto: times out, stays outstanding
                agents.set_permission_mode(r.id, "auto")
            with self.assertRaises(agents.Refused) as cm:  # default right away: refused, the earlier one is still in flight
                agents.set_permission_mode(r.id, "default")
            self.assertIn("earlier switch", str(cm.exception))
            self.assertEqual(c.calls, [])                  # nothing sent on top of it
            time.sleep(0.5)                                # the outstanding one answers
            c.delay = 0                                    # the client is responsive again
            agents.set_permission_mode(r.id, "default")    # now sent, after it
            self.assertEqual(c.calls, ["auto", "default"])
            self.assertEqual(r.permission_mode, "default")
        finally:
            agents.SWITCH_TIMEOUT = old

    def test_concurrent_switches_are_serialised_so_the_last_request_wins(self):
        import threading
        c = FakeClient(delay=0.2)
        r = self.run_with(c)
        t = threading.Thread(target=agents.set_permission_mode, args=(r.id, "auto"))
        t.start()
        import time
        time.sleep(0.05)                                   # the first switch is in flight
        agents.set_permission_mode(r.id, "default")        # waits for it, then sends its own
        t.join()
        self.assertEqual(c.calls, ["auto", "default"])
        self.assertEqual(r.permission_mode, "default")

    def test_a_fork_inherits_the_choice_it_was_forked_with(self):
        """The fork's new id carries the choice it
        was started with (a snapshot), not the origin's current one; and a
        cleared fork choice means the configured default."""
        src, new = "src-%d" % id(self), "new-%d" % id(self)
        run = agents.Run(src, "/tmp", fork=True)
        run.saved_mode = "auto"                            # what reply() snapshotted when it started the fork
        run.sid = new
        log.set_perm(src, "bypassPermissions")             # the origin changed meanwhile: not what the fork inherits
        self.assertIs(agents.on_new_sid, sessions._inherit_perm)
        sessions._inherit_perm(run, src)
        self.assertEqual(log.desk_data()["perm"].get(new), "auto")
        # a plain resume (not a fork) copies nothing; an explicit choice on the fork is kept
        plain = agents.Run(src, "/tmp")
        plain.saved_mode, plain.sid = "auto", "other-%d" % id(self)
        sessions._inherit_perm(plain, src)
        self.assertIsNone(log.desk_data()["perm"].get(plain.sid))
        log.set_perm(new, "acceptEdits")
        sessions._inherit_perm(run, src)
        self.assertEqual(log.desk_data()["perm"].get(new), "acceptEdits")
        # clearing the fork's choice is the configured default, whatever the origin has
        log.set_perm(new, "")
        from unittest import mock
        with mock.patch.object(agents, "run_for", return_value=run):
            self.assertEqual(sessions.perm_for(new), "auto")
        for s in (src, new):
            log.set_perm(s, "")

    def test_start_snapshots_the_saved_choice(self):
        r = agents.Run("s", "/tmp")
        self.assertEqual(r.saved_mode, "")
        with self.assertRaises(agents.Refused):            # no SDK or a refused start still shows the parameter is accepted
            agents.start("", "", "/nonexistent-dir", new=True, saved_mode="auto")

    def test_a_mode_change_and_a_reply_share_one_lock_per_session(self):
        self.assertIs(sessions._perm_lock("a"), sessions._perm_lock("a"))
        self.assertIsNot(sessions._perm_lock("a"), sessions._perm_lock("b"))

    def test_set_perm_puts_the_saved_choice_back_when_the_live_switch_is_refused(self):
        from unittest import mock
        sid = SetPermTest.sid(self)
        run = agents.Run(sid, "/tmp")
        run.client = FakeClient(fail="no")
        run.status = "idle"
        with mock.patch.object(agents, "run_for", return_value=run):
            with agents._runs_lock:
                agents._runs[run.id] = run
            try:
                out = sessions.set_perm({"sid": sid, "mode": "acceptEdits"})
            finally:
                agents._runs.pop(run.id, None)
        self.assertEqual((out["ok"], out["applied"], out["mode"]), (False, False, "auto"))   # rolled back to the default
        self.assertEqual(sessions.detail(sid)["perm"], "")


class SetPermTest(unittest.TestCase):
    """The route behind the panel's Approvals select, on the demo data."""

    def sid(self):
        for _ in range(100):
            items = sessions.build()["items"]
            if items:
                return items[0]["sid"]
            import time
            time.sleep(0.2)
        raise AssertionError("no demo sessions")

    def test_set_and_clear_without_a_running_reply(self):
        sid = self.sid()
        out = sessions.set_perm({"sid": sid, "mode": "auto"})
        self.assertEqual(out, {"ok": True, "mode": "auto", "applied": False})
        d = sessions.detail(sid)
        self.assertEqual((d["perm"], d["perm_default"], list(d["perm_modes"])[0]), ("auto", "auto", "default"))
        out = sessions.set_perm({"sid": sid, "mode": ""})
        self.assertEqual(out["mode"], "auto")
        self.assertEqual(sessions.detail(sid)["perm"], "")

    def test_an_unknown_mode_is_refused(self):
        sid = self.sid()
        out = sessions.set_perm({"sid": sid, "mode": "plan"})
        self.assertFalse(out["ok"])
        self.assertIn("plan", out["error"])
        self.assertEqual(sessions.detail(sid)["perm"], "")



class RouteTest(unittest.TestCase):
    """Its own server, not a subclass of test_sessions.HttpTest: inheriting
    would run that class's tests a second time, against state they changed."""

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

    def post(self, path, body, token=None, origin=None):
        import json
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-WL-Token": token or "", "Origin": origin or ""})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def test_the_perm_route(self):
        from desk import auth
        sid = SetPermTest.sid(self)
        code, out = self.post("/api/desk/perm", {"sid": sid, "mode": "auto"}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"], out["mode"], out["applied"]), (200, True, "auto", False))
        code, out = self.post("/api/desk/perm", {"sid": sid, "mode": "plan"}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"]), (400, False))
        code, out = self.post("/api/desk/perm", {"sid": sid, "mode": ""}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["mode"]), (200, "auto"))
        self.assertEqual(sessions.detail(sid)["perm"], "")
        # without the token the route is refused (it can switch off approvals)
        code, out = self.post("/api/desk/perm", {"sid": sid, "mode": "bypassPermissions"})
        self.assertIn(code, (401, 403))
        self.assertEqual(sessions.detail(sid)["perm"], "")


if __name__ == "__main__":
    unittest.main()
