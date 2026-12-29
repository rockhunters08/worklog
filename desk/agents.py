"""Live state of Claude Code sessions, and the backend that replies to them.

Live state
----------
Two sources, merged by sessionId:

* `claude agents --json` (documented as "for scripting"): pid, cwd, kind,
  startedAt, sessionId, name, status (busy | idle | waiting) and, when waiting,
  waitingFor ("permission prompt", "input needed", "dialog open", ...). It costs
  0.4-2 s per call, so a background thread runs it every [desk] poll_seconds.
* The registry it reads, ~/.claude/sessions/<pid>.json: the same fields plus
  entrypoint ("cli", "claude-vscode", "sdk-py", ...) and version. Private, but a
  directory read takes milliseconds, so every request sees fresh state.

Hook events (Notification permission_prompt / idle_prompt, Stop) can be posted
to /api/desk/hook and override a stale idle/busy.

Replying (see the Runner class below) needs the optional claude-agent-sdk.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time

from . import config

REGISTRY = os.path.expanduser("~/.claude/sessions")

_lock = threading.Lock()
_cli = {"items": [], "at": 0.0, "error": "", "took": 0.0, "thread": None}
_where_cache = {}
_hooks = {}          # sid -> {"event", "type", "message", "at"}


# ---------------------------------------------------------------- sources

def cli_path():
    return config.get("desk").get("cli") or shutil.which("claude") or ""


def _clean_env():
    """Run nested claude commands as if from a plain shell: without the
    variables that mark this process as a Claude session or an IDE child."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("CLAUDE_CODE_", "CURSOR_", "VSCODE_")) and k != "CLAUDECODE"}


def read_cli():
    """One `claude agents --json` call. Returns (items, error)."""
    cli = cli_path()
    if not cli:
        return [], "claude not found on PATH"
    try:
        r = subprocess.run([cli, "agents", "--json"], capture_output=True, text=True,
                           timeout=30, env=_clean_env())
    except (OSError, subprocess.TimeoutExpired) as ex:
        return [], "claude agents --json: %s" % ex
    if r.returncode != 0:
        return [], "claude agents --json exited %d: %s" % (r.returncode, (r.stderr or r.stdout).strip()[:200])
    try:
        items = json.loads(r.stdout or "[]")
    except ValueError:
        return [], "claude agents --json: %s" % (r.stderr or r.stdout).strip()[:200]
    return [i for i in items if isinstance(i, dict) and i.get("sessionId")], ""


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _demo():
    return bool(config.get("desk").get("demo"))


def read_registry(path=None):
    """sessionId -> registry entry, for processes still running. In demo mode
    ([desk] demo = true) the registry is a directory of made-up entries whose
    pids are not checked."""
    demo = _demo()
    path = path or (config.path(config.get("desk").get("registry")) if config.get("desk").get("registry")
                    else REGISTRY)
    out = {}
    for p in glob.glob(os.path.join(path, "*.json")):
        try:
            with open(p) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        sid = d.get("sessionId")
        if not sid or not (demo or _alive(d.get("pid"))):
            continue
        prev = out.get(sid)
        writers = (prev or {}).get("writers", []) + [(d.get("pid"), d.get("entrypoint", ""))]
        if prev is None or d.get("updatedAt", 0) > prev.get("updatedAt", 0):
            out[sid] = d
        out[sid]["writers"] = writers           # every live process on the session, not just the newest
    return out


def _poll_loop():
    while True:
        t0 = time.time()
        items, err = read_cli()
        with _lock:
            if not err:
                _cli["items"] = items
                _cli["ok_at"] = time.time()         # "at" moves on failures too
            _cli["error"], _cli["at"], _cli["took"] = err, time.time(), time.time() - t0
        time.sleep(max(1, float(config.get("desk").get("poll_seconds", 5))))


def start_polling():
    if _demo():                       # made-up registry only; never show real sessions
        return
    with _lock:
        if _cli["thread"] is None:
            t = threading.Thread(target=_poll_loop, daemon=True, name="agents-poll")
            _cli["thread"] = t
            t.start()


# ---------------------------------------------------------------- where it is open

_APPS = (("Cursor.app", "Cursor"), ("Visual Studio Code.app", "VS Code"), ("Code.app", "VS Code"),
         ("iTerm", "iTerm"), ("Terminal.app", "Terminal"), ("Ghostty", "Ghostty"),
         ("WezTerm", "WezTerm"), ("Warp", "Warp"), ("kitty", "kitty"), ("Alacritty", "Alacritty"),
         ("JetBrains", "JetBrains"), ("Zed", "Zed"))


_ps = {"at": 0.0, "table": {}}


def _ps_table(max_age=10.0):
    """pid -> (ppid, command) for every process, read once and shared: one
    `ps -A` per open session made a cold first request take seconds."""
    if time.time() - _ps["at"] < max_age:
        return _ps["table"]
    table = {}
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,command="], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), parts[2] if len(parts) > 2 else "")
    _ps["at"], _ps["table"] = time.time(), table
    return table


