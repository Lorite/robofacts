"""A continuous session's stack never writes into a run log that is being closed (0.1.5).

In a continuous session the stack outlives each trial: its pump thread keeps writing its
lines while the runner closes the trial's run log and opens the next one. Before 0.1.5 the
pump wrote into the trial's log through an unlocked tee (or, in quiet mode, into the file
itself), so a write could overlap the close. In quiet mode the first write after the close
raised, which ended the pump: the stack's pipe was then no longer drained, and the next
trial's run log held no stack line at all. (The rare segmentation fault of a continuous
session had another cause, a print() whose sys.stdout another thread replaced: see
test_stdout_swap_never_frees_a_stream_in_use. On 2026-12-21 the verbose case below crashed
that way on Python 3.10 before the fix.)

The run logs here are wrapped in a witness that notes a close during a write and a write
after the close. Each write sleeps 2 ms with the GIL released, and the stack prints faster
than that, so the pump thread is almost always inside a write when the runner closes a log.
On the code before 0.1.5 the witness notes overlaps in both modes, and the second run log of
a quiet session holds no stack line.
"""
from __future__ import annotations

import io
import textwrap
import threading
import time
from pathlib import Path

import pytest

from robofacts import campaign_plan as cp, campaign_spec as cs
from robofacts import remote_exec_utils as reu, trial_index as ti, trial_runner as tr
from test_process_backend import processes_in, use_project, write_project

CHATTY_PLANT = '''\
#!/usr/bin/env python3
"""The plant of test_process_backend, chatty: a line to its log every 50 ms for the recorder,
and a line on stdout about every half millisecond for the runner's pump thread."""
import argparse, itertools, time
from pathlib import Path
ap = argparse.ArgumentParser(); ap.add_argument("--rate"); ap.add_argument("--log", type=Path)
args = ap.parse_args()
args.log.parent.mkdir(parents=True, exist_ok=True)
last = 0.0
with args.log.open("a") as log:
    for n in itertools.count():
        print(f"chatter {n}", flush=True)
        if time.monotonic() - last > 0.05:
            log.write(f"tick {n} rate={args.rate}\\n"); log.flush(); last = time.monotonic()
        time.sleep(0.0005)
'''


class RaceWitness:
    """A run log that notes the two unsafe overlaps: a close while another thread writes, and
    a write after the close. Each write sleeps 2 ms first, releasing the GIL, to widen the
    window that an unserialized close would hit."""

    def __init__(self, real, problems: list) -> None:
        self._real, self._problems = real, problems
        self._writing = 0
        self._count = threading.Lock()

    @property
    def closed(self) -> bool:
        return self._real.closed

    def write(self, text):
        with self._count:
            self._writing += 1
        try:
            if self._real.closed:
                self._problems.append("write after close")
                raise ValueError("I/O operation on closed file.")
            time.sleep(0.002)
            return self._real.write(text)
        finally:
            with self._count:
                self._writing -= 1

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        if self._real.closed:
            self._problems.append("flush after close")
            raise ValueError("I/O operation on closed file.")
        self._real.flush()

    def close(self):
        with self._count:
            if self._writing:
                self._problems.append("close during a write")
        self._real.close()


