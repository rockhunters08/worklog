"""The Disk screen (disk.py): shaping on the demo fixture, and each measurer
and cleanup against fakes. Nothing here runs du, docker or lsof for real,
and nothing is deleted."""
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

from desk import auth
from desk import disk
from desk import server

NOW = time.time()


class ParseTest(unittest.TestCase):
    def test_docker_sizes(self):
        for text, n in (("3.2GB", 3_200_000_000), ("1.5GB (46%)", 1_500_000_000), ("812kB", 812_000), ("0B", 0),
                        ("2.5MiB", 2_621_440), ("", 0), (None, 0)):
            self.assertEqual(disk.parse_size(text), n, text)

    def test_human(self):
        self.assertEqual(disk.human(0), "0 B")
        self.assertEqual(disk.human(31_700_000_000), "31.7 GB")
        self.assertEqual(disk.human(812_000), "812 KB")
        self.assertEqual(disk.human(2_500_000), "2.5 MB")

    def test_docker_df_rows_and_errors(self):
        out = json.dumps({"Type": "Images", "TotalCount": 40, "Active": 20, "Size": "30.0GB", "Reclaimable": "20.0GB (66%)"}) + "\n" + \
            json.dumps({"Type": "Build Cache", "TotalCount": 100, "Active": 0, "Size": "25.0GB", "Reclaimable": "25.0GB"}) + "\n" + \
            json.dumps({"Type": "Local Volumes", "TotalCount": 9, "Active": 5, "Size": "12.9GB", "Reclaimable": "4.2GB (32%)"}) + "\n" + \
            json.dumps({"Type": "Containers", "TotalCount": 4, "Active": 1, "Size": "812kB", "Reclaimable": "812kB"}) + "\n"
        ok = lambda argv, timeout=120: (mock.Mock(returncode=0, stdout=out, stderr=""), "")
        df = disk.docker_df(run=ok)
        self.assertEqual(df["error"], "")
        c = disk.docker_category(df)
        self.assertEqual([r["name"] for r in c["rows"]], ["Build cache", "Images", "Volumes", "Containers"])
        self.assertEqual([a["id"] for a in c["actions"]], ["docker-build", "docker-images"])
        self.assertEqual(c["actions"][0]["cmd"], "docker builder prune -f")
        self.assertEqual(c["actions"][1]["cmd"], "docker image prune -a -f")
        self.assertIn("20 images", c["actions"][1]["confirm"])
        self.assertIn("Not offered here", c["rows"][2]["note"])                  # volumes: never a button
        self.assertEqual(c["reclaim"], 25_000_000_000 + 20_000_000_000)
        down = lambda argv, timeout=120: (mock.Mock(returncode=1, stdout="", stderr="Cannot connect to the Docker daemon at unix:///x. Is the docker daemon running?"), "")
        c = disk.docker_category(disk.docker_df(run=down))
        self.assertEqual((c["error"], c["size"], c["actions"]), ("Docker isn't running", 0, []))
        missing = lambda argv, timeout=120: (None, "[Errno 2] No such file or directory: 'docker'")
        self.assertEqual(disk.docker_category(disk.docker_df(run=missing))["error"], "Docker isn't installed")


class CodeTest(unittest.TestCase):
    def test_classifies_du_lines(self):
        root = "/u/code"
        sizes = {root: 60e9, root + "/a": 20e9, root + "/a/node_modules": 5e9, root + "/a/node_modules/x": 1e9,
                 root + "/b": 10e9, root + "/b/target": 2e9, root + "/b/build": 1e9, root + "/c/.terraform": 0.5e9,
                 root + "/d": 3e9, root + "/d/node_modules": 2e9}
        with mock.patch.object(disk, "du", return_value={k: int(v) for k, v in sizes.items()}):
            c = disk.code_category(root)
        rows = {r["name"]: r for r in c["rows"]}
        self.assertEqual(rows["node_modules"]["size"], 7e9)                      # nested node_modules not double counted
        self.assertEqual(rows["node_modules"]["note"], "In 2 projects.")
        self.assertEqual(rows["Build outputs"]["size"], 3.5e9)
        self.assertEqual(rows["Repositories"]["size"], 60e9 - 7e9 - 3.5e9)
        self.assertEqual(c["size"], 60e9)


