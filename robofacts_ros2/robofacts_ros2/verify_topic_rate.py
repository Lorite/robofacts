#!/usr/bin/env python3
"""A verify step: did the recorded topics keep their rate during the whole trial?

The gate check ``topic_rate`` measures a topic for some seconds BEFORE the trial. A camera
or a motion capture stream that stops or pauses during the trial still passes it, and so
does a verify step that only counts messages. This step reads the recorded bag and judges
each topic from the start to the end of the recording.

    python3 -m robofacts_ros2.verify_topic_rate {bag} \\
        --topic /poses min_hz=85 max_gap_ms=200 \\
        --topic /camera/image_raw min_hz=20 max_gap_ms=500 required=false

Write the bag first, then one ``--topic`` per topic with its limits as ``key=value``, the
spelling of the gate checks:

    min_hz=<n>        the rate stays at or above n in EVERY window of --window-s seconds
    max_hz=<n>        the rate stays at or below n in every such window
    max_gap_ms=<n>    no pause between two messages is longer than n milliseconds
    min_span_s=<n>    the first and the last message are at least n seconds apart
    required=false    a topic that the bag does not list is a SKIP, not a FAIL
    from_first=true   judge from the topic's first message on, for a source that starts
                      sending only when it is ready (an estimator that initializes in motion)

Why a rate limit alone is not enough. A mean over the bag hides a dropout, so min_hz is
judged in every window, whichever moment it starts at. A pause much shorter than the window
still hides in it: a 400 ms freeze of a 50 Hz topic leaves 46 Hz in a 5 s window. max_gap_ms
finds it.

The start and the end count. The time from the start of the recording to a topic's first
message is a gap, and so is the time from its last message to the end of the recording. A
topic that stops halfway has no gap between two messages, only that last one. The recorder
subscribes to its topics one after the other, so --skip-start-s (default 1) leaves the first
second of the recording out.

What it cannot see. The recording ends at the last message of ANY topic. When every topic
stops at the same moment, or when the judged topic is the only one that sends steadily, the
bag looks like a shorter recording. The step prints a NOTE when nothing else was recorded in
the last second before the topic's last message. min_span_s closes that hole when the
trial's length is known, for example min_span_s={hover_time} from a factor.

The times are the recorder's receive times. A gap says that no message ARRIVED: the source
paused, or the network or the recorder lost messages. Which one it was is not in these times.

``--summary-json`` prints the numbers as one JSON line and always exits 0, for a
``metadata_probes`` entry with ``json: true``.

Exit 0 = every topic kept its limits. Exit 1 = one did not. Exit 2 = the step itself is wrong
(an unknown key, no bag). After a fix, ``trials reverify`` runs the step again on the bag.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import yaml

NS = 1_000_000_000
#: Another topic with a message this close to the judged topic's last one shows that the
#: recording was still running then.
WITNESS_NS = 1 * NS
_NUMBERS = ("min_hz", "max_hz", "max_gap_ms", "min_span_s")
_FLAGS = ("required", "from_first")


class SpecError(ValueError):
    """The step's arguments are wrong, or the bag cannot be read. Not a verdict on the trial."""


@dataclass(frozen=True)
class TopicRule:
    """The limits of one ``--topic``."""

    topic: str
    min_hz: Optional[float] = None
    max_hz: Optional[float] = None
    max_gap_ms: Optional[float] = None
    min_span_s: Optional[float] = None
    required: bool = True
    from_first: bool = False

    def limits(self) -> str:
        return ", ".join(f"{k}={getattr(self, k):g}" for k in _NUMBERS if getattr(self, k) is not None)


@dataclass
class Verdict:
    """What one topic did, and which limits it broke."""

    rule: TopicRule
    status: str = "PASS"                       # PASS | FAIL | SKIP
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    numbers: Dict[str, Any] = field(default_factory=dict)

    def fail(self, problem: str) -> None:
        self.status = "FAIL"
        self.problems.append(problem)


