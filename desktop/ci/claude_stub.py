"""A scripted ``claude`` for the build's test: tests/fake_claude.py, with an optional pause per call."""

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "src")]

import fake_claude  # noqa: E402

if "-p" in sys.argv:
    time.sleep(float(os.environ.get("FAKE_CLAUDE_DELAY", "0")))
sys.exit(fake_claude.main(sys.argv[1:]))
