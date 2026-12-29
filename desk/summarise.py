#!/usr/bin/env python3
"""The two summarisers, both one headless `claude -p` call per session with a
JSON schema, no tools, no MCP, no settings, no transcript left behind:

Catalog summaries (summary, outcome, auto tags, people -> `smeta`), from the
whole session, once and again when it has grown by a quarter. As a command:

    python -m desk.summarise                 # every session that needs it, 6 at a time
    python -m desk.summarise --limit 20      # first 20 of those (newest first)
    python -m desk.summarise cache-fix 3c9e  # just these (name, uuid, or prefix)
    python -m desk.summarise --force ...     # redo even if already summarised
    python -m desk.summarise --dry-run       # print the digest it would send, no call

With [enrich] auto the server runs it in the background (CatalogRunner,
schedule_catalog) from the desk's poll. The user's own label/tags/note are
never touched.

Where each open session stands (waiting / needs / topic / drift -> `sdigest`),
from the end of the session, when its last reply changes and it is not working
([desk] summarise_waiting; schedule, status). Without an answer yet the desk
falls back to a heuristic over the last reply.
"""
import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import catalog
from . import config
from . import log
from .config import CFG, HERE

SCRATCH = os.path.join(os.environ.get("TMPDIR", "/tmp"), "worklog-enrich")
os.makedirs(SCRATCH, exist_ok=True)
MCP_NONE = os.path.join(SCRATCH, "no-mcp.json")
with open(MCP_NONE, "w") as _f:
    _f.write('{"mcpServers":{}}')


def run_claude(text, model, schema, system, budget, timeout=180):
    """One headless call: (parsed JSON body, cost in USD). Without the MCP
    connectors, settings and CLAUDE.md the system prompt is a few hundred
    tokens instead of 100K, so a call costs about a cent."""
    cmd = ["claude", "-p", "--no-session-persistence", "--tools", "", "--no-chrome",
           "--strict-mcp-config", "--mcp-config", MCP_NONE, "--setting-sources", "project",
           "--model", model, "--output-format", "json", "--json-schema", schema,
           "--system-prompt", system, "--max-budget-usd", str(budget)]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE_CODE_", "CURSOR_", "VSCODE_")) and k != "CLAUDECODE"}
    r = subprocess.run(cmd, input=text, capture_output=True, text=True, env=env, timeout=timeout, cwd=SCRATCH)
    try:
        env_ = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    if env_.get("is_error") or r.returncode != 0:
        raise RuntimeError(str(env_.get("result") or r.stderr)[:300])
    body = env_.get("structured_output") or env_.get("result")
    if isinstance(body, str):
        body = json.loads(body)
    return body, float(env_.get("total_cost_usd") or 0)


# ================================================================ catalog summaries

TAGS = list(CFG["enrich"]["tags"])
_SELF = ", ".join(sorted(CFG["user"]["names"]))

CATALOG_SYSTEM = """You write terse catalog entries for a software engineer's past Claude Code sessions.
You are given a digest of one session: what the user typed (in order, sampled), the final reply,
pull requests, repos and ticket ids. Produce:
- title: a label of 3 to 7 plain words, the way a good ticket is titled: the subject and the
  problem or goal (e.g. "Flaky login test on slow CI", "Dark mode for the settings page").
  Use the session name as a hint when it has one. No filler like "session", "investigation",
  "work on".
- summary: 2-3 sentences, past tense, specific. What was investigated or built, for whom, and the key
  finding or change. Name systems, repos and numbers from the digest. No preamble, no "the user".
- outcome: one sentence on how it ended: what shipped (PR numbers), what was decided, or what is still open.
- tags: 1 to 4 from this list only: %s
- people: first names of colleagues mentioned as people the user works with. Never list the user
  themselves%s. Not vendors, not article authors, not product names. Empty list if none.
Output JSON only.""" % (", ".join(TAGS), (" (known as %s)" % _SELF) if _SELF else "")

