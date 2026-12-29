"""Shared base for automations that build a piece of text to paste into Slack.

Used by ~/.auto-weekly-focus and ~/.auto-friday-accomplishment. Reads
``config.toml``, ``state.json``, ``outputs/``, ``logs/``, ``PAUSE`` and ``.lock``
from the automation's home. It never reads ``env`` (which holds secrets).

Each run writes ``outputs/<PREFIX><id>.md`` (the text) and a ``.json`` next to
it with ``created``, ``week``, ``source`` and ``issues``. Items are those runs,
newest first: the newest is ``latest``, the rest ``older``. The UI shows them
as copy boxes.

Actions: ``pause``, ``resume`` and ``run`` from ``ScriptAdapter``. ``run``
passes ``--force``, so it builds the text again even when this week already
has one. These runs only read Jira; they don't run Claude.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import re
from pathlib import Path
from typing import Any

from dashboard.adapters.base import JSON, InvalidRequestError, NotFoundError
from dashboard.adapters.script import ScriptAdapter, read_json

STATUSES = ("latest", "older")


class SlackTextAdapter(ScriptAdapter):
    """Subclasses set where the files are and how to describe them."""

    PREFIX = ""                       # outputs/<PREFIX><RUN_ID>.md
    RUN_ID = re.compile(r"^$")        # the part of the file name after PREFIX
    SCHEDULE = ""
    TAB = "Slack Text"                # the items tab's label in the UI
    KEY_LABEL = "Week"                # an item's title is "<KEY_LABEL> <meta week>"
    SOURCE_TEXT: dict[str, str] = {}  # meta["source"] → words for the note
    RUN_MESSAGE = "Building it again (pid {pid}). It appears here in a few seconds."

    @property
    def outputs_dir(self) -> Path:
        return self.home / "outputs"

    # ----- AutomationAdapter contract -------------------------------------

    def summary(self) -> JSON:
        state = self._load_state()
        launchd = self._launchd()
        items = self._items()
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": "read-only",
            "launchd": launchd,
            "schedule": self.SCHEDULE,
            "tab_label": self.TAB,
            "last_run": _local_iso(state.get("last_run")),
            "counts": _count_by_status(items),
            "attention_needed": 1 if state.get("error") else 0,
            "today_cost_usd": 0.0,
        }

    def overview(self) -> JSON:
        state = self._load_state()
        launchd = self._launchd()
        items = self._items()
        return {
            "id": self.id,
            "name": self.config.name,
            "description": self.config.description,
            "run_state": self._run_state(launchd),
            "mode": "read-only",
            "launchd": launchd,
            "schedule": self.SCHEDULE,
            "tab_label": self.TAB,
            "last_run": _local_iso(state.get("last_run")),
            "config": self._whitelisted_config(self._load_config()),
            "counts": _count_by_status(items),
            "errors": {"Jira": state["error"]} if state.get("error") else {},
            "today": self._today_stats(),
            "items": items,
            "actions": list(self.ACTIONS),
        }

    def get_item(self, item_id: str, revision: str | None = None) -> JSON:
        if not self.RUN_ID.fullmatch(item_id):
            raise InvalidRequestError(f"Invalid item id: {item_id!r}")
        for item in self._items():
            if item["id"] == item_id:
                return {**item, "entry": item}
        raise NotFoundError(f"No result {item_id!r} in {self.config.name}.")

    # ----- ScriptAdapter hooks --------------------------------------------

    def _run_cycle(self) -> JSON:
        """Build it now, even if this week already has one (``run.sh --force``)."""
        process = self._start_exclusive([str(self.config.entrypoint), "--force"])
        return self._action_result("run", self.RUN_MESSAGE.format(pid=process.pid))

    def _is_running(self) -> bool:
        """A run holds an exclusive flock on ``.lock``, like auto-status."""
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

    # ----- Reading auto-weekly-focus's files ------------------------------

    def _load_state(self) -> dict[str, Any]:
        return read_json(self.state_file) if self.state_file.is_file() else {}

    def _items(self) -> list[JSON]:
        if not self.outputs_dir.is_dir():
            return []
        files = sorted(self.outputs_dir.glob(f"{self.PREFIX}*.md"), reverse=True)
        return [self._item(path, index == 0) for index, path in enumerate(files)]

    def _item(self, path: Path, latest: bool) -> JSON:
        run_id = path.stem.removeprefix(self.PREFIX)
        meta_path = path.with_suffix(".json")
        meta = read_json(meta_path) if meta_path.is_file() else {}
        issues = meta.get("issues") if isinstance(meta.get("issues"), list) else []
        text = path.read_text(encoding="utf-8", errors="replace").rstrip("\n")
        # Tickets from the metadata; without it, one line per ticket (the weekly focus format).
        count = len(issues) if "issues" in meta else len(text.splitlines()) if text else 0
        return {
            "id": run_id,
            "key": f"{self.KEY_LABEL} {meta.get('week', run_id)}",
            "kind": "slack_text",
            "summary": path.name,
            "status": "latest" if latest else "older",
            "note": f"{count} ticket{'s' if count != 1 else ''} · from {self.SOURCE_TEXT.get(meta.get('source'), 'unknown')}",
            "text": text,
            "issues": issues,
            "url": None,
            "last_run": _local_iso(meta.get("created")),
            "current": latest,
        }


def _count_by_status(items: list[JSON]) -> dict[str, int]:
    counts = dict.fromkeys(STATUSES, 0)
    for item in items:
        counts[item["status"]] += 1
    return counts


def _local_iso(value: Any) -> str | None:
    """Times in state.json and the .json files are local without an offset; add it."""
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.fromisoformat(value).astimezone().isoformat(timespec="seconds")
    except ValueError:
        return None