def _ancestry(pid, depth=12):
    """(pid, command) up the process tree."""
    chain = []
    table = _ps_table()
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return chain
    while p in table and len(chain) < depth:
        ppid, cmd = table[p]
        chain.append((p, cmd))
        if ppid <= 1:
            break
        p = ppid
    return chain


def where_open(pid, entrypoint=""):
    """A short human answer to "where is this session open": "Cursor",
    "VS Code", "tmux wl-1a2b3c4d", "Terminal", ... Cached per pid."""
    key = (pid, entrypoint)
    if _demo():
        return {"claude-vscode": "Cursor", "cli": "Terminal"}.get(entrypoint, entrypoint or "a terminal")
    if key in _where_cache:
        return _where_cache[key]
    label = ""
    chain = _ancestry(pid)
    if any(p == os.getpid() for p, _ in chain[1:]):
        _where_cache[key] = "Worklog"            # a reply running from this server
        return "Worklog"
    for _, cmd in chain[1:]:
        if "tmux" in cmd.split(" ")[0]:
            label = "tmux"
            break
        for needle, name in _APPS:
            if needle in cmd:
                label = name
                break
        if label:
            break
    if not label:
        label = {"claude-vscode": "an IDE", "cli": "a terminal", "sdk-py": "Worklog",
                 "sdk-ts": "an SDK app"}.get(entrypoint, entrypoint or "another process")
    _where_cache[key] = label
    return label


# ---------------------------------------------------------------- merged state

def hook_event(payload):
    """Remember the latest hook event for a session (POST /api/desk/hook)."""
    sid = payload.get("session_id") or ""
    if not sid:
        return False
    ev = payload.get("hook_event_name") or ""
    with _lock:
        _hooks[sid] = {"event": ev, "type": payload.get("notification_type") or "",
                       "message": (payload.get("message") or "")[:300], "at": time.time()}
    return True


def state_of(reg, cli_item, hook):
    """(status, waitingFor) for one open session.

    The CLI and the registry agree when both are present (the CLI reads the
    registry); the registry copy is newer between polls. A hook event newer
    than the last registry update wins, because IDE sessions are drawn by the
    IDE and may never report "waiting" themselves."""
    status = (reg or {}).get("status") or (cli_item or {}).get("status") or "idle"
    waiting = (reg or {}).get("waitingFor") or (cli_item or {}).get("waitingFor") or ""
    if hook:
        updated = ((reg or {}).get("statusUpdatedAt") or 0) / 1000.0
        if hook["at"] > updated:
            if hook["event"] == "Notification" and hook["type"] == "permission_prompt":
                return "waiting", "permission prompt"
            if hook["event"] == "Notification" and hook["type"] == "elicitation_dialog":
                return "waiting", "input needed"
            if hook["event"] in ("Stop", "SessionEnd") and status == "busy":
                return "idle", ""
            if hook["event"] == "UserPromptSubmit":
                return "busy", ""
    return status, waiting if status == "waiting" else ""


def snapshot():
    """sessionId -> live info for every session open right now."""
    reg = read_registry()
    with _lock:
        cli_items = {i["sessionId"]: i for i in _cli["items"]}
        hooks = dict(_hooks)
    out = {}
    for sid in set(reg) | set(cli_items):
        r, c = reg.get(sid), cli_items.get(sid)
        if r is None and c is not None and not _alive(c.get("pid")):
            continue
        base = r or c
        status, waiting = state_of(r, c, hooks.get(sid))
        out[sid] = {
            "sid": sid, "pid": base.get("pid"), "cwd": base.get("cwd", ""),
            "name": base.get("name", ""), "kind": base.get("kind", ""),
            "entrypoint": (r or {}).get("entrypoint", ""), "version": (r or {}).get("version", ""),
            "status": status, "waitingFor": waiting,
            "startedAt": base.get("startedAt", 0),
            "statusSince": ((r or {}).get("statusUpdatedAt") or 0) / 1000.0,
            "where": where_open(base.get("pid"), (r or {}).get("entrypoint", "")),
            "writers": (r or {}).get("writers") or [(base.get("pid"), (r or {}).get("entrypoint", ""))],
            "hook": hooks.get(sid),
        }
    return out


def source_status():
    with _lock:
        return {"cli": cli_path(), "cli_at": _cli["at"], "cli_ok_at": _cli.get("ok_at", 0.0), "cli_error": _cli["error"],
                "cli_took": round(_cli["took"], 2), "polling": _cli["thread"] is not None}


