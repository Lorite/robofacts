"""The Spot adapter: Boston Dynamics Spot through spot_ros2.

UI: ``ui.lease_owners`` turns an action's echo of ``<robot>/status/leases`` into a table of who
holds each lease resource. No gate checks: a check of whether Spot is localized on its map
depends on the node that reports it, so it belongs to the project that runs that node.
"""

from robofacts_ros2.adapters.spot.ui import lease_owners as LEASE_TABLE  # noqa: E402,F401 (read by the web interface)

#: The default namespace of the robot the record profiles build topics from.
NAMES = {"spot_name": "spot"}

PARALLEL_SAFE_CHECKS: frozenset = frozenset()
SEQUENTIAL_CHECKS: dict = {}
GATE_SENTENCES: dict = {}