class TempTest(unittest.TestCase):
    def test_old_large_unopened_items_only(self):
        d = "/t"
        sizes = {d: 10e9, d + "/big-old": 4e9, d + "/big-recent": 3e9, d + "/tiny-old": 1000, d + "/held-old": 2e9, d + "/unknown-old": 1e9}
        ages = {d + "/big-old": 4, d + "/big-recent": 0.2, d + "/tiny-old": 9, d + "/held-old": 6, d + "/unknown-old": 5}
        st = lambda p: mock.Mock(st_mtime=NOW - ages[p] * 86400)
        opened = {d + "/held-old": ["Cursor"], d + "/unknown-old": None}
        big_file = mock.Mock(path=d + "/big-file.hprof")
        big_file.is_file.return_value = True
        big_file.stat.return_value = mock.Mock(st_blocks=2 * 2 ** 21, st_size=2e9)    # a 2 GB top-level file
        ages[d + "/big-file.hprof"] = 8
        scandir = mock.MagicMock(); scandir.__enter__.return_value = iter([big_file])
        with mock.patch.object(disk, "du", return_value={k: int(v) for k, v in sizes.items()}), \
                mock.patch.object(disk.os, "scandir", return_value=scandir), \
                mock.patch.object(disk, "_newer_than", return_value=False), \
                mock.patch.object(disk.os, "lstat", side_effect=st):
            items = disk.temp_items([d], 3, now=NOW, open_by=lambda p, timeout=15: opened.get(p, []))
        by = {i["path"]: i for i in items}
        self.assertNotIn(d + "/tiny-old", by)                                     # below MIN_ITEM
        self.assertEqual(by[d + "/big-old"]["tag"], "old")
        self.assertEqual(by[d + "/big-recent"]["tag"], "recent")
        self.assertEqual(by[d + "/held-old"]["tag"], "in use")
        self.assertIn("open in Cursor", by[d + "/held-old"]["meta"])
        self.assertEqual(by[d + "/unknown-old"]["tag"], "in use")                 # lsof could not say: not offered
        self.assertEqual(by[d + "/big-file.hprof"]["tag"], "old")                 # files at the top level are seen
        self.assertEqual([i["path"] for i in items], [d + "/big-old", d + "/big-recent", d + "/big-file.hprof", d + "/held-old", d + "/unknown-old"])


class WorktreeTest(unittest.TestCase):
    def git_for(self, tracked, dirty="", unpushed="", toplevel=None):
        def git(repo, *args, timeout=30):
            if args[:2] == ("rev-parse", "--show-toplevel"):
                return (toplevel or repo) + "\n"
            if args[:2] == ("worktree", "list"):
                return "".join("worktree %s\n\n" % p for p in tracked)
            if args[0] == "status":
                return dirty
            if args[0] == "log":
                return unpushed
            return ""
        return git

    def test_states(self):
        wt = {"path": "/r/.claude/worktrees/a", "repo": "/r"}
        s = lambda **kw: disk.worktree_state(wt, kw.get("sessions", {}), kw.get("live", {}), git=self.git_for(**{k: v for k, v in kw.items() if k in ("tracked", "dirty", "unpushed", "toplevel")}))
        e = {"sid": "s1", "cwd": wt["path"], "last": "2026-11-20", "title": "T"}
        with mock.patch.object(disk.catalog, "title_of", return_value="T"):
            self.assertEqual(s(tracked=[wt["path"]], sessions={wt["path"]: [e]}, live={"s1": {"cwd": wt["path"]}})["tag"], "in use")
            self.assertEqual(s(tracked=[wt["path"]], sessions={wt["path"]: [e]})["tag"], "finished")
            # a session the catalog has not scanned yet, in a subdirectory, still protects it
            self.assertEqual(s(tracked=[wt["path"]], live={"s9": {"cwd": wt["path"] + "/src"}})["tag"], "in use")
            self.assertEqual(s(tracked=[wt["path"]], sessions={wt["path"] + "/sub": [e]})["tag"], "finished")
            st = s(tracked=[wt["path"]])
            self.assertEqual((st["tag"], st["removable"], st["tracked"]), ("leftover", True, True))
            st = s(tracked=[wt["path"]], dirty=" M x.py\n")
            self.assertEqual((st["removable"], "uncommitted" in st["meta"]), (False, True))
            st = s(tracked=[wt["path"]], unpushed="abc1234 wip\n")
            self.assertEqual((st["removable"], "unpushed" in st["meta"]), (False, True))
            st = s(tracked=[])                                                      # git no longer tracks it
            self.assertEqual((st["tag"], st["removable"], st["tracked"]), ("leftover", True, False))
            st = s(tracked=[], dirty=" M x\n")                                       # untracked ones are checked too
            self.assertFalse(st["removable"])
            st = s(tracked=[], toplevel="/r")                                        # lost its .git: git answers for /r
            self.assertEqual((st["removable"], "not a git checkout" in st["meta"]), (False, True))
            none = lambda repo, *a, timeout=30: None                                 # git could not answer
            st = disk.worktree_state(wt, {}, {}, git=none)
            self.assertEqual((st["removable"], "could not be read" in st["meta"]), (False, True))

    def test_unpushed_commits_are_seen_in_a_real_repo(self):
        """`--not --remotes HEAD` excluded HEAD itself."""
        import subprocess
        d = tempfile.mkdtemp()
        run = lambda *a: subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True, check=True)
        run("init", "-q", "-b", "main"); run("config", "user.email", "t@example.com"); run("config", "user.name", "t")
        with open(os.path.join(d, "a"), "w") as f:
            f.write("a")
        run("add", "a"); run("commit", "-q", "-m", "one")
        self.assertTrue(disk._git(d, "log", "--oneline", "HEAD", "--not", "--remotes").strip())   # local only: seen
        self.assertEqual(disk._git(d, "log", "--oneline", "--not", "--remotes", "HEAD").strip(), "")  # the old form: blind

    def test_a_folder_that_lost_its_git_file_is_kept(self):
        """Git answers for the parent repo, which ignores the folder and is clean."""
        import subprocess
        d = os.path.realpath(tempfile.mkdtemp())
        run = lambda *a: subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True, check=True)
        run("init", "-q", "-b", "main"); run("config", "user.email", "t@example.com"); run("config", "user.name", "t")
        with open(os.path.join(d, ".gitignore"), "w") as f:
            f.write(".claude/\n")
        run("add", ".gitignore"); run("commit", "-q", "-m", "one")
        run("remote", "add", "origin", d); run("fetch", "-q", "origin")        # nothing unpushed
        wt = os.path.join(d, ".claude", "worktrees", "w")
        os.makedirs(wt)
        with open(os.path.join(wt, "notes.txt"), "w") as f:
            f.write("uncommitted work")
        st = disk.worktree_state({"path": wt, "repo": d}, {}, {})
        self.assertFalse(st["removable"])
        self.assertIn("not a git checkout", st["meta"])

    def test_finds_worktrees_two_levels_deep(self):
        root = tempfile.mkdtemp()
        for rel in ("a/.claude/worktrees/w1", "org/b/.claude/worktrees/w2", "org/b/.claude/worktrees/w3", "c"):
            os.makedirs(os.path.join(root, rel))
        with mock.patch.object(disk, "HOME", tempfile.mkdtemp()):
            found = disk.find_worktrees(root)
        self.assertEqual(sorted(w["path"].replace(root, "") for w in found),
                         ["/a/.claude/worktrees/w1", "/org/b/.claude/worktrees/w2", "/org/b/.claude/worktrees/w3"])
        self.assertEqual(found[0]["repo"], os.path.join(root, "a"))


