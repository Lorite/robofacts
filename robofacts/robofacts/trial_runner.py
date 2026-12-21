#!/usr/bin/env python3
"""Run the trials a campaign still needs.

Composes the pieces that already exist, in the order that real trials require:

    pre-flight gate -> launch (local or remote) -> record profile
      -> stop -> trial_metadata.json -> slim bag -> back into the index

Everything experiment-specific is declared, not coded: ``experiments/<name>/
config/runner.yaml`` says which launch file to bring up, how to execute one
trial, and how long to settle. The runner turns a campaign plan into commands and
runs them, so the same code drives every experiment and the web UI, which must be
a client of this, never a second implementation.

Two properties that are not negotiable
--------------------------------------
* **The gate is not optional.** A trial that cannot pass pre-flight is not run,
  unless the operator ticked the override, in which case the reason and the
  failing checks land in the bag's metadata.
* **Factor values are written into the trial metadata under their
  ``metadata_key``.** This is what closes the loop: without it, the bag this
  runner just produced would not be findable by the index or countable by the
  expander, and the campaign would ask for it again forever.

``--dry-run`` prints every command it would issue and touches nothing, which is
also how this is verified without hardware.

``--scratch`` flies ONE ad-hoc diagnostic flight through the campaign's own
apparatus (stack, T-0 gate, operator steps, recorder) but records it to
``bags_scratch/``, which the coverage index never reads. It exists because the
alternative is hand-built terminal panes, which cost a robot that silently never
started (no gate), a recorder pre-typed with an already-existing bag name, and an
operator juggling five panes mid-trial.

Every executed attempt, whatever its outcome, appends one JSON line to
``experiments/<name>/runs/attempts.jsonl`` (the attempt ledger):
a NO-GO leaves no bag and no metadata, so without the ledger a blocked or
failed attempt would exist only in a run log. The ledger is never read by the
coverage index or the planner.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import hashlib
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import yaml


from . import backend as backends
from . import bag_storage as bstore
from . import campaign_plan as cp
from . import campaign_spec as cs
from . import operator_voice as voice
from . import trial_index as ti
from .preflight_gate import PreflightGate  # noqa: E402

from . import roots
from . import run_marker


def __getattr__(name):
    """``EXPERIMENTS_ROOT`` and ``REPO_ROOT`` for callers of the old constants, resolved on access."""
    return roots.module_root_attribute(name)
RUNNER_CONFIG_NAME = "runner.yaml"

# ANSI colour for the runner's own narrative, which the operator reads at a glance.
# Enabled only when stdout is a real terminal, captured HERE because run_trial
# replaces sys.stdout with the run-log tee (whose isatty answer would be
# wrong). The tee strips the codes for the log sink, so run logs stay clean.
import re as _re
_ANSI_RE = _re.compile(r"\x1b\[[0-9;]*m")
_COLOR = sys.stdout.isatty()


def _c(code: str, text: str) -> str:
    """Wrap ``text`` in an ANSI colour when the terminal supports it.
    Codes: 32=green, 31=red, 33=yellow, 36=cyan; ';1' = bold."""
    return f"\x1b[{code}m{text}\x1b[0m" if _COLOR else text


class RunLogTee:
    """``sys.stdout`` while a trial runs: each write goes to the console stream and, without
    its ANSI colors, into the trial's run log.

    The pump threads of the stack, the aux launches and the recorder print through this tee
    while the main thread prints, and at the end the main thread closes the run log. The log
    is a remote_exec_utils.SharedFile, whose lock keeps every write apart from the close, so
    a thread that still holds this tee after the close writes to the console only.
    """

    def __init__(self, stream, log) -> None:
        self._stream, self._log = stream, log

    def write(self, text):
        log = self._log
        if log is not None:
            try:
                log.write(_ANSI_RE.sub("", text))
            except (OSError, ValueError):   # a closed or broken log: the console still gets it
                self._log = None
        return self._stream.write(text)

    def flush(self):
        self._stream.flush()


def _open_run_log(path: Path, mode: str):
    """The run log at ``path``, as a SharedFile for its several writers, or None."""
    from .remote_exec_utils import SharedFile
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        return SharedFile(path.open(mode, encoding="utf-8"))
    except OSError:
        return None


def _close_run_log(saved_stdout, log, sinks) -> None:
    """Put ``saved_stdout`` back and close a run log that several threads write.

    sys.stdout first, so new prints go to the console. The process sinks then let go of the
    log, so a quiet sink holds the lines that follow for the next log (LineSink). The close
    waits for a write in progress, and a later write through the tee goes to the console."""
    from .remote_exec_utils import set_stdout
    set_stdout(saved_stdout)   # the tee stays alive for a print() in progress elsewhere
    for sink in sinks:
        sink.detach()
    if log is not None:
        try:
            log.close()
        except OSError:
            pass


class RunnerError(Exception):
    """The runner configuration is unusable."""


class SetupStepFailed(RunnerError):
    """A required setup step failed. Its own step trace record holds the evidence, so the
    runner adds no second "execution error" record for it."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass
class RunnerConfig:
    experiment: str
    launch_package: str
    launch_file: str
    #: The three launch_* fields are the stack declaration of a backend that starts a
    #: package's launch file or executable. Demos and single-node stacks run an executable; real experiments are launch
    #: files. Making it explicit beats guessing from the file extension.
    launch_mode: str = "launch"
    #: Explicit topic list, when the experiment does not use a named record
    #: profile of the project's common/config/record_profiles.yaml.
    record_topics: List[str] = field(default_factory=list)
    action: str = ""
    #: Foreground commands run before the stack is launched (and before the T-0 gate):
    #: the "do this once, in order, or the trial is invalid" steps the run
    #: notebooks kept as their own cells (arm-camera mode, robot setup/
    #: stand, EKF priming). Each is {name, command, optional required: false}.
    setup_steps: List[Dict[str, Any]] = field(default_factory=list)
    #: The robots this experiment uses (runner.yaml ``robots:``) and the reset steps
    #: their robots.yaml entries declare (robot_resets.py), run after ``setup_steps`` and the
    #: pre-launch checks, before the campaign's setup steps and the launch.
    robots: List[Dict[str, Any]] = field(default_factory=list)
    robot_resets: List[Dict[str, Any]] = field(default_factory=list)
    #: Extra long-running launches started alongside the main stack and torn
    #: down with it (e.g. arm tracking). Each is {name, command}.
    aux_launches: List[Dict[str, Any]] = field(default_factory=list)
    #: Post-trial checks against the RECORDED BAG ({bag} placeholder), run once
    #: the recorder has stopped. A non-zero exit marks the trial failed and
    #: aborted. This exists because an action can exit 0 without the trial
    #: having happened: a latched firmware e-stop keeps a robot still, the
    #: action script still returns 0, and the runner would report a recorded
    #: trial. An exit code describes a process. Only the bag describes the
    #: experiment.
    verify_steps: List[Dict[str, Any]] = field(default_factory=list)
    #: Provenance probed on the host that flew, AFTER the trial, into the
    #: metadata under ``key`` (first line of stdout). Each is {key, command}.
    #: For example an autopilot SITL experiment, whose stack version (the autopilot
    #: checkout, the simulator release) is a fact about THAT
    #: experiment's apparatus, not about this repo's HEAD, which code_version
    #: already records. Never fatal, never a factor: a finished trial outranks
    #: a version string, and a firmware bump must not reopen every campaign cell.
    metadata_probes: List[Dict[str, Any]] = field(default_factory=list)
    settle_s: float = 3.0
    stop_grace_s: float = 2.0
    #: The recorder's storage format (runner.yaml ``record_storage``). Empty means the
    #: recorder's own default.
    record_storage: str = ""
    #: Optional live-view side launch (a viewer bridge), off by default —
    #: started only when the trial's steps enable it.
    livestream: str = ""
    #: The robot the record profiles name their topics after (runner.yaml ``robot_name``, or
    #: its older spelling ``cf_name``). None means the project's (trials.yaml
    #: record_profiles.robot_name), else an enabled adapter's default.
    robot_name: Optional[str] = None
    hosts: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    #: The working directory of every command this file declares. Resolved by
    #: roots.project_root() (flag, environment, trials.yaml, else the parent of
    #: the experiments root) unless runner.yaml says `project_root:`.
    project_root: Path = field(default_factory=lambda: roots.project_root())
    #: The experiments root this file was loaded from. The record profiles are read from it
    #: (``common/config/record_profiles.yaml``), so a runner given an explicit root records
    #: that project's topic sets, not the ones of the working directory's project.
    experiments_root: Optional[Path] = None
    source: Optional[Path] = None
    #: WHERE THE HEAVY BAG IS WRITTEN. None means the repo's
    #: experiments/<name>/bags, the default. "external" resolves through
    #: experiments/common/config/storage.yaml for the host that records, and an
    #: absolute path is used as a root directly. Declared per host under
    #: `hosts:` when it differs by machine, because the SSD is plugged into one
    #: of them and not the others.
    #: WHY IT IS A RUNNER SETTING AND NOT A FACTOR: a factor is an axis of the
    #: experiment and lands in the coverage grid. Which disk the bytes went to
    #: does not change what the trial measures, and an `internal` factor that no
    #: command consumes is refused by the config lint (L3) anyway. The value
    #: that WAS used is still recorded per trial, in `bag_storage` metadata.
    bags_root: Optional[str] = None
    #: --bags-root on the command line, which wins over both of the above.
    bags_root_override: Optional[str] = None
    #: True only for an experiment whose robots are all simulated. Required by
    #: a `gate` factor: its shadow and disabled levels let a trial
    #: run past a NO-GO, which is a measurement in simulation and a hazard on
    #: hardware. Lint L12 enforces the pairing statically.
    simulation: bool = False
    #: Whether runner.yaml SAYS `simulation:` at all. Every trial
    #: records its domain, so lint L14 requires the key: a missing one would
    #: make a simulated experiment's trials count as hardware.
    simulation_declared: bool = False
    #: Optional deadline on the ACTION, seconds. None (the default) changes
    #: nothing. When set, an action still running after this long gets SIGTERM
    #: through the same path as the UI's stop (a flight action treats a signal
    #: as "land now"), and the trial is aborted with the timeout as its reason.
    #: Without it, an action blocked on a dead server keeps the trial, and the
    #: recorder, open forever.
    action_timeout_s: Optional[float] = None
    #: The EXPLORE block (explore.py): which parameters the explore
    #: bridge may change from a viewer, and where it listens. Empty means the
    #: defaults, which explore.settings() decides from `simulation`: open in
    #: simulation, refused on hardware until this block is declared.
    explore: Dict[str, Any] = field(default_factory=dict)
    #: Whether runner.yaml SAYS `explore:` at all. On hardware the declaration
    #: is the opt-in, so an absent block and an empty one are not the same.
    explore_declared: bool = False
    #: The stack declaration as the backend's launcher parsed it (backend.Launcher.parse).
    #: Empty for a config built in code, which then uses the three launch_* fields above.
    stack: Dict[str, Any] = field(default_factory=dict)
    #: The backend this experiment's project names (trials.yaml ``backend:``). Empty means
    #: "resolve it from the experiments root, else the working directory".
    backend_name: str = ""

    def backend(self) -> "backends.Backend":
        """The backend that starts this experiment's stack and records its trials."""
        if self.backend_name:
            return backends.load(self.backend_name)
        return backends.active(self.experiments_root)

    @property
    def cf_name(self) -> Optional[str]:
        """The older name of ``robot_name`` (before 0.1.3), kept for existing readers."""
        return self.robot_name

    def stack_spec(self) -> Dict[str, Any]:
        """What the launcher's ``command`` receives: the parsed stack declaration."""
        return self.stack or {"package": self.launch_package, "file": self.launch_file,
                              "mode": self.launch_mode}

    def bags_root_for(self, host_level: Optional[Any]) -> Optional[str]:
        """The bags_root that applies to a trial running on ``host_level``."""
        if self.bags_root_override:
            return self.bags_root_override
        spec = self.hosts.get(str(host_level)) if host_level is not None else None
        if spec and spec.get("bags_root"):
            return str(spec["bags_root"])
        return self.bags_root

    def remote_target(self, host_level: Optional[Any]):
        """A RemoteTarget for this host level, or None to run locally.

        Built here rather than in runner.yaml so every experiment inherits the
        same container/setup conventions and only states what differs.

        ``local: true`` means "the runner is already inside the right dev
        container", which on a development machine is simply how the framework is used. A
        rig host's spec can additionally declare ``container_hostname`` (the
        hostname INSIDE its dev container): when the runner finds itself
        running there, the ssh+docker wrapper would be a loop back to the very
        place it already is, so it runs locally instead. Otherwise the runner
        would ssh from the rig to the rig, for example through a VPN name whose
        daemon is down, and hang. From inside the container there is no ssh key
        anyway, and from the host the alias resolution is a network dependency a
        trial should not have.

        A level the experiment does not declare is refused: running it on the runner's own
        machine without a word would let a trial labeled with the robot computer run on another
        computer. A level declared with no settings and no registry entry still runs
        locally.
        """
        if host_level is not None and str(host_level) not in self.hosts:
            raise RunnerError(
                f"execution host {host_level!r} is not declared in this experiment's runner.yaml "
                f"hosts: (declared: {sorted(self.hosts) or 'none'}). Add the level there; "
                f"its settings come from common/config/hosts.yaml.")
        spec = self.hosts.get(str(host_level)) if host_level is not None else None
        if not spec or spec.get("local", False):
            return None
        container_hostname = str(spec.get("container_hostname", "") or "")
        if container_hostname and socket.gethostname() == container_hostname:
            return None
        from .remote_exec_utils import RemoteTarget

        if not spec.get("host"):
            raise RunnerError(f"host spec {spec!r} has neither 'local: true' nor 'host'")
        workspace = Path(spec.get("workspace", self.project_root))
        # The two setup files a host names, else the backend's defaults for a host.
        ros_setup, ws_setup = self.backend().host_setup(spec, workspace)
        return RemoteTarget(
            host=str(spec["host"]),
            container=str(spec.get("container", "")),
            workspace=workspace,
            ros_setup=ros_setup,
            ws_setup=ws_setup,
            shell=str(spec.get("shell", "zsh")),
            env_setup=tuple(str(f) for f in spec.get("env_setup") or ()),
        )

    def local_setup(self, host_level: Optional[Any]) -> Optional[Tuple[str, List[str]]]:
        """(shell, files to source) for a trial that runs on THIS machine, or None.

        A runner inside the rig's container (``container_hostname``) or on a
        ``local: true`` host runs every command directly, so the host's setup
        files would never be sourced: the runner's own environment holds the
        base setup and the workspace but not an overlay such as a separately
        built estimator. The files a host spec NAMES (``ros_setup``, ``ws_setup``,
        ``env_setup``) are therefore sourced locally too. Defaults are not: the
        runner's environment already holds them, and a host spec that names no
        file keeps its commands unchanged.
        """
        spec = self.hosts.get(str(host_level)) if host_level is not None else None
        if not spec or self.remote_target(host_level) is not None:
            return None
        files = [str(spec[k]) for k in ("ros_setup", "ws_setup") if spec.get(k)]
        files += [str(f) for f in spec.get("env_setup") or ()]
        if not files:
            return None
        return str(spec.get("shell", "zsh")), files

    @classmethod
    def load(cls, experiment: str, experiments_root: Optional[Path] = None) -> "RunnerConfig":
        experiments_root = roots.experiments_root(experiments_root)
        path = experiments_root / experiment / "config" / RUNNER_CONFIG_NAME
        if not path.is_file():
            raise RunnerError(
                f"{experiment} has no config/{RUNNER_CONFIG_NAME}; the runner needs to be told "
                f"which launch file to bring up and how to execute one trial")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        from . import robot_resets as rr
        try:
            robots_decl = rr.parse_declaration(raw.get("robots"), str(path))
            robot_reset_steps = rr.reset_steps(experiments_root, robots_decl, str(path))
        except rr.RobotResetError as exc:
            raise RunnerError(str(exc)) from exc
        # The stack declaration belongs to the backend: its launcher says what is required.
        backend_name = backends.configured_name(experiments_root)
        try:
            stack = backends.load(backend_name).launcher.parse(raw, path)
        except backends.BackendError as exc:
            raise RunnerError(str(exc)) from exc
        # The experiment's levels, each filled from common/config/hosts.yaml (host_registry.py).
        from . import host_registry
        try:
            hosts = host_registry.resolve(host_registry.load(experiments_root),
                                          raw.get("hosts"), str(path))
        except host_registry.HostRegistryError as exc:
            raise RunnerError(str(exc)) from exc
        for level, spec in hosts.items():
            env_setup = spec.get("env_setup")
            if env_setup is not None and (not isinstance(env_setup, list)
                                          or not all(isinstance(f, str) and f for f in env_setup)):
                raise RunnerError(f"{path}: hosts.{level}.env_setup must be a list of file paths "
                                  f"to source, got {env_setup!r}")
        return cls(
            experiment=experiment,
            launch_package=str(stack.get("package", "")),
            launch_file=str(stack.get("file", "")),
            launch_mode=str(stack.get("mode", "launch")),
            stack=stack,
            backend_name=backend_name,
            # `record_sources` is the same list under the name that fits every backend.
            record_topics=list(raw.get("record_topics") or raw.get("record_sources") or []),
            action=str((raw.get("action") or {}).get("command", "")).strip(),
            setup_steps=_named_commands(raw.get("setup_steps"), "setup_steps", path),
            robots=robots_decl,
            robot_resets=robot_reset_steps,
            aux_launches=_named_commands(raw.get("aux_launches"), "aux_launches", path),
            verify_steps=_named_commands(raw.get("verify_steps"), "verify_steps", path),
            metadata_probes=_metadata_probes(raw.get("metadata_probes"), path),
            settle_s=float(raw.get("settle_s", 3.0)),
            stop_grace_s=float(raw.get("stop_grace_s", 2.0)),
            record_storage=str(raw.get("record_storage", "")),
            livestream=str(((raw.get("livestream") or {}).get("command", "")
                            if isinstance(raw.get("livestream"), dict)
                            else raw.get("livestream") or "")).strip(),
            robot_name=_runner_robot_name(raw, path),
            hosts=hosts,
            project_root=(Path(raw["project_root"]).expanduser() if raw.get("project_root")
                          else roots.project_root(experiments=experiments_root)),
            source=path,
            bags_root=(str(raw["bags_root"]) if raw.get("bags_root") else None),
            simulation=_strict_bool(raw.get("simulation", False), "simulation", path),
            simulation_declared="simulation" in raw,
            action_timeout_s=_positive_or_none(raw.get("action_timeout_s"), "action_timeout_s", path),
            explore=_explore_block(raw.get("explore"), path),
            explore_declared="explore" in raw,
            experiments_root=experiments_root,
        )


def _positive_or_none(value: Any, name: str, path: Path) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise RunnerError(f"{path}: {name} must be a positive number of seconds, got {value!r}")
    return float(value)


def _runner_robot_name(raw: Dict[str, Any], path: Path) -> Optional[str]:
    """runner.yaml's ``robot_name``, or its older spelling ``cf_name`` (before 0.1.3)."""
    from .record_profiles import one_robot_name

    try:
        return one_robot_name(raw, str(path))
    except ValueError as exc:
        raise RunnerError(str(exc)) from None


def _strict_bool(value: Any, name: str, path: Path) -> bool:
    """A safety-relevant flag must be a real YAML boolean, never a string."""
    if not isinstance(value, bool):
        raise RunnerError(f"{path}: {name} must be true or false, got {value!r}")
    return value


#: The keys an `explore:` block may carry, and what each must be.
EXPLORE_KEYS = {"param_whitelist": "a list of regular expressions",
                "topic_whitelist": "a list of regular expressions",
                "port": "a port number", "address": "an address to bind",
                "viewers": "a list of {name, command}",
                "actions": "a list of {name, command}",
                "jog": "a mapping with topic, max_speed_mps and optionally step_s, max_yaw_rate_rps, note"}


