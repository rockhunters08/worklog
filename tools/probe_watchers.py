#!/usr/bin/env python3
"""Check that Claude Code still writes watchers the way desk/watchers.py reads
them: the tool calls that arm one (Bash with run_in_background, Monitor,
Agent, ScheduleWakeup, CronCreate), the task id in the tool_result's
toolUseResult, the <task-notification> that ends one, and the shape of the
process table under a session's claude process.

Reads only: your transcripts under ~/.claude/projects (or --projects), the
session registry, and `ps`. Nothing is started, written or sent anywhere.

    tools/probe_watchers.py                 # the newest 150 transcripts
    tools/probe_watchers.py --limit 500
    tools/probe_watchers.py --projects /path/to/projects

Run it after a Claude Code upgrade; if a count that was non-zero goes to
zero, or a new result key appears, update watchers.py.
"""
import argparse
import collections
import glob
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from desk import watchers  # noqa: E402

ARMING = ("Bash", "Monitor", "Agent", "ScheduleWakeup", "CronCreate", "CronDelete", "TaskStop")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--limit", type=int, default=150, help="newest transcripts to read")
    a = ap.parse_args()
    files = sorted(glob.glob(os.path.join(a.projects, "*", "*.jsonl")), key=os.path.getmtime, reverse=True)[:a.limit]
    uses = collections.Counter()              # (tool, background?) -> calls
    result_keys = collections.defaultdict(collections.Counter)   # tool -> toolUseResult keys seen
    id_found = collections.Counter()          # tool -> results where task_id() found an id
    notices = collections.Counter()           # (record type, status) -> count
    versions = collections.Counter()
    stop_ids = collections.Counter()
    for f in files:
        pending = {}
        try:
            fh = open(f, "rb")
        except OSError:
            continue
        with fh:
            for line in fh:
                if not any(k in line for k in (b'"tool_use"', b'"tool_result"', b"task-notification")):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("isSidechain"):
                    continue
                if r.get("version"):
                    versions[r["version"]] += 1
                msg = r.get("message") or {}
                content = msg.get("content")
                if r.get("type") in ("user", "api-request-blob") and isinstance(content, (str, list)):
                    txt = content if isinstance(content, str) else "\n".join(
                        c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
                    for _tid, status in watchers.released(txt):
                        notices[(r.get("type"), status or "?")] += 1
                elif r.get("type") == "queue-operation":
                    for _tid, status in watchers.released(r.get("content") or ""):
                        notices[("queue-operation/" + str(r.get("operation")), status or "?")] += 1
                elif r.get("type") == "attachment":
                    att = r.get("attachment") or {}
                    for _tid, status in watchers.released(att.get("prompt") or ""):
                        notices[("attachment/" + str(att.get("type")), status or "?")] += 1
                if not isinstance(content, list):
                    continue
                for c in content:
                    if not isinstance(c, dict):
                        continue
                    if c.get("type") == "tool_use" and c.get("name") in ARMING and r.get("type") == "assistant":
                        inp = c.get("input") or {}
                        bg = bool(isinstance(inp, dict) and inp.get("run_in_background"))
                        if c["name"] == "Bash" and not bg:
                            continue
                        uses[(c["name"], bg)] += 1
                        pending[c.get("id")] = c["name"]
                        if c["name"] in ("TaskStop", "CronDelete"):
                            stop_ids[c["name"]] += bool(watchers.armed(c, "")[1].get("id"))
                    elif c.get("type") == "tool_result" and c.get("tool_use_id") in pending and r.get("type") == "user":
                        tool = pending.pop(c["tool_use_id"])
                        tur = r.get("toolUseResult")
                        if isinstance(tur, dict):
                            for k in tur:
                                result_keys[tool][k] += 1
                        txt = c.get("content")
                        if isinstance(txt, list):
                            txt = " ".join(x.get("text", "") for x in txt if isinstance(x, dict))
                        if watchers.task_id(tur, txt if isinstance(txt, str) else ""):
                            id_found[tool] += 1
    print("transcripts read: %d (newest first)" % len(files))
    print("Claude Code versions seen: %s" % ", ".join("%s (%d)" % kv for kv in versions.most_common(5)))
    print("\narming tool calls (main thread):")
    for (tool, bg), n in sorted(uses.items()):
        print("  %-16s %s%d" % (tool, "background  " if bg else "", n))
    print("\ntask id found in the result (watchers.task_id): %s" % dict(id_found))
    print("toolUseResult keys per tool:")
    for tool, ks in sorted(result_keys.items()):
        print("  %-16s %s" % (tool, ", ".join("%s(%d)" % kv for kv in ks.most_common(8))))
    print("\n<task-notification> records by (record type, status): %s" % dict(notices))
    print("stops with an id: %s" % dict(stop_ids))
    missing = [t for t in ("Bash", "Monitor") if not id_found.get(t) and any(k[0] == t for k in uses)]
    if missing:
        print("\nWARNING: calls seen but no task id found for %s: the result shape changed" % ", ".join(missing))
    if not any(t == "user" for t, _ in notices):
        print("WARNING: no <task-notification> in a user record: the notice shape changed")
    # the process table under live sessions
    try:
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,etime=,command="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as ex:
        print("\nps failed: %s" % ex)
        return
    procs = watchers.parse_ps(out)
    claude = [p for p, (_, _, cmd) in procs.items() if re.search(r"(^|/)claude(\s|$)|native-binary/claude|share/claude/versions", cmd)]
    kids = [(p, watchers.children(procs, p)) for p in claude]
    with_work = [(p, k) for p, k in kids if k]
    print("\nclaude processes: %d, with background work under them: %d" % (len(claude), len(with_work)))
    for p, k in with_work[:8]:
        for item in k[:3]:
            print("  pid %d: [%ds] %s%s" % (p, item["elapsed"], item["command"][:100], (" wakes in %ds" % (item["wake"] - __import__("time").time())) if item.get("wake") else ""))


if __name__ == "__main__":
    main()
