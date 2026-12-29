"""Adapter for ~/.auto-plan, the Jira ticket-planning automation.

Reads ``config.toml``, ``state.json``, ``drafts/``, ``logs/``, ``PAUSE`` and
``lock/`` from the automation's home without calling Jira or Claude. It never
reads ``env`` (which holds secrets).

Actions: ``pause``, ``resume`` and ``run`` come from ``ScriptAdapter``. ``plan``
re-plans one ticket (``run.sh --ticket KEY --force``) in the background.
``push`` runs ``run.sh push KEY`` and waits for the per-section results.
``refresh-jira`` runs the read-only ``run.sh list`` to show which tickets match
the JQL right now. Jira and Claude are only ever called by auto-plan itself,
with its own lock and secrets.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import signal
import subprocess
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from dashboard.adapters.base import (
    JSON,
    AdapterError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
    resolve_within,
)
from dashboard.adapters.script import ScriptAdapter, read_json

TICKET_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")

# Same order as GROUPS in ~/.auto-plan/autoplan/report.py, plus "queued".
STATUSES = ("error", "unclear", "drafted", "pushed", "filled", "queued")
ATTENTION_STATUSES = frozenset({"error", "unclear", "drafted"})

NOTE_LENGTH = 160

# A push makes a few Jira calls; past this the dashboard stops waiting but
# lets it finish, because killing it would leave auto-plan's lock/ behind.
PUSH_TIMEOUT_SECONDS = 120

# `run.sh list` is read-only and takes no lock, so it is safe to stop at this limit.
LIST_TIMEOUT_SECONDS = 120

# One ticket in `auto-plan.py list` output, followed by an indented summary line:
#   GEEK-123  [new]  to plan: Acceptance Criteria, Risk Assessment
#       [VCP-1] Summary text
_LIST_LINE = re.compile(r"^(?P<key>[A-Z][A-Z0-9]+-\d+)  \[(?P<status>[^\]]+)\]  (?P<what>.*)$")


class AutoPlanAdapter(ScriptAdapter):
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
    ACTIONS = ScriptAdapter.ACTIONS + ("plan", "push", "refresh-jira")

    @property
    def drafts_dir(self) -> Path:
        return self.home / "drafts"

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
            "config": self._whitelisted_config(config),
            "counts": _count_by_status([i for i in items if i["current"]]),
            "today": self._today_stats(),
            "items": items,
            "actions": list(self.ACTIONS),
        }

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
        detail["draft"] = read_json(draft_path)
        md_path = draft_path.with_suffix(".md")
        if md_path.is_file():
            detail["markdown"] = md_path.read_text(encoding="utf-8", errors="replace")
        return detail

    # ----- Actions ---------------------------------------------------------

    def _extra_action(self, action: str, payload: JSON) -> JSON:
        if action == "plan":
            return self._replan(payload)
        if action == "push":
            return self._push(payload)
        if action == "refresh-jira":
            return self._refresh_jira()
        return super()._extra_action(action, payload)

    def _check_can_run_cycle(self) -> None:
        """auto-plan skips scheduled cycles on weekends when weekdays_only is set."""
        if self._load_config().get("weekdays_only") and dt.date.today().weekday() >= 5:
            raise ConflictError(
                "weekdays_only is set in config.toml, so cycles don't run on weekends."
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

    def _push(self, payload: JSON) -> JSON:
        """Push the latest draft to Jira: ``run.sh push KEY``.

        auto-plan only fills sections that are still empty, so nothing is
        overwritten. It takes auto-plan's lock but ignores PAUSE (pausing
        only stops scheduled cycles), so a push is allowed while paused.
        Unlike run/plan this waits for the result, to report each section.
        """
        key = _validate_key(str(payload.get("key", "")))
        revisions = self._draft_revisions(key)
        sections = read_json(self.drafts_dir / revisions[0]).get("sections") if revisions else None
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

    def _finish_in_background(self, process: subprocess.Popen[str], key: str) -> None:
        output, _ = process.communicate()
        self._append_output(f"push {key} (finished after the dashboard stopped waiting)", output)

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

    # ----- Reading auto-plan's files --------------------------------------

    def _load_state(self) -> dict[str, Any]:
        state = read_json(self.state_file) if self.state_file.is_file() else {}
        state.setdefault("tickets", {})
        state.setdefault("candidates", [])
        return state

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