# ================================================================ replying (Agent SDK)
#
# A reply resumes the session with ClaudeSDKClient(ClaudeAgentOptions(resume=sid)).
# Permission requests and AskUserQuestion arrive in can_use_tool and wait, as
# futures, until the page answers them. The client stays connected between
# turns so follow-ups are instant, and is released after [desk]
# release_after_minutes of quiet so the session can be resumed elsewhere.
#
# Two processes writing one transcript is not prevented by Claude Code (resume
# while open appends to the same file; measured on 2.1.228), so start() refuses
# a session that is open anywhere else and offers fork_session instead.

import asyncio
import itertools
import secrets

_runs_lock = threading.Lock()
_runs = {}                 # run id -> Run
_by_sid = {}               # session id -> run id of the live run for it
_loop = {"loop": None, "thread": None}
_seq = itertools.count(1)
# Run and request ids carry this process's instance, so a page that cached "r3"
# before a restart (sessions.restart) cannot reach a different run that reused the
# number.
_INSTANCE = secrets.token_hex(3)


def sdk_available():
    try:
        import importlib.util
        return importlib.util.find_spec("claude_agent_sdk") is not None
    except (ImportError, ValueError):
        return False


def sdk_version():
    try:
        import claude_agent_sdk
        from claude_agent_sdk import _cli_version
        return "%s (Claude Code %s)" % (claude_agent_sdk.__version__, _cli_version.__cli_version__)
    except Exception:
        return ""


def _ensure_loop():
    with _runs_lock:
        if _loop["loop"] is None:
            loop = asyncio.new_event_loop()
            t = threading.Thread(target=loop.run_forever, daemon=True, name="sdk-loop")
            t.start()
            _loop["loop"], _loop["thread"] = loop, t
        return _loop["loop"]


class Refused(Exception):
    """The session cannot be resumed here right now (open elsewhere, no SDK)."""


class Run:
    def __init__(self, sid, cwd, fork=False, new=False, purpose="reply"):
        self.id = "r%s-%d" % (_INSTANCE, next(_seq))
        self.sid = sid                      # the session being continued ("" for a new one until init)
        self.origin = sid
        self.cwd = cwd
        self.fork, self.new, self.purpose = fork, new, purpose
        self.status = "starting"            # starting | working | waiting | idle | error | closed
        self.events = []
        self.cond = threading.Condition()
        self.pending = {}                   # req id -> {"future", "kind", "tool", "input", "suggestions"}
        self.client = None
        self.permission_mode = "default"    # how its tool calls are approved: one of MODES; None = unknown after a timed-out switch
        self.model = ""                     # the model it was started with or switched to ("" = Claude Code's own)
        self.effort = ""                    # the effort it was started with ("" = Claude Code's own); no live switch exists
        self.model_live = ""                # the model answering: the CLI's init report, then each top-level assistant message
        self.saved_model = None             # the explicit saved choice it was started with, for a fork to inherit
        self.pending_model = None           # a model switch that timed out and has not answered yet
        self.mcp_failed = []                # MCP servers the CLI reported as failed at init
        self.last_thought = ""              # the model's latest thinking update (its own summary of long thinking), for the working line
        self.plugin_errors = []             # plugins that failed to load at init
        self.saved_mode = ""                # the explicit saved choice it was started with ("" = the default), for a fork to inherit
        self.mode_lock = threading.Lock()   # one switch at a time, and none while the client is being built
        self.pending_switch = None          # a switch that timed out and has not answered yet
        self.last_activity = time.time()
        self.result_text = ""
        self.error = ""
        self.last_result_error = False
        self.deny_tools = False             # handoff notes: the model may not use tools
        self.done = threading.Event()       # set after each completed turn
        self._seq = 0                       # event numbers stay monotonic when old events are trimmed

    def emit(self, ev):
        with self.cond:
            self._seq += 1
            ev["seq"] = self._seq
            ev["at"] = time.time()
            self.events.append(ev)
            if len(self.events) > 2000:
                self.events = self.events[-1500:]
            self.cond.notify_all()
        self.last_activity = time.time()

    def set_status(self, s):
        if s != self.status:
            self.status = s
            self.emit({"type": "status", "status": s})

    def since(self, after, timeout=0.0):
        """Events with seq > after; waits up to timeout for one to arrive."""
        with self.cond:
            if timeout and not any(e["seq"] > after for e in self.events):
                self.cond.wait(timeout)
            return [e for e in self.events if e["seq"] > after]

    def public(self):
        return {"id": self.id, "sid": self.sid, "origin": self.origin, "status": self.status, "at": self.last_activity,
                "purpose": self.purpose, "fork": self.fork, "new": self.new, "error": self.error,
                "permission_mode": self.permission_mode,
                "model": self.model, "effort": self.effort, "model_live": self.model_live,
                "mcp_failed": self.mcp_failed, "plugin_errors": self.plugin_errors,
                "pending": [{"req": k, "kind": v["kind"], "tool": v["tool"], "input": v["input"],
                             "suggestions": len(v.get("suggestions") or [])}
                            for k, v in self.pending.items()],
                "last_seq": self.events[-1]["seq"] if self.events else 0}


