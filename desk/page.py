"""The catalog and thread tracker page at / (web/index.html), its terminals and
its routes. The desk at /desk shares the server, the event log and the token.

    GET  /                 the page, with the spawn token injected
    GET  /static/<file>    xterm.js and its CSS
    GET  /ws/term          a WebSocket pty running `claude --resume` for a session
    GET  /api/state        the tracker's threads
    GET  /api/sessions     the catalog (q=, rescan=1)
    GET  /api/handoff      a thread as Markdown to paste into another account
    POST /api/event        every write: smeta, launch, enrich, and the thread ops
"""
import datetime
import json
import mimetypes
import os
from urllib.parse import parse_qs

from . import agents
from . import auth
from . import catalog
from . import store
from . import summarise
from . import term
from .config import CFG, PKG

PAGE = os.path.join(PKG, "web", "index.html")
STATIC = os.path.join(PKG, "web", "static")


def page_version():
    """mtime of index.html; the page reloads itself when this changes, so a
    tab left open never keeps running an old copy after an upgrade."""
    try:
        return int(os.stat(PAGE).st_mtime)
    except OSError:
        return 0


def state():
    items = sorted(store.load().values(), key=store.sort_key)
    sessions, people, tags = {}, set(), set()
    for it in items:
        it["resume_cmd"] = store.resume_cmd(it)
        it["account"] = store.account(it)
        people.update(it["people"])
        tags.update(it["tags"])
        for s in it["sessions"]:
            sessions[s["name"]] = max(sessions.get(s["name"], ""), s["ts"])
    return {
        "items": items,
        "sessions": [k for k, _ in sorted(sessions.items(), key=lambda kv: kv[1], reverse=True)],
        "people": sorted(people),
        "tags": sorted(tags),
        "prios": store.PRIOS,
        "statuses": store.STATUSES,
        "log": store.LOG,
        "today": datetime.date.today().isoformat(),
        "page": page_version(),
    }


def sessions(q="", force=False):
    cat, scanning = catalog.ensure(force=force)
    items = store.load()
    meta = store.session_meta()
    rows = catalog.rows(cat, meta, store.thread_sessions(items), q)
    st = catalog.status()
    stale, enriching = summarise.schedule_catalog(cat, meta, scanning)
    return {"items": rows, "q": q, "scanning": scanning, "done": st["done"],
            "total": st["total"], "error": st["error"] or summarise.RUNNER.error,
            "projects_dir": catalog.PROJECTS, "github_org": CFG["github"]["org"],
            "unsummarised": stale, "enriching": enriching, "enrich_auto": CFG["enrich"]["auto"],
            "active_hours": CFG["catalog"]["active_hours"], "page": page_version(),
            "code_root": catalog.CODE_ROOT_SHORT, "tmux": bool(term.tmux()),
            "terminal_app": CFG["launch"]["terminal"],
            "today": datetime.date.today().isoformat()}


def smeta(ev):
    sid = (ev.get("sid") or "").strip()
    if not catalog.UUID.match(sid):
        return None, "sid must be a session uuid"
    fields = ev.get("fields") or {}
    allowed = {}
    if "label" in fields:
        allowed["label"] = (fields["label"] or "").strip()
    if "tags" in fields:
        allowed["tags"] = fields["tags"] if isinstance(fields["tags"], list) else store.csv(fields["tags"])
    if "note" in fields:
        allowed["note"] = (fields["note"] or "").strip()
    if not allowed:
        return None, "nothing to set"
    store.append({"op": "smeta", "sid": sid, "fields": allowed})
    return allowed, ""


def _qs(handler):
    return parse_qs(handler.path.split("?", 1)[1]) if "?" in handler.path else {}


def _index(handler):
    try:
        with open(PAGE) as f:
            html = f.read()
    except OSError:
        return handler._send(500, {"error": "index.html missing"})
    html = html.replace("<head>", '<head>\n<meta name="wl-token" content="%s">' % auth.TOKEN, 1)
    return handler._send(200, html, "text/html")


