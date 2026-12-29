"""Model and effort: which model a reply runs with, and how much effort."""
import json
import os
import tempfile
import unittest
from unittest import mock

from desk import agents
from desk import config
from desk import log
from desk import scan
from desk import sessions


class ChoicesTest(unittest.TestCase):
    def test_the_code_default_is_claude_codes_own(self):
        self.assertEqual(config.DESK_DEFAULTS["desk"]["model"], "")
        self.assertEqual(config.DESK_DEFAULTS["desk"]["effort"], "")
        self.assertEqual(agents.EFFORTS, ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(agents.default_model(), {"model": "", "effort": ""})

    def test_the_config_default_is_checked(self):
        for cfg, want in (({"model": "opus", "effort": "high"}, {"model": "opus", "effort": "high"}),
                          ({"model": "claude-opus-5-5[1m]", "effort": ""}, {"model": "claude-opus-5-5[1m]", "effort": ""}),
                          ({"model": "rm -rf /", "effort": "huge"}, {"model": "", "effort": ""})):
            with mock.patch.object(config, "get", return_value=cfg):
                self.assertEqual(agents.default_model(), want, cfg)

    def test_model_ids(self):
        for ok in ("opus", "claude-opus-5-5", "claude-opus-5-5[1m]", "claude-haiku-4-5-20251001"):
            self.assertTrue(agents.MODEL_RE.fullmatch(ok), ok)
        for bad in ("", " opus", "a b", "x" * 90, "-opus", "../x"):
            self.assertFalse(agents.MODEL_RE.fullmatch(bad), bad)

    def test_model_labels(self):
        for mid, label in (("claude-opus-5-5", "Opus 5.5"), ("claude-fable-5-1[1m]", "Fable 5.1 (1M)"),
                           ("claude-haiku-4-5-20251001", "Haiku 4.5 (20251001)"), ("claude-sonnet-5", "Sonnet 5"),
                           ("opus", "opus"), ("", ""), ("<synthetic>", "<synthetic>")):
            self.assertEqual(sessions.model_label(mid), label, mid)

    def test_claude_defaults_come_from_settings_json(self):
        d = tempfile.mkdtemp()
        with mock.patch.object(sessions.catalog, "config_dir_for", return_value=d):
            self.assertEqual(sessions.claude_defaults({}), {"model": "", "effort": "", "models": []})   # no file: built-in
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"model": "claude-fable-5-1", "effortLevel": "xhigh",
                           "modelSettings": {"claude-fable-5-1": {"effortLevel": "high"}, "claude-opus-5-5": {}}}, f)
            self.assertEqual(sessions.claude_defaults({}), {"model": "claude-fable-5-1", "effort": "high",     # per model first
                                                            "models": ["claude-fable-5-1", "claude-opus-5-5"]})
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"effortLevel": "silly", "modelSettings": "nope"}, f)
            self.assertEqual(sessions.claude_defaults({}), {"model": "", "effort": "", "models": []})
            with open(os.path.join(d, "settings.json"), "w") as f:
                f.write("{not json")
            self.assertEqual(sessions.claude_defaults({}), {"model": "", "effort": "", "models": []})
        # the effort default follows the model a reply would use, not only the login model
        with mock.patch.object(sessions.catalog, "config_dir_for", return_value=d):
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"model": "claude-opus-5-5", "effortLevel": "high",
                           "modelSettings": {"claude-sonnet-5-5": {"effortLevel": "medium"}}}, f)
            self.assertEqual(sessions.claude_defaults({})["effort"], "high")
            self.assertEqual(sessions.claude_defaults({}, "claude-sonnet-5-5")["effort"], "medium")
            self.assertEqual(sessions.claude_defaults({}, "claude-sonnet-5-5")["model"], "claude-opus-5-5")   # the login model stays
            self.assertEqual(sessions.claude_defaults({}, "sonnet")["effort"], "high")                    # an alias: the global level
        # a reply also sees the reply directory's project and local settings
        cwd = tempfile.mkdtemp()
        os.makedirs(os.path.join(cwd, ".claude"))
        with mock.patch.object(sessions.catalog, "config_dir_for", return_value=d):
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"model": "claude-opus-5-5", "effortLevel": "high",
                           "modelSettings": {"claude-opus-5-5": {"effortLevel": "xhigh"}, "claude-sonnet-5-5": {"effortLevel": "medium"}}}, f)
            with open(os.path.join(cwd, ".claude", "settings.json"), "w") as f:
                json.dump({"model": "claude-haiku-5-5", "modelSettings": {"claude-sonnet-5-5": {"effortLevel": "low"}}}, f)
            self.assertEqual(sessions.claude_defaults({"cwd": cwd}), {"model": "claude-haiku-5-5", "effort": "high",      # project model; haiku has no entry: global
                                                                     "models": ["claude-opus-5-5", "claude-sonnet-5-5"]})
            self.assertEqual(sessions.claude_defaults({"cwd": cwd}, "claude-sonnet-5-5")["effort"], "low")      # project entry wins per model
            self.assertEqual(sessions.claude_defaults({"cwd": cwd}, "claude-opus-5-5")["effort"], "xhigh")      # the login's entry still applies
            with open(os.path.join(cwd, ".claude", "settings.local.json"), "w") as f:
                json.dump({"effortLevel": "max", "model": "not a model"}, f)
            out = sessions.claude_defaults({"cwd": cwd})
            self.assertEqual((out["model"], out["effort"]), ("", "max"))                                          # local wins; not an id: ""
            self.assertEqual(sessions.claude_defaults({"cwd": os.path.join(cwd, "nowhere")})["model"], "claude-opus-5-5")   # no project files: the login's
        with mock.patch.object(sessions.catalog, "config_dir_for", side_effect=sessions.catalog.AccountError("x")):
            self.assertIn("models", sessions.claude_defaults({"account": "nobody@example.com"}))   # falls back, never raises

    def test_model_choices(self):
        cc = {"model": "claude-fable-5-1", "effort": "high", "models": ["claude-fable-5-1", "claude-opus-5-5"]}
        with mock.patch.object(config, "get", return_value={"models": ["claude-sonnet-5-5", "bad id"]}):
            ids = [c["id"] for c in sessions.model_choices(cc, "claude-opus-5")]
        self.assertEqual(ids, ["claude-fable-5-1", "claude-opus-5-5", "claude-sonnet-5-5", "claude-opus-5",
                               "fable", "opus", "sonnet", "haiku"])
        self.assertEqual(sessions.model_choices(cc, "")[0]["label"], "Fable 5.1")


