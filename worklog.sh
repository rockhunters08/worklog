#!/bin/bash
# Start the worklog server (or reuse it) and open the catalog page.
#   ./worklog.sh         start (or reuse) and open http://127.0.0.1:<port>/
#   ./worklog.sh stop
WL_PAGE=/ exec "$(cd "$(dirname "$0")" && pwd -P)/desk.sh" "$@"