def _static(handler, path):
    root = os.path.realpath(STATIC)
    full = os.path.realpath(os.path.join(root, path[len("/static/"):].lstrip("/")))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        return handler._send(404, {"error": "not found"})
    ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
    with open(full, "rb") as f:
        body = f.read()
    handler.send_response(200)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "max-age=86400")
    handler.end_headers()
    handler.wfile.write(body)
    return None


def _terminal(handler, qs):
    if not handler._authorised(qs):
        return handler._send(403, {"error": "forbidden"})
    sid = qs.get("sid", [""])[0]
    e = catalog.ensure()[0].get(sid)
    if not e:
        return handler._send(404, {"error": "no such session"})
    try:
        agents.free_for_terminal(sid)
        argv, cwd, env = catalog.launch_argv(e)
    except (catalog.AccountError, agents.Refused) as ex:
        return handler._send(409, {"error": str(ex)})
    try:
        sock = term.handshake(handler)
    except ValueError as ex:
        return handler._send(400, {"error": str(ex)})
    handler.close_connection = True
    term.serve_pty(sock, sid, argv, cwd, env,
                   cols=int(qs.get("cols", ["120"])[0]), rows=int(qs.get("rows", ["36"])[0]))
    return None


def handles_get(path):
    return path in ("/", "/index.html", "/ws/term", "/api/state", "/api/sessions", "/api/handoff") \
        or path.startswith("/static/")


def do_get(handler, path):
    qs = _qs(handler)
    if path in ("/", "/index.html"):
        return _index(handler)
    if path.startswith("/static/"):
        return _static(handler, path)
    if path == "/ws/term":
        return _terminal(handler, qs)
    if path == "/api/state":
        return handler._send(200, state())
    if path == "/api/sessions":
        return handler._send(200, sessions(q=(qs.get("q") or [""])[0], force=bool(qs.get("rescan"))))
    if path == "/api/handoff":
        it = store.load().get((qs.get("id") or [""])[0])
        if not it:
            return handler._send(404, {"error": "no such item"})
        return handler._send(200, {"text": store.handoff(it)})
    return handler._send(404, {"error": "not found"})