def _summarise_tool(name, inp):
    from . import scan
    return scan.tool_text(name, inp)


RESULT_LINES, RESULT_CHARS = 12, 1500


def result_excerpt(content):
    """The start of a tool result for the conversation view: (text, more).
    A result is a string or a list of content parts; only text parts are
    shown, another kind is named in brackets."""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            else:
                parts.append("[%s]" % (part.get("type") if isinstance(part, dict) else "content",))
        content = "\n".join(parts)
    text = (content if isinstance(content, str) else ("" if content is None else str(content))).strip()
    lines = text.splitlines()
    out = "\n".join(lines[:RESULT_LINES])[:RESULT_CHARS].rstrip()
    return out, len(out) < len(text)


async def _can_use_tool(run, tool_name, tool_input, context):
    from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
    if run.deny_tools:
        return PermissionResultDeny(message=NO_TOOLS)
    req = "q%s-%d" % (_INSTANCE, next(_seq))
    fut = asyncio.get_running_loop().create_future()
    kind = "question" if tool_name == "AskUserQuestion" else "permission"
    run.pending[req] = {"future": fut, "kind": kind, "tool": tool_name, "input": tool_input,
                        "suggestions": list(getattr(context, "suggestions", None) or [])}
    ev = {"type": kind, "req": req, "tool": tool_name, "input": tool_input,
          "text": _summarise_tool(tool_name, tool_input)}
    if kind == "permission":
        ev["can_always"] = bool(run.pending[req]["suggestions"])
    run.emit(ev)
    run.set_status("waiting")
    try:
        decision = await fut
    finally:
        run.pending.pop(req, None)
    run.set_status("working")
    run.emit({"type": "resolved", "req": req, "decision": decision.get("decision", "")})
    d = decision.get("decision")
    if d == "answer":
        return PermissionResultAllow(updated_input=dict(tool_input, answers=decision.get("answers") or {}))
    if d == "once":
        return PermissionResultAllow()
    if d == "always":
        # the CLI's own "don't ask again" suggestions; for Bash they are addRules
        # with destination localSettings, i.e. .claude/settings.local.json in the repo
        return PermissionResultAllow(updated_permissions=decision.get("suggestions_all") or None)
    # The CLI hands the model this text as the tool's error, so it has to say
    # who refused and what they want instead (measured: a bare instruction reads
    # to the model as an unexplained failure).
    text = (decision.get("message") or "").strip()
    msg = "The user declined this %s call from Worklog." % tool_name
    if text:
        msg += " Instead, they say: %s" % text[:2000]
    return PermissionResultDeny(message=msg)


on_new_sid = None      # sessions.py sets this: called (run, old_sid) when a fork or new session gets its id


def _adopt_sid(run, sid):
    """A fork or a new session got its own id: the run is found by it from
    now on, and whoever registered on_new_sid (the desk's per-session
    settings) carries the old id's choices over before the page learns it."""
    old = run.sid
    with _runs_lock:
        run.sid = sid
        _by_sid[sid] = run.id
    if on_new_sid is not None:
        try:
            on_new_sid(run, old or run.origin)
        except Exception as ex:                   # a settings hiccup must not end the turn
            run.emit({"type": "note", "text": "settings for the new session id: %s" % (str(ex)[:120],)})
    run.emit({"type": "session", "sid": sid})


