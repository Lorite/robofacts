"""The verify step ``verify_topic_rate``: a topic that drops out during the trial fails it.

The gate check ``topic_rate`` measures before the trial, so a camera that stopped halfway
passed it, and the message count of the template's verify step passed too (reported by a user
on 2026-12-22). The judgement is tested on plain numbers, without ROS. The tests at the end
write real MCAP bags and need rosbag2_py.
"""
from __future__ import annotations

import json
import random

import numpy as np
import pytest

from robofacts_ros2 import verify_topic_rate as vtr

NS = vtr.NS
T0 = 1_790_000_000 * NS          # a real epoch: float seconds would lose the nanoseconds here


def ticks(hz: float, begin_s: float, end_s: float) -> np.ndarray:
    """The receive times of a steady topic, in ns."""
    return T0 + (np.arange(begin_s, end_s, 1.0 / hz) * NS).astype(np.int64)


def judged(times, length_s=60.0, limits=("min_hz=8", "max_gap_ms=500"), **kwargs):
    return vtr.judge(vtr.parse_rule(["/cam", *limits]), times, T0, T0 + int(length_s * NS), **kwargs)


# --------------------------------------------------------------------------- #
# A healthy topic, and every way to lose it
# --------------------------------------------------------------------------- #
def test_a_steady_topic_passes():
    v = judged(ticks(10, 0.2, 60))
    assert v.status == "PASS", v.problems
    assert v.numbers["lowest_hz"] == pytest.approx(10, abs=0.21)
    assert v.numbers["longest_gap_ms"] == pytest.approx(100, abs=1)


def test_a_topic_that_stops_halfway_fails_and_says_when():
    """Between two of its messages there is no gap at all: only the time up to the end shows it."""
    v = judged(ticks(10, 0.2, 30), limits=("max_gap_ms=500",))
    assert v.status == "FAIL"
    assert "the last message came at 29.9 s" in v.problems[0] and "before the end" in v.problems[0]


def test_a_dropout_that_recovers_fails_although_the_mean_is_fine():
    t = ticks(10, 0, 60)
    t = t[(t < T0 + 20 * NS) | (t > T0 + 22 * NS)]
    assert len(t) / 60 > 9.6                                   # the mean rate over the bag hides it
    v = judged(t, limits=("max_gap_ms=500",))
    assert v.status == "FAIL" and "no message for 2" in v.problems[0] and "from 19.9 s" in v.problems[0]
    assert judged(t, limits=("min_hz=8",)).status == "FAIL"    # 6 Hz in the worst 5 s


def test_a_short_freeze_needs_max_gap_ms():
    """400 ms of a 50 Hz topic: 46 Hz remain in a 5 s window, which a rate limit accepts."""
    t = ticks(50, 0, 60)
    t = t[(t < T0 + 20 * NS) | (t > T0 + int(20.4 * NS))]
    assert judged(t, limits=("min_hz=45",)).status == "PASS"
    assert judged(t, limits=("min_hz=45", "max_gap_ms=100")).status == "FAIL"


def test_a_late_start_fails_unless_the_rule_says_from_first():
    t = ticks(10, 12, 60)
    v = judged(t, limits=("max_gap_ms=500",))
    assert v.status == "FAIL" and "the first message came at 12.0 s" in v.problems[0]
    assert judged(t, limits=("min_hz=8", "max_gap_ms=500", "from_first=true")).status == "PASS"
    # from_first moves only the start: a stop later still counts.
    assert judged(ticks(10, 12, 40), limits=("max_gap_ms=500", "from_first=true")).status == "FAIL"


def test_a_slower_stretch_fails_min_hz_and_a_faster_one_max_hz():
    slow = np.concatenate((ticks(10, 0, 20), ticks(5, 20, 30), ticks(10, 30, 60)))
    v = judged(slow, limits=("min_hz=8", "max_hz=12"))
    assert v.status == "FAIL" and len(v.problems) == 1 and "min_hz=8" in v.problems[0]
    fast = np.concatenate((ticks(10, 0, 20), ticks(20, 20, 30), ticks(10, 30, 60)))
    v = judged(fast, limits=("min_hz=8", "max_hz=12"))
    assert v.status == "FAIL" and len(v.problems) == 1 and "max_hz=12" in v.problems[0]


