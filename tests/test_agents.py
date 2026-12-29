import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from desk import agents


class LiveTest(unittest.TestCase):
    def test_registry_keeps_running_processes_only(self):
        d = tempfile.mkdtemp()
        for pid, sid in ((os.getpid(), "alive"), (999999, "dead")):
            with open(os.path.join(d, "%d.json" % pid), "w") as f:
                json.dump({"pid": pid, "sessionId": sid, "status": "idle"}, f)
        with open(os.path.join(d, "junk.json"), "w") as f:
            f.write("{not json")
        with mock.patch.object(agents, "_demo", return_value=False):
            self.assertEqual(list(agents.read_registry(d)), ["alive"])

    def test_state_of_prefers_a_newer_hook(self):
        reg = {"status": "busy", "statusUpdatedAt": (time.time() - 60) * 1000}
        self.assertEqual(agents.state_of(reg, None, None), ("busy", ""))
        hook = {"event": "Notification", "type": "permission_prompt", "at": time.time()}
        self.assertEqual(agents.state_of(reg, None, hook), ("waiting", "permission prompt"))
        old = dict(hook, at=time.time() - 3600)
        self.assertEqual(agents.state_of(reg, None, old), ("busy", ""))
        self.assertEqual(agents.state_of(reg, None, {"event": "Stop", "type": "", "at": time.time()}), ("idle", ""))
        waiting = {"status": "waiting", "waitingFor": "permission prompt", "statusUpdatedAt": time.time() * 1000}
        self.assertEqual(agents.state_of(waiting, None, None), ("waiting", "permission prompt"))
        self.assertEqual(agents.state_of(None, {"status": "idle", "waitingFor": "x"}, None), ("idle", ""))

    def test_hook_event_needs_a_session(self):
        self.assertFalse(agents.hook_event({}))
        self.assertTrue(agents.hook_event({"session_id": "s", "hook_event_name": "Stop"}))

    def test_start_refuses_a_session_open_elsewhere(self):
        with mock.patch.object(agents, "snapshot", return_value={"s1": {"pid": 1, "where": "Cursor"}}), \
                mock.patch.object(agents, "sdk_available", return_value=True):
            with self.assertRaises(agents.Refused) as cm:
                agents.start("s1", "hi", tempfile.mkdtemp())
            self.assertIn("open in Cursor", str(cm.exception))
            self.assertEqual(agents.conflict("s2"), "")
        with mock.patch.object(agents, "sdk_available", return_value=False):
            with self.assertRaises(agents.Refused):
                agents.start("s1", "hi", "/tmp")


@unittest.skipUnless(agents.sdk_available(), "claude-agent-sdk not installed")
class PermissionFlowTest(unittest.TestCase):
    """can_use_tool waits for the page's answer; each decision maps to the SDK result."""

    def ask(self, tool, inp, decision, suggestions=()):
        run = agents.Run("s", "/tmp")
        with agents._runs_lock:
            agents._runs[run.id] = run
        ctx = mock.Mock(suggestions=list(suggestions))
        fut = asyncio.run_coroutine_threadsafe(agents._can_use_tool(run, tool, inp, ctx), agents._ensure_loop())
        deadline = time.time() + 5
        while not run.pending and time.time() < deadline:
            time.sleep(0.01)
        req = next(iter(run.pending))
        self.assertEqual(run.status, "waiting")
        agents.answer(run.id, req, decision)
        return fut.result(5), run

    def test_once_always_deny_answer(self):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        r, run = self.ask("Bash", {"command": "ls"}, {"decision": "once"})
        self.assertIsInstance(r, PermissionResultAllow)
        self.assertEqual([e["type"] for e in run.events if e["type"] in ("permission", "resolved")], ["permission", "resolved"])
        sug = [mock.sentinel.rule]
        r, _ = self.ask("Bash", {"command": "ls"}, {"decision": "always"}, sug)
        self.assertEqual(r.updated_permissions, sug)
        r, _ = self.ask("Bash", {"command": "rm -rf x"}, {"decision": "deny", "message": "use git clean"})
        self.assertIsInstance(r, PermissionResultDeny)
        self.assertEqual(r.message, "The user declined this Bash call from Worklog. Instead, they say: use git clean")
        qs = {"questions": [{"question": "Tea?", "options": [{"label": "Yes"}]}]}
        r, run = self.ask("AskUserQuestion", qs, {"decision": "answer", "answers": {"Tea?": "Yes"}})
        self.assertEqual(r.updated_input, dict(qs, answers={"Tea?": "Yes"}))
        self.assertEqual(run.events[0]["type"], "question")

    def test_handoff_runs_may_not_use_tools(self):
        from claude_agent_sdk import PermissionResultDeny
        run = agents.Run("s", "/tmp")
        run.deny_tools = True
        r = asyncio.run_coroutine_threadsafe(agents._can_use_tool(run, "Bash", {}, mock.Mock(suggestions=[])),
                                             agents._ensure_loop()).result(5)
        self.assertIsInstance(r, PermissionResultDeny)
        self.assertFalse(run.events)


