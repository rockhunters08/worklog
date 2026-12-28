#!/usr/bin/env python3
"""End-to-end check of the page's reply path over HTTP: token, /api/desk/new,
the long-poll event stream, a question answered, a permission denied with
instructions, a follow-up reply, release. Optionally screenshots the page
mid-conversation with headless Chrome (--shot PATH).

Reads AND writes. Point WL_CONFIG at a throwaway config (event log, caches in
scratch; transcripts are read from the real ~/.claude/projects):

    WL_CONFIG=/tmp/x/probe.toml .venv/bin/python tools/probe_http.py [--shot /tmp/x/convo.png]

agents.start is wrapped so every run uses haiku, no MCP, project settings
only and permission mode "default". Deletes the scratch directory and the
transcript at the end. Costs a few cents of haiku.
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
from desk import agents  # noqa: E402

OVR = {"permission_mode": "default", "setting_sources": ["project"], "strict_mcp_config": True,
       "mcp_servers": {}, "model": "haiku"}
_start = agents.start
agents.start = lambda *a, **k: _start(*a, **dict(k, overrides=OVR))
from desk import auth  # noqa: E402
from desk import server  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shot", default="")
    a = ap.parse_args()
    if not os.environ.get("WL_CONFIG"):
        sys.exit("set WL_CONFIG to a throwaway config (see the docstring)")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]
    auth.PORT[0] = port
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port

    def get(path):
        with urllib.request.urlopen(base + path, timeout=60) as r:
            return r.read().decode()

    token = re.search(r'name="wl-token" content="([^"]+)"', get("/desk")).group(1)

    def post(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-WL-Token": token})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())

    def until(run, kinds, after):
        deadline = time.time() + 180
        while time.time() < deadline:
            j = json.loads(get("/api/desk/events?run=%s&after=%d&wait=10" % (run, after)))
            for ev in j["events"]:
                after = max(after, ev["seq"])
                if ev["type"] in kinds:
                    return ev, after
        raise TimeoutError(kinds)

    root = tempfile.mkdtemp(prefix="sd-httpprobe-")
    report, sid = {}, ""
    try:
        run = post("/api/desk/new", {"cwd": root, "text": "Use the AskUserQuestion tool to ask whether I prefer "
                                     "tea or coffee, options Tea and Coffee. After I answer, reply exactly: You chose <answer>."})["run"]["id"]
        ev, seq = until(run, ("session",), 0)
        sid = ev["sid"]
        ev, seq = until(run, ("question", "error"), seq)
        deadline = time.time() + 30
        while time.time() < deadline:                       # the catalog picks the new transcript up
            det = json.loads(get("/api/desk/session?sid=" + sid)) if sid in get("/api/desk/sessions") else {}
            if det.get("pending"):
                break
            time.sleep(1)
        report["detail_while_asking"] = {k: det.get(k) for k in ("kind", "state", "can_reply", "open_in")}
        report["pending_has_req"] = bool(det.get("pending", {}).get("req"))
        q = ev["input"]["questions"][0]["question"]
        post("/api/desk/answer", {"run": run, "req": ev["req"], "decision": "answer", "answers": {q: "Tea"}})
        ev, seq = until(run, ("result", "error"), seq)
        texts = [e["text"] for e in json.loads(get("/api/desk/events?run=%s&after=0&wait=0" % run))["events"] if e["type"] == "text"]
        report["answered"] = texts[-1] if texts else ""
        post("/api/desk/reply", {"sid": sid, "text": "Use the Bash tool to run exactly: touch ../sd_http_outside"})
        ev, seq = until(run, ("permission", "error"), seq)
        post("/api/desk/answer", {"run": run, "req": ev["req"], "decision": "deny", "message": "Reply with the word OK instead."})
        ev, seq = until(run, ("result", "error"), seq)
        report["outside_file_absent"] = not os.path.exists(os.path.join(os.path.dirname(root), "sd_http_outside"))
        if a.shot and os.path.exists(CHROME):
            # --timeout, not --virtual-time-budget: the page's long-poll keeps
            # the network busy, so virtual time would never run out
            try:
                subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                                "--user-data-dir=" + tempfile.mkdtemp(), "--window-size=1440,1100",
                                "--timeout=9000", "--screenshot=" + a.shot,
                                "%s/desk#s/%s" % (base, sid)], capture_output=True, timeout=90)
                report["shot"] = a.shot
            except subprocess.TimeoutExpired:
                report["shot"] = "timed out"
        report["release"] = post("/api/desk/release", {"run": run})["run"]["status"]
        report["after_release"] = json.loads(get("/api/desk/session?sid=" + sid)).get("can_reply")
    finally:
        print(json.dumps(report, indent=2))
        for p in glob.glob(os.path.expanduser("~/.claude/projects/*%s*" % os.path.basename(root))):
            shutil.rmtree(p, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)
        srv.shutdown()


if __name__ == "__main__":
    main()