def _explore_block(raw: Any, path: Path) -> Dict[str, Any]:
    """runner.yaml's `explore:` block, checked for shape (explore.py gives it meaning).

    Refused here, at load time, rather than when the explore bridge starts: a
    misspelled key (`param_whitlist`) would otherwise fall back to the default
    silently, and on hardware the default is "no parameter may change".
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RunnerError(f"{path}: explore must be a mapping with "
                          f"{', '.join(EXPLORE_KEYS)}, got {raw!r}")
    unknown = sorted(set(raw) - set(EXPLORE_KEYS))
    if unknown:
        raise RunnerError(f"{path}: explore has unknown key(s) {', '.join(unknown)}; "
                          f"the known ones are {', '.join(EXPLORE_KEYS)}")
    out: Dict[str, Any] = {}
    for key in ("param_whitelist", "topic_whitelist"):
        if key not in raw:
            continue
        value = raw[key]
        if not isinstance(value, list) or not all(isinstance(p, str) and p for p in value):
            raise RunnerError(f"{path}: explore.{key} must be {EXPLORE_KEYS[key]}, got {value!r}")
        for pattern in value:
            try:
                _re.compile(pattern)
            except _re.error as exc:
                raise RunnerError(f"{path}: explore.{key} entry {pattern!r} is not a "
                                  f"regular expression ({exc})") from None
        out[key] = list(value)
    if "port" in raw:
        port = raw["port"]
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise RunnerError(f"{path}: explore.port must be a port number, got {port!r}")
        out["port"] = port
    if "address" in raw:
        if not isinstance(raw["address"], str) or not raw["address"]:
            raise RunnerError(f"{path}: explore.address must be an address, got {raw['address']!r}")
        out["address"] = raw["address"]
    if "viewers" in raw:
        # Windows for a human (a simulator GUI, RViz), started by Explore only.
        out["viewers"] = _named_commands(raw["viewers"], "explore.viewers", path)
    if "actions" in raw:
        # Buttons on the Explore run page: take off, fly a route, land.
        # Run by Explore only, one at a time, never by a trial.
        out["actions"] = _named_commands(raw["actions"], "explore.actions", path)
        names = [a["name"] for a in out["actions"]]
        twice = sorted({n for n in names if names.count(n) > 1})
        if twice:
            raise RunnerError(f"{path}: explore.actions names {', '.join(twice)} more than once; "
                              f"the run page starts an action by its name")
    if "jog" in raw:
        out["jog"] = _explore_jog(raw["jog"], path)
    return out


#: The keys of explore.jog, and the hard ceilings the runner never exceeds.
JOG_KEYS = ("topic", "max_speed_mps", "step_s", "max_yaw_rate_rps", "note")
JOG_MAX_STEP_S = 5.0


def _explore_jog(raw: Any, path: Path) -> Dict[str, Any]:
    """explore.jog: the velocity topic of the run page's jog pad and its limits.

    The limits are required, not defaulted: a jog pad publishes velocities, and
    how fast is a reviewed decision of the experiment, like a safety limit.
    """
    if not isinstance(raw, dict):
        raise RunnerError(f"{path}: explore.jog must be a mapping with {', '.join(JOG_KEYS)}")
    unknown = sorted(set(raw) - set(JOG_KEYS))
    if unknown:
        raise RunnerError(f"{path}: explore.jog has unknown key(s) {', '.join(unknown)}; "
                          f"the known ones are {', '.join(JOG_KEYS)}")
    topic = raw.get("topic")
    if not isinstance(topic, str) or not topic.startswith("/"):
        raise RunnerError(f"{path}: explore.jog.topic must be an absolute topic name, got {topic!r}")

    def positive(key, default=None, ceiling=None):
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 \
                or (value == 0 and key != "max_yaw_rate_rps"):
            raise RunnerError(f"{path}: explore.jog.{key} must be a positive number, got {value!r}")
        if ceiling is not None and value > ceiling:
            raise RunnerError(f"{path}: explore.jog.{key} may be at most {ceiling}, got {value!r}")
        return float(value)

    if "max_speed_mps" not in raw:
        raise RunnerError(f"{path}: explore.jog needs max_speed_mps (the fastest a press may move)")
    note = raw.get("note", "")
    if not isinstance(note, str):
        raise RunnerError(f"{path}: explore.jog.note must be text, got {note!r}")
    return {"topic": topic, "max_speed_mps": positive("max_speed_mps"),
            "step_s": positive("step_s", 1.0, JOG_MAX_STEP_S),
            "max_yaw_rate_rps": positive("max_yaw_rate_rps", 0.0),
            # What this robot does with a jog that the page cannot know (shown above the pad).
            "note": note.strip()}


def _named_commands(raw: Any, field_name: str, path: Path) -> List[Dict[str, Any]]:
    """Validate a list of {name, command} entries.

    Named, because a trial that fails half way through its setup must be able to
    say *which* step failed — "setup failed" over three robot commands is not a
    diagnosis.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RunnerError(f"{path}: {field_name} must be a list of {{name, command}}")
    steps = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict) or not str(entry.get("command", "")).strip():
            raise RunnerError(f"{path}: {field_name}[{i}] needs a non-empty 'command'")
        when = str(entry.get("when") or "always")
        if when not in cs.STEP_WHEN:
            raise RunnerError(f"{path}: {field_name}[{i}] when must be one of "
                              f"{', '.join(cs.STEP_WHEN)}, got {entry.get('when')!r}")
        steps.append({"name": str(entry.get("name", f"{field_name}_{i}")),
                      "command": str(entry["command"]).strip(),
                      "required": bool(entry.get("required", True)),
                      "when": when})
    return steps


#: What a repeated trial shows when every operator step of the campaign is ``when: first``.
#: The runner still waits once: the reset steps and the launch come next, and the operator
#: may still be standing at the robot that just finished.
REPEAT_READY_STEP = {"text": "Repeat trial: the previous one of this run has ended. Press Enter "
                             "when the area is clear and you are ready. The setup and reset "
                             "steps and the stack launch come next, then the T-0 gate.",
                     "run": "", "when": "repeat"}


def operator_steps_for(operator_steps: Optional[List[Dict[str, Any]]],
                       repeat: bool) -> List[Dict[str, Any]]:
    """The operator steps of one trial: the campaign's, filtered by ``when``. A repeat
    trial whose steps all drop out still gets the one ready step, so it pauses."""
    steps = cs.steps_for(list(operator_steps or []), repeat)
    if repeat and operator_steps and not steps:
        return [dict(REPEAT_READY_STEP)]
    return steps


def setup_steps_for(config: "RunnerConfig", campaign_setup: Optional[List[Dict[str, Any]]],
                    repeat: bool, robot_reset: bool = True) -> List[Dict[str, Any]]:
    """runner.yaml's setup steps, the robots' resets, then the campaign's, filtered by ``when``."""
    before, after = setup_groups(config, campaign_setup, repeat, robot_reset)
    return before + after


def setup_groups(config: "RunnerConfig", campaign_setup: Optional[List[Dict[str, Any]]],
                 repeat: bool, robot_reset: bool = True):
    """(runner.yaml's setup steps, then robot resets + the campaign's), filtered by ``when``.
    The pre-launch checks run between the two groups: after the runner's own steps,
    which clear a stale stack off the robot's link, and before the resets, which may take a
    minute (a radio power cycle and an access point coming back), so a low battery stops the
    trial in seconds."""
    resets = list(config.robot_resets) if robot_reset else []
    return (cs.steps_for(list(config.setup_steps), repeat),
            cs.steps_for(resets + list(campaign_setup or []), repeat))


def _metadata_probes(raw: Any, path: Path) -> List[Dict[str, Any]]:
    """Validate the {key, command} list of post-trial provenance probes."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RunnerError(f"{path}: metadata_probes must be a list of {{key, command}}")
    probes = []
    for i, entry in enumerate(raw):
        key = str((entry or {}).get("key", "")).strip() if isinstance(entry, dict) else ""
        command = str((entry or {}).get("command", "")).strip() if isinstance(entry, dict) else ""
        if not key or not command:
            raise RunnerError(f"{path}: metadata_probes[{i}] needs a non-empty 'key' and 'command'")
        if key.startswith("_"):
            raise RunnerError(f"{path}: metadata_probes[{i}] key {key!r} may not start with '_' "
                              f"(underscore keys are ignored by the contract validator)")
        as_json = entry.get("json", False)
        if not isinstance(as_json, bool):
            raise RunnerError(f"{path}: metadata_probes[{i}] json must be true or false")
        probes.append({"key": key, "command": command, "json": as_json})
    return probes


def run_metadata_probes(probes: List[Dict[str, Any]], hooks: "ProcessHooks", target,
                        cwd: Path, placeholders: Optional[Dict[str, Any]] = None
                        ) -> Dict[str, Any]:
    """Run each probe through ``sh -c`` on the trial's host; first stdout line per key.

    A probe that fails or prints nothing leaves its key ABSENT rather than
    writing an empty string: an honest hole is cheaper than a confident blank,
    and the contract marks these fields `required: false` for exactly that.

    ``json: true`` on a probe parses its first line as JSON.

    ``placeholders`` are the trial's factor values plus ``{bag}``
    and ``{arg_<name>}``, the same set the verify steps get, so a probe can ask
    about THIS trial (which namespace, which fault was realized). Only known
    names are replaced (``campaign_spec.substitute_known``), so a probe with
    literal braces of its own (``awk '{print $1}'``) runs exactly as before.
    """
    out: Dict[str, Any] = {}
    for probe in probes:
        key, command = probe["key"], probe["command"]
        if placeholders:
            command = cs.substitute_known(command, placeholders)
        try:
            completed = hooks.run_foreground(["sh", "-c", command], target, cwd=cwd, check=False)
        except Exception as exc:  # noqa: BLE001 - a finished trial outranks a probe
            print(f"[runner] metadata probe {key!r} failed ({exc}) - left absent")
            continue
        rc = getattr(completed, "returncode", 0)
        lines = [l.strip() for l in (getattr(completed, "stdout", "") or "").splitlines()
                 if l.strip()]
        if rc != 0 or not lines:
            print(f"[runner] metadata probe {key!r} rc={rc}, no value - left absent")
            continue
        if probe.get("json"):
            # Opt-in: the first line is parsed
            # as JSON, so a list or a mapping lands as one. Unparseable output
            # leaves the key absent, as a failed probe does.
            try:
                out[key] = json.loads(lines[0])
            except ValueError:
                print(f"[runner] metadata probe {key!r} printed no valid JSON - left absent")
            continue
        out[key] = lines[0]
    return out


def recording_placeholders(directory: Any, values: Iterable[str] = ()) -> Dict[str, str]:
    """The trial's recording directory as a placeholder: ``{recording}``, and ``{bag}``,
    the name from before the backends existed, which every project's commands use. A
    factor called ``recording`` keeps its own placeholder."""
    out = {"bag": str(directory)}
    if "recording" not in values:
        out["recording"] = str(directory)
    return out


def templated_command(template: str, trial: cs.TrialSpec, what: str,
                      **extra: Any) -> List[str]:
    """Fill {factor} placeholders from the trial's values, as the action does.

    ``extra`` adds non-factor placeholders — ``{bag}`` for the verify steps,
    which need to inspect what was just recorded. Each value stays inside the one argument
    its placeholder sits in (``campaign_spec.render_argv``).
    """
    try:
        return cs.render_argv(template, {**trial.values, **extra})
    except KeyError as exc:
        raise RunnerError(f"{what} references unknown factor {exc}") from exc


# --------------------------------------------------------------------------- #
# Command construction (pure — this is what --dry-run shows and tests assert)
# --------------------------------------------------------------------------- #
def launch_command(trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                   config: RunnerConfig) -> Optional[List[str]]:
    """The command that starts the stack for this trial, from the backend's launcher
    (None when the experiment declares no stack)."""
    try:
        return config.backend().launcher.command(config.stack_spec(), trial.launch_args(factors),
                                                 dict(trial.values))
    except backends.BackendError as exc:
        raise RunnerError(str(exc)) from exc


def record_command(trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                   config: RunnerConfig, bag_dir: Path) -> List[str]:
    recorder = config.backend().recorder
    options = {"storage": config.record_storage}
    if config.record_topics:
        # An explicit list beats a named profile for experiments whose topics are
        # not one of the project's named sets.
        return recorder.command(bag_dir, list(config.record_topics), options)

    from .record_profiles import build_topics, default_record_profile

    profile = None
    for name, value in trial.values.items():
        if name in factors and factors[name].maps_to.get("kind") == "record_profile":
            profile = str(value)
    if profile is None:
        profile = default_record_profile(config.experiments_root)
    if profile is None:
        # No fallback topic set here: a trial without a declared topic set must not record a
        # guess, because it would look finished and hold nothing.
        raise RunnerError(
            f"experiment {trial.experiment!r} declares no topics to record: add a factor with "
            f"maps_to kind record_profile, record_topics in runner.yaml, or "
            f"default_record_profile in trials.yaml")
    # The TRIAL's robot name wins over runner.yaml's default: a factor that
    # renames the robot also renames every one of its topics, and recording the
    # configured name instead would produce a bag full of topics that do not
    # exist — an empty bag that still looks like a finished trial.
    from .record_profiles import default_robot_name, one_robot_name

    robot_name = (one_robot_name(trial.launch_args(factors), "the trial's launch arguments")
                  or config.robot_name or default_robot_name(config.experiments_root))
    sources = build_topics(profile, robot_name=(str(robot_name) if robot_name else None),
                           experiments_root=config.experiments_root)
    return recorder.command(bag_dir, sources, options)


def action_command(trial: cs.TrialSpec, config: RunnerConfig,
                   extra: Optional[Dict[str, Any]] = None) -> List[str]:
    """The experiment-specific 'do the trial' step, templated on factor values.

    Declared in runner.yaml as e.g.
        action: {command: "python3 scripts/fly.py --shape {trajectory}"}
    so adding a factor to the command is a config edit, not a code change.

    ``extra`` adds the non-factor placeholders the runner owns, the same way
    the verify steps get them: ``{bag}`` (the trial's bag directory, so an
    action script can write its own record, e.g. a JSON file of the commanded
    waypoints, next to the bag it belongs to) and the resolved
    ``{arg_<name>}`` launch arguments. So the commanded reference of a motion
    is recorded by the action itself, not only in a server's log.
    """
    if not config.action:
        return []
    try:
        return cs.render_argv(config.action, {**trial.values, **(extra or {})})
    except KeyError as exc:
        raise RunnerError(f"action command references unknown factor {exc}") from exc


#: Longest trial id we will emit. ext4 allows 255 BYTES per path component, and
#: the id is a DIRECTORY whose contents are named after it - the recorder writes
#: ``<id>_0.<suffix>`` inside, and the slim tier appends ``_slim`` - so the id itself
#: must leave room. 200 is that, with headroom.
#:
#: This is not hypothetical tidiness. A few more factors can push a trial id
#: past 255 bytes, and the trial then dies mid-run with
#:   OSError: [Errno 36] File name too long
#: after the stack is up and the robot has been readied. Every factor added to an
#: experiment lengthens every id that varies it, so the ceiling has to be enforced
#: here rather than remembered by whoever adds the next axis.
MAX_TRIAL_ID_BYTES = 200


def bag_name(trial: cs.TrialSpec, factors: Dict[str, cs.Factor], stamp: str) -> str:
    """Timestamped, and carrying the non-default values so a directory listing
    is already readable without opening any metadata.

    Over ``MAX_TRIAL_ID_BYTES`` the factor section is truncated and an 8-hex
    digest of the FULL name is appended. Readability degrades; uniqueness does
    not, which is the property that matters - two trials differing only in a
    truncated-away factor still get different directories. The complete factor
    set is in trial_metadata.json either way, which is what the index reads.
    """
    parts = [stamp]
    for name in sorted(trial.non_defaults):
        parts.append(f"{name}-{trial.values[name]}")
    parts.append(f"rep{trial.repetition:02d}")
    full = "_".join(str(p).replace("/", "-").replace(" ", "") for p in parts)
    if len(full.encode("utf-8")) <= MAX_TRIAL_ID_BYTES:
        return full

    digest = hashlib.sha1(full.encode("utf-8")).hexdigest()[:8]
    head = f"{stamp}_"
    tail = f"_rep{trial.repetition:02d}_h{digest}"
    budget = MAX_TRIAL_ID_BYTES - len(head.encode()) - len(tail.encode())
    # Cut on the UTF-8 BYTES, never inside a character. A cut on characters can leave
    # 200 characters of a CJK level, 524 bytes, and the recorder then fails with
    # "File name too long". For an ASCII name both cuts are the same.
    middle = (full[len(head):full.rindex("_rep")].encode("utf-8")[:max(0, budget)]
              .decode("utf-8", errors="ignore").rstrip("_-"))
    return f"{head}{middle}{tail}"


def trial_metadata(trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                   config: RunnerConfig, extra: Optional[Dict[str, Any]] = None,
                   trial_id: Optional[str] = None) -> Dict[str, Any]:
    """Metadata for the bag, with every factor under its declared metadata_key.

    Without this the bag would be invisible to the index and uncountable by the
    expander, and the campaign would keep asking for a trial that already ran.

    `trial_id` must be the bag directory's own name. Re-deriving it from the
    clock at write time would put a *different* timestamp inside the bag than
    on it: every trial would drift by the length of the run, and the id
    written into rep01 could equal the directory name of rep02.
    """
    metadata: Dict[str, Any] = {
        "trial_id": trial_id or bag_name(
            trial, factors, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")),
        "experiment": config.experiment,
        "aborted": False,
        "repetition": trial.repetition,
        "non_default_factors": list(trial.non_defaults),
        # The resolved launch arguments, verbatim. Factor levels are semantic
        # ("airframe: patched"); this records what the rig was actually told —
        # e.g. WHICH mocap asset provided ground truth — so a bag can be
        # audited without re-reading the factor definitions of the day.
        "launch_args": trial.launch_args(factors),
    }
    for name, value in trial.values.items():
        factor = factors.get(name)
        if factor and factor.metadata_key:
            # An operator-realized factor the campaign does not name was never
            # staged or checked: its default is not written as a realized
            # condition. The key stays absent.
            if (factor.maps_to.get("kind") == "operator" and trial.named is not None
                    and name not in trial.named):
                continue
            metadata[factor.metadata_key] = value
    # The DOMAIN: simulation or hardware, so one condition can be
    # counted per domain across experiments (trial_index --condition-space).
    domain, basis = cs.trial_domain(trial.values, factors, config.simulation)
    metadata["domain"] = domain
    metadata["domain_basis"] = basis
    if trial.order:
        # The randomized position of this trial (campaign `order`): seed, block
        # and position, so the order is recoverable from every bag.
        metadata["order"] = dict(trial.order)
    metadata.update(extra or {})
    return metadata


# --------------------------------------------------------------------------- #
# Spoken operator cues
# --------------------------------------------------------------------------- #
#: What the runner says on its own on a HARDWARE experiment when the campaign
#: declares no ``voice_announce``. A simulated experiment says nothing unless
#: its campaign asks: an agent running a sim campaign at night must not talk
#: through a speaker. ``before_launch`` has no default because only
#: the campaign knows what the operator must do before the stack comes up.
DEFAULT_VOICE_ANNOUNCE: Dict[str, Optional[str]] = {
    "before_launch": None,
    "record_start": "Recording.",
    "record_end": "Recording stopped.",
    "gate_blocked": "The gate says no go. Nothing was recorded.",
    # Spoken on a GO, because an operator who stands at the robot would otherwise hear only
    # the NO-GO. On hardware the runner then waits for "go" (HARDWARE_GO_WORDS); without that
    # pause (--no-pause, or a simulation's plain Enter) the default is shortened to its first
    # sentence.
    "gate_passed": "The gate passed. Type go when you are ready.",
}

#: The words that start a hardware trial at the pose pause. ``go`` is the word the prompt
#: names. ``fly`` is the word of the versions before 0.1.3 and still works, so an operator's
#: habit and an older procedure stay valid.
HARDWARE_GO_WORDS = ("go", "fly")


def trial_is_hardware(trial: Any, factors: Optional[Dict[str, "cs.Factor"]], config: Any) -> bool:
    """Whether a trial moves real hardware: its domain, which is runner.yaml's `simulation`
    unless a factor level names a domain (campaign_spec.trial_domain).

    The pose pause, the spoken GO, the voice defaults and the run marker for the stop tools
    follow it, not runner.yaml's flag alone. Otherwise a factor level with `domain: hardware`
    in a `simulation: true` experiment would be refused without a terminal
    (hardware_trial_problems uses the domain) and then start on a plain Enter instead of the
    word go, and its run marker would say simulation, which the stop tools ignore.
    """
    domain, _basis = cs.trial_domain(getattr(trial, "values", None) or {}, factors or {},
                                     bool(getattr(config, "simulation", False)))
    return domain == "hardware"


def voice_plan(voice_cues: Optional[List[Any]], voice_announce: Any, *, simulation: bool,
               values: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What the runner will say during one trial (pure, so tests and dry runs share it).

    Returns ``{"cues": [operator_voice.Cue, ...] sorted by time,
    "announce": {moment: text or None}}``. ``{factor}`` placeholders in any
    text are filled from the trial's values, as in the operator steps.

    A campaign cue at 0 s replaces the DEFAULT ``record_start`` line, which
    would otherwise say "Recording." right before the campaign's own
    "Recording. Keep still.". An explicit ``record_start`` is always kept.
    """
    values = values or {}
    keys = cs.VOICE_ANNOUNCE_KEYS
    explicit: Dict[str, Any] = dict(voice_announce) if isinstance(voice_announce, dict) else {}
    if voice_announce is False:
        announce: Dict[str, Optional[str]] = {k: None for k in keys}
    else:
        announce = ({k: DEFAULT_VOICE_ANNOUNCE.get(k) for k in keys} if not simulation
                    else {k: None for k in keys})
        for key, text in explicit.items():
            if key in announce:
                announce[key] = str(text) if text not in (None, False, "") else None
    cues = voice.as_cues(voice_cues)
    if "record_start" not in explicit and any(c.at_s == 0 for c in cues):
        announce["record_start"] = None
    fill = lambda text: cs.substitute_known(text, values).strip()  # noqa: E731
    return {"cues": [voice.Cue(c.at_s, fill(c.text)) for c in cues],
            "announce": {k: (fill(v) if v else None) for k, v in announce.items()}}