class FixtureTest(unittest.TestCase):
    """state() on the demo measurement."""

    @classmethod
    def setUpClass(cls):
        disk._state.update(data=None, at=0.0, running=False, step="", error="")
        data = disk.measure(now=NOW)
        with disk._lock:
            disk._state["data"], disk._state["at"] = data, NOW
        cls.st = disk.state(now=NOW)

    def test_shape(self):
        st = self.st
        self.assertEqual([c["id"] for c in st["categories"]], ["docker", "claude", "code", "caches", "temp"])
        self.assertEqual([s["name"] for s in st["segments"]][-2:], ["macOS, apps, everything else", "Free"])
        self.assertAlmostEqual(sum(s["pct"] for s in st["segments"]), 100.0, delta=0.5)
        self.assertTrue(st["fixture"])
        self.assertEqual(st["low"], st["free"]["pct"] < st["low_pct"])      # the demo config sets the threshold to 0
        acts = {a["id"]: a for c in st["categories"] for a in c["actions"]}
        self.assertEqual(sorted(acts), ["brew", "claude-leftovers", "docker-build", "docker-images", "npm", "pip", "temp-old"])
        self.assertNotIn("argv", acts["npm"]); self.assertNotIn("targets", acts["temp-old"])   # never sent to the page
        self.assertIn("Since yesterday", st["note"])

    def test_cleanups_are_refused_in_fixture_mode(self):
        with self.assertRaises(RuntimeError):
            disk.run_action("npm")
        with self.assertRaises(KeyError):
            disk.run_action("docker-volumes")