def parse_rule(words: Sequence[str]) -> TopicRule:
    """``["/poses", "min_hz=85"]`` -> TopicRule. Every mistake is an error, never ignored."""
    topic, *pairs = words
    if "=" in topic:
        raise SpecError(f"--topic needs the topic name first, got {topic!r}")
    values: Dict[str, Any] = {}
    for pair in pairs:
        key, sep, raw = pair.partition("=")
        if not sep:
            raise SpecError(f"--topic {topic}: expected key=value, got {pair!r} (write the bag before the first --topic)")
        if key in values:
            raise SpecError(f"--topic {topic}: {key} is given twice")
        if key in _NUMBERS:
            try:
                values[key] = float(raw)
            except ValueError:
                raise SpecError(f"--topic {topic}: {key} needs a number, got {raw!r}") from None
            if not (np.isfinite(values[key]) and values[key] > 0):
                raise SpecError(f"--topic {topic}: {key} must be above 0, got {raw!r}")
        elif key in _FLAGS:
            if raw not in ("true", "false"):
                raise SpecError(f"--topic {topic}: {key} is true or false, got {raw!r}")
            values[key] = raw == "true"
        else:
            raise SpecError(f"--topic {topic}: unknown key {key!r} (known: {', '.join(_NUMBERS + _FLAGS)})")
    rule = TopicRule(topic=topic if topic.startswith("/") else f"/{topic}", **values)
    if not rule.limits():
        raise SpecError(f"--topic {topic}: no limit given, so nothing would be checked (one of {', '.join(_NUMBERS)})")
    if rule.min_hz is not None and rule.max_hz is not None and rule.min_hz > rule.max_hz:
        raise SpecError(f"--topic {topic}: min_hz={rule.min_hz:g} is above max_hz={rule.max_hz:g}")
    return rule


# --------------------------------------------------------------------------- #
# The judgement: plain numpy on integer nanoseconds, no ROS
# --------------------------------------------------------------------------- #
def longest_gap(times: np.ndarray, start: int, end: int) -> Tuple[int, int]:
    """(gap, the moment it begins) in ns, the edges of the recording included."""
    edges = np.concatenate(([start], times, [end]))
    gaps = np.diff(edges)
    i = int(np.argmax(gaps))
    return int(gaps[i]), int(edges[i])


def window_extremes(times: np.ndarray, start: int, end: int, window: int) -> Tuple[int, int, int, int]:
    """(fewest, its start, most, its start): the message counts over every position of a window.

    The count changes only when an edge of the window passes a message, so the windows that begin
    at a message, at ``start`` or end at ``end`` hold both extremes. A window excludes one of its
    two edges, so a perfect 10 Hz topic counts exactly 50 messages in 5 s, not 51.
    """
    begins = times[times + window <= end]
    # Fewest: the windows (t, t + window], which leave out the message they begin at.
    low = np.searchsorted(times, begins + window, "right") - np.searchsorted(times, begins, "right")
    # Most: the windows [t, t + window), which hold it.
    high = np.searchsorted(times, begins + window, "left") - np.searchsorted(times, begins, "left")
    first = int(np.searchsorted(times, start + window, "left") - np.searchsorted(times, start, "left"))
    last = int(np.searchsorted(times, end, "right") - np.searchsorted(times, end - window, "right"))
    at = np.concatenate(([start], begins, [end - window]))
    low = np.concatenate(([first], low, [last]))
    high = np.concatenate(([first], high, [last]))
    i, j = int(np.argmin(low)), int(np.argmax(high))
    return int(low[i]), int(at[i]), int(high[j]), int(at[j])


