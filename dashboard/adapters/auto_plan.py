"""Adapter for ~/.auto-plan, the Jira ticket-planning automation.

Reads ``config.toml``, ``state.json``, ``drafts/``, ``logs/``, ``PAUSE`` and
``lock/`` from the automation's home without calling Jira or Claude. It never
reads ``env`` (which holds secrets).

Actions: ``pause`` / ``resume`` create or remove the ``PAUSE`` file, the same
switch auto-plan's README documents. ``run`` starts one cycle and ``plan``
re-plans one ticket (``--ticket KEY --force``), both by running auto-plan's own
``run.sh`` in the background. ``push`` runs ``run.sh push KEY`` and waits for
the per-section results. ``refresh-jira`` runs the read-only ``run.sh list`` to
show which tickets match the JQL right now. Jira and Claude are only ever called by auto-plan
itself, with its own lock and secrets.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import signal
import subprocess
import threading
import tomllib
from collections import deque
from collections.abc import Iterable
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

TICKET_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")

# Same order as GROUPS in ~/.auto-plan/autoplan/report.py, plus "queued".
STATUSES = ("error", "unclear", "drafted", "pushed", "filled", "queued")
ATTENTION_STATUSES = frozenset({"error", "unclear", "drafted"})

# config.toml keys that are safe to show. Anything else is never returned.
CONFIG_WHITELIST = (
    "mode",
    "jql",
    "jira_server",
    "github_account",
    "github_org",
    "branch",
    "model",
    "max_budget_usd",
    "claude_timeout_s",
    "max_tickets_per_run",
    "max_attempts",
    "weekdays_only",
    "retention_days",
)

NOTE_LENGTH = 160

ACTIONS = ("pause", "resume", "run", "plan", "push", "refresh-jira")

# A push makes a few Jira calls; past this the dashboard stops waiting but
# lets it finish, because killing it would leave auto-plan's lock/ behind.
PUSH_TIMEOUT_SECONDS = 120

# `run.sh list` is read-only and takes no lock, so it is safe to stop at this limit.
LIST_TIMEOUT_SECONDS = 120

# One ticket in `auto-plan.py list` output, followed by an indented summary line:
#   GEEK-123  [new]  to plan: Acceptance Criteria, Risk Assessment
#       [VCP-1] Summary text
_LIST_LINE = re.compile(r"^(?P<key>[A-Z][A-Z0-9]+-\d+)  \[(?P<status>[^\]]+)\]  (?P<what>.*)$")

# Written by autoplan/claude.py: "claude attempt 1: success cost=$0.79 turns=20"
_COST_LINE = re.compile(r" claude attempt \d+: \S+ cost=\$(?P<cost>\d+(?:\.\d+)?)")
_CYCLE_LINE = re.compile(r" cycle done: ")


class AutoPlanAdapter(AutomationAdapter):
    def __init__(self, config: AutomationConfig) -> None:
        super().__init__(config)
        # The server handles requests on several threads; this lock makes
        # "check nothing is running, then start" a single step.
        self._spawn_lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None

    @property
    def state_file(self) -> Path:
        return self.home / "state.json"

    @property
    def drafts_dir(self) -> Path:
        return self.home / "drafts"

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

    def summary(self) -> JSON:
        config = self._load_config()
        state = self._load_state()
        launchd = self._launchd()
        items = self._items(state, config)
        current = [item for item in items if item["current"]]
        today = self._today_stats()
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": config.get("mode"),
            "launchd": launchd,
            "last_run": state.get("last_cycle"),
            "counts": _count_by_status(current),
            "attention_needed": sum(1 for i in current if i["status"] in ATTENTION_STATUSES),
            "today_cost_usd": today["cost_usd"],
        }

    def overview(self) -> JSON:
        config = self._load_config()
        state = self._load_state()
        launchd = self._launchd()
        items = self._items(state, config)
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": config.get("mode"),
            "launchd": launchd,
            "last_run": state.get("last_cycle"),
            "config": {key: config[key] for key in CONFIG_WHITELIST if key in config},
            "counts": _count_by_status([i for i in items if i["current"]]),
            "today": self._today_stats(),
            "items": items,
            "actions": list(ACTIONS),
        }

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

    def get_item(self, item_id: str, revision: str | None = None) -> JSON:
        key = _validate_key(item_id)
        state = self._load_state()
        entry = state["tickets"].get(key)
        revisions = self._draft_revisions(key)
        if entry is None and not revisions:
            raise NotFoundError(f"No state or drafts for {key}.")

        detail: JSON = {
            "key": key,
            "entry": entry or {},
            "jira_url": self._jira_url(self._load_config(), key),
            "revisions": revisions,
            "draft": None,
            "markdown": None,
            "revision": None,
        }
        if not revisions:
            return detail

        selected = revision or revisions[0]
        if selected not in revisions:
            raise NotFoundError(f"Unknown draft revision for {key}: {selected!r}")
        draft_path = resolve_within(self.drafts_dir, selected)
        detail["revision"] = selected
        detail["draft"] = _read_json(draft_path)
        md_path = draft_path.with_suffix(".md")
        if md_path.is_file():
            detail["markdown"] = md_path.read_text(encoding="utf-8", errors="replace")
        return detail

    def run_action(self, action: str, payload: JSON | None = None) -> JSON:
        if action == "pause":
            return self._pause()
        if action == "resume":
            return self._resume()
        if action == "run":
            return self._run_cycle()
        if action == "plan":
            return self._replan(payload or {})
        if action == "push":
            return self._push(payload or {})
        if action == "refresh-jira":
            return self._refresh_jira()
        raise InvalidRequestError(
            f"Unknown action {action!r}. Available: {', '.join(ACTIONS)}."
        )

    # ----- Actions ---------------------------------------------------------

    def _pause(self) -> JSON:
        """Create PAUSE, exactly like ``touch ~/.auto-plan/PAUSE``.

        auto-plan checks PAUSE only when a cycle starts, so a cycle that is
        already running finishes normally.
        """
        self.pause_file.touch(exist_ok=True)
        message = "Paused. No new cycles will start until resumed."
        if self.lock_dir.exists():
            message += " The cycle that is running now will finish first."
        return self._action_result("pause", message)

    def _resume(self) -> JSON:
        """Remove PAUSE so the next scheduled cycle runs."""
        self.pause_file.unlink(missing_ok=True)
        return self._action_result("resume", "Resumed. The next scheduled cycle will run.")

    def _run_cycle(self) -> JSON:
        """Start one cycle now by running auto-plan's own entry point.

        The cycle runs in the background with auto-plan's own lock, env and
        state handling; this never waits for it to finish. Requests that
        auto-plan would ignore (paused, weekend with weekdays_only, a cycle
        already running) are refused with 409 so the button never silently
        does nothing.
        """
        if self._load_config().get("weekdays_only") and dt.date.today().weekday() >= 5:
            raise ConflictError(
                "weekdays_only is set in config.toml, so cycles don't run on weekends."
            )
        process = self._start_exclusive([str(self.config.entrypoint)])
        return self._action_result(
            "run",
            f"Cycle started (pid {process.pid}). It shows as running once it takes the lock; "
            "output goes to the daily log.",
        )

    def _replan(self, payload: JSON) -> JSON:
        """Re-plan one ticket: ``run.sh --ticket KEY --force``.

        auto-plan plans that ticket even if it is unchanged or no longer in
        the JQL, and ignores weekdays_only for single-ticket runs.
        """
        key = _validate_key(str(payload.get("key", "")))
        process = self._start_exclusive([str(self.config.entrypoint), "--ticket", key, "--force"])
        return self._action_result(
            "plan",
            f"Re-planning {key} (pid {process.pid}). Its status updates when the run finishes; "
            "output goes to the daily log.",
        )

    def _start_exclusive(self, args: list[str]) -> subprocess.Popen[bytes]:
        """Start a run unless auto-plan is paused or a run is already going.

        auto-plan exits at once in both cases, so refusing with 409 here keeps
        buttons from silently doing nothing.
        """
        if self.pause_file.exists():
            raise ConflictError("auto-plan is paused. Resume it before starting a run.")
        with self._spawn_lock:
            self._ensure_idle()
            self._process = self._spawn(args)
            return self._process

    def _push(self, payload: JSON) -> JSON:
        """Push the latest draft to Jira: ``run.sh push KEY``.

        auto-plan only fills sections that are still empty, so nothing is
        overwritten. It takes auto-plan's lock but ignores PAUSE (pausing
        only stops scheduled cycles), so a push is allowed while paused.
        Unlike run/plan this waits for the result, to report each section.
        """
        key = _validate_key(str(payload.get("key", "")))
        revisions = self._draft_revisions(key)
        sections = _read_json(self.drafts_dir / revisions[0]).get("sections") if revisions else None
        if not sections:
            raise ConflictError(f"{key} has no draft with sections to push.")

        with self._spawn_lock:
            self._ensure_idle()
            process = self._popen(
                [str(self.config.entrypoint), "push", key],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self._process = process

        try:
            output, _ = process.communicate(timeout=PUSH_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            threading.Thread(target=self._finish_in_background, args=(process, key), daemon=True).start()
            return self._action_result(
                "push",
                f"The push of {key} is taking longer than {PUSH_TIMEOUT_SECONDS} s. It continues "
                "in the background; its output will be in launchd.log.",
                ok=False,
            )

        self._append_output(f"push {key}", output)
        results = _parse_push_results(output, sections.keys())
        if not results:
            # No per-section lines: auto-plan refused or crashed before pushing.
            last_line = output.strip().splitlines()[-1] if output.strip() else "no output"
            raise AdapterError(f"Push of {key} failed: {last_line}")
        ok = process.returncode == 0
        return self._action_result(
            "push",
            f"Pushed {key} to Jira." if ok else f"Push of {key} finished with failures.",
            ok=ok,
            results=results,
            jira_url=self._jira_url(self._load_config(), key),
        )

    def _refresh_jira(self) -> JSON:
        """Preview what the next cycle would see: ``run.sh list``.

        Read-only: it searches Jira with the JQL and checks which sections are
        empty, without calling Claude or changing Jira or state.json. It takes
        no lock, so it is allowed while paused or while a cycle runs.
        """
        process = self._popen(
            [str(self.config.entrypoint), "list"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            output, _ = process.communicate(timeout=LIST_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            # Kill the whole session (run.sh and anything it started): a child
            # left alive would hold the output pipe open and keep us waiting.
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise AdapterError(
                f"Jira didn't answer within {LIST_TIMEOUT_SECONDS} s. Try again later."
            ) from None

        if process.returncode != 0:
            last_line = output.strip().splitlines()[-1] if output.strip() else "no output"
            raise AdapterError(f"Refresh from Jira failed: {last_line}")
        tickets = _parse_list_output(output)
        return self._action_result(
            "refresh-jira",
            f"{len(tickets)} ticket(s) match the JQL in Jira right now.",
            tickets=tickets,
            checked_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        )

    def _finish_in_background(self, process: subprocess.Popen[str], key: str) -> None:
        output, _ = process.communicate()
        self._append_output(f"push {key} (finished after the dashboard stopped waiting)", output)

    def _append_output(self, title: str, output: str) -> None:
        """Keep a record of a command's output in logs/launchd.log."""
        self.logs_dir.mkdir(exist_ok=True)
        stamp = dt.datetime.now().isoformat(timespec="seconds")
        with (self.logs_dir / "launchd.log").open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} dashboard: {title}\n{output.rstrip()}\n")

    def _ensure_idle(self) -> None:
        """Raise 409 if a run is going. Call with ``_spawn_lock`` held.

        lock/ only appears once a run has started up, so also check the
        process this dashboard started; that covers double clicks.
        """
        started_here = self._process is not None and self._process.poll() is None
        if started_here or self.lock_dir.exists():
            raise ConflictError("A cycle is already running.")

    def _spawn(self, args: list[str]) -> subprocess.Popen[bytes]:
        """Start ``args`` in auto-plan's home, detached from the dashboard.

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
        """Start ``args`` in auto-plan's home in its own session."""
        try:
            return subprocess.Popen(
                args, cwd=self.home, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs
            )
        except OSError as exc:  # missing or non-executable entrypoint
            raise AdapterError(f"Could not start {args[0]}: {exc.strerror}") from exc

    def _action_result(self, action: str, message: str, ok: bool = True, **extra: Any) -> JSON:
        return {
            "action": action,
            "ok": ok,
            "message": message,
            "run_state": self._run_state(self._launchd()),
            **extra,
        }

    # ----- Reading auto-plan's files --------------------------------------

    def _load_config(self) -> dict[str, Any]:
        path = self.home / "config.toml"
        try:
            with path.open("rb") as fh:
                return tomllib.load(fh)
        except FileNotFoundError:
            return {}
        except tomllib.TOMLDecodeError as exc:
            raise AdapterError(f"Invalid {path}: {exc}") from exc

    def _load_state(self) -> dict[str, Any]:
        state = _read_json(self.state_file) if self.state_file.is_file() else {}
        state.setdefault("tickets", {})
        state.setdefault("candidates", [])
        return state

    def _launchd(self) -> JSON | None:
        label = self.config.launchd_label
        return get_launchd_status(label).to_dict() if label else None

    def _run_state(self, launchd: JSON | None) -> RunState:
        # Same precedence as autoplan/report.py: PAUSE wins over a held lock.
        if self.pause_file.exists():
            return RunState.PAUSED
        if self.lock_dir.exists():
            return RunState.RUNNING
        if launchd and launchd["last_exit_code"] not in (None, 0):
            return RunState.ERROR
        return RunState.IDLE

    def _items(self, state: dict[str, Any], config: dict[str, Any]) -> list[JSON]:
        """One row per ticket, plus queued candidates with no state yet.

        ``current`` is True while the ticket still matches the JQL (it is in
        ``state["candidates"]``); only current tickets count toward the
        summary cards, matching ``auto-plan.py status``.
        """
        candidates = set(state["candidates"])
        items: list[JSON] = []
        for key, entry in state["tickets"].items():
            status = entry.get("status") or "queued"
            items.append({
                "key": key,
                "summary": entry.get("summary", ""),
                "status": status,
                "risk": entry.get("risk_total"),
                "note": _note(entry),
                "attempts": entry.get("attempts", 0),
                "last_run": entry.get("last_run"),
                "has_draft": bool(entry.get("draft")),
                "current": key in candidates,
                "jira_url": self._jira_url(config, key),
            })
        for key in candidates - state["tickets"].keys():
            items.append({
                "key": key,
                "summary": "",
                "status": "queued",
                "risk": None,
                "note": "",
                "attempts": 0,
                "last_run": None,
                "has_draft": False,
                "current": True,
                "jira_url": self._jira_url(config, key),
            })
        items.sort(key=lambda i: (STATUSES.index(i["status"]) if i["status"] in STATUSES
                                  else len(STATUSES), i["key"]))
        return items

    def _draft_revisions(self, key: str) -> list[str]:
        """Draft JSON filenames for ``key``, newest first.

        Names look like ``GEEK-123-20261214-122456.json``; the timestamp
        sorts correctly as text.
        """
        if not self.drafts_dir.is_dir():
            return []
        pattern = re.compile(rf"^{re.escape(key)}-\d{{8}}-\d{{6}}\.json$")
        return sorted(
            (p.name for p in self.drafts_dir.iterdir() if pattern.fullmatch(p.name)),
            reverse=True,
        )

    def _today_stats(self) -> JSON:
        """Claude spend, Claude runs and cycles from today's log.

        auto-plan names its daily log by the local date, so use local time.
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

    @staticmethod
    def _jira_url(config: dict[str, Any], key: str) -> str | None:
        server = config.get("jira_server")
        return f"{server.rstrip('/')}/browse/{key}" if isinstance(server, str) else None


def _validate_key(item_id: str) -> str:
    if not TICKET_KEY.fullmatch(item_id):
        raise InvalidRequestError(f"Invalid ticket key: {item_id!r}")
    return item_id


def _note(entry: dict[str, Any]) -> str:
    """Short explanation for a ticket row, like ``note()`` in report.py."""
    status = entry.get("status")
    if status == "error":
        return str(entry.get("error", ""))[:NOTE_LENGTH]
    if status == "unclear":
        return str(entry.get("reason", ""))[:NOTE_LENGTH]
    if status in ("drafted", "pushed"):
        return str(entry.get("root_cause", ""))[:NOTE_LENGTH]
    return ""


def _parse_list_output(output: str) -> list[JSON]:
    """Read the tickets ``auto-plan.py list`` prints (see ``_LIST_LINE``)."""
    tickets: list[JSON] = []
    for line in output.splitlines():
        if match := _LIST_LINE.match(line):
            what = match["what"]
            to_plan = what.removeprefix("to plan: ").split(", ") if what.startswith("to plan: ") else []
            tickets.append({
                "key": match["key"],
                "status": match["status"],
                "to_plan": to_plan,
                "summary": "",
            })
        elif tickets and line.startswith("    ") and not tickets[-1]["summary"]:
            tickets[-1]["summary"] = line.strip()
    return tickets


def _parse_push_results(output: str, headings: Iterable[str]) -> dict[str, str]:
    """Read the "Heading: result" lines ``auto-plan.py push`` prints."""
    wanted = set(headings)
    results: dict[str, str] = {}
    for line in output.splitlines():
        heading, sep, result = line.partition(": ")
        if sep and heading in wanted:
            results[heading] = result.strip()
    return results


def _count_by_status(items: list[JSON]) -> dict[str, int]:
    counts = dict.fromkeys(STATUSES, 0)
    for item in items:
        if item["status"] in counts:
            counts[item["status"]] += 1
    return counts


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AdapterError(f"Invalid JSON in {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise AdapterError(f"Expected a JSON object in {path.name}.")
    return data