if __name__ == "__main__":
    unittest.main()


class EdgeCases1Test(unittest.TestCase):
    """Edge cases, set 1."""

    def setUp(self):
        with agents._runs_lock:
            agents._runs.clear()
            agents._by_sid.clear()

    tearDown = setUp                    # the fake runs must not leak into other test files

    def test_concurrent_replies_cannot_both_resume_a_session(self):
        cwd = tempfile.mkdtemp()
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""), \
                mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            first = agents.start("s1", "one", cwd)
            self.assertEqual(agents._by_sid["s1"], first.id)          # reserved before any client exists
            with self.assertRaises(agents.Refused):
                agents.start("s1", "two", cwd)
            self.assertEqual(sched.call_count, 1)
        sched.call_args.args[0].close()                               # the coroutine that never ran

    def test_send_reserves_the_run_before_scheduling(self):
        run = agents.Run("s2", "/tmp")
        run.client, run.status = object(), "idle"
        with agents._runs_lock:
            agents._runs[run.id] = run
        with mock.patch.object(agents.asyncio, "run_coroutine_threadsafe") as sched:
            agents.send(run.id, "one")
            self.assertEqual(run.status, "starting")
            with self.assertRaises(agents.Refused):
                agents.send(run.id, "two")
        self.assertEqual(sched.call_count, 1)
        sched.call_args.args[0].close()

    def test_a_handoff_never_reuses_a_reply_client(self):
        cwd = tempfile.mkdtemp()
        run = agents.Run("s3", cwd)
        run.client, run.status = object(), "idle"
        with agents._runs_lock:
            agents._runs[run.id] = run
            agents._by_sid["s3"] = run.id
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""):
            with self.assertRaises(agents.Refused):
                agents.start("s3", "note please", cwd, deny_tools=True)

    def test_an_idle_client_of_ours_does_not_hide_a_terminal_on_the_same_session(self):
        run = agents.Run("s8", "/tmp")
        run.client, run.status = object(), "idle"
        with agents._runs_lock:
            agents._runs[run.id] = run
            agents._by_sid["s8"] = run.id
        me = [(4242, "claude"), (os.getpid(), "python -m desk")]
        terminal = {"s8": {"pid": 4242, "entrypoint": "cli", "where": "Terminal"}}
        ours = {"s8": {"pid": 4242, "entrypoint": "sdk-py", "where": "Worklog"}}
        with mock.patch.object(agents, "_ancestry", return_value=[(4242, "claude"), (1, "launchd")]):
            self.assertEqual(agents.conflict("s8", ours), "Worklog")         # an SDK process, but not this server's
        with mock.patch.object(agents, "_ancestry", return_value=me):
            self.assertEqual(agents.conflict("s8", terminal), "Terminal")
            self.assertEqual(agents.conflict("s8", ours), "")

    def test_a_terminal_behind_our_newer_entry_still_blocks_a_reply(self):
        run = agents.Run("s9", "/tmp")
        run.client, run.status = object(), "idle"
        with agents._runs_lock:
            agents._runs[run.id] = run
            agents._by_sid["s9"] = run.id
        live = {"s9": {"pid": 4242, "entrypoint": "sdk-py", "where": "Worklog",
                       "writers": [(5151, "cli"), (4242, "sdk-py")]}}
        ancestry = {4242: [(4242, "claude"), (os.getpid(), "python -m desk")], 5151: [(5151, "claude"), (1, "launchd")]}
        with mock.patch.object(agents, "_ancestry", side_effect=lambda pid, depth=12: ancestry[pid]), \
                mock.patch.object(agents, "where_open", return_value="Terminal"):
            self.assertEqual(agents.conflict("s9", live), "Terminal")
            live["s9"]["writers"] = [(4242, "sdk-py")]
            self.assertEqual(agents.conflict("s9", live), "")

    def test_the_registry_keeps_every_live_process_on_a_session(self):
        d = tempfile.mkdtemp()
        for pid, ep, at in ((101, "cli", 1), (102, "sdk-py", 2)):
            with open(os.path.join(d, "%d.json" % pid), "w") as f:
                json.dump({"sessionId": "s", "pid": pid, "entrypoint": ep, "updatedAt": at}, f)
        with mock.patch.object(agents, "_alive", return_value=True), mock.patch.object(agents, "_demo", return_value=False):
            reg = agents.read_registry(d)
        self.assertEqual(reg["s"]["pid"], 102)
        self.assertEqual(sorted(reg["s"]["writers"]), [(101, "cli"), (102, "sdk-py")])

    def test_demo_mode_never_starts_a_real_claude(self):
        self.assertTrue(agents._demo())                                  # the tests run on the demo config
        run = agents.Run("", tempfile.mkdtemp(), new=True)
        with mock.patch.dict("sys.modules", {"claude_agent_sdk": None}):   # importing it would raise
            asyncio.run(agents._start(run, "hello", None, None))
        self.assertEqual(run.status, "error")
        self.assertIn("demo mode", run.error)
        self.assertIsNone(run.client)

    def test_a_failing_agents_command_is_an_error_not_an_empty_list(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="unknown command 'agents'")
        with mock.patch.object(agents, "cli_path", return_value="/bin/claude"), \
                mock.patch.object(agents.subprocess, "run", return_value=failed):
            items, err = agents.read_cli()
        self.assertEqual(items, [])
        self.assertIn("unknown command", err)

    def test_a_terminal_waits_for_a_busy_reply_and_takes_over_an_idle_one(self):
        busy = agents.Run("s5", "/tmp")
        busy.client, busy.status = object(), "working"
        idle = agents.Run("s6", "/tmp")
        idle.client, idle.status = mock.AsyncMock(), "idle"
        with agents._runs_lock:
            for r in (busy, idle):
                agents._runs[r.id] = r
                agents._by_sid[r.sid] = r.id
        with self.assertRaises(agents.Refused):
            agents.free_for_terminal("s5")
        self.assertIsNotNone(busy.client)
        client = idle.client
        agents.free_for_terminal("s6")
        client.disconnect.assert_awaited_once()
        self.assertEqual(idle.status, "closed")
        self.assertIsNone(agents.run_for("s6"))
        agents.free_for_terminal("no-such-session")

    def test_a_run_being_disconnected_takes_no_follow_up(self):
        run = agents.Run("s7", "/tmp")
        run.client, run.status = object(), "closing"
        with agents._runs_lock:
            agents._runs[run.id] = run
            agents._by_sid["s7"] = run.id
        with self.assertRaises(agents.Refused):
            agents.send(run.id, "one more thing")
        with mock.patch.object(agents, "sdk_available", return_value=True), \
                mock.patch.object(agents, "conflict", return_value=""):
            with self.assertRaises(agents.Refused):
                agents.start("s7", "and another", tempfile.mkdtemp())
        with self.assertRaises(agents.Refused):
            agents.free_for_terminal("s7")

    def test_event_numbers_stay_monotonic_after_trimming(self):
        run = agents.Run("s4", "/tmp")
        for i in range(2105):
            run.emit({"type": "tool", "n": i})
        seqs = [e["seq"] for e in run.events]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(seqs[-1], 2105)
        self.assertEqual([e["n"] for e in run.since(2103)], [2103, 2104])


