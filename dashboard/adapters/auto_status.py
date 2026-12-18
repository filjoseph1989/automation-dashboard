"""Adapter for ~/.auto-status, the read-only watcher of my Jira tickets and PRs.

Reads ``config.toml``, ``state.json``, ``logs/``, ``PAUSE`` and ``.lock`` from
the automation's home without calling Jira or GitHub. It never reads ``env``
(which holds secrets).

state.json is the snapshot of the last cycle: ``tickets`` (my Jira tickets from
the JQL) and ``prs`` (my own open PRs), plus ``errors`` per source when Jira
or GitHub couldn't be reached. Items are both, the way ``work-status --local``
lists them: a PR "needs you" on the same rules as ``pr_needs_me()``.

Actions: ``pause``, ``resume`` and ``run`` from ``ScriptAdapter``. A cycle
only reads Jira and GitHub and sends notifications; it doesn't run Claude.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import re
from typing import Any

from dashboard.adapters.base import JSON, InvalidRequestError, NotFoundError
from dashboard.adapters.script import ScriptAdapter, read_json

# Display order: what needs me first.
STATUSES = ("pr_needs_you", "pr_open", "in_progress", "to_do", "done")
ATTENTION_STATUSES = frozenset({"pr_needs_you"})

# Jira's status categories (statusCategory.key) to item statuses.
_TICKET_STATUS = {"indeterminate": "in_progress", "new": "to_do", "done": "done"}

# Same as FAILED_CHECKS and pr_flags() in auto_status.py.
FAILED_CHECKS = frozenset({"FAILURE", "ERROR"})
_DECISION_TEXT = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes requested",
    "REVIEW_REQUIRED": "waiting for review",
}
_CHECKS_TEXT = {
    "SUCCESS": "checks ok",
    "FAILURE": "checks failing",
    "ERROR": "checks error",
    "PENDING": "checks running",
}

NOTE_LENGTH = 160

_TICKET_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
_PR_ID = re.compile(r"^[A-Za-z0-9._-]+-\d+$")


class AutoStatusAdapter(ScriptAdapter):
    CONFIG_WHITELIST = (
        "jira_server",
        "jql",
        "github_account",
        "repos",
        "notify_jira_status",
        "notify_jira_comment",
        "notify_jira_assignee",
        "notify_pr_review",
        "notify_pr_checks",
        "notify_pr_conflict",
        "notify_pr_closed",
        "retention_days",
    )

    # ----- AutomationAdapter contract -------------------------------------

    def summary(self) -> JSON:
        state = self._load_state()
        launchd = self._launchd()
        items = self._items(state)
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": "read-only",
            "launchd": launchd,
            "last_run": _local_iso(state.get("last_run")),
            "counts": _count_by_status(items),
            "attention_needed": _attention(items, state),
            "today_cost_usd": self._today_stats()["cost_usd"],
        }

    def overview(self) -> JSON:
        state = self._load_state()
        launchd = self._launchd()
        items = self._items(state)
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": "read-only",
            "launchd": launchd,
            "last_run": _local_iso(state.get("last_run")),
            "config": self._whitelisted_config(self._load_config()),
            "counts": _count_by_status(items),
            "errors": state["errors"],
            "today": self._today_stats(),
            "items": items,
            "actions": list(self.ACTIONS),
        }

    def get_item(self, item_id: str, revision: str | None = None) -> JSON:
        state = self._load_state()
        if _TICKET_KEY.fullmatch(item_id):
            record = state["tickets"].get(item_id)
            if record is None:
                raise NotFoundError(f"{item_id} is not in auto-status's last snapshot.")
            return {"id": item_id, "key": item_id, "kind": "ticket", "entry": record}
        if not _PR_ID.fullmatch(item_id):
            raise InvalidRequestError(f"Invalid item id: {item_id!r}")
        for key, record in state["prs"].items():
            if _pr_id(key) == item_id:
                return {"id": item_id, "key": key, "kind": "pr", "entry": record}
        raise NotFoundError(f"{item_id!r} is not in auto-status's last snapshot.")

    # ----- ScriptAdapter hooks --------------------------------------------

    def _is_running(self) -> bool:
        """A cycle holds an exclusive flock on ``.lock`` (the file always exists).

        Ask for a shared lock without waiting: refused means a cycle has it.
        It is released at once; a cycle starting in that same instant would
        skip itself with "another run is still going", like an overlapping
        scheduled run.
        """
        try:
            fh = (self.home / ".lock").open("rb")
        except FileNotFoundError:
            return False
        with fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
            return False

    # ----- Reading auto-status's files ------------------------------------

    def _load_state(self) -> dict[str, Any]:
        state = read_json(self.state_file) if self.state_file.is_file() else {}
        for name in ("tickets", "prs", "errors"):
            if not isinstance(state.get(name), dict):
                state[name] = {}
        return state

    def _items(self, state: dict[str, Any]) -> list[JSON]:
        items = [_ticket_item(key, t) for key, t in state["tickets"].items() if isinstance(t, dict)]
        items += [_pr_item(key, p) for key, p in state["prs"].items() if isinstance(p, dict)]
        items.sort(key=lambda i: (STATUSES.index(i["status"]), i["key"]))
        return items


def _ticket_item(key: str, t: dict[str, Any]) -> JSON:
    comment = t.get("last_comment") if isinstance(t.get("last_comment"), dict) else None
    note = f"{t.get('status', '')} · {t.get('priority') or 'no priority'}"
    if comment:
        note += f" · last comment by {comment.get('author', 'someone')}"
    return {
        "id": key,
        "key": key,
        "kind": "ticket",
        "summary": t.get("summary", ""),
        "status": _TICKET_STATUS.get(t.get("status_category"), "to_do"),
        "note": note[:NOTE_LENGTH],
        "url": t.get("url"),
        "last_run": t.get("updated"),
        "current": True,
    }


def _pr_item(key: str, p: dict[str, Any]) -> JSON:
    return {
        "id": _pr_id(key),
        "key": key,
        "kind": "pr",
        "summary": p.get("title", ""),
        "status": "pr_needs_you" if _pr_needs_me(p) else "pr_open",
        "note": " · ".join(_pr_flags(p))[:NOTE_LENGTH],
        "url": p.get("url"),
        "last_run": p.get("updated"),
        "current": True,
    }


def _pr_needs_me(p: dict[str, Any]) -> bool:
    """Same rules as ``pr_needs_me()`` in auto_status.py."""
    return (
        p.get("review_decision") == "CHANGES_REQUESTED"
        or p.get("checks") in FAILED_CHECKS
        or p.get("mergeable") == "CONFLICTING"
        or (p.get("unresolved") or 0) > 0
    )


def _pr_flags(p: dict[str, Any]) -> list[str]:
    """Short state words, like ``pr_flags()`` in auto_status.py."""
    flags = []
    if p.get("draft"):
        flags.append("draft")
    if decision := p.get("review_decision"):
        flags.append(_DECISION_TEXT.get(decision, str(decision).lower()))
    if checks := p.get("checks"):
        flags.append(_CHECKS_TEXT.get(checks, str(checks).lower()))
    if p.get("mergeable") == "CONFLICTING":
        flags.append("merge conflict")
    if unresolved := p.get("unresolved"):
        flags.append(f"{unresolved} open thread{'s' if unresolved > 1 else ''}")
    if jira := p.get("jira"):
        flags.append(jira)
    return flags


def _pr_id(key: str) -> str:
    """``owner/repo#12`` as a URL-safe id: ``owner-repo-12``."""
    repo, _, number = key.partition("#")
    return f"{repo.replace('/', '-')}-{number}"


def _attention(items: list[JSON], state: dict[str, Any]) -> int:
    """PRs that need me, plus one per source (Jira, GitHub) that failed."""
    return sum(1 for i in items if i["status"] in ATTENTION_STATUSES) + len(state["errors"])


def _local_iso(value: Any) -> str | None:
    """state.json's last_run is local time without an offset; add it."""
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value).astimezone().isoformat(timespec="seconds")
    except ValueError:
        return None


def _count_by_status(items: list[JSON]) -> dict[str, int]:
    counts = dict.fromkeys(STATUSES, 0)
    for item in items:
        counts[item["status"]] += 1
    return counts
