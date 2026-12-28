"""The event log: worklog.jsonl, append-only, shared by the desk, the catalog
page, the thread tracker and the `wl` CLI (all only append).

Session metadata (`smeta`: label, tags, note, and what the summariser wrote)
is what the catalog reads. The desk's own ops never carry `id`, so the thread
tracker (store.py) skips them:

    {"op": "group", "sid": <uuid>, "group": "Incidents"}       put a session in a group ("" = none)
    {"op": "group_def", "action": "add", "name": "Incidents"}   create a group
    {"op": "group_def", "action": "rename", "name": "A", "to": "B"}
    {"op": "group_def", "action": "delete", "name": "A"}        its sessions become ungrouped
    {"op": "group_def", "action": "order", "order": [...]}      sidebar order
    {"op": "sstate", "sid": <uuid>, "done": true}               the user marked it done (or not)
    {"op": "sperm", "sid": <uuid>, "mode": "auto"}              how the desk approves its tool calls ("" = the default)
    {"op": "smodel", "sid": <uuid>, "model": "opus", "effort": "high"}   the model and effort its replies run with ("" = the default)
    {"op": "slink", "sid": <old>, "next": <new>, "handoff": <path>}   "start fresh" chain
    {"op": "sdigest", "sid": <uuid>, "fields": {...}}           summariser: what it waits on, topic
    {"op": "dseen", "keys": [...]}                              Digest items marked as seen

Labels are the user's `tags` on `smeta`.
"""
import datetime
import json
import os
import threading

from .config import CFG

LOG = CFG["paths"]["log"]
# label/tags/note are the user's own; the rest come from the summariser and are overwritten on re-run
SMETA_FIELDS = ("label", "tags", "note", "auto_label", "summary", "outcome", "auto_tags", "people", "enriched")


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def append(ev):
    """Append one event. O_APPEND on a single small write is atomic enough for
    the handful of concurrent writers (browser tab + Claude sessions) we have."""
    ev["ts"] = now()
    with open(LOG, "a") as f:
        f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return ev


def session_meta():
    """Labels, tags and notes the user has attached to catalog sessions, keyed by
    session uuid. Written as `smeta` events; they carry `sid` rather than `id`
    so load() ignores them."""
    meta = {}
    if not os.path.exists(LOG):
        return meta
    with open(LOG) as f:
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("op") != "smeta" or not ev.get("sid"):
                continue
            m = meta.setdefault(ev["sid"], {"label": "", "tags": [], "note": "", "ts": ""})
            for k, v in (ev.get("fields") or {}).items():
                if k in SMETA_FIELDS:
                    m[k] = v
            m["ts"] = ev.get("ts", "")
    return meta



# ---------------------------------------------------------------- the desk's ops

GROUP_MAX = 40
_lock = threading.Lock()
_desk_cache = {"key": None, "data": None}


def _empty():
    return {"groups": [], "assign": {}, "done": {}, "next": {}, "prev": {}, "handoff": {},
            "digest": {}, "seen": {}, "perm": {}, "model": {}}


def _apply(d, ev):
    op = ev.get("op")
    if op == "group_def":
        a, name = ev.get("action"), (ev.get("name") or "").strip()
        if a == "add" and name and name not in d["groups"]:
            d["groups"].append(name)
        elif a == "rename" and name in d["groups"]:
            to = (ev.get("to") or "").strip()
            if to and to not in d["groups"]:
                d["groups"][d["groups"].index(name)] = to
                for sid, g in d["assign"].items():
                    if g == name:
                        d["assign"][sid] = to
        elif a == "delete" and name in d["groups"]:
            d["groups"].remove(name)
            for sid in [s for s, g in d["assign"].items() if g == name]:
                del d["assign"][sid]
        elif a == "order" and isinstance(ev.get("order"), list):
            known = [g for g in ev["order"] if g in d["groups"]]
            d["groups"] = known + [g for g in d["groups"] if g not in known]
    elif op == "group" and ev.get("sid"):
        g = (ev.get("group") or "").strip()
        if g:
            if g not in d["groups"]:
                d["groups"].append(g)
            d["assign"][ev["sid"]] = g
        else:
            d["assign"].pop(ev["sid"], None)
    elif op == "sstate" and ev.get("sid"):
        if ev.get("done"):
            d["done"][ev["sid"]] = ev.get("ts", "")
        else:
            d["done"].pop(ev["sid"], None)
    elif op == "sperm" and ev.get("sid"):
        if ev.get("mode"):
            d["perm"][ev["sid"]] = str(ev["mode"])
        else:
            d["perm"].pop(ev["sid"], None)
    elif op == "smodel" and ev.get("sid"):
        model, effort = str(ev.get("model") or ""), str(ev.get("effort") or "")
        if model or effort:
            d["model"][ev["sid"]] = {"model": model, "effort": effort}
        else:
            d["model"].pop(ev["sid"], None)
    elif op == "slink" and ev.get("sid") and ev.get("next"):
        d["next"][ev["sid"]] = ev["next"]
        d["prev"][ev["next"]] = ev["sid"]
        if ev.get("handoff"):
            d["handoff"][ev["sid"]] = ev["handoff"]
    elif op == "sdigest" and ev.get("sid"):
        cur = d["digest"].setdefault(ev["sid"], {})
        cur.update(ev.get("fields") or {})
        cur["ts"] = ev.get("ts", "")
    elif op == "dseen" and isinstance(ev.get("keys"), list):
        for k in ev["keys"]:
            if isinstance(k, str):
                d["seen"][k] = ev.get("ts", "")