CATALOG_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "summary": {"type": "string"},
        "outcome": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "people": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "summary", "outcome", "tags", "people"],
})

_print_lock = threading.Lock()


def sample(prompts, n_head=15, n_mid=10, n_tail=15):
    if len(prompts) <= n_head + n_mid + n_tail:
        return prompts
    mid = prompts[n_head:-n_tail]
    step = max(1, len(mid) // n_mid)
    return prompts[:n_head] + mid[::step][:n_mid] + prompts[-n_tail:]


def catalog_digest(e, m):
    out = []
    if m.get("label"):
        out.append("Label the user gave this session: %s" % m["label"])
    if e.get("titles"):
        out.append("Session name(s): %s" % " -> ".join(e["titles"]))
    if e.get("ai_title"):
        out.append("Auto title: %s" % e["ai_title"])
    out.append("Project dir: %s   Active: %s to %s over %d day(s), %d prompts" % (
        catalog.project_of(e), e.get("created", "")[:10], e.get("last", "")[:10],
        len(e.get("days", [])), e.get("n_prompts", 0)))
    if e.get("repos"):
        out.append("Repos edited: %s" % ", ".join(sorted(e["repos"], key=lambda k: -e["repos"][k])))
    if e.get("prs"):
        out.append("Pull requests: %s" % ", ".join(e["prs"][:12]))
    if e.get("issues"):
        out.append("Tickets mentioned: %s" % ", ".join(e["issues"][:12]))
    if e.get("summary"):
        out.append("Compaction summary written mid-session: %s" % e["summary"][:800])
    out.append("\nWhat the user typed (sampled, in order):")
    for i, p in enumerate(sample(e.get("prompts", []))):
        out.append("- %s" % p[:300].replace("\n", " "))
    if e.get("last_reply"):
        out.append("\nFinal reply from Claude:\n%s" % e["last_reply"][:900])
    return "\n".join(out)


def catalog_ask(text):
    return run_claude(text, CFG["enrich"]["model"], CATALOG_SCHEMA, CATALOG_SYSTEM, CFG["enrich"]["max_budget_usd"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("keys", nargs="*", help="session names, uuids or prefixes; default: all that need it")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=CFG["enrich"]["workers"])
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--all", action="store_true", help="include tiny sessions")
    ap.add_argument("--unlabelled", action="store_true", help="only sessions with no label of yours")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    cat = catalog.scan()
    meta = log.session_meta()
    if a.keys:
        todo = []
        for k in a.keys:
            hits = catalog.resolve(cat, k)
            if not hits:
                sys.exit("no session matching %r" % k)
            todo += hits
    else:
        todo = [e for e in cat.values()
                if a.force or catalog.needs_summary(e, meta.get(e["sid"], {}))
                or (a.all and not meta.get(e["sid"], {}).get("enriched"))]
    if a.unlabelled:
        todo = [e for e in todo if not meta.get(e["sid"], {}).get("label")]
    todo.sort(key=lambda e: e.get("last", ""), reverse=True)
    if a.limit:
        todo = todo[:a.limit]
    print("%d session(s) to summarise" % len(todo), file=sys.stderr)
    if a.dry_run:
        for e in todo:
            print("=" * 70, e["sid"], catalog.title_of(e))
            print(catalog_digest(e, meta.get(e["sid"], {})))
        return

    total = [0.0]

    def one(e):
        m = meta.get(e["sid"], {})
        body, cost = catalog_ask(catalog_digest(e, m))
        tags = [t for t in body.get("tags", []) if t in TAGS][:4]
        fields = {"auto_label": body.get("title", "").strip()[:80],
                  "summary": body.get("summary", "").strip(), "outcome": body.get("outcome", "").strip(),
                  "auto_tags": tags, "people": [p.strip() for p in body.get("people", []) if p.strip()][:8],
                  "enriched": e.get("n_prompts", 0)}
        log.append({"op": "smeta", "sid": e["sid"], "fields": fields})
        with _print_lock:
            total[0] += cost
            print("%s  %-28s $%.3f  %s" % (e["sid"][:8], (m.get("label") or catalog.title_of(e))[:28],
                                            cost, fields["summary"][:90]))
        return e["sid"]

    failed = 0
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(one, e): e for e in todo}
        for f in as_completed(futs):
            try:
                f.result()
            except Exception as exc:
                failed += 1
                e = futs[f]
                with _print_lock:
                    print("FAILED %s %s: %s" % (e["sid"][:8], catalog.title_of(e), exc), file=sys.stderr)
    print("done: %d ok, %d failed, $%.2f" % (len(todo) - failed, failed, total[0]), file=sys.stderr)


class CatalogRunner:
    """Runs the catalog summariser (`python -m desk.summarise`) as a subprocess, one at a time, so summaries keep up with
    the transcripts on disk without anyone remembering to run the script."""
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.args = []
        self.last = 0.0
        self.error = ""

    def running(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return True
            if self.proc:
                if self.proc.returncode:
                    self.error = "the catalog summariser exited %d" % self.proc.returncode
                self.proc = None
            return False

    def start(self, sids=()):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return False
            self.args = list(sids)
            self.error = ""
            self.last = time.time()
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "desk.summarise"] + self.args,
                stdout=open(os.path.join(HERE, "enrich.log"), "a"), stderr=subprocess.STDOUT,
                cwd=HERE)
            return True


