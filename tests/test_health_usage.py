import datetime
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from desk import config
from desk import health
from desk import usage

CFG = dict(config.DESK_DEFAULTS["health"], log_days=7)


def entry(ctx=0, prompts=0, compactions=0, model="claude-opus-5-5"):
    return {"ctx": ctx, "n_prompts": prompts, "compactions": compactions, "model": model,
            "tokens": {"input": 1, "output": 2, "cache_read": 3, "cache_create": 4}}


class HealthTest(unittest.TestCase):
    def test_levels(self):
        self.assertEqual(health.compute(entry(100_000, 10), cfg=CFG)["level"], "fresh")
        h = health.compute(entry(610_000, 10), cfg=CFG)
        self.assertEqual((h["level"], h["reasons"]), ("long", ["context at 61%"]))
        self.assertEqual(health.compute(entry(860_000), cfg=CFG)["level"], "restart")
        self.assertEqual(health.compute(entry(0, 151), cfg=CFG)["level"], "long")
        self.assertEqual(health.compute(entry(0, 0, 4), cfg=CFG)["reasons"], ["compacted 4 times"])
        h = health.compute(entry(0, 151, 4), cfg=CFG)
        self.assertEqual(h["level"], "restart")                # two reasons at once
        h = health.compute(entry(0), {"drift": True, "topic": "billing tests"}, cfg=CFG)
        self.assertEqual(h["reasons"], ["drifted to billing tests"])
        self.assertEqual(h["tokens"], 10)

    def test_window_overrides(self):
        cfg = dict(CFG, windows={"claude-haiku-5-5": 200_000})
        self.assertEqual(health.window_for("claude-haiku-5-5", cfg), 200_000)
        self.assertEqual(health.window_for("claude-opus-5-5[1m]", cfg), 1_000_000)
        self.assertEqual(health.compute(entry(130_000, model="claude-haiku-5-5"), cfg=cfg)["context_pct"], 65)

    def test_daily_log_once_per_day_and_stops(self):
        path = os.path.join(tempfile.mkdtemp(), "h.jsonl")
        cfg = dict(CFG, log=path)
        health._logged.update(keys=None, start=None)
        row = {"sid": "s1", "health": health.compute(entry(10), cfg=cfg), "first_ts": "2026-11-20T10:00:00Z",
               "last_ts": "2026-11-20T12:00:00Z", "alive": True}
        day1 = datetime.datetime(2026, 11, 20, 13, 0, tzinfo=datetime.timezone.utc)
        with mock.patch.object(config, "get", return_value=cfg):
            self.assertEqual(health.log_daily([row], day1), 1)
            self.assertEqual(health.log_daily([row], day1), 0)
            self.assertEqual(health.log_daily([row], day1 + datetime.timedelta(days=1)), 1)
            self.assertEqual(health.log_daily([row], day1 + datetime.timedelta(days=7)), 0)
        with open(path) as f:
            first = json.loads(f.readline())
        self.assertEqual((first["sid"], first["age_h"], first["idle_h"]), ("s1", 3.0, 1.0))
        moved = dict(cfg, log=os.path.join(tempfile.mkdtemp(), "h.jsonl"))
        with mock.patch.object(config, "get", return_value=moved):
            self.assertEqual(health.log_daily([row], day1), 1)      # a new log file starts its own window
        health._logged.update(keys=None, start=None)


RESP = {"subscription_type": "max", "rate_limits_available": True, "rate_limits": {
    "limits": [{"kind": "session", "group": "session", "percent": 9, "resets_at": "2026-11-26T04:20:00+00:00"},
               {"kind": "weekly_all", "group": "weekly", "percent": 62, "resets_at": "2026-11-28T04:00:00+00:00"},
               {"kind": "weekly_scoped", "group": "weekly", "percent": 69, "resets_at": "2026-11-28T04:00:00+00:00"}],
    "model_scoped": [{"display_name": "Fable", "utilization": 69, "resets_at": "2026-11-28T04:00:00+00:00"}]}}