def voice_plan_lines(plan: Dict[str, Any]) -> List[str]:
    """The plan as printed lines, in the order the trial would speak them."""
    announce = plan.get("announce") or {}
    lines: List[str] = []
    only = {"gate_blocked": "  (only on a NO-GO)", "gate_passed": "  (only on a GO)"}
    for moment in ("before_launch", "gate_blocked", "gate_passed", "record_start"):
        if announce.get(moment):
            lines.append(f"{moment}: {announce[moment]}" + only.get(moment, ""))
    for cue in plan.get("cues") or []:
        lines.append(f"+{cue.at_s:.1f} s: {cue.text}")
    if announce.get("record_end"):
        lines.append(f"record_end: {announce['record_end']}")
    return lines


def voice_target_line() -> str:
    """Where the cues go, or why they do not, for the runner's narrative."""
    if not voice.enabled():
        return f"voice OFF ({voice.ENV_SWITCH}): cues are printed only"
    host, port = voice.target()
    return f"voice cues go to {host}:{port} (UDP, {voice.ENV_HOST}/{voice.ENV_PORT})"


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #
@dataclass
class ProcessHooks:
    """The three process primitives, injectable so tests need no real stack.

    Defaults come from remote_exec_utils, which already encodes the hard-won
    behaviour: process groups via os.setsid, SIGINT -> SIGTERM -> SIGKILL
    escalation, and a remote pkill scoped by `kind` so stopping a recorder does
    not also kill the long-running launch on the same host.
    """
    start_background: Callable[..., Any] = None
    run_foreground: Callable[..., Any] = None
    stop_process: Callable[..., Any] = None
    #: The trial's action (remote_exec_utils.run_action: its own process group, and it ends
    #: before the teardown when the runner is interrupted). None uses run_foreground.
    run_action: Callable[..., Any] = None

    @classmethod
    def default(cls) -> "ProcessHooks":
        from .remote_exec_utils import (run_action, run_foreground, start_background,
                                        stop_remote_process)
        return cls(start_background=start_background, run_foreground=run_foreground,
                   stop_process=stop_remote_process, run_action=run_action)

    def with_local_setup(self, shell: str, files: List[str]) -> "ProcessHooks":
        """These hooks, with every LOCAL command run after sourcing ``files``
        (RunnerConfig.local_setup). Remote commands are wrapped by their target."""
        from .remote_exec_utils import local_setup_command
        start, run, act = self.start_background, self.run_foreground, self.run_action

        def start_background(cmd, target, **kwargs):
            return start(cmd if target is not None else local_setup_command(cmd, files, shell),
                         target, **kwargs)

        def run_foreground(cmd, target, **kwargs):
            return run(cmd if target is not None else local_setup_command(cmd, files, shell),
                       target, **kwargs)

        def run_action(cmd, target, **kwargs):
            return act(cmd if target is not None else local_setup_command(cmd, files, shell),
                       target, **kwargs)

        return dataclasses.replace(self, start_background=start_background,
                                   run_foreground=run_foreground,
                                   run_action=run_action if act is not None else None)

    def noting_groups(self, experiments_root: Path) -> "ProcessHooks":
        """These hooks, with the process group of every process they start (the stack, the
        aux launches, the recorder, the action) noted in the run marker. Each leads its own
        group and outlives a runner killed with ``kill -9``, so the next run must be able to
        tell that they still run."""
        start, act = self.start_background, self.run_action

        def start_background(cmd, target, **kwargs):
            proc = start(cmd, target, **kwargs)
            _note_process_group(experiments_root, kwargs.get("label") or "process", proc)
            return proc

        def run_action(cmd, target, **kwargs):
            watch = _ActionGroupWatch(experiments_root)
            try:
                return act(cmd, target, **kwargs)
            finally:
                watch.stop()

        return dataclasses.replace(self, start_background=start_background,
                                   run_action=run_action if act is not None else None)


def _note_process_group(experiments_root: Path, name: str, proc: Any) -> None:
    """Note the process group ``proc`` leads in the run marker. A process in another group
    (a fake of the tests, a remote action in the runner's own group) is not noted."""
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 1:
        return
    try:
        if os.getpgid(pid) != pid:
            return
    except OSError:
        return
    run_marker.note_group(experiments_root, name, pid)


class _ActionGroupWatch:
    """Note the action's process group while the action runs. remote_exec_utils.run_action
    starts the action and returns only when it has ended, so a thread finds the new process
    among the running foreground processes (remote_exec_utils._CURRENT_FOREGROUND, the list
    that a stop also reads)."""

    def __init__(self, experiments_root: Path):
        from . import remote_exec_utils as rx
        self._running = rx._CURRENT_FOREGROUND
        self._before = {id(p) for p in self._running}
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._watch, args=(experiments_root,),
                                        name="note-action-group", daemon=True)
        self._thread.start()

    def _watch(self, experiments_root: Path) -> None:
        while not self._done.is_set():
            for proc in list(self._running):
                if id(proc) not in self._before:
                    _note_process_group(experiments_root, "action", proc)
                    return
            self._done.wait(0.05)

    def stop(self) -> None:
        self._done.set()
        self._thread.join(timeout=1.0)


@dataclass
class TrialResult:
    trial: cs.TrialSpec
    bag_dir: Optional[Path]
    status: str                 # ran | blocked | failed | dry-run
    detail: str = ""
    commands: List[List[str]] = field(default_factory=list)
    #: The attempt ledger line this result produced (None for a dry run).
    ledger: Optional[Dict[str, Any]] = None
    #: The contract problems the runner wrote into trial_metadata.json ([] for none), or None
    #: when it wrote no metadata. Carried here because a remote trial's file is on the rig.
    contract_problems: Optional[List[str]] = None

    @property
    def recording_dir(self) -> Optional[Path]:
        """The trial's recording directory. ``bag_dir`` is the same value under the name
        from before the backends existed."""
        return self.bag_dir


#: Trial phases an operator may toggle per run. All on by default except the
#: livestream (a viewer bridge costs bandwidth on the rig's Wi-Fi). Turning a
#: phase off changes what the trial MEANS (a record-off trial can never count
#: as coverage), so the toggles are explicit here, not hidden in the config.
DEFAULT_STEPS = {"setup": True, "launch": True, "record": True,
                 "action": True, "livestream": False}


def tally(statuses: Iterable[str], unverified: int = 0) -> Dict[str, Any]:
    """The closing count every surface shows, computed in ONE place.

    Leads with the successes on purpose: "1 blocked, 0 failed" after two clean
    trials reads as "it crashed" at the rig. The CLI
    prints ``line`` and exits on ``bad``, and the web UI shows the same
    ``line`` on its run page, so the two can never disagree about how a batch
    went.

    ``unverified`` is how many of the trials that ran recorded metadata with contract
    problems (:func:`contract_problems`). Such a trial is recorded but never counts, and the
    next run records it again, so it is counted apart and not called OK. It
    does not make the batch ``bad``: the exit code stays what it was.
    """
    statuses = list(statuses)
    ran = sum(1 for s in statuses if s == "ran")
    unverified = min(max(int(unverified), 0), ran)
    ok = ran - unverified
    blocked = sum(1 for s in statuses if s == "blocked")
    failed = sum(1 for s in statuses if s == "failed")
    parts = [f"{ok} OK"]
    if unverified:
        parts.append(f"{unverified} recorded but unverified (contract problems)")
    parts += [f"{blocked} blocked", f"{failed} failed"]
    return {"total": len(statuses), "ok": ok, "unverified": unverified,
            "blocked": blocked, "failed": failed,
            "bad": bool(blocked or failed),
            "line": f"{len(statuses)} trial(s): " + ", ".join(parts)}