@pytest.fixture
def witnessed_project(tmp_path, monkeypatch):
    """The process-backend project with a chatty stack, a campaign of two trials of one
    condition (a continuous session keeps the stack of the first), and witnessed run logs."""
    root = tmp_path / "proj"
    experiments = write_project(root)
    use_project(root, monkeypatch)
    (experiments / "plant" / "scripts" / "plant.py").write_text(CHATTY_PLANT, encoding="utf-8")
    (experiments / "plant" / "campaigns" / "twice.yaml").write_text(textwrap.dedent("""\
        name: twice
        experiment: plant
        describe: One condition twice, for a continuous session.
        repetitions: 2
        sweep:
          rate: [slow]
        """), encoding="utf-8")
    problems: list = []
    real_open = Path.open

    def open_(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if (self.parent.name == "runs" and self.suffix == ".log" and self.name != "plant.log"
                and mode in ("w", "a")):
            return RaceWitness(handle, problems)
        return handle

    monkeypatch.setattr(Path, "open", open_)
    yield experiments, problems
    ti._recorder_at.cache_clear()


@pytest.mark.real_sleep
@pytest.mark.parametrize("quiet", [True, False], ids=["quiet", "verbose"])
def test_a_continuous_session_never_writes_into_a_closing_run_log(witnessed_project, quiet):
    experiments, problems = witnessed_project
    campaign = cs.load_campaign(experiments / "plant" / "campaigns" / "twice.yaml", experiments, [])
    config = tr.RunnerConfig.load("plant", experiments)
    plan = cp.build_plan(campaign, ti.load_trials(experiments, "plant"), False)
    results = tr.run_plan(plan, config, experiments / "plant" / "recordings", dry_run=False,
                          slim=False, keep_stack=True, quiet_children=quiet,
                          pause_before_action=False)

    assert [r.status for r in results] == ["ran", "ran"], [r.detail for r in results]
    assert problems == [], f"{len(problems)} unsafe overlap(s), the first: {problems[:3]}"
    logs = sorted(p for p in (experiments / "plant" / "runs").glob("*.log") if p.name != "plant.log")
    assert [p.stem for p in logs] == sorted(r.bag_dir.name for r in results)
    second = logs[-1].read_text(encoding="utf-8")
    # The stack started in the first trial still writes into the second trial's log: its
    # pump thread survived the close of the first log and still drains the pipe.
    assert "[stack] chatter" in second
    launched = [any("plant.py" in " ".join(c) for c in r.commands) for r in results]
    assert launched == [True, False], "the second trial must reuse the first trial's stack"
    assert processes_in(experiments.parent, "plant.py") == "", "the session's stack was not stopped"


def test_a_quiet_sink_holds_the_lines_between_two_run_logs_and_writes_them_into_the_next():
    first, second = io.StringIO(), io.StringIO()
    sink = reu.LineSink(quiet=True, file=first, keep=3)
    sink.write_line("[stack] a")
    assert sink.detach() is first
    for name in "bcde":
        sink.write_line(f"[stack] {name}")
    sink.attach(second)
    sink.write_line("[stack] f")
    assert first.getvalue() == "[stack] a\n"
    assert second.getvalue() == ("[runner] 3 line(s) of this process from before this run log, "
                                 "1 older line(s) dropped:\n[stack] c\n[stack] d\n[stack] e\n[stack] f\n")


def test_a_failed_write_does_not_end_the_pump(tmp_path):
    """The pump keeps draining after its sink failed: a closed run log ended it before 0.1.5,
    and the process then blocked on a full pipe."""
    closed = io.StringIO()
    closed.close()
    proc = reu.start_background(["bash", "-c", "for i in $(seq 1 30000); do echo line-$i; done"],
                                None, cwd=tmp_path, label="stack", quiet_sink=closed)
    proc.wait(timeout=30)   # 30000 lines are more than a pipe holds: a dead pump would block it
    later = io.StringIO()
    for _ in range(100):
        proc.output_sink.attach(later)
        if "line-30000" in later.getvalue():
            break
        time.sleep(0.05)
    assert "[stack] line-30000" in later.getvalue()


def test_the_shared_run_log_waits_for_a_write_before_it_closes():
    """A close that arrives during a write waits for it, and a later write through the
    runner's tee reaches the console only."""
    witnessed: list = []
    log = reu.SharedFile(RaceWitness(io.StringIO(), witnessed))
    console = io.StringIO()
    tee = tr.RunLogTee(console, log)
    writer = threading.Thread(target=lambda: [tee.write(f"line {n}\n") for n in range(50)])
    writer.start()
    time.sleep(0.01)
    log.close()   # while the writer thread is inside RaceWitness.write
    writer.join()
    tee.write("\x1b[32mafter the close\x1b[0m\n")
    assert witnessed == []
    assert log.closed and console.getvalue().endswith("\x1b[32mafter the close\x1b[0m\n")
    with pytest.raises(ValueError):
        log.write("late\n")
