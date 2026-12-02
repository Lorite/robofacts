"""verify_ext_pose_age: the drone's own locSrv.ageMs is the evidence of pose loss.

Born 2026-10-14. On the 2026-10-07 lab day the server's ``Motion capture rate
off`` warnings read like 1.2 s and 7 s gaps, and the bag proved them an artifact
(no /poses gap over 100 ms, on-board age max 2 ms). These tests pin the check
that reads the drone's report instead: healthy, a long stale run, a missing
topic that is required, and a missing topic that is not.

Two layers. The judging logic is pure and runs on any machine. The round trip
writes real MCAP bags with rosbag2_py and crazyflie_interfaces, so it needs the
ROS 2 dev container and is skipped elsewhere.
"""
import datetime as dt
import json

import pytest

from robofacts_ros2.adapters.crazyflie import verify_ext_pose_age as vea

RATE_HZ = 10.0
T0 = 1_791_370_000.0          # an arbitrary epoch second on the recorder's clock


def _series(n, age_ms=1.0, start=T0, stale=None):
    """n samples at 10 Hz. ``stale`` = (first index, count, age) overrides a run."""
    out = []
    for i in range(n):
        age = age_ms
        if stale and stale[0] <= i < stale[0] + stale[1]:
            age = stale[2]
        out.append((start + i / RATE_HZ, float(age)))
    return out


def _flags(n, fly_from, fly_to, start=T0):
    """n status samples at 10 Hz, IS_FLYING for indices [fly_from, fly_to)."""
    return [(start + i / RATE_HZ, fly_from <= i < fly_to) for i in range(n)]


# --------------------------------------------------------------------------- #
# Pure logic
# --------------------------------------------------------------------------- #
def test_flying_intervals_open_close_and_end_in_flight():
    flags = [(0, False), (1, True), (2, True), (3, False), (4, True)]
    assert vea.flying_intervals(flags) == [(1, 3), (4, float("inf"))]
    assert vea.flying_intervals([(0, False), (1, False)]) == []


def test_healthy_flight_passes_and_reports_max_and_median():
    verdicts = vea.evaluate({"cf": _series(240, 1.0)}, {"cf": _flags(240, 10, 230)},
                            require=["cf"])
    rc, lines = vea.report(verdicts, max_age_ms=200, min_consecutive=3)
    assert rc == 0
    (v,) = verdicts
    assert v.window == "airborne" and v.n_window == 220
    assert v.max_ms == 1.0 and v.median_ms == 1.0
    assert lines[0].startswith("VERIFY-OK") and "cf max 1 ms median 1 ms" in lines[0]


def test_long_stale_run_while_airborne_fails_with_its_duration():
    ages = _series(240, 1.0, stale=(100, 8, 450.0))
    verdicts = vea.evaluate({"cf": ages}, {"cf": _flags(240, 10, 230)}, require=["cf"])
    rc, lines = vea.report(verdicts, max_age_ms=200, min_consecutive=3)
    assert rc == 1
    (v,) = verdicts
    assert v.failed and v.longest_stale_samples == 8 and v.max_ms == 450.0
    assert lines[0].startswith("VERIFY-FAIL") and "8 consecutive samples" in lines[0]


def test_a_short_spike_under_the_declared_run_length_passes():
    ages = _series(240, 1.0, stale=(100, 2, 450.0))
    verdicts = vea.evaluate({"cf": ages}, {"cf": _flags(240, 10, 230)}, min_consecutive=3)
    assert not verdicts[0].failed and verdicts[0].longest_stale_samples == 2


def test_stale_ages_on_the_pads_are_not_a_flight_fault():
    # stale before takeoff (indices 0..9) and after landing (230..239) only
    ages = [(t, 900.0 if (i < 10 or i >= 231) else 1.0)
            for i, (t, _) in enumerate(_series(240))]
    verdicts = vea.evaluate({"cf": ages}, {"cf": _flags(240, 10, 230)})
    assert not verdicts[0].failed and verdicts[0].max_ms == 1.0


