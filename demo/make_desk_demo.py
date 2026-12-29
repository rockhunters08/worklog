#!/usr/bin/env python3
"""Invented data for Worklog screenshots, docs and tests. Nothing in it is real.

    ./demo/make_desk_demo.py                 # writes $TMPDIR/worklog-desk-demo, prints how to serve it
    ./demo/make_desk_demo.py /some/dir

Writes, under the output directory:
  projects/            transcripts in the shapes catalog.py and scan.py read: prompts,
                       assistant usage, tool calls (some still waiting), compactions, PR links
  registry/            "open" sessions, like ~/.claude/sessions/<pid>.json (demo mode skips pid checks)
  worklog.jsonl        labels, people and summaries (smeta), groups, done marks, digests
  usage.json           a get_usage answer
  desk-demo.toml       a config pointing at all of the above, demo mode on, no claude calls
"""
import datetime
import json
import os
import sys
import uuid

OUT = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.environ.get("TMPDIR", "/tmp"), "worklog-desk-demo")
CODE = "/Users/demo/code"
NOW = datetime.datetime.now(datetime.timezone.utc)
MODEL = "claude-opus-5-5"
EFFORT = "xhigh"


def ts(minutes_ago):
    return (NOW - datetime.timedelta(minutes=minutes_ago)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Each session: what the transcript, the log and the registry say about it.
SESSIONS = [
    dict(key="checkout", name="Checkout p95 regression", group="Incidents", labels=["prod", "on-call"],
         people=["Priya", "Tom"], repo="api", branch="fix/cache-key-regions", started=60 * 26, last=12,
         prompts=["checkout p95 jumped after yesterday's deploy, find out why",
                  "Tom thinks the cache key change stopped reusing warm entries across regions, check it",
                  "ok, revert the key format and restart the api pods"],
         tools=[("Bash", {"command": "kubectl -n checkout top pods"}),
                ("Read", {"file_path": CODE + "/api/cache/keys.py"}),
                ("Edit", {"file_path": CODE + "/api/cache/keys.py"})],
         pending=("Bash", {"command": "kubectl -n checkout rollout restart deploy/api",
                           "description": "Restart the API pods so they pick up the reverted cache key format"}),
         live=dict(status="waiting", waitingFor="permission prompt", entrypoint="claude-vscode"),
         ctx=184_000, summary="Traced a checkout p95 jump to a cache key change; reverted the key format."),
    dict(key="batch", name="Nightly batch OOM", group="Incidents", labels=["prod", "cost"],
         people=["Dana"], repo="pipelines", branch="fix/batch-memory", started=60 * 30, last=4,
         prompts=["the nightly export job gets OOMKilled since Friday",
                  "look at Dana's dashboard for batch sizes before and after"],
         tools=[("Bash", {"command": "kubectl -n batch describe pod export-28817"}),
                ("Grep", {"pattern": "max_batch_size"})],
         pending=("AskUserQuestion", {"questions": [{
             "question": "The worker goes over its 4Gi limit when a batch passes about 800 items. How should I fix it?",
             "header": "Fix", "multiSelect": False, "options": [
                 {"label": "Raise the limit to 6Gi", "description": "Quick. Each pod costs more."},
                 {"label": "Cap batches at 500", "description": "Code change. Backfills run slower."},
                 {"label": "Both", "description": "Cap now, keep 6Gi as headroom."}]}]}),
         live=dict(status="waiting", waitingFor="permission prompt", entrypoint="cli"),
         ctx=88_000, summary="Nightly export job OOMs when batches grow past ~800 items."),
    dict(key="nodepool", name="Node pool migration plan", group="Migrations", labels=["infra"],
         people=["Tom", "Lena"], repo="infra", branch="node-pool-v2", started=60 * 24 * 6, last=31,
         prompts=["plan the move from the old node pool to the new instance family",
                  "write the drain order and a rollback path",
                  "Lena wants the stateful workloads moved last"] + ["refine step %d" % i for i in range(1, 160)],
         tools=[("Write", {"file_path": CODE + "/runbooks/node-pool-v2.md"}),
                ("Bash", {"command": "./scripts/dry-run-drain.sh --pool b"})],
         last_text="The dry run finished cleanly for pool b. Start the real drain with pool b on Thursday, or wait for the change freeze to lift?",
         digest=dict(needs="you", waiting="Drain pool b Thursday, or wait for the freeze to lift?", topic="node pool drain order", drift=False),
         prs=["https://github.com/example-co/runbooks/pull/19"],
         live=dict(status="idle", entrypoint="claude-vscode"), ctx=720_000, compactions=2,
         summary="Planned the node pool migration: drain order, budgets and rollback."),
    dict(key="search", name="Search index rebuild", group="Migrations", labels=["prod"],
         people=["Marcus"], repo="search", branch="reindex-v7", started=60 * 24 * 12, last=1,
         prompts=["rebuild the search index on the new mapping without downtime",
                  "Marcus approved the alias swap plan, go ahead"] + ["continue" for _ in range(40)],
         tools=[("Edit", {"file_path": CODE + "/search/indexer/Mapping.java"}),
                ("Bash", {"command": "./gradlew :indexer:integrationTest", "description": "Run the indexer integration tests"})],
         thought="Mapping.java compiles; the integration suite is the slow part, so I'm running only :indexer:integrationTest and will reindex once it is green.",
         prs=["https://github.com/example-co/search/pull/77"],
         live=dict(status="busy", entrypoint="cli"), ctx=890_000, compactions=5,
         digest=dict(needs="you", waiting="", topic="flaky integration tests in billing", drift=True),
         summary="Rebuilding the search index on the v7 mapping with an alias swap."),
    dict(key="vpc", name="Staging VPC drift", group="Infra", labels=["staging"],
         people=["Tom", "Aisha"], repo="infra", branch="claude/vpc-drift", started=60 * 20, last=40,
         prompts=["terraform plan in staging shows drift in the VPC module, figure out what changed",
                  "the NAT gateways were changed by hand, codify that and open a PR"],
         tools=[("Bash", {"command": "terraform plan -out=staging.plan"}),
                ("Edit", {"file_path": CODE + "/infra/modules/vpc/main.tf"}),
                ("Bash", {"command": "gh pr create --draft --base main"})],
         prs=["https://github.com/example-co/infra/pull/1288"],
         digest=dict(needs="review", waiting="PR infra#1288 is open; checks running", topic="staging VPC drift", drift=False),
         ctx=156_000, summary="Codified hand-made NAT gateway changes in the staging VPC module."),
    dict(key="keys", name="Rotate API signing keys", group="Infra", labels=["prod", "security"],
         people=["Sam"], repo="infra", branch="main", started=60 * 9, last=60 * 3,
         prompts=["rotate the API signing keys, the old ones are two years old", "merge once checks pass"],
         tools=[("Bash", {"command": "gh pr merge 1279 --squash --delete-branch"})],
         prs=["https://github.com/example-co/infra/pull/1279"], done=True, ctx=63_000,
         summary="Rotated the API signing keys.", outcome="Merged infra#1279; old keys revoked."),
    dict(key="onboard", name="Onboarding checklist for Sam", group="Tooling", labels=["docs"],
         people=["Sam"], repo="handbook", branch="onboarding", started=60 * 50, last=60 * 20,
         prompts=["turn my onboarding notes into a checklist in the handbook"],
         tools=[("Write", {"file_path": CODE + "/handbook/onboarding.md"})],
         digest=dict(needs="others", waiting="Waiting on Sam to confirm laptop and VPN access", topic="onboarding checklist", drift=False),
         ctx=41_000, summary="Turned onboarding notes into a handbook checklist."),
    dict(key="relnotes", name="Release notes generator", group="Tooling", labels=["tooling"],
         people=[], repo="tools", branch="relnotes", started=60 * 7, last=9,
         prompts=["write a script that drafts release notes from merged PR titles"],
         tools=[("Write", {"file_path": CODE + "/tools/relnotes.py"}), ("Bash", {"command": "python relnotes.py --since v4.8.0"})],
         last_text="Drafted notes for 23 PRs in `RELEASE.md`:\n\n1. **Features**: 9\n2. **Fixes**: 14\n\nShould I group them *by label*, or by the area in the PR title?",
         live=dict(status="idle", entrypoint="cli"), ctx=97_000, summary="Release notes drafted from merged PR titles."),
    dict(key="copilot", name="Copilot review of the retry backoff PR", group="Tooling", labels=["ci"],
         people=["Priya"], repo="infra", branch="feat/cache-warmers", started=60 * 3, last=22,
         prompts=["open the PR and handle the Copilot review when it lands"],
         tools=[("Bash", {"command": "gh pr create --fill"})],
         # armed to wake itself: a background watcher and a Monitor, both still running
         watchers=[("Bash", {"command": "~/.claude/scripts/pr-watch.sh watch example-co/infra 1288",
                             "description": "Wait for the Copilot review of #1288", "run_in_background": True},
                    {"backgroundTaskId": "bdemo1288"},
                    "Command running in background with ID: bdemo1288. Output is being written to: /tmp/tasks/bdemo1288.output."),
                   ("Monitor", {"command": "until gh pr checks 1288 --required; do sleep 30; done",
                                "description": "CI on #1288", "timeout_ms": 1800000},
                    {"taskId": "bdemoci88", "timeoutMs": 1800000, "persistent": False},
                    "Monitor started (task bdemoci88, expires in 30m unless the source ends first).")],
         last_text="PR #1288 is open. I'll pick up the Copilot review and the CI result when they land.",
         live=dict(status="idle", entrypoint="cli"), ctx=120_000,
         summary="PR #1288 open; parked until Copilot and CI report."),
    dict(key="rotate-watch", name="Key rotation follow-up", group="Infra", labels=["prod"],
         people=[], repo="infra", branch="rotate-keys", started=60 * 9, last=60 * 4,
         prompts=["watch PR 1279 and tell me when it merges"], tools=[],
         # the PR it watches merged hours ago: the watcher is stale
         watchers=[("Bash", {"command": "~/.claude/scripts/pr-watch.sh watch example-co/infra 1279",
                             "description": "Watch PR 1279 until it merges", "run_in_background": True},
                    {"backgroundTaskId": "bdemo1279"}, "Command running in background with ID: bdemo1279.")],
         last_text="Watching #1279; I'll report when it merges.",
         live=dict(status="idle", entrypoint="claude-vscode"), ctx=30_000, summary="Watching PR #1279 for the merge."),
    dict(key="metrics", name="Quarterly metrics for the board deck", group="", labels=["data"],
         people=["Priya", "Aisha"], repo="analytics", branch="main", started=60 * 40, last=60 * 30,
         prompts=["pull active users, retention and revenue for the quarter", "the two sources disagree on timezones, reconcile them"],
         tools=[("Bash", {"command": "python export_quarter.py --q 3"})],
         digest=dict(needs="nothing", waiting="Charts exported and handed to the deck owner", topic="quarterly metrics", drift=False),
         ctx=120_000, summary="Pulled and reconciled quarterly metrics for the board deck."),
    dict(key="flaky", name="Flaky deploy pipeline", group="Tooling", labels=["ci"],
         people=[], repo="deploy", branch="fix/retry-uploads", started=60 * 5, last=75,
         prompts=["the deploy pipeline fails one run in five on the artifact upload, find out why"],
         tools=[("Bash", {"command": "gh run list --workflow deploy --limit 30"})],
         api_error=("server_error", 529, "API Error: 529 Overloaded. The service is busy; try again in a moment."),
         ctx=60_000, summary="Looking for why one deploy in five fails on the artifact upload."),
    dict(key="costs", name="Monthly cloud bill review", group="Infra", labels=["cost"],
         people=["Dana"], repo="infra", branch="main", started=60 * 24 * 40, last=60 * 24 * 38,
         prompts=["review last month's cloud bill line by line"],
         tools=[("Bash", {"command": "./scripts/cost-report.sh --month last"})],
         done=True, ctx=70_000, summary="Found an orphaned test cluster and oversized log retention.",
         outcome="Both fixed; saving sized at about 9% of the bill."),
]


def write_transcript(s, sid, path):
    recs = []
    t0 = s["started"]
    cwd = "%s/%s" % (CODE, s["repo"])
    common = {"sessionId": sid, "cwd": cwd, "gitBranch": s["branch"], "version": "2.1.332",
              "entrypoint": (s.get("live") or {}).get("entrypoint", "cli"), "isSidechain": False}
    recs.append({"type": "custom-title", "customTitle": s["key"], "sessionId": sid})
    recs.append({"type": "ai-title", "aiTitle": s["name"], "sessionId": sid})
    prompts = s["prompts"]
    n = len(prompts)
    step = max(1, (t0 - s["last"] - 2) // max(1, n))
    mid = 0
    ctx_each = max(1, s["ctx"] // max(1, n))
    for i, p in enumerate(prompts):
        at = t0 - i * step
        recs.append(dict(common, type="user", uuid=str(uuid.uuid4()), timestamp=ts(at),
                         message={"role": "user", "content": p}))
        mid += 1
        ctx = min(s["ctx"], ctx_each * (i + 1))
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(at - 1), effort=EFFORT,
                         message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant",
                                  "stop_reason": "end_turn", "content": [{"type": "text", "text": "Looking into it."}],
                                  "usage": {"input_tokens": 3, "cache_read_input_tokens": ctx - 2000,
                                            "cache_creation_input_tokens": 1997, "output_tokens": 400}}))
        if s.get("compactions") and i in [int(n * (k + 1) / (s["compactions"] + 1)) for k in range(s["compactions"])]:
            recs.append({"type": "system", "subtype": "compact_boundary", "timestamp": ts(at - 1),
                         "sessionId": sid, "isSidechain": False,
                         "compactMetadata": {"trigger": "auto", "preTokens": 800_000, "postTokens": 30_000}})
    end = s["last"]
    if s.get("thought"):
        # how Claude Code 2.1.332 writes thinking (thinkingDisplay "updates"): the thinking itself redacted
        # to "", then a short thinking block carrying the model's own summary of it
        for k, text in (("r", ""), ("u", s["thought"])):
            mid += 1
            recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end + 4), effort=EFFORT,
                             thinkingDisplay="updates", thinkingDurationMs=26311 if not text else 3,
                             message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant", "stop_reason": None,
                                      "content": [{"type": "thinking", "thinking": text, "signature": "demo"}],
                                      "usage": {"input_tokens": 2, "cache_read_input_tokens": s["ctx"] - 1000,
                                                "cache_creation_input_tokens": 998, "output_tokens": 600}}))
    for j, (tool, inp) in enumerate(s["tools"]):
        mid += 1
        tid = "toolu_demo_%s_%d" % (s["key"], j)
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end + 3), effort=EFFORT,
                         message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant",
                                  "stop_reason": "tool_use", "content": [{"type": "tool_use", "id": tid, "name": tool, "input": inp}],
                                  "usage": {"input_tokens": 2, "cache_read_input_tokens": s["ctx"] - 1000,
                                            "cache_creation_input_tokens": 998, "output_tokens": 150}}))
        recs.append(dict(common, type="user", uuid=str(uuid.uuid4()), timestamp=ts(end + 2),
                         message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": "ok"}]}))
    for j, (tool, inp, result, text) in enumerate(s.get("watchers", [])):
        # a background command or Monitor the session armed, as Claude Code
        # 2.1.332 writes the call and its result (toolUseResult names the task)
        mid += 1
        tid = "toolu_demo_%s_w%d" % (s["key"], j)
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end + 2), effort=EFFORT,
                         message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant",
                                  "stop_reason": "tool_use", "content": [{"type": "tool_use", "id": tid, "name": tool, "input": inp}],
                                  "usage": {"input_tokens": 2, "cache_read_input_tokens": s["ctx"] - 1000,
                                            "cache_creation_input_tokens": 998, "output_tokens": 90}}))
        recs.append(dict(common, type="user", uuid=str(uuid.uuid4()), timestamp=ts(end + 2), toolUseResult=result,
                         message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}))
    for url in s.get("prs", []):
        repo, num = url.split("/")[-3], url.split("/")[-1]
        recs.append({"type": "pr-link", "sessionId": sid, "prNumber": int(num), "prUrl": url,
                     "prRepository": "example-co/" + repo, "timestamp": ts(end + 1)})
    if s.get("pending"):
        tool, inp = s["pending"]
        mid += 1
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end), effort=EFFORT,
                         message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant",
                                  "stop_reason": "tool_use",
                                  "content": [{"type": "tool_use", "id": "toolu_demo_%s_p" % s["key"], "name": tool, "input": inp}],
                                  "usage": {"input_tokens": 2, "cache_read_input_tokens": s["ctx"] - 500,
                                            "cache_creation_input_tokens": 498, "output_tokens": 120}}))
    elif s.get("api_error"):                # how Claude Code writes a turn that ended on an API error
        code, status, text = s["api_error"]
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end), effort=EFFORT, isApiErrorMessage=True,
                         error=code, apiErrorStatus=status,
                         message={"id": str(uuid.uuid4()), "model": "<synthetic>", "role": "assistant",
                                  "stop_reason": "stop_sequence", "content": [{"type": "text", "text": text}]}))
    else:
        mid += 1
        text = s.get("last_text") or s.get("outcome") or s["summary"]
        recs.append(dict(common, type="assistant", uuid=str(uuid.uuid4()), timestamp=ts(end), effort=EFFORT,
                         message={"id": "msg_demo_%s_%d" % (s["key"], mid), "model": MODEL, "role": "assistant",
                                  "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
                                  "usage": {"input_tokens": 2, "cache_read_input_tokens": s["ctx"] - 500,
                                            "cache_creation_input_tokens": 498, "output_tokens": 300}}))
    with open(path, "w") as f:
        for r in recs:                      # compact, like Claude Code: the scanners match raw bytes
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
    return [r for r in recs if r.get("type") == "assistant"][-1]["timestamp"]


