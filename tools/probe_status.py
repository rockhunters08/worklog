#!/usr/bin/env python3
"""Measure how Claude Code reports a session's live state on this machine.

Reads AND writes: it starts throwaway `claude` sessions (model haiku, no MCP,
no user settings or hooks) in a scratch directory, makes each one hit a
permission prompt or a question, and records what the session registry
(~/.claude/sessions/<pid>.json) and `claude agents --json` say meanwhile. It
also checks what happens when a session that is open is resumed by a second
process. Every probe session is killed at the end; their transcripts stay in
~/.claude/projects/<scratch dir> unless --cleanup is given.

    tools/probe_status.py                 # all probes, report to stdout
    tools/probe_status.py --only tui      # just the terminal-UI probe
    tools/probe_status.py --ext-bin PATH  # stream-json probe with an IDE's bundled claude
    tools/probe_status.py --cleanup       # also delete the probe transcripts afterwards

Costs a few cents of haiku. Needs tmux for the terminal probe.
"""
import argparse
import glob
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

REGISTRY = os.path.expanduser("~/.claude/sessions")
PROJECTS = os.path.expanduser("~/.claude/projects")
NO_MCP = '{"mcpServers":{}}'


def clean_env():
    """The environment of a plain terminal: nothing inherited from an IDE or
    from the Claude session that may be running this script."""
    drop = ("CLAUDE", "CURSOR_", "VSCODE_", "ANTHROPIC_")
    return {k: v for k, v in os.environ.items() if not k.startswith(drop) and k != "CLAUDECODE"}


def base_args(binary):
    # --mcp-config is variadic: anything after it that is not a flag is taken
    # as another config, so it goes first and a single-valued flag follows it
    # --permission-mode default: newer versions start in "auto", where a
    # classifier approves the probe command and nothing ever prompts
    return [binary, "--strict-mcp-config", "--mcp-config", NO_MCP,
            "--model", "haiku", "--setting-sources", "project", "--permission-mode", "default"]


def registry_for(cwd, since_ms):
    """Registry entries started after since_ms whose cwd is the probe dir."""
    real = os.path.realpath(cwd)
    out = []
    for p in glob.glob(os.path.join(REGISTRY, "*.json")):
        try:
            with open(p) as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if os.path.realpath(d.get("cwd", "")) == real and d.get("startedAt", 0) >= since_ms - 5000:
            out.append(d)
    return out


def agents_json(cli):
    try:
        r = subprocess.run([cli, "agents", "--json"], capture_output=True, text=True,
                           timeout=30, env=clean_env())
        return json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []


def watch(cwd, since_ms, cli, seconds, want=("waiting",), label=""):
    """Poll the registry until one of `want` statuses shows (or time runs out).
    Returns the transitions seen and the matching agents --json entry."""
    seen, last = [], None
    deadline = time.time() + seconds
    while time.time() < deadline:
        for d in registry_for(cwd, since_ms):
            key = (d.get("status"), d.get("waitingFor"))
            if key != last:
                seen.append({"t": round(time.time() - since_ms / 1000, 1), "status": key[0],
                             "waitingFor": key[1], "kind": d.get("kind"),
                             "entrypoint": d.get("entrypoint"), "version": d.get("version"),
                             "pid": d.get("pid"), "sessionId": d.get("sessionId")})
                last = key
            if d.get("status") in want:
                ag = [a for a in agents_json(cli) if a.get("sessionId") == d.get("sessionId")]
                return seen, (ag[0] if ag else None)
        time.sleep(0.5)
    return seen, None


def tmux(*a):
    return subprocess.run(["tmux"] + list(a), capture_output=True, text=True)


