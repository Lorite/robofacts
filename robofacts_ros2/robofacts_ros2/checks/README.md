# The gate checks of the ROS 2 backend

These scripts are the T-0 gate checks that a project gets when its backend is `ros2`. They follow the protocol of the general checks in `robofacts/robofacts/preflight/README.md`: one bash script per check, `key=value` arguments, one `PASS:`, `FAIL:` or `SKIP:` line, and the exit codes `0` (PASS), `1` (FAIL), `2` (usage error, also a no-go) and `3` (SKIP). The helper file `lib/common.sh` of this package is a superset of the general one: it adds the rate measurement and the ROS 2 helpers. The docs describe every check with its arguments: <https://lorite.github.io/robofacts/reference/gate-checks/>.

## The rules behind every check

- **A check that passed minutes ago proves nothing.** Every check samples fresh data when it runs, seconds before the trial.
- **"The node is up" is never evidence.** A check measures the data that actually flows. A camera node can be up and publish no frame.
- **A value that cannot be read is a FAIL, never a skip.** A battery that you cannot read is a battery that you cannot trust.
- **Presence is not effectiveness.** Prefer a health message or a data-continuity measurement over `ros2 node list`.
- **The gate fails as one.** Every check passes, or the trial does not start. A gate that cannot run has not passed (exit 2, never 0).

## The checks

| Check | Verifies | Notes |
|---|---|---|
| `topic_rate` | messages arrive on a topic at least at `min_hz` (and, with `max_hz`, below it) | `required=false` gives SKIP when the topic is absent. `max_hz` lets a rate identify a configuration, for example a camera build that streams at a lower rate on the same topic. `appear_s` (default 0) waits for a publisher that appears only when its source is ready |
| `topic_value` | a sensor stream is alive, not only flowing: the median of a field (`values[2]`, or a dotted path such as `pose.position.z`) over `window_s` is inside its limits, and with `vary=true` the field is not constant | a sensor that is stuck after a boot can still publish at full rate, so `topic_rate` passes while the values are frozen |
| `mocap_stream` | a motion-capture stream publishes at its full rate | a named wrapper over `topic_rate` (defaults: `/poses`, 85 Hz) |
| `camera_frames` | camera frames arrive, not only a camera node that is up | optional by default |
| `rigidbody_continuity` | the rigid body is in at least `min_pct` of the motion-capture frames | catches a name mismatch and a tracking dead zone |
| `rigidbody_near` | the rigid body is within `max_m` of a given point, seconds before the robot arms | a missing pose is a FAIL, never a SKIP |
| `estop_reachable` | the emergency-stop service is visible from this shell, and a running node offers it | run it in the shell that would send the stop |
| `ros_clean_slate` | nothing is left over from the previous run | `max_each` is the number of instances allowed. The check reports and does not kill: run `trials tool kill_ros.sh` before the launch |
| `node_present` | a node is in `ros2 node list` | deliberately weak, prefer a health or data check. A substring by default. `exact=true` needs the full node name: use it when a node with a similar name could satisfy the substring |
| `ros_param_equals` | a parameter of a running node equals `expected` (`ros2 param get`), numbers numerically, text without case | for a level that is a node parameter that no launch argument sets. An empty `expected`, an absent node or an unset parameter is a FAIL. It reads the value that the node reports, which is the requested value, not a measurement of the device |
| `rosout_report` | the `/rosout` messages of a node contain `present` and not `absent` | for a state that only the node can tell. No report at all is a FAIL, because silence would also read as "absent" |
| `dds_socket_buffer` | the kernel can give CycloneDDS the receive buffer that its active configuration requests | `net.core.rmem_max` is not persistent across reboots. When it falls back to the kernel default, the configured minimum becomes impossible and every node fails at `rmw_create_node`, so the gate would report absent nodes and dead topics instead of the cause. The check reads `$CYCLONEDDS_URI` and compares the doubled `SO_RCVBUF` that the kernel actually grants |
| `gz_world_matches` | exactly one Gazebo world advertises a clock on the gz transport, and it is `world=${world}` | a simulator start script (`px4-rc.gzsim` of PX4, for example) attaches to a world that already runs, so a leftover Gazebo server makes the trial run in the wrong world while the metadata records the requested one. `${world}` comes from the trial's factor values |

The robot adapters add the checks of one robot family. A project gets them when it enables the adapter in `trials.yaml` (`adapters: [crazyflie]`):

| Check | Adapter | Verifies |
|---|---|---|
| `battery` | crazyflie | the battery voltage is at least the threshold (unreadable is a FAIL) |
| `crazyflie_radio_battery` | crazyflie | the battery, read over the radio with cflib. A pre-launch check: it opens its own radio link, so it runs before the driver holds the radio |
| `drone_armable` | crazyflie | the drone is in a state where it can fly: not locked by an emergency stop, not tumbled, armable |
| `ekf_convergence` | crazyflie | the onboard estimate agrees with the motion-capture pose now |
| `graph_nav_localized` | spot | Spot is localized to its GraphNav map, not only running the map node |
| `px4_preflight_pass` | px4 | PX4 reports `pre_flight_checks_pass=true`: PX4 can refuse to arm while every stream still flows |

## A checklist entry

```json
{
  "text": "[HARD] The pose stream arrives at its full rate.",
  "check": "topic_rate",
  "args": {"topic": "/robot1/pose", "min_hz": "50"}
}
```

A text that starts with `[HARD]` cannot be overridden by the operator. `${name}` in an argument is filled from the checklist's `variables`, from `--var name=value` and from the trial's factor values. `"stage": "pre_launch"` runs an entry before the stack starts. `"speak"` is the sentence that the voice says when the entry fails. Without it, `gate_sentences.py` builds a sentence from the FAIL line for the common checks.

## Concurrent checks

The sets `PARALLEL_SAFE_CHECKS` and `SEQUENTIAL_CHECKS` in `robofacts_ros2/__init__.py` say which of these checks may share a batch, the second one with the reason. A new check runs alone until someone reads its code and classifies it, and `test_preflight_concurrency.py` fails until then.

## Commands

```bash
trials gate --checklist experiments/my_experiment/config/preflight_checklist.json --list      # the plan, nothing runs
trials gate --checklist experiments/my_experiment/config/preflight_checklist.json             # run it
bash checks/topic_rate.sh topic=/chatter min_hz=5                                              # one check alone, from this folder
```