async def _consume(run, client):
    """Turn SDK messages into page events until the current turn's result."""
    from claude_agent_sdk import (AssistantMessage, ResultMessage, StreamEvent, SystemMessage,
                                  TextBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock, UserMessage)
    blocks = {}                                   # stream index -> content block type, for the thinking rows
    async for msg in client.receive_response():
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init":
                sid = (msg.data or {}).get("session_id") or ""
                run.model_live = str((msg.data or {}).get("model") or "")
                run.mcp_failed = [str(s.get("name")) for s in ((msg.data or {}).get("mcp_servers") or [])
                                  if isinstance(s, dict) and s.get("status") not in (None, "connected", "pending")]
                run.plugin_errors = [str(p.get("name") or p) for p in ((msg.data or {}).get("plugin_errors") or [])][:10]
                if sid and sid != run.sid:          # a fork or a new session got its own id
                    _adopt_sid(run, sid)
        elif isinstance(msg, StreamEvent):
            e = msg.event or {}
            if msg.parent_tool_use_id is not None:
                continue
            if e.get("type") == "content_block_start":
                cb = e.get("content_block") or {}
                blocks[e.get("index")] = cb.get("type")
                if cb.get("type") == "thinking":      # the row appears when thinking starts; the text is redacted
                    run.emit({"type": "think", "text": "", "tokens": 0})   # ("" with estimated_tokens only)
            elif e.get("type") == "content_block_delta":
                d = e.get("delta") or {}
                if d.get("type") == "text_delta" and d.get("text"):
                    run.emit({"type": "delta", "text": d["text"]})
                elif d.get("type") == "thinking_delta":
                    run.emit({"type": "think", "text": str(d.get("thinking") or ""), "tokens": int(d.get("estimated_tokens") or 0)})
        elif isinstance(msg, AssistantMessage):
            if msg.parent_tool_use_id:
                continue
            if getattr(msg, "model", "") and not str(msg.model).startswith("<"):   # a switch shows here from the next turn on; "<synthetic>" is an API error's, not a model (as scan._assistant)
                run.model_live = str(msg.model)
            for b in msg.content:
                if isinstance(b, TextBlock) and b.text.strip():
                    run.emit({"type": "text", "text": b.text})
                elif isinstance(b, ThinkingBlock):
                    # the thinking itself is redacted (""); with thinkingDisplay "updates" the model adds short
                    # thinking blocks that summarise a long think, and those carry text
                    text = (b.thinking or "").strip()
                    if text:
                        run.last_thought = text
                    run.emit({"type": "thinking", "text": text})
                elif isinstance(b, ToolUseBlock):
                    ev = {"type": "tool", "tool": b.name, "text": _summarise_tool(b.name, b.input), "id": b.id}
                    desc = (b.input or {}).get("description") if isinstance(b.input, dict) else ""
                    if b.name == "Bash" and isinstance(desc, str) and desc.strip():
                        ev["desc"] = desc.strip()[:160]
                    run.emit(ev)
        elif isinstance(msg, UserMessage):
            if msg.parent_tool_use_id or not isinstance(msg.content, list):
                continue
            for b in msg.content:
                if isinstance(b, ToolResultBlock):
                    text, more = result_excerpt(b.content)
                    run.emit({"type": "tool_result", "error": bool(b.is_error), "id": b.tool_use_id, "text": text, "more": more})
        elif isinstance(msg, ResultMessage):
            run.last_result_error = bool(msg.is_error)
            run.result_text = "" if msg.is_error else (msg.result or "")
            if msg.is_error:
                run.error = "Claude Code ended the turn with an error (%s): %s" % (msg.subtype, (msg.result or "")[:300])
            if msg.session_id and msg.session_id != run.sid:
                _adopt_sid(run, msg.session_id)
            run.emit({"type": "result", "ok": not msg.is_error, "subtype": msg.subtype,
                      "cost": msg.total_cost_usd, "turns": msg.num_turns, "sid": msg.session_id})


def _options(run, account_env=None, model=None, overrides=None):
    from claude_agent_sdk import ClaudeAgentOptions
    desk = config.get("desk")
    kw = {"cwd": run.cwd, "include_partial_messages": True,
          "can_use_tool": lambda n, i, c: _can_use_tool(run, n, i, c),
          "env": dict(account_env or {}), "stderr": lambda line: None}
    if desk.get("sdk_cli"):
        kw["cli_path"] = desk["sdk_cli"]
    if not run.new:
        kw["resume"] = run.origin
        kw["fork_session"] = bool(run.fork)
    if model:                           # tools/tests: an explicit model wins over the run's
        run.model = model
    if run.model:
        kw["model"] = run.model
    if run.effort:
        kw["effort"] = run.effort
    kw["permission_mode"] = run.permission_mode
    if run.deny_tools:
        # can_use_tool only sees calls that would prompt; tools your settings
        # allow, or that auto mode approves, never reach it. A PreToolUse hook
        # runs for every call, so it is what keeps a handoff run tool-free.
        from claude_agent_sdk import HookMatcher
        kw["hooks"] = {"PreToolUse": [HookMatcher(matcher=None, hooks=[_deny_every_tool])]}
    kw.update(overrides or {})          # tools/tests: permission_mode, setting_sources, ...
    return ClaudeAgentOptions(**kw)


NO_TOOLS = "Write the note from what you already know; do not use tools."


async def _deny_every_tool(input_data, tool_use_id, context):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": NO_TOOLS}}


async def _turn(run, prompt):
    run.set_status("working")
    run.emit({"type": "you", "text": prompt})
    run.error, run.last_result_error = "", False
    try:
        await run.client.query(prompt)
        await _consume(run, run.client)
        if run.last_result_error:
            run.emit({"type": "error", "message": run.error})
            run.set_status("error")
        else:
            run.set_status("idle")
    except Exception as ex:                     # the CLI died, auth failed, ...
        run.error = "%s: %s" % (type(ex).__name__, str(ex)[:300])
        run.emit({"type": "error", "message": run.error})
        run.set_status("error")
    finally:
        run.done.set()