def test_threshold_and_run_length_are_declared_not_fixed():
    ages = _series(240, 1.0, stale=(100, 3, 150.0))
    flags = {"cf": _flags(240, 10, 230)}
    assert not vea.evaluate({"cf": ages}, flags, max_age_ms=200)[0].failed
    assert vea.evaluate({"cf": ages}, flags, max_age_ms=100, min_consecutive=3)[0].failed


def test_missing_topic_required_fails():
    verdicts = vea.evaluate({"lead": _series(50)}, {}, require=["lead", "follower"])
    rc, lines = vea.report(verdicts, max_age_ms=200, min_consecutive=3)
    assert rc == 1
    assert "follower" in lines[0] and "required" in lines[0]


def test_missing_topic_optional_reports_not_recorded_without_failing():
    rc, lines = vea.report(vea.evaluate({}, {}), max_age_ms=200, min_consecutive=3)
    assert rc == 0 and "not recorded" in lines[0]
    verdicts = vea.evaluate({}, {"cf": _flags(50, 5, 45)}, require_when_airborne=[])
    assert verdicts == []


def test_require_when_airborne_applies_only_to_a_drone_that_flew():
    grounded = vea.evaluate({}, {"cf": _flags(50, 99, 99)}, require_when_airborne=["cf"])
    assert not grounded[0].failed and grounded[0].reason == "not recorded"
    flew = vea.evaluate({}, {"cf": _flags(50, 5, 45)}, require_when_airborne=["cf"])
    assert flew[0].failed


def test_a_drone_that_never_flew_is_not_judged():
    ages = _series(50, 900.0)
    verdicts = vea.evaluate({"cf": ages}, {"cf": _flags(50, 99, 99)}, require=["cf"])
    assert not verdicts[0].failed and verdicts[0].window == "not_airborne"


def test_no_status_topic_judges_the_whole_bag():
    ages = _series(50, 1.0, stale=(20, 5, 300.0))
    verdicts = vea.evaluate({"cf": ages}, {})
    assert verdicts[0].window == "whole_bag" and verdicts[0].failed


def test_requirements_waived_for_sim_and_for_bags_before_the_declared_date():
    start = dt.datetime(2026, 7, 1, 12, tzinfo=dt.timezone.utc)
    assert vea.requirements_waived(start, dt.date(2026, 8, 17), None)
    assert vea.requirements_waived(start, None, "sim")
    assert vea.requirements_waived(start, dt.date(2026, 6, 1), "cpp") is None
    assert vea.requirements_waived(None, dt.date(2026, 8, 17), None) is None
    verdicts = vea.evaluate({}, {}, require=["cf"], waived="backend sim")
    assert verdicts == []


def test_comma_and_repeat_names():
    assert vea._names(["a,b", " c "]) == ["a", "b", "c"]
    assert vea._drone_of("/cfb2/ext_pose_age", vea.TOPIC_SUFFIX) == "cfb2"
    assert vea._drone_of("/a/b/ext_pose_age", vea.TOPIC_SUFFIX) is None
    assert vea._drone_of("/markerless_extpos_bridge/status", vea.STATUS_SUFFIX) == \
        "markerless_extpos_bridge"


# --------------------------------------------------------------------------- #
# The declared hold of a feeder (2026-12-02, hover trial 20261202T131053)
# --------------------------------------------------------------------------- #
# The real timeline: the bridge publishes its status at 1 Hz, "shadow" while mocap feeds the drone and "active" while it forwards the camera estimate, and "LATCHED:coast_exhausted ..." the moment the coast runs out (time T). The last fresh estimate is at T - 2.56 s. From then on the bridge re-publishes it with its own stamp, so the drone's age (10 Hz log) grows by 100 ms per sample from about 362 ms. IS_FLYING ends about 0.9 s after the last fresh estimate.
HOLD_S = 2.5
MAX_MS = 400.0
T_ACTIVE = T0 + 5.0               # takeover: the first "active" status
T_LATCH = T0 + 30.0               # the coast runs out
T_LAST_EST = T_LATCH - 2.56
FRESH_MS = 300.0                  # the vision pipeline's own age