class UsageTest(unittest.TestCase):
    def test_bars_classified_on_kind(self):
        b = usage.bars(RESP)
        self.assertEqual([x["label"] for x in b], ["Session (5hr)", "Week · all models", "Week · Fable"])
        self.assertEqual([x["percent"] for x in b], [9, 62, 69])

    def test_legacy_answer(self):
        b = usage.bars({"rate_limits": {"five_hour": {"utilization": 30, "resets_at": "x"},
                                        "seven_day": {"utilization": 40, "resets_at": "y"}}})
        self.assertEqual([(x["label"], x["percent"]) for x in b], [("Session (5hr)", 30), ("Week · all models", 40)])
        self.assertEqual(usage.bars(None), [])

    def test_forecast(self):
        now = time.time()
        rows = [{"kind": "session", "label": "Session (5hr)", "percent": 60,
                 "resets_at": datetime.datetime.fromtimestamp(now + 4 * 3600, datetime.timezone.utc).isoformat()}]
        samples = [(now - 1800, {"session": 40}), (now, {"session": 60})]        # 40%/hour: out in an hour
        self.assertIn("Session (5hr) runs out around", usage.forecast(samples, rows, now))
        self.assertEqual(usage.forecast_meter(samples, rows, now)[1], "session")     # which meter, for the Digest
        slow = [(now - 1800, {"session": 59}), (now, {"session": 60})]
        self.assertEqual(usage.forecast(slow, rows, now), "Nothing runs out before it resets at this pace.")
        self.assertEqual(usage.forecast([], rows, now), "")
        five_min = [(now - 300, {"session": 59}), (now, {"session": 60})]   # too close together to judge
        self.assertEqual(usage.forecast(five_min, rows, now), "")
        old = [(now - 5 * 3600, {"session": 50}), (now - 4 * 3600, {"session": 50})]
        self.assertEqual(usage.forecast(old, rows, now), "")
        two = rows + [{"kind": "weekly_all", "label": "Week", "percent": 10,
                       "resets_at": datetime.datetime.fromtimestamp(now + 86400, datetime.timezone.utc).isoformat()}]
        self.assertEqual(usage.forecast(slow, two, now), "")                # one meter not judged: say nothing

    def test_a_meter_reset_drops_only_that_meters_readings(self):
        def row(kind, pct, at):
            return {"kind": kind, "percent": pct, "resets_at": at}
        samples, resets = usage.add_sample([], {}, [row("session", 90, "A"), row("week", 30, "W")], 1.0)
        samples, resets = usage.add_sample(samples, resets, [row("session", 5, "B"), row("week", 31, "W")], 2.0)
        self.assertEqual(samples, [(1.0, {"week": 30}), (2.0, {"session": 5, "week": 31})])
        self.assertEqual(resets, {"session": "B", "week": "W"})

    def test_child_that_exits_early_is_an_error_not_an_exception(self):
        resp, err = usage.fetch(binary="/usr/bin/true", timeout=10)
        self.assertIsNone(resp)
        self.assertTrue(err)

    def test_failed_refresh_keeps_bars_but_marks_them_stale(self):
        good = {"subscription_type": "max", "rate_limits_available": True,
                "rate_limits": RESP["rate_limits"]}
        saved = dict(usage._state)
        try:
            usage._state.update(data=None, at=0.0, stale=False, running=False, samples=[], error="")
            with mock.patch.object(config, "get", side_effect=lambda sec: {} if sec == "usage" else config.DESK_DEFAULTS[sec]):
                with mock.patch.object(usage, "fetch", return_value=(good, "")):
                    usage._refresh()
                self.assertFalse(usage.current()["stale"])
                with mock.patch.object(usage, "fetch", side_effect=BrokenPipeError("gone")):
                    usage._refresh()
                cur = usage.current()
            self.assertTrue(cur["stale"])
            self.assertEqual(len(cur["bars"]), 3)
            self.assertEqual(cur["forecast"], "")
            self.assertIn("BrokenPipeError", cur["error"])
            self.assertFalse(usage._state["running"])             # a crash never leaves it stuck
        finally:
            usage._state.clear()
            usage._state.update(saved)


if __name__ == "__main__":
    unittest.main()