class LogTest(unittest.TestCase):
    def test_the_log_keeps_a_sessions_model_until_cleared(self):
        d = log._empty()
        log._apply(d, {"op": "smodel", "sid": "s1", "model": "opus", "effort": ""})
        self.assertEqual(d["model"], {"s1": {"model": "opus", "effort": ""}})
        log._apply(d, {"op": "smodel", "sid": "s1", "model": "", "effort": "low"})
        self.assertEqual(d["model"], {"s1": {"model": "", "effort": "low"}})
        log._apply(d, {"op": "smodel", "sid": "s1", "model": "", "effort": ""})
        self.assertEqual(d["model"], {})
        self.assertIn("model", log.desk_data())

    def test_model_for(self):
        dd = {"model": {"s1": {"model": "haiku", "effort": "low"}, "s2": {"model": "no way", "effort": "max"},
                        "s3": {"model": "", "effort": "silly"}}}
        with mock.patch.object(config, "get", return_value={"model": "", "effort": ""}):
            self.assertEqual(sessions.model_for("s1", dd), {"model": "haiku", "effort": "low"})
            self.assertEqual(sessions.model_for("s2", dd), {"model": "", "effort": "max"})      # not an id: the default
            self.assertEqual(sessions.model_for("s3", dd), {"model": "", "effort": ""})
            self.assertEqual(sessions.model_for("s4", dd), {"model": "", "effort": ""})
        with mock.patch.object(config, "get", return_value={"model": "opus", "effort": "high"}):
            self.assertEqual(sessions.model_for("s1", dd), {"model": "haiku", "effort": "low"})   # its own wins
            self.assertEqual(sessions.model_for("s2", dd), {"model": "opus", "effort": "max"})
            self.assertEqual(sessions.model_for("s3", dd), {"model": "opus", "effort": "high"})   # "" or invalid = the default
            self.assertEqual(sessions.model_for("s4", dd), {"model": "opus", "effort": "high"})


class ScanTest(unittest.TestCase):
    def test_the_last_turns_model_and_effort_are_kept(self):
        e = scan._empty("s", "/x")
        rec = {"type": "assistant", "uuid": "u1", "timestamp": "2026-11-26T10:00:00Z", "effort": "xhigh",
               "message": {"id": "m1", "model": "claude-opus-5-5", "role": "assistant", "usage": {"input_tokens": 5},
                           "content": [{"type": "text", "text": "hi"}]}}
        scan._assistant(e, rec)
        self.assertEqual((e["model"], e["effort"]), ("claude-opus-5-5", "xhigh"))
        rec2 = dict(rec, uuid="u2", effort=None, message=dict(rec["message"], id="m2", model="claude-haiku-5-5"))
        scan._assistant(e, rec2)                      # a record without effort clears it (never Haiku · xhigh from an older Opus turn)
        self.assertEqual((e["model"], e["effort"]), ("claude-haiku-5-5", ""))
        rec3 = dict(rec, uuid="u3", effort="low", message=dict(rec["message"], id="m3", model="<synthetic>"))
        scan._assistant(e, rec3)                      # a synthetic turn is not a model
        self.assertEqual((e["model"], e["effort"]), ("claude-haiku-5-5", ""))