def judge(rule: TopicRule, times: Optional[np.ndarray], bag_start: int, bag_end: int, *,
          window_s: float = 5.0, skip_start_s: float = 1.0, skip_end_s: float = 0.0,
          other_active: bool = True) -> Verdict:
    """The verdict on one topic. ``times`` are its receive times in ns, None when the bag does
    not list the topic. ``other_active``: another topic was recorded near this one's last message."""
    v = Verdict(rule)
    if times is None:
        if rule.required:
            v.fail("the bag does not list this topic: it was not recorded, or nobody advertised it")
        else:
            v.status = "SKIP"
            v.problems.append("the bag does not list this topic (required=false)")
        return v
    start, end = bag_start + int(skip_start_s * NS), bag_end - int(skip_end_s * NS)
    times = np.sort(np.asarray(times, dtype=np.int64))
    if rule.from_first and len(times):
        start = max(start, int(times[0]))
    if end <= start:
        v.fail(f"the recording is only {(bag_end - bag_start) / NS:.1f} s long, nothing is left to judge")
        return v
    inside = times[(times >= start) & (times <= end)]
    judged_s = (end - start) / NS
    v.numbers = {"messages": len(inside), "judged_s": round(judged_s, 3)}
    if not len(inside):
        v.fail(f"no message in the {judged_s:.1f} s that are judged ({len(times)} in the whole bag)")
        return v

    def at(t: int) -> str:
        return f"{(t - bag_start) / NS:.1f} s"

    window = min(int(window_s * NS), end - start)
    fewest, low_at, most, high_at = window_extremes(inside, start, end, window)
    low_hz, high_hz = fewest * NS / window, most * NS / window
    gap, gap_at = longest_gap(inside, start, end)
    span_s = float(inside[-1] - inside[0]) / NS
    v.numbers.update(mean_hz=round(len(inside) / judged_s, 3), lowest_hz=round(low_hz, 3),
                     highest_hz=round(high_hz, 3), window_s=round(window / NS, 3),
                     longest_gap_ms=round(gap / 1e6, 3), longest_gap_at_s=round((gap_at - bag_start) / NS, 3),
                     span_s=round(span_s, 3))
    if rule.min_hz is not None and low_hz < rule.min_hz:
        v.fail(f"{low_hz:.1f} Hz in the {window / NS:g} s from {at(low_at)} (min_hz={rule.min_hz:g})")
    if rule.max_hz is not None and high_hz > rule.max_hz:
        v.fail(f"{high_hz:.1f} Hz in the {window / NS:g} s from {at(high_at)} (max_hz={rule.max_hz:g})")
    if rule.max_gap_ms is not None and gap > rule.max_gap_ms * 1e6:
        if gap_at == inside[-1]:
            what = f"the last message came at {at(gap_at)}, {gap / 1e6:.0f} ms before the end"
        elif gap_at == start and inside[0] != start:
            what = f"the first message came at {at(int(inside[0]))}, {gap / 1e6:.0f} ms after the start"
        else:
            what = f"no message for {gap / 1e6:.0f} ms from {at(gap_at)}"
        v.fail(f"{what} (max_gap_ms={rule.max_gap_ms:g})")
    if rule.min_span_s is not None and span_s < rule.min_span_s:
        v.fail(f"the messages cover only {span_s:.1f} s (min_span_s={rule.min_span_s:g})")
    if not other_active and rule.min_span_s is None:
        v.notes.append(f"nothing else was recorded near its last message at {at(int(inside[-1]))}, so a topic that "
                       "stopped early looks the same as the end of the recording. Give min_span_s, or record "
                       "another steady topic")
    return v


# --------------------------------------------------------------------------- #
# The bag
# --------------------------------------------------------------------------- #
def bag_info(bag_dir: Path) -> Tuple[int, int, List[str]]:
    """(first message, last message, topics) from metadata.yaml, times in ns."""
    path = bag_dir / "metadata.yaml"
    if not path.is_file():
        raise SpecError(f"{bag_dir} has no metadata.yaml: not a bag, or the recorder did not finish it")
    info = yaml.safe_load(path.read_text(encoding="utf-8"))["rosbag2_bagfile_information"]
    start = int(info["starting_time"]["nanoseconds_since_epoch"])
    return (start, start + int(info["duration"]["nanoseconds"]),
            [t["topic_metadata"]["name"] for t in info["topics_with_message_count"]])


def _open(bag_dir: Path, topics: Sequence[str]):
    import rosbag2_py

    from robofacts_ros2.bag_io_utils import detect_storage_id

    reader = rosbag2_py.SequentialReader()
    reader.open(rosbag2_py.StorageOptions(uri=str(bag_dir), storage_id=detect_storage_id(bag_dir)),
                rosbag2_py.ConverterOptions("cdr", "cdr"))
    reader.set_filter(rosbag2_py.StorageFilter(topics=list(topics)))
    return reader