class ActionTest(unittest.TestCase):
    """Cleanups against fakes, with the fixture switched off."""

    def tearDown(self):
        disk._state.update(data=None, at=0.0, running=False, again=False)      # leave nothing for other test files

    def setUp(self):
        disk._state.update(data=None, at=0.0, running=False, step="", error="")
        self.patches = [mock.patch.object(disk, "_fixture", return_value=""),
                        mock.patch.object(disk, "refresh_in_background", return_value=True),
                        mock.patch.object(disk.log, "append"),
                        mock.patch.object(disk, "free", side_effect=[{"free": 10e9}, {"free": 13e9}] * 10)]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def seed(self, actions):
        with disk._lock:
            disk._state["data"] = {"at": NOW, "categories": [{"id": "x", "title": "X", "actions": actions}]}

    def test_a_command_cleanup_runs_the_shown_command(self):
        self.seed([disk._action("npm", ["npm", "cache", "clean", "--force"], 3e9)])
        calls = []
        run = lambda argv, timeout=120: (calls.append(argv), (mock.Mock(returncode=0, stdout="ok\n", stderr=""), ""))[1]
        out = disk.run_action("npm", run=run)
        self.assertEqual(calls, [["npm", "cache", "clean", "--force"]])
        self.assertEqual((out["freed"], out["cmd"]), (3e9, "npm cache clean --force"))
        bad = lambda argv, timeout=120: (mock.Mock(returncode=1, stdout="", stderr="no"), "")
        self.assertRaises(RuntimeError, disk.run_action, "npm", run=bad)

    def test_temp_cleanup_rechecks_age_and_open_files(self):
        d = tempfile.mkdtemp()
        old, fresh_, held = [os.path.join(d, n) for n in ("old", "fresh", "held")]
        for p in (old, fresh_, held):
            os.mkdir(p)
            with open(os.path.join(p, "f"), "w") as f:
                f.write("x" * 10)
        inner = os.path.join(d, "inner"); os.mkdir(inner)                        # old folder, fresh file inside
        with open(os.path.join(inner, "f"), "w") as f:
            f.write("x")
        for p in (old, held, inner):
            os.utime(p, (NOW - 5 * 86400, NOW - 5 * 86400))
        for p in (old, held):
            os.utime(os.path.join(p, "f"), (NOW - 5 * 86400, NOW - 5 * 86400))
        a = disk._action("temp-old", [], 1e9, cmd="rm -r …")
        a["targets"] = [{"path": old}, {"path": fresh_}, {"path": held}, {"path": inner}, {"path": os.path.join(d, "gone")}]
        self.seed([a])
        with mock.patch.object(disk, "_open_by", side_effect=lambda p, timeout=15: ["Cursor"] if p == held else []):
            out = disk.run_action("temp-old", now=NOW)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh_) and os.path.exists(held) and os.path.exists(inner))
        self.assertIn("kept %s: changed in the last 3 days" % fresh_, out["output"])
        self.assertIn("kept %s: changed in the last 3 days" % inner, out["output"])
        self.assertIn("kept %s: open in Cursor" % held, out["output"])

    def test_a_cleanup_is_bound_to_the_measurement_shown(self):
        self.seed([disk._action("npm", ["npm", "cache", "clean", "--force"], 3e9)])
        ok = lambda argv, timeout=120: (mock.Mock(returncode=0, stdout="", stderr=""), "")
        with self.assertRaises(RuntimeError) as cm:
            disk.run_action("npm", plan_id=NOW - 100, run=ok)
        self.assertIn("measured again", str(cm.exception))
        self.assertEqual(disk.run_action("npm", plan_id=NOW, run=ok)["cmd"], "npm cache clean --force")

    def test_failed_cleanups_are_logged_and_remeasured(self):
        self.seed([disk._action("npm", ["npm", "cache", "clean", "--force"], 3e9)])
        bad = lambda argv, timeout=120: (mock.Mock(returncode=1, stdout="", stderr="no"), "")
        with self.assertRaises(RuntimeError):
            disk.run_action("npm", run=bad)
        ev = disk.log.append.call_args.args[0]
        self.assertEqual((ev["op"], ev["action"], "exited 1" in ev["error"]), ("disk", "npm", True))
        self.assertTrue(disk.refresh_in_background.called)

    def test_worktree_cleanup_rechecks_and_uses_git_for_tracked_ones(self):
        tracked, loose = "/r/.claude/worktrees/t", tempfile.mkdtemp()
        a = disk._action("claude-leftovers", [], 1e9, cmd="…")
        a["targets"] = [{"path": tracked, "repo": "/r", "tracked": True}, {"path": loose, "repo": "", "tracked": False},
                        {"path": "/r/.claude/worktrees/dirty", "repo": "/r", "tracked": True}]
        self.seed([a])
        calls = []
        run = lambda argv, timeout=120: (calls.append(argv), (mock.Mock(returncode=0, stdout="", stderr=""), ""))[1]
        states = {tracked: {"removable": True, "meta": "", "tracked": True}, loose: {"removable": True, "meta": "", "tracked": False},
                  "/r/.claude/worktrees/dirty": {"removable": False, "meta": "has uncommitted changes", "tracked": True}}
        cat = {"s": {"sid": "s", "cwd": "/elsewhere"}}
        with mock.patch.dict(disk.catalog._state, {"scanning": True}), mock.patch.object(disk, "_transcript_sids", return_value=set()), \
                mock.patch("desk.agents.snapshot", return_value={}):
            self.assertRaises(RuntimeError, disk.run_action, "claude-leftovers", run=run)   # catalog still being read
        with mock.patch.object(disk.catalog, "scan", return_value=cat), mock.patch.object(disk, "_transcript_sids", return_value={"s"}), \
                mock.patch("desk.agents.snapshot", return_value={}), \
                mock.patch.object(disk, "worktree_state", side_effect=lambda wt, s, l, git=None: states[wt["path"]]):
            out = disk.run_action("claude-leftovers", run=run)
        self.assertEqual(calls, [["git", "-C", "/r", "worktree", "remove", tracked]])
        self.assertFalse(os.path.exists(loose))
        self.assertIn("kept /r/.claude/worktrees/dirty: has uncommitted changes", out["output"])


