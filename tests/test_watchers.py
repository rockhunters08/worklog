"""Watchers: what a session armed to wake itself."""
import os
import tempfile
import time
import unittest

from desk import scan
from desk import sessions
from desk import watchers
from desk import digest
from tests.test_scan import _w, asst, user

T = "2026-11-26T10:00:00Z"
T_EPOCH = watchers._epoch(T)


def call(tid, name, inp, ts=T):
    return asst("m-" + tid, [{"type": "tool_use", "id": tid, "name": name, "input": inp}], ts=ts, stop="tool_use")


def result(tid, text, tur=None, ts=T, error=False):
    block = {"type": "tool_result", "tool_use_id": tid, "content": text}
    if error:
        block["is_error"] = True
    return user([block], ts=ts, toolUseResult=tur)


def notice(task_id, status="completed", ts=T):
    return user("<task-notification>\n<task-id>%s</task-id>\n<status>%s</status>\n<summary>done</summary>\n"
                "</task-notification>" % (task_id, status), ts=ts)


class TranscriptTest(unittest.TestCase):
    """The record shapes Claude Code 2.1.332 writes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "s.jsonl")

    def scan(self, recs):
        with open(self.path, "w") as fh:
            for r in recs:
                _w(fh, r)
        e = scan._empty("sid", self.path)
        with open(self.path, "rb") as fh:
            scan.parse(e, fh)
        return e

    def test_a_background_command_is_a_watcher_until_its_notice(self):
        bg = {"command": "pr-watch.sh watch o/r 11", "description": "Wait for Copilot", "run_in_background": True}
        e = self.scan([call("t1", "Bash", bg),
                       result("t1", "Command running in background with ID: b123abc. Output is being written to: /x.output",
                              {"backgroundTaskId": "b123abc", "stdout": ""})])
        self.assertEqual(list(e["watchers"]), ["b123abc"])
        w = e["watchers"]["b123abc"]
        self.assertEqual((w["kind"], w["text"], w["id"]), ("watch", "Wait for Copilot", "b123abc"))
        e = self.scan([call("t1", "Bash", bg), result("t1", "...", {"backgroundTaskId": "b123abc"}), notice("b123abc")])
        self.assertEqual(e["watchers"], {})

    def test_a_background_command_that_finished_inline_is_not_a_watcher(self):
        bg = {"command": "make", "run_in_background": True}
        e = self.scan([call("t1", "Bash", bg), result("t1", "ok", {"stdout": "ok", "stderr": ""})])
        self.assertEqual(e["watchers"], {})

    def test_a_foreground_command_moved_to_the_background_is_a_watcher_too(self):
        """No run_in_background, yet the result names a task."""
        e = self.scan([call("t1", "Bash", {"command": "slow.sh"}),
                       result("t1", "Command did not complete within its 120s timeout and was moved to the background (ID: bq3lil7s1). Output...")])
        self.assertEqual(list(e["watchers"]), ["bq3lil7s1"])
        self.assertFalse(e["watchers"]["bq3lil7s1"]["pending"])

    def test_output_that_quotes_the_tools_sentence_is_not_a_watcher(self):
        """A probe script printed sample results, and the text
        fallback made the probe itself a watcher. A Bash result with stdout
        and no task id finished in the foreground, whatever it printed."""
        quoted = 'BG RUN: {"result": "Command running in background with ID: bl9dj0hpg. Output..."}\n'
        e = self.scan([call("t1", "Bash", {"command": "python probe.py"}),
                       result("t1", quoted, {"stdout": quoted, "stderr": "", "interrupted": False})])
        self.assertEqual(e["watchers"], {})
        e = self.scan([call("t1", "Bash", {"command": "python probe.py"}), result("t1", quoted)])   # no structured result either
        self.assertEqual(e["watchers"], {})
        self.assertEqual(watchers.task_id(None, "ls output\nCommand running in background with ID: b77xyz12. Output is"), "b77xyz12")

    def test_nothing_counts_until_a_successful_result(self):
        """A staged call is not a watcher; an error result
        discards a creation; a failed stop stops nothing; a new prompt ends
        every staged call."""
        bg = {"command": "x", "run_in_background": True}
        e = self.scan([call("t1", "Bash", bg)])
        self.assertTrue(e["watchers"]["t1"]["pending"])
        self.assertEqual(watchers.active(e, T_EPOCH + 60), [])
        e = self.scan([call("t1", "Bash", bg), result("t1", "Command running in background with ID: b1", {"backgroundTaskId": "b1"}, error=True)])
        self.assertEqual(e["watchers"], {})
        e = self.scan([call("t1", "CronCreate", {"cron": "0 7 * * 1", "prompt": "x"}), result("t1", "cron is invalid", error=True)])
        self.assertEqual(e["watchers"], {})
        e = self.scan([call("t1", "ScheduleWakeup", {"delaySeconds": 600, "reason": "r"}), result("t1", "no", error=True)])
        self.assertEqual(e["watchers"], {})
        live = [call("t1", "Bash", bg), result("t1", "...", {"backgroundTaskId": "b1"})]
        e = self.scan(live + [call("t2", "TaskStop", {"task_id": "b1"}), result("t2", "no such task", error=True)])
        self.assertEqual(list(e["watchers"]), ["b1"])
        e = self.scan(live + [call("t2", "TaskStop", {"task_id": "b1"})])          # stop never answered
        self.assertEqual(sorted(e["watchers"]), ["b1", "t2"])
        self.assertEqual([w["id"] for w in watchers.active(e, T_EPOCH + 60)], ["b1"])
        e = self.scan(live + [call("t3", "Bash", bg), user("next prompt", ts="2026-11-26T10:05:00Z")])
        self.assertEqual(list(e["watchers"]), ["b1"])                               # the staged t3 is over

    def test_a_monitor_keeps_its_expiry_and_a_taskstop_ends_it(self):
        mon = {"command": "until x; do sleep 5; done", "description": "CI", "timeout_ms": 900000}
        e = self.scan([call("t1", "Monitor", mon),
                       result("t1", "Monitor started (task bdzfk, expires in 15m)", {"taskId": "bdzfk", "timeoutMs": 900000, "persistent": False})])
        w = e["watchers"]["bdzfk"]
        self.assertEqual(w["kind"], "monitor")
        self.assertAlmostEqual(w["expires"], T_EPOCH + 900, delta=1)
        e = self.scan([call("t1", "Monitor", mon), result("t1", "started", {"taskId": "bdzfk", "timeoutMs": 900000}),
                       call("t2", "TaskStop", {"task_id": "bdzfk"}), result("t2", "stopped")])
        self.assertEqual(e["watchers"], {})

    def test_a_notice_in_a_text_block_also_counts(self):
        bg = {"command": "x", "run_in_background": True}
        e = self.scan([call("t1", "Bash", bg), result("t1", "...", {"backgroundTaskId": "b1"}),
                       user([{"type": "text", "text": "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"}])])
        self.assertEqual(e["watchers"], {})
        self.assertEqual(e["n_prompts"], 0)            # a notice is not a prompt

    def test_a_notice_absorbed_mid_turn_is_a_queue_operation_and_an_attachment(self):
        """Sessions looked parked when their tasks ended while the session was
        mid-turn, and that notice is written as
        a queue-operation plus a queued_command attachment, never as a user record."""
        bg = {"command": "x", "run_in_background": True}
        note = "<task-notification>\n<task-id>%s</task-id>\n<status>completed</status>\n</task-notification>"
        queue = {"type": "queue-operation", "operation": "enqueue", "timestamp": T, "sessionId": "s", "content": note % "b1"}
        att = {"type": "attachment", "isSidechain": False, "timestamp": T, "uuid": "u",
               "attachment": {"type": "queued_command", "prompt": note % "b2"}}
        start = [call("t1", "Bash", bg), result("t1", "...", {"backgroundTaskId": "b1"}),
                 call("t2", "Bash", bg), result("t2", "...", {"backgroundTaskId": "b2"})]
        e = self.scan(start)
        self.assertEqual(sorted(e["watchers"]), ["b1", "b2"])
        e = self.scan(start + [queue])
        self.assertEqual(list(e["watchers"]), ["b2"])
        e = self.scan(start + [queue, att])
        self.assertEqual(e["watchers"], {})
        # a sidechain attachment, or one of another type, changes nothing
        e = self.scan(start + [dict(att, isSidechain=True), dict(att, attachment={"type": "file", "prompt": note % "b1"})])
        self.assertEqual(sorted(e["watchers"]), ["b1", "b2"])

    def test_a_scheduled_wakeup_lasts_until_the_next_prompt_or_a_stop(self):
        e = self.scan([call("t1", "ScheduleWakeup", {"delaySeconds": 600, "reason": "watching CI", "prompt": "/loop x"}),
                       result("t1", "scheduled")])
        (w,) = e["watchers"].values()
        self.assertEqual((w["kind"], w["text"]), ("wakeup", "watching CI"))
        self.assertAlmostEqual(w["wake"], T_EPOCH + 600, delta=1)
        e = self.scan([call("t1", "ScheduleWakeup", {"delaySeconds": 600, "reason": "watching CI"}), result("t1", "ok"),
                       user("/loop x", ts="2026-11-26T10:10:00Z")])
        self.assertEqual(e["watchers"], {})
        e = self.scan([call("t1", "ScheduleWakeup", {"delaySeconds": 600, "reason": "watching CI"}), result("t1", "ok"),
                       call("t2", "ScheduleWakeup", {"stop": True}), result("t2", "stopped")])
        self.assertEqual(e["watchers"], {})

    def test_a_cron_takes_its_id_and_first_run_from_the_result_and_lasts_until_cron_delete(self):
        """CronCreate's toolUseResult {id, humanSchedule, recurring, durable, nextFireAt (ms)} (2.1.322)."""
        tur = {"id": "5d5f7524", "humanSchedule": "0 7 * * 1", "recurring": True, "durable": False, "nextFireAt": 1794836280000}
        e = self.scan([call("t1", "CronCreate", {"cron": "0 7 * * 1", "prompt": "/standup", "recurring": True}),
                       result("t1", "Scheduled recurring task 5d5f7524", tur)])
        self.assertEqual(list(e["watchers"]), ["5d5f7524"])
        w = e["watchers"]["5d5f7524"]
        self.assertEqual((w["kind"], w["cron"], w["recurring"], w["wake"]), ("cron", "0 7 * * 1", True, 1794836280.0))
        e = self.scan([call("t1", "CronCreate", {"cron": "0 7 * * 1", "prompt": "/standup", "recurring": True}), result("t1", "ok", tur),
                       call("t2", "CronDelete", {"id": "5d5f7524"}), result("t2", "ok")])
        self.assertEqual(e["watchers"], {})
        # no result shape at all: keyed by the call, still a watcher
        e = self.scan([call("t1", "CronCreate", {"cron": "0 7 * * 1", "prompt": "x", "recurring": True}), result("t1", "ok")])
        self.assertEqual(list(e["watchers"]), ["cron:t1"])

    def test_sidechain_and_foreground_calls_leave_no_watcher(self):
        e = self.scan([call("t1", "Bash", {"command": "ls"}), result("t1", "a b"),
                       dict(call("t2", "Monitor", {"command": "x"}), isSidechain=True)])
        self.assertEqual(e["watchers"], {})

    def test_the_cache_version_moved(self):
        self.assertGreaterEqual(scan.VERSION, 6)
        self.assertIn("watchers", scan._empty("s", "p"))