def desk_data():
    """Reduce the log into desk data. Cached on the log's size and mtime, so the
    poll loop does not re-read a large file every few seconds."""
    try:
        st = os.stat(LOG)
        key = (st.st_size, st.st_mtime)
    except OSError:
        return _empty()
    with _lock:
        if _desk_cache["key"] == key:
            return _desk_cache["data"]
        d = _empty()
        with open(LOG) as f:
            for line in f:
                if '"op": "group' not in line and '"op": "s' not in line and '"op": "dseen' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                _apply(d, ev)
        _desk_cache["key"], _desk_cache["data"] = key, d
        return d


def _valid_name(name):
    name = (name or "").strip()
    if not name or len(name) > GROUP_MAX or "\n" in name:
        raise ValueError("a group name is 1-%d characters on one line" % GROUP_MAX)
    return name


def add_group(name):
    name = _valid_name(name)
    if name in desk_data()["groups"]:
        return name
    append({"op": "group_def", "action": "add", "name": name})
    return name


def rename_group(name, to):
    to = _valid_name(to)
    groups = desk_data()["groups"]
    if name not in groups:
        raise KeyError("no group %r" % name)
    if to in groups:
        raise ValueError("a group called %r already exists" % to)
    append({"op": "group_def", "action": "rename", "name": name, "to": to})


def delete_group(name):
    if name not in desk_data()["groups"]:
        raise KeyError("no group %r" % name)
    append({"op": "group_def", "action": "delete", "name": name})


def order_groups(order):
    if not isinstance(order, list) or not all(isinstance(x, str) for x in order):
        raise ValueError("order must be a list of group names")
    append({"op": "group_def", "action": "order", "order": order})


def set_group(sid, group):
    group = (group or "").strip()
    if group:
        _valid_name(group)
    append({"op": "group", "sid": sid, "group": group})


def set_done(sid, done=True):
    append({"op": "sstate", "sid": sid, "done": bool(done)})


def set_perm(sid, mode):
    """How the desk approves this session's tool calls; "" goes back to the
    [desk] permission_mode default."""
    append({"op": "sperm", "sid": sid, "mode": (mode or "").strip()})


def set_model(sid, model, effort):
    """The model and effort this session's replies run with; both "" goes
    back to the [desk] model / effort default."""
    append({"op": "smodel", "sid": sid, "model": (model or "").strip(), "effort": (effort or "").strip()})


def link(old, new, handoff=""):
    append({"op": "slink", "sid": old, "next": new, "handoff": handoff})


def set_digest(sid, fields):
    append({"op": "sdigest", "sid": sid, "fields": fields})


SEEN_MAX = 500


def mark_seen(keys):
    """Digest items the user has seen. Keys name a state (a PR's latest event,
    a session's latest turn), so the same thing changing again shows again."""
    clean = []
    for k in keys or []:
        if isinstance(k, str) and 0 < len(k) <= 300 and k not in clean:
            clean.append(k)
    if len(clean) > SEEN_MAX:
        raise ValueError("at most %d keys at once" % SEEN_MAX)
    if clean:
        append({"op": "dseen", "keys": clean})
    return clean


def set_labels(sid, labels):
    """The catalog's smeta write: labels are the user's `tags`."""
    clean = []
    for t in labels:
        t = (t or "").strip()
        if t and t not in clean and len(t) <= GROUP_MAX:
            clean.append(t)
    append({"op": "smeta", "sid": sid, "fields": {"tags": clean}})
    return clean
