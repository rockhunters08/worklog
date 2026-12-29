"""Session health: when a session has grown long enough that a new one would be
faster, cheaper and more on topic.

    Fresh         nothing crossed
    Getting long  one "suggest" threshold crossed: context over suggest_context_pct,
                  more than suggest_compactions compactions, more than suggest_prompts
                  prompts, or topic drift (from the summariser)
    Start fresh   context over flag_context_pct, or start_fresh_reasons (default 2)
                  suggest thresholds crossed at once

The thresholds are guesses. For the first [health] log_days days every
session's numbers are appended once a day to health-log.jsonl, so they can be
tuned against what actually happened.
"""
import datetime
import json
import os
import threading

from . import config

LEVELS = ("fresh", "long", "restart")
LABELS = {"fresh": "Fresh", "long": "Getting long", "restart": "Start fresh"}

_log_lock = threading.Lock()
_logged = {"keys": None, "start": None, "checked": 0.0, "path": None}


def window_for(model, cfg=None):
    cfg = cfg or config.get("health")
    windows = cfg.get("windows") or {}
    base = (model or "").split("[")[0]
    return int(windows.get(model) or windows.get(base) or cfg.get("context_window") or 1_000_000)


def compute(d, digest=None, cfg=None):
    """d is a scan entry; digest the summariser's fields (may be empty)."""
    cfg = cfg or config.get("health")
    digest = digest or {}
    window = window_for(d.get("model"), cfg)
    ctx = int(d.get("ctx") or 0)
    pct = round(100.0 * ctx / window) if window else 0
    prompts = int(d.get("n_prompts") or 0)
    compactions = int(d.get("compactions") or 0)
    drift = digest.get("drift")
    reasons = []
    if pct > cfg["suggest_context_pct"]:
        reasons.append("context at %d%%" % pct)
    if compactions > cfg["suggest_compactions"]:
        reasons.append("compacted %d times" % compactions)
    if prompts > cfg["suggest_prompts"]:
        reasons.append("%d prompts" % prompts)
    if drift and cfg.get("suggest_on_drift", True):
        topic = (digest.get("topic") or "").strip()
        reasons.append("drifted to %s" % topic if topic else "topic drifted")
    level = "fresh"
    if reasons:
        level = "long"
    if pct > cfg["flag_context_pct"] or len(reasons) >= int(cfg.get("start_fresh_reasons", 2)):
        level = "restart"
    t = d.get("tokens") or {}
    total = sum(int(t.get(k) or 0) for k in ("input", "output", "cache_read", "cache_create"))
    return {"level": level, "label": LABELS[level], "reasons": reasons,
            "context": ctx, "context_pct": pct, "window": window, "prompts": prompts,
            "compactions": compactions, "drift": drift, "topic": digest.get("topic", ""),
            "tokens": total, "output_tokens": int(t.get("output") or 0), "model": d.get("model", ""),
            "effort": d.get("effort", "")}


def _hours_between(a, b):
    try:
        ta = datetime.datetime.fromisoformat(a.replace("Z", "+00:00"))
        tb = datetime.datetime.fromisoformat(b.replace("Z", "+00:00"))
        return round((tb - ta).total_seconds() / 3600.0, 1)
    except (ValueError, AttributeError):
        return None


def log_daily(rows, now=None):
    """Append each session's numbers once per day while inside the logging
    window. rows: dicts with sid, health, first_ts, last_ts, alive."""
    cfg = config.get("health")
    days = int(cfg.get("log_days") or 0)
    if days <= 0:
        return 0
    path = config.path(cfg.get("log") or "health-log.jsonl")
    now = now or datetime.datetime.now().astimezone()
    today = now.date().isoformat()
    with _log_lock:
        if _logged["keys"] is None or _logged["path"] != path:
            _logged["keys"], _logged["start"], _logged["path"] = set(), None, path
            try:
                with open(path) as f:
                    for line in f:
                        try:
                            ev = json.loads(line)
                        except ValueError:
                            continue
                        _logged["keys"].add((ev.get("sid"), ev.get("date")))
                        _logged["start"] = _logged["start"] or ev.get("date")
            except OSError:
                pass
        start = _logged["start"] or today
        if (now.date() - datetime.date.fromisoformat(start)).days >= days:
            return 0
        out = []
        for r in rows:
            key = (r["sid"], today)
            if key in _logged["keys"]:
                continue
            h = r["health"]
            out.append({"date": today, "ts": now.isoformat(timespec="seconds"), "sid": r["sid"],
                        "alive": bool(r.get("alive")), "level": h["level"], "reasons": h["reasons"],
                        "age_h": _hours_between(r.get("first_ts") or "", now.isoformat()),
                        "idle_h": _hours_between(r.get("last_ts") or "", now.isoformat()),
                        "prompts": h["prompts"], "tokens": h["tokens"], "context": h["context"],
                        "context_pct": h["context_pct"], "window": h["window"], "model": h["model"],
                        "compactions": h["compactions"], "drift": h["drift"]})
            _logged["keys"].add(key)
        if out:
            with open(path, "a") as f:
                for ev in out:
                    f.write(json.dumps(ev) + "\n")
            _logged["start"] = start
        _logged["checked"] = now.timestamp()
        return len(out)


def log_status(now=None):
    """For the Digest's Background strip: which day of the logging window this
    is, and when the log was last brought up to date."""
    days = int(config.get("health").get("log_days") or 0)
    if days <= 0:
        return {"ok_at": 0, "error": "", "note": "off"}
    with _log_lock:
        start, checked = _logged["start"], _logged["checked"]
    if not start:
        return {"ok_at": checked, "error": "", "note": "starting"}
    today = (datetime.datetime.fromtimestamp(now) if now else datetime.datetime.now()).date()
    n = (today - datetime.date.fromisoformat(start)).days + 1
    return {"ok_at": checked, "error": "",
            "note": "day %d of %d" % (n, days) if n <= days else "finished (%d days)" % days}
