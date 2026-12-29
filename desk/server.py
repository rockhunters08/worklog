#!/usr/bin/env python3
"""Local web app for the worklog. Binds to 127.0.0.1 only.

    python -m desk            # the desk at http://127.0.0.1:8787/desk, the catalog at /
    python -m desk -p 9000 -o # different port, open the browser
"""
import argparse
import html as _html
import json
import os
import re
import sys
import webbrowser
from urllib.parse import parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import agents
from . import auth
from . import catalog
from . import digest
from . import disk
from . import github
from . import issues
from . import log
from . import page
from . import restart
from . import sessions
from . import usage
from .config import CFG, HERE, PKG

PAGE = os.path.join(PKG, "web", "desk.html")
POPOVER = os.path.join(PKG, "web", "popover.html")


def _qs(handler):
    return parse_qs(handler.path.split("?", 1)[1]) if "?" in handler.path else {}


def _one(qs, k, default=""):
    return (qs.get(k) or [default])[0]


def _page(handler, page=None):
    try:
        with open(page or PAGE) as f:
            html = f.read()
    except OSError:
        return handler._send(500, {"error": "desk.html missing"})
    html = html.replace("<head>", '<head>\n<meta name="wl-token" content="%s">\n<meta name="wl-dir" content="%s">'
                        % (auth.TOKEN, _html.escape(HERE, quote=True)), 1)
    return handler._send(200, html, "text/html")


def do_get(handler, path):
    qs = _qs(handler)
    if path in ("/desk", "/desk/", "/desk.html"):
        return _page(handler)
    if path == "/popover":
        return _page(handler, POPOVER)
    if path == "/api/desk/popover":
        return handler._send(200, sessions.popover())
    if path == "/api/desk/sessions":
        return handler._send(200, sessions.build(_one(qs, "q")))
    if path == "/api/desk/session":
        d = sessions.detail(_one(qs, "sid"))
        return handler._send(200, d) if d else handler._send(404, {"error": "no such session"})
    if path == "/api/desk/events":
        run = agents.get_run(_one(qs, "run"))
        if not run:
            return handler._send(404, {"error": "no such run"})
        evs = run.since(int(_one(qs, "after", "0") or 0), timeout=float(_one(qs, "wait", "20")))
        return handler._send(200, {"events": evs, "run": run.public()})
    if path == "/api/desk/job":
        with sessions._jobs_lock:
            job = dict(sessions._jobs.get(_one(qs, "id")) or {})
        return handler._send(200, job) if job else handler._send(404, {"error": "no such job"})
    if path == "/api/desk/usage":
        return handler._send(200, usage.current(force=bool(_one(qs, "refresh")) and handler._authorised(qs)))
    if path == "/api/desk/digest":
        return handler._send(200, sessions.digest_view(_one(qs, "range", "away")))
    if path == "/api/desk/disk":
        return handler._send(200, disk.state())
    if path == "/api/desk/setup":
        return handler._send(200, sessions.setup_state())
    if path == "/api/desk/issues":
        if not issues.enabled():
            return handler._send(404, {"error": "the Issues screen is off ([issues] enabled)"})
        return handler._send(200, issues.state())
    if path == "/api/desk/dirs":
        return handler._send(200, {"dirs": sessions.recent_dirs()})
    if path == "/api/desk/prs":
        return handler._send(200, sessions.pr_list())
    if path == "/api/desk/pr":
        d = sessions.pr_detail(_one(qs, "key"))
        return handler._send(200, d) if d else handler._send(404, {"error": "no such pull request"})
    return handler._send(404, {"error": "not found"})


SPAWNING = {"reply", "answer", "stop", "release", "fresh", "new", "pr_send", "pr_merge", "restart",
            "issues_refresh", "issue_fix", "issue_start", "disk_action", "setup_refresh",
            "perm", "model"}               # change how a running reply's tool calls are approved, and its model