RUNNER = CatalogRunner()


def schedule_catalog(cat, meta, scanning):
    """Catalog summaries, auto labels and people with [enrich] auto: called
    from the desk's poll, so
    they keep coming now that the catalog page is gone. Returns (stale
    count, enriching)."""
    stale = [e for e in cat.values() if catalog.needs_summary(e, meta.get(e["sid"], {}))]
    fresh = [e["sid"] for e in stale if not meta.get(e["sid"], {}).get("enriched")]
    enriching = RUNNER.running()
    # auto mode: a never-summarised session is done as soon as it is seen;
    # grown ones wait ten minutes between runs so a session being typed into
    # right now is not re-summarised on every poll
    if CFG["enrich"]["auto"] and stale and not enriching and not scanning:
        if fresh:
            enriching = RUNNER.start(fresh)
        elif time.time() - RUNNER.last > 600:
            enriching = RUNNER.start()
    return len(stale), enriching


# ================================================================ where each open session stands

WAITING_SYSTEM = """You read the end of a Claude Code session and say where it stands, for the engineer who owns it.
You get the session's name, its original purpose, its first prompts, its latest prompts and Claude's last reply.
Produce:
- waiting: one line, at most 90 characters, for a list row: what the session is waiting for or where it
  stopped. Concrete: name the decision, PR, person, command or date. No preamble like "The session" or "Claude".
- needs: who has to act next. "you": the engineer must answer, decide, approve or do something.
  "review": a pull request is open and waiting for review or merge. "others": it waits on another person,
  a scheduled or background run, CI, or a date. "nothing": the work is finished.
- topic: 3 to 8 words naming what the latest prompts are about.
- drift: true only if the latest prompts are about a clearly different task than the original purpose,
  not a later step of the same work.
Output JSON only."""

WAITING_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "waiting": {"type": "string"},
        "needs": {"type": "string", "enum": ["you", "review", "others", "nothing"]},
        "topic": {"type": "string"},
        "drift": {"type": "boolean"},
    },
    "required": ["waiting", "needs", "topic", "drift"],
})

LOG = config.path("desk-enrich.log")           # at the repo root, where it has always been

_q = queue.Queue()
_lock = threading.Lock()
RETRY_AFTER = 30 * 60   # a summary that failed for one turn waits this long; a newer turn retries at once
_state = {"queued": set(), "failures": {}, "thread": None, "spent": 0.0, "done": 0, "failed": 0, "last_error": "",
          "ok_at": 0.0, "failed_at": 0.0}


