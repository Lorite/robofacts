"""The failure report names the step that ended the attempt (checked on real reports, 0.1.5).

On 2026-12-21 the 619 failure reports of the trial archive (October to December 2026) were
read against their run logs. Gate, setup, action and verify failures named the right first
step. Five kinds of attempt did not:

- an interrupt (Ctrl-C, a stop, a killed runner) left no step in the trace: 25 reports said
  "No step in the trace failed", and 7 named the teardown's own stage 'teardown_done' instead
  of the stage the interrupt came in (that stage was fixed in November),
- a refusal at the operator steps or at the pose pause did the same (1 report),
- a required setup step that failed was followed by an "execution error" record and a failed
  "bag check" of a recorder that never started (9 of 9 reports),
- an attempt that ended before its run log was opened pointed at a run log that does not
  exist ("runs/unlabeled attempt.log", 10 reports),
- a process of the stack that died before the failing step was not mentioned (7 of 584).
"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from robofacts import campaign_spec as cs, trial_index as ti, trial_runner as tr
from test_process_backend import use_project, write_project

RADIO_CHECK = "import sys\nprint('the radio did not answer within 20 s')\nsys.exit(1)\n"


@pytest.fixture
def plant(tmp_path, monkeypatch):
    experiments = write_project(tmp_path / "proj")
    use_project(tmp_path / "proj", monkeypatch)
    yield experiments
    ti._recorder_at.cache_clear()


def _trial(experiments, **kwargs):
    factors = cs.load_factors("plant", experiments)
    config = tr.RunnerConfig.load("plant", experiments)
    trial = cs.TrialSpec("plant", {"rate": "slow"}, [], 1)
    return tr.run_trial(trial, factors, config, experiments / "plant" / "recordings",
                        dry_run=False, slim=False, campaign_name="rates", **kwargs)


def _ledger(experiments):
    path = experiments / "plant" / "runs" / tr.ATTEMPT_LEDGER_NAME
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _report(experiments):
    (path,) = (experiments / "plant" / "runs").glob("*.failure.md")
    text = path.read_text(encoding="utf-8")
    return text, text.split("## First failing step")[1].split("\n## ")[0]


def test_a_refusal_at_the_pose_pause_is_the_first_failing_step(plant):
    result = _trial(plant, pause_before_action=True, confirm_pose=lambda trial: False)
    assert result.status == "blocked"
    (row,) = _ledger(plant)
    assert row["trace"][-1]["step"] == "pose pause" and row["trace"][-1]["kind"] == "operator"
    text, first = _report(plant)
    assert "**pose pause** (operator)" in first and "not confirmed at the pose pause" in first
    assert "No step in the trace failed" not in text
    assert f"- Run log: `runs/{row['trial_label']}.log`" in text


def test_a_refusal_of_the_operator_steps_is_the_first_failing_step(plant):
    result = _trial(plant, operator_steps=[{"text": "Put the plant on its stand."}],
                    confirm_steps=lambda trial, steps: False)
    assert result.status == "blocked"
    (row,) = _ledger(plant)
    assert [s["step"] for s in row["trace"]] == ["operator steps"]
    text, first = _report(plant)
    assert "**operator steps** (operator)" in first
    # Nothing had a label yet, so no run log exists: the report does not point at one.
    assert "- Run log: none, the attempt ended before it had a label" in text


@pytest.mark.real_sleep
def test_an_interrupt_is_the_first_failing_step_with_the_stage_it_came_in(plant):
    def ctrl_c_at_the_pose_pause(trial):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _trial(plant, pause_before_action=True, confirm_pose=ctrl_c_at_the_pose_pause)
    (row,) = _ledger(plant)
    assert row["status"] == "interrupted"
    last = row["trace"][-1]
    assert last["step"] == "interrupted (SIGINT)" and last["kind"] == "interrupt"
    assert "after stage 'settled'" in last["note"] and last["t_s"] >= 0
    text, first = _report(plant)
    assert "**interrupted (SIGINT)** (interrupt)" in first
    assert "interrupted by the operator (SIGINT) after stage 'settled'" in first
    assert "No step in the trace failed" not in text


@pytest.mark.real_sleep
def test_a_failed_setup_step_is_the_only_failing_step(plant):
    exp = plant / "plant"
    (exp / "scripts" / "radio_check.py").write_text(RADIO_CHECK, encoding="utf-8")
    runner = exp / "config" / "runner.yaml"
    runner.write_text(runner.read_text(encoding="utf-8") + textwrap.dedent("""\
        setup_steps:
          - name: radio_check
            command: "python3 experiments/plant/scripts/radio_check.py"
        """), encoding="utf-8")
    result = _trial(plant)
    assert result.status == "failed" and result.bag_dir is None
    assert result.detail == "execution error: setup step 'radio_check' failed (rc=1)"
    (row,) = _ledger(plant)
    assert [(s["step"], s["ok"]) for s in row["trace"]] == [("setup:radio_check", False)]
    text, first = _report(plant)
    assert "**setup:radio_check** (setup)" in first and "the radio did not answer" in first
    # Before 0.1.5: "execution error (error): RunnerError" and "bag check (record): the
    # recorder left no data" followed as other failing steps, and a recording was named.
    assert "Other failing steps" not in text and "bag check" not in text
    assert "trial_metadata.json" not in text.split("## Evidence")[1]


def test_a_report_without_a_run_log_says_so():
    record = {"status": "blocked", "trial_label": "20261221T180000_rate-slow_rep01",
              "trace": [], "ts_start": "2026-12-21T18:00:00+00:00"}
    text = tr.failure_report(record, run_log_written=False)
    assert ("- Run log: none, the attempt ended before `runs/20261221T180000_rate-slow_rep01.log` "
            "was opened") in text
    assert "- Run log: `runs/20261221T180000_rate-slow_rep01.log`" in tr.failure_report(record)


def test_the_records_and_the_web_interface_link_the_failure_report(plant):
    """`trials records` prints the report under the attempt, and the web interface links it
    on the attempt's row and on its trial page."""
    from robofacts import trial_records as trec
    _trial(plant, pause_before_action=True, confirm_pose=lambda trial: False)
    (row,) = _ledger(plant)
    (record,) = [r for r in trec.load_records(plant, "plant", include_attempts=True)
                 if r.name == row["trial_label"]]
    assert record.failure_report == plant / "plant" / "runs" / f"{row['trial_label']}.failure.md"
    assert record.to_dict(plant)["failure_report"].endswith(f"runs/{row['trial_label']}.failure.md")
    assert f"      failure report: runs/{row['trial_label']}.failure.md" in trec.render([record])
    pytest.importorskip("flask")
    from robofacts.ui import app as ui_app
    client = ui_app.create_app(plant).test_client()
    page = client.get("/e/plant").get_data(as_text=True)
    import re
    assert re.search(r"<a href=\"[^\"]*" + re.escape(row["trial_label"]) + r"\.failure\.md\"[^>]*>failure report</a>", page), page[page.find("actions"):][:300]
    trial_page = client.get(f"/e/plant/t/{row['trial_label']}").get_data(as_text=True)
    assert ">failure report</a>" in trial_page


