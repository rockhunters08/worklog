#!/usr/bin/env python3
"""Measure what the SDK's model and effort options do for Worklog: does
a run started with model=X / effort=Y record them in the transcript, does
client.set_model() switch a connected run for its next turn, and does an
effort given on --resume apply to the resumed session.

Reads AND writes: starts throwaway sessions (cheap models, no MCP, project
settings only) in a scratch directory, each asked for a one-word reply;
deletes the directory and the transcripts at the end. Costs a few cents.
Run with the venv that has claude-agent-sdk:

    .venv/bin/python tools/probe_model.py
"""
import asyncio
import glob
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from desk import agents  # noqa: E402

OVR = {"setting_sources": ["project"], "strict_mcp_config": True, "mcp_servers": {}}
ASK = "Reply with exactly one word: PONG. No tools."


def wait(run, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if run.status in ("idle", "error", "closed") and (run.result_text or run.error):
            return
        time.sleep(0.2)
    raise TimeoutError("no result within %ss (status %s, error %s)" % (timeout, run.status, run.error))


def last_assistant(root, sid):
    """The last assistant record of the session's transcript: model, requestedModel, effort."""
    for p in glob.glob(os.path.expanduser("~/.claude/projects/*%s*/%s.jsonl" % (os.path.basename(root), sid))):
        out = None
        with open(p) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("type") == "assistant":
                    out = {"model": (r.get("message") or {}).get("model"), "requestedModel": r.get("requestedModel"),
                           "effort": r.get("effort"), "perTurnEffort": r.get("perTurnEffort")}
        return out
    return None


def main():
    root = tempfile.mkdtemp(prefix="sd-modelprobe-")
    report = {"sdk": agents.sdk_version()}
    try:
        # 1. a new session with an explicit model and effort
        run = agents.start("", ASK, root, new=True, overrides=dict(OVR, effort="low"), model="haiku")
        wait(run)
        report["new_haiku_low"] = {"sid": run.sid, "result": run.result_text[:40], "error": run.error,
                                   "record": last_assistant(root, run.sid)}
        # 2. switch the connected run's model; the next turn should use it
        t0 = time.time()
        asyncio.run_coroutine_threadsafe(run.client.set_model("sonnet"), agents._ensure_loop()).result(timeout=20)
        agents.send(run.id, ASK)
        wait(run)
        report["set_model_sonnet"] = {"took_s": round(time.time() - t0, 2), "result": run.result_text[:40],
                                      "record": last_assistant(root, run.sid)}
        # 3. and back to the login default (None)
        asyncio.run_coroutine_threadsafe(run.client.set_model(None), agents._ensure_loop()).result(timeout=20)
        agents.send(run.id, ASK)
        wait(run)
        report["set_model_none"] = {"result": run.result_text[:40], "record": last_assistant(root, run.sid)}
        sid = run.sid
        agents.release(run.id)
        # 4. resume with another effort and no model: what does the resumed session run with?
        run2 = agents.start(sid, ASK, root, overrides=dict(OVR, effort="high"))
        wait(run2)
        report["resume_effort_high"] = {"sid": run2.sid, "result": run2.result_text[:40], "error": run2.error,
                                        "record": last_assistant(root, run2.sid)}
        agents.release(run2.id)
        # 5. resume with a model and no effort
        run3 = agents.start(sid, ASK, root, overrides=OVR, model="haiku")
        wait(run3)
        report["resume_model_haiku"] = {"result": run3.result_text[:40], "error": run3.error,
                                        "record": last_assistant(root, run3.sid)}
        agents.release(run3.id)
        # 6. a bad model id: what does the CLI do?
        run4 = agents.start("", ASK, root, new=True, overrides=OVR, model="claude-nonsense-9")
        wait(run4, timeout=60)
        report["bad_model"] = {"status": run4.status, "result": run4.result_text[:120], "error": run4.error[:200]}
        if run4.client is not None:
            agents.release(run4.id)
    except Exception as ex:
        report["error"] = "%s: %s" % (type(ex).__name__, ex)
    finally:
        print(json.dumps(report, indent=2))
        for d in glob.glob(os.path.expanduser("~/.claude/projects/*%s*" % os.path.basename(root))):
            shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