def do_post(handler, path):
    action = path[len("/api/desk/"):]
    try:
        n = int(handler.headers.get("Content-Length") or 0)
        body = json.loads(handler.rfile.read(n) or "{}")
    except (ValueError, TypeError):
        return handler._send(400, {"error": "bad json"})
    if not isinstance(body, dict):
        return handler._send(400, {"error": "bad json"})
    if action == "hook":
        if not handler._same_origin():
            return handler._send(403, {"error": "forbidden"})
        return handler._send(200, {"ok": agents.hook_event(body)})
    if action in SPAWNING and not handler._authorised():
        return handler._send(403, {"error": "forbidden"})
    if not handler._same_origin():
        return handler._send(403, {"error": "forbidden"})
    try:
        if action == "group":
            sessions._entry(body.get("sid", ""))
            log.set_group(body["sid"], body.get("group", ""))
            return handler._send(200, {"ok": True})
        if action == "group_def":
            a = body.get("action")
            if a == "add":
                log.add_group(body.get("name", ""))
            elif a == "rename":
                log.rename_group(body.get("name", ""), body.get("to", ""))
            elif a == "delete":
                log.delete_group(body.get("name", ""))
            elif a == "order":
                log.order_groups(body.get("order"))
            else:
                return handler._send(400, {"error": "unknown action"})
            return handler._send(200, {"groups": log.desk_data()["groups"]})
        if action == "labels":
            sessions._entry(body.get("sid", ""))
            labels = body.get("labels")
            if not isinstance(labels, list):
                return handler._send(400, {"error": "labels must be a list"})
            return handler._send(200, {"labels": log.set_labels(body["sid"], labels)})
        if action == "done":
            sessions._entry(body.get("sid", ""))
            log.set_done(body["sid"], bool(body.get("done", True)))
            return handler._send(200, {"ok": True})
        if action == "setup_refresh":
            return handler._send(200, {"started": sessions.setup_refresh()})
        if action == "perm":
            out = sessions.set_perm(body)
            return handler._send(200 if out.get("ok") else 400, out)
        if action == "model":
            out = sessions.set_model(body)
            return handler._send(200 if out.get("ok") else 400, out)
        if action == "seen":
            keys = body.get("keys")
            if not isinstance(keys, list):
                return handler._send(400, {"error": "keys must be a list"})
            return handler._send(200, {"seen": log.mark_seen(keys)})
        if action == "here":
            return handler._send(200, {"visit": digest.here()})
        if action == "reply":
            with restart._starting():
                run = sessions.reply(body)
            return handler._send(200, {"run": run.public()})
        if action == "answer":
            dec = {k: body.get(k) for k in ("decision", "message", "answers") if body.get(k) is not None}
            if dec.get("decision") not in ("once", "always", "deny", "answer"):
                return handler._send(400, {"error": "decision is once, always, deny or answer"})
            return handler._send(200, {"run": agents.answer(body.get("run", ""), body.get("req", ""), dec).public()})
        if action == "stop":
            return handler._send(200, {"run": agents.stop(body.get("run", "")).public()})
        if action == "release":
            return handler._send(200, {"run": agents.release(body.get("run", "")).public()})
        if action == "fresh":
            with restart._starting():
                job = sessions.fresh(body)
            return handler._send(200, job)
        if action == "new":
            with restart._starting():
                run = sessions.new_session(body)
            return handler._send(200, {"run": run.public()})
        if action == "pr_send":
            with restart._starting():
                out = sessions.pr_send(body)
            return handler._send(200, out)
        if action == "pr_prompt":
            return handler._send(200, sessions.pr_send(dict(body, copy=True)))
        if action == "pr_merge":
            # gh pr merge runs for up to 120 s here; a restart in the middle would
            # lose its answer while GitHub may still merge
            with restart._starting():
                restart._restart["merging"] += 1
            try:
                out = sessions.pr_merge(body)
            finally:
                with restart._gate:
                    restart._restart["merging"] -= 1
            return handler._send(200, out)
        if action in ("issues_refresh", "issue_fix", "issue_start") and not issues.enabled():
            return handler._send(404, {"error": "the Issues screen is off ([issues] enabled)"})
        if action == "issues_refresh":
            return handler._send(200, {"started": issues.refresh_in_background(with_picks=True)})
        if action == "issue_fix":
            status = (body.get("status") or "").strip()
            names = issues.statuses()
            allowed = [x for x in (names["active"], names["ready"], names["blocked"]) if x]
            if status not in allowed:
                return handler._send(400, {"error": "status is one of %s" % ", ".join(allowed)})
            with restart._starting():                     # a GitHub write: not cut off by a restart (as pr_merge)
                restart._restart["merging"] += 1
            try:
                out = issues.apply_fix(body.get("ref", ""), status)
            finally:
                with restart._gate:
                    restart._restart["merging"] -= 1
            return handler._send(200, out)
        if action == "issue_start":
            ref = (body.get("ref") or "").strip()  # one key for the claim, the run and the cleanup
            if not re.fullmatch(r"[\w.-]+/[\w.-]+#\d+", ref):
                return handler._send(400, {"error": "ref is owner/repo#n"})
            with restart._starting():                     # the whole start under the gate, as /new is:
                issues.claim_start(ref)           # one agent per issue, and no restart in the gap
                try:
                    run = sessions.issue_start(dict(body, ref=ref))
                except Exception:
                    issues.release_start(ref)
                    raise
            return handler._send(200, {"run": run.public(), "cwd": run.cwd})
        if action == "disk_measure":
            return handler._send(200, {"started": disk.refresh_in_background()})
        if action == "disk_action":
            with restart._starting():             # a cleanup runs a command: not cut off by a restart
                restart._restart["merging"] += 1
            try:
                out = disk.run_action(body.get("id", ""), plan_id=body.get("plan_id"))
            finally:
                with restart._gate:
                    restart._restart["merging"] -= 1
            return handler._send(200, out)
        if action == "restart":
            return handler._send(200, restart.restart())
        if action == "pr_refresh":
            rec = github.tracker().refresh(body.get("key", ""))
            return handler._send(200, {"kind": rec.get("kind")})
    except agents.Refused as ex:
        return handler._send(409, {"error": str(ex)})
    except catalog.AccountError as ex:
        return handler._send(409, {"error": str(ex)})
    except KeyError as ex:
        return handler._send(404, {"error": str(ex).strip("'\"")})
    except ValueError as ex:
        return handler._send(400, {"error": str(ex)})
    except RuntimeError as ex:                      # gh or GitHub said no
        return handler._send(502, {"error": str(ex)[:500]})
    return handler._send(404, {"error": "not found"})


