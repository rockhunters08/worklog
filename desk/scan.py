"""Per-session numbers the desk needs that the catalog does not keep:
token totals, current context size, compactions, the last tool calls, a tool
call still waiting for its result (a permission prompt or a question), who
spoke last, and when each PR link appeared.

Same technique as catalog.py: transcripts are append-only, so after the first
pass only the bytes added since are read. The cache is desk-cache.json next to
the code (git-ignored; delete it to rebuild).

Record shapes used (Claude Code 2.1.228-2.1.332):
  assistant  message.id, message.model, message.usage{input_tokens,
             cache_creation_input_tokens, cache_read_input_tokens, output_tokens},
             message.stop_reason, message.content[tool_use{id,name,input} | text]
             One record per content block, all with the same message.id and usage,
             so usage is counted once per message.id.
  user       message.content[tool_result{tool_use_id}] answers a tool_use;
             string or text content is a prompt; isMeta/isCompactSummary are not.
  system     subtype compact_boundary, compactMetadata{trigger, preTokens, postTokens}
  pr-link    prUrl, prNumber, prRepository, timestamp
  watchers   background Bash / Monitor / Agent / ScheduleWakeup / CronCreate
             tool calls and the <task-notification> that ends one: a user
             record when the session was idle, else a queue-operation record
             plus an attachment{type: queued_command, prompt}: see watchers.py.
"""
import glob
import json
import os
import re
import threading
import time

from . import config
from . import watchers
from .catalog import PROJECTS, UUID

# beside the catalog's sessions-cache.json, wherever [paths] cache puts it
CACHE = os.path.join(os.path.dirname(config.CFG["paths"]["cache"]), "desk-cache.json")
TAIL = 8
VERSION = 8          # bump when the entry shape changes; old entries are re-read

_lock = threading.Lock()
_state = {"cat": None, "scanning": False, "checked": 0.0, "ok_at": 0.0, "error": "", "done": 0, "total": 0}


def _empty(sid, path):
    return {"v": VERSION, "sid": sid, "path": path, "offset": 0, "size": 0, "mtime": 0,
            "tokens": {"input": 0, "output": 0, "cache_read": 0, "cache_create": 0},
            "ctx": 0, "ctx_peak": 0, "model": "", "effort": "", "compactions": 0, "last_compact": None,
            "tail": [], "pending": None, "open_calls": {}, "last_role": "", "last_stop": "", "last_text": "",
            "last_user_ts": "", "last_assistant_ts": "", "last_ts": "", "first_ts": "",
            "prs": [], "cwd": "", "branch": "", "entrypoint": "", "n_prompts": 0,
            "recent_prompts": [], "last_error": None, "watchers": {}, "_mid": ""}


_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def _prompt_text(content):
    if isinstance(content, str):
        t = content
    elif isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return ""
        t = "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    else:
        return ""
    t = _REMINDER.sub("", t).strip()
    if not t or t.startswith("<") or t.startswith("Caveat: The messages below") \
            or t.startswith("[Request interrupted"):
        return ""
    return t


def _raw_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _result_text(block):
    c = block.get("content")
    if isinstance(c, list):
        return "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
    return c if isinstance(c, str) else ""


def tool_text(name, inp):
    """One line saying what a tool call did, for the activity list."""
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "file_path", "notebook_path", "pattern", "url", "query",
              "description", "prompt", "skill", "path"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            v = v.strip().splitlines()[0]
            if k == "file_path" and v.startswith(os.path.expanduser("~")):
                v = "~" + v[len(os.path.expanduser("~")):]
            return v[:240]
    if name == "AskUserQuestion":
        qs = inp.get("questions") or []
        return (qs[0].get("question", "") if qs and isinstance(qs[0], dict) else "")[:240]
    for v in inp.values():
        if isinstance(v, str) and v.strip():
            return v.strip().splitlines()[0][:240]
    return ""


def _pending_from(block, ts):
    name, inp = block.get("name", ""), block.get("input") or {}
    p = {"id": block.get("id", ""), "tool": name, "text": tool_text(name, inp), "ts": ts}
    if name == "AskUserQuestion":
        qs = []
        for q in (inp.get("questions") or [])[:4]:
            if isinstance(q, dict):
                qs.append({"question": q.get("question", ""), "header": q.get("header", ""),
                           "multiSelect": bool(q.get("multiSelect")),
                           "options": [{"label": o.get("label", ""), "description": o.get("description", "")}
                                       for o in (q.get("options") or []) if isinstance(o, dict)][:6]})
        p["questions"] = qs
    elif name == "Bash":
        p["command"] = (inp.get("command") or "")[:2000]
        p["why"] = (inp.get("description") or "")[:300]
    elif name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        p["command"] = inp.get("file_path") or inp.get("notebook_path") or ""
    return p