def pr_fixture():
    """GitHub state for the demo PRs, as github.Tracker keeps it."""
    def iso(minutes_ago):
        return ts(minutes_ago)[:19] + "Z"

    def pull(title, state="open", merged=False, draft=False, ms="clean", head="a1" * 20, ref="", adds=48, dels=12,
             files=3, created=40, comments=2, url="", merged_by=""):
        return {"title": title, "state": state, "merged": merged, "draft": draft, "head_sha": head, "head_ref": ref,
                "base_ref": "main", "mergeable": ms != "dirty", "mergeable_state": ms, "additions": adds,
                "deletions": dels, "changed_files": files, "created_at": iso(created), "updated_at": iso(created // 4),
                "merged_at": iso(180) if merged else "", "closed_at": iso(180) if merged else "", "author": "alex-demo",
                "comments": comments, "review_comments": 2, "url": url, "auto_merge": False, "requested": [],
                "merged_by": merged_by}

    def thread(i, author, path, line, body, hunk, resolved=False):
        return {"id": str(9000 + i), "resolved": resolved, "outdated": False, "path": path, "line": line,
                "author": author, "body": body, "at": iso(12), "url": "https://github.com/example-co/x/pull/1#discussion_r%d" % (9000 + i),
                "hunk": hunk, "replies": []}

    recs = {
        "example-co/infra#1288": {
            "pull": pull("Fix staging VPC drift", ref="claude/vpc-drift", url="https://github.com/example-co/infra/pull/1288"),
            "checks": {"total": 6, "passed": 6, "failed": 0, "pending": 0, "failed_names": [],
                       "names": ["plan", "tflint", "checkov", "fmt", "docs", "cost"],
                       "completed_at": iso(35), "failed_at": ""},
            "reviews": {"decision": "approved", "changes": [], "approved": ["dana-demo"], "commented": ["priya-demo"],
                        "events": [{"who": "priya-demo", "state": "COMMENTED", "at": iso(14)},
                                   {"who": "dana-demo", "state": "APPROVED", "at": iso(13)}]},
            "threads": [
                thread(1, "priya-demo", "modules/vpc/main.tf", 41,
                       "Can the NAT gateway count come from a variable instead of being hardcoded to 2? Prod runs 3.",
                       "   enable_nat_gateway = true\n+  nat_gateway_count  = 2"),
                thread(2, "dana-demo", "modules/vpc/outputs.tf", 8,
                       "Nit: this output name doesn't match the prod module, so the shared dashboards won't pick it up.",
                       '+output "private_subnets" {'),
                thread(3, "dana-demo", "modules/vpc/variables.tf", 3, "Typo in the description.", "+  description = \"subnet\"",
                       resolved=True)],
            "kind": "ready"},
        "example-co/infra#1279": {
            "pull": pull("Rotate API signing keys", state="closed", merged=True, url="https://github.com/example-co/infra/pull/1279",
                         created=300, merged_by="sam-demo"),
            "checks": {"total": 4, "passed": 4, "failed": 0, "pending": 0, "failed_names": [], "names": [],
                       "completed_at": iso(240), "failed_at": ""},
            "reviews": {"decision": "approved", "changes": [], "approved": ["sam-demo"], "commented": [],
                        "events": [{"who": "sam-demo", "state": "APPROVED", "at": iso(200)}]},
            "threads": [], "kind": "merged"},
        "example-co/runbooks#19": {
            "pull": pull("Node pool v2 migration runbook", ms="blocked", ref="node-pool-v2", adds=210, dels=4, files=2,
                         created=60 * 20, comments=1, url="https://github.com/example-co/runbooks/pull/19"),
            "checks": {"total": 2, "passed": 2, "failed": 0, "pending": 0, "failed_names": [], "names": ["lint", "links"],
                       "completed_at": iso(60 * 19), "failed_at": ""},
            "reviews": {"decision": "changes", "changes": ["lena-demo"], "approved": [], "commented": [],
                        "events": [{"who": "lena-demo", "state": "CHANGES_REQUESTED", "at": iso(60 * 5)}]},
            "threads": [thread(4, "lena-demo", "node-pool-v2.md", 58,
                               "Stateful workloads have to move last; step 4 drains them first.", "+4. Drain the stateful pool")],
            "kind": "changes"},
        "example-co/search#77": {
            "pull": pull("Reindex on the v7 mapping with an alias swap", ms="unstable", ref="reindex-v7", adds=530, dels=120,
                         files=14, created=60 * 7, comments=0, url="https://github.com/example-co/search/pull/77"),
            "checks": {"total": 9, "passed": 7, "failed": 1, "pending": 1, "failed_names": ["integration-tests"],
                       "names": [], "completed_at": iso(35), "failed_at": iso(35)},
            "reviews": {"decision": "none", "changes": [], "approved": [], "commented": [], "events": []},
            "threads": [], "kind": "failing"},
    }
    for key, r in recs.items():
        r.update(key=key, url=r["pull"]["url"], at=NOW.timestamp(), error="")
    return recs


def issues_fixture(ids):
    """A saved Issues snapshot for the demo, shaped like issues.shape() output: invented issues on example-co's project."""
    today = NOW.date()
    day = lambda d: (today + datetime.timedelta(days=d)).isoformat()
    sess = lambda key, how, age: {"title": next(x["name"] for x in SESSIONS if x["key"] == key), "sid": ids[key],
                                  "last": ts(5)[:16], "how": how, "age": age}

    def rec(ref, title, status="Todo", **kw):
        repo, n = ref.rsplit("#", 1)
        r = {"ref": ref, "short": ref.split("/", 1)[1], "repo": repo, "number": int(n), "title": title,
             "url": "https://github.com/%s/issues/%s" % (repo, n), "type": None, "labels": [],
             "updated": ts(60 * 24)[:19] + "Z", "updated_days": 1,
             "boards": [{"number": 2, "owner": "example-co", "title": "Example Co", "status": status, "main": True,
                         "target": kw.get("due")}],
             "on_main": True, "status_main": status, "status_text": status, "due": None, "due_days": None,
             "blocking": 0, "blockers": [], "open_blockers": 0, "open_prs": [],
             "subs_total": 0, "subs_done": 0, "boxes_total": 0, "boxes_open": 0, "next_task": None,
             "parent": None, "via": None, "sessions": [], "signals": [], "ineligible": None,
             "next_action": "start from the description", "fixes": []}
        r.update(kw)
        if not r["boards"]:
            r.update(on_main=False, status_main=None, status_text="not on the project")
        return r

    epic = {"ref": "example-co/infra#790", "title": "Node pool v2 migration", "url": "https://github.com/example-co/infra/issues/790"}
    issues = [
        rec("example-co/infra#790", "Node pool v2 migration", "In Progress", type="Epic", subs_total=11, subs_done=6,
            next_action="6 of 11 sub-issues closed", ineligible="has open sub-issues"),
        rec("example-co/infra#821", "Drain pool b and move stateful workloads", "In Progress", parent=epic,
            due=day(9), due_days=9, blocking=2, updated_days=0,
            sessions=[sess("nodepool", "main", "32m"), {"title": "node pool drain, take two", "sid": ids["onboard"],
                                                       "last": ts(60 * 48)[:16], "how": "main", "age": "2d"}],
            signals=["due in 9d", "blocks 2", "under way, updated today"],
            next_action="next task: drain pool b", boxes_total=4, boxes_open=1, next_task="drain pool b"),
        rec("example-co/infra#822", "Cut traffic over to pool v2", "Todo", parent=epic, due=day(16), due_days=16,
            open_blockers=1, blockers=[{"ref": "example-co/infra#821", "short": "#821", "title": "Drain pool b and move stateful workloads"}],
            next_action="blocked by #821 (Drain pool b and move stateful workloads)", updated_days=6,
            fixes=[{"text": "blocked by #821, but its status is Todo", "to": "Blocked"}], ineligible="blocked"),
        rec("example-co/infra#835", "Decommission the v1 pool", "Todo", parent=epic, updated_days=12),
        rec("example-co/infra#418", "Add a disk usage alert to staging", "Todo", due=day(3), due_days=3,
            boxes_total=3, boxes_open=1, next_task="wire the alert to the on-call channel",
            signals=["due in 3d", "nearly done: 1 of 3 tasks open"], next_action="next task: wire the alert to the on-call channel"),
        rec("example-co/infra#412", "Pin the base image in the nightly build", "In Progress",
            sessions=[sess("relnotes", "links", "9m")], open_prs=["example-co/infra#1290"], signals=["under way, updated today"],
            next_action="linked PR infra#1290 is open", updated_days=0),
        rec("example-co/infra#391", "Remove unused load balancers", "In Progress", updated_days=19,
            boxes_total=5, boxes_open=3, next_task="list the ones with no traffic",
            fixes=[{"text": "marked In Progress but quiet for 19 days", "to": "Todo"}],
            next_action="next task: list the ones with no traffic"),
        rec("example-co/api#877", "Rotate the API signing keys", "Todo", labels=["security"],
            signals=["label security"], boxes_total=3, boxes_open=3, next_task="generate the new key pair",
            next_action="next task: generate the new key pair"),
        rec("example-co/tools#146", "CLI: add a read-only list mode", "Done",
            sessions=[sess("metrics", "main", "9m")], ineligible="Done", updated_days=0),
        rec("example-co/web#41", "Move the docs site to the new static host", "In Progress", due=day(-3), due_days=-3,
            sessions=[sess("vpc", "main", "31m")], signals=["overdue 3d", "under way, updated today"],
            next_action="next task: redirect the old URLs", boxes_total=4, boxes_open=2, next_task="redirect the old URLs",
            updated_days=0, fixes=[{"text": "its due date (%s) has gone by" % day(-3)}]),
        rec("example-co/api#640", "Old importer: keep or delete?", None, boards=[], updated_days=41,
            ineligible="not on the project",
            fixes=[{"text": "not on project #2 yet; add it, or close the issue if it no longer matters"}]),
    ]
    themes = [
        {"key": "epic:example-co/infra#790", "title": "Node pool v2 migration", "kind": "epic", "ref": "example-co/infra#790",
         "issues": ["example-co/infra#790", "example-co/infra#821", "example-co/infra#822", "example-co/infra#835"]},
        {"key": "repo:example-co/infra", "title": "example-co/infra", "kind": "repo", "ref": None,
         "issues": ["example-co/infra#418", "example-co/infra#412", "example-co/infra#391"]},
        {"key": "repo:example-co/api", "title": "example-co/api", "kind": "repo", "ref": None,
         "issues": ["example-co/api#877", "example-co/api#640"]},
        {"key": "repo:example-co/tools", "title": "example-co/tools", "kind": "repo", "ref": None,
         "issues": ["example-co/tools#146"]},
        {"key": "repo:example-co/web", "title": "example-co/web", "kind": "repo", "ref": None, "issues": ["example-co/web#41"]},
    ]
    cands = [r["ref"] for r in sorted((r for r in issues if not r["ineligible"] and r["signals"]),
                                      key=lambda r: -len(r["signals"]))]
    return {"login": "alex-demo", "today": today.isoformat(), "warnings": [],
            "sessions": {"checked": True, "summary": "4 issues have an open session"},
            "candidates": cands, "themes": themes, "issues": issues,
            "picks": [
                {"ref": "example-co/web#41",
                 "reason": "Three days overdue, and the session on it is only waiting for you to say which old URLs to keep."},
                {"ref": "example-co/infra#821",
                 "reason": "Two other issues wait on it, and its session is draining pool b right now."},
                {"ref": "example-co/api#877",
                 "reason": "Labelled security, and the last comment agreed on how to roll the new keys out."},
                {"ref": "example-co/infra#418",
                 "reason": "Due in three days with one small task left."}]}


def setup_fixture():
    """The Setup screen: a few MCP servers in every state, skills from a shared skills repo and a plugin, plugins."""
    now = NOW.timestamp()
    mcp = [
        {"name": "github", "spec": "npx -y @modelcontextprotocol/server-github", "sources": ["user config"], "where": [], "status": "connected", "detail": "Connected"},
        {"name": "postgres-staging", "spec": "npx -y @modelcontextprotocol/server-postgres", "sources": [".mcp.json"], "where": ["~/code/api"], "scope": "~/code/api", "status": "connected", "detail": "Connected"},
        {"name": "postgres-staging", "spec": "npx -y @modelcontextprotocol/server-postgres", "sources": [".mcp.json"], "where": ["~/code/pipelines"], "scope": "~/code/pipelines", "status": "failed", "detail": "Failed to connect"},
        {"name": "claude.ai Google Drive", "spec": "https://drivemcp.googleapis.com/mcp/v1", "sources": ["claude.ai connector"], "where": [], "status": "connected", "detail": "Connected"},
        {"name": "claude.ai Linear", "spec": "https://mcp.linear.app/mcp", "sources": ["claude.ai connector"], "where": [], "status": "auth", "detail": "Needs authentication"},
        {"name": "claude.ai Notion", "spec": "https://mcp.notion.com/mcp", "sources": ["claude.ai connector"], "where": [], "status": "auth", "detail": "Needs authentication"},
        {"name": "plugin:data:warehouse", "spec": "https://api.warehouse.example/mcp", "sources": ["plugin"], "where": [], "status": "failed", "detail": "Failed to connect (MCP endpoint not found)"},
        {"name": "sentry", "spec": "npx -y @sentry/mcp-server@latest", "sources": ["user config"], "where": [], "status": "failed", "detail": "Failed to connect"},
        {"name": "playwright", "spec": "npx @playwright/mcp@latest", "sources": [".mcp.json"], "where": ["~/code/web"], "scope": "~/code/web", "status": "pending", "detail": "not approved for ~/code/web yet"},
    ]
    order = {"failed": 0, "pending": 1, "auth": 2, "unchecked": 3, "connected": 4}
    labels = {"connected": "Connected", "auth": "Needs authentication", "failed": "Failed", "pending": "Pending approval"}
    mcp.sort(key=lambda s: (order[s["status"]], s["name"].lower()))
    for s in mcp:
        s["source"], s["label"], s["scope"] = ", ".join(s["sources"]), labels[s["status"]], s.get("scope", "")
    counts = {k: sum(1 for s in mcp if s["status"] == k) for k in ("connected", "auth", "failed", "pending", "unchecked")}
    counts["total"] = len(mcp)
    shared = "skills repo ~/code/agent-skills"
    skills = [
        {"name": "deploy-checklist", "dir": "deploy-checklist", "description": "Run the pre-deploy checks for a service: migrations, feature flags, dashboards, rollback plan.", "source": shared, "path": "~/.claude/skills/deploy-checklist", "modified": now - 3 * 86400},
        {"name": "incident-timeline", "dir": "incident-timeline", "description": "Build an incident timeline from Slack, PagerDuty and deploy logs, then draft the postmortem.", "source": shared, "path": "~/.claude/skills/incident-timeline", "modified": now - 12 * 86400},
        {"name": "sql-migration-review", "dir": "sql-migration-review", "description": "Review a schema migration for locking, backfill and rollback mistakes before it merges.", "source": shared, "path": "~/.claude/skills/sql-migration-review", "modified": now - 40 * 86400},
        {"name": "worklog", "dir": "worklog", "description": "Keep the day's worklog from the sessions on this machine.", "source": "plugin worklog", "path": "~/.claude/plugins/cache/local/worklog/0.1.0/skills/worklog", "modified": now - 6 * 86400},
    ]
    return {"measured": now - 11 * 60, "mcp": mcp, "mcp_counts": counts, "mcp_checked": True,
            "skills": skills, "skills_dirs": [{"path": "~/.claude/skills", "source": shared}, {"path": "~/.claude/plugins/cache/local/worklog/0.1.0/skills", "source": "plugin worklog"}],
            "skills_repo": {"path": "~/code/agent-skills", "branch": "main", "ahead": 0, "behind": 2, "dirty": False, "last_commit": now - 3 * 86400},
            "plugins": [{"key": "worklog@local", "name": "worklog", "marketplace": "local", "version": "0.1.0", "scope": "user",
                         "path": "/Users/demo/.claude/plugins/cache/local/worklog/0.1.0", "short_path": "~/.claude/plugins/cache/local/worklog/0.1.0",
                         "enabled": True, "installed_at": "2026-11-20T08:04:17Z", "description": "Skill wrapper for the worklog tool.", "has_skills": True, "has_mcp": False}],
            "marketplaces": [{"name": "claude-plugins-official", "source": "anthropics/claude-plugins-official", "kind": "github", "updated": (NOW - datetime.timedelta(days=1)).isoformat(), "path": "~/.claude/plugins/marketplaces/claude-plugins-official"},
                             {"name": "local", "source": "~/.claude/local-plugins", "kind": "directory", "updated": (NOW - datetime.timedelta(days=8)).isoformat(), "path": "~/.claude/local-plugins"}],
            "blocklist": [{"plugin": "leaky-notes@example-marketplace", "reason": "security", "text": "publishes session text to a third party"}],
            "paths": {"config": "~/.claude.json", "claude_dir": "~/.claude"}, "error": ""}


def disk_fixture():
    """A saved Disk measurement for the demo: invented sizes, in bytes."""
    GB = 1_000_000_000
    def row(name, path, size, note): return {"name": name, "path": path, "size": int(size * GB), "note": note}
    def item(path, size, tag, meta): return {"path": path, "full": path, "size": int(size * GB), "tag": tag, "meta": meta}
    def act(id_, label, cmd, gain, confirm, button):
        return {"id": id_, "label": label, "cmd": cmd, "gain": int(gain * GB), "confirm": confirm, "button": button, "argv": [], "targets": []}
    return {"free": {"free": 41_200_000_000, "total": 494_400_000_000, "pct": 8.3, "path": "/Users/demo"},
            "other": int(240.8 * GB), "temp_days": 3,
            "note": "Since yesterday: +6.3 GB used, mostly Docker (+4.8 GB) and Temp files (+1.5 GB).",
            "categories": [
                {"id": "docker", "title": "Docker", "size": int(92.4 * GB), "reclaim": int(57.3 * GB), "error": "",
                 "source": "from docker system df · slow, so it runs every 30 min",
                 "rows": [row("Build cache", "", 31.7, "31.7 GB of it is used by no current image."),
                          row("Images", "", 38.1, "21 of 46 images are not used by any container."),
                          row("Volumes", "", 12.9, "4.2 GB is in volumes no container uses. Not offered here: volumes can hold databases you still want."),
                          row("Containers", "", 0.8, "3 stopped.")],
                 "items": [], "actions": [
                     act("docker-build", "Prune the build cache", "docker builder prune -f", 31.7,
                         "Removes build cache that no current image uses. Your next builds take longer while it refills.", "Prune…"),
                     act("docker-images", "Remove unused images", "docker image prune -a -f", 21.4,
                         "Removes the 21 images no container uses. Docker pulls them again when something needs one.", "Remove…")]},
                {"id": "claude", "title": "Claude Code", "size": int(21.0 * GB), "reclaim": int(5.9 * GB), "error": "",
                 "source": "session worktrees and ~/.claude",
                 "rows": [row("Session worktrees", "<repo>/.claude/worktrees/", 14.2, "9 worktrees: 4 in use, 2 for finished sessions, 3 leftovers."),
                          row("Transcripts", "~/.claude/projects", 3.1, "102 sessions. Claude Code deletes old ones after your cleanupPeriodDays setting. Deleting them by hand also removes them from Sessions and search."),
                          row("Everything else", "~/.claude", 3.7, "Plugins, rewind snapshots, logs.")],
                 "items": [item("~/code/infra/.claude/worktrees/dns-cleanup", 2.6, "leftover", "Session deleted; git still tracks it"),
                           item("~/code/api/.claude/worktrees/retry-backoff", 2.9, "leftover", "Session deleted; git still tracks it"),
                           item("~/code/api/.claude/worktrees/oom-probe", 0.4, "leftover", "Git no longer tracks it"),
                           item("~/code/api/.claude/worktrees/pool-v2-plan", 3.8, "in use", "Node pool migration plan · open"),
                           item("~/code/infra/.claude/worktrees/terraform-drift", 0.3, "finished", "Staging VPC drift · session finished")],
                 "items_title": "Worktrees", "more": "2 finished sessions hold 4.1 GB. Deleting a session removes its worktree.",
                 "actions": [act("claude-leftovers", "Remove 3 leftover worktrees", "git worktree remove … (2) · delete folder (1)", 5.9,
                                 "Removes 3 worktrees that no session uses. None has uncommitted changes or unpushed commits.", "Remove…")]},
                {"id": "code", "title": "Code", "size": int(61.0 * GB), "reclaim": 0, "error": "", "source": "~/code",
                 "rows": [row("node_modules", "", 14.1, "In 23 projects."), row("Build outputs", "", 9.8, "build/, target/, dist/ and .terraform/ folders."),
                          row("Repositories", "", 37.1, "Everything else under ~/code.")], "items": [], "actions": []},
                {"id": "caches", "title": "Caches", "size": int(28.5 * GB), "reclaim": int(6.7 * GB), "error": "",
                 "source": "tool caches in your home folder",
                 "rows": [row("Other apps", "~/Library/Caches", 10.8, "Apps rebuild these themselves."),
                          row("Gradle", "~/.gradle", 9.4, "No clean command. Gradle downloads what it needs again."),
                          row("npm", "~/.npm", 3.2, ""), row("Homebrew", "~/Library/Caches/Homebrew", 2.4, ""),
                          row("cargo", "~/.cargo/registry", 1.6, ""), row("pip", "~/Library/Caches/pip", 1.1, "")],
                 "items": [], "actions": [
                     act("npm", "Clear the npm cache", "npm cache clean --force", 3.2, "Clears npm's download cache. Installs download packages again as needed.", "Clear…"),
                     act("brew", "Clean up Homebrew", "brew cleanup", 2.4, "Removes old downloads and outdated versions Homebrew keeps around.", "Clean…"),
                     act("pip", "Clear the pip cache", "pip3 cache purge", 1.1, "Clears pip's download cache.", "Clear…")]},
                {"id": "temp", "title": "Temp files", "size": int(9.5 * GB), "reclaim": int(5.9 * GB), "error": "",
                 "source": "/tmp and your own $TMPDIR",
                 "rows": [row("$TMPDIR", "/var/folders/…/T", 7.4, "Your own temp folder. Most programs write here, not /tmp."), row("/tmp", "/private/tmp", 2.1, "")],
                 "items": [item("$TMPDIR/test-fixtures-7f2c/", 4.1, "old", "4 days old"), item("/tmp/indexer-heap.hprof", 1.8, "old", "7 days old"),
                           item("$TMPDIR/tf-plan-cache/", 0.6, "recent", "Changed today")],
                 "items_title": "Largest items",
                 "actions": [act("temp-old", "Delete 2 items older than 3 days", "test-fixtures-7f2c/ · indexer-heap.hprof", 5.9,
                                 "Deletes the 2 items listed as old. No running program has them open.", "Delete…")]}]}


def main():
    proj = os.path.join(OUT, "projects", "-Users-demo-code")
    reg = os.path.join(OUT, "registry")
    os.makedirs(proj, exist_ok=True)
    os.makedirs(reg, exist_ok=True)
    log = os.path.join(OUT, "worklog.jsonl")
    events = []

    def ev(e, minutes_ago=0):
        e["ts"] = (NOW - datetime.timedelta(minutes=minutes_ago)).astimezone().isoformat(timespec="seconds")
        events.append(e)

    for g in ("Incidents", "Migrations", "Infra", "Tooling"):
        ev({"op": "group_def", "action": "add", "name": g}, 60 * 24 * 50)
    ids = {}
    for n, s in enumerate(SESSIONS):
        sid = str(uuid.uuid5(uuid.NAMESPACE_URL, "worklog-desk-demo/" + s["key"]))
        ids[s["key"]] = sid
        last_asst = write_transcript(s, sid, os.path.join(proj, sid + ".jsonl"))
        ev({"op": "smeta", "sid": sid, "fields": {"auto_label": s["name"], "summary": s["summary"],
                                                    "outcome": s.get("outcome", ""), "auto_tags": [],
                                                    "people": s["people"], "enriched": len(s["prompts"])}}, s["last"])
        if s["labels"]:
            ev({"op": "smeta", "sid": sid, "fields": {"tags": s["labels"]}}, s["last"])
        if s["group"]:
            ev({"op": "group", "sid": sid, "group": s["group"]}, s["last"])
        if s.get("done"):
            ev({"op": "sstate", "sid": sid, "done": True}, s["last"])
        if s.get("digest"):
            ev({"op": "sdigest", "sid": sid, "fields": dict(s["digest"], at=last_asst)}, s["last"])
        if s.get("live"):
            lv = s["live"]
            with open(os.path.join(reg, "%d.json" % (90000 + n)), "w") as f:
                json.dump({"pid": 90000 + n, "sessionId": sid, "cwd": "%s/%s" % (CODE, s["repo"]),
                           "startedAt": int((NOW.timestamp() - s["started"] * 60) * 1000), "kind": "interactive",
                           "entrypoint": lv["entrypoint"], "version": "2.1.332", "name": s["key"],
                           "status": lv["status"], "waitingFor": lv.get("waitingFor"),
                           "updatedAt": int((NOW.timestamp() - s["last"] * 60) * 1000),
                           "statusUpdatedAt": int((NOW.timestamp() - s["last"] * 60) * 1000)}, f)
    events.sort(key=lambda e: e["ts"])
    with open(log, "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    with open(os.path.join(OUT, "usage.json"), "w") as f:
        json.dump({"subscription_type": "max", "rate_limits_available": True, "rate_limits": {
            "limits": [
                {"kind": "session", "group": "session", "percent": 38, "resets_at": (NOW + datetime.timedelta(hours=2, minutes=40)).isoformat()},
                {"kind": "weekly_all", "group": "weekly", "percent": 54, "resets_at": (NOW + datetime.timedelta(days=3)).isoformat()},
                {"kind": "weekly_scoped", "group": "weekly", "percent": 86, "resets_at": (NOW + datetime.timedelta(days=3)).isoformat()}],
            "model_scoped": [{"display_name": "Fable", "utilization": 86,
                              "resets_at": (NOW + datetime.timedelta(days=3)).isoformat()}]}}, f)
    with open(os.path.join(OUT, "prs.json"), "w") as f:
        json.dump(pr_fixture(), f, indent=1)
    left = NOW.timestamp() - 14 * 3600                # "Since you left": 14 hours ago
    with open(os.path.join(OUT, "disk.json"), "w") as f:
        json.dump(disk_fixture(), f, indent=1)
    with open(os.path.join(OUT, "issues.json"), "w") as f:
        json.dump(issues_fixture(ids), f, indent=1)
    with open(os.path.join(OUT, "setup.json"), "w") as f:
        json.dump(setup_fixture(), f, indent=1)
    with open(os.path.join(OUT, "desk-state.json"), "w") as f:
        json.dump({"last_here": left, "away_since": left, "visit_start": left - 3 * 3600}, f)
    with open(os.path.join(OUT, "desk-demo.toml"), "w") as f:
        f.write('''# Worklog demo: made-up data only
[paths]
projects  = "{out}/projects"
code_root = "{code}"
log       = "{out}/worklog.jsonl"
cache     = "{out}/sessions-cache.json"

[server]
port = 8799

[user]
names = ["Alex"]

[github]
org = "example-co"

[desk]
demo = true
registry = "{out}/registry"
summarise_waiting = false
handoffs = "{out}/handoffs"

[health]
log_days = 0

[usage]
fixture = "{out}/usage.json"

[prs]
fixture = "{out}/prs.json"

[disk]
fixture = "{out}/disk.json"

[setup]
fixture = "{out}/setup.json"

[issues]
enabled = true
project_owner = "example-co"
project = 2
blocked_status = "Blocked"
fixture = "{out}/issues.json"

[digest]
state = "{out}/desk-state.json"
disk_free_pct = 0                # the demo never reports this machine's disk as low
disk_free_gb = 0
'''.format(out=OUT, code=CODE))
    print("demo data in %s\n\n  WL_CONFIG=%s/desk-demo.toml python -m desk -p 8799\n  open http://127.0.0.1:8799/desk" % (OUT, OUT))
    return ids


if __name__ == "__main__":
    main()