class EdgeCases1Test(unittest.TestCase):
    """Edge cases, set 1."""

    def test_lsof_errors_are_unknown_not_idle(self):
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=1, stdout="", stderr=""), "")):
            self.assertEqual(disk._open_by("/x"), [])                                # 1 = nothing matched
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=1, stdout="", stderr="lsof: WARNING: can't stat() /x: Permission denied\n"), "")):
            self.assertIsNone(disk._open_by("/x"))
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=2, stdout="", stderr=""), "")):
            self.assertIsNone(disk._open_by("/x"))
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=0, stdout="p1\ncCursor\n", stderr=""), "")):
            self.assertEqual(disk._open_by("/x"), ["Cursor"])

    def test_disjoint_roots_and_excluded_worktrees(self):
        self.assertEqual(disk._disjoint(["/a/build", "/a/build/target", "/b", "/b/x", "/c"]), ["/a/build", "/b", "/c"])
        root = "/u/code"
        sizes = {root: 50e9, root + "/a/build": 4e9, root + "/a/build/target": 1e9, root + "/a/build/node_modules": 1e9,
                 root + "/w/.claude/worktrees/x/node_modules": 2e9}
        with mock.patch.object(disk, "du", return_value={k: int(v) for k, v in sizes.items()}), \
                mock.patch.object(disk, "size_of", return_value=int(3e9)):
            c = disk.code_category(root, exclude=[root + "/w/.claude/worktrees/x"])
        rows = {r["name"]: r for r in c["rows"]}
        self.assertEqual(rows["Build outputs"]["size"], 4e9)                           # nested target and node_modules not added again
        self.assertEqual(rows["node_modules"]["size"], 0)                              # the worktree's is Claude Code's
        self.assertEqual(c["size"], 47e9)

    def test_other_app_caches_exclude_the_listed_ones(self):
        lib = os.path.join(disk.HOME, "Library", "Caches")
        sizes = {os.path.join(lib, "Homebrew"): 2e9, os.path.join(lib, "pip"): 1e9, lib: 10e9, os.path.join(disk.HOME, ".npm"): 3e9}
        with mock.patch.object(disk, "_cmd_path", side_effect=lambda argv, fb: os.path.expanduser(fb)), \
                mock.patch.object(disk.os.path, "exists", side_effect=lambda p: p in sizes), \
                mock.patch.object(disk, "size_of", side_effect=lambda p: int(sizes.get(p, 0))):
            c = disk.caches_category()
        rows = {r["name"]: r["size"] for r in c["rows"]}
        self.assertEqual(rows["Other apps"], 7e9)
        self.assertEqual(c["size"], 13e9)                                              # npm + all of Library/Caches, once

    def test_docker_keeps_its_own_interval(self):
        calls = []
        disk._state.update(docker=None, docker_at=0.0)
        with mock.patch.object(disk, "_fixture", return_value=""), mock.patch.object(disk, "free", return_value={"free": 1, "total": 2, "pct": 50}), \
                mock.patch.object(disk.catalog, "ensure", return_value=({"s": {"sid": "s"}}, False)), mock.patch("desk.agents.snapshot", return_value={}), \
                mock.patch.object(disk, "docker_df", side_effect=lambda: (calls.append(1), {"error": "", "rows": []})[1]), \
                mock.patch.object(disk, "claude_category", return_value={"id": "claude", "title": "Claude Code", "size": 0, "reclaim": 0, "error": "", "rows": [], "items": [], "actions": [], "worktree_paths": []}), \
                mock.patch.object(disk, "code_category", return_value={"id": "code", "size": 0, "reclaim": 0, "actions": []}), \
                mock.patch.object(disk, "caches_category", return_value={"id": "caches", "size": 0, "reclaim": 0, "actions": []}), \
                mock.patch.object(disk, "temp_category", return_value={"id": "temp", "size": 0, "reclaim": 0, "actions": []}), \
                mock.patch.object(disk, "_history_note", return_value=""), mock.patch.object(disk.config, "get", side_effect=lambda s: {"docker_minutes": 60} if s == "disk" else {}):
            disk.measure(now=NOW); disk.measure(now=NOW + 600)
            self.assertEqual(len(calls), 1)                                            # within docker_minutes: the cached answer
            disk.measure(now=NOW + 3700)
            self.assertEqual(len(calls), 2)

    def test_a_cleanup_during_a_pass_queues_another(self):
        disk._state.update(running=True, again=False)
        try:
            self.assertFalse(disk.refresh_in_background())
            self.assertTrue(disk._state["again"])
        finally:
            disk._state.update(running=False, again=False)