def probe_tui(cli, root):
    """The terminal UI: a permission prompt, then an AskUserQuestion, then a
    second process resuming the same session while it is open."""
    res = {"binary": cli, "version": subprocess.run([cli, "--version"], capture_output=True,
                                                    text=True).stdout.strip()}
    cwd = os.path.join(root, "tui")
    os.makedirs(cwd)
    name = "sdprobe-%d" % os.getpid()
    since = int(time.time() * 1000)
    cmd = " ".join("'%s'" % a.replace("'", "'\\''") for a in base_args(cli) + [
        "Use the Bash tool to run exactly this command and nothing else: mkdir probe_a"])
    env_prefix = "env -i HOME=%s PATH=%s TERM=xterm-256color USER=%s " % tuple(
        shlex.quote(v) for v in (os.environ["HOME"], os.environ["PATH"], os.environ.get("USER", "")))
    tmux("new-session", "-d", "-s", name, "-x", "200", "-y", "50", "-c", cwd, env_prefix + cmd)
    try:
        # first run may show a trust dialog for a new directory: accept it
        time.sleep(4)
        pane = tmux("capture-pane", "-p", "-t", name).stdout
        if "trust" in pane.lower():
            res["trust_dialog"] = True
            tmux("send-keys", "-t", name, "Enter")
        seen, agent = watch(cwd, since, cli, 90, label="permission")
        res["permission"] = {"transitions": seen, "agents_json": agent,
                             "pane": tmux("capture-pane", "-p", "-t", name).stdout[-1500:]}
        # deny it (Escape), then ask for a question
        tmux("send-keys", "-t", name, "Escape")
        time.sleep(3)
        watch(cwd, since, cli, 30, want=("idle",))
        tmux("send-keys", "-t", name, "-l",
             "Use the AskUserQuestion tool to ask me whether I prefer tea or coffee. Do nothing else.")
        tmux("send-keys", "-t", name, "Enter")
        seen, agent = watch(cwd, since, cli, 90)
        res["question"] = {"transitions": seen, "agents_json": agent,
                           "pane": tmux("capture-pane", "-p", "-t", name).stdout[-1500:]}
        tmux("send-keys", "-t", name, "Escape")
        time.sleep(3)
        seen, _ = watch(cwd, since, cli, 30, want=("idle",))
        res["after_escape"] = seen[-1:] if seen else []
        # resume conflict: a second process resumes the open session
        reg = registry_for(cwd, since)
        sid = reg[0]["sessionId"] if reg else None
        res["session_id"] = sid
        if sid:
            pdir = glob.glob(os.path.join(PROJECTS, "*", sid + ".jsonl"))
            before = {p: os.path.getsize(p) for p in glob.glob(os.path.join(os.path.dirname(pdir[0]), "*.jsonl"))} if pdir else {}
            r = subprocess.run(base_args(cli) + ["-p", "--resume", sid, "Reply with the single word: pong"],
                               capture_output=True, text=True, cwd=cwd, env=clean_env(), timeout=120)
            after = {p: os.path.getsize(p) for p in glob.glob(os.path.join(os.path.dirname(pdir[0]), "*.jsonl"))} if pdir else {}
            res["resume_while_open"] = {
                "exit": r.returncode, "stdout": r.stdout.strip()[:300], "stderr": r.stderr.strip()[:300],
                "files_before": {os.path.basename(k): v for k, v in before.items()},
                "files_after": {os.path.basename(k): v for k, v in after.items()},
                "registry_after": [(d.get("pid"), d.get("sessionId"), d.get("status")) for d in registry_for(cwd, since)],
            }
    finally:
        tmux("kill-session", "-t", name)
    return res


def _read_until(p, deadline, want):
    """Lines from p.stdout until want(message) is true or the deadline passes;
    never blocks past the deadline (an idle stream-json process prints nothing)."""
    import select
    seen = []
    buf = ""
    while time.time() < deadline:
        r, _, _ = select.select([p.stdout], [], [], max(0.0, min(1.0, deadline - time.time())))
        if not r:
            continue
        chunk = os.read(p.stdout.fileno(), 65536).decode("utf-8", "replace")
        if not chunk:
            break
        buf += chunk
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            try:
                m = json.loads(line)
            except ValueError:
                continue
            seen.append(m)
            if want(m):
                return m, seen
    return None, seen