def _bridge_status(until=T0 + 40.0):
    out, t = [], T0
    while t < until:
        if t < T_ACTIVE:
            out.append((t, "shadow est_rate=0.0Hz div=nanm"))
        elif t < T_LATCH:
            out.append((t, "active est_rate=18.0Hz div=0.014m p50=0.027"))
        t += 1.0
    out.append((T_LATCH, "LATCHED:coast_exhausted: no accepted estimate for 2.56 s "
                         "(coast_s 2.50) est_rate=0.0Hz"))
    out += [(T_LATCH + k, "LATCHED:coast_exhausted: no accepted estimate for 2.56 s")
            for k in range(1, int(until - T_LATCH))]
    return sorted(out)


def _coast_ages(after_latch, until=T0 + 40.0):
    """Ages every 100 ms (offset 50 ms from the status ticks). Before takeover mocap (5 ms), then the vision age, then the coast from T_LAST_EST. ``after_latch(dt, last)`` gives the age of a sample dt seconds after the latch, ``last`` being the last coast age."""
    out, last, i = [], None, 0
    while True:
        t = T0 + 0.05 + i * 0.1
        if t >= until:
            return out
        if t < T_ACTIVE:
            age = 5.0
        elif t < T_LAST_EST:
            age = FRESH_MS
        elif t < T_LATCH:
            age = 362.0 + 100.0 * round((t - T_LAST_EST - 0.04) / 0.1)
            last = age
        else:
            age = after_latch(t - T_LATCH, last)
        out.append((t, float(age)))
        i += 1


def _flags_until(t_land, start=T0 + 1.0, until=T0 + 40.0):
    """Status at 10 Hz, IS_FLYING from ``start`` until ``t_land``."""
    out, i = [], 0
    while T0 + i * 0.1 < until:
        t = T0 + i * 0.1
        out.append((t, start <= t < t_land))
        i += 1
    return out


def _hold(statuses=None, drones=None, hold_s=HOLD_S):
    return vea.HoldRule(intervals=vea.hold_intervals(_bridge_status() if statuses is None
                                                     else statuses),
                        hold_ms=hold_s * 1000.0, drones=drones)


def _mocap_back(dt, last):
    return 5.0


def test_hold_intervals_follow_the_latest_status_text():
    statuses = [(0, "shadow x"), (1, "active a"), (2, "active b"), (2.5, "LATCHED:x"),
                (3, "LATCHED:x"), (4, "active c")]
    assert vea.hold_intervals(statuses) == [(1, 2.5), (4, float("inf"))]
    assert vea.hold_intervals(statuses, "shadow") == [(0, 1)]
    assert vea.hold_intervals([]) == []


def test_the_incident_of_2026_12_02_fails_at_the_normal_limit_and_passes_under_the_hold():
    ages = {"cf": _coast_ages(_mocap_back)}
    flags = {"cf": _flags_until(T_LAST_EST + 0.9)}
    old = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3,
                       require_when_airborne=["cf"])
    assert old[0].failed and "above 400 ms" in old[0].reason
    (v,) = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3,
                        require_when_airborne=["cf"], hold=_hold())
    assert not v.failed, v.reason
    assert v.hold_limit_ms == 2900.0
    assert v.n_hold > 200 and v.max_hold_ms == v.max_ms and 1000.0 <= v.max_ms <= 1300.0
    rc, lines = vea.report([v], max_age_ms=MAX_MS, min_consecutive=3)
    assert rc == 0 and "under the hold limit 2900 ms" in lines[0]
    assert f"{v.n_hold} sample(s) under the hold limit 2900 ms (max {v.max_ms:.0f} ms)" in lines[1]
    summary = v.as_summary()
    assert summary["n_hold"] == v.n_hold and summary["max_hold_ms"] == v.max_ms
    assert summary["hold_limit_ms"] == 2900.0 and summary["ok"] is True


