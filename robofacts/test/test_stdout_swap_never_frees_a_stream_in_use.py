"""Replacing sys.stdout never frees an object that a print() in another thread still uses.

print() holds sys.stdout as a borrowed reference while it runs, in Python versions without the
fix of CPython gh-130163 (https://github.com/python/cpython/issues/130163, fixed in its main,
3.13 and 3.12 branches, none listed for 3.10). The runner replaces sys.stdout with its run-log
tee when a trial starts and puts the old stream back when it ends, while the pump threads of a
continuous session's stack keep printing. When the tee lost its last reference, a print() in a
pump thread used freed memory: the rare segmentation fault of a continuous session (a ROS 2
lifecycle test on 2026-11-26, and test_session_stack_output_race on Python 3.10 on 2026-12-21).

The runner, Explore and the web interface now replace sys.stdout through
remote_exec_utils.set_stdout (or keep_alive), which keeps the replaced objects alive. On
2026-12-21, with Python 3.10.22, the loop below crashed in 10 runs out of 10 without the
keep-alive and in 0 out of 10 with it. Python 3.14.4 did not crash either way. The loop runs in
a child process, so a crash fails this test instead of ending the whole test run.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
SOURCES = PACKAGE / "robofacts"

#: Fewer swaps than set_stdout keeps alive (4096), as in real use, where a trial makes four.
LOOP = textwrap.dedent("""\
    import io, sys, threading, time
    from robofacts import remote_exec_utils as rx

    class Tee:
        # A pure-Python stdout like the runner's tee: its write() runs Python code.
        def __init__(self, sink):
            self.sink = sink
        def write(self, text):
            self.sink.write(text)
            return len(text)
        def flush(self):
            pass

    sink = io.StringIO()
    rx.set_stdout(Tee(sink))
    stop = False

    def pump():
        # What a stack's pump thread did before 0.1.5, and any other thread may still do.
        while not stop:
            print("[stack] a line of the stack", flush=True)
            if sink.tell() > 1 << 20:
                sink.seek(0)

    threading.Thread(target=pump, daemon=True).start()
    for _ in range(int(sys.argv[1])):
        rx.set_stdout(Tee(sink))   # a trial starts or ends
        time.sleep(0)              # the printing thread runs between two swaps
    stop = True
    sys.stderr.write(f"{sys.argv[1]} swaps\\n")
""")
#: Newer releases of Python 3.12 and later have CPython's own fix, where a short run is enough
#: (and time.sleep(0) costs a switch interval there: 3000 swaps took 15 s on 3.14).
SWAPS, RUNS = (3000, 3) if sys.version_info < (3, 12) else (300, 1)


def test_stdout_swaps_survive_a_printing_thread():
    for attempt in range(RUNS):
        out = subprocess.run([sys.executable, "-c", LOOP, str(SWAPS)], cwd=PACKAGE, capture_output=True,
                             text=True, timeout=120, env={**os.environ, "PYTHONPATH": str(PACKAGE)})
        assert out.returncode == 0, (f"run {attempt + 1}: rc={out.returncode} (-11 or 139 is a "
                                     f"segmentation fault)\n{out.stderr[-2000:]}")
        assert f"{SWAPS} swaps" in out.stderr


def test_no_module_assigns_sys_stdout_directly():
    """Every replacement goes through set_stdout, or keep_alive before a redirect_stdout."""
    assignments = []
    for path in sorted(SOURCES.rglob("*.py")):
        if "skeleton" in path.parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.match(r"\s*sys\.stdout\s*=", line):
                assignments.append(f"{path.relative_to(PACKAGE)}:{number}: {line.strip()}")
    assert assignments == ["robofacts/remote_exec_utils.py:" + assignments[0].split(":")[1]
                           + ": sys.stdout = stream"], assignments
    app = (SOURCES / "ui" / "app.py").read_text(encoding="utf-8")
    assert app.count("rx.keep_alive(tee)") == app.count("contextlib.redirect_stdout(tee)") == 2
