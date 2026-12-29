import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from desk import config


class DeskLoadTest(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "worklog.toml")
        patches = [mock.patch.object(config, "PATH", self.path),
                   mock.patch.dict(config._cache, {"mtime": None, "cfg": None})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def write(self, text, mtime):
        with open(self.path, "w") as f:
            f.write(text)
        os.utime(self.path, (mtime, mtime))

    def load(self):
        with contextlib.redirect_stderr(io.StringIO()):
            return config.desk_load()

    def test_a_broken_file_keeps_the_last_good_settings(self):
        self.write('[desk]\npermission_mode = "default"\nmodel = "opus"\n', 1000)
        self.assertEqual(self.load()["desk"]["model"], "opus")
        self.write('[desk\npermission_mode = "default"\n', 2000)
        self.assertEqual(self.load()["desk"]["permission_mode"], "default")
        self.assertEqual(self.load()["desk"]["model"], "opus")

    def test_a_broken_file_on_first_load_asks_before_every_tool_call(self):
        self.assertEqual(config.DESK_DEFAULTS["desk"]["permission_mode"], "auto")
        self.write("[desk\n", 1000)
        self.assertEqual(self.load()["desk"]["permission_mode"], "default")
        self.assertEqual(config.DESK_DEFAULTS["desk"]["permission_mode"], "auto")   # the defaults are not touched


if __name__ == "__main__":
    unittest.main()
