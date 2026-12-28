#!/usr/bin/env python3
"""End-to-end check of Worklog's replying backend (agents.start/answer/...)
against the real Agent SDK and Claude Code on this machine.

Reads AND writes: starts a throwaway session (model haiku, no MCP, project
settings only, permission mode "default") in a scratch directory and drives it
the way the page does: answers an AskUserQuestion, approves one command,
denies another with a message, releases the session, resumes it, forks it.
Deletes the scratch directory and its transcripts at the end. Costs a few
cents of haiku. Run with the venv that has claude-agent-sdk:

    .venv/bin/python tools/probe_sdk.py
"""
import glob
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from desk import agents  # noqa: E402

OVR = {"permission_mode": "default", "setting_sources": ["project"], "strict_mcp_config": True,
       "mcp_servers": {}, "model": "haiku"}


def wait_for(run, kinds, after, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        for ev in run.since(after, timeout=1.0):
            after = max(after, ev["seq"])
            if ev["type"] in kinds:
                return ev, after
    raise TimeoutError("no %s within %ss (status %s, error %s)" % (kinds, timeout, run.status, run.error))


def main():
    root = tempfile.mkdtemp(prefix="sd-sdkprobe-")
    report = {"sdk": agents.sdk_version()}
    try:
        run = agents.start("", "Use the AskUserQuestion tool to ask me whether I prefer tea or coffee, "
                               "with exactly two options, Tea and Coffee. After I answer, reply with "
                               "exactly: You chose <my answer>.", root, new=True, overrides=OVR)
        ev, seq = wait_for(run, ("question", "error"), 0)
        report["question_event"] = {k: ev.get(k) for k in ("type", "tool", "text")}
        q = ev["input"]["questions"][0]["question"]
        agents.answer(run.id, ev["req"], {"decision": "answer", "answers": {q: "Coffee"}})
        ev, seq = wait_for(run, ("result", "error"), seq)
        report["answer_round_trip"] = run.result_text
        sid = run.sid
        report["sid"] = sid

        agents.send(run.id, "Use the Bash tool to run exactly this command and nothing else: mkdir probe_c")
        ev, seq = wait_for(run, ("permission", "error"), seq)
        report["permission_event"] = {k: ev.get(k) for k in ("tool", "text", "can_always")}
        time.sleep(2)
        reg = agents.read_registry()
        report["registry_while_waiting"] = {k: (reg.get(sid) or {}).get(k) for k in ("entrypoint", "status", "waitingFor")}
        agents.answer(run.id, ev["req"], {"decision": "once"})
        wait_for(run, ("result", "error"), seq)
        report["approved_once_ran"] = os.path.isdir(os.path.join(root, "probe_c"))

        seq = run.events[-1]["seq"]
        agents.send(run.id, "Use the Bash tool to run exactly this command and nothing else: touch ../sd_outside")
        ev, seq = wait_for(run, ("permission", "error"), seq)
        agents.answer(run.id, ev["req"], {"decision": "deny", "message": "Not that. Just reply with the word OK."})
        wait_for(run, ("result", "error"), seq)
        report["deny_reply"] = run.result_text[:200]
        report["denied_file_absent"] = not os.path.exists(os.path.join(os.path.dirname(root), "sd_outside"))

        report["conflict_with_own_run"] = agents.conflict(sid)
        agents.release(run.id)
        time.sleep(1)
        run2 = agents.start(sid, "What drink did I choose earlier? One word.", root, overrides=OVR)
        wait_for(run2, ("result", "error"), 0)
        report["resume_after_release"] = {"same_sid": run2.sid == sid, "reply": run2.result_text[:100]}
        agents.release(run2.id)

        run3 = agents.start(sid, "Reply with exactly: FORKED", root, fork=True, overrides=OVR)
        wait_for(run3, ("result", "error"), 0)
        report["fork"] = {"new_sid": run3.sid != sid, "reply": run3.result_text[:50]}
        agents.release(run3.id)
    finally:
        print(json.dumps(report, indent=2))
        for d in glob.glob(os.path.expanduser("~/.claude/projects/*%s*" % os.path.basename(root))):
            shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
