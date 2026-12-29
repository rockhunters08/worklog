import json
import os
import tempfile
import unittest

from desk import scan


def _w(fh, rec):
    fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def asst(mid, content, usage=None, ts="2026-11-20T10:00:01Z", stop="end_turn", side=False):
    return {"type": "assistant", "isSidechain": side, "timestamp": ts,
            "message": {"id": mid, "model": "claude-opus-5-5", "stop_reason": stop, "content": content,
                        "usage": usage or {"input_tokens": 10, "cache_read_input_tokens": 1000,
                                           "cache_creation_input_tokens": 90, "output_tokens": 50}}}


def user(content, ts="2026-11-20T10:00:00Z", **kw):
    r = {"type": "user", "isSidechain": False, "timestamp": ts, "cwd": "/tmp/x", "gitBranch": "main",
         "message": {"role": "user", "content": content}}
    r.update(kw)
    return r


class LayoutTest(unittest.TestCase):
    """Paths that must stay at the repo root after the move."""

    def test_an_unmapped_account_is_an_account_error(self):
        from desk import catalog
        with self.assertRaises(catalog.AccountError) as cm:
            catalog.config_dir_for("nobody@example.com")
        self.assertIn("nobody@example.com", str(cm.exception))

    def test_account_dirs_share_claudes_settings_files(self):
        """The settings -> config rename must not touch Claude's file names."""
        from desk import accounts
        self.assertIn("settings.json", accounts.SHARED)
        self.assertIn("settings.local.json", accounts.SHARED)
        self.assertNotIn("config.json", accounts.SHARED)

    def test_logs_and_caches_stay_at_the_root(self):
        from desk import config, summarise, scan, github
        self.assertEqual(os.path.basename(config.HERE), os.path.basename(os.path.dirname(config.PKG)))
        self.assertNotEqual(os.path.dirname(summarise.LOG), config.PKG)
        self.assertEqual(os.path.dirname(summarise.LOG), config.HERE)
        self.assertNotEqual(os.path.dirname(scan.CACHE), config.PKG)
        self.assertNotEqual(os.path.dirname(github.CACHE), config.PKG)


class ScanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "s.jsonl")

    def scan(self, e=None):
        e = e or scan._empty("sid", self.path)
        with open(self.path, "rb") as fh:
            scan.parse(e, fh)
        return e

    def test_an_api_error_ends_the_turn_until_a_real_reply(self):
        """Claude Code writes a failed turn as an assistant record with
        isApiErrorMessage (measured on 2.1.299-2.1.322)."""
        err = {"type": "assistant", "isSidechain": False, "timestamp": "2026-11-20T10:00:05Z",
               "isApiErrorMessage": True, "error": "server_error", "apiErrorStatus": 529,
               "message": {"id": "e1", "model": "<synthetic>", "stop_reason": "stop_sequence",
                           "content": [{"type": "text", "text": "API Error: 529 Overloaded."}],
                           "usage": {"input_tokens": 0, "output_tokens": 0}}}
        with open(self.path, "w") as f:
            _w(f, user("deploy it"))
            _w(f, err)
        e = self.scan()
        self.assertEqual(e["last_error"], {"ts": "2026-11-20T10:00:05Z", "code": "server_error", "status": 529,
                                           "text": "API Error: 529 Overloaded."})
        self.assertEqual(e["model"], "")                              # <synthetic> is not a model
        with open(self.path, "a") as f:
            _w(f, user("try again", ts="2026-11-20T10:01:00Z"))
        self.assertIsNotNone(self.scan(e)["last_error"])              # a retry alone does not clear it
        with open(self.path, "a") as f:
            _w(f, asst("m2", [{"type": "text", "text": "Deployed."}], ts="2026-11-20T10:01:30Z"))
        self.assertIsNone(self.scan(e)["last_error"])

    def test_usage_counted_once_per_message_and_context_is_latest(self):
        with open(self.path, "w") as f:
            _w(f, user("fix the build"))
            _w(f, asst("m1", [{"type": "thinking", "thinking": "..."}]))
            _w(f, asst("m1", [{"type": "text", "text": "On it."}]))           # same message, second block
            _w(f, asst("m2", [{"type": "text", "text": "Done."}],
                       {"input_tokens": 5, "cache_read_input_tokens": 3000, "cache_creation_input_tokens": 0,
                        "output_tokens": 20}))
        e = self.scan()
        self.assertEqual(e["tokens"], {"input": 15, "output": 70, "cache_read": 4000, "cache_create": 90})
        self.assertEqual(e["ctx"], 3005)
        self.assertEqual(e["ctx_peak"], 3005)
        self.assertEqual(e["last_text"], "Done.")
        self.assertEqual(e["last_role"], "assistant")
        self.assertEqual(e["n_prompts"], 1)

    def test_pending_tool_set_then_cleared_by_result_or_new_prompt(self):
        with open(self.path, "w") as f:
            _w(f, user("delete the pod"))
            _w(f, asst("m1", [{"type": "tool_use", "id": "t1", "name": "Bash",
                               "input": {"command": "kubectl delete pod x", "description": "Delete it"}}], stop="tool_use"))
        e = self.scan()
        self.assertEqual(e["pending"]["tool"], "Bash")
        self.assertEqual(e["pending"]["command"], "kubectl delete pod x")
        self.assertEqual(e["pending"]["why"], "Delete it")
        with open(self.path, "a") as f:
            _w(f, user([{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]))
        e = self.scan(e)
        self.assertIsNone(e["pending"])
        self.assertEqual(e["tail"][-1], {"tool": "Bash", "text": "kubectl delete pod x", "ts": "2026-11-20T10:00:01Z",
                                         "desc": "Delete it"})
        # thinking: the redacted block ("") leaves no trace; an update (thinkingDisplay "updates", a short
        # thinking block with text) is a line in the activity, whitespace folded
        with open(self.path, "a") as f:
            _w(f, asst("m-think0", [{"type": "thinking", "thinking": "", "signature": "s"}], ts="2026-11-20T10:00:02Z", stop=None))
            _w(f, asst("m-think1", [{"type": "thinking", "thinking": "  The pod is gone;\n  checking the\treplacement.  ", "signature": "s"}], ts="2026-11-20T10:00:03Z", stop=None))
        e = self.scan(e)
        self.assertEqual(e["tail"][-1], {"tool": "Thinking", "text": "The pod is gone; checking the replacement.", "ts": "2026-11-20T10:00:03Z"})
        self.assertEqual([t["tool"] for t in e["tail"]].count("Thinking"), 1)
        with open(self.path, "a") as f:
            _w(f, asst("m2", [{"type": "tool_use", "id": "t2", "name": "AskUserQuestion", "input": {"questions": [
                {"question": "Tea or coffee?", "header": "Drink", "multiSelect": False,
                 "options": [{"label": "Tea", "description": ""}, {"label": "Coffee", "description": "strong"}]}]}}]))
        e = self.scan(e)
        self.assertEqual(e["pending"]["questions"][0]["options"][1]["label"], "Coffee")
        with open(self.path, "a") as f:
            _w(f, user("never mind, carry on"))
        e = self.scan(e)
        self.assertIsNone(e["pending"])
        self.assertEqual(e["last_role"], "user")

    def test_parallel_tool_calls_are_tracked_by_id(self):
        with open(self.path, "w") as f:
            _w(f, user("look at both"))
            _w(f, asst("m1", [{"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}},
                              {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "/x"}}]))
            _w(f, user([{"type": "tool_result", "tool_use_id": "b", "content": "ok"}]))   # the later one first
        e = self.scan()
        self.assertEqual(e["pending"]["id"], "a")                  # still waiting on the earlier call
        with open(self.path, "a") as f:
            _w(f, asst("m2", [{"type": "tool_use", "id": "q", "name": "AskUserQuestion", "input": {"questions": []}},
                              {"type": "tool_use", "id": "c", "name": "Bash", "input": {"command": "pwd"}}]))
        e = self.scan(e)
        self.assertEqual(e["pending"]["tool"], "AskUserQuestion")  # a question wins over a later call
        with open(self.path, "a") as f:
            _w(f, user([{"type": "tool_result", "tool_use_id": "a", "content": "ok"},
                        {"type": "tool_result", "tool_use_id": "q", "content": "ok"},
                        {"type": "tool_result", "tool_use_id": "c", "content": "ok"}]))
        e = self.scan(e)
        self.assertIsNone(e["pending"])
        self.assertEqual(e["open_calls"], {})

    def test_compactions_prs_sidechains_and_meta_records(self):
        with open(self.path, "w") as f:
            _w(f, user("start"))
            _w(f, {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-11-20T11:00:00Z",
                   "compactMetadata": {"trigger": "auto", "preTokens": 900000, "postTokens": 30000}})
            _w(f, user("This session is being continued from a previous conversation...", isCompactSummary=True))
            _w(f, user("<command-name>/clear</command-name>"))
            _w(f, asst("side", [{"type": "text", "text": "subagent text"}], side=True))
            _w(f, {"type": "pr-link", "prUrl": "https://github.com/o/r/pull/7", "prNumber": 7,
                   "timestamp": "2026-11-20T12:00:00Z"})
        e = self.scan()
        self.assertEqual(e["compactions"], 1)
        self.assertEqual(e["last_compact"]["pre"], 900000)
        self.assertEqual(e["n_prompts"], 1)                     # summary and slash echo are not prompts
        self.assertEqual(e["last_text"], "")                     # the sidechain reply is ignored
        self.assertEqual(e["prs"], [{"url": "https://github.com/o/r/pull/7", "ts": "2026-11-20T12:00:00Z"}])

    def test_partial_last_line_is_left_for_next_pass(self):
        with open(self.path, "w") as f:
            _w(f, user("one"))
            f.write('{"type":"user","message":{"content":"tw')
        e = self.scan()
        self.assertEqual(e["n_prompts"], 1)
        with open(self.path, "a") as f:
            f.write('o"},"timestamp":"2026-11-20T10:00:05Z"}\n')
        e = self.scan(e)
        self.assertEqual(e["n_prompts"], 2)
        self.assertEqual(e["recent_prompts"], ["one", "two"])

    def test_demo_catalog_scans(self):
        cat = scan.scan()
        self.assertGreaterEqual(len(cat), 9)
        pend = [e["pending"]["tool"] for e in cat.values() if e["pending"]]
        self.assertCountEqual(pend, ["Bash", "AskUserQuestion"])


if __name__ == "__main__":
    unittest.main()