def contract_problems(result: "TrialResult") -> List[str]:
    """The contract problems (``_schema_problems``) that a trial which ran wrote into its
    ``trial_metadata.json``: the index calls such a trial unverified. Empty when there are none.

    The runner carries them on the result (TrialResult.contract_problems), so a trial recorded
    on another host is counted too (before 0.1.5 only the local file was read, and a remote
    trial with contract problems was called OK). A result without them, made by other code,
    falls back to the file on this machine."""
    if result.status != "ran" or result.bag_dir is None:
        return []
    known = getattr(result, "contract_problems", None)
    if known is not None:
        return [str(p) for p in known]
    try:
        metadata = json.loads((Path(result.bag_dir) / "trial_metadata.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    problems = metadata.get("_schema_problems") if isinstance(metadata, dict) else None
    return [str(p) for p in problems] if isinstance(problems, list) else []


def speak_gate_reasons(result: Any, limit: int = 3) -> List[str]:
    """Speak up to ``limit`` failed checks of a NO-GO in plain sentences: the operator at
    the robot cannot read the screen, and "The gate says no go" alone would send them to the
    screen for every block. Silent when the voice is off."""
    from . import gate_speech
    items = list(getattr(result, "failed_items", None) or [])
    lines = gate_speech.sentences(items, limit=limit)
    for line in lines:
        voice.speak(line, prefix="[voice] gate reason: ")
    return lines


class _KeepUnknown(dict):
    # A step may name a factor ("SET THE LIGHTS TO `{lighting}`") so the
    # operator reads the trial's own level; a brace that is not a factor
    # stays as written instead of raising.
    def __missing__(self, key):
        return "{" + key + "}"


def step_text(step: Dict[str, Any], values: Dict[str, Any]) -> str:
    """The text of an operator step or a live step with the trial's factor values filled in.

    A text that the filling cannot handle (literal braces, a positional field, an attribute
    of a placeholder) is shown as written: printing a step must never stop a trial.
    """
    text = str(step.get("text", "")).strip()
    try:
        return text.format_map(_KeepUnknown(values))
    except (ValueError, IndexError, KeyError, AttributeError, TypeError):
        return text


def print_live_steps(trial: cs.TrialSpec, live_steps: Optional[List[Dict[str, Any]]]) -> None:
    """Print the campaign's ``operator_live_steps`` for this trial. Never waits.

    The web interface shows them on the run page from the start of the run. The command line
    prints them when the trial starts, before the setup steps and the stack, with the trial's
    factor values filled in as in the operator steps, so the run log holds them too. The
    operator does them while the trial runs, so nobody confirms them, with a terminal or
    without one. A step with a ``run`` command also shows the one-liner that the web
    interface's button runs, for the operator to run by hand.
    """
    if not live_steps:
        return
    from . import campaign_live_steps
    commands = {row["index"]: row["cmd"] for row in campaign_live_steps.annotate(live_steps)}
    print(_c("35;1", f"[runner] LIVE STEPS for {trial.describe()}: do these while the trial "
                     f"runs. The runner does not wait for them, and a missed live step means "
                     f"running the trial again."))
    for i, step in enumerate(live_steps):
        first, *rest = step_text(step, trial.values).splitlines() or [""]
        print(f"  {_c('35;1', f'{i + 1}.')} {_c('1', first)}")
        for line in rest:
            print(f"     {line}")
        if commands.get(i):
            print(f"     command: {cs.substitute_known(commands[i], trial.values)}")


def confirm_operator_steps_tty(trial: cs.TrialSpec,
                               operator_steps: List[Dict[str, Any]]) -> bool:
    """The CLI's confirmation surface: print the steps, wait for Enter.

    Waits only at a real terminal. A non-tty caller (a headless run, CI) passes
    through, but the steps are printed first, with a line that says nobody
    waited for them. A hardware run reaches this without a
    terminal only with --no-pause (hardware_trial_problems).
    Callers with their OWN confirmation surface (the web UI) do not use this:
    they hand ``run_trial``/``run_plan`` a ``confirm_steps`` callable instead,
    because blocking on this process's stdin from a browser-driven worker
    thread waits on a terminal nobody is watching.
    """
    tty = _stdin_is_tty()
    print(_c("36;1", f"\n[runner] OPERATOR STEPS for {trial.describe()}"))
    for i, step in enumerate(operator_steps, 1):
        first, *rest = step_text(step, trial.values).splitlines() or [""]
        print(f"  {_c('36;1', f'{i}.')} {_c('1', first)}")
        for line in rest:
            print(f"     {line}")
    if not tty:
        print(_c("33;1", "[runner] stdin is not a terminal: nobody confirms the steps above, "
                         "and the runner does not wait for them"))
        return True
    print(_c("33;1", "[runner] Press Enter when the steps above are DONE "
                     "— the T-0 gate checks them next."))
    try:
        input()
    except EOFError:
        pass
    return True


def stamp_code_version(metadata: Dict[str, Any], target) -> None:
    """Record which code ran the trial in ``metadata["code_version"]`` and print it. An
    unknown version is printed as a WARNING: a ``commit: null`` printed like any other line
    is noticed only when someone reads the bag."""
    try:
        from . import code_version as cv
        metadata["code_version"] = cv.cached(target)
        print(f"[runner] code version: {cv.summary(metadata['code_version'])}")
        if metadata["code_version"].get("warning"):
            print(f"[runner] WARNING: {metadata['code_version']['warning']}")
    except Exception as exc:  # noqa: BLE001
        print(f"[runner] WARNING: code version unavailable ({exc}) - continuing")


def _run_trial(trial: cs.TrialSpec, factors: Dict[str, cs.Factor], config: RunnerConfig,
              bags_dir: Path, *, _ctx: Dict[str, Any], gate=None, dry_run: bool = True,
              hooks: Optional[ProcessHooks] = None, slim: bool = True,
              steps: Optional[Dict[str, bool]] = None, hold_s: float = 60.0,
              session: Optional[Dict[str, Any]] = None,
              extra_verify: Optional[List[Dict[str, Any]]] = None,
              quiet_children: bool = False,
              pause_before_action: bool = True,
              operator_steps: Optional[List[Dict[str, Any]]] = None,
              scratch_label: Optional[str] = None,
              confirm_steps: Optional[Callable[[cs.TrialSpec, List[Dict[str, Any]]], bool]] = None,
              confirm_pose: Optional[Callable[[cs.TrialSpec], bool]] = None,
              clock: Callable[[], str] = lambda: datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S"),
              voice_cues: Optional[List[Any]] = None,
              voice_announce: Any = None,
              repeat: bool = False,
              campaign_setup_steps: Optional[List[Dict[str, Any]]] = None,
              robot_reset: bool = True,
              live_steps: Optional[List[Dict[str, Any]]] = None,
              ) -> TrialResult:
    """One trial, end to end.

    The ORDER is the whole point, and it is the order the notebooks learned:

      gate -> launch (background) -> settle -> record (background)
           -> action (foreground) -> STOP RECORDER FIRST -> stop stack -> slim

    Stopping the recorder before the stack is not cosmetic: the recorder needs to
    finalize, and tearing the stack down first has produced truncated bags.
    Teardown lives in a ``finally`` so a crashing action still closes the bag
    rather than leaving an orphaned recorder holding the file.
    """
    marks: Dict[str, Any] = _ctx.setdefault("marks", {})
    _t_start = _ctx["t_start"] = time.monotonic()

    def mark(stage: str) -> None:
        """Seconds since the attempt began, per stage, for the attempt ledger."""
        marks[stage] = round(time.monotonic() - _t_start, 2)
        _ctx.setdefault("wall", {})[stage] = datetime.now(timezone.utc).isoformat(
            timespec="milliseconds")

    trace: List[Dict[str, Any]] = _ctx.setdefault("trace", [])

    def trace_step(name: str, kind: str, *, ok: bool, since: Optional[float] = None,
             rc: Optional[int] = None, output: str = "", note: str = "",
             blocking: bool = True) -> None:
        """One record of the step trace, for the ledger and the failure report.

        The idea is ASPIRE's (Lu et al. 2026, arXiv 2607.00272), whose agent finds
        a failing program step from a per-call trace: what ran, when, how long, how
        it ended, and the evidence of a failure. Only a failing step keeps its
        output tail, so a passing trial costs a few short lines in the ledger.
        """
        now = time.monotonic()
        record: Dict[str, Any] = {"step": name, "kind": kind, "ok": ok,
                                  "t_s": round((since if since is not None else now)
                                               - _t_start, 2)}
        if since is not None:
            record["duration_s"] = round(now - since, 2)
        if rc is not None:
            record["rc"] = rc
        if note:
            record["note"] = note[:500]
        if not ok and not blocking:
            record["blocking"] = False   # recorded, but the trial went on
        lines = (output or "").strip().splitlines()
        if not ok and lines:
            record["output_tail"] = lines[-TRACE_TAIL_LINES:]
        trace.append(record)

    mark("start")
    target = config.remote_target(trial.host(factors))
    hooks = hooks or ProcessHooks.default()
    local_env = config.local_setup(trial.host(factors))
    if local_env is not None:
        hooks = hooks.with_local_setup(*local_env)
    # The run marker of this trial's project (run_trial holds it for an executed trial).
    marker_root = Path(bags_dir).resolve().parents[1]
    if not dry_run and isinstance(hooks, ProcessHooks):
        hooks = hooks.noting_groups(marker_root)
    steps = {**DEFAULT_STEPS, **(steps or {})}
    #: The backend's word for one recording in what the runner prints.
    noun = config.backend().recorder.noun

    # SCRATCH TRIAL: scratch_label is not None means this is an
    # ad-hoc diagnostic trial, not a campaign trial. Recording is NOT optional
    # for one: a scratch trial exists to answer a question, and an unrecorded
    # answer is an anecdote. The bag goes to bags_scratch/ (the caller's
    # bags_dir), which the coverage index never reads, so forcing the recorder
    # on can never pollute a campaign.
    if scratch_label is not None:
        steps = {**steps, "record": True}

    # OPERATOR STEPS, shown and WAITED ON before anything runs: otherwise the
    # T-0 gate races the operator's physical preparation (a motion-capture body
    # that is switched too late blocks a healthy trial).
    # The confirmation SURFACE is a seam: the default is the CLI's tty prompt
    # (which passes straight through when stdin is not a tty), and the web UI
    # supplies a callable that waits on a browser button instead. Without the
    # seam, a UI-triggered run would block on input() at a terminal nobody is
    # watching. Dry runs skip. A False from the surface means the steps were
    # NOT confirmed (the operator aborted), so nothing launches.
    # FIRST OR REPEAT: a step's `when` picks the steps of this trial. A
    # repeat is a trial after another one of the same runner invocation that was not
    # blocked (run_plan decides), so a blocked trial falls back to the full procedure.
    operator_steps = operator_steps_for(operator_steps, repeat)
    _ctx["step_set"] = "repeat" if repeat else "first"
    if operator_steps:
        print(f"[runner] {'repeat' if repeat else 'first'} trial of this run: "
              f"{len(operator_steps)} operator step(s)")
    if operator_steps and not dry_run:
        confirm = confirm_steps if confirm_steps is not None else confirm_operator_steps_tty
        _t_steps = time.monotonic()
        if not confirm(trial, operator_steps):
            refusal = "operator steps not confirmed — nothing was launched"
            trace_step("operator steps", "operator", ok=False, since=_t_steps, note=refusal)
            return TrialResult(trial, None, "blocked", refusal, [])

    # Continuous-session mode: when the caller carries a session dict and a
    # stack is already running in it, REUSE that stack instead of killing and
    # relaunching it. The expensive part of a trial is bringing the rig up
    # (~8 s settle plus camera/mocap/radio re-init); flying it is the cheap
    # part. Only the recorder cycles per trial, which is exactly the boundary
    # a bag needs anyway.
    reuse_stack = bool(session is not None and session.get("procs", {}).get("launch_stack"))
    if reuse_stack:
        steps = {**steps, "setup": False, "launch": False}
        print("[runner] reusing the running stack (continuous session)")

    stamp = clock()
    # WHERE THE BAG IS WRITTEN. Unset (the default) means the repo's bags/.
    # Set, it points at external storage so a replay-grade recording does not
    # have to fit on the
    # rig's internal disk. Resolved per trial because the host is a factor, and
    # the disk is plugged into one machine.
    host_level = trial.host(factors)
    try:
        record_dir, external_record = bstore.resolve_bags_dir(
            config.bags_root_for(host_level), experiment=config.experiment,
            repo_bags_dir=bags_dir,
            level=str(host_level) if host_level is not None else None,
            # A scratch flight mirrors its own directory name externally too,
            # so an offloaded scratch bag can never land among real trials.
            record_dir_name=bags_dir.name,
            # <root>/<experiment>/bags, so storage.yaml is read from the same
            # tree the trial belongs to rather than from wherever this file sits.
            experiments_root=bags_dir.parents[1])
    except bstore.StorageError as exc:
        # Blocked rather than failed: a destination that cannot be resolved will
        # not resolve for the next trial either, and grinding through a campaign
        # writing bags to the wrong disk is the outcome this refuses to have.
        print(f"[runner] RECORD DESTINATION UNUSABLE - not recording, the action does not run")
        return TrialResult(trial, None, "blocked", str(exc), [])
    def _taken(name: str) -> bool:
        """A directory of that name, its repo link or its run log exists already."""
        return any(os.path.lexists(p) for p in (record_dir / name, bags_dir / name,
                                                bags_dir.parent / "runs" / f"{name}.log"))

    # The name is generated NOW, at run time, and de-collided against what is already on
    # disk: a recorder pre-typed with a bag name from earlier in the session records the
    # wrong part of the session. A name nobody typed cannot be stale. Campaign trials are
    # de-collided too: two attempts of one cell in the same second would share one
    # directory, and the second would overwrite the first one's metadata and run log.
    if scratch_label is None:
        base = bag_name(trial, factors, stamp)
    else:
        base = f"{stamp}_scratch" + (f"_{scratch_label}" if scratch_label else "")
    name, suffix = base, 2
    while _taken(name):
        name, suffix = f"{base}-{suffix}", suffix + 1
    bag_dir = record_dir / name
    _ctx["label"] = bag_dir.name
    _ctx["bag_dir"] = bag_dir
    if not dry_run:
        _note_trial_in_marker(marker_root, trial, factors, config, bag_dir, target,
                              link=bags_dir / bag_dir.name if external_record else None,
                              runs_dir=bags_dir.parent / "runs", scratch=scratch_label is not None,
                              storage=f"external:{record_dir}" if external_record else "repo")
    if external_record:
        print(f"[runner] recording to EXTERNAL storage: {record_dir}")
        print(f"[runner]   a symlink will be left at {bags_dir / bag_dir.name} so the "
              f"index, the slim step and the analyses keep working unchanged")
    # Resolved launch arguments are available to any command as {arg_<name>}:
    # a node often needs the VALUE a factor resolved to (the mocap asset name)
    # rather than the semantic level ("bare"), and re-deriving it in the
    # template would duplicate the mapping that factors.yaml already owns.
    arg_ph = {f"arg_{k}": v for k, v in trial.launch_args(factors).items()}
    launch_cmd = launch_command(trial, factors, config) if steps["launch"] else None
    record_cmd = record_command(trial, factors, config, bag_dir) if steps["record"] else None
    # The action gets {bag} (and {arg_*}) like the verify steps do, so an action
    # script can be told where its trial's outputs live and leave its own
    # record of the commanded reference beside the bag.
    action_cmd = (action_command(trial, config,
                                 extra={**recording_placeholders(bag_dir, trial.values), **arg_ph})
                  if steps["action"] else None)
    livestream_cmd = (shlex.split(config.livestream)
                      if steps["livestream"] and config.livestream else None)
    def _display(cmd: List[str]) -> List[str]:
        """What would actually run, ssh/docker wrapper included, so --dry-run is
        an honest preview rather than the un-wrapped local form."""
        if target is None:
            if local_env is None:
                return cmd
            from .remote_exec_utils import local_setup_command
            return local_setup_command(cmd, local_env[1], local_env[0])
        from .remote_exec_utils import wrap_command
        return wrap_command(cmd, target)

    def _setup(group):
        return [(s["name"], templated_command(s["command"], trial, f"setup step {s['name']}",
                                              **arg_ph), s["required"]) for s in group]
    _before, _after = (setup_groups(config, campaign_setup_steps, repeat, robot_reset)
                       if steps["setup"] else ([], []))
    setup_before_cmds, setup_after_cmds = _setup(_before), _setup(_after)
    setup_cmds = setup_before_cmds + setup_after_cmds
    # The pre-launch checks: checklist entries with "stage": "pre_launch", run
    # between the two setup groups, before the stack, so a low battery stops the trial in seconds.
    pre_launch_names = (gate.stage_checks("pre_launch")
                        if gate is not None and hasattr(gate, "stage_checks") else [])
    # Aux launches get {bag} too, for the same reason the action does: a side
    # process that records something ABOUT the trial (a resource sampler, for
    # example) has to be able to put it beside the trial, filed with the bag it
    # describes rather than in some scratch path nobody correlates later.
    aux_cmds = ([(a["name"], templated_command(a["command"], trial, f"aux launch {a['name']}",
                                               **{**recording_placeholders(bag_dir, trial.values),
                                                  **arg_ph}))
                 for a in config.aux_launches] if steps["launch"] else [])
    if livestream_cmd:
        aux_cmds.append(("livestream", livestream_cmd))

    commands = [_display(c) for c in
                ([c for _, c, _ in setup_cmds] + [launch_cmd]
                 + [c for _, c in aux_cmds] + [record_cmd, action_cmd]) if c]
    skipped = [k for k in DEFAULT_STEPS if not steps[k] and k != "livestream"]
    if skipped:
        print(f"[runner] steps DISABLED for this trial: {', '.join(skipped)}")

    gate_result = None
    # A GATE FACTOR: the trial itself says whether the gate binds,
    # shadows or is disabled. Refused before anything runs unless the
    # experiment is declared simulated, and refused when the gate in hand
    # cannot change mode (the web UI's shell gate): running a `gate=off` trial
    # through a binding gate would silently turn the arm into `gate=on`.
    gate_spec = trial.gate_mode(factors)
    if gate_spec is not None:
        g_name, g_level, g_mode = gate_spec
        refusal = ""
        if not config.simulation:
            refusal = (f"factor {g_name}={g_level} selects the gate mode {g_mode!r}, which "
                       f"runner.yaml allows only with `simulation: true`")
        elif not dry_run and gate is None:
            refusal = f"factor {g_name}={g_level} needs a T-0 gate, and none was built"
        elif not dry_run and not hasattr(gate, "with_mode"):
            refusal = (f"factor {g_name}={g_level} needs a gate that can change mode, "
                       f"and this one ({type(gate).__name__}) cannot. Run it from the CLI")
        if refusal:
            print(_c("31;1", f"[runner] REFUSED - {refusal}"))
            return TrialResult(trial, None, "blocked", refusal, commands)
    # FACTOR CHECKS: a level the rig cannot be told (the room's
    # lighting, set by the operator) is confirmed by a measurement in the T-0
    # gate, with the level's own arguments. A trial that declares such a level
    # is refused when the gate in hand cannot add the check: recording it
    # unchecked would make the declared level a claim again.
    factor_checks = cs.factor_check_entries(trial.values, factors, trial.named)
    calibrations: List[Dict[str, str]] = []
    calibration_results: Dict[str, Any] = {}
    if trial.factor_check_mode == "calibration":
        # A CALIBRATION run measures the factor's condition instead of checking
        # it (its bands do not exist yet). Scratch only: its bag must never be
        # mistaken for a trial whose level was confirmed.
        if scratch_label is None:
            refusal = ("this campaign declares `factor_checks: calibration`: it MEASURES the "
                       "factor checks' conditions instead of checking them, so it runs only "
                       "with --scratch and can never count as coverage")
            print(_c("31;1", f"[runner] REFUSED - {refusal}"))
            return TrialResult(trial, None, "blocked", refusal, commands)
        calibrations = cs.factor_calibration_commands(trial.values, factors, trial.named)
        for entry in factor_checks:
            print(f"[runner] CALIBRATION run: the check {entry['check']} of "
                  f"{entry['factor']}={entry['level']} is measured, not enforced")
        factor_checks = []
    if factor_checks:
        for entry in factor_checks:
            rendered = " ".join(f"{k}={v if v != '' else '(EMPTY)'}"
                                for k, v in entry["args"].items())
            print(f"[runner] factor check {entry['factor']}={entry['level']}: "
                  f"{entry['check']} {rendered}")
        refusal = ""
        if not dry_run and gate is None:
            refusal = (f"factor check(s) for {', '.join(e['factor'] for e in factor_checks)} "
                       f"need a T-0 gate, and none was built")
        elif not dry_run and not hasattr(gate, "with_extra"):
            refusal = (f"factor check(s) need a gate that can add checks, and this one "
                       f"({type(gate).__name__}) cannot. Run it from the CLI")
        if refusal:
            print(_c("31;1", f"[runner] REFUSED - {refusal}"))
            return TrialResult(trial, None, "blocked", refusal, commands)
    # SPOKEN CUES: what the voice daemon will say during this trial.
    # Sending is one non-blocking UDP datagram per line, so a voice daemon that
    # is down costs nothing and changes nothing about the trial.
    hardware = trial_is_hardware(trial, factors, config)
    vplan = voice_plan(voice_cues, voice_announce, simulation=not hardware,
                       values=trial.values)
    if dry_run:
        # A dry run previews commands; there is no stack to check and the gate
        # may restart a middleware daemon, so running it here would be a side effect.
        # The voice plan is printed, never sent.
        if operator_steps:
            print(f"[dry-run] operator steps of this {'repeat' if repeat else 'first'} trial "
                  f"(shown and waited on before anything runs):")
            for i, step in enumerate(operator_steps, 1):
                first_line = (str(step.get("text", "")).strip().splitlines() or [""])[0]
                print(f"[dry-run]   {i}. {first_line[:150]}")
        if live_steps:
            print("[dry-run] live steps of this trial (printed when it starts, never waited on):")
            for i, step in enumerate(live_steps, 1):
                first_line = (step_text(step, trial.values).splitlines() or [""])[0]
                print(f"[dry-run]   {i}. {first_line[:150]}")
        if setup_before_cmds:
            print("[dry-run] setup steps (runner.yaml): "
                  + ", ".join(name for name, _, _ in setup_before_cmds))
        if pre_launch_names:
            print("[dry-run] pre-launch checks, before the stack: " + ", ".join(pre_launch_names))
        if setup_after_cmds:
            print("[dry-run] setup steps, before the launch: "
                  + ", ".join(name for name, _, _ in setup_after_cmds))
        lines = voice_plan_lines(vplan)
        if lines:
            print(f"[runner] voice plan (dry run, nothing is sent, {voice_target_line()}):")
            for line in lines:
                print(f"[runner]   {line}")
        return TrialResult(trial, bag_dir, "dry-run", "nothing executed", commands)

    def announce(moment: str) -> None:
        """Speak one of the runner's fixed lines. Never raises, never blocks."""
        text = vplan["announce"].get(moment)
        if not text:
            return
        sent = voice.speak(text, prefix=f"[voice] {moment}: ")
        _ctx.setdefault("voice", {}).setdefault("announced", []).append(
            {"moment": moment, "text": text, "sent": sent})

    cwd = config.project_root
    procs: Dict[str, Any] = {}
    detail = ""
    pre_launch_meta = None
    # Everything this trial prints, on disk next to the experiment. The UI's
    # log is in memory and dies with the process; the terminal's scrollback
    # dies with the window. A trial that failed at 23:00 has to be explainable
    # at 09:00, so the run log is written where the trial is, not where the
    # operator happened to be standing.
    log_path = bags_dir.parent / "runs" / f"{bag_dir.name}.log"
    log_file = _open_run_log(log_path, "w")

    from .remote_exec_utils import LineSink, output_sinks, set_stdout
    _saved_stdout = sys.stdout
    if log_file is not None:
        set_stdout(RunLogTee(_saved_stdout, log_file))
    # A continuous session's stack (and its aux launches) outlived the previous trial's run
    # log: their sinks write into this trial's log from now on (LineSink).
    for sink in output_sinks((session or {}).get("procs")):
        if log_file is not None:
            sink.attach(log_file)

    def quiet_sink():
        """The output sink of a process this trial starts: into the run log only, or None to
        print (remote_exec_utils.start_background)."""
        return LineSink(quiet=True, file=log_file) if quiet_children else None

    leaving: Optional[BaseException] = None
    try:
        # The live steps, as the trial starts: the web interface shows them on the run page
        # from the start of the run. Printed after the tee, so the run log holds them too.
        print_live_steps(trial, live_steps)
        announce("before_launch")
        # Setup steps run before the stack: they are the preconditions, so failing
        # one must abort the trial rather than record a trial whose rig was never
        # actually configured. Two groups, with the pre-launch checks between
        # them (setup_groups says why).
        def _gate_for(stage):
            g = gate.with_stage(stage) if hasattr(gate, "with_stage") else gate
            if hasattr(g, "with_target"):
                g = g.with_target(target, local_env, config.project_root)
            if gate_spec is not None and hasattr(g, "with_mode"):
                g = g.with_mode(gate_spec[2], reason=f"shadow: {gate_spec[0]}={gate_spec[1]} "
                                                     f"(the gate runs and records, a NO-GO does not block)")
            return g

        def _gate_no_go(stage_label, g, exc, since):
            mark("gate_done")
            last = getattr(g, "last_result", None)
            if last is not None and hasattr(last, "as_metadata"):
                _ctx["gate"] = last.as_metadata()
                if stage_label != "gate":
                    _ctx["gate"]["stage"] = "pre_launch"
            trace_step(stage_label, "gate", ok=False, since=since, output=str(exc),
                       note=_gate_note(_ctx.get("gate")))
            where = "PRE-LAUNCH CHECKS" if stage_label != "gate" else "GATE"
            print(_c("31;1", f"[runner] {where} NO-GO - not recording, the action does not run"))
            announce("gate_blocked")
            speak_gate_reasons(last)
            _note_gate_refusal(bag_dir, _ctx.get("gate"), str(exc))
            return TrialResult(trial, None, "blocked", str(exc), commands)

        def _run_setup(group):
            nonlocal detail
            for name, cmd, required in group:
                print(f"[setup] {name}")
                _t_step = time.monotonic()
                completed = hooks.run_foreground(cmd, target, cwd=cwd, check=False)
                rc = getattr(completed, "returncode", 0)
                mark(f"setup:{name}")
                trace_step(f"setup:{name}", "setup", ok=rc == 0, since=_t_step, rc=rc,
                     output=getattr(completed, "stdout", "") or "", blocking=required,
                     note="" if rc == 0 or required else "optional, the trial continued")
                if rc != 0 and required:
                    raise SetupStepFailed(f"setup step {name!r} failed (rc={rc})")
                if rc != 0:
                    detail = f"{detail} | optional setup {name} rc={rc}".strip(" |")

        _run_setup(setup_before_cmds)
        # THE PRE-LAUNCH CHECKS, between the two setup groups.
        if pre_launch_names:
            pre_gate = _gate_for("pre_launch")
            mark("pre_launch_start")
            _t_pre = time.monotonic()
            try:
                try:
                    pre_result = pre_gate.check(bag_dir.name, {**trial.values, **arg_ph})
                except TypeError:
                    pre_result = pre_gate.check(bag_dir.name)
            except Exception as exc:  # PreflightBlocked, or anything else
                return _gate_no_go("gate:pre_launch", pre_gate, exc, _t_pre)
            mark("pre_launch_done")
            if hasattr(pre_result, "as_metadata"):
                pre_launch_meta = pre_result.as_metadata()
            trace_step("gate:pre_launch", "gate",
                       ok=(pre_launch_meta or {}).get("verdict") != "NO-GO",
                       since=_t_pre, note=_gate_note(pre_launch_meta), blocking=False)
        _run_setup(setup_after_cmds)

        if launch_cmd:
            procs["launch_stack"] = hooks.start_background(
                launch_cmd, target, cwd=cwd, label="stack", quiet_sink=quiet_sink())
            mark("launch")
            trace_step("launch", "launch", ok=True, note="started in the background")
            time.sleep(config.settle_s)
            mark("settled")
        for name, cmd in aux_cmds:
            print(f"[aux] {name}")
            procs[f"aux:{name}"] = hooks.start_background(
                cmd, target, cwd=cwd, label=name, quiet_sink=quiet_sink())
            mark(f"aux:{name}")
            trace_step(f"aux:{name}", "aux", ok=True, note="started in the background")
        # T-0 GATE, here and not earlier: most of what it checks (camera
        # frames, mocap continuity, EKF convergence, battery, e-stop
        # reachability) only exists once the stack is UP. Running it before
        # the launch would gate the first trial of every session against a rig
        # that is not running yet, so it would either block on a healthy setup
        # or, worse, pass against the STALE rig that the setup steps (a clean
        # slate such as the kill_ros.sh tool) are about to tear down.
        #
        # Before the recorder and before the action: a no-go must not produce
        # a bag, and nothing has flown yet. Teardown is in the finally below.
        if gate is not None:
            # Without its pre-launch entries when they ran before the stack.
            trial_gate = (gate.with_stage("t0") if pre_launch_names and hasattr(gate, "with_stage")
                          else gate)
            # The gate runs where the trial runs: otherwise a trial started from
            # the operator's computer on the robot computer would check the
            # OPERATOR's processes, disk, network and stop latch. A gate that cannot move (a test double,
            # the UI's shell gate) keeps running here.
            if hasattr(trial_gate, "with_target"):
                trial_gate = trial_gate.with_target(target, local_env, config.project_root)
            if gate_spec is not None:
                trial_gate = trial_gate.with_mode(
                    gate_spec[2], reason=f"shadow: {gate_spec[0]}={gate_spec[1]} "
                                         f"(the gate runs and records, a NO-GO does not block)")
            if factor_checks:
                trial_gate = trial_gate.with_extra(factor_checks)
            mark("gate_start")
            _t_gate = time.monotonic()
            try:
                # The trial's factor values go with it: a gate that cannot see what
                # kind of trial this is has to be either too strict or too lax.
                # The resolved launch arguments go too, as arg_<name>: a fleet check,
                # for example, needs the namespace layout the launch was told, which
                # the semantic level cannot give.
                try:
                    gate_result = trial_gate.check(bag_dir.name, {**trial.values, **arg_ph})
                except TypeError:
                    gate_result = trial_gate.check(bag_dir.name)   # older gate signature
            except Exception as exc:  # PreflightBlocked, or anything else
                mark("gate_done")
                last = getattr(trial_gate, "last_result", None)
                if last is not None and hasattr(last, "as_metadata"):
                    _ctx["gate"] = last.as_metadata()
                trace_step("gate", "gate", ok=False, since=_t_gate, output=str(exc),
                     note=_gate_note(_ctx.get("gate")))
                print(_c("31;1", "[runner] GATE NO-GO - not recording, the action does not run"))
                announce("gate_blocked")
                speak_gate_reasons(last)
                _note_gate_refusal(bag_dir, _ctx.get("gate"), str(exc))
                return TrialResult(trial, None, "blocked", str(exc), commands)
            mark("gate_done")
            if hasattr(gate_result, "as_metadata"):
                _ctx["gate"] = gate_result.as_metadata()
            # A shadow gate (a gate factor's "off" level) records a NO-GO and lets the
            # trial run: a failing, non-blocking step in the trace.
            trace_step("gate", "gate", ok=(_ctx.get("gate") or {}).get("verdict") != "NO-GO",
                 since=_t_gate, note=_gate_note(_ctx.get("gate")), blocking=False)
            # A real GO is spoken, a shadow gate's recorded NO-GO is not ("passed" would lie).
            if (_ctx.get("gate") or {}).get("verdict") != "NO-GO":
                text = vplan["announce"].get("gate_passed")
                if (text and text == DEFAULT_VOICE_ANNOUNCE["gate_passed"]
                        and (not pause_before_action or not hardware)):
                    vplan["announce"]["gate_passed"] = "The gate passed."
                announce("gate_passed")

        # CALIBRATION MEASUREMENTS (factor_checks: calibration, scratch only):
        # the stack is up and the gate passed, so the condition a factor check
        # would confirm is measured now, with the trial's level. The proposed
        # band is the last JSON line of the command; it goes into the run log
        # and the scratch bag's metadata, and into factors.yaml only through a
        # reviewed commit.
        for entry in calibrations:
            print(f"[calibrate] {entry['factor']}={entry['level']}: {entry['command']}")
            completed = hooks.run_foreground(["sh", "-c", entry["command"]], target,
                                             cwd=cwd, check=False)
            out_lines = [l.strip() for l in (getattr(completed, "stdout", "") or "").splitlines()
                         if l.strip()]
            parsed: Any = None
            for line in reversed(out_lines):
                try:
                    parsed = json.loads(line)
                    break
                except ValueError:
                    continue
            calibration_results[entry["factor"]] = {
                "level": entry["level"], "rc": getattr(completed, "returncode", 0),
                "measurement": parsed}
            print(f"[calibrate] {entry['factor']}={entry['level']} -> {json.dumps(parsed)}")

        # OPERATOR PAUSE: without it the runner would roll straight from a gate
        # PASS into recording, and every operator act (stand the robot, set the
        # gripper) would race the dwell.
        # Same seam as the operator steps above: the default is the tty Enter
        # wait, and a caller with its own surface (the web UI) passes
        # ``confirm_pose`` instead. Without the seam a UI-triggered run on a
        # server started from a terminal would park HERE, mid-trial, stack up,
        # on an input() nobody can see. A False (the operator aborted while
        # posing) stops the trial before anything is recorded or run. The
        # finally below tears the stack down.
        if pause_before_action and not dry_run:
            nd = ", ".join(f"{k}={v}" for k, v in sorted(trial.values.items())
                           if k in (trial.non_defaults or [])) or "all defaults"
            _t_pose = time.monotonic()
            if confirm_pose is not None:
                if not confirm_pose(trial):
                    refusal = "not confirmed at the pose pause — nothing was recorded or flown"
                    trace_step("pose pause", "operator", ok=False, since=_t_pose, note=refusal)
                    return TrialResult(trial, None, "blocked", refusal, commands)
            elif sys.stdin.isatty():
                # A bare Enter is not enough on hardware: a terminal pane may be shared between
                # the operator and an agent driving it over tmux, so an Enter can come from
                # either, and a hardware trial must not start on an accidental one. On hardware
                # the word ``go`` (or the older ``fly``, HARDWARE_GO_WORDS) starts the trial,
                # ``no`` aborts it, anything else asks again (three tries, then it aborts).
                # Simulation keeps the plain Enter. The trial's domain decides, not runner.yaml
                # alone (trial_is_hardware).
                if not hardware:
                    print(_c("33;1", f"[runner] T-0 gate done — POSE THE RIG NOW "
                                     f"({nd}). Recording starts on Enter."))
                    try:
                        input()
                    except EOFError:
                        pass
                else:
                    print(_c("33;1", f"[runner] T-0 gate done — POSE THE RIG NOW "
                                     f"({nd}). Type go and Enter to record and act, "
                                     f"no to abort."))
                    answer = ""
                    for _attempt in range(3):
                        try:
                            answer = input().strip().lower()
                        except EOFError:
                            answer = "no"
                        if answer in HARDWARE_GO_WORDS or answer == "no":
                            break
                        print(_c("33;1", "[runner] type go to start, or no to abort"))
                    if answer not in HARDWARE_GO_WORDS:
                        refusal = ("not confirmed at the pose pause (no 'go' typed) — "
                                   "nothing was recorded or flown")
                        trace_step("pose pause", "operator", ok=False, since=_t_pose,
                                   note=refusal)
                        return TrialResult(trial, None, "blocked", refusal, commands)
            else:
                # No terminal and no other surface: the pause is skipped, and the
                # run log says so. `trials run` refuses this for a hardware trial unless
                # --no-pause was given (hardware_trial_problems).
                print(_c("33;1", f"[runner] T-0 gate done ({nd}). stdin is not a terminal: "
                                 f"the pose pause is skipped, nobody confirmed the pose."))

        # A STOP THAT FOUND NOTHING TO END: the web interface's stop arrived during the
        # settle time, the gate or the pose pause, when no action and no manual window ran.
        # Without this check it would be lost: the recorder would start, the action would
        # run, and the trial would be written as complete. Nothing is recorded or run now,
        # and the finally below tears the stack down.
        window = not steps["action"] and (steps["launch"] or steps["record"])
        if (record_cmd or action_cmd or window) and take_pending_stop():
            stage = ("the recorder" if record_cmd else "the action" if action_cmd
                     else "the manual window")
            refusal = f"{STOPPED_BEFORE} {stage} started: nothing was recorded or flown"
            print(_c("31;1", f"[runner] TRIAL STOPPED - {refusal}"))
            trace_step("stop", "stop", ok=False, note=refusal)
            return TrialResult(trial, None, "blocked", refusal, commands)
        if record_cmd and external_record:
            # A recorder creates its own output directory but not the parents of
            # one. On external storage the parents are <root>/<experiment>/bags,
            # which on a freshly mounted disk do not exist yet, and the recorder
            # would print one line and produce nothing.
            hooks.run_foreground(["mkdir", "-p", str(record_dir)], target,
                                 cwd=cwd, check=False)
        if record_cmd:
            procs["record"] = hooks.start_background(
                record_cmd, target, cwd=cwd, label="recorder", quiet_sink=quiet_sink())
            mark("record")
            trace_step("record", "record", ok=True, note="recorder started in the background")
            time.sleep(1.0)
            announce("record_start")
        # The campaign's cue timeline, t0 = now: the recorder has had its 1 s to
        # start, and the action (or the manual hold window) starts next. It runs
        # in a daemon thread and is stopped in the finally below, so a cue
        # planned after the action ends is reported as not spoken.
        if vplan["cues"] and (action_cmd or record_cmd or launch_cmd):
            _ctx["voice_timeline"] = voice.CueTimeline(vplan["cues"]).start()
        if (action_cmd or window) and take_pending_stop():
            # The same stop, arrived while the recorder started: the recording exists, so the
            # trial is written as aborted with the stage as its reason.
            detail = f"{STOPPED_BEFORE} the {'action' if action_cmd else 'manual window'} started"
            print(_c("31;1", f"[runner] {detail}: it does not start"))
            trace_step("stop", "stop", ok=False, note=detail)
        elif action_cmd:
            mark("action_start")
            _t_action = time.monotonic()
            timed_out = {"yes": False}
            timer = None
            if config.action_timeout_s:
                import threading
                from .remote_exec_utils import terminate_current_foreground

                def _expire():
                    # Never noted as a pending stop: the action may have just ended.
                    timed_out["yes"] = terminate_current_foreground(note_pending=False)
                    if timed_out["yes"]:
                        print(_c("31;1", f"[runner] ACTION TIMEOUT after "
                                         f"{config.action_timeout_s:.0f} s - SIGTERM sent "
                                         f"(the action lands on a signal)"))
                timer = threading.Timer(config.action_timeout_s, _expire)
                timer.daemon = True
                timer.start()
            try:
                completed = (hooks.run_action or hooks.run_foreground)(action_cmd, target,
                                                                      cwd=cwd, check=False)
            finally:
                if timer is not None:
                    timer.cancel()
            mark("action_end")
            rc = getattr(completed, "returncode", 0)
            if timed_out["yes"] and rc == 0:
                rc = 124   # a terminated action is never a finished trial
            if rc != 0:
                # The trial did NOT happen: the trajectory never ran (or died
                # part-way). Recorded here and turned into a `failed` status
                # below so it cannot be written up as a finished trial — a
                # non-flight that counts as coverage would satisfy a cell of
                # the grid forever and silently shrink the campaign.
                tail = (getattr(completed, "stdout", "") or "").strip().splitlines()
                ended_by = action_signal_phrase(rc)
                detail = (f"action returned rc={rc} — the action was {ended_by}, it did not complete"
                          if ended_by else f"action returned rc={rc} — the action did not complete")
                if timed_out["yes"]:
                    detail += f" (action_timeout_s={config.action_timeout_s:.0f} expired)"
                if tail:
                    detail += "\n" + "\n".join(tail[-8:])
            trace_step("action", "action", ok=rc == 0, since=_t_action, rc=rc,
                 output=getattr(completed, "stdout", "") or "",
                 note=(f"action_timeout_s={config.action_timeout_s:.0f} expired"
                       if timed_out["yes"] else ""))
        elif window:
            # Manual window: the operator flies/works by hand while the stack
            # (and recorder, if enabled) stay up for a bounded time. With
            # nothing up there is nothing to hold open — skip straight through.
            print(f"[runner] action disabled - holding the stack for {hold_s:.0f}s")
            _t_hold = time.monotonic()
            if hold_window(hold_s):
                # A stop (the web interface's stop or e-stop) ended the window: the work the
                # window was for did not finish, so the trial is aborted like a stopped action.
                detail = (f"{MANUAL_WINDOW_STOPPED} after "
                          f"{time.monotonic() - _t_hold:.0f} s of {hold_s:.0f} s")
                print(f"[runner] {detail}")
    except Exception as exc:  # noqa: BLE001
        detail = f"execution error: {exc}"
        if not isinstance(exc, SetupStepFailed):   # the setup step's own record says it
            trace_step("execution error", "error", ok=False, output=str(exc),
                       note=type(exc).__name__)
    except BaseException as exc:  # an interrupt: the finally below still tears down
        leaving = exc
        # When it came, for the step trace (_finalize_interrupted): the teardown follows.
        _ctx["interrupted_at"] = time.monotonic()
        raise
    finally:
        with interrupts_held("the recorder and the stack stop") as held:
            # The line that ends "while the trial ran" in the run log (stack_deaths).
            print(TEARDOWN_STARTED)
            timeline = _ctx.pop("voice_timeline", None)
            if timeline is not None:
                cue_results = timeline.stop()
                _ctx.setdefault("voice", {})["cues"] = cue_results
                unspoken = [r for r in cue_results if r.get("why")]
                if unspoken:
                    print(f"[voice] {len(unspoken)} cue(s) not spoken: the action ended "
                          f"before their time")
            # Recorder first so the bag finalizes; then the stack.
            teardown: List[tuple] = [("record", "recorder")]
            if session is None:
                teardown += ([(f"aux:{n}", "launch") for n, _ in reversed(aux_cmds)]
                             + [("launch_stack", "launch")])
            else:
                # Hand the stack to the session so the next trial reuses it and
                # run_plan can tear it down once, at the end.
                session.setdefault("procs", {}).update(
                    {k: v for k, v in procs.items() if k != "record"})
                session["target"] = target
                session["aux_names"] = [n for n, _ in aux_cmds] or session.get("aux_names", [])
            _t_teardown = time.monotonic()
            for name, kind in teardown:
                proc = procs.get(name)
                if proc is None:
                    continue
                try:
                    hooks.stop_process(proc, target, name=name, kind=kind)
                except Exception as exc:  # noqa: BLE001
                    detail = f"{detail} | stop {name} failed: {exc}".strip(" |")
                    trace_step(f"stop:{name}", "teardown", ok=False, output=str(exc))
                if name == "record":
                    time.sleep(config.stop_grace_s)
                    announce("record_end")
            print(f"[runner] teardown done in {time.monotonic() - _t_teardown:.1f} s")
            mark("teardown_done")
            # Every process of this trial and of the session lets go of the run log before it
            # closes: a pump thread may still print (the stopped processes' last lines, the
            # session's stack that keeps running).
            sinks = output_sinks(procs, (session or {}).get("procs"))
            _close_run_log(_saved_stdout, log_file, sinks)
            if log_file is not None:
                print(f"[runner] run log: {log_path}")
                # The verify steps, the probes and the metadata follow, and their
                # output belongs in the same run log, not only on the console.
                # Reopened for appending. The public run_trial() restores stdout
                # and closes it on every return path (_close_run_log).
                post_log = _open_run_log(log_path, "a")
                if post_log is not None:
                    _ctx["post_log"] = (_saved_stdout, post_log, sinks)
                    set_stdout(RunLogTee(_saved_stdout, post_log))
                    for sink in sinks:
                        sink.attach(post_log)
        if held and leaving is None:
            raise deferred_interrupt(held[0])
    # For a run after a hard kill from here on (recover_killed_trial): the recorder and the
    # stack have stopped.
    run_marker.note(marker_root, trial_stage="after teardown")

    if detail.startswith("execution error") and "record" not in procs:
        # The trial failed before its recorder started (a required setup step, an error
        # before the recording): nothing was recorded, so there is no recording to check
        # and no metadata to write. Before 0.1.5 the bag check ran anyway and added a second
        # failure ("the recorder left no data") to the failure report, and with the record
        # step disabled the trial was even called "ran".
        print(f"[runner] TRIAL FAILED - {detail}")
        return TrialResult(trial, None, "failed", detail, commands)

    if not steps["record"]:
        # No recorder was asked for, so no bag and NO metadata: an unrecorded
        # trial must never enter the coverage index. Useful for stack shakedowns
        # and manual sessions, honest about what it is.
        detail = f"{detail} | unrecorded (record step disabled) - not coverage".strip(" |")
        return TrialResult(trial, None, "ran", detail, commands)

    # An externally recorded bag is linked back into the repo before anything
    # else touches it. Everything downstream then works on the repo path exactly
    # as it always has: bag_has_data, the verify steps, trial_metadata.json, the
    # slim copy (which must stay in the repo, since fetch_slim_bags.sh pulls
    # experiments/*/bags_slim/) and trial_index's coverage glob. The link is
    # created AFTER recording because a recorder may refuse an output path that
    # already exists.
    if external_record:
        link = bags_dir / bag_dir.name
        try:
            hooks.run_foreground(["mkdir", "-p", str(bags_dir)], target, cwd=cwd, check=False)
            completed = hooks.run_foreground(["ln", "-sfn", str(bag_dir), str(link)],
                                             target, cwd=cwd, check=False)
            if getattr(completed, "returncode", 0) == 0:
                print(f"[runner] linked {link} -> {bag_dir}")
                bag_dir = link
            else:
                print(f"[runner] WARNING could not link the external {noun} into the repo; "
                      f"the trial is safe at {bag_dir} but will not be counted by "
                      f"trial_index until it is offloaded or linked by hand")
        except Exception as exc:  # noqa: BLE001 - never lose a finished trial
            print(f"[runner] WARNING linking the external {noun} failed ({exc}); "
                  f"the {noun} itself is intact at {bag_dir}")

    # Did the recorder actually produce a bag, on the machine that recorded it?
    # Asked before the metadata is written, because writing trial_metadata.json
    # is what turns a directory into a trial the index will count. An empty
    # directory that claims to be a finished trial is worse than a loud failure:
    # it silently satisfies a cell of the coverage grid forever.
    try:
        from .remote_exec_utils import write_trial_file
        recorded, why = config.backend().recorder.has_data(target, bag_dir)
    except Exception as exc:  # noqa: BLE001
        recorded, why = False, f"could not verify the {noun} ({exc})"
        write_trial_file = None  # type: ignore[assignment]

    if not recorded:
        detail = f"{detail} | no {noun} recorded: {why}".strip(" |") if detail else \
            f"no {noun} recorded: {why}"
        trace_step("bag check", "record", ok=False, output=str(why),
             note="the recorder left no data, so no trial_metadata.json was written")
        print(f"[runner] TRIAL FAILED - {detail}")
        print(f"[runner] no trial_metadata.json written: an empty {noun} must never "
              f"count as coverage")
        return TrialResult(trial, bag_dir, "failed", detail, commands)

    # Did the trial actually HAPPEN? Asked of the bag, not of an exit code.
    # SKIPPED for a scratch flight: the verify steps check the campaign's
    # contract ("did the trial the campaign wanted happen"), and a scratch
    # flight answers the operator's ad-hoc question instead. It can never count
    # as coverage anyway, so there is no cell for a false pass to poison.
    all_verify = list(config.verify_steps) + list(extra_verify or [])
    if scratch_label is not None and all_verify:
        print("[runner] verify steps SKIPPED - scratch recordings answer ad-hoc "
              "questions, not campaign cells")
        all_verify = []
    _t_verify = time.monotonic()
    for step in all_verify:
        cmd = templated_command(step["command"], trial, f"verify step {step['name']}",
                                **recording_placeholders(bag_dir, trial.values), **arg_ph)
        print(f"[verify] {step['name']}")
        _t_step = time.monotonic()
        completed = hooks.run_foreground(cmd, target, cwd=cwd, check=False)
        rc = getattr(completed, "returncode", 0)
        print(f"[verify] {step['name']} rc={rc} in {time.monotonic() - _t_step:.1f} s")
        trace_step(f"verify:{step['name']}", "verify", ok=rc == 0, since=_t_step, rc=rc,
                   output=getattr(completed, "stdout", "") or "")
        if rc != 0:
            tail = (getattr(completed, "stdout", "") or "").strip().splitlines()
            # "does not count", not "did not happen": a verify step runs on a recorded bag
            # after an action that returned 0, so the robot usually DID move, only not as
            # the experiment required.
            # The words "verify step" stay first: trial_decisions.abort_is_verify_only reads them.
            reason = (f"verify step {step['name']!r} failed (rc={rc}) — the trial ran and was "
                      f"recorded, but it does not count")
            if tail:
                reason += "\n" + "\n".join(tail[-6:])
            detail = f"{detail} | {reason}".strip(" |") if detail else reason
            break

    if all_verify:
        print(f"[verify] all steps done in {time.monotonic() - _t_verify:.1f} s")
        mark("verify_done")
    metadata = trial_metadata(trial, factors, config, trial_id=bag_dir.name)
    if scratch_label is not None:
        # The explicit marker, so the bag stays honest wherever it ends up:
        # bags_scratch/ is excluded from the index by name, and this field is
        # the second lock (trial_index refuses scratch: true even inside bags/,
        # should anyone ever move one there by hand).
        metadata["scratch"] = True
        if scratch_label:
            metadata["scratch_label"] = scratch_label
    # Which disk the bytes actually went to. Recorded because an offloaded or
    # externally recorded bag is one an analysis may fail to open a month later,
    # and "where was it written" should be answerable from the bag rather than
    # from whoever was standing at the rig. Bookkeeping, not a coverage axis
    # (trial_index.NON_FACTOR_FIELDS lists it).
    metadata["bag_storage"] = f"external:{record_dir}" if external_record else "repo"
    # The steps an operator turned off for this trial (the web interface's steps form), so a
    # trial whose action never ran is not written like a full one. Recorded here, not
    # judged: whether such a trial counts is a separate decision. A list, so the index never
    # takes it for a factor. Written only when a step was off, so other records are unchanged.
    if skipped:
        metadata["steps_disabled"] = list(skipped)
    # WHICH CODE RAN IT. Probed on `target` (the rig's own checkout, which is
    # often behind the operator's) and cached per host, so a 40-trial
    # campaign pays one ssh round-trip rather than 40. Never fatal: the trial
    # has already run, and losing it to a git query would be absurd.
    stamp_code_version(metadata, target)
    # Experiment-declared provenance (an autopilot checkout, a simulator release):
    # facts about the apparatus that code_version's repo HEAD cannot carry.
    # A checked factor's realized value, measured from the bag:
    # the gate measured the condition before recording, this measures what the
    # recording actually saw, so declared and realized can be compared later.
    all_probes = list(config.metadata_probes) + cs.factor_realized_probes(trial.values, factors,
                                                                            trial.named)
    if all_probes:
        probed = run_metadata_probes(all_probes, hooks, target, cwd,
                                     placeholders={**trial.values,
                                                   **recording_placeholders(bag_dir, trial.values),
                                                   **arg_ph})
        metadata.update(probed)
        if probed:
            print("[runner] metadata probes: " + ", ".join(f"{k}={v}" for k, v in probed.items()))
    # An execution error (the action could not start, or the runner lost it) is a trial that
    # did not happen either: written as aborted, it never counts (found 2026-11-25: such a
    # trial was written with aborted false and counted as coverage).
    action_failed = (detail.startswith("action returned rc=")
                     or detail.startswith("execution error")
                     or detail.startswith(MANUAL_WINDOW_STOPPED)
                     or detail.startswith(STOPPED_BEFORE)
                     or "verify step" in detail)
    if action_failed:
        # The trajectory never ran (or died part-way), so this is NOT a flight.
        # Written up as ABORTED rather than left without metadata: the index
        # excludes aborted trials from coverage, so it cannot satisfy a cell,
        # while the bag stays visible with its reason attached instead of
        # becoming an anonymous directory nobody can account for.
        metadata["aborted"] = True
        # The schema requires abort_reason whenever aborted is true; without it
        # the runner writes metadata its own contract rejects.
        metadata["abort_reason"] = detail or "action/verify failed (no detail captured)"
        if detail.startswith("action returned rc="):
            code = _re.match(r"action returned rc=(-?\d+)", detail)
            ended_by = action_signal_phrase(int(code.group(1))) if code else None
            if ended_by:
                # A signal ended the action (Ctrl-C reached it, a stop, the action timeout):
                # it did not fail on its own, so the message does not say it failed.
                print(f"[runner] TRIAL FAILED - the action was {ended_by}, so the trial did not "
                      "complete; recorded as aborted, so it cannot count as coverage")
            else:
                print("[runner] TRIAL FAILED - the action failed, so the trial did not happen as "
                      "planned; recorded as aborted, so it cannot count as coverage")
        elif detail.startswith("execution error"):
            print("[runner] TRIAL FAILED - the runner could not run the action as planned; "
                  "recorded as aborted, so it cannot count as coverage")
        elif detail.startswith(MANUAL_WINDOW_STOPPED):
            print("[runner] TRIAL STOPPED - a stop ended the manual window early; recorded as "
                  "aborted, so it cannot count as coverage")
        elif detail.startswith(STOPPED_BEFORE):
            print("[runner] TRIAL STOPPED - a stop arrived before the trial's action or manual "
                  "window started; recorded as aborted, so it cannot count as coverage")
        else:
            print("[runner] TRIAL FAILED - a verify step rejected the recorded trial; recorded "
                  "as aborted, so it cannot count as coverage (trials reverify, after a rule fix)")
    if gate_result is not None:
        metadata["preflight"] = gate_result.as_metadata()
        if pre_launch_meta is not None:
            # The pre-launch checks, inside the same block (no new contract field).
            metadata["preflight"]["pre_launch"] = pre_launch_meta
    if calibration_results:
        metadata["factor_calibration"] = calibration_results
    if detail:
        metadata["notes"] = detail
    try:
        from .trial_metadata_schema import annotate
        # Against the contract of the root this config came from, not the working
        # directory's project (otherwise a test root would be checked against the
        # example project's contract).
        annotate(metadata, config.experiment, experiments_root=config.experiments_root)
    except Exception as exc:  # noqa: BLE001 - never lose a finished trial
        print(f"[runner] metadata validation unavailable ({exc}) - continuing")

    # Next to the bag, which for a remote trial means on the rig, not here. Whole or not at
    # all, and a write that fails (a full disk) fails the trial ON RECORD instead of ending the
    # campaign with a traceback, a 0-byte file and no ledger line. The ledger line follows the
    # metadata, and says whether it was written.
    try:
        write_trial_file(target, bag_dir / "trial_metadata.json",
                         json.dumps(metadata, indent=2))
    except Exception as exc:  # noqa: BLE001
        reason = (f"trial_metadata.json could not be written ({exc}): the {noun} is at "
                  f"{bag_dir}, and the trial does not count")
        detail = f"{detail} | {reason}".strip(" |") if detail else reason
        trace_step("metadata", "metadata", ok=False, output=str(exc))
        print(_c("31;1", f"[runner] TRIAL FAILED - {reason}"))
        return TrialResult(trial, bag_dir, "failed", detail, commands)
    _ctx["metadata"] = {"aborted": metadata.get("aborted"),
                        "abort_reason": metadata.get("abort_reason")}

    # What the recorder does with a finished recording (a text export, a reduced copy).
    # Never fatal: the trial has happened.
    try:
        config.backend().recorder.after_trial(bag_dir, target, hooks, cwd, reduced=slim)
    except Exception as exc:  # noqa: BLE001
        print(f"[runner] work after the trial skipped ({exc})")

    status = "failed" if (action_failed or detail.startswith("execution error")) else "ran"
    return TrialResult(trial, bag_dir, status, detail, commands,
                       contract_problems=[str(p) for p in metadata.get("_schema_problems") or []])


from .remote_exec_utils import package_module_command  # noqa: E402,F401  (re-exported)
from .remote_exec_utils import (clear_pending_stop, deferred_interrupt,  # noqa: E402
                                hold_window, interrupt_signal_name, interrupts_held,
                                output_survives_hangup, stop_signals_interrupt,
                                take_pending_stop)


#: The attempt ledger's file name, under experiments/<name>/runs/.
ATTEMPT_LEDGER_NAME = "attempts.jsonl"

#: Output lines a failing step keeps in the step trace.
TRACE_TAIL_LINES = 12
#: The run-log line the runner prints when the teardown starts.
TEARDOWN_STARTED = "[runner] teardown started: the recorder first, then the stack"
#: Lines of stack deaths a ledger line and a failure report keep.
STACK_DEATH_LINES = 5


def stack_deaths(run_log: Path, patterns: Iterable[str],
                 limit: int = STACK_DEATH_LINES) -> Optional[Dict[str, Any]]:
    """The lines of the run log, before the teardown started, that say a process of the stack
    died (the backend's ``death_patterns``): ``{"count", "lines"}`` with the first ``limit``
    lines, or None when there are none, no pattern or no run log. A death in the teardown is
    the stop itself and is left out. Never raises."""
    try:
        compiled = [_re.compile(p) for p in patterns or ()]
    except _re.error:
        return None
    if not compiled:
        return None
    count, lines = 0, []
    try:
        with Path(run_log).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if TEARDOWN_STARTED in line:
                    break
                if any(p.search(line) for p in compiled):
                    count += 1
                    if len(lines) < limit:
                        lines.append(_ANSI_RE.sub("", line.rstrip())[:300])
    except OSError:
        return None
    return {"count": count, "lines": lines} if count else None


def _note_stack_deaths(ctx: Dict[str, Any], config: "RunnerConfig", runs_dir: Path) -> None:
    """Put the stack deaths of an attempt's run log into its context, for the ledger."""
    label = ctx.get("label")
    if not label:
        return
    try:
        patterns = config.backend().death_patterns
    except Exception:  # noqa: BLE001 - an unknown backend lists none
        return
    deaths = stack_deaths(Path(runs_dir) / f"{label}.log", patterns)
    if deaths:
        ctx["stack_deaths"] = deaths


def _gate_note(gate: Optional[Dict[str, Any]]) -> str:
    """The gate's verdict, mode and failed checks in one line, for the step trace."""
    if not isinstance(gate, dict):
        return ""
    from .trial_records import _failed_names
    note = f"{gate.get('verdict') or '?'} ({gate.get('mode') or 'binding'})"
    failed = _failed_names(gate.get("failed_checks"))
    if failed:
        note += ": " + "; ".join(failed)
    return note


def failure_report(record: Dict[str, Any], *, run_log_written: Optional[bool] = None) -> Optional[str]:
    """The failure report of one attempt, as markdown, or None for a trial that ran.

    Written for whoever debugs the attempt next, a person or a coding agent: the
    first failing step with its evidence, the step trace, and where the rest of
    the evidence is. It ends with empty findings headings in the shape of
    ASPIRE's findings file (Lu et al. 2026), so a diagnosis is written down next
    to the attempt it explains. Pure, so tests can assert its content.
    ``run_log_written`` False says that the attempt ended before its run log was opened.
    """
    status = record.get("status")
    if status == "ran" and not record.get("aborted"):
        return None
    label = record.get("trial_label") or "unlabeled attempt"
    trace = [s for s in record.get("trace") or [] if isinstance(s, dict)]
    failing = [s for s in trace if not s.get("ok")]
    first = next((s for s in failing if s.get("blocking", True)), None)
    values = ", ".join(f"{k}={v}" for k, v in sorted((record.get("values") or {}).items()))
    lines = [
        f"# Failure report: {label}",
        "",
        f"Written by the trial runner at {record.get('ts_end')}. Read this first, then the "
        f"evidence it points to. Fill in the findings at the end once the cause is known.",
        "",
        f"- **Status:** {status}" + (" (aborted)" if record.get("aborted") else ""),
        f"- **Experiment:** {record.get('experiment')}, campaign {record.get('campaign')}, "
        f"host {record.get('host')}",
        f"- **Condition:** {values or 'all defaults'}, repetition {record.get('repetition')}",
    ]
    if record.get("abort_reason"):
        lines.append(f"- **Abort reason:** {record['abort_reason'].splitlines()[0]}")
    lines += ["", "## First failing step", ""]
    if first is None:
        lines.append("No step in the trace failed. The runner's detail says:")
        lines += ["", "```text", (record.get("detail") or "(no detail)").strip(), "```"]
    else:
        # A step without a time (a killed runner's) says none.
        where = f", at t = {first['t_s']} s" if first.get("t_s") is not None else ""
        if "duration_s" in first:
            where += f", after {first['duration_s']} s"
        lines.append(f"**{first.get('step')}** ({first.get('kind')}){where}"
                     + (f", rc = {first['rc']}" if "rc" in first else "") + ".")
        if first.get("note"):
            lines += ["", first["note"]]
        if first.get("output_tail"):
            lines += ["", "```text", *first["output_tail"], "```"]
    deaths = record.get("stack_deaths")
    if isinstance(deaths, dict) and deaths.get("lines"):
        lines += ["", f"While the trial ran, the run log shows {deaths.get('count')} process(es) "
                      f"of the stack that died. A step that failed after a death may show only its "
                      f"effect. The first:", "", "```text", *deaths["lines"], "```"]
    others = [s for s in failing if s is not first]
    if others:
        lines += ["", "Other failing steps:"]
        lines += [f"- {s.get('step')} ({s.get('kind')})"
                  + (", did not block" if s.get("blocking") is False else "")
                  + (f": {s['note']}" if s.get("note") else "") for s in others]
    gate = record.get("gate")
    if isinstance(gate, dict):
        lines += ["", "## T-0 gate", "", f"- {_gate_note(gate)}"]
    if trace:
        lines += ["", "## Step trace", "", "| t (s) | step | kind | rc | result |",
                  "|---|---|---|---|---|"]
        for s in trace:
            result = "ok" if s.get("ok") else ("failed, did not block"
                                               if s.get("blocking") is False else "FAILED")
            lines.append(f"| {s.get('t_s', '')} | {s.get('step')} | {s.get('kind')} | "
                         f"{s.get('rc', '')} | {result} |")
    bag = record.get("bag_dir")
    if not record.get("trial_label"):
        run_log = "none, the attempt ended before it had a label, which names the run log"
    elif run_log_written is False:
        run_log = f"none, the attempt ended before `runs/{label}.log` was opened"
    else:
        run_log = f"`runs/{label}.log`"
    lines += ["", "## Evidence", "",
              f"- Run log: {run_log}",
              f"- Ledger line: `runs/{ATTEMPT_LEDGER_NAME}`, ts_start {record.get('ts_start')}"]
    if bag:
        try:
            recorder = backends.active().recorder
            noun, extra = recorder.noun.capitalize(), getattr(recorder, "sidecar_note", "")
        except backends.BackendError:
            noun, extra = "Recording", ""
        lines += [f"- {noun}: `{bag}`, with `trial_metadata.json`{extra} beside it "
                  f"(on the host that recorded it)"]
    elif status == "blocked":
        lines += [f"- Gate log: `runs/preflight_gate.jsonl`, and `{backends.record_dirs()['recordings']}/{label}/gate_refusal.json` "
                  f"if the aux launches left a directory"]
    lines += ["", "## Findings", "",
              "- **Symptom:**",
              "- **Root cause:**",
              "- **Fix:**",
              "- **Verified by:**",
              "- **Lesson to keep** (a gate check, a verify step, a lint rule or a note):",
              ""]
    return "\n".join(lines)


def write_failure_report(record: Dict[str, Any], runs_dir: Path) -> Optional[Path]:
    """Write ``runs/<label>.failure.md`` for an attempt that did not run. Never raises."""
    try:
        named = record.get("trial_label")
        text = failure_report(record, run_log_written=(
            (Path(runs_dir) / f"{named}.log").is_file() if named else None))
        if text is None:
            return None
        label = named or f"attempt_{record.get('ts_start', '')}"
        path = Path(runs_dir) / f"{label}.failure.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"[runner] failure report: {path}")
        return path
    except Exception as exc:  # noqa: BLE001 - a report never outranks a trial
        print(f"[runner] failure report not written ({exc}) - continuing")
        return None


def run_trial(trial: cs.TrialSpec, factors: Dict[str, cs.Factor], config: RunnerConfig,
              bags_dir: Path, *, campaign_name: Optional[str] = None,
              session_id: Optional[str] = None, ledger: bool = True,
              **kwargs: Any) -> TrialResult:
    """One trial, end to end (see ``_run_trial`` for the order), plus its ledger line.

    The ledger line is written for every EXECUTED attempt,
    blocked, failed or ran, to ``<experiment>/runs/attempts.jsonl``: label,
    factor values, status, aborted and its reason, the gate's verdict and mode,
    and the stage timings. A dry run writes nothing. Writing it is never fatal.

    An executed attempt holds the run marker (run_marker.py) until
    its ledger line is written, so an uploader waits for the complete trial.
    """
    if kwargs.get("dry_run", True):
        return _run_trial_logged(trial, factors, config, bags_dir, campaign_name=campaign_name,
                                 session_id=session_id, ledger=ledger, **kwargs)
    root = Path(bags_dir).resolve().parents[1]
    with hold_run_marker(root, experiment=trial.experiment,
                         campaign=campaign_name, label=trial.describe()):
        # Where this trial's stack runs, for a stop typed on this machine (host_registry
        # robot_targets): the level, the robots it applies to (None = every robot) and
        # whether it is a simulation, which never moves a stop.
        run_marker.note(root, execution_host=trial.host(factors), label=trial.describe(),
                        robots=[r["name"] for r in getattr(config, "robots", None) or []] or None,
                        simulation=not trial_is_hardware(trial, factors, config),
                        session=session_id)
        _print_stop_targets(root)
        try:
            return _run_trial_logged(trial, factors, config, bags_dir, campaign_name=campaign_name,
                                     session_id=session_id, ledger=ledger, **kwargs)
        finally:
            # The attempt is on record now (its ledger line, or its finalization after an
            # interrupt): a later run has nothing of it to recover.
            run_marker.note(root, trial=None, trial_stage=None)


def hold_run_marker(experiments_root: Path, **info: Any) -> contextlib.ExitStack:
    """The run marker of an executed run (run_marker.running), for a ``with`` block.

    Taking it refuses the run when another live run of this project holds the marker
    (otherwise two runners started 1.5 s apart record every cell twice, each recording
    holding the other runner's lines). Here and not in main(), so a run
    started from the web interface, which calls run_plan, is refused too. The refusal is a
    RunnerError, printed first so the run log says it. So is a killed run of this machine
    whose process groups still run, and the trial of a killed run whose groups
    have ended is put on record first (recover_killed_trial).
    """
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(run_marker.running(experiments_root, on_dead=recover_killed_trial,
                                               **info))
    except run_marker.RunRefused as exc:
        print(_c("31;1", f"[runner] REFUSED - {exc}"), flush=True)
        refused = RunnerError(str(exc))
        refused.printed = True
        raise refused from None
    return stack


#: The abort reason of a trial whose runner was killed hard during the trial.
KILLED_REASON = "the runner was killed during the trial, no teardown ran"
#: ... and after the recorder and the stack had stopped.
KILLED_AFTER_TEARDOWN_REASON = ("the runner was killed after the recorder and the stack had "
                                "stopped, before it wrote the trial")


def _note_trial_in_marker(root: Path, trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                          config: RunnerConfig, bag_dir: Path, target: Any, *,
                          link: Optional[Path], runs_dir: Path, scratch: bool,
                          storage: str) -> None:
    """Note the trial now starting in the run marker, with what a later run needs to put it
    on record when this runner is killed hard (recover_killed_trial). Never fatal."""
    try:
        metadata = trial_metadata(trial, factors, config, trial_id=bag_dir.name)
        metadata["bag_storage"] = storage
        if scratch:
            metadata["scratch"] = True
        started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        attempt = attempt_record(trial, factors, config, TrialResult(trial, bag_dir, "interrupted"),
                                 {"label": bag_dir.name}, started=started, campaign_name=None,
                                 session_id=None, scratch=scratch)
        run_marker.note(root, trial_stage="running", trial={
            "bag_dir": str(bag_dir), "link": str(link) if link is not None else None,
            "remote": getattr(target, "host", None) if target is not None else None,
            "backend": config.backend().name, "runs_dir": str(runs_dir),
            "metadata": metadata, "attempt": attempt})
    except Exception as exc:  # noqa: BLE001
        print(f"[runner] the run marker does not name this trial ({exc}) - continuing")


def recover_killed_trial(record: Dict[str, Any]) -> Optional[Path]:
    """Put the trial of a runner killed hard on record.

    ``record`` is the run marker that runner left (run_marker calls this when its process
    is gone and none of its process groups runs any more). A recording with data and no
    trial_metadata.json gets metadata written as ABORTED, so it never counts and is no
    longer an anonymous directory, and the attempt gets its ledger line as
    ``interrupted``. A trial recorded on another host is only written to the ledger.
    Returns the metadata path written, or None. Never raises.
    """
    pending = record.get("trial")
    if not isinstance(pending, dict) or not pending.get("bag_dir"):
        return None
    try:
        bag_dir = Path(pending["bag_dir"])
        runs_dir = Path(pending.get("runs_dir") or bag_dir.parents[1] / "runs")
        ledger = runs_dir / ATTEMPT_LEDGER_NAME
        if _ledger_names(ledger, bag_dir.name):
            return None   # the runner wrote its line just before it died
        reason = (KILLED_AFTER_TEARDOWN_REASON if record.get("trial_stage") == "after teardown"
                  else KILLED_REASON)
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        recovered = {"by": "the next run", "at": now, "runner_pid": record.get("pid"),
                     "runner_host": record.get("host")}
        meta_path = bag_dir / "trial_metadata.json"
        written = None
        if pending.get("remote"):
            # The groups checked here are only the ssh clients.
            print(f"[runner] the killed trial {bag_dir.name} recorded on {pending['remote']}: "
                  f"its recording is not checked from here, and its recorder and stack may "
                  f"still run there: clean up there before the next trial (the warning above "
                  f"says how)")
        elif bag_dir.is_dir() and not _metadata_in_place(meta_path) \
                and backends.load(pending["backend"]).recorder.holds_data(bag_dir):
            metadata = dict(pending.get("metadata") or {})
            metadata.update(aborted=True, abort_reason=reason, notes=reason, _recovered=recovered)
            from .remote_exec_utils import write_trial_file
            write_trial_file(None, meta_path, json.dumps(metadata, indent=2))
            written = meta_path
            print(f"[runner] RECOVERED - {meta_path} written as aborted: {reason}")
            link = pending.get("link")
            if link and not os.path.lexists(link):
                Path(link).parent.mkdir(parents=True, exist_ok=True)
                os.symlink(bag_dir, link)
        meta = None
        if not pending.get("remote") and _metadata_in_place(meta_path):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        row = dict(pending.get("attempt") or {})
        row.update(ts_end=now, status="interrupted",
                   campaign="scratch" if row.get("scratch") else record.get("campaign"),
                   session=record.get("session"), metadata_written=meta is not None,
                   aborted=(meta or {}).get("aborted"), abort_reason=(meta or {}).get("abort_reason"),
                   detail=reason, _recovered=recovered)
        # The kill is the step that ended the attempt, for the failure report (no time: the
        # runner that knew it is gone).
        row["trace"] = [*(row.get("trace") or []),
                        {"step": "runner killed", "kind": "interrupt", "ok": False, "note": reason}]
        runs_dir.mkdir(parents=True, exist_ok=True)
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, default=str) + "\n")
        write_failure_report(row, runs_dir)
        print(f"[runner] the killed attempt {bag_dir.name} is in {ledger} as interrupted")
        return written
    except Exception as exc:  # noqa: BLE001 - never fatal to the new run
        print(f"[runner] the killed run's trial was not put on record ({exc})")
        return None


