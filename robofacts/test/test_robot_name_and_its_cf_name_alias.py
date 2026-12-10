"""`robot_name` is the robot name of the record profiles, and `cf_name` stays its alias (0.1.3).

Before 0.1.3 the core took the Crazyflie word `cf_name` in runner.yaml, in trials.yaml
`record_profiles`, as the `{cf_name}` placeholder and as `trials profiles --cf-name`. The
general word is `robot_name`. A project written with `cf_name` must keep working unchanged:
the same names, the same topics, the same plan and the same dry-run commands as its twin
written with `robot_name`.
"""
from __future__ import annotations

import re
import textwrap
from pathlib import Path

import pytest
import yaml

from robofacts import campaign_plan as cp, record_profiles as rp, trial_runner as tr
from test_process_backend import use_project, write_project

PROFILES = textwrap.dedent("""\
    profiles:
      logs:
        topics:
          - "experiments/plant/runs/plant.log"
          - "experiments/plant/runs/{cf_name}_old_spelling.log"
          - "experiments/plant/runs/{robot_name}_new_spelling.log"
    """)


def _project(root: Path, key: str, runner_key: str = "") -> Path:
    """The plant project of test_process_backend, recording the profile `logs`, with the robot
    named under `key` in trials.yaml and, when given, under `runner_key` in runner.yaml."""
    experiments = write_project(root)
    with (root / "trials.yaml").open("a", encoding="utf-8") as f:
        f.write(f"default_record_profile: logs\nrecord_profiles: {{{key}: rover1}}\n")
    (experiments / "common" / "config" / "record_profiles.yaml").write_text(PROFILES, encoding="utf-8")
    exp = experiments / "plant" / "config"
    runner = (exp / "runner.yaml").read_text(encoding="utf-8")
    runner = runner.replace("record_sources: [experiments/plant/runs/plant.log]\n", "")
    if runner_key:
        runner += f"{runner_key}: rover2\n"
    (exp / "runner.yaml").write_text(runner, encoding="utf-8")
    schema = yaml.safe_load((exp / "trial_metadata_schema.yaml").read_text(encoding="utf-8"))
    schema["fields"]["record_profile"]["enum"] = ["custom", "logs"]
    (exp / "trial_metadata_schema.yaml").write_text(yaml.safe_dump(schema), encoding="utf-8")
    common = experiments / "common" / "config" / "factors.yaml"
    factors = yaml.safe_load(common.read_text(encoding="utf-8"))
    factors["factors"]["record_profile"].update(levels=["custom", "logs"], default="logs")
    common.write_text(yaml.safe_dump(factors), encoding="utf-8")
    return experiments


@pytest.mark.parametrize("key", ["robot_name", "cf_name"])
def test_either_spelling_in_trials_yaml_sets_both_names(tmp_path, monkeypatch, key):
    experiments = _project(tmp_path / "proj", key)
    use_project(tmp_path / "proj", monkeypatch)
    assert rp.names(experiments) == {"robot_name": "rover1", "cf_name": "rover1"}
    assert rp.default_robot_name(experiments) == rp.default_cf_name(experiments) == "rover1"
    assert rp.build_topics("logs", experiments_root=experiments) == [
        "experiments/plant/runs/plant.log", "experiments/plant/runs/rover1_old_spelling.log",
        "experiments/plant/runs/rover1_new_spelling.log"]


def test_both_keyword_spellings_of_build_topics_fill_the_same_name(tmp_path, monkeypatch):
    experiments = _project(tmp_path / "proj", "robot_name")
    use_project(tmp_path / "proj", monkeypatch)
    new = rp.build_topics("logs", robot_name="rover9", experiments_root=experiments)
    assert new == rp.build_topics("logs", cf_name="rover9", experiments_root=experiments)
    assert new == rp.build_topics("logs", "rover9", experiments_root=experiments)
    assert "experiments/plant/runs/rover9_old_spelling.log" in new
    with pytest.raises(ValueError, match="different robots"):
        rp.build_topics("logs", robot_name="a", cf_name="b", experiments_root=experiments)


def test_two_different_robots_in_one_file_are_refused(tmp_path, monkeypatch):
    experiments = _project(tmp_path / "proj", "robot_name")
    use_project(tmp_path / "proj", monkeypatch)
    (tmp_path / "proj" / "trials.yaml").write_text(
        (tmp_path / "proj" / "trials.yaml").read_text(encoding="utf-8").replace(
            "{robot_name: rover1}", "{robot_name: rover1, cf_name: rover7}"), encoding="utf-8")
    with pytest.raises(ValueError, match="cf_name is the older spelling of robot_name"):
        rp.names(experiments)
    runner = experiments / "plant" / "config" / "runner.yaml"
    runner.write_text(runner.read_text(encoding="utf-8") + "robot_name: a\ncf_name: b\n", encoding="utf-8")
    with pytest.raises(tr.RunnerError, match="different robots"):
        tr.RunnerConfig.load("plant", experiments)


@pytest.mark.parametrize("runner_key", ["robot_name", "cf_name"])
def test_either_spelling_in_runner_yaml_is_the_runner_robot(tmp_path, monkeypatch, runner_key):
    experiments = _project(tmp_path / "proj", "robot_name", runner_key)
    use_project(tmp_path / "proj", monkeypatch)
    config = tr.RunnerConfig.load("plant", experiments)
    assert config.robot_name == config.cf_name == "rover2"


def _plan_and_dry_run(root: Path, monkeypatch, capsys, key: str, runner_key: str) -> str:
    experiments = _project(root, key, runner_key)
    use_project(root, monkeypatch)
    campaign = str(experiments / "plant" / "campaigns" / "rates.yaml")
    assert cp.main([campaign, "--experiments-root", str(experiments)]) == 0
    assert tr.main([campaign, "--experiments-root", str(experiments)]) == 0
    # The recording directories carry the second of the run, and the two runs may fall into
    # different seconds: compare everything else.
    return re.sub(r"\d{8}T\d{6}", "<stamp>", capsys.readouterr().out.replace(str(root), "<root>"))


def test_an_old_cf_name_project_plans_and_dry_runs_like_its_robot_name_twin(tmp_path, monkeypatch, capsys):
    old = _plan_and_dry_run(tmp_path / "old", monkeypatch, capsys, "cf_name", "cf_name")
    new = _plan_and_dry_run(tmp_path / "new", monkeypatch, capsys, "robot_name", "robot_name")
    assert old == new
    # runner.yaml's robot wins over trials.yaml's, in both spellings.
    assert "rover2_old_spelling.log" in old and "rover2_new_spelling.log" in old, old
    assert "rover1" not in old