@unittest.skipUnless(agents.sdk_available(), "claude-agent-sdk not installed")
class SdkEdgeCasesTest(unittest.TestCase):
    def test_handoff_runs_carry_a_deny_every_tool_hook(self):
        run = agents.Run("s", "/tmp")
        run.deny_tools = True
        opts = agents._options(run)
        matcher = opts.hooks["PreToolUse"][0]
        self.assertIsNone(matcher.matcher)                           # every tool
        out = asyncio.run(matcher.hooks[0]({"tool_name": "Bash"}, "t1", {}))
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(agents._options(agents.Run("s", "/tmp")).hooks)

    def test_the_answering_model_is_recorded_from_each_assistant_message(self):
        """A model switched mid-turn answers from the next turn on; the page's "running on" line
        reads model_live, so it must follow the assistant messages, not just the init report."""
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

        def result():
            return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                                 num_turns=1, session_id="s", result="ok")

        class Client:
            def __init__(self):
                self.turn = 0

            async def query(self, prompt):
                self.turn += 1

            async def receive_response(self):
                if self.turn == 1:
                    yield SystemMessage(subtype="init", data={"session_id": "s", "model": "claude-haiku-5-5"})
                    yield AssistantMessage(content=[TextBlock(text="hi")], model="claude-haiku-5-5")
                    yield AssistantMessage(content=[TextBlock(text="sub")], model="claude-opus-5-5", parent_tool_use_id="t1")   # a subagent's: ignored
                elif self.turn == 2:
                    yield AssistantMessage(content=[TextBlock(text="now sonnet")], model="claude-sonnet-5-5")
                else:
                    yield AssistantMessage(content=[TextBlock(text="API Error: 529")], model="<synthetic>")   # an API error's record
                yield result()
        run = agents.Run("s", "/tmp")
        run.client = Client()
        asyncio.run(agents._turn(run, "hi"))
        self.assertEqual(run.model_live, "claude-haiku-5-5")
        asyncio.run(agents._turn(run, "again"))
        self.assertEqual(run.model_live, "claude-sonnet-5-5")
        self.assertEqual(run.public()["model_live"], "claude-sonnet-5-5")
        asyncio.run(agents._turn(run, "once more"))
        self.assertEqual(run.model_live, "claude-sonnet-5-5")           # <synthetic> keeps the last real model

    def test_thinking_tool_description_and_result_excerpt_become_events(self):
        """SDK 0.2.189: the thinking text is redacted ("", estimated_tokens only); a
        thinking update (thinkingDisplay "updates") is a short thinking block WITH text. Tool results
        arrive in full and are shown as a capped excerpt; a Bash description heads its row."""
        from claude_agent_sdk import (AssistantMessage, ResultMessage, StreamEvent, TextBlock, ThinkingBlock,
                                      ToolResultBlock, ToolUseBlock, UserMessage)

        class Client:
            async def query(self, prompt):
                pass

            async def receive_response(self):
                yield StreamEvent(uuid="u", session_id="s", event={"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}})
                yield StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "", "estimated_tokens": 50}})
                yield StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "", "estimated_tokens": 150}})
                yield StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Nine hosts match; ", "estimated_tokens": None}}, parent_tool_use_id="sub")   # a subagent's: ignored
                yield AssistantMessage(content=[ThinkingBlock(thinking="", signature="sig")], model="claude-opus-5-5")
                yield AssistantMessage(content=[ThinkingBlock(thinking="Nine hosts match the filter; writing a dry run.", signature="sig")], model="claude-opus-5-5")
                yield AssistantMessage(content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls -la", "description": "List the scratch dir"})], model="claude-opus-5-5")
                yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="\n".join("line %d" % i for i in range(1, 20)), is_error=False)])
                yield AssistantMessage(content=[ToolUseBlock(id="t2", name="Read", input={"file_path": "/tmp/x"})], model="claude-opus-5-5")
                yield UserMessage(content=[ToolResultBlock(tool_use_id="t2", content=[{"type": "text", "text": "hello"}, {"type": "image", "source": {}}], is_error=True)])
                yield AssistantMessage(content=[TextBlock(text="done")], model="claude-opus-5-5")
                yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s", result="done")
        run = agents.Run("s", "/tmp")
        run.client = Client()
        asyncio.run(agents._turn(run, "hi"))
        evs = [{k: v for k, v in e.items() if k not in ("seq", "at")} for e in run.events if e["type"] not in ("status", "you")]
        self.assertEqual(evs[:3], [{"type": "think", "text": "", "tokens": 0}, {"type": "think", "text": "", "tokens": 50},
                                   {"type": "think", "text": "", "tokens": 150}])
        self.assertEqual(evs[3], {"type": "thinking", "text": ""})
        self.assertEqual(evs[4], {"type": "thinking", "text": "Nine hosts match the filter; writing a dry run."})
        self.assertEqual(run.last_thought, "Nine hosts match the filter; writing a dry run.")
        self.assertEqual(evs[5], {"type": "tool", "tool": "Bash", "text": "ls -la", "id": "t1", "desc": "List the scratch dir"})
        self.assertEqual(evs[6], {"type": "tool_result", "error": False, "id": "t1", "more": True,
                                  "text": "\n".join("line %d" % i for i in range(1, 13))})
        self.assertEqual(evs[7], {"type": "tool", "tool": "Read", "text": "/tmp/x", "id": "t2"})           # no description: no desc key
        self.assertEqual(evs[8], {"type": "tool_result", "error": True, "id": "t2", "text": "hello\n[image]", "more": False})
        self.assertEqual([e["type"] for e in evs[9:]], ["text", "result"])

    def test_result_excerpt_caps_lines_and_chars(self):
        self.assertEqual(agents.result_excerpt("  ok  "), ("ok", False))
        self.assertEqual(agents.result_excerpt(None), ("", False))
        self.assertEqual(agents.result_excerpt("x" * 2000), ("x" * agents.RESULT_CHARS, True))
        text, more = agents.result_excerpt("\n".join(str(i) for i in range(30)))
        self.assertEqual((text.count("\n"), more), (agents.RESULT_LINES - 1, True))
        self.assertEqual(agents.result_excerpt([{"type": "text", "text": "a"}, "odd", {"type": "tool_use"}]), ("a\n[content]\n[tool_use]", False))

    def test_an_error_result_ends_the_turn_as_an_error(self):
        from claude_agent_sdk import ResultMessage

        class Client:
            async def query(self, prompt):
                pass

            async def receive_response(self):
                yield ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
                                    is_error=True, num_turns=1, session_id="s", result="API Error: 529")
        run = agents.Run("s", "/tmp")
        run.client = Client()
        asyncio.run(agents._turn(run, "hi"))
        self.assertEqual(run.status, "error")
        self.assertEqual(run.result_text, "")
        self.assertIn("API Error: 529", run.error)
        self.assertTrue(run.done.is_set())