def probe_stream(binary, root, entrypoint=None):
    """stream-json with --permission-prompt-tool stdio, after an SDK-style
    initialize: how an IDE panel (Cursor sets CLAUDE_CODE_ENTRYPOINT=claude-vscode)
    or the Agent SDK drives claude. Does the registry show the permission wait?
    The command writes outside the working directory, so every version asks."""
    res = {"binary": binary, "version": subprocess.run([binary, "--version"], capture_output=True,
                                                       text=True).stdout.strip(),
           "entrypoint_env": entrypoint}
    cwd = os.path.join(root, "stream-%s" % (entrypoint or "plain"))
    os.makedirs(cwd)
    env = clean_env()
    if entrypoint:
        env["CLAUDE_CODE_ENTRYPOINT"] = entrypoint
    since = int(time.time() * 1000)
    p = subprocess.Popen(base_args(binary) + ["--output-format", "stream-json", "--input-format", "stream-json",
                                              "--verbose", "--permission-prompt-tool", "stdio"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         cwd=cwd, env=env)

    def send(obj):
        p.stdin.write((json.dumps(obj) + "\n").encode())
        p.stdin.flush()

    try:
        send({"type": "control_request", "request_id": "init",
              "request": {"subtype": "initialize", "hooks": None}})
        _read_until(p, time.time() + 30, lambda m: m.get("type") == "control_response")
        send({"type": "user", "message": {"role": "user", "content":
              "Use the Bash tool to run exactly this command and nothing else: touch ../outside_marker"}})
        req, seen = _read_until(p, time.time() + 90, lambda m: m.get("type") == "control_request"
                                and (m.get("request") or {}).get("subtype") == "can_use_tool")
        res["messages_seen"] = [m.get("type", "") + ("/" + m["subtype"] if m.get("subtype") else "") for m in seen]
        res["control_request"] = {k: (req or {}).get("request", {}).get(k)
                                  for k in ("subtype", "tool_name", "input", "permission_suggestions")}
        time.sleep(3)
        regs = registry_for(cwd, since)
        res["registry_while_waiting"] = [{k: d.get(k) for k in ("pid", "kind", "entrypoint", "status",
                                                                  "waitingFor", "version")} for d in regs]
        sids = {d.get("sessionId") for d in regs}
        res["agents_json_while_waiting"] = [a for a in agents_json(shutil.which("claude") or "claude")
                                            if a.get("sessionId") in sids]
        if req:
            send({"type": "control_response", "response": {
                "subtype": "success", "request_id": req["request_id"],
                "response": {"behavior": "deny", "message": "probe: denied"}}})
            _read_until(p, time.time() + 30, lambda m: m.get("type") == "result")
            time.sleep(2)
            res["registry_after_turn"] = [{k: d.get(k) for k in ("status", "waitingFor")}
                                          for d in registry_for(cwd, since)]
    finally:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cli", default=shutil.which("claude") or "claude")
    ap.add_argument("--ext-bin", default="", help="an IDE extension's bundled claude, for the stream-json probe")
    ap.add_argument("--only", choices=["tui", "stream"], default="")
    ap.add_argument("--ext-only", action="store_true", help="with --only stream: skip the PATH claude")
    ap.add_argument("--cleanup", action="store_true")
    a = ap.parse_args()
    root = tempfile.mkdtemp(prefix="sd-probe-")
    report = {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "root": root}
    if a.only in ("", "tui"):
        report["tui"] = probe_tui(a.cli, root)
    if a.only in ("", "stream"):
        if not a.ext_only:
            report["stream_cli"] = probe_stream(a.cli, root)
        if a.ext_bin:
            report["stream_ext"] = probe_stream(a.ext_bin, root, entrypoint="claude-vscode")
    print(json.dumps(report, indent=2))
    if a.cleanup:
        for d in glob.glob(os.path.join(PROJECTS, "*")):
            if os.path.basename(root) in os.path.basename(d):        # this run's dirs only
                shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