def digest_text(row, d):
    """The prompt for one session. row: catalog row; d: scan entry."""
    out = ["Session name: %s" % (row.get("label") or row.get("auto_label") or row.get("title")
                                  or row.get("ai_title") or "(none)")]
    purpose = row.get("summary_ai") or row.get("first_prompt") or ""
    out.append("Original purpose: %s" % purpose[:600].replace("\n", " "))
    first = (row.get("_prompts") or [])[:3]
    if first:
        out.append("\nFirst prompts:")
        out += ["- %s" % p[:300].replace("\n", " ") for p in first]
    recent = (d.get("recent_prompts") or [])[-6:]
    if recent:
        out.append("\nLatest prompts (oldest first):")
        out += ["- %s" % p[:300].replace("\n", " ") for p in recent]
    prs = [p["url"] for p in d.get("prs") or []][-5:]
    if prs:
        out.append("\nPull requests it opened: %s" % ", ".join(prs))
    if d.get("pending"):
        out.append("\nA tool call is waiting: %s %s" % (d["pending"].get("tool"), d["pending"].get("text", "")))
    out.append("\nClaude's last reply:\n%s" % (d.get("last_text") or "")[-1500:])
    return "\n".join(out)


def waiting_ask(text):
    cfg = config.get("desk")
    return run_claude(text, cfg.get("summary_model") or "haiku", WAITING_SCHEMA, WAITING_SYSTEM, 0.25)


def _worker():
    while True:
        sid, at, text = _q.get()
        try:
            body, cost = waiting_ask(text)
            needs = body.get("needs") if body.get("needs") in ("you", "review", "others", "nothing") else ""
            log.set_digest(sid, {"waiting": (body.get("waiting") or "").strip()[:140], "needs": needs,
                                       "topic": (body.get("topic") or "").strip()[:80],
                                       "drift": bool(body.get("drift")), "at": at})
            with _lock:
                _state["failures"].pop(sid, None)
                _state["spent"] += cost
                _state["done"] += 1
                _state["ok_at"] = time.time()
            _log("%s ok $%.4f %s" % (sid[:8], cost, needs))
        except Exception as ex:                    # one failure must not stop the queue
            with _lock:
                _state["failures"][sid] = (at, time.time())
                _state["failed"] += 1
                _state["last_error"] = str(ex)[:200]
                _state["failed_at"] = time.time()
            _log("%s FAILED %s" % (sid[:8], ex))
        finally:
            with _lock:
                _state["queued"].discard(sid)
            _q.task_done()


def _log(line):
    try:
        with open(LOG, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), line))
    except OSError:
        pass


def schedule(items):
    """items: [(sid, at, text)] of sessions whose digest is stale. Queued once each."""
    if not config.get("desk").get("summarise_waiting", True):
        return 0
    n = 0
    with _lock:
        if _state["thread"] is None:
            for i in range(3):
                t = threading.Thread(target=_worker, daemon=True, name="summarise-%d" % i)
                t.start()
            _state["thread"] = True
        for sid, at, text in items:
            if sid in _state["queued"]:
                continue
            f_at, f_when = _state["failures"].get(sid, (None, 0.0))
            if f_at == at and time.time() - f_when < RETRY_AFTER:
                continue
            _state["queued"].add(sid)
            _q.put((sid, at, text))
            n += 1
    return n


def status():
    with _lock:
        return {"queued": len(_state["queued"]), "done": _state["done"], "failed": _state["failed"],
                "spent_usd": round(_state["spent"], 4), "last_error": _state["last_error"],
                "ok_at": _state["ok_at"], "failed_at": _state["failed_at"],
                "enabled": bool(config.get("desk").get("summarise_waiting", True))}


if __name__ == "__main__":
    main()