class EdgeCases2Test(unittest.TestCase):
    """Edge cases, set 2."""

    def tearDown(self):
        disk._state.update(data=None, at=0.0, running=False, again=False)      # leave nothing for other test files

    def test_du_failures_raise_and_partial_reads_carry_a_note(self):
        with mock.patch.object(disk, "_run", return_value=(None, "timed out")), mock.patch.object(disk.os.path, "exists", return_value=True):
            self.assertRaises(RuntimeError, disk.du, "/x")
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=1, stdout="", stderr="du: /x: Permission denied"), "")), \
                mock.patch.object(disk.os.path, "exists", return_value=True):
            self.assertRaises(RuntimeError, disk.du, "/x")
        with mock.patch.object(disk, "_run", return_value=(mock.Mock(returncode=1, stdout="10\t/x/a\n20\t/x\n", stderr="du: /x/b: Operation not permitted"), "")), \
                mock.patch.object(disk.os.path, "exists", return_value=True):
            out = disk.du("/x", depth=1)
        self.assertEqual((out["/x"], out["_partial"]), (20 * 1024, "du: /x/b: Operation not permitted"))
        with mock.patch.object(disk, "du", return_value={"/u/code": 10, "_partial": "nope"}), mock.patch.object(disk, "size_of", return_value=0):
            self.assertEqual(disk.code_category("/u/code")["warning"], "nope")

    def test_history_note_ranks_decreases_by_size(self):
        base = {"at": NOW - 86400, "sizes": {"used": 100e9, "docker": 40e9, "temp": 10e9, "code": 20e9}}
        cats = [{"id": "docker", "title": "Docker", "size": 30e9}, {"id": "temp", "title": "Temp files", "size": 4e9},
                {"id": "code", "title": "Code", "size": 21e9}]
        with mock.patch("builtins.open", mock.mock_open(read_data=json.dumps([base]))), mock.patch.object(disk.os, "replace"):
            note = disk._history_note(cats, {"total": 200e9, "free": 115e9}, NOW)
        self.assertEqual(note, "Since yesterday: -15.0 GB freed, mostly Docker (-10.0 GB) and Temp files (-6.0 GB).")

    def test_categories_on_another_disk_say_so(self):
        devs = {"/Users/x": 1, "/Volumes/ext": 2}
        with mock.patch.object(disk, "_fixture", return_value=""), \
                mock.patch.object(disk, "free", return_value={"free": 1, "total": 2, "pct": 50, "path": "/Volumes/ext"}), \
                mock.patch.object(disk, "_dev", side_effect=lambda p: 2 if str(p).startswith("/Volumes/ext") else 1), \
                mock.patch.object(disk.os.path, "exists", return_value=True), \
                mock.patch.object(disk.catalog, "ensure", return_value=({}, False)), mock.patch.object(disk.catalog, "status", return_value={"error": ""}), \
                mock.patch("desk.agents.snapshot", return_value={}), mock.patch.object(disk, "docker_df", return_value={"error": "x", "rows": []}), \
                mock.patch.object(disk, "_history_note", return_value=""):
            d = disk.measure(now=NOW)
        errs = {c["id"]: c.get("error", "") for c in d["categories"]}
        self.assertIn("on another disk", errs["code"])
        self.assertIn("on another disk", errs["caches"])
        self.assertEqual(sum(c["size"] for c in d["categories"]), 0)

    def test_an_empty_error_free_catalog_still_allows_worktree_cleanup(self):
        a = disk._action("claude-leftovers", [], 1e9, cmd="…"); a["targets"] = [{"path": "/r/.claude/worktrees/w", "repo": "/r"}]
        with disk._lock:
            disk._state["data"] = {"at": NOW, "categories": [{"id": "claude", "actions": [a]}]}
        ok = lambda argv, timeout=120: (mock.Mock(returncode=0, stdout="", stderr=""), "")
        with mock.patch.object(disk, "_fixture", return_value=""), mock.patch.object(disk, "refresh_in_background"), \
                mock.patch.object(disk.log, "append"), mock.patch.object(disk, "free", return_value={"free": 1}), \
                mock.patch.object(disk.catalog, "scan", return_value={}), mock.patch.object(disk, "_transcript_sids", return_value=set()), \
                mock.patch("desk.agents.snapshot", return_value={}), \
                mock.patch.object(disk, "worktree_state", return_value={"removable": True, "meta": "", "tracked": True}):
            self.assertIn("removed /r/.claude/worktrees/w", disk.run_action("claude-leftovers", run=ok)["output"])   # empty catalog, read synchronously
            with mock.patch.object(disk.catalog, "scan", side_effect=OSError("boom")):
                self.assertRaises(RuntimeError, disk.run_action, "claude-leftovers", run=ok)
            with mock.patch.object(disk, "_transcript_sids", return_value={"unread-1"}):                     # a transcript the scan skipped
                with self.assertRaises(RuntimeError) as cm:
                    disk.run_action("claude-leftovers", run=ok)
                self.assertIn("1 session transcript could not be read", str(cm.exception))
            with mock.patch.object(disk, "_transcript_sids", side_effect=OSError("Permission denied")):
                self.assertRaises(RuntimeError, disk.run_action, "claude-leftovers", run=ok)

    def test_a_failed_folder_removal_is_reported(self):
        a = disk._action("claude-leftovers", [], 1e9, cmd="…"); a["targets"] = [{"path": "/nope/x", "repo": ""}]
        with disk._lock:
            disk._state["data"] = {"at": NOW, "categories": [{"id": "claude", "actions": [a]}]}
        with mock.patch.object(disk, "_fixture", return_value=""), mock.patch.object(disk, "refresh_in_background"), \
                mock.patch.object(disk.log, "append"), mock.patch.object(disk, "free", return_value={"free": 1}), \
                mock.patch.object(disk.catalog, "scan", return_value={"s": {}}), mock.patch.object(disk, "_transcript_sids", return_value={"s"}), \
                mock.patch("desk.agents.snapshot", return_value={}), \
                mock.patch.object(disk, "worktree_state", return_value={"removable": True, "meta": "", "tracked": False}), \
                mock.patch.object(disk.shutil, "rmtree", side_effect=OSError("Permission denied")):
            out = disk.run_action("claude-leftovers")
        self.assertIn("could not remove /nope/x: Permission denied", out["output"])
        self.assertNotIn("removed /nope/x", out["output"])

    def test_docker_cache_is_dropped_after_a_docker_cleanup(self):
        a = disk._action("docker-build", ["docker", "builder", "prune", "-f"], 1e9)
        with disk._lock:
            disk._state["data"] = {"at": NOW, "categories": [{"id": "docker", "actions": [a]}]}
            disk._state["docker"], disk._state["docker_at"] = {"error": "", "rows": []}, NOW
        ok = lambda argv, timeout=120: (mock.Mock(returncode=0, stdout="", stderr=""), "")
        with mock.patch.object(disk, "_fixture", return_value=""), mock.patch.object(disk, "refresh_in_background"), \
                mock.patch.object(disk.log, "append"), mock.patch.object(disk, "free", return_value={"free": 1}):
            disk.run_action("docker-build", run=ok)
        self.assertEqual((disk._state["docker"], disk._state["docker_at"]), (None, 0.0))