def _shown_pending(calls):
    """Of the tool calls still waiting for a result (parallel calls can be
    several), the one the session is waiting on: a question first, else the
    latest."""
    if not calls:
        return None
    asks = [p for p in calls.values() if p.get("tool") == "AskUserQuestion"]
    return (asks or list(calls.values()))[-1]


def _assistant(e, r):
    msg = r.get("message") or {}
    ts = r.get("timestamp", "")
    mid = msg.get("id") or r.get("uuid", "")
    u = msg.get("usage") or {}
    if mid and mid != e["_mid"] and u:
        e["_mid"] = mid
        t = e["tokens"]
        t["input"] += int(u.get("input_tokens") or 0)
        t["output"] += int(u.get("output_tokens") or 0)
        t["cache_read"] += int(u.get("cache_read_input_tokens") or 0)
        t["cache_create"] += int(u.get("cache_creation_input_tokens") or 0)
        ctx = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) \
            + int(u.get("cache_creation_input_tokens") or 0)
        if ctx:
            e["ctx"] = ctx
            e["ctx_peak"] = max(e["ctx_peak"], ctx)
    if msg.get("model") and not msg["model"].startswith("<"):
        e["model"] = msg["model"]
        e["effort"] = str(r.get("effort") or "")       # 2.1.3xx writes it beside the message; "" when this record has none
    if msg.get("stop_reason"):
        e["last_stop"] = msg["stop_reason"]
    for c in msg.get("content") or []:
        if not isinstance(c, dict):
            continue
        if c.get("type") == "thinking" and (c.get("thinking") or "").strip():
            # thinking itself is written redacted (""); with thinkingDisplay "updates" the model adds short
            # thinking blocks that summarise a long think, and those are worth a line in the activity
            e["tail"].append({"tool": "Thinking", "text": " ".join((c.get("thinking") or "").split())[:240], "ts": ts})
            e["tail"] = e["tail"][-TAIL:]
            continue
        if c.get("type") == "tool_use":
            item = {"tool": c.get("name", ""), "text": tool_text(c.get("name", ""), c.get("input")), "ts": ts}
            desc = (c.get("input") or {}).get("description") if isinstance(c.get("input"), dict) else ""
            if c.get("name") == "Bash" and isinstance(desc, str) and desc.strip():
                item["desc"] = desc.strip()[:160]
            e["tail"].append(item)
            e["tail"] = e["tail"][-TAIL:]
            e["open_calls"][c.get("id", "")] = _pending_from(c, ts)
            e["pending"] = _shown_pending(e["open_calls"])
            armed = watchers.armed(c, ts)
            if armed:                                   # staged until its result says it is real
                e["watchers"][armed[0]] = armed[1]
        elif c.get("type") == "text" and c.get("text", "").strip():
            e["last_text"] = c["text"].strip()[-2500:]
    e["last_role"] = "assistant"
    e["last_assistant_ts"] = ts or e["last_assistant_ts"]
    # A turn that ended on an API error (rate limit, expired login, dropped
    # connection) is written as an assistant record with isApiErrorMessage
    # (measured on 2.1.299-2.1.322). It stays the session's error until a real
    # reply follows.
    if r.get("isApiErrorMessage"):
        e["last_error"] = {"ts": ts, "code": str(r.get("error") or r.get("apiErrorCode") or ""),
                           "status": r.get("apiErrorStatus"), "text": (e["last_text"] or "")[:300]}
    elif msg.get("content"):
        e["last_error"] = None


def _user(e, r):
    msg = r.get("message") or {}
    content = msg.get("content")
    ts = r.get("timestamp", "")
    if isinstance(content, list):
        for c in content:
            if isinstance(c, dict) and c.get("type") == "tool_result":
                e["open_calls"].pop(c.get("tool_use_id", ""), None)
                if c.get("tool_use_id", "") in e["watchers"]:
                    watchers.on_result(e["watchers"], c["tool_use_id"], r.get("toolUseResult"), _result_text(c),
                                       bool(c.get("is_error")))
        e["pending"] = _shown_pending(e["open_calls"])
    # A background task's end is a user record holding <task-notification>
    # (string content or a text block; the same text is also written as an
    # api-request-blob, which parse() does not read).
    if e["watchers"]:
        watchers.on_notice(e["watchers"], _raw_text(content))
    if r.get("cwd"):
        e["cwd"] = r["cwd"]
    if r.get("gitBranch"):
        e["branch"] = r["gitBranch"]
    if r.get("entrypoint"):
        e["entrypoint"] = r["entrypoint"]
    if r.get("isMeta") or r.get("isCompactSummary") or r.get("isVisibleInTranscriptOnly"):
        return
    t = _prompt_text(content)
    if not t:
        return
    e["n_prompts"] += 1
    e["recent_prompts"] = (e["recent_prompts"] + [t[:400]])[-12:]
    e["last_role"] = "user"
    e["last_user_ts"] = ts or e["last_user_ts"]
    e["open_calls"], e["pending"] = {}, None      # a new prompt means nothing is still being asked
    watchers.on_prompt(e["watchers"])             # and it is the wakeup, when one was scheduled