async def _start(run, prompt, account_env, model, overrides=None):
    if _demo():                             # made-up data only: never a real claude, transcript or command
        run.error = "demo mode: Worklog does not start Claude"
        run.emit({"type": "error", "message": run.error})
        run.set_status("error")
        run.done.set()
        _forget(run)
        return
    from claude_agent_sdk import ClaudeSDKClient
    try:
        with run.mode_lock:                 # a mode or model set while we were starting is on the run now
            run.client = ClaudeSDKClient(options=_options(run, account_env, None, overrides))
        await run.client.connect()
    except Exception as ex:
        run.error = "%s: %s" % (type(ex).__name__, str(ex)[:300])
        run.emit({"type": "error", "message": run.error})
        run.set_status("error")
        run.done.set()
        _forget(run)
        return
    await _turn(run, prompt)


def _forget(run):
    with _runs_lock:
        for sid in (run.sid, run.origin):
            if sid and _by_sid.get(sid) == run.id:
                del _by_sid[sid]


def run_for(sid):
    with _runs_lock:
        rid = _by_sid.get(sid)
        return _runs.get(rid) if rid else None


def get_run(rid):
    with _runs_lock:
        return _runs.get(rid)


def _our_sdk_child(pid, entrypoint):
    """True only for a session process this server started through the SDK: an
    idle connection of ours does not make a terminal or IDE on the same session ours."""
    return str(entrypoint or "").startswith("sdk") and pid is not None \
        and any(p == os.getpid() for p, _ in _ancestry(pid)[1:])


def conflict(sid, live=None):
    """Where the session is open, if anywhere but this desk. '' when free."""
    live = snapshot() if live is None else live
    info = live.get(sid)
    if not info:
        return ""
    writers = info.get("writers") or [(info.get("pid"), info.get("entrypoint", ""))]
    others = [(p, ep) for p, ep in writers if p != os.getpid() and not _our_sdk_child(p, ep)]
    own = run_for(sid)
    if not others and (info.get("pid") == os.getpid() or (own and own.client is not None)):
        return ""
    if others and (others[0][0], others[0][1]) != (info.get("pid"), info.get("entrypoint", "")):
        return where_open(*others[0])             # the newest entry is ours; another process also has it open
    return info.get("where") or "another process"


# How a run's tool calls are approved (the SDK's permission_mode, as of
# claude-agent-sdk 0.2.189). "plan" and
# "dontAsk" are not offered: the desk exists to answer prompts, not to plan or
# to refuse them silently.
MODES = {
    "default": "Ask me each time",
    "auto": "Auto: run without asking (Claude Code's auto mode)",
    "acceptEdits": "Edits without asking, commands still ask",
    "bypassPermissions": "Everything, never ask",
}


SWITCH_TIMEOUT = 15.0


def default_mode():
    """The mode for sessions without a setting of their own: [desk]
    permission_mode when it is one of MODES, else ask."""
    mode = config.get("desk").get("permission_mode") or config.DESK_DEFAULTS["desk"]["permission_mode"]
    return mode if mode in MODES else "default"


# A reply's model and effort (the SDK's model / effort options, measured
# with tools/probe_model.py on 0.2.189: both land in the transcript, set_model
# switches a connected run for its next turn, an effort given on resume
# applies, and no effort means Claude Code's per-model default).
EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,80}")     # an alias or an id such as claude-opus-5-5[1m]


def default_model():
    """The model and effort for sessions without a setting of their own:
    [desk] model / effort, "" meaning Claude Code's own setting."""
    desk = config.get("desk")
    model, effort = str(desk.get("model") or ""), str(desk.get("effort") or "")
    return {"model": model if MODEL_RE.fullmatch(model) else "",
            "effort": effort if effort in EFFORTS else ""}


def set_model(rid, model):
    """Switch a connected run's model for its next turn ("" = Claude Code's
    own). A run still connecting takes it for its options. Like
    set_permission_mode: switches are serialised under mode_lock, and one
    that does not answer in SWITCH_TIMEOUT leaves the live model unknown
    (run.model None, so the next reply always re-sends the saved choice);
    a late answer is recorded when it arrives. The CLI may have applied a
    switch whose answer timed out, which is why the choice is never assumed
    to have stayed."""
    run = get_run(rid)
    if run is None:
        raise Refused("that run has ended")
    model = (model or "").strip()
    if model and not MODEL_RE.fullmatch(model):
        raise Refused("not a model id: %r" % (model,))
    with run.mode_lock:
        if run.client is None:
            run.model = model
            return run
        if run.pending_model is not None and not run.pending_model.done():
            try:
                run.pending_model.result(timeout=SWITCH_TIMEOUT)
            except Exception as ex:
                if not run.pending_model.done():
                    raise Refused("an earlier model switch has not answered yet; try again in a moment") from ex
        run.pending_model = None
        if run.model == model:
            return run
        fut = asyncio.run_coroutine_threadsafe(run.client.set_model(model or None), _ensure_loop())
        try:
            fut.result(timeout=SWITCH_TIMEOUT)
        except TimeoutError as ex:
            run.model = None                  # unknown until the SDK answers
            run.pending_model = fut

            def late(f, run=run, model=model):
                if not f.cancelled() and f.exception() is None and run.model is None:
                    run.model = model
                    run.emit({"type": "model", "model": model, "late": True})
            fut.add_done_callback(late)
            raise Refused("the model switch did not answer within %ds; the live model is unknown until it does" % SWITCH_TIMEOUT) from ex
        except Exception as ex:                   # the CLI refused
            raise Refused("model not switched: %s" % (str(ex)[:200] or type(ex).__name__,)) from ex
        run.model = model
        run.emit({"type": "model", "model": model})
    return run