class EdgeCases3Test(unittest.TestCase):
    """Edge cases, set 3."""

    def tearDown(self):
        disk._state.update(data=None, at=0.0, running=False, again=False)      # leave nothing for other test files

    def test_failed_measurements_keep_their_ids(self):
        with mock.patch.object(disk, "_fixture", return_value=""), \
                mock.patch.object(disk, "free", return_value={"free": 1, "total": 2, "pct": 50, "path": "/"}), \
                mock.patch.object(disk.catalog, "ensure", return_value=({}, False)), mock.patch.object(disk.catalog, "status", return_value={"error": ""}), \
                mock.patch("desk.agents.snapshot", return_value={}), mock.patch.object(disk, "docker_df", side_effect=RuntimeError("x")), \
                mock.patch.object(disk, "claude_category", side_effect=RuntimeError("x")), mock.patch.object(disk, "code_category", side_effect=RuntimeError("x")), \
                mock.patch.object(disk, "caches_category", side_effect=RuntimeError("x")), mock.patch.object(disk, "temp_category", side_effect=RuntimeError("x")), \
                mock.patch.object(disk, "_history_note", return_value=""):
            d = disk.measure(now=NOW)
        self.assertEqual([(c["id"], c["title"]) for c in d["categories"]],
                         [("docker", "Docker"), ("claude", "Claude Code"), ("code", "Code"), ("caches", "Caches"), ("temp", "Temp files")])
        self.assertTrue(all(c["error"] for c in d["categories"]))

    def test_worktrees_and_caches_on_another_disk_are_left_out(self):
        wts = [{"path": "/Users/x/code/a/.claude/worktrees/w", "repo": "/Users/x/code/a"}, {"path": "/Volumes/ext/r/.claude/worktrees/w", "repo": "/Volumes/ext/r"}]
        dev = lambda p: 2 if str(p).startswith("/Volumes/ext") else 1
        with mock.patch.object(disk, "find_worktrees", return_value=wts), mock.patch.object(disk, "_dev", side_effect=dev), \
                mock.patch.object(disk, "du", return_value={os.path.join(disk.HOME, ".claude"): 10}), mock.patch.object(disk, "size_of", return_value=5), \
                mock.patch.object(disk, "worktree_state", return_value={"tag": "in use", "meta": "", "removable": False, "tracked": True}):
            c = disk.claude_category({}, {}, disk_dev=1)
        self.assertEqual([i["full"] for i in c["items"]], ["/Users/x/code/a/.claude/worktrees/w"])
        with mock.patch.object(disk, "_cmd_path", side_effect=lambda argv, fb: "/Volumes/ext/npm" if "npm" in argv else os.path.expanduser(fb)), \
                mock.patch.object(disk, "_dev", side_effect=dev), mock.patch.object(disk.os.path, "exists", return_value=True), \
                mock.patch.object(disk, "size_of", return_value=1):
            names = [r["name"] for r in disk.caches_category(disk_dev=1)["rows"]]
        self.assertNotIn("npm", names)

    def test_sessions_are_rechecked_before_each_worktree_removal(self):
        a = disk._action("claude-leftovers", [], 1e9, cmd="…")
        a["targets"] = [{"path": "/r/.claude/worktrees/one", "repo": "/r"}, {"path": "/r/.claude/worktrees/two", "repo": "/r"}]
        with disk._lock:
            disk._state["data"] = {"at": NOW, "categories": [{"id": "claude", "actions": [a]}]}
        snapshots = [{}, {"s9": {"cwd": "/r/.claude/worktrees/two"}}]           # a session opens in "two" after "one" is removed
        states = lambda wt, s, l, git=None: {"removable": not l, "meta": "open session · open" if l else "", "tracked": True}
        calls = []
        run = lambda argv, timeout=120: (calls.append(argv), (mock.Mock(returncode=0, stdout="", stderr=""), ""))[1]
        with mock.patch.object(disk, "_fixture", return_value=""), mock.patch.object(disk, "refresh_in_background"), \
                mock.patch.object(disk.log, "append"), mock.patch.object(disk, "free", return_value={"free": 1}), \
                mock.patch.object(disk.catalog, "scan", side_effect=lambda: (self.assertTrue(disk.catalog._lock.locked()), {"s": {}})[1]) as scn, \
                mock.patch.object(disk, "_transcript_sids", return_value={"s"}), \
                mock.patch("desk.agents.snapshot", side_effect=snapshots), mock.patch.object(disk, "worktree_state", side_effect=states):
            out = disk.run_action("claude-leftovers", run=run)
        self.assertEqual(calls, [["git", "-C", "/r", "worktree", "remove", "/r/.claude/worktrees/one"]])
        self.assertIn("kept /r/.claude/worktrees/two: open session · open", out["output"])
        self.assertEqual(scn.call_count, 2)                                        # read again before each target


