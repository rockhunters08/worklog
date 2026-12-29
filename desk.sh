#!/bin/bash
# Start the worklog server (the desk at /desk, the catalog and tracker at /)
# detached and open it; reuse it if running.
#   ./desk.sh          start (or reuse) and open http://127.0.0.1:<port>/desk
#   ./desk.sh stop
# WL_PAGE picks the page to open (worklog.sh sets it to /).
# Uses .venv/bin/python when it exists, so replying through claude-agent-sdk works;
# with a plain python3 (3.11+) everything else still runs.
set -e
DIR="$(cd "$(dirname "$0")" && pwd -P)"
PY="$DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
PORT="${WL_PORT:-$("$PY" -c 'import sys; sys.path.insert(0,"'"$DIR"'"); from desk.config import CFG; print(CFG["server"]["port"])')}"
URL="http://127.0.0.1:$PORT/desk"
OPEN_URL="http://127.0.0.1:$PORT${WL_PAGE:-/desk}"
pid=$(lsof -nP -t -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | head -1 || true)
# Is the listener this repo's server (its command, and its working directory)?
# `python -m desk` now; `serve.py` before the package layout, which stop still
# recognises so an upgrade can end it. Anything else on the port is never
# stopped or reused.
ours() {
    ps -o command= -p "$1" 2>/dev/null | grep -Eq -- '(^|[[:space:]])-m[[:space:]]+desk([[:space:]]|$)|(^|[[:space:]/])serve\.py([[:space:]]|$)' || return 1
    [ "$(lsof -a -p "$1" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p')" = "$DIR" ]
}
legacy() { ps -o command= -p "$1" 2>/dev/null | grep -Eq '(^|[[:space:]/])serve\.py([[:space:]]|$)'; }
if [ "$1" = "stop" ]; then
    if [ -z "$pid" ]; then echo "Worklog not running"; exit 0; fi
    if ! ours "$pid"; then echo "port $PORT is used by pid $pid, which is not this Worklog server; not stopping it" >&2; exit 1; fi
    kill "$pid" && echo "stopped Worklog (pid $pid)"
    exit 0
fi
if [ -n "$pid" ] && ! ours "$pid"; then
    echo "port $PORT is used by pid $pid, which is not this Worklog server; set [server] port in worklog.toml" >&2
    exit 1
fi
if [ -n "$pid" ] && legacy "$pid"; then
    echo "an older worklog server (pid $pid, serve.py) is still running; run ./desk.sh stop, then start again" >&2
    exit 1
fi
if [ -n "$pid" ]; then
    echo "already running (pid $pid) at $URL"
else
    cd "$DIR"
    nohup "$PY" -m desk -p "$PORT" >> serve.log 2>&1 &
    for _ in $(seq 1 20); do curl -sf -o /dev/null "$URL" && break; sleep 0.5; done
    curl -sf -o /dev/null "$URL" || { echo "Worklog failed to start; see $DIR/serve.log"; exit 1; }
    echo "started Worklog (pid $!) at $URL"
fi
case "$(uname)" in Darwin) open "$OPEN_URL";; *) xdg-open "$OPEN_URL" 2>/dev/null || echo "$OPEN_URL";; esac
