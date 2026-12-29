"""Shared base for automations built like ~/.auto-plan.

They all follow one layout inside their home directory:

    run.sh            entry point (launchd runs it on a schedule)
    config.toml       settings (only whitelisted keys are ever shown)
    state.json        what the automation remembers between runs
    PAUSE             present = paused; checked when a run starts
    logs/<date>.log   one file per local day, written by the automation
    logs/launchd.log  console output of scheduled runs
    env               secrets; never read by the dashboard

``ScriptAdapter`` implements everything that follows from that layout: run
state, launchd status, log reading, today's Claude spend, and the ``pause``,
``resume`` and ``run`` actions. Subclasses add their own items (summary,
overview, details) and any extra actions.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import threading
import tomllib
from collections import deque
from pathlib import Path
from typing import Any

from dashboard.adapters.base import (
    DEFAULT_LOG_LINES,
    JSON,
    AdapterError,
    AutomationAdapter,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    RunState,
    clamp_lines,
    resolve_within,
)
from dashboard.config import AutomationConfig
from dashboard.launchd import get_launchd_status

# Written by the automations' claude.py: "claude attempt 1: success cost=$0.79 turns=20"
_COST_LINE = re.compile(r" claude attempt \d+: \S+ cost=\$(?P<cost>\d+(?:\.\d+)?)")
_CYCLE_LINE = re.compile(r" cycle done: ")


class ScriptAdapter(AutomationAdapter):
    # config.toml keys that are safe to show; anything else is never returned.
    CONFIG_WHITELIST: tuple[str, ...] = ()
    # Actions every script automation supports; subclasses append their own.
    ACTIONS: tuple[str, ...] = ("pause", "resume", "run")

    def __init__(self, config: AutomationConfig) -> None:
        super().__init__(config)
        # The server handles requests on several threads; this lock makes
        # "check nothing is running, then start" a single step.
        self._spawn_lock = threading.Lock()
        self._process: subprocess.Popen | None = None

    @property
    def state_file(self) -> Path:
        return self.home / "state.json"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    @property
    def pause_file(self) -> Path:
        return self.home / "PAUSE"

    @property
    def lock_dir(self) -> Path:
        return self.home / "lock"

    # ----- AutomationAdapter contract -------------------------------------

    def list_logs(self) -> list[str]:
        if not self.logs_dir.is_dir():
            return []
        daily = sorted(
            (p.name for p in self.logs_dir.glob("*.log") if p.name != "launchd.log"),
            reverse=True,
        )
        launchd_log = ["launchd.log"] if (self.logs_dir / "launchd.log").is_file() else []
        return daily + launchd_log

    def read_log(self, filename: str, lines: int = DEFAULT_LOG_LINES) -> JSON:
        if filename not in self.list_logs():
            raise NotFoundError(f"Unknown log file: {filename!r}")
        path = resolve_within(self.logs_dir, filename)
        with path.open(encoding="utf-8", errors="replace") as fh:
            tail = deque(fh, maxlen=clamp_lines(lines))
        return {"file": filename, "lines": [line.rstrip("\n") for line in tail]}

    def run_action(self, action: str, payload: JSON | None = None) -> JSON:
        if action == "pause":
            return self._pause()
        if action == "resume":
            return self._resume()
        if action == "run":
            return self._run_cycle()
        return self._extra_action(action, payload or {})

    def _extra_action(self, action: str, payload: JSON) -> JSON:
        """Subclasses handle their own actions here."""
        raise InvalidRequestError(
            f"Unknown action {action!r}. Available: {', '.join(self.ACTIONS)}."
        )

    # ----- Shared actions -------------------------------------------------

    def _pause(self) -> JSON:
        """Create PAUSE, like ``touch <home>/PAUSE``.

        The automations check PAUSE only when a run starts, so a run that is
        already going finishes normally.
        """
        self.pause_file.touch(exist_ok=True)
        message = "Paused. No new cycles will start until resumed."
        if self._is_running():
            message += " The cycle that is running now will finish first."
        return self._action_result("pause", message)

    def _resume(self) -> JSON:
        """Remove PAUSE so the next scheduled cycle runs."""
        self.pause_file.unlink(missing_ok=True)
        return self._action_result("resume", "Resumed. The next scheduled cycle will run.")

    def _run_cycle(self) -> JSON:
        """Start one cycle now by running the automation's own entry point.

        It runs in the background with the automation's own lock, env and
        state handling; this never waits for it to finish.
        """
        self._check_can_run_cycle()
        process = self._start_exclusive([str(self.config.entrypoint)])
        return self._action_result(
            "run",
            f"Cycle started (pid {process.pid}). It shows as running once it takes the lock; "
            "output goes to the daily log.",
        )

    def _check_can_run_cycle(self) -> None:
        """Hook: raise ConflictError if a scheduled-style cycle would be skipped."""

    def _start_exclusive(self, args: list[str]) -> subprocess.Popen:
        """Start a run unless the automation is paused or a run is going.

        The automation exits at once in both cases, so refusing with 409 here
        keeps buttons from silently doing nothing.
        """
        if self.pause_file.exists():
            raise ConflictError(f"{self.config.name} is paused. Resume it before starting a run.")
        with self._spawn_lock:
            self._ensure_idle()
            self._process = self._spawn(args)
            return self._process

    def _ensure_idle(self) -> None:
        """Raise 409 if a run is going. Call with ``_spawn_lock`` held.

        The automation's own lock only appears once a run has started up, so
        also check the process this dashboard started; that covers double
        clicks.
        """
        started_here = self._process is not None and self._process.poll() is None
        if started_here or self._is_running():
            raise ConflictError("A cycle is already running.")

    def _spawn(self, args: list[str]) -> subprocess.Popen:
        """Start ``args`` in the background, detached from the dashboard.

        - ``start_new_session`` keeps Ctrl+C on the dashboard from killing it.
        - stdout/stderr are appended to logs/launchd.log, where launchd sends
          the same output, so crashes are visible in the Logs tab.
        - A daemon thread waits for the process so it doesn't linger as a zombie.
        """
        self.logs_dir.mkdir(exist_ok=True)
        with (self.logs_dir / "launchd.log").open("ab") as output:
            process = self._popen(args, stdout=output, stderr=subprocess.STDOUT)
        threading.Thread(target=process.wait, daemon=True).start()
        return process

    def _popen(self, args: list[str], **kwargs: Any) -> subprocess.Popen:
        """Start ``args`` in the automation's home in its own session."""
        try:
            return subprocess.Popen(
                args, cwd=self.home, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs
            )
        except OSError as exc:  # missing or non-executable entrypoint
            raise AdapterError(f"Could not start {args[0]}: {exc.strerror}") from exc

    def _append_output(self, title: str, output: str) -> None:
        """Keep a record of a command's output in logs/launchd.log."""
        self.logs_dir.mkdir(exist_ok=True)
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        with (self.logs_dir / "launchd.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} dashboard: {title}\n{output.rstrip()}\n")

    def _action_result(self, action: str, message: str, ok: bool = True, **extra: Any) -> JSON:
        return {
            "action": action,
            "ok": ok,
            "message": message,
            "run_state": self._run_state(self._launchd()),
            **extra,
        }

    # ----- Reading the automation's files ---------------------------------

    def _load_config(self) -> dict[str, Any]:
        path = self.home / "config.toml"
        try:
            with path.open("rb") as fh:
                return tomllib.load(fh)
        except FileNotFoundError:
            return {}
        except tomllib.TOMLDecodeError as exc:
            raise AdapterError(f"Invalid {path}: {exc}") from exc

    def _whitelisted_config(self, config: dict[str, Any]) -> dict[str, Any]:
        return {key: config[key] for key in self.CONFIG_WHITELIST if key in config}

    def _launchd(self) -> JSON | None:
        label = self.config.launchd_label
        return get_launchd_status(label).to_dict() if label else None

    def _is_running(self) -> bool:
        """Whether a run holds the automation's lock. Override if it locks differently."""
        return self.lock_dir.exists()

    def _run_state(self, launchd: JSON | None) -> RunState:
        # PAUSE wins over a held lock, as in the automations' own status reports.
        if self.pause_file.exists():
            return RunState.PAUSED
        if self._is_running():
            return RunState.RUNNING
        if launchd and launchd["last_exit_code"] not in (None, 0):
            return RunState.ERROR
        return RunState.IDLE

    def _today_stats(self) -> JSON:
        """Claude spend, Claude runs and cycles from today's log.

        The automations name their daily log by the local date, so use local time.
        """
        path = self.logs_dir / f"{dt.date.today().isoformat()}.log"
        cost = 0.0
        claude_runs = 0
        cycles = 0
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if match := _COST_LINE.search(line):
                        cost += float(match["cost"])
                        claude_runs += 1
                    elif _CYCLE_LINE.search(line):
                        cycles += 1
        return {"cost_usd": round(cost, 2), "claude_runs": claude_runs, "cycles": cycles}


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object, turning bad JSON into an AdapterError."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AdapterError(f"Invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise AdapterError(f"Expected a JSON object in {path.name}.")
    return data
