import json
import os
import tempfile
import unittest

from desk import log


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.orig = log.LOG
        log.LOG = os.path.join(tempfile.mkdtemp(), "worklog.jsonl")
        log._desk_cache["key"] = None

    def tearDown(self):
        log.LOG = self.orig
        log._desk_cache["key"] = None

    def test_groups_lifecycle(self):
        log.add_group("Incidents")
        log.add_group("Infra")
        log.set_group("s1", "Incidents")
        log.set_group("s2", "Migrations")              # assigning creates the group
        self.assertEqual(log.desk_data()["groups"], ["Incidents", "Infra", "Migrations"])
        log.rename_group("Incidents", "On call")
        d = log.desk_data()
        self.assertEqual(d["assign"]["s1"], "On call")
        log.order_groups(["Migrations", "On call"])
        self.assertEqual(log.desk_data()["groups"], ["Migrations", "On call", "Infra"])
        log.delete_group("Migrations")
        d = log.desk_data()
        self.assertNotIn("s2", d["assign"])
        self.assertNotIn("Migrations", d["groups"])
        log.set_group("s1", "")
        self.assertNotIn("s1", log.desk_data()["assign"])

    def test_bad_names(self):
        with self.assertRaises(ValueError):
            log.add_group("")
        with self.assertRaises(ValueError):
            log.add_group("x" * 41)
        log.add_group("A")
        log.add_group("B")
        with self.assertRaises(ValueError):
            log.rename_group("A", "B")
        with self.assertRaises(KeyError):
            log.delete_group("nope")

    def test_done_links_digest(self):
        log.set_done("s1")
        log.link("s1", "s9", "/h/s1.md")
        log.set_digest("s1", {"needs": "you", "waiting": "pick one"})
        log.set_digest("s1", {"topic": "x"})
        d = log.desk_data()
        self.assertIn("s1", d["done"])
        self.assertEqual(d["next"]["s1"], "s9")
        self.assertEqual(d["prev"]["s9"], "s1")
        self.assertEqual(d["handoff"]["s1"], "/h/s1.md")
        self.assertEqual(d["digest"]["s1"]["needs"], "you")
        self.assertEqual(d["digest"]["s1"]["topic"], "x")
        log.set_done("s1", False)
        self.assertNotIn("s1", log.desk_data()["done"])

    def test_labels_are_catalog_tags_and_the_tracker_ignores_desk_ops(self):
        sid = "0b7f3c9e-1111-4222-8333-444455556666"
        log.add_group("G")
        log.set_group(sid, "G")
        log.set_done(sid)
        self.assertEqual(log.set_labels(sid, ["prod", " prod ", "", "on-call"]), ["prod", "on-call"])
        self.assertEqual(log.session_meta()[sid]["tags"], ["prod", "on-call"])
        with open(log.LOG) as f:                              # desk ops never carry `id`
            self.assertFalse(any("id" in json.loads(l) for l in f if l.strip()))


if __name__ == "__main__":
    unittest.main()