def set_permission_mode(rid, mode):
    """Switch a run's permission mode. A run still connecting takes it for
    its options; a connected one is switched through the SDK, which applies
    it to the next tool call. Switches on one run are serialised, so the
    last request wins and the recorded mode is the live one. A switch that
    does not answer in SWITCH_TIMEOUT leaves the live mode unknown
    (run.permission_mode None): the next request always sends, and if the
    late answer does arrive it is recorded then. Raises Refused when the run
    is gone or the CLI refuses (auto mode needs a model that supports it)."""
    if mode not in MODES:
        raise Refused("unknown permission mode %r" % (mode,))
    run = get_run(rid)
    if run is None or run.status == "closed":
        raise Refused("that run has ended")
    with run.mode_lock:
        if run.client is None:                # starting: _start builds the options from this under the same lock
            run.permission_mode = mode
            run.emit({"type": "mode", "mode": mode})
            return run
        if run.pending_switch is not None and not run.pending_switch.done():
            # a switch that timed out is still outstanding: ours must land after it, or
            # its late answer would overtake ours on the client
            try:
                run.pending_switch.result(timeout=SWITCH_TIMEOUT)
            except Exception as ex:
                if not run.pending_switch.done():
                    raise Refused("an earlier switch has not answered yet; try again in a moment") from ex
        run.pending_switch = None
        if run.permission_mode == mode:
            return run
        fut = asyncio.run_coroutine_threadsafe(run.client.set_permission_mode(mode), _ensure_loop())
        try:
            fut.result(timeout=SWITCH_TIMEOUT)
        except TimeoutError as ex:
            run.permission_mode = None        # unknown until the SDK answers
            run.pending_switch = fut

            def late(f, run=run, mode=mode):
                if not f.cancelled() and f.exception() is None and run.permission_mode is None:
                    run.permission_mode = mode
                    run.emit({"type": "mode", "mode": mode, "late": True})
            fut.add_done_callback(late)
            raise Refused("the switch did not answer within %ds; the live mode is unknown until it does" % SWITCH_TIMEOUT) from ex
        except Exception as ex:               # the CLI's own refusal, e.g. "auto mode unavailable for this model"
            raise Refused("%s" % (str(ex) or type(ex).__name__)) from ex
        run.permission_mode = mode
        run.emit({"type": "mode", "mode": mode})
        return run


def start(sid, prompt, cwd, fork=False, new=False, account_env=None, model=None, purpose="reply",
          deny_tools=False, overrides=None, permission_mode=None, saved_mode="", effort=None, saved_model=None):
    """Begin a run: resume `sid` (or fork it, or start a new session in cwd)
    and send `prompt`. Returns the Run. Raises Refused.

    The session is reserved under the lock before its client connects, so two
    replies arriving together cannot both resume it (two writers on one
    transcript). An idle client of ours is reused for a reply, never for a
    handoff, whose run needs the hook that blocks tools."""
    if not sdk_available():
        raise Refused("replying needs the claude-agent-sdk package: .venv/bin/pip install claude-agent-sdk")
    if not prompt.strip():
        raise Refused("nothing to send")
    if not cwd or not os.path.isdir(cwd):
        raise Refused("the session's directory %s no longer exists" % (cwd or "(unknown)"))
    resume = bool(sid) and not new and not fork
    if resume:
        where = conflict(sid)
        if where:
            raise Refused("open in %s" % where)
    choice = default_model()
    model = choice["model"] if model is None else (model or "")
    effort = choice["effort"] if effort is None else (effort or "")
    if model and not MODEL_RE.fullmatch(model):
        raise Refused("not a model id: %r" % (model,))
    if effort and effort not in EFFORTS:
        raise Refused("unknown effort %r" % (effort,))
    if resume:
        prior = run_for(sid)
        if prior is not None and prior.client is not None and prior.status in ("idle", "error") \
                and prior.effort != effort and not deny_tools:
            release(prior.id)                   # no live switch for effort: the resumed run starts with it
    run = Run(sid if not new else "", cwd, fork=fork, new=new, purpose=purpose)
    run.model, run.effort, run.saved_model = model, effort, saved_model
    run.deny_tools = deny_tools
    if permission_mode is not None and permission_mode not in MODES:
        raise Refused("unknown permission mode %r" % (permission_mode,))
    run.permission_mode = permission_mode or default_mode()
    run.saved_mode = saved_mode or ""          # snapshot now: the origin's setting may change before a fork gets its id
    reuse = None
    with _runs_lock:
        if resume:
            existing = _runs.get(_by_sid.get(sid, ""))
            if existing is not None and existing.status != "closed":
                if existing.status in ("starting", "working", "waiting", "closing"):
                    raise Refused("Worklog is already talking to this session; wait for it to finish")
                if existing.client is not None:
                    if deny_tools:
                        raise Refused("this session has an open reply in Worklog; release it first")
                    reuse = existing
            if reuse is None:
                _by_sid[sid] = run.id                       # reserved before connecting
        if reuse is None:
            _runs[run.id] = run
    if reuse is not None:
        if reuse.model != run.model:                              # the session's model changed meanwhile
            set_model(reuse.id, run.model)
        if reuse.permission_mode != run.permission_mode:          # the session's setting changed meanwhile
            set_permission_mode(reuse.id, run.permission_mode)
        return send(reuse.id, prompt)
    asyncio.run_coroutine_threadsafe(_start(run, prompt, account_env, None, overrides), _ensure_loop())
    return run


