#!/usr/bin/env python3
"""End-to-end check of "Start fresh" against the real Agent SDK.

Reads AND writes. Point WL_CONFIG at a throwaway config first, so the event
log, caches and handoff note land in scratch (the transcripts are read from
the real ~/.claude/projects, where the CLI writes them):

    WL_CONFIG=/tmp/x/probe.toml .venv/bin/python tools/probe_fresh.py

The config needs [accounts] default set to the login in ~/.claude, as for
replying to any session (catalog.config_dir_for refuses unmapped logins).

Starts a throwaway session (haiku, no MCP, project settings only) with a few
facts in it, runs the start-fresh job on it, and checks that the handoff note
carries the facts, the new session started in the same directory and replied,
the two are linked, and the old one is marked done. Deletes the scratch
directory and both transcripts at the end. Costs a few cents of haiku.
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
from desk import catalog  # noqa: E402
from desk import sessions  # noqa: E402
from desk import log  # noqa: E402
from desk import log  # noqa: E402

OVR = {"permission_mode": "default", "setting_sources": ["project"], "strict_mcp_config": True,
       "mcp_servers": {}, "model": "haiku"}


def main():
    if not os.environ.get("WL_CONFIG"):
        sys.exit("set WL_CONFIG to a throwaway config (see the docstring)")
    root = tempfile.mkdtemp(prefix="sd-freshprobe-")
    report = {"log": log.LOG}
    sids = []
    try:
        run = agents.start("", "We are planning a team picnic. Decided: Saturday the 12th, budget 300 dollars. "
                               "Still open: which park. The code word is PELICAN. Reply with just OK.",
                           root, new=True, overrides=OVR)
        if not run.done.wait(180):
            raise TimeoutError("first turn")
        sid = run.sid
        sids.append(sid)
        agents.release(run.id)
        deadline = time.time() + 120               # the first catalog scan runs in the background
        while sid not in catalog.ensure(max_age=0)[0] and time.time() < deadline:
            time.sleep(1)
        job = sessions.fresh({"sid": sid}, overrides=OVR)
        deadline = time.time() + 600
        while job["state"] == "running" and time.time() < deadline:
            time.sleep(1)
        report["job"] = {k: job.get(k) for k in ("state", "step", "error", "new_sid", "path")}
        note = job.get("note") or ""
        report["note_has_facts"] = {w: (w.lower() in note.lower()) for w in ("PELICAN", "Saturday", "300", "park")}
        if job.get("new_sid"):
            sids.append(job["new_sid"])
            new = agents.get_run(job["new_run"])
            deadline = time.time() + 300           # the fresh prompt invites a `git status`: deny tools here
            while not new.done.wait(1) and time.time() < deadline:
                for req in list(new.pending):
                    report.setdefault("new_session_asked_for", []).append(new.pending[req]["tool"])
                    agents.answer(new.id, req, {"decision": "deny", "message": "No tools in this probe; answer from the note."})
            report["new_session_reply"] = new.result_text[:400]
            report["new_session_cwd_same"] = os.path.realpath(new.cwd) == os.path.realpath(root)
            agents.release(new.id)
        dd = log.desk_data()
        report["linked"] = bool(job.get("new_sid")) and dd["next"].get(sid) == job["new_sid"]
        report["old_marked_done"] = sid in dd["done"]
        report["handoff_saved"] = bool(job.get("path")) and os.path.exists(job["path"])
    finally:
        print(json.dumps(report, indent=2))
        for s in sids:
            for p in glob.glob(os.path.expanduser("~/.claude/projects/*/%s.jsonl" % s)):
                os.remove(p)
        for d in glob.glob(os.path.expanduser("~/.claude/projects/*%s*" % os.path.basename(root))):
            shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
