"""Worklog tests. Everything runs on the invented dataset from
demo/make_desk_demo.py in a temporary directory: no real transcripts, no real
session registry, no `claude` calls (demo mode, summaries off, usage fixture).

    python3.11 -m unittest discover -s tests -t .          # without the SDK: SDK tests skip
    .venv/bin/python -m unittest discover -s tests -t .    # with claude-agent-sdk
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
DEMO = tempfile.mkdtemp(prefix="worklog-desk-test-")
subprocess.run([sys.executable, os.path.join(ROOT, "demo", "make_desk_demo.py"), DEMO],
               check=True, capture_output=True)
os.environ["WL_CONFIG"] = os.path.join(DEMO, "desk-demo.toml")
os.environ.pop("WL_LOG", None)
sys.path.insert(0, ROOT)
atexit.register(shutil.rmtree, DEMO, True)