class EdgeCases5Test(unittest.TestCase):
    """The synchronous catalog read."""

    def tearDown(self):
        disk._state.update(data=None, at=0.0, running=False, again=False)      # leave nothing for other test files

    def test_transcripts_on_disk_are_listed_by_uuid(self):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "p1")); os.makedirs(os.path.join(root, "p2"))
        sid = "0b7f3c9e-1111-4222-8333-444455556666"
        for name in (sid + ".jsonl", "notes.jsonl", "x.txt"):
            open(os.path.join(root, "p1", name), "w").close()
        with mock.patch.object(disk.catalog, "PROJECTS", root):
            self.assertEqual(disk._transcript_sids(), {sid})
        with mock.patch.object(disk.catalog, "PROJECTS", os.path.join(root, "nonesuch")):
            self.assertEqual(disk._transcript_sids(), set())                        # no transcripts yet: empty, not an error
        with mock.patch.object(disk.catalog, "PROJECTS", root), mock.patch.object(disk.os, "listdir", side_effect=OSError("Permission denied")):
            self.assertRaises(OSError, disk._transcript_sids)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.srv.server_address[1]
        auth.PORT[0] = cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def call(self, path, body=None, token=None):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        if token:
            req.add_header("X-WL-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as ex:
            return ex.code, json.loads(ex.read() or b"{}")

    def test_routes(self):
        disk._state.update(data=None, at=0.0, running=False)
        code, st = self.call("/api/desk/disk")
        self.assertEqual(code, 200)
        for _ in range(50):                                     # the fixture is "measured" in the background
            code, st = self.call("/api/desk/disk")
            if st["measured"]:
                break
            time.sleep(0.1)
        self.assertEqual(len(st["categories"]), 5)
        self.assertEqual(self.call("/api/desk/disk_action", {"id": "npm"})[0], 403)
        code, body = self.call("/api/desk/disk_action", {"id": "npm"}, token=auth.TOKEN)
        self.assertEqual((code, "fixture" in body["error"]), (502, True))
        self.assertEqual(self.call("/api/desk/disk_action", {"id": "docker-volumes"}, token=auth.TOKEN)[0], 404)
        self.assertEqual(self.call("/api/desk/disk_measure", {})[0], 200)
        _, s = self.call("/api/desk/sessions")
        self.assertEqual(s["disk_free"], 41_200_000_000)                 # the fixture's, like the page


if __name__ == "__main__":
    unittest.main()