def test_the_exact_rate_is_not_a_violation():
    """A window counts exactly 50 messages of a 10 Hz topic in 5 s, neither 49 nor 51."""
    t = T0 + np.arange(0, 601) * (NS // 10)
    v = judged(t, limits=("min_hz=10", "max_hz=10", "max_gap_ms=100"))
    assert v.status == "PASS", v.problems


def test_no_message_and_a_missing_topic():
    assert judged(np.array([], dtype=np.int64)).status == "FAIL"
    missing = judged(None)
    assert missing.status == "FAIL" and "does not list this topic" in missing.problems[0]
    assert judged(None, limits=("min_hz=8", "required=false")).status == "SKIP"
    # required=false excuses a topic that the trial does not use, not one that sent nothing.
    assert judged(np.array([], dtype=np.int64), limits=("min_hz=8", "required=false")).status == "FAIL"


def test_the_skipped_start_and_end_are_not_judged():
    t = ticks(10, 0.9, 57)
    assert judged(t, limits=("max_gap_ms=500",), skip_end_s=3.0).status == "PASS"
    assert judged(t, limits=("max_gap_ms=500",), skip_end_s=0.0).status == "FAIL"
    assert judged(t, limits=("max_gap_ms=500",), skip_start_s=0.0, skip_end_s=3.0).status == "FAIL"


def test_a_recording_shorter_than_the_window_or_the_skip():
    assert judged(ticks(10, 0, 3), length_s=3.0).status == "PASS"
    v = judged(ticks(10, 0, 0.8), length_s=0.8)
    assert v.status == "FAIL" and "nothing is left to judge" in v.problems[0]


def test_min_span_s_finds_a_stop_that_ends_the_recording():
    """Every topic stopped together, so the recording ends there too: only the declared length tells."""
    t = ticks(10, 0, 30)
    assert judged(t, length_s=30.0).status == "PASS"
    v = judged(t, length_s=30.0, limits=("min_hz=8", "min_span_s=55"))
    assert v.status == "FAIL" and "cover only 28.9 s" in v.problems[0]


def test_a_topic_without_a_witness_gets_a_note():
    t = ticks(10, 0, 30)
    assert judged(t, length_s=30.0).notes == []
    v = judged(t, length_s=30.0, other_active=False)
    assert v.status == "PASS" and "min_span_s" in v.notes[0]
    assert judged(t, length_s=30.0, other_active=False, limits=("min_span_s=20",)).notes == []


def test_the_extremes_match_a_brute_force_search():
    """Random bursts and holes against a slow reference that shares no code with the step."""
    rng = random.Random(20261224)
    for _ in range(150):
        length = rng.randint(6, 40)
        times = np.array(sorted({rng.randrange(0, length) for _ in range(rng.randint(1, 30))}), dtype=np.int64)
        window = rng.randint(2, length)
        fewest, low_at, most, high_at = vtr.window_extremes(times, 0, length, window)
        x = times.tolist()
        starts = range(0, length - window + 1)
        lows = [sum(s < t <= s + window for t in x) for s in starts] + [sum(t < window for t in x)]
        highs = [sum(s <= t < s + window for t in x) for s in starts] + [sum(length - window < t <= length for t in x)]
        assert (fewest, most) == (min(lows), max(highs)), (x, length, window)
        assert 0 <= low_at <= length - window and 0 <= high_at <= length - window
        gap, gap_at = vtr.longest_gap(times, 0, length)
        edges = [0, *x, length]
        assert gap == max(b - a for a, b in zip(edges, edges[1:])) and gap_at in edges


# --------------------------------------------------------------------------- #
# The arguments: a mistake is an error, never an ignored limit
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("words, message", [
    (["/cam"], "no limit given"),
    (["/cam", "required=false"], "no limit given"),
    (["/cam", "min_hs=8"], "unknown key"),
    (["/cam", "min_hz=fast"], "needs a number"),
    (["/cam", "min_hz=0"], "above 0"),
    (["/cam", "min_hz=nan"], "above 0"),
    (["/cam", "min_hz=8", "min_hz=9"], "given twice"),
    (["/cam", "min_hz=9", "max_hz=8"], "is above max_hz"),
    (["/cam", "min_hz=8", "required=no"], "true or false"),
    (["/cam", "min_hz=8", "bags/t1"], "write the bag before"),
    (["min_hz=8"], "topic name first"),
])
def test_a_wrong_rule_is_refused(words, message):
    with pytest.raises(vtr.SpecError, match=message):
        vtr.parse_rule(words)


def test_the_leading_slash_is_optional():
    assert vtr.parse_rule(["cam", "min_hz=8"]).topic == "/cam"


def test_a_step_that_cannot_judge_exits_2(tmp_path, capsys):
    assert vtr.main([str(tmp_path), "--topic", "/cam", "min_hz=8"]) == 2
    assert "no metadata.yaml" in capsys.readouterr().err
    assert vtr.main([str(tmp_path), "--topic", "/cam", "min_hs=8"]) == 2


# --------------------------------------------------------------------------- #
# Real bags
# --------------------------------------------------------------------------- #
def write_bag(path, topics):
    """A real MCAP bag of std_msgs/String. ``topics`` = {name: times in ns}."""
    rosbag2_py = pytest.importorskip("rosbag2_py", reason="needs ROS 2")
    from rclpy.serialization import serialize_message
    from std_msgs.msg import String

    writer = rosbag2_py.SequentialWriter()
    writer.open(rosbag2_py.StorageOptions(uri=str(path), storage_id="mcap"),
                rosbag2_py.ConverterOptions("cdr", "cdr"))
    for name in topics:
        writer.create_topic(rosbag2_py.TopicMetadata(name=name, type="std_msgs/msg/String", serialization_format="cdr"))
    payload = serialize_message(String(data="x"))
    for t, name in sorted((int(t), name) for name, times in topics.items() for t in times):
        writer.write(name, payload, t)
    del writer
    return path


def run(capsys, *argv):
    rc = vtr.main([str(a) for a in argv])
    return rc, capsys.readouterr().out


def test_a_bag_with_a_camera_that_stops(tmp_path, capsys):
    bag = write_bag(tmp_path / "bag", {"/cam": ticks(10, 0, 15), "/poses": ticks(50, 0, 30), "/rosout": ticks(1, 0, 3)})
    rc, out = run(capsys, bag, "--topic", "/cam", "min_hz=8", "max_gap_ms=500", "--topic", "/poses", "min_hz=45")
    assert rc == 1
    lines = out.strip().splitlines()
    assert lines[0].startswith("PASS: /poses:") and lines[-1].startswith("FAIL: /cam:")      # the failure comes last
    assert "the last message came at 14.9 s" in lines[-1]
    assert run(capsys, bag, "--topic", "/poses", "min_hz=45", "max_gap_ms=100")[0] == 0


def test_a_bag_that_ends_with_its_only_steady_topic_gets_the_note(tmp_path, capsys):
    bag = write_bag(tmp_path / "bag", {"/cam": ticks(10, 0, 15), "/rosout": ticks(1, 0, 3)})
    rc, out = run(capsys, bag, "--topic", "/cam", "min_hz=8")
    assert rc == 0 and "NOTE: /cam: nothing else was recorded near its last message" in out
    rc, out = run(capsys, bag, "--topic", "/cam", "min_hz=8", "min_span_s=25")
    assert rc == 1 and "min_span_s=25" in out


def test_a_topic_that_the_bag_does_not_list(tmp_path, capsys):
    bag = write_bag(tmp_path / "bag", {"/poses": ticks(50, 0, 10), "/rosout": ticks(1, 0, 10)})
    assert run(capsys, bag, "--topic", "/cam", "min_hz=8")[0] == 1
    rc, out = run(capsys, bag, "--topic", "/cam", "min_hz=8", "required=false")
    assert rc == 0 and out.startswith("SKIP: /cam:")


def test_the_summary_is_one_json_line_and_never_fails(tmp_path, capsys):
    bag = write_bag(tmp_path / "bag", {"/cam": ticks(10, 0, 15), "/poses": ticks(50, 0, 30)})
    rc, out = run(capsys, bag, "--topic", "/cam", "min_hz=8", "--topic", "/poses", "min_hz=45", "--summary-json")
    assert rc == 0 and out.count("\n") == 1
    data = json.loads(out)
    assert data["/cam"]["status"] == "FAIL" and data["/cam"]["longest_gap_ms"] > 14_000
    assert data["/poses"]["status"] == "PASS" and data["/poses"]["mean_hz"] == pytest.approx(50, abs=0.5)