def receive_times(bag_dir: Path, topics: Sequence[str]) -> Dict[str, np.ndarray]:
    """The receive times in ns of each topic, in one pass and without decoding a message."""
    out: Dict[str, List[int]] = {t: [] for t in topics}
    if topics:
        reader = _open(bag_dir, topics)
        while reader.has_next():
            topic, _, t_ns = reader.read_next()
            out[topic].append(t_ns)
    return {t: np.asarray(v, dtype=np.int64) for t, v in out.items()}


def recorded_between(bag_dir: Path, topics: Sequence[str], begin: int, end: int) -> bool:
    """Does the bag hold a message of one of ``topics`` in [begin, end]?"""
    if not topics:
        return False
    reader = _open(bag_dir, topics)
    reader.seek(begin)
    return reader.has_next() and reader.read_next()[2] <= end


def verify(bag_dir: Path, rules: Sequence[TopicRule], **limits: float) -> List[Verdict]:
    start, end, listed = bag_info(bag_dir)
    times = receive_times(bag_dir, sorted({r.topic for r in rules} & set(listed)))
    verdicts = []
    for rule in rules:
        mine = times.get(rule.topic)
        other_active = True
        # Only a topic that sent the last message of the bag can hide a stop: for any other
        # topic a later message exists, and the time up to it is judged as a gap.
        if mine is not None and len(mine) and int(mine.max()) >= end:
            last = int(mine.max())
            other_active = recorded_between(bag_dir, [t for t in listed if t != rule.topic], last - WITNESS_NS, last)
        verdicts.append(judge(rule, mine, start, end, other_active=other_active, **limits))
    return verdicts


def describe(v: Verdict) -> List[str]:
    """The lines of one topic."""
    n = v.numbers
    measured = ""
    if "mean_hz" in n:
        measured = (f"{n['mean_hz']:.1f} Hz over {n['judged_s']:.1f} s, lowest {n['lowest_hz']:.1f} Hz and highest "
                    f"{n['highest_hz']:.1f} Hz in {n['window_s']:g} s, longest gap {n['longest_gap_ms']:.0f} ms "
                    f"at {n['longest_gap_at_s']:.1f} s")
    if v.status == "PASS":
        lines = [f"PASS: {v.rule.topic}: {measured} ({v.rule.limits()})"]
    else:
        lines = [f"{v.status}: {v.rule.topic}: {'; '.join(v.problems)}" + (f" [{measured}]" if measured else "")]
    return lines + [f"NOTE: {v.rule.topic}: {note}" for note in v.notes]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="verify_topic_rate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bag", type=Path, help="the bag directory ({bag} in runner.yaml)")
    ap.add_argument("--topic", action="append", nargs="+", required=True, metavar=("NAME", "key=value"),
                    help="a topic and its limits, once per topic")
    ap.add_argument("--window-s", type=float, default=5.0, help="the window of min_hz and max_hz (default 5)")
    ap.add_argument("--skip-start-s", type=float, default=1.0,
                    help="leave out this much at the start of the recording (default 1)")
    ap.add_argument("--skip-end-s", type=float, default=0.0,
                    help="leave out this much at the end of the recording (default 0)")
    ap.add_argument("--summary-json", action="store_true",
                    help="print the numbers as one JSON line and exit 0 (for metadata_probes)")
    a = ap.parse_args(argv)
    try:
        if a.window_s <= 0 or a.skip_start_s < 0 or a.skip_end_s < 0:
            raise SpecError("--window-s must be above 0, --skip-start-s and --skip-end-s at least 0")
        rules = [parse_rule(words) for words in a.topic]
        verdicts = verify(a.bag, rules, window_s=a.window_s, skip_start_s=a.skip_start_s, skip_end_s=a.skip_end_s)
    except SpecError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if a.summary_json:
        print(json.dumps({v.rule.topic: {"status": v.status, **v.numbers} for v in verdicts}))
        return 0
    # The failures last: the run log and the failure report show the end of the output.
    for v in sorted(verdicts, key=lambda v: v.status == "FAIL"):
        print("\n".join(describe(v)))
    return 1 if any(v.status == "FAIL" for v in verdicts) else 0


if __name__ == "__main__":
    sys.exit(main())