class ProcessTableTest(unittest.TestCase):
    PS = """\
    1     0 20-01:00:00 /sbin/launchd
  100     1    01:00:00 /Users/x/.local/share/claude/versions/2.1.332 --resume aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee
  101   100    00:59:00 npm exec @sentry/mcp-server@latest
  102   100       05:00 /bin/zsh -c -l eval '~/.claude/scripts/pr-watch.sh watch o/r 11' < /dev/null
  103   102       04:30 /bin/bash /Users/x/.claude/scripts/pr-watch.sh watch o/r 11
  104   103       00:20 sleep 60
  105   100       00:10 /opt/node /some/mcp.js
  200     1       10:00 /bin/bash /tmp/sync.sh aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee
  201     1       10:00 /bin/bash /tmp/other.sh ffffffff-bbbb-cccc-dddd-eeeeeeeeeeee
"""

    def test_children_are_one_root_per_job_with_its_sleep_wake_time(self):
        procs = watchers.parse_ps(self.PS)
        now = 1_000_000.0
        (root,) = watchers.children(procs, 100, now)
        self.assertEqual((root["pid"], root["elapsed"], root["procs"], root["wake"]), (102, 300, 3, now + 40))
        self.assertIn("pr-watch.sh watch o/r 11", root["command"])
        self.assertNotIn("eval", root["command"])

    def test_detached_scripts_are_tied_to_a_session_by_its_id(self):
        procs = watchers.parse_ps(self.PS)
        d = watchers.detached(procs, ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"])
        self.assertEqual([p["pid"] for p in d["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]], [200])
        self.assertEqual(watchers.detached(procs, []), {})

    def test_etime_forms(self):
        self.assertEqual(watchers._etime_seconds("05"), 5)
        self.assertEqual(watchers._etime_seconds("04:30"), 270)
        self.assertEqual(watchers._etime_seconds("01:00:00"), 3600)
        self.assertEqual(watchers._etime_seconds("20-01:00:00"), 20 * 86400 + 3600)


class ActiveTest(unittest.TestCase):
    def entry(self, **ws):
        return {"watchers": ws}

    def test_stale_rules(self):
        now = T_EPOCH + 3600
        d = self.entry(
            b1={"id": "b1", "kind": "watch", "text": "Wait for Copilot", "command": "pr-watch.sh watch o/r 11", "ts": T},
            m1={"id": "m1", "kind": "monitor", "text": "CI", "command": "until x", "ts": T, "expires": T_EPOCH + 900},
            w1={"id": "wake:t", "kind": "wakeup", "text": "watching CI", "ts": T, "wake": T_EPOCH + 600},
            w2={"id": "wake:u", "kind": "wakeup", "text": "later", "ts": T, "wake": now + 600},
        )
        prs = {"o/r#11": {"kind": "merged"}}
        out = {w["id"]: w for w in watchers.active(d, now, None, None, prs)}
        self.assertEqual(out["b1"]["stale"], "o/r#11 is already merged")
        self.assertIn("expired", out["m1"]["stale"])
        self.assertIn("wake time passed", out["wake:t"]["stale"])
        self.assertEqual(out["wake:u"]["stale"], "")
        self.assertEqual(out["wake:u"]["wake"], now + 600)
        # the PR still open: the watch is fine
        out = {w["id"]: w for w in watchers.active(d, now, None, None, {"o/r#11": {"kind": "ready"}})}
        self.assertEqual(out["b1"]["stale"], "")

    def test_a_one_off_cron_that_passed_is_dropped_and_a_recurring_one_kept(self):
        armed = time.time() - 7200
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(armed))
        past = time.localtime(armed + 3600)
        d = self.entry(c1={"id": "cron:1", "kind": "cron", "text": "check", "ts": iso, "recurring": False,
                           "cron": "%d %d %d %d *" % (past.tm_min, past.tm_hour, past.tm_mday, past.tm_mon)},
                       c2={"id": "cron:2", "kind": "cron", "text": "mine", "ts": iso, "recurring": True, "cron": "0 7 * * 1"})
        ids = [w["id"] for w in watchers.active(d, time.time())]
        self.assertEqual(ids, ["cron:2"])
        # with the result's first-run time: a one-off is dropped once it fired, a future one shows its wake
        now = time.time()
        d = self.entry(c3={"id": "a1", "kind": "cron", "text": "once", "ts": iso, "recurring": False, "cron": "x", "wake": now - 300},
                       c4={"id": "a2", "kind": "cron", "text": "soon", "ts": iso, "recurring": False, "cron": "x", "wake": now + 300})
        out = {w["id"]: w for w in watchers.active(d, now)}
        self.assertEqual(list(out), ["a2"])
        self.assertEqual(out["a2"]["wake"], now + 300)

    def test_a_background_agent_is_a_watcher_for_hours_not_days(self):
        """Its notice carries the agentId as the task id when it comes; one that
        never came (the session was lost) must not park the session for good."""
        d = self.entry(a1={"id": "a4c2b688efca12077", "kind": "agent", "text": "Research the docs", "ts": T})
        self.assertEqual([w["kind"] for w in watchers.active(d, T_EPOCH + 3600)], ["agent"])
        self.assertEqual(watchers.active(d, T_EPOCH + 7 * 3600), [])
        e_launch = {"isAsync": True, "status": "async_launched", "agentId": "a4c2b688efca12077"}
        self.assertEqual(watchers.task_id(e_launch, "Async agent launched successfully."), "a4c2b688efca12077")

    def test_a_process_gives_its_own_watcher_the_wake_time_and_an_unowned_one_is_shown_apart(self):
        """A sleep is matched to the task whose command the
        process runs; one nobody claims is a watcher of its own."""
        procs = watchers.parse_ps(ProcessTableTest.PS)
        now = T_EPOCH + 60
        own = {"id": "b1", "kind": "watch", "text": "Wait", "command": "~/.claude/scripts/pr-watch.sh watch o/r 11", "ts": T}
        (w,) = watchers.active(self.entry(b1=own), now, procs, 100)
        self.assertEqual((w["id"], w["wake"], w["elapsed"]), ("b1", now + 40, 300))
        other = {"id": "b2", "kind": "watch", "text": "Other", "command": "python slow.py", "ts": T}
        out = {w["id"]: w for w in watchers.active(self.entry(b2=other), now, procs, 100)}
        self.assertEqual(sorted(out), ["b2", "pid:102"])
        self.assertEqual((out["b2"]["wake"], out["pid:102"]["wake"]), (0, now + 40))
        # no transcript watcher at all: the process alone is shown, with its command
        (w,) = watchers.active({"watchers": {}}, now, procs, 100)
        self.assertEqual((w["kind"], w["wake"], w["elapsed"]), ("watch", now + 40, 300))
        self.assertIn("pr-watch.sh", w["command"])
        # the foreground command still running (its call is staged, no result yet) is not a watcher
        staged = {"id": "", "pending": True, "kind": "watch", "text": "", "command": "~/.claude/scripts/pr-watch.sh watch o/r 11", "ts": T}
        self.assertEqual(watchers.active(self.entry(t1=staged), now, procs, 100), [])

    def test_a_long_command_still_owns_its_process(self):
        """The display string keeps a long command's tail, so
        the match must use the whole wrapper text."""
        long_cmd = "cd /x && " + "echo filler; " * 40 + "python slow.py"
        ps = "  100     1    01:00:00 claude --resume aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n" \
             "  102   100       05:00 /bin/zsh -c -l eval '%s' < /dev/null\n  104   102       00:20 sleep 60\n" % long_cmd
        procs = watchers.parse_ps(ps)
        w = {"id": "b1", "kind": "watch", "text": "slow", "command": long_cmd[:400], "ts": T}
        (it,) = watchers.active(self.entry(b1=w), T_EPOCH + 60, procs, 100)
        self.assertEqual((it["id"], it["elapsed"], it["wake"]), ("b1", 300, T_EPOCH + 100))

    def test_a_root_that_is_the_sleep_full_command_ownership_and_pr_stale_for_process_entries(self):
        """"""
        now = T_EPOCH + 60
        ps = ("  100     1    01:00:00 claude --resume aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
              "  104   100       00:20 sleep 60\n"
              "  105   100       05:00 /bin/zsh -c -l eval 'cd /very/long/prefix/that/is/shared && ~/.claude/scripts/pr-watch.sh watch o/r 12' < /dev/null\n"
              "  106   105       00:10 sleep 30\n"
              "  200     1       10:00 /bin/bash /tmp/watch.sh aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee https://github.com/o/r/pull/13\n")
        procs = watchers.parse_ps(ps)
        # a direct child that is itself `sleep 60`, 20 s in: wakes in 40 s, counted once
        root = next(r for r in watchers.children(procs, 100, now) if r["pid"] == 104)
        self.assertEqual((root["wake"], root["procs"]), (now + 40, 1))
        # two watchers sharing a long prefix: the full command decides, not its first 60 chars
        w11 = {"id": "b11", "kind": "watch", "text": "11", "command": "cd /very/long/prefix/that/is/shared && ~/.claude/scripts/pr-watch.sh watch o/r 11", "ts": T}
        w12 = dict(w11, id="b12", text="12", command=w11["command"][:-2] + "12")
        out = {w["id"]: w for w in watchers.active(self.entry(b11=w11, b12=w12), now, procs, 100)}
        self.assertEqual((out["b11"]["elapsed"], out["b11"]["wake"]), (0, 0))
        self.assertEqual((out["b12"]["elapsed"], out["b12"]["wake"]), (300, now + 20))
        # process-only and detached entries get the PR check too
        prs = {"o/r#12": {"kind": "merged"}, "o/r#13": {"kind": "closed"}}
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        out = {w["id"]: w for w in watchers.active({"watchers": {}}, now, procs, 100, prs, 0, watchers.detached(procs, [sid])[sid])}
        self.assertEqual((out["pid:105"]["pr"], out["pid:105"]["stale"]), ("o/r#12", "o/r#12 is already merged"))
        self.assertEqual((out["pid:200"]["kind"], out["pid:200"]["pr"], out["pid:200"]["stale"]), ("detached", "o/r#13", "o/r#13 is already closed"))
        self.assertEqual(out["pid:104"]["pr"], "")
        self.assertTrue(watchers.any_stale(list(out.values())))
        self.assertFalse(watchers.any_stale([out["pid:104"]]))
        self.assertEqual(watchers.pr_url("o/r#12"), "https://github.com/o/r/pull/12")

    def test_the_tracker_gets_one_complete_snapshot(self):
        """Tracker.track() replaces its set and drops
        undated links, so transcript, watcher and process references go in
        together, each dated."""
        from desk import github
        ps = ("  100     1    01:00:00 claude --resume aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n"
              "  105   100       05:00 /bin/zsh -c -l eval 'gh pr checks 12 -R o/r --watch' < /dev/null\n"
              "  200     1       10:00 /bin/bash /tmp/watch.sh aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee https://github.com/o/r/pull/13\n")
        procs = watchers.parse_ps(ps)
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        live = {sid: {"pid": 100}}
        dcat = {sid: {"sid": sid, "prs": [{"url": "https://github.com/o/r/pull/10", "ts": T}],
                      "watchers": {"b1": {"id": "b1", "kind": "watch", "command": "pr-watch.sh watch o/r 11", "ts": T}}}}
        links = sessions.all_pr_links(dcat, live, procs, watchers.detached(procs, [sid]))
        self.assertEqual(sorted(links), ["https://github.com/o/r/pull/%d" % n for n in (10, 11, 12, 13)])
        for url, seen in links.items():
            self.assertTrue(all(s == sid and t for s, t in seen), (url, seen))
        t = github.Tracker.__new__(github.Tracker)
        t.recs, t._key_locks, t.lock = {}, {}, __import__("threading").Lock()
        t.track(links)
        self.assertEqual(sorted(t.recs), ["o/r#10", "o/r#11", "o/r#12", "o/r#13"])
        t.track(sessions.all_pr_links(dcat, live, procs, {}))       # the detached script ended: only its PR goes
        self.assertEqual(sorted(t.recs), ["o/r#10", "o/r#11", "o/r#12"])

    def test_detached_scripts_join_the_watchers(self):
        procs = watchers.parse_ps(ProcessTableTest.PS)
        sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        det = watchers.detached(procs, [sid])
        out = watchers.active({"watchers": {}}, T_EPOCH, None, None, None, 0, det[sid])
        self.assertEqual([(w["kind"], w["label"], w["elapsed"]) for w in out], [("detached", "Detached script", 600)])
        self.assertIn("sync.sh", out[0]["command"])

    def test_watchers_from_before_the_live_process_started_are_gone(self):
        """Claude quit before the notice and the session was
        resumed: the old process's tasks died with it; a durable cron did not."""
        d = self.entry(b1={"id": "b1", "kind": "watch", "text": "old", "command": "x", "ts": T},
                       c1={"id": "j1", "kind": "cron", "text": "nightly", "ts": T, "recurring": True, "cron": "0 7 * * *", "durable": True},
                       c2={"id": "j2", "kind": "cron", "text": "session-only", "ts": T, "recurring": True, "cron": "0 7 * * *", "durable": False})
        ids = lambda started: [w["id"] for w in watchers.active(d, T_EPOCH + 7200, started=started)]
        self.assertEqual(ids(0), ["b1", "j1", "j2"])
        self.assertEqual(ids(T_EPOCH + 3600), ["j1"])
        self.assertEqual(ids(T_EPOCH - 3600), ["b1", "j1", "j2"])

    def test_the_prs_watchers_wait_on_are_tracked(self):
        """A watched PR no session opened still needs to be
        polled, or its merge never makes the watcher stale."""
        w = {"kind": "watch", "command": "~/.claude/scripts/pr-watch.sh watch o/r 11 && echo ok", "ts": T, "id": "b1"}
        self.assertEqual(watchers.pr_of(w), "o/r#11")
        self.assertEqual(watchers.pr_of({"command": "gh pr checks 12 -R o/r --watch"}), "o/r#12")
        self.assertEqual(watchers.pr_of({"command": "gh pr view 13 --repo o/r"}), "o/r#13")
        self.assertEqual(watchers.pr_of({"text": "see https://github.com/o/r/pull/14#discussion_r1"}), "o/r#14")
        self.assertEqual(watchers.pr_of({"command": "cp a/b 5 ./x"}), "")        # not every `word/word N` is a PR
        dcat = {"s": {"sid": "s", "watchers": {"b1": w, "t9": dict(w, pending=True, id=""), "m": dict(w, kind="monitor")}}}
        self.assertEqual(watchers.pr_links(dcat), {"https://github.com/o/r/pull/11": [("s", T)]})

    def test_only_live_sessions_wait(self):
        d = self.entry(b1={"id": "b1", "kind": "watch", "text": "Wait for Copilot", "command": "x", "ts": T})
        ws = watchers.active(d, T_EPOCH + 60)
        row = {"sid": "s", "outcome": "Shipped it."}
        base = {"last_assistant_ts": T, "last_text": "All done.", "last_user_ts": T, "last_ts": T, "watchers": d["watchers"]}
        idle = {"status": "idle", "where": "Cursor"}
        self.assertEqual(sessions.derive(row, base, idle, None, None, None, None, ws)[:2],
                         ("waiting", "Background command: Wait for Copilot"))
        self.assertEqual(sessions.derive(row, base, None, None, None, None, None, [])[0], "done")       # closed
        self.assertEqual(sessions.derive(row, base, idle, None, None, "2026-11-20", None, ws)[0], "done")   # you marked it
        busy = {"status": "busy", "where": "Cursor"}
        self.assertEqual(sessions.derive(row, dict(base, tail=[{"tool": "Bash", "text": "make"}]), busy, None, None, None, None, ws)[0], "working")
        ws[0]["stale"] = "o/r#11 is already merged"
        self.assertEqual(sessions.derive(row, base, idle, None, None, None, None, ws)[1],
                         "Watcher looks stale: Background command: Wait for Copilot (o/r#11 is already merged)")

    def test_the_digest_flags_stale_watchers_and_does_not_call_a_parked_session_finished(self):
        items = [{"sid": "a", "name": "Copilot on #11", "kind": "waiting", "state": "Waiting on a watcher", "scope": "open",
                  "watchers": [{"kind": "watch", "label": "Background command", "text": "Wait", "stale": "o/r#11 is already merged",
                                "since": 0, "wake": 0, "expires": 0}]},
                 {"sid": "b", "name": "Parked", "kind": "waiting", "state": "Waiting on a watcher", "scope": "open",
                  "watchers": [{"kind": "monitor", "label": "Monitor", "text": "CI", "stale": "", "since": 0, "wake": 0, "expires": 0}]}]
        heads = digest._heads(items, T_EPOCH, {}, {"bars": []}, {"low": False}, [])
        (it,) = [h for h in heads if h["key"].startswith("watchers:")]
        self.assertEqual(it["title"], "1 watcher looks stale")
        self.assertIn("Copilot on #11", it["body"])
        self.assertEqual([x["href"] for x in it["extras"]], ["#s/a"])
        # a replacement watcher with the same text is a new item
        items[0]["watchers"][0]["id"] = "b1"
        k1 = [h for h in digest._heads(items, T_EPOCH, {}, {"bars": []}, {"low": False}, []) if h["key"].startswith("watchers:")][0]["key"]
        items[0]["watchers"][0]["id"] = "b2"
        k2 = [h for h in digest._heads(items, T_EPOCH, {}, {"bars": []}, {"low": False}, []) if h["key"].startswith("watchers:")][0]["key"]
        self.assertNotEqual(k1, k2)
        dcat = {"b": {"last_assistant_ts": T, "last_stop": "end_turn", "last_role": "assistant", "open_calls": {}}}
        self.assertEqual(digest._done(items, dcat, {"done": {}}, 0), [])


class DemoTest(unittest.TestCase):
    """The invented sessions: one parked on two live watchers, one on a stale one."""

    def test_the_demo_sessions_are_parked(self):
        for _ in range(100):                       # the first catalog pass runs in the background
            payload = sessions.build()
            items = {it["name"]: it for it in payload["items"]}
            if "Copilot review of the retry backoff PR" in items and not payload["scanning"]:
                break
            time.sleep(0.2)
        cp = items["Copilot review of the retry backoff PR"]
        self.assertEqual(cp["kind"], "waiting")
        self.assertEqual([w["kind"] for w in cp["watchers"]], ["watch", "monitor"])
        self.assertEqual(cp["summary"], "Background command: Wait for the Copilot review of #1288 (+1 more)")
        self.assertTrue(cp["watchers"][1]["expires"] > cp["watchers"][1]["since"])
        rw = items["Key rotation follow-up"]
        self.assertEqual(rw["kind"], "waiting")
        self.assertEqual(rw["watchers"][0]["stale"], "example-co/infra#1279 is already merged")
        self.assertTrue(rw["summary"].startswith("Watcher looks stale"))
        # the PR screen's own track() call keeps the watcher's PR
        from desk import github
        self.assertIn(cp["sid"], (github.tracker().recs.get("example-co/infra#1288") or {}).get("sessions", []))
        sessions.pr_list()
        self.assertIn(cp["sid"], (github.tracker().recs.get("example-co/infra#1288") or {}).get("sessions", []))
        pop = sessions.popover()
        self.assertEqual(pop["waiting_total"], 2)
        self.assertEqual({w["name"]: w["stale"] for w in pop["waiting"]},
                         {"Copilot review of the retry backoff PR": False, "Key rotation follow-up": True})
        d = sessions.detail(cp["sid"])
        self.assertEqual(len(d["watchers"]), 2)
        self.assertEqual(d["kind"], "waiting")


if __name__ == "__main__":
    unittest.main()