class FakeClient:
    def __init__(self, fail=None, delay=0.0):
        self.calls, self.fail, self.delay = [], fail, delay

    async def set_model(self, model):
        import asyncio
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError(self.fail)
        self.calls.append(model)

    async def set_permission_mode(self, mode):
        pass


class RunTest(unittest.TestCase):
    def setUp(self):
        with agents._runs_lock:
            agents._runs.clear()
            agents._by_sid.clear()

    tearDown = setUp

    def run_with(self, client, status="idle"):
        r = agents.Run("s-%d" % id(client), "/tmp")
        r.client, r.status = client, status
        with agents._runs_lock:
            agents._runs[r.id] = r
            agents._by_sid[r.sid] = r.id
        return r

    def test_a_run_carries_its_model_and_effort(self):
        r = agents.Run("s", "/tmp")
        self.assertEqual((r.model, r.effort, r.model_live), ("", "", ""))
        p = r.public()
        self.assertEqual((p["model"], p["effort"], p["model_live"]), ("", "", ""))

    @unittest.skipUnless(agents.sdk_available(), "needs claude-agent-sdk (run with the venv's python)")
    def test_options_carry_the_runs_model_and_effort(self):
        r = agents.Run("", "/tmp", new=True)
        r.model, r.effort = "haiku", "low"
        with mock.patch.object(agents, "sdk_available", return_value=True):
            o = agents._options(r)
        self.assertEqual((o.model, o.effort), ("haiku", "low"))
        r.model, r.effort = "", ""
        o = agents._options(r)
        self.assertIsNone(o.model)
        self.assertIsNone(o.effort)
        o = agents._options(r, model="opus")                 # tools: an explicit model wins
        self.assertEqual((o.model, r.model), ("opus", "opus"))

    def test_start_without_a_choice_uses_the_desk_default(self):
        cwd = tempfile.mkdtemp()
        cases = (({"model": "", "effort": "", "permission_mode": "auto"}, None, None, ("", "")),
                 ({"model": "opus", "effort": "high", "permission_mode": "auto"}, None, None, ("opus", "high")),
                 ({"model": "opus", "effort": "high", "permission_mode": "auto"}, "haiku", "low", ("haiku", "low")),
                 ({"model": "opus", "effort": "high", "permission_mode": "auto"}, "", "", ("", "")))   # explicit "" = Claude Code's
        for cfg, model, effort, want in cases:
            self.setUp()
            with mock.patch.object(config, "get", return_value=cfg), \
                    mock.patch.object(agents, "sdk_available", return_value=True), \
                    mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
                run = agents.start("", "hello", cwd, new=True, model=model, effort=effort)
                self.assertEqual((run.model, run.effort), want, (cfg, model, effort))
            sched.call_args.args[0].close()
        with mock.patch.object(agents, "sdk_available", return_value=True):
            with self.assertRaises(agents.Refused):
                agents.start("", "hello", cwd, new=True, effort="huge")
            with self.assertRaises(agents.Refused):
                agents.start("", "hello", cwd, new=True, model="not a model")

    def test_set_model_switches_a_connected_run(self):
        c = FakeClient()
        r = self.run_with(c)
        agents.set_model(r.id, "sonnet")
        self.assertEqual((c.calls, r.model), (["sonnet"], "sonnet"))
        agents.set_model(r.id, "sonnet")                      # no change: nothing sent
        agents.set_model(r.id, "")                            # back to Claude Code's own: None on the wire
        self.assertEqual((c.calls, r.model), (["sonnet", None], ""))
        self.assertEqual([e["model"] for e in r.events if e["type"] == "model"], ["sonnet", ""])
        with self.assertRaises(agents.Refused):
            agents.set_model(r.id, "bad id")
        with self.assertRaises(agents.Refused):
            agents.set_model("r-none", "opus")

    def test_a_refused_switch_leaves_the_runs_model(self):
        r = self.run_with(FakeClient(fail="no such model"))
        r.model = "opus"
        with self.assertRaises(agents.Refused) as cm:
            agents.set_model(r.id, "haiku")
        self.assertIn("no such model", str(cm.exception))
        self.assertEqual(r.model, "opus")

    def test_a_switch_while_connecting_is_taken_for_the_options(self):
        r = self.run_with(None, status="starting")
        agents.set_model(r.id, "haiku")
        self.assertEqual(r.model, "haiku")

    def test_start_does_not_hand_its_own_model_to_the_client(self):
        """A switch accepted while the client was still being
        built used to be overwritten by the model start() was called with."""
        cwd = tempfile.mkdtemp()
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            run = agents.start("", "hello", cwd, new=True, model="opus")
            coro = sched.call_args.args[0]
            self.assertEqual(coro.__name__, "_start")
            self.assertIsNone(coro.cr_frame.f_locals["model"])           # _start builds the options from run.model
            agents.set_model(run.id, "haiku")                            # still connecting: client is None
            self.assertEqual(run.model, "haiku")
            coro.close()

    def test_a_timed_out_switch_leaves_the_live_model_unknown(self):
        """The CLI may have applied a switch whose answer timed
        out, so the run's model is unknown until it answers, and the next
        reply always re-sends the saved choice."""
        import time
        c = FakeClient(delay=0.3)
        r = self.run_with(c)
        r.model = "opus"
        with mock.patch.object(agents, "SWITCH_TIMEOUT", 0.05):
            with self.assertRaises(agents.Refused) as cm:
                agents.set_model(r.id, "haiku")
            self.assertIn("unknown", str(cm.exception))
            self.assertIsNone(r.model)
            self.assertIsNone(r.public()["model"])
        for _ in range(50):                                              # the late answer is recorded
            if r.model == "haiku":
                break
            time.sleep(0.02)
        self.assertEqual((r.model, c.calls), ("haiku", ["haiku"]))
        self.assertTrue(any(e.get("late") for e in r.events if e["type"] == "model"))
        # an unknown live model never matches: start() re-sends the saved choice on reuse
        cwd = tempfile.mkdtemp()
        r.model, r.status = None, "idle"
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""), \
                mock.patch.object(agents, "set_model", wraps=lambda rid, m: setattr(r, "model", m)) as sw, \
                mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            agents.start(r.sid, "more", cwd, model="opus", effort=r.effort, permission_mode=r.permission_mode)
            sw.assert_called_once_with(r.id, "opus")
            sched.call_args.args[0].close()

    def test_a_reused_client_is_switched_or_replaced(self):
        cwd = tempfile.mkdtemp()
        c = FakeClient()
        r = self.run_with(c)
        r.model, r.effort = "", "high"
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""), \
                mock.patch.object(agents, "set_model", wraps=lambda rid, m: setattr(r, "model", m)) as sw, \
                mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            # same effort, another model: the idle client is kept and switched
            out = agents.start(r.sid, "more", cwd, model="haiku", effort="high", permission_mode=r.permission_mode)
            self.assertIs(out, r)
            sw.assert_called_once_with(r.id, "haiku")
            self.assertEqual(sched.call_count, 1)             # send()'s turn
            sched.call_args.args[0].close()
        r.status = "idle"
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""), \
                mock.patch.object(agents, "release") as rel, \
                mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            # another effort: no live switch exists, so the idle client is released and a fresh run resumes
            rel.side_effect = lambda rid: (setattr(r, "client", None), setattr(r, "status", "closed"))
            out = agents.start(r.sid, "more", cwd, model="haiku", effort="low", permission_mode=r.permission_mode)
            self.assertIsNot(out, r)
            rel.assert_called_once_with(r.id)
            self.assertEqual((out.model, out.effort), ("haiku", "low"))
            sched.call_args.args[0].close()


