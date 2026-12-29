import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


@unittest.skipUnless(shutil.which("lsof"), "needs lsof")
class DeskShTest(unittest.TestCase):
    def test_stop_never_kills_someone_elses_listener(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        other = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
                                 cwd=tempfile.mkdtemp(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                if subprocess.run(["lsof", "-nP", "-t", "-iTCP:%d" % port, "-sTCP:LISTEN"],
                                  capture_output=True).stdout:
                    break
                time.sleep(0.1)
            r = subprocess.run([os.path.join(ROOT, "desk.sh"), "stop"], capture_output=True, text=True,
                               env=dict(os.environ, WL_PORT=str(port)), timeout=30)
            self.assertEqual(r.returncode, 1)
            self.assertIn("not this Worklog server", r.stderr)
            self.assertIsNone(other.poll())                            # still running
        finally:
            other.kill()
            other.wait()

    def test_stop_spares_a_lookalike_module_running_from_this_checkout(self):
        mods = tempfile.mkdtemp()
        with open(os.path.join(mods, "desktop_lookalike.py"), "w") as f:
            f.write("import http.server, sys\n"
                    "http.server.HTTPServer(('127.0.0.1', int(sys.argv[1])), http.server.SimpleHTTPRequestHandler).serve_forever()\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        other = subprocess.Popen([sys.executable, "-m", "desktop_lookalike", str(port)], cwd=ROOT,
                                 env=dict(os.environ, PYTHONPATH=mods),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(50):
                if subprocess.run(["lsof", "-nP", "-t", "-iTCP:%d" % port, "-sTCP:LISTEN"],
                                  capture_output=True).stdout:
                    break
                time.sleep(0.1)
            r = subprocess.run([os.path.join(ROOT, "desk.sh"), "stop"], capture_output=True, text=True,
                               env=dict(os.environ, WL_PORT=str(port)), timeout=30)
            self.assertEqual(r.returncode, 1)
            self.assertIsNone(other.poll())
        finally:
            other.kill()
            other.wait()


if __name__ == "__main__":
    unittest.main()