def do_post(handler):
    """POST /api/event."""
    if not handler._same_origin():
        return handler._send(403, {"error": "forbidden"})
    try:
        n = int(handler.headers.get("Content-Length") or 0)
        ev = json.loads(handler.rfile.read(n) or "{}")
    except (ValueError, TypeError):
        return handler._send(400, {"error": "bad json"})
    if not isinstance(ev, dict):
        return handler._send(400, {"error": "bad json"})

    op = ev.get("op")
    if op == "smeta":
        fields, err = smeta(ev)
        if err:
            return handler._send(400, {"error": err})
        return handler._send(200, sessions(q=ev.get("q", "")))
    if op == "launch":
        if not handler._authorised():
            return handler._send(403, {"error": "forbidden"})
        sid = (ev.get("sid") or "").strip()
        e = catalog.ensure()[0].get(sid)
        if not e:
            return handler._send(404, {"error": "no such session"})
        try:
            agents.free_for_terminal(sid)
            argv, cwd, env = catalog.launch_argv(e)
            line = term.open_in_terminal(sid, argv, cwd, env)
        except (catalog.AccountError, agents.Refused) as ex:
            return handler._send(409, {"error": str(ex)})
        except Exception as ex:
            return handler._send(500, {"error": str(ex)[:300]})
        return handler._send(200, {"ok": True, "command": line, "tmux": bool(term.tmux())})
    if op == "enrich":
        if not handler._authorised():
            return handler._send(403, {"error": "forbidden"})
        sid = (ev.get("sid") or "").strip()
        if sid and not catalog.UUID.match(sid):
            return handler._send(400, {"error": "sid must be a session uuid"})
        if not summarise.RUNNER.start([sid, "--force"] if sid else []):
            return handler._send(409, {"error": "a summarise run is already going"})
        return handler._send(200, sessions(q=ev.get("q", "")))
    if op == "add":
        title = (ev.get("title") or "").strip()
        if not title:
            return handler._send(400, {"error": "title required"})
        items = store.load()
        i = store.next_id(items)
        prio = ev.get("prio") if ev.get("prio") in store.PRIOS else "P2"
        store.append({"op": "add", "id": i, "title": title, "prio": prio})
        fields = {}
        for k in ("people", "tags"):
            if ev.get(k):
                fields[k] = ev[k] if isinstance(ev[k], list) else store.csv(ev[k])
        for k in ("repo", "due", "resume"):
            if ev.get(k):
                fields[k] = ev[k]
        if fields:
            store.append({"op": "set", "id": i, "fields": fields})
        if ev.get("session"):
            store.append({"op": "sess", "id": i, "session": ev["session"]})
        if ev.get("note"):
            store.append({"op": "note", "id": i, "text": ev["note"], "session": ev.get("session", "")})
        return handler._send(200, state())
    if op == "reorder":
        order = ev.get("order") or []
        if not isinstance(order, list) or not order:
            return handler._send(400, {"error": "order required"})
        items = store.load()
        moved = ev.get("id")
        if moved in items and ev.get("prio") in store.PRIOS and items[moved]["prio"] != ev["prio"]:
            store.append({"op": "set", "id": moved, "fields": {"prio": ev["prio"]}})
        for n, oid in enumerate(order):          # only write ranks that moved
            it = items.get(oid)
            if it is not None and it.get("rank") != n * 10:
                store.append({"op": "set", "id": oid, "fields": {"rank": n * 10}})
        return handler._send(200, state())

    i = ev.get("id")
    if not i or i not in store.load():
        return handler._send(404, {"error": "no such item"})
    if op == "set":
        fields = ev.get("fields") or {}
        if "prio" in fields and fields["prio"] not in store.PRIOS:
            return handler._send(400, {"error": "bad prio"})
        if "status" in fields and fields["status"] not in store.STATUSES:
            return handler._send(400, {"error": "bad status"})
        if "due" in fields and fields["due"]:
            try:
                datetime.date.fromisoformat(fields["due"])
            except ValueError:
                return handler._send(400, {"error": "due must be YYYY-MM-DD"})
        allowed = {k: v for k, v in fields.items()
                   if k in ("prio", "status", "people", "tags", "repo", "title", "due", "resume", "rank")}
        if not allowed:
            return handler._send(400, {"error": "nothing to set"})
        store.append({"op": "set", "id": i, "fields": allowed})
    elif op == "note":
        if not (ev.get("text") or "").strip():
            return handler._send(400, {"error": "empty note"})
        store.append({"op": "note", "id": i, "text": ev["text"].strip(), "session": ev.get("session", "")})
    elif op == "sess":
        if not (ev.get("session") or "").strip():
            return handler._send(400, {"error": "empty session"})
        store.append({"op": "sess", "id": i, "session": ev["session"].strip()})
    elif op in ("note_edit", "sess_edit"):
        line = (ev.get("line") or "").strip()
        val = (ev.get("text") if op == "note_edit" else ev.get("session")) or ""
        if not line or not val.strip():
            return handler._send(400, {"error": "line and text required"})
        key = "text" if op == "note_edit" else "session"
        store.append({"op": op, "id": i, "line": line, key: val.strip()})
    elif op in ("note_del", "sess_del"):
        if not (ev.get("line") or "").strip():
            return handler._send(400, {"error": "line required"})
        store.append({"op": op, "id": i, "line": ev["line"].strip()})
    elif op == "del":
        store.append({"op": "del", "id": i})
    else:
        return handler._send(400, {"error": "unknown op"})
    return handler._send(200, state())