class SetModelTest(unittest.TestCase):
    """The route behind the panel's Model and Effort selects, on the demo data."""

    def sid(self):
        import time
        for _ in range(100):
            items = sessions.build()["items"]
            if items:
                return items[0]["sid"]
            time.sleep(0.2)
        raise AssertionError("no demo sessions")

    def test_set_and_clear_without_a_running_reply(self):
        sid = self.sid()
        out = sessions.set_model({"sid": sid, "model": "haiku", "effort": "low"})
        self.assertEqual(out, {"ok": True, "model": "haiku", "effort": "low", "applied": False, "effort_next": False})
        d = sessions.detail(sid)
        self.assertEqual(d["model"], {"model": "haiku", "effort": "low"})
        self.assertEqual(d["model_default"], {"model": "", "effort": ""})
        self.assertEqual(d["efforts"], agents.EFFORTS)
        self.assertIn("models", d["claude_default"])
        self.assertEqual(d["model_choices"][-1], {"id": "haiku", "label": "Haiku (latest)"})
        self.assertEqual(d["model_label"], "Opus 5.5")                         # the demo transcripts' model
        self.assertEqual(d["health"]["effort"], "xhigh")
        out = sessions.set_model({"sid": sid, "model": "", "effort": ""})
        self.assertEqual((out["ok"], out["model"], out["effort"]), (True, "", ""))
        self.assertEqual(sessions.detail(sid)["model"], {})

    def test_bad_values_are_refused(self):
        sid = self.sid()
        self.assertFalse(sessions.set_model({"sid": sid, "model": "not a model", "effort": ""})["ok"])
        self.assertFalse(sessions.set_model({"sid": sid, "model": "", "effort": "huge"})["ok"])
        # valid JSON that is not a string is refused, not an AttributeError
        self.assertFalse(sessions.set_model({"sid": sid, "model": 123, "effort": ""})["ok"])
        self.assertFalse(sessions.set_model({"sid": sid, "model": "", "effort": ["high"]})["ok"])
        self.assertFalse(sessions.set_perm({"sid": sid, "mode": ["auto"]})["ok"])
        self.assertTrue(sessions.set_model({"sid": sid, "model": None, "effort": None})["ok"])          # omitted / null = cleared
        self.assertEqual(sessions.detail(sid)["model"], {})

    def test_a_running_reply_is_switched_and_a_refusal_rolls_back(self):
        sid = self.sid()
        c = FakeClient()
        run = agents.Run(sid, "/tmp")
        run.client, run.status, run.effort = c, "idle", ""
        with mock.patch.object(agents, "run_for", return_value=run):
            with agents._runs_lock:
                agents._runs[run.id] = run
            try:
                out = sessions.set_model({"sid": sid, "model": "sonnet", "effort": "max"})
                self.assertEqual((out["ok"], out["applied"], out["effort_next"], c.calls), (True, True, True, ["sonnet"]))
                c.fail = "no"
                out = sessions.set_model({"sid": sid, "model": "haiku", "effort": "max"})
                self.assertEqual((out["ok"], out["applied"], out["model"]), (False, False, "sonnet"))   # rolled back
                self.assertEqual(sessions.detail(sid)["model"], {"model": "sonnet", "effort": "max"})
            finally:
                agents._runs.pop(run.id, None)
                log.set_model(sid, "", "")

    def test_a_fork_inherits_the_choice_it_was_started_with(self):
        import uuid
        src, new = str(uuid.uuid4()), str(uuid.uuid4())
        run = agents.Run(src, "/tmp", fork=True)
        run.sid, run.saved_model = new, {"model": "haiku", "effort": "low"}
        sessions._inherit_perm(run, src)
        self.assertEqual(log.desk_data()["model"].get(new), {"model": "haiku", "effort": "low"})
        plain = agents.Run(src, "/tmp", fork=True)
        plain.sid, plain.saved_model = str(uuid.uuid4()), None
        sessions._inherit_perm(plain, src)
        self.assertIsNone(log.desk_data()["model"].get(plain.sid))
        log.set_model(new, "", "")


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

    def post(self, path, body, token=None, origin=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        req.add_header("X-WL-Token", token or "")
        req.add_header("Origin", origin or "")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_the_model_route(self):
        from desk import auth
        sid = SetModelTest.sid(self)
        code, out = self.post("/api/desk/model", {"sid": sid, "model": "haiku", "effort": "low"}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"], out["model"], out["effort"]), (200, True, "haiku", "low"))
        code, out = self.post("/api/desk/model", {"sid": sid, "model": "x y", "effort": ""}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"]), (400, False))
        code, out = self.post("/api/desk/model", {"sid": sid, "model": 123, "effort": ["high"]}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"]), (400, False))
        code, out = self.post("/api/desk/perm", {"sid": sid, "mode": {"a": 1}}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["ok"]), (400, False))
        code, out = self.post("/api/desk/model", {"sid": sid, "model": "", "effort": ""}, token=auth.TOKEN, origin=self.base)
        self.assertEqual((code, out["model"]), (200, ""))
        self.assertEqual(sessions.detail(sid)["model"], {})
        code, out = self.post("/api/desk/model", {"sid": sid, "model": "haiku", "effort": ""}, origin=self.base)   # no token
        self.assertEqual(code, 403)
        self.assertEqual(sessions.detail(sid)["model"], {})


if __name__ == "__main__":
    unittest.main()