def _metadata_in_place(path: Path) -> bool:
    """A trial_metadata.json with content (an empty one is what a failed write left)."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def _ledger_names(ledger: Path, label: str) -> bool:
    """True when the attempt ledger has a line for ``label``."""
    try:
        with ledger.open(encoding="utf-8") as handle:
            for line in handle:
                if label not in line:
                    continue
                try:
                    if json.loads(line).get("trial_label") == label:
                        return True
                except (ValueError, AttributeError):
                    continue
    except OSError:
        pass
    return False


def _print_stop_targets(experiments_root: Path) -> None:
    """Print where a stop typed on this machine goes now. Never fatal.

    Only for a hardware trial: the resolver ignores a simulation's marker, so the line would
    only repeat robots.yaml. The operator reads it in the run log before the trial.
    """
    from . import host_registry
    try:
        record = run_marker.read_live(experiments_root)
        robots_path = Path(experiments_root) / "common" / "config" / "robots.yaml"
        if not record or record.get("simulation") or not robots_path.is_file():
            return
        import yaml
        robots = (yaml.safe_load(robots_path.read_text(encoding="utf-8")) or {}).get("robots") or {}
        targets = host_registry.robot_targets(robots_path, robots, marker=record)
        where = ", ".join(f"{t.robot} -> {t.describe()}" for t in targets.values())
        print(f"[runner] estop.sh on this machine reaches: {where}")
    except Exception as exc:  # the line is a help, never a reason to stop a trial
        print(f"[runner] could not resolve the e-stop targets ({exc}) - estop.sh --list shows them")


def _run_trial_logged(trial: cs.TrialSpec, factors: Dict[str, cs.Factor], config: RunnerConfig,
                      bags_dir: Path, *, campaign_name: Optional[str] = None,
                      session_id: Optional[str] = None, ledger: bool = True,
                      **kwargs: Any) -> TrialResult:
    """run_trial() without the run marker."""
    ctx: Dict[str, Any] = {}
    started = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    try:
        result = _run_trial(trial, factors, config, bags_dir, _ctx=ctx, **kwargs)
    except KeyboardInterrupt as interrupt:
        # INTERRUPTED: a SIGINT mid-trial tears the stack down (the finally
        # inside _run_trial), and without this it would leave a recorded bag
        # with no trial_metadata.json and no ledger line, invisible to the index
        # rather than excluded with a reason. The trial is finalized as ABORTED
        # before the interrupt propagates.
        if ledger and not kwargs.get("dry_run", True):
            # A second interrupt must not cut the writing of the aborted metadata.
            with interrupts_held("the interrupted trial is written as aborted"):
                _finalize_interrupted(trial, factors, config, bags_dir, ctx, started=started,
                                      campaign_name=campaign_name, session_id=session_id,
                                      scratch=kwargs.get("scratch_label") is not None,
                                      signal_name=interrupt_signal_name(interrupt))
        raise
    except Exception as error:
        # An error that escapes the trial after the recording started (a verify step whose
        # command cannot be rendered, a full disk) would otherwise lose the trial: a recording
        # without trial_metadata.json and no ledger line, although this function promises a
        # line for every executed attempt. It is written as aborted, with the error as the
        # reason, before the error goes on.
        if ledger and not kwargs.get("dry_run", True):
            marks = {k: v for k, v in (ctx.get("marks") or {}).items()
                     if not k.startswith("teardown")}
            stage = max(marks, key=marks.get) if marks else "before any stage"
            with interrupts_held("the failed trial is written as aborted"):
                _finalize_interrupted(trial, factors, config, bags_dir, ctx, started=started,
                                      campaign_name=campaign_name, session_id=session_id,
                                      scratch=kwargs.get("scratch_label") is not None,
                                      reason=(f"execution error after stage {stage!r}: "
                                              f"{type(error).__name__}: {error}; the trial "
                                              f"did not finish, so it cannot count as coverage"),
                                      status="failed")
        raise
    finally:
        if "post_log" in ctx:
            _close_run_log(*ctx.pop("post_log"))
    # A dry run writes nothing, including a dry run REFUSED before its preview.
    if result.status == "dry-run" or not ledger or kwargs.get("dry_run", True):
        return result
    if result.status != "ran" or result.detail:
        _note_stack_deaths(ctx, config, bags_dir.parent / "runs")
    record = attempt_record(trial, factors, config, result, ctx, started=started,
                            campaign_name=campaign_name, session_id=session_id,
                            scratch=kwargs.get("scratch_label") is not None)
    result.ledger = record
    try:
        path = bags_dir.parent / "runs" / ATTEMPT_LEDGER_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
    except Exception as exc:  # noqa: BLE001 - a ledger line never outranks a trial
        print(f"[runner] attempt ledger not written ({exc}) - continuing")
    write_failure_report(record, bags_dir.parent / "runs")
    return result


def _note_gate_refusal(bag_dir: Path, gate: Optional[Dict[str, Any]], detail: str) -> None:
    """Explain a bag directory that a NO-GO left behind (never fatal).

    Aux launches start BEFORE the gate (the gate checks what they bring up),
    and some write sidecars into the trial's directory (a resource sampler's
    CSV, for example), so a blocked attempt can leave a directory with sidecars
    and no recording, which looks like a trial the gate had let through. This
    file says what it is. No recording, no trial_metadata.json: the index never reads it.
    """
    try:
        if not bag_dir.is_dir():
            return
        note = {"status": "blocked", "recorded": False,
                "why": "the T-0 gate was NO-GO; this directory holds only sidecars of aux "
                       "launches started before the gate. Nothing was recorded or flown.",
                "detail": detail[:2000],
                "gate": {k: (gate or {}).get(k) for k in
                         ("verdict", "mode", "failed_checks", "factor_checks", "checked_at")}}
        (bag_dir / "gate_refusal.json").write_text(json.dumps(note, indent=2) + "\n",
                                                   encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[runner] gate_refusal.json not written ({exc})")


#: The detail of a trial whose manual window (the action step disabled) a stop ended early.
MANUAL_WINDOW_STOPPED = "manual window stopped by the operator"
#: The start of the reason of a trial that a stop ended before its recorder, its action or
#: its manual window started (remote_exec_utils._STOP_PENDING).
STOPPED_BEFORE = "stopped by the operator before"


def action_signal_phrase(rc: int) -> Optional[str]:
    """How a signal ended the action, for a negative return code (``subprocess`` reports a
    process killed by signal N as -N), else None. "interrupted (SIGINT)" for Ctrl-C,
    "stopped (SIGTERM)" for a stop or the action timeout, "killed (SIGKILL)", and
    "ended by SIG<name>" for any other signal."""
    if rc >= 0:
        return None
    import signal as _signal
    try:
        name = _signal.Signals(-rc).name
    except ValueError:
        name = f"signal {-rc}"
    verb = {"SIGINT": "interrupted", "SIGTERM": "stopped", "SIGKILL": "killed"}.get(name)
    return f"{verb} ({name})" if verb else f"ended by {name}"


def _finalize_interrupted(trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                          config: RunnerConfig, bags_dir: Path, ctx: Dict[str, Any], *,
                          started: str, campaign_name: Optional[str],
                          session_id: Optional[str], scratch: bool,
                          reason: str = "", recovered: Optional[Dict[str, Any]] = None,
                          signal_name: str = "SIGINT",
                          status: str = "interrupted") -> Optional[Path]:
    """Write ABORTED metadata into an interrupted trial's bag, and its ledger line.

    Only when the bag directory holds a recording and no trial_metadata.json:
    a capture-truth file that exists is never touched. Returns the metadata
    path written, or None. Never raises.
    """
    try:
        bag_dir = ctx.get("bag_dir") or (bags_dir / ctx["label"] if ctx.get("label") else None)
        # The stage the trial had reached: the teardown's own marks come after the interrupt
        # and do not say where it happened (every reason would name 'teardown_done').
        marks = {k: v for k, v in (ctx.get("marks") or {}).items() if not k.startswith("teardown")}
        last = max(marks, key=marks.get) if marks else "before any stage"
        by = {"SIGINT": "interrupted by the operator (SIGINT)",
              "SIGTERM": "stopped by SIGTERM (a stop request)",
              "SIGHUP": "stopped by SIGHUP (the terminal closed)"}.get(signal_name,
                                                                      f"stopped by {signal_name}")
        reason = reason or (f"{by} after stage {last!r}: "
                            f"the trial did not finish, so it cannot count as coverage")
        # The interrupt (or the error that escaped the trial) is the step that ended the
        # attempt: in the trace, so the failure report names it as the first failing step.
        # Before 0.1.5 the report said "No step in the trace failed" for every interrupt.
        t0 = ctx.get("t_start")
        when = ctx.get("interrupted_at") or time.monotonic()
        step = {"step": f"interrupted ({signal_name})" if status == "interrupted" else "execution error",
                "kind": "interrupt" if status == "interrupted" else "error", "ok": False,
                "note": reason[:500]}
        if t0 is not None:
            step["t_s"] = round(when - t0, 2)
        ctx.setdefault("trace", []).append(step)
        written = None
        if bag_dir is not None and Path(bag_dir).is_dir() \
                and config.backend().recorder.holds_data(Path(bag_dir)) \
                and not (Path(bag_dir) / "trial_metadata.json").exists():
            metadata = trial_metadata(trial, factors, config, trial_id=Path(bag_dir).name)
            metadata["aborted"] = True
            metadata["abort_reason"] = reason
            if ctx.get("gate"):
                metadata["preflight"] = ctx["gate"]
            if scratch:
                metadata["scratch"] = True
            if recovered:
                metadata["_recovered"] = recovered
            path = Path(bag_dir) / "trial_metadata.json"
            # Whole or not at all: a half-written file would hide the trial.
            from .remote_exec_utils import write_trial_file
            write_trial_file(None, path, json.dumps(metadata, indent=2) + "\n")
            written = path
            ctx["metadata"] = {"aborted": True, "abort_reason": reason}
            print(f"[runner] INTERRUPTED - {path} written as aborted: {reason}")
        result = TrialResult(trial, Path(bag_dir) if bag_dir else None, status, reason, [])
        _note_stack_deaths(ctx, config, bags_dir.parent / "runs")
        record = attempt_record(trial, factors, config, result, ctx, started=started,
                                campaign_name=campaign_name, session_id=session_id,
                                scratch=scratch)
        if recovered:
            record["_recovered"] = recovered
        path = bags_dir.parent / "runs" / ATTEMPT_LEDGER_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        write_failure_report(record, path.parent)
        return written
    except Exception as exc:  # noqa: BLE001 - never mask the interrupt
        print(f"[runner] interrupted trial not finalized ({exc})")
        return None


def attempt_record(trial: cs.TrialSpec, factors: Dict[str, cs.Factor],
                   config: RunnerConfig, result: TrialResult, ctx: Dict[str, Any], *,
                   started: str, campaign_name: Optional[str],
                   session_id: Optional[str], scratch: bool) -> Dict[str, Any]:
    """The ledger line of one attempt (pure, so tests can assert its shape)."""
    gate = ctx.get("gate") or None
    meta = ctx.get("metadata")
    wall = ctx.get("wall") or {}
    window = ([wall["action_start"], wall["action_end"]]
              if "action_start" in wall and "action_end" in wall else None)
    return {
        "ts_start": started,
        "ts_end": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "experiment": config.experiment,
        "campaign": "scratch" if scratch else campaign_name,
        "session": session_id,
        "trial_label": ctx.get("label"),
        "bag_dir": str(result.bag_dir) if result.bag_dir is not None else None,
        "scratch": scratch,
        "values": dict(trial.values),
        "repetition": trial.repetition,
        "order": dict(trial.order) if trial.order else None,
        "host": trial.host(factors),
        "status": result.status,
        "metadata_written": meta is not None,
        # The contract problems written into trial_metadata.json ([] for none, None without
        # metadata): such a trial is recorded but unverified, and never counts.
        "contract_problems": result.contract_problems,
        "aborted": (meta or {}).get("aborted"),
        "abort_reason": (meta or {}).get("abort_reason"),
        "detail": (result.detail or "")[:2000],
        "gate": ({k: gate.get(k) for k in ("mode", "verdict", "status", "allowed",
                                           "overridden", "override_reason",
                                           "failed_checks", "duration_s", "n_checks",
                                           "factor_checks")}
                 if isinstance(gate, dict) else None),
        "timings_s": dict(ctx.get("marks") or {}),
        # Which operator and setup steps this attempt got: first or repeat.
        "step_set": ctx.get("step_set"),
        # What ran, how long, how it ended, and a failing step's output tail.
        # The failure report is written from this.
        "trace": list(ctx.get("trace") or []),
        # Run-log lines that say a process of the stack died while the trial ran
        # (Backend.death_patterns): {"count", "lines"}, or None.
        "stack_deaths": ctx.get("stack_deaths"),
        "action_window": window,
        # What the voice daemon was asked to say, and when. "sent" means
        # a datagram left the runner, not that anyone heard it.
        "voice": ctx.get("voice"),
    }


def gate_factor_problems(campaign: "cs.Campaign", config: RunnerConfig,
                         override_reason: str = "") -> List[str]:
    """Why a campaign naming a `gate` factor may not run, if it may not."""
    named = [n for n in cs.gate_factors(campaign.factors)
             if n in campaign.sweep or n in campaign.fixed]
    problems: List[str] = []
    if not named:
        return problems
    if not config.simulation:
        problems.append(f"campaign {campaign.name!r} names the gate factor(s) "
                        f"{', '.join(named)}, which only an experiment whose runner.yaml "
                        f"declares `simulation: true` may run: a shadow or disabled gate "
                        f"lets a trial proceed past a NO-GO")
    if override_reason:
        problems.append("--gate-override cannot be combined with a gate factor: the "
                        "factor already decides, per trial, whether a NO-GO blocks")
    return problems


def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (ValueError, OSError):   # a closed or detached stdin
        return False


#: Why a hardware trial without a gate is refused.
NO_GATE_ON_HARDWARE = ("a hardware trial runs only after a T-0 gate, and this run has none (no "
                       "gate checklist, or the gate was skipped): add the experiment's "
                       "config/preflight_checklist.json, or run the trial in simulation")
#: Why a hardware trial whose pose pause nobody can answer is refused.
NO_TERMINAL_ON_HARDWARE = ("a hardware trial waits at the pose pause until the operator types "
                           "go, and stdin is not a terminal, so nobody could type it: run it "
                           "in a terminal, or pass --no-pause to run without the pose pause "
                           "(the operator steps are then printed but not waited on)")


def hardware_trial_problems(domain: str, *, gated: bool, pause_before_action: bool,
                            has_pose_surface: bool,
                            stdin_is_tty: Optional[bool] = None) -> List[str]:
    """Why an EXECUTED trial of ``domain`` may not start, before anything of it runs.

    Two rules. A hardware trial with no T-0 gate (no checklist, or the web interface's "skip the
    gate") would otherwise run with a warning only, while the framework promises a gate before
    every trial. And a hardware run whose stdin is not a terminal would skip the pose pause
    ("type go") and the operator steps without a word, so the robot would move while nobody had
    confirmed anything. A simulation keeps both: its ungated run prints the UNGATED warning, and
    a headless simulation needs no operator. ``has_pose_surface`` is true when the caller
    confirms the pose itself (the web interface waits in the browser).

    The two places where an operator starts executed trials refuse with it before anything
    runs: ``trials run`` (a campaign and ``--scratch``) and the web interface's EXECUTE.
    run_plan and run_trial do not: they are library functions, and their gate and their
    confirmation surfaces are the caller's choice (the unit tests run them ungated).
    """
    if domain != "hardware":
        return []
    problems = []
    if not gated:
        problems.append(NO_GATE_ON_HARDWARE)
    tty = _stdin_is_tty() if stdin_is_tty is None else stdin_is_tty
    if pause_before_action and not has_pose_surface and not tty:
        problems.append(NO_TERMINAL_ON_HARDWARE)
    return problems


def hardware_plan_problems(plan: cp.Plan, config: RunnerConfig, **kwargs: Any) -> List[str]:
    """hardware_trial_problems() over every attempt the plan still needs, once per problem."""
    problems: List[str] = []
    for cell in plan.cells:
        if cell.needed(plan.include_unverified) <= 0:
            continue
        domain, _basis = cs.trial_domain(cell.values, plan.campaign.factors, config.simulation)
        for problem in hardware_trial_problems(domain, **kwargs):
            if problem not in problems:
                problems.append(problem)
    return problems


def gate_checklist(campaign: "cs.Campaign", experiments_root: Path) -> Tuple[str, Path]:
    """(path relative to the experiment, absolute path) of the campaign's gate checklist."""
    rel = campaign.preflight_checklist or "config/preflight_checklist.json"
    return rel, Path(experiments_root) / campaign.experiment / rel


def plan_command_problems(plan: cp.Plan, config: RunnerConfig, bags_dir: Path, *,
                          extra_verify: Optional[List[Dict[str, Any]]] = None,
                          steps: Optional[Dict[str, bool]] = None) -> List[str]:
    """Why a command of a planned attempt cannot be rendered, once per distinct problem.

    A verify step is rendered only after its trial recorded, because it gets the recording's
    directory. A placeholder typo in one (``{rates}`` for ``{rate}``) would therefore pass
    ``trials validate`` and the dry run, and then stop every executed trial after the
    stack had run and the recorder had recorded. Here every attempt of the plan
    is rendered before the first one starts, with a stand-in recording directory: only the
    placeholder names matter, and the ``{arg_*}`` of a launch argument can differ from one
    combination to the next. The launch command, the action, the setup steps and the aux
    launches are rendered the same way, as ``_run_trial`` renders them, so a placeholder
    that only a later combination lacks fails here too. The launch command is included: a
    typo in its template would stop the first executed trial, and leave a failed attempt and
    a failure report for a trial that never launched.
    """
    steps = {**DEFAULT_STEPS, **(steps or {})}
    campaign = plan.campaign
    setup = list(config.setup_steps) + list(getattr(campaign, "setup_steps", None) or [])
    if getattr(campaign, "robot_reset", True):
        setup += list(config.robot_resets)
    verify = list(config.verify_steps) + list(extra_verify or [])
    stand_in = Path(bags_dir) / "recording"
    found: Dict[str, str] = {}
    for item in cp.execution_order(plan):
        trial = cs.TrialSpec(campaign.experiment, dict(item.cell.values),
                             list(item.cell.non_defaults), repetition=item.repetition)
        arg_ph = {f"arg_{k}": v for k, v in trial.launch_args(campaign.factors).items()}
        recording = recording_placeholders(stand_in, trial.values)
        renders: List[Callable[[], Any]] = []
        if steps["setup"]:
            renders += [lambda s=s: templated_command(s["command"], trial, f"setup step {s['name']}",
                                                      **arg_ph) for s in setup]
        if steps["launch"]:
            # The backend's launcher builds the stack's command from the same values.
            renders.append(lambda: launch_command(trial, campaign.factors, config))
            renders += [lambda a=a: templated_command(a["command"], trial, f"aux launch {a['name']}",
                                                      **{**recording, **arg_ph})
                        for a in config.aux_launches]
        if steps["action"]:
            renders.append(lambda: action_command(trial, config, extra={**recording, **arg_ph}))
        if steps["record"]:
            renders += [lambda v=v: templated_command(v["command"], trial, f"verify step {v['name']}",
                                                      **recording, **arg_ph) for v in verify]
        for render in renders:
            try:
                render()
            except RunnerError as exc:
                found.setdefault(str(exc), trial.describe().strip())
    return [f"{problem} (first in the attempt {where})" for problem, where in found.items()]


def run_plan(plan: cp.Plan, config: RunnerConfig, bags_dir: Path, *,
             gate=None, dry_run: bool = True, limit: Optional[int] = None,
             hooks: Optional[ProcessHooks] = None, slim: bool = True,
             stop_on_block: Optional[bool] = None,
             steps: Optional[Dict[str, bool]] = None, hold_s: float = 60.0,
             keep_stack: bool = False, extra_verify: Optional[List[Dict[str, Any]]] = None,
             quiet_children: bool = False,
             pause_before_action: bool = True,
             confirm_steps: Optional[Callable[[cs.TrialSpec, List[Dict[str, Any]]], bool]] = None,
             confirm_pose: Optional[Callable[[cs.TrialSpec], bool]] = None,
             should_continue: Optional[Callable[[], bool]] = None,
             on_result: Optional[Callable[[TrialResult], None]] = None,
             ) -> List[TrialResult]:
    """Run only what the plan says is still needed.

    Stops on a blocked gate by default: if the stack cannot pass pre-flight, the
    next trial will not pass either, and grinding through a whole campaign
    producing nothing is worse than stopping and saying why.

    ``should_continue`` is checked BETWEEN trials, never mid-trial: aborting a
    campaign must not interrupt a trial in progress or leave a bag unfinalized.
    Stopping the robot itself is the e-stop's job, not this one.
    ``on_result`` reports each trial as it finishes, so a caller can show
    progress instead of waiting for the whole batch.

    The ORDER is ``campaign_plan.execution_order``: the planner's own order
    unless the campaign declares ``order`` (randomized complete blocks with a
    recorded seed). ``stop_on_block=None`` (the default) means
    "stop", except for a campaign that names a `gate` factor, where a blocked
    attempt is an expected outcome rather than a broken rig.
    """
    factors = plan.campaign.factors
    results: List[TrialResult] = []
    # The metadata contract, refused before any trial starts. The
    # CLI refuses earlier, in main(); this covers every other caller of
    # run_plan (the web UI), dry runs included, because a dry run of such a
    # campaign shows a plan that merges levels it claims to sweep.
    source = getattr(plan.campaign, "source", None)
    refusal = cs.contract_refusal(plan.campaign,
                                  Path(source).resolve().parents[2] if source else None)
    if refusal:
        raise RunnerError(refusal)
    # Recordings on a disk that is not mounted: the plan in hand
    # reads their cells as missing, and running it would record them again. Raised as
    # trial_index.RecordingsNotMounted, which `trials` prints as an ERROR line.
    ti.require_recordings_mounted(Path(bags_dir).resolve().parents[1], plan.campaign.experiment)
    # Every command of every attempt, rendered before the first one starts: a
    # placeholder typo in a verify step otherwise surfaces after a trial has run and recorded.
    problems = plan_command_problems(plan, config, bags_dir, extra_verify=extra_verify, steps=steps)
    if problems:
        raise RunnerError("a command of the plan cannot be rendered, so no trial runs: "
                          + "; ".join(problems))
    if stop_on_block is None:
        gate_named = any(n in plan.campaign.sweep or n in plan.campaign.fixed
                         for n in cs.gate_factors(factors))
        stop_on_block = not gate_named
        if gate_named:
            print("[runner] the campaign names a gate factor: a blocked attempt is an "
                  "outcome, so the campaign continues past it")
    if not dry_run:
        # A stop noted for an earlier run (remote_exec_utils._STOP_PENDING) must not end the
        # first trial of this one. A dry run leaves it: it never reaches a stage that reads it.
        clear_pending_stop()
    session_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # One shared stack for the whole batch when asked (never in a dry run —
    # there is nothing running to share). The finally below is what guarantees
    # the rig does not stay up after an abort, a block or an exception.
    session: Optional[Dict[str, Any]] = {} if (keep_stack and not dry_run) else None
    # The run marker spans the whole campaign, the gaps between trials included
    # (run_marker.py): an uploader must not start between two flights.
    marker = contextlib.nullcontext() if dry_run else hold_run_marker(
        Path(bags_dir).resolve().parents[1], experiment=plan.campaign.experiment,
        campaign=plan.campaign.name)
    with marker:
        return _run_plan_items(plan, config, bags_dir, factors, results, session, session_id,
                               limit, should_continue, gate, dry_run, hooks, slim, steps, hold_s,
                               extra_verify, quiet_children, pause_before_action, confirm_steps,
                               confirm_pose, on_result, stop_on_block)


def _run_plan_items(plan, config, bags_dir, factors, results, session, session_id, limit,
                    should_continue, gate, dry_run, hooks, slim, steps, hold_s, extra_verify,
                    quiet_children, pause_before_action, confirm_steps, confirm_pose, on_result,
                    stop_on_block):
    """run_plan()'s loop over the attempts, inside the run marker."""
    try:
        for item in cp.execution_order(plan):
            cell, rep = item.cell, item.repetition
            if limit is not None and len(results) >= limit:
                return results
            if should_continue is not None and not should_continue():
                return results
            spec = cs.TrialSpec(plan.campaign.experiment, dict(cell.values),
                                list(cell.non_defaults), repetition=rep,
                                order=item.order,
                                named=sorted(set(plan.campaign.sweep)
                                             | set(plan.campaign.fixed)),
                                factor_check_mode=plan.campaign.factor_checks)
            if item.order:
                pos = item.order
                print(f"[runner] attempt {pos['position']}/{pos['of']}"
                      + (f" (block {pos['block']}, seed {pos['seed']})"
                         if pos.get("block") else f" (seed {pos['seed']})"))
            # A REPEAT trial follows one of this invocation that was not blocked:
            # after a blocked one (a NO-GO, unconfirmed steps) the rig may
            # need the whole procedure again, so it gets the first-trial steps.
            repeat = bool(results) and results[-1].status != "blocked"
            result = run_trial(spec, factors, config, bags_dir,
                               campaign_name=plan.campaign.name, session_id=session_id,
                               gate=gate, dry_run=dry_run, hooks=hooks, slim=slim,
                               steps=steps, hold_s=hold_s, session=session,
                               extra_verify=extra_verify,
                               quiet_children=quiet_children,
                               pause_before_action=pause_before_action,
                               operator_steps=plan.campaign.operator_steps,
                               live_steps=getattr(plan.campaign, "operator_live_steps", None),
                               confirm_steps=confirm_steps,
                               confirm_pose=confirm_pose,
                               voice_cues=getattr(plan.campaign, "voice_cues", None),
                               voice_announce=getattr(plan.campaign, "voice_announce", None),
                               repeat=repeat,
                               campaign_setup_steps=getattr(plan.campaign, "setup_steps", None),
                               robot_reset=getattr(plan.campaign, "robot_reset", True))
            results.append(result)
            if on_result is not None:
                on_result(result)
            if result.status == "blocked" and stop_on_block:
                return results
        return results
    finally:
        close_session(session, hooks)


def close_session(session: Optional[Dict[str, Any]],
                  hooks: Optional[ProcessHooks] = None) -> None:
    """Stop a continuous session's shared stack (aux launches, then the stack).

    Separate and idempotent so a caller that owns a session across several
    run_plan calls can close it explicitly, and so a partially-started session
    still tears down.
    """
    if not session or not session.get("procs"):
        return
    hooks = hooks or ProcessHooks.default()
    target = session.get("target")
    print("[runner] closing continuous session - stopping the shared stack")
    names = [f"aux:{n}" for n in reversed(session.get("aux_names", []))] + ["launch_stack"]
    with interrupts_held("the shared stack stops") as held:
        for name in names:
            proc = session["procs"].get(name)
            if proc is None:
                continue
            try:
                hooks.stop_process(proc, target, name=name, kind="launch")
            except Exception as exc:  # noqa: BLE001 - report, never mask the result
                print(f"[runner] stop {name} failed: {exc}")
        session["procs"] = {}
    if held:
        raise deferred_interrupt(held[0])


def run_scratch(campaign: "cs.Campaign", config: RunnerConfig, bags_dir: Path, *,
                gate=None, dry_run: bool = True, action: str = "",
                label: str = "", hooks: Optional[ProcessHooks] = None,
                slim: bool = False, quiet_children: bool = False,
                pause_before_action: bool = True) -> TrialResult:
    """One ad-hoc diagnostic trial through the campaign's own machinery.

    A diagnostic trial that is not a campaign trial would otherwise run
    through hand-built terminal panes, with real costs: a robot that silently
    never starts (the manual path skips the T-0 gate, whose checks exist for
    exactly such a latch), a recorder pre-typed with an already-existing bag
    name that records the wrong part of the session, and an operator juggling
    five panes mid-trial.

    So a scratch trial is run_trial with the campaign's whole apparatus
    (stack, aux launches, T-0 gate, operator steps, recorder) and three
    deliberate differences:

    * the bag goes to ``<experiment>/bags_scratch/<stamp>_scratch[_<label>]``,
      a directory the coverage index and the campaign expander NEVER read, and
      its metadata carries ``scratch: true`` as a second lock;
    * the verify steps are skipped, because a scratch trial answers the
      operator's ad-hoc question rather than the campaign's contract;
    * no slim copy by default (``slim=True`` to keep one, which lands in
      ``bags_scratch_slim/`` and stays equally invisible to coverage).

    The trial's shape is the campaign's own: factor defaults, its ``fixed``
    block, and the first level of anything swept. Pin another point with
    ``--set``. ``action`` replaces runner.yaml's action command verbatim
    (``{factor}`` placeholders still fill from the trial's values).
    """
    spec = next(campaign.combinations())
    if action:
        config.action = action.strip()
    safe_label = _re.sub(r"[^A-Za-z0-9_-]+", "-", (label or "").strip()).strip("-")
    print(_c("36;1", f"[runner] SCRATCH FLIGHT of {campaign.name}"
                     + (f" [{safe_label}]" if safe_label else "")))
    print(f"[runner]   shape: {spec.describe()}")
    print("[runner]   recorded for the operator's own question. It can never "
          "count as coverage.")
    if not dry_run:
        clear_pending_stop()   # a stop of an earlier run never ends this one (see run_plan)
    result = run_trial(spec, campaign.factors, config, bags_dir, gate=gate,
                       dry_run=dry_run, hooks=hooks, slim=slim,
                       quiet_children=quiet_children,
                       pause_before_action=pause_before_action,
                       operator_steps=campaign.operator_steps,
                       live_steps=getattr(campaign, "operator_live_steps", None),
                       campaign_setup_steps=campaign.setup_steps,
                       robot_reset=getattr(campaign, "robot_reset", True),
                       scratch_label=safe_label,
                       voice_cues=getattr(campaign, "voice_cues", None),
                       voice_announce=getattr(campaign, "voice_announce", None))

    colour = {"blocked": "31;1", "failed": "31", "dry-run": "33"}.get(result.status, "32")
    print(f"\n[{_c(colour, result.status)}] scratch recording  {result.trial.describe()}")
    if result.detail:
        print(f"    {result.detail}")
    for cmd in result.commands:
        print(f"    $ {shlex.join(cmd)}")

    # The closing tally says SCRATCH in as many words: a session mixing real
    # trials and scratch flights must never let one read as the other.
    if result.status == "dry-run":
        tally = "SCRATCH dry run - nothing was launched, nothing recorded"
    elif result.status == "blocked":
        tally = "1 scratch recording BLOCKED by the T-0 gate - nothing recorded, the action did not run"
    elif result.bag_dir is not None:
        where = f"{config.experiment}/{bags_dir.name}/{result.bag_dir.name}"
        verb = "saved to" if result.status == "ran" else "FAILED - bag at"
        tally = f"1 scratch recording {verb} {where} - counts for nothing (never coverage)"
    else:
        tally = f"1 scratch recording {result.status} - nothing recorded"
    print("\n" + _c("31;1" if result.status in ("blocked", "failed") else "32;1", tally))
    return result


def build_gate(campaign: "cs.Campaign", experiments_root: Path, *,
               execute: bool, override_reason: str = "") -> Optional[PreflightGate]:
    """The T-0 gate for a CLI run, from the campaign's own checklist.

    Without it, run_plan is called with gate=None, and `--execute` launches,
    records and "verifies" trials with the checklist never run: a trial can
    record against a robot whose proxy is unreachable the whole time, which
    the checklist's HARD host_reachable and topic_rate probes would refuse
    before the recorder starts.

    Dry runs stay ungated (nothing is launched, so there is nothing to probe).
    A missing checklist file disables the gate LOUDLY rather than silently.
    Lint L8 keeps campaign-declared checklists existing, but an experiment with
    no default checklist at all (the demos) still runs in simulation, and says
    so. A hardware trial without a gate is refused (hardware_trial_problems).
    """
    if not execute:
        return None
    rel, checklist = gate_checklist(campaign, experiments_root)
    if not checklist.is_file():
        print(f"[runner] ⚠ UNGATED: no gate checklist at "
              f"{campaign.experiment}/{rel} — every trial will run without a T-0 gate")
        return None
    gate = PreflightGate(checklist=checklist,
                         override=bool(override_reason),
                         override_reason=override_reason,
                         log_path=experiments_root / campaign.experiment / "runs"
                         / "preflight_gate.jsonl",
                         experiment=str(campaign.experiment),
                         campaign=getattr(campaign, "name", None),
                         experiments_root=Path(experiments_root))
    print(f"[runner] T-0 gate armed: {campaign.experiment}/{rel}"
          + (" (OVERRIDE SET: a failed soft item will not block, a failed [HARD] item or factor"
             " check still blocks)" if override_reason else ""))
    return gate


def _voice_preflight(campaign: "cs.Campaign", config: RunnerConfig, *, execute: bool) -> None:
    """Say where the cues go, and warn once when nobody is listening.

    A silent ping (nothing is spoken), at most 1 s, only for an executed run
    that has something to say. Never blocks the run and never touches the T-0
    gate: a missing voice is an inconvenience, not a reason to refuse a trial.
    """
    plan = voice_plan(getattr(campaign, "voice_cues", None),
                      getattr(campaign, "voice_announce", None),
                      simulation=config.simulation)
    if not voice_plan_lines(plan):
        return
    print(f"[runner] {voice_target_line()}")
    if execute and voice.enabled() and not voice.check(timeout_s=1.0):
        host, port = voice.target()
        print(_c("33;1", f"[runner] voice: no daemon answered at {host}:{port}. The cues are "
                         f"printed only. Start a voice daemon on the computer with the speaker "
                         f"(https://lorite.github.io/robofacts/guides/spoken-cues/), or set "
                         f"{voice.ENV_HOST}"))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    """The arguments of ``trials run``."""
    ap = argparse.ArgumentParser(prog="trials run", description=__doc__.splitlines()[0])
    ap.add_argument("campaign", type=Path)
    roots.add_root_arguments(ap)
    ap.add_argument("--set", action="append", default=[], metavar="name=a[,b]")
    ap.add_argument("--include-unverified", action="store_true")
    ap.add_argument("--limit", type=int, help="run at most N trials")
    ap.add_argument("--bags-root", "--recordings-root", dest="bags_root", metavar="repo|external|PATH",
                    help="where to WRITE the heavy recordings: 'repo' (default, "
                         "the experiment's recordings folder), 'external' (storage.yaml's "
                         "external_dest for the recording host), or a path. "
                         "Overrides runner.yaml. A symlink is left in the repo, so "
                         "coverage, slimming and analyses read the recording there while "
                         "its disk is mounted. With the disk unmounted, `trials plan` and "
                         "`trials run` stop with an error instead of planning without it.")
    ap.add_argument("--execute", action="store_true",
                    help="actually run. Without this the runner only prints commands.")
    ap.add_argument("--scratch", action="store_true",
                    help="run ONE ad-hoc diagnostic trial (a scratch recording) through the campaign's "
                         "stack, T-0 gate and operator steps. Records to the "
                         "experiment's scratch folder (bags_scratch/ or "
                         "recordings_scratch/, as the backend names it, never counted as "
                         "coverage), skips the verify steps, and takes the "
                         "campaign's own defaults for its shape (--set still pins "
                         "factors, --action overrides the command).")
    ap.add_argument("--action", metavar="CMD",
                    help="(--scratch only) run this command instead of runner.yaml's "
                         "action. {factor} placeholders are filled as usual.")
    ap.add_argument("--label", metavar="WORD", default="",
                    help="(--scratch only) a word for the recording's name, "
                         "<stamp>_scratch_<label>. The stamp and de-collision are "
                         "the runner's own, generated at run time - never pre-type "
                         "a bag name.")
    ap.add_argument("--slim", action="store_true",
                    help="(--scratch only) also leave a slim copy, in the scratch "
                         "slim folder (bags_scratch_slim/ or recordings_scratch_slim/). "
                         "Campaign trials always slim. Scratch recordings do not, "
                         "unless asked.")
    ap.add_argument("--no-pause", action="store_true",
                    help="do not wait for Enter between the T-0 gate and the "
                         "recorder (the pause exists so the operator can pose "
                         "the rig (stand the robot up, set its tools) without "
                         "racing the dwell). A hardware run whose stdin is not a "
                         "terminal is refused without it, because nobody could type "
                         "go. Without a terminal, the operator steps are printed but "
                         "not waited on.")
    # Quiet is the default: the stack's output in the runner's terminal hides the campaign
    # narrative. --quiet-stack stays accepted, so older command lines keep working.
    ap.add_argument("--quiet-stack", dest="quiet_stack", action="store_true", default=True,
                    help="the default: child process output (stack, aux, recorder) goes "
                         "only to the run log, and the terminal keeps the campaign "
                         "narrative (gate verdicts, trial status, dwell countdown, verify "
                         "results). The run log keeps everything.")
    ap.add_argument("--verbose-stack", dest="quiet_stack", action="store_false",
                    help="also print the child process output (stack, aux, recorder) in "
                         "the terminal.")
    ap.add_argument("--gate-override", metavar="REASON",
                    help="proceed past a FAILED T-0 gate. The reason and the "
                         "failed checks are stamped into trial_metadata.json forever "
                         "(an escape hatch that is visible, never silent). It never "
                         "passes a failed [HARD] item or a factor check that did not pass.")
    ap.add_argument("--no-voice", action="store_true",
                    help="print the spoken cues but send none (sets TRIALS_VOICE=off for "
                         "this run and its child processes). Cues go to the operator's voice "
                         "daemon at TRIALS_VOICE_HOST:TRIALS_VOICE_PORT, default "
                         "127.0.0.1:47900. See "
                         "https://lorite.github.io/robofacts/guides/spoken-cues/.")
    ap.add_argument("--keep-going", action="store_true",
                    help="continue the campaign after a blocked trial (the default stops, "
                         "because a stack that fails the gate usually fails it again). "
                         "Automatic for a campaign that names a `gate` factor.")
    return ap


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    roots.resolve_root_arguments(args)
    # Every setting the run reads (the backend, the adapters, the record profiles, the stop
    # patterns) and every process it starts (the gate) belongs to the project of this
    # experiments root, also when the working directory lies in another project.
    with roots.exported_experiments_root(args.experiments_root), stop_signals_interrupt(), \
            output_survives_hangup():
        try:
            return _main(ap, args)
        except KeyboardInterrupt as exc:
            # The trial that ran is already written as aborted (run_trial). A traceback here
            # tells the operator nothing, so the run ends with what happened.
            name = interrupt_signal_name(exc)
            print(f"\n[runner] INTERRUPTED ({name}): the campaign stopped. A trial that was "
                  f"running is written as aborted and never counts; `trials plan` shows what "
                  f"is still missing.", flush=True)
            import signal as _signal
            return 128 + int(_signal.Signals[name])
        except RunnerError as exc:
            # A refusal (another run holds the project, a killed run's processes still run)
            # ends the command with its message, not with a traceback.
            if not getattr(exc, "printed", False):
                print(_c("31;1", f"[runner] ERROR - {exc}"), flush=True)
            return 1


def _main(ap: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if not args.scratch and (args.action or args.label or args.slim):
        ap.error("--action, --label and --slim are --scratch options")

    try:
        campaign = cs.load_campaign(args.campaign, args.experiments_root, args.set)
        config = RunnerConfig.load(campaign.experiment, args.experiments_root)
    except (cs.SpecError, RunnerError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    contract = cs.contract_refusal(campaign, args.experiments_root)
    if contract:
        print(f"ERROR: {contract}", file=sys.stderr)
        return 2
    refused = gate_factor_problems(campaign, config, args.gate_override or "")
    if refused:
        for problem in refused:
            print(f"ERROR: {problem}", file=sys.stderr)
        return 2
    config.bags_root_override = args.bags_root
    if args.no_voice:
        import os
        os.environ[voice.ENV_SWITCH] = "off"
    _voice_preflight(campaign, config, execute=args.execute)

    if args.scratch:
        # No plan, no coverage arithmetic: a scratch flight neither needs a cell
        # nor fills one. The gate is the same T-0 gate a real trial gets.
        if not args.execute:
            print("=== DRY RUN — nothing will be launched or recorded ===")
        else:
            # The same refusal as a campaign's, for the scratch trial's shape.
            domain, _basis = cs.trial_domain(next(campaign.combinations()).values,
                                             campaign.factors, config.simulation)
            refused = hardware_trial_problems(
                domain, gated=gate_checklist(campaign, args.experiments_root)[1].is_file(),
                pause_before_action=not args.no_pause, has_pose_surface=False)
            if refused:
                for problem in refused:
                    print(f"ERROR: {problem}", file=sys.stderr)
                return 2
        gate = build_gate(campaign, args.experiments_root, execute=args.execute,
                          override_reason=args.gate_override or "")
        if gate is not None:
            gate.campaign = "scratch"
        result = run_scratch(
            campaign, config,
            args.experiments_root / campaign.experiment / backends.record_dirs(args.experiments_root)["scratch"],
            gate=gate, dry_run=not args.execute,
            action=args.action or "", label=args.label, slim=args.slim,
            quiet_children=args.quiet_stack,
            pause_before_action=not args.no_pause)
        return 1 if result.status in ("blocked", "failed") else 0

    # Refused before the plan is printed: run_plan refuses it too, but only after the plan
    # has shown the unmounted disk's cells as STILL MISSING.
    ti.require_recordings_mounted(args.experiments_root, campaign.experiment)
    trials = ti.load_trials(args.experiments_root, campaign.experiment)
    plan = cp.build_plan(campaign, trials, args.include_unverified)
    bags_dir = args.experiments_root / campaign.experiment / backends.record_dirs(args.experiments_root)["recordings"]
    if args.execute:
        # Before the plan is printed, like the disk check above: a hardware trial
        # needs a gate (build_gate builds one exactly when the checklist exists) and a
        # terminal for its pose pause. run_plan refuses the same for every other caller.
        refused = hardware_plan_problems(
            plan, config, gated=gate_checklist(campaign, args.experiments_root)[1].is_file(),
            pause_before_action=not args.no_pause, has_pose_surface=False)
        if refused:
            for problem in refused:
                print(f"ERROR: {problem}", file=sys.stderr)
            return 2

    print(cp.render(plan))
    print("")
    if not args.execute:
        print("=== DRY RUN — nothing will be launched or recorded ===")

    gate = build_gate(campaign, args.experiments_root, execute=args.execute,
                      override_reason=args.gate_override or "")
    if not args.execute:
        # Dry runs are ungated, so the per-trial line cannot name the pre-launch checks: say
        # once what every executed trial will run before its stack.
        rel, checklist = gate_checklist(campaign, args.experiments_root)
        if checklist.is_file():
            names = PreflightGate(checklist=checklist).stage_checks("pre_launch")
            if names:
                print("[dry-run] pre-launch checks of every executed trial (from "
                      f"{campaign.experiment}/{rel}, after runner.yaml's setup steps, before the "
                      f"robot resets and the stack): {', '.join(names)}")
    if campaign.order:
        print(cp.render_schedule(plan, limit=args.limit or 200))
        print("")
    results = run_plan(plan, config, bags_dir, gate=gate,
                       dry_run=not args.execute, limit=args.limit,
                       stop_on_block=(False if args.keep_going else None),
                       extra_verify=campaign.verify_steps,
                       quiet_children=args.quiet_stack,
                       pause_before_action=not args.no_pause)
    if not results:
        print("Nothing to run — the campaign is already covered.")
        return 0

    unverified = 0
    for result in results:
        colour = {"blocked": "31;1", "failed": "31"}.get(result.status, "32")
        label = _c(colour, result.status)
        # A trial with contract problems ran and is recorded, but it never counts and the
        # next run records it again, so the line does not call it "OK".
        problems = contract_problems(result)
        if problems:
            unverified += 1
            label = _c("33;1", "ran, unverified")
        print(f"\n[{label}] {result.trial.describe()}")
        if result.detail:
            print(f"    {result.detail}")
        if problems:
            print(f"    recorded but unverified: {len(problems)} contract problem(s) in "
                  f"trial_metadata.json, the first: {problems[0]}. It does not count as "
                  f"coverage, and the next run records the trial again.")
        for cmd in result.commands:
            print(f"    $ {shlex.join(cmd)}")

    # The shared closing count (tally() above) — the web UI shows the same line.
    counts = tally((r.status for r in results), unverified=unverified)
    colour = "31;1" if counts["bad"] else ("33;1" if counts["unverified"] else "32;1")
    print("\n" + _c(colour, counts["line"]))
    return 1 if counts["bad"] else 0


if __name__ == "__main__":
    sys.exit(main())