# ---------------------------------------------------------------- the server

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _same_origin(self):
        return auth.same_origin(self)

    def _authorised(self, qs=None):
        return auth.authorised(self, qs)

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not auth.host_ok(self):
            return self._send(403, {"error": "unknown host"})
        path = self.path.split("?")[0]
        if path in ("/desk", "/desk/", "/desk.html", "/popover") or path.startswith("/api/desk/"):
            return do_get(self, path)
        if page.handles_get(path):
            return page.do_get(self, path)
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not auth.host_ok(self):
            return self._send(403, {"error": "unknown host"})
        path = self.path.split("?")[0]
        if path.startswith("/api/desk/"):
            return do_post(self, path)
        if path == "/api/event":
            return page.do_post(self)
        return self._send(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-p", "--port", type=int, default=int(os.environ.get("WL_PORT", CFG["server"]["port"])))
    ap.add_argument("-o", "--open", action="store_true", help="open a browser")
    a = ap.parse_args()
    url = "http://127.0.0.1:%d/desk" % a.port
    auth.PORT[0] = a.port
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    srv.daemon_threads = True
    print("desk     %s\ncatalog  http://127.0.0.1:%d/\nlog      %s\nCtrl-C to stop" % (url, a.port, log.LOG))
    if a.open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


restart.boot()
