"""Plan usage bars (Session 5hr, Week all models, Week per model) and a forecast.

Source: the `get_usage` control request of Claude Code's stream-json protocol,
the same data `/usage` shows. It is not part of the documented SDK surface
(the Python SDK does not wrap it), so everything here degrades to "unknown"
if it stops answering. On 2.1.228 and 2.1.332: no model call, no transcript
written, 1-20 s per call. The answer has
rate_limits.limits[] rows with kind session | weekly_all | weekly_scoped,
percent and resets_at, and rate_limits.model_scoped[] naming the scoped model
("Fable"). Rows are classified on `kind`, as the schema asks, never on a label.

Plain Python: spawns `claude --input-format stream-json ...` and writes one
control request; the claude-agent-sdk package is not needed.
"""
import datetime
import json
import os
import shutil
import subprocess
import threading
import time

from . import config

_lock = threading.Lock()
_state = {"data": None, "at": 0.0, "read_at": 0.0, "stale": False, "error": "", "running": False, "samples": [], "resets": {}}


def _binary():
    cfg = config.get("usage")
    if cfg.get("cli"):
        return cfg["cli"]
    return sdk_bundled_cli() or shutil.which("claude") or ""


def sdk_bundled_cli():
    """The claude binary shipped inside claude-agent-sdk, when it is installed:
    usually newer than the one on PATH."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return ""
    if not spec or not spec.origin:
        return ""
    b = os.path.join(os.path.dirname(spec.origin), "_bundled", "claude")
    return b if os.path.exists(b) else ""


def fetch(binary=None, timeout=60):
    """One get_usage round trip. Returns (response dict, error string)."""
    binary = binary or _binary()
    if not binary:
        return None, "claude not found"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE_CODE_", "CURSOR_", "VSCODE_")) and k != "CLAUDECODE"}
    cmd = [binary, "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--no-session-persistence", "--setting-sources", "",
           "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env=env, cwd=os.path.expanduser("~"))
    except OSError as ex:
        return None, str(ex)
    timer = threading.Timer(timeout, p.kill)
    timer.start()
    try:
        try:
            p.stdin.write(json.dumps({"type": "control_request", "request_id": "desk-usage",
                                      "request": {"subtype": "get_usage"}}) + "\n")
            p.stdin.flush()
        except OSError:                                # BrokenPipeError: it exited before reading
            return None, ((p.stderr.read() or "").strip() or "claude exited before answering")[:300]
        for line in p.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") == "control_response":
                r = m.get("response") or {}
                if r.get("subtype") != "success":
                    return None, (r.get("error") or "get_usage failed")[:300]
                return r.get("response") or {}, ""
        return None, (p.stderr.read() or "no answer to get_usage").strip()[:300]
    finally:
        timer.cancel()
        try:
            p.stdin.close()
        except OSError:
            pass
        p.terminate()
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            p.kill()


def bars(resp):
    """The three meter rows from a get_usage answer, each
    {kind, label, percent, resets_at, severity}."""
    rl = (resp or {}).get("rate_limits") or {}
    scoped = [m for m in (rl.get("model_scoped") or []) if isinstance(m, dict)]
    out = []
    for row in rl.get("limits") or []:
        if not isinstance(row, dict):
            continue
        kind = row.get("kind", "")
        if kind == "session":
            label = "Session (5hr)"
        elif kind == "weekly_all":
            label = "Week · all models"
        elif kind == "weekly_scoped":
            name = ""
            for m in scoped:
                if m.get("resets_at") == row.get("resets_at") or len(scoped) == 1:
                    name = m.get("display_name") or ""
                    break
            label = "Week · %s" % name if name else "Week · scoped"
        else:
            label = kind.replace("_", " ")
        out.append({"kind": kind, "label": label, "percent": row.get("percent"),
                    "resets_at": row.get("resets_at"), "severity": row.get("severity", "")})
    if not out:                                     # older answers: the legacy keys only
        for key, label in (("five_hour", "Session (5hr)"), ("seven_day", "Week · all models")):
            v = rl.get(key)
            if isinstance(v, dict) and v.get("utilization") is not None:
                out.append({"kind": key, "label": label, "percent": v["utilization"],
                            "resets_at": v.get("resets_at"), "severity": ""})
        for m in scoped:
            out.append({"kind": "weekly_scoped", "label": "Week · %s" % m.get("display_name", ""),
                        "percent": m.get("utilization"), "resets_at": m.get("resets_at"), "severity": ""})
    return out


def _parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def forecast(samples, rows, now=None):
    """One line: when the fastest-filling meter runs out at the recent pace, or
    that none will before it resets. Says nothing unless every meter has two
    readings at least ten minutes apart within the last three hours.
    samples: [(t, {kind: percent})]."""
    return forecast_meter(samples, rows, now)[0]


def forecast_meter(samples, rows, now=None):
    """(the forecast line, the kind of the meter that runs out, or "")."""
    now = now or time.time()
    worst, judged, unknown = None, 0, 0
    for row in rows:
        kind, pct, reset = row["kind"], row.get("percent"), _parse_ts(row.get("resets_at"))
        if pct is None or reset is None:
            continue
        pts = [(t, s[kind]) for t, s in samples if kind in s and now - t <= 3 * 3600]
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < 600:
            unknown += 1
            continue
        judged += 1
        rate = (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0])       # percent per second
        if rate <= 0:
            continue
        hits = now + (100 - pct) / rate
        if hits < reset and (worst is None or hits < worst[1]):
            worst = (row["label"], hits, kind)
    if worst:
        when = datetime.datetime.fromtimestamp(worst[1]).astimezone()
        day = "" if when.date() == datetime.date.today() else when.strftime("%a ")
        return ("%s runs out around %s%s at this pace." % (worst[0], day, when.strftime("%-I:%M%p").lower()),
                worst[2])
    if judged and not unknown:
        return "Nothing runs out before it resets at this pace.", ""
    return "", ""


def add_sample(samples, resets, rows, t):
    """(samples plus this reading, each meter's resets_at). A meter whose resets_at
    moved has started a new allowance period, so its older readings are dropped:
    a rate across a reset would compare two periods."""
    now = {r["kind"]: r.get("resets_at") for r in rows if r.get("percent") is not None}
    moved = {k for k, at in now.items() if k in resets and resets[k] != at}
    out = []
    for ts, old in samples:
        kept = {k: v for k, v in old.items() if k not in moved}
        if kept:
            out.append((ts, kept))
    out.append((t, {r["kind"]: r["percent"] for r in rows if r.get("percent") is not None}))
    return out[-200:], dict(resets, **now)


def _refresh():
    resp, err = None, ""
    try:
        fixture = config.get("usage").get("fixture")
        if fixture:                                    # demo and tests: a saved answer, no claude call
            try:
                with open(config.path(fixture)) as f:
                    resp = json.load(f)
            except (OSError, ValueError) as ex:
                err = str(ex)
        else:
            resp, err = fetch()
    except Exception as ex:                            # never leave "running" set
        resp, err = None, "%s: %s" % (type(ex).__name__, ex)
    finally:
        with _lock:
            _state["running"] = False
            _state["at"] = time.time()
            _state["error"] = err
            if resp is not None:
                _state["data"], _state["stale"], _state["read_at"] = resp, False, time.time()
                _state["samples"], _state["resets"] = add_sample(_state["samples"], _state["resets"], bars(resp), time.time())
            else:
                _state["stale"] = True                 # keep any last bars, but say they are old


def current(force=False):
    """Cached meter, refreshed in the background every [usage] refresh_seconds."""
    every = float(config.get("usage").get("refresh_seconds") or 300)
    with _lock:
        due = force or time.time() - _state["at"] > every
        if due and not _state["running"]:
            _state["running"] = True
            threading.Thread(target=_refresh, daemon=True, name="usage").start()
        data = _state["data"]
        rows = bars(data) if data else []
        fc, fk = ("", "") if _state["stale"] else forecast_meter(_state["samples"], rows)
        return {"bars": rows, "plan": (data or {}).get("subscription_type") or "",
                "available": bool((data or {}).get("rate_limits_available")),
                "forecast": fc, "forecast_kind": fk, "at": _state["at"],
                "read_at": _state["read_at"], "stale": _state["stale"],
                "error": _state["error"], "loading": _state["running"] and not data,
                "link": config.get("usage").get("link", "")}