def test_a_full_coast_up_to_the_declared_hold_passes():
    # the drone flies through the whole coast and on, after mocap is back
    ages = {"cf": _coast_ages(_mocap_back)}
    (v,) = vea.evaluate(ages, {"cf": _flags_until(T_LATCH + 5.0)}, max_age_ms=MAX_MS,
                        min_consecutive=3, hold=_hold())
    assert not v.failed, v.reason
    assert 2700.0 <= v.max_hold_ms <= 2900.0


def test_an_age_above_the_hold_plus_the_normal_limit_fails_inside_a_hold():
    # the same coast against a declared hold of 0.9 s: limit 1300 ms
    ages = {"cf": _coast_ages(_mocap_back)}
    (v,) = vea.evaluate(ages, {"cf": _flags_until(T_LATCH + 5.0)}, max_age_ms=MAX_MS,
                        min_consecutive=3, hold=_hold(hold_s=0.9))
    assert v.failed
    assert "its limit (1300 ms under the declared hold of 0.90 s, 400 ms outside it)" in v.reason


def test_a_stale_run_outside_a_hold_still_fails_at_the_normal_limit():
    # mocap feeds (shadow) and stalls at 450 ms for 5 samples, a hold topic is present
    ages = [(t, 450.0 if T0 + 2.0 <= t < T0 + 2.5 else a) for t, a in _coast_ages(_mocap_back)]
    (v,) = vea.evaluate({"cf": ages}, {"cf": _flags_until(T0 + 4.0)}, max_age_ms=MAX_MS,
                        min_consecutive=3, hold=_hold())
    assert v.failed and "above 400 ms for 5 consecutive" in v.reason
    assert v.n_hold == 0 and v.max_hold_ms is None


def test_no_hold_topic_is_the_normal_rule():
    ages = {"cf": _series(240, 1.0, stale=(100, 8, 450.0))}
    flags = {"cf": _flags(240, 10, 230)}
    base = vea.evaluate(ages, flags, max_age_ms=200)
    empty = vea.evaluate(ages, flags, max_age_ms=200, hold=_hold(statuses=[]))
    assert base[0].failed and empty[0].failed and base[0].reason == empty[0].reason
    assert "hold_limit_ms" not in base[0].as_summary()
    assert empty[0].n_hold == 0


def test_the_hold_applies_only_to_the_drones_the_feeder_feeds():
    coast = _coast_ages(_mocap_back)
    ages = {"lead": coast, "other": coast}
    flags = {"lead": _flags_until(T_LATCH + 5.0), "other": _flags_until(T_LATCH + 5.0)}
    lead, other = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3,
                               hold=_hold(drones=["lead"]))
    assert not lead.failed and other.failed
    assert "hold_limit_ms" not in other.as_summary()


def test_the_edge_after_the_latch_carries_the_held_age_until_a_newer_pose():
    # mocap's first pose arrives 250 ms after the latch: three samples still carry the last coast age, unchanged, then the age drops. Under the normal limit that is a run of 3 and would fail. The carry-over judges them under the hold limit.
    def late_mocap(dt, last):
        return last if dt < 0.3 else 5.0
    ages = {"cf": _coast_ages(late_mocap)}
    flags = {"cf": _flags_until(T_LATCH + 5.0)}
    (v,) = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3, hold=_hold())
    assert not v.failed, v.reason
    held = vea.judged_under_hold(ages["cf"], _hold().intervals, MAX_MS)
    after = [h for (t, _), h in zip(ages["cf"], held) if t >= T_LATCH]
    assert after[:4] == [True, True, True, False]


def test_the_edge_after_the_latch_is_bounded_by_the_normal_limit():
    # mocap never comes back: the age stays at the last coast value. The carry-over covers 400 ms after the latch, then the normal limit fails the run.
    ages = {"cf": _coast_ages(lambda dt, last: last)}
    flags = {"cf": _flags_until(T_LATCH + 5.0)}
    (v,) = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3, hold=_hold())
    assert v.failed and "above 400 ms" in v.reason
    held = vea.judged_under_hold(ages["cf"], _hold().intervals, MAX_MS)
    after = [h for (t, _), h in zip(ages["cf"], held) if t >= T_LATCH]
    assert after[:5] == [True, True, True, True, False]