DYING_PLANT = '''\
#!/usr/bin/env python3
"""A stack whose sensor node dies while the trial runs, as ros2 launch reports it."""
import sys, time
print("[INFO] [sensor-1]: process started with pid [101]", flush=True)
time.sleep(0.2)
print("[ERROR] [sensor-1]: process has died [pid 101, exit code -11]", flush=True)
time.sleep(60)
'''


@pytest.mark.real_sleep
def test_a_stack_process_that_died_before_the_failing_step_is_in_the_report(plant, monkeypatch):
    """In 7 of 584 real failed attempts a node of the stack had died before the step that
    failed, and the report named only that step: an action whose service call timed out
    because the robot's driver had died 60 s earlier, for example. The report now lists the
    run-log lines that the backend's death_patterns match, from before the teardown."""
    from robofacts.backends import process as pb
    monkeypatch.setattr(pb.BACKEND, "death_patterns", (r"\[ERROR\] \[[^\]]+\]: process has died",))
    exp = plant / "plant"
    (exp / "scripts" / "plant.py").write_text(DYING_PLANT, encoding="utf-8")
    result = _trial(plant, pause_before_action=False)
    assert result.status == "failed", result.detail   # nothing wrote the log: no recording
    (row,) = _ledger(plant)
    assert row["stack_deaths"] == {"count": 1, "lines": [
        "[stack] [ERROR] [sensor-1]: process has died [pid 101, exit code -11]"]}
    text, first = _report(plant)
    assert "the run log shows 1 process(es) of the stack that died" in first
    assert "[stack] [ERROR] [sensor-1]: process has died" in first
    # A death during the teardown is the stop itself, and the scan stops at its marker.
    log = exp / "runs" / f"{row['trial_label']}.log"
    assert tr.TEARDOWN_STARTED in log.read_text(encoding="utf-8")
    with log.open("a", encoding="utf-8") as handle:
        handle.write("[stack] [ERROR] [other-2]: process has died [pid 102, exit code -2]\n")
    assert tr.stack_deaths(log, pb.BACKEND.death_patterns)["count"] == 1
    assert tr.stack_deaths(log, ()) is None