def send(rid, prompt):
    """A follow-up on a connected run. The run is marked busy before the turn
    is scheduled, so a second send arriving meanwhile is refused."""
    with _runs_lock:
        run = _runs.get(rid)
        if not run or run.client is None or run.status == "closed":
            raise Refused("that run has ended")
        if run.status in ("working", "waiting", "starting", "closing"):
            raise Refused("the session is still working; wait for it, or stop it first")
        run.status = "starting"
        run.done.clear()
    asyncio.run_coroutine_threadsafe(_turn(run, prompt), _ensure_loop())
    return run


def answer(rid, req, decision):
    """Resolve a pending permission request or question.
    decision: {"decision": "once" | "always" | "deny" | "answer", "message", "answers"}"""
    run = get_run(rid)
    if not run or req not in run.pending:
        raise Refused("that request is no longer pending")
    p = run.pending[req]
    if decision.get("decision") == "always":
        decision["suggestions_all"] = p.get("suggestions") or []
    if decision.get("decision") == "answer" and p["kind"] != "question":
        raise Refused("not a question")
    loop = _ensure_loop()
    loop.call_soon_threadsafe(lambda: p["future"].done() or p["future"].set_result(decision))
    return run


def stop(rid):
    run = get_run(rid)
    if not run or run.client is None:
        raise Refused("that run has ended")
    for p in list(run.pending.values()):
        _ensure_loop().call_soon_threadsafe(
            lambda f=p["future"]: f.done() or f.set_result({"decision": "deny", "message": "Stopped from Worklog."}))
    asyncio.run_coroutine_threadsafe(run.client.interrupt(), _ensure_loop())
    run.emit({"type": "stopping"})
    return run


async def _close(run):
    try:
        if run.client is not None:
            await run.client.disconnect()
    except Exception:
        pass
    run.client = None
    run.set_status("closed")
    _forget(run)


def release(rid):
    """Disconnect, so the session can be resumed in a terminal or the IDE."""
    run = get_run(rid)
    if not run:
        raise Refused("no such run")
    asyncio.run_coroutine_threadsafe(_close(run), _ensure_loop()).result(timeout=30)
    return run


def free_for_terminal(sid):
    """Make the session safe to resume outside this server: refuse while a reply
    is running or waiting on you, and disconnect an idle client first, so two
    clients never write the same transcript."""
    with _runs_lock:
        run = _runs.get(_by_sid.get(sid, ""))
        if run is None or run.status == "closed":
            return
        if run.status in ("starting", "working", "waiting", "closing"):
            raise Refused("Worklog is replying in this session; wait for it to finish or stop it first")
        if run.client is None:
            return
        run.status = "closing"                  # refuses sends and resumes until the disconnect lands
    asyncio.run_coroutine_threadsafe(_close(run), _ensure_loop()).result(timeout=30)


def reap(idle_minutes=None):
    """Release runs that have been quiet for a while (called from the poll loop)."""
    idle = float(idle_minutes if idle_minutes is not None
                 else config.get("desk").get("release_after_minutes", 15)) * 60
    quiet = []
    with _runs_lock:
        for r in _runs.values():
            if r.client is not None and r.status in ("idle", "error") and time.time() - r.last_activity > idle:
                r.status = "closing"
                quiet.append(r)
    for r in quiet:
        asyncio.run_coroutine_threadsafe(_close(r), _ensure_loop())


def runs_public():
    with _runs_lock:
        return [r.public() for r in _runs.values() if r.status != "closed"]