def parse(e, fh):
    """Read records from the entry's offset to EOF."""
    fh.seek(e["offset"])
    for line in fh:
        if not line.endswith(b"\n"):
            break
        e["offset"] += len(line)
        if b'"isSidechain":true' in line:
            continue
        if b'"type":"assistant"' in line:
            kind = "assistant"
        elif b'"type":"user"' in line:
            kind = "user"
        elif b'compact_boundary' in line:
            kind = "compact"
        elif b'"pr-link"' in line:
            kind = "pr"
        elif b"task-notification" in line and (b'"queue-operation"' in line or b'"queued_command"' in line):
            kind = "notice"
        else:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        ts = r.get("timestamp", "")
        if ts:
            e["first_ts"] = e["first_ts"] or ts
            e["last_ts"] = max(e["last_ts"], ts)
        if kind == "assistant" and r.get("type") == "assistant":
            _assistant(e, r)
        elif kind == "user" and r.get("type") == "user":
            _user(e, r)
        elif kind == "compact" and r.get("subtype") == "compact_boundary":
            e["compactions"] += 1
            cm = r.get("compactMetadata") or {}
            e["last_compact"] = {"ts": ts, "trigger": cm.get("trigger", ""),
                                 "pre": cm.get("preTokens"), "post": cm.get("postTokens")}
        elif kind == "pr" and r.get("type") == "pr-link" and r.get("prUrl"):
            if r["prUrl"] not in [p["url"] for p in e["prs"]]:
                e["prs"].append({"url": r["prUrl"], "ts": ts})
        elif kind == "notice" and e["watchers"]:
            # A notice that lands while the session is mid-turn is not a user
            # record: it is a queue-operation (enqueue, then remove with reason
            # absorbed_mid_turn) and an attachment of type queued_command whose
            # prompt holds the same <task-notification> (measured 2.1.278-2.1.332).
            text = ""
            if r.get("type") == "queue-operation":
                text = r.get("content") or ""
            elif r.get("type") == "attachment" and (r.get("attachment") or {}).get("type") == "queued_command":
                text = (r.get("attachment") or {}).get("prompt") or ""
            watchers.on_notice(e["watchers"], text if isinstance(text, str) else "")


def _load_cache():
    try:
        with open(CACHE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(cat):
    tmp = CACHE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cat, f)
    os.replace(tmp, CACHE)


def scan(projects=None, progress=None):
    projects = projects or PROJECTS
    cat = _load_cache()
    paths = sorted(glob.glob(os.path.join(projects, "*", "*.jsonl")))
    seen, changed = set(), False
    for n, path in enumerate(paths):
        sid = os.path.basename(path)[:-6]
        if not UUID.match(sid):
            continue
        seen.add(sid)
        try:
            st = os.stat(path)
        except OSError:
            continue
        e = cat.get(sid)
        if e is None or e.get("v") != VERSION or e.get("path") != path or st.st_size < e.get("offset", 0):
            e = _empty(sid, path)
        if st.st_size > e["offset"] or st.st_mtime != e["mtime"]:
            try:
                with open(path, "rb") as fh:
                    parse(e, fh)
            except OSError:
                continue
            e["size"], e["mtime"] = st.st_size, st.st_mtime
            cat[sid] = e
            changed = True
        if progress:
            progress(n + 1, len(paths))
    for sid in list(cat):
        if sid not in seen:
            del cat[sid]
            changed = True
    if changed or not os.path.exists(CACHE):
        _save_cache(cat)
    return cat


def _scan_bg():
    def prog(done, total):
        _state["done"], _state["total"] = done, total
    try:
        cat = scan(progress=prog)
        with _lock:
            _state["cat"], _state["error"] = cat, ""
            _state["ok_at"] = time.time()          # checked moves on failures too
    except Exception as ex:                        # keep the server alive whatever happens
        _state["error"] = "%s: %s" % (type(ex).__name__, ex)
    finally:
        _state["scanning"] = False
        _state["checked"] = time.time()


def ensure(max_age=5, force=False):
    """(desk catalog, scanning). Same contract as catalog.ensure: the first pass
    over an empty cache runs in the background, later passes inline."""
    with _lock:
        if _state["cat"] is None:
            _state["cat"] = _load_cache()
        stale = force or time.time() - _state["checked"] > max_age
        if stale and not _state["scanning"]:
            if not _state["cat"]:
                _state["scanning"] = True
                threading.Thread(target=_scan_bg, daemon=True, name="scan").start()
            else:
                try:
                    _state["cat"] = scan()
                    _state["error"] = ""
                    _state["ok_at"] = time.time()      # the usual path once a cache exists
                except Exception as ex:
                    _state["error"] = "%s: %s" % (type(ex).__name__, ex)
                _state["checked"] = time.time()
        return _state["cat"], _state["scanning"]


def status():
    return {k: _state[k] for k in ("scanning", "done", "total", "error", "checked", "ok_at")}