def test_the_edge_after_the_latch_ends_when_a_newer_but_stale_pose_arrives():
    # the age drops (a newer pose) but stays at 600 ms: that is the new feed's own staleness, judged under the normal limit at once
    ages = {"cf": _coast_ages(lambda dt, last: 600.0)}
    flags = {"cf": _flags_until(T_LATCH + 5.0)}
    (v,) = vea.evaluate(ages, flags, max_age_ms=MAX_MS, min_consecutive=3, hold=_hold())
    assert v.failed
    held = vea.judged_under_hold(ages["cf"], _hold().intervals, MAX_MS)
    after = [h for (t, _), h in zip(ages["cf"], held) if t >= T_LATCH]
    assert after[0] is False


# --------------------------------------------------------------------------- #
# Round trip through real bags (dev container)
# --------------------------------------------------------------------------- #
def _write_bag(path, drones, statuses=None, status_topic="/markerless_extpos_bridge/status"):
    """A real MCAP bag. ``drones`` = {name: (ages, flags)}, flags may be None.

    ``statuses`` (optional) = [(t, text)] written as std_msgs/String on ``status_topic``."""
    rosbag2_py = pytest.importorskip("rosbag2_py", reason="needs ROS 2 (dev container)")
    msgs = pytest.importorskip("crazyflie_interfaces.msg",
                               reason="needs crazyflie_interfaces (dev container)")
    from rclpy.serialization import serialize_message

    writer = rosbag2_py.SequentialWriter()
    writer.open(rosbag2_py.StorageOptions(uri=str(path), storage_id="mcap"),
                rosbag2_py.ConverterOptions("cdr", "cdr"))
    events = []
    for name, (ages, flags) in drones.items():
        writer.create_topic(rosbag2_py.TopicMetadata(
            name=f"/{name}/ext_pose_age", type="crazyflie_interfaces/msg/LogDataGeneric",
            serialization_format="cdr"))
        for t, age in ages:
            m = msgs.LogDataGeneric()
            m.values = [float(age), 0.0]          # the yaml may log more vars after ageMs
            events.append((t, f"/{name}/ext_pose_age", m))
        if flags is not None:
            writer.create_topic(rosbag2_py.TopicMetadata(
                name=f"/{name}/status", type="crazyflie_interfaces/msg/Status",
                serialization_format="cdr"))
            for t, flying in flags:
                s = msgs.Status()
                s.supervisor_info = (msgs.Status.SUPERVISOR_INFO_IS_FLYING if flying else 0) | 1
                events.append((t, f"/{name}/status", s))
    if statuses is not None:
        from std_msgs.msg import String
        writer.create_topic(rosbag2_py.TopicMetadata(
            name=status_topic, type="std_msgs/msg/String", serialization_format="cdr"))
        events += [(t, status_topic, String(data=text)) for t, text in statuses]
    for t, topic, m in sorted(events, key=lambda e: e[0]):
        writer.write(topic, serialize_message(m), int(t * 1e9))
    del writer
    return path


def _run(capsys, *argv):
    rc = vea.main([str(a) for a in argv])
    return rc, capsys.readouterr().out


def test_bag_healthy(tmp_path, capsys):
    bag = _write_bag(tmp_path / "healthy", {
        "lead": (_series(240, 1.0), _flags(240, 10, 230)),
        "follower": (_series(240, 2.0), _flags(240, 20, 220)),
    })
    rc, out = _run(capsys, bag, "--require", "lead,follower")
    assert rc == 0, out
    assert "lead max 1 ms median 1 ms" in out and "follower max 2 ms median 2 ms" in out


def test_bag_long_stale_run(tmp_path, capsys):
    bag = _write_bag(tmp_path / "stale", {
        "lead": (_series(240, 1.0, stale=(120, 15, 700.0)), _flags(240, 10, 230)),
    })
    rc, out = _run(capsys, bag, "--require", "lead", "--max-age-ms", "200",
                   "--min-consecutive", "3")
    assert rc == 1, out
    assert out.strip().splitlines()[0].startswith("VERIFY-FAIL: lead: pose age above 200 ms")


def test_bag_missing_topic_required(tmp_path, capsys):
    bag = _write_bag(tmp_path / "missing_req", {"lead": (_series(100), _flags(100, 5, 95))})
    rc, out = _run(capsys, bag, "--require", "lead", "--require", "cfb2")
    assert rc == 1, out
    assert "cfb2" in out.strip().splitlines()[0]


def test_bag_missing_topic_optional(tmp_path, capsys):
    bag = _write_bag(tmp_path / "missing_opt", {"lead": (_series(100), _flags(100, 5, 95))})
    rc, out = _run(capsys, bag, "--require", "lead")
    assert rc == 0, out
    rc, out = _run(capsys, bag, "--require", "lead", "--require", "cfb2",
                   "--backend", "sim")
    assert rc == 0 and "requirements waived" in out


def test_bag_expected_latency_is_added_to_the_threshold(tmp_path, capsys):
    # the position-only experiment's injected_latency_ms=180 level reads ~182 ms on board
    bag = _write_bag(tmp_path / "injected", {
        "lead": (_series(240, 1.0, stale=(10, 220, 260.0)), _flags(240, 10, 230)),
    })
    rc, out = _run(capsys, bag, "--require", "lead")
    assert rc == 1, out
    rc, out = _run(capsys, bag, "--require", "lead", "--expected-latency-ms", "180")
    assert rc == 0, out
    assert "threshold 380 ms" in out


def test_bag_summary_json_is_one_line_and_exits_zero_even_on_failure(tmp_path, capsys):
    bag = _write_bag(tmp_path / "summary", {
        "lead": (_series(240, 1.0, stale=(120, 15, 700.0)), _flags(240, 10, 230)),
    })
    rc, out = _run(capsys, bag, "--require", "lead,cfb2", "--summary-json")
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    summary = json.loads(lines[0])
    assert summary["ok"] is False
    assert summary["drones"]["lead"]["max_ms"] == 700.0
    assert summary["drones"]["cfb2"]["recorded"] is False


def test_bag_hold_topic_judges_the_coast_under_the_declared_hold(tmp_path, capsys):
    # the 2026-12-02 incident as a bag: the bridge status as std_msgs/String
    ages = _coast_ages(_mocap_back)
    flags = _flags_until(T_LAST_EST + 0.9)
    bag = _write_bag(tmp_path / "hold", {"lead": (ages, flags)}, statuses=_bridge_status())
    base = ("--require-when-airborne", "lead", "--max-age-ms", "400", "--min-consecutive", "3")
    rc, out = _run(capsys, bag, *base)
    assert rc == 1 and "pose age above 400 ms" in out, out
    hold = ("--hold-topic", "/markerless_extpos_bridge/status", "--hold-s", "2.5",
            "--hold-drones", "lead")
    rc, out = _run(capsys, bag, *base, *hold)
    assert rc == 0, out
    assert "under the hold limit 2900 ms" in out
    rc, out = _run(capsys, bag, *base, *hold, "--summary-json")
    summary = json.loads(out.strip().splitlines()[0])
    assert summary["ok"] is True and summary["hold"]["recorded"] is True
    assert summary["hold"]["limit_ms"] == 2900.0
    assert summary["drones"]["lead"]["n_hold"] > 200
    assert summary["drones"]["lead"]["max_hold_ms"] == summary["drones"]["lead"]["max_ms"]


def test_bag_without_the_hold_topic_keeps_the_normal_rule(tmp_path, capsys):
    ages = _coast_ages(_mocap_back)
    bag = _write_bag(tmp_path / "nohold", {"lead": (ages, _flags_until(T_LAST_EST + 0.9))})
    rc, out = _run(capsys, bag, "--max-age-ms", "400", "--hold-topic",
                   "/markerless_extpos_bridge/status", "--hold-s", "2.5")
    assert rc == 1 and "pose age above 400 ms" in out, out
    assert "not in the bag" in out
