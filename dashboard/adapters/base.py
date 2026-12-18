"""Common interface that every automation adapter implements.

The server and UI only talk to automations through this contract, so adding
a new automation means writing one subclass of ``AutomationAdapter``; nothing
else in the dashboard has to change.

Every method returns plain JSON-serializable data (dicts, lists, str, int,
float, bool, None) so the server can pass it straight to ``json.dumps``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path
from typing import Any

from dashboard.config import AutomationConfig

JSON = dict[str, Any]

DEFAULT_LOG_LINES = 200
MAX_LOG_LINES = 5000


class RunState(StrEnum):
    """Run state shown as a badge on the Fleet Overview card."""

    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    ERROR = "error"


class AdapterError(Exception):
    """Base class for errors an adapter reports back to the API client.

    ``status`` is the HTTP status code the server should respond with.
    """

    status = 500


class InvalidRequestError(AdapterError):
    """Bad input, e.g. an unknown action or a malformed item id."""

    status = 400


class NotFoundError(AdapterError):
    """The requested item, log, or draft does not exist."""

    status = 404


class ConflictError(AdapterError):
    """The automation is busy (its lock is held), so the action can't run now."""

    status = 409


class AutomationAdapter(ABC):
    """Read state from, and run actions on, one registered automation."""

    def __init__(self, config: AutomationConfig) -> None:
        self.config = config

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def home(self) -> Path:
        return self.config.home

    @abstractmethod
    def summary(self) -> JSON:
        """Fast, local-only data for the Fleet Overview card.

        Must include ``id``, ``name``, ``run_state`` (a ``RunState`` value),
        ``mode``, ``launchd``, ``last_run``, ``counts`` and ``attention_needed``.
        May include ``today_cost_usd``. Must never call external APIs.
        """

    @abstractmethod
    def overview(self) -> JSON:
        """Full payload for the automation's own view.

        Includes whitelisted (non-secret) config, detailed status, the
        ``items`` list, and the names of the actions this adapter supports.
        """

    @abstractmethod
    def list_logs(self) -> list[str]:
        """Return the log filenames that ``read_log`` accepts, newest first."""

    @abstractmethod
    def read_log(self, filename: str, lines: int = DEFAULT_LOG_LINES) -> JSON:
        """Return the last ``lines`` lines of ``filename``.

        Implementations must resolve ``filename`` with ``resolve_within`` and
        clamp ``lines`` with ``clamp_lines``.
        """

    def get_item(self, item_id: str, revision: str | None = None) -> JSON:
        """Return rich detail for one item. Optional; adapters override it.

        ``revision`` selects an older version of the item (e.g. a previous
        draft file); ``None`` means the latest.
        """
        raise NotFoundError(f"{self.config.name} does not expose item details.")

    @abstractmethod
    def run_action(self, action: str, payload: JSON | None = None) -> JSON:
        """Run a named action (e.g. ``pause``, ``run``) and return its result.

        Raise ``InvalidRequestError`` for unknown actions and ``ConflictError``
        when the automation is already running.
        """


def resolve_within(root: Path, name: str) -> Path:
    """Resolve ``name`` under ``root``, refusing anything that escapes it.

    Blocks path traversal such as ``../../env`` or absolute paths in
    user-supplied ``?file=`` parameters.
    """
    root = root.resolve()
    candidate = (root / name).resolve()
    if not candidate.is_relative_to(root) or candidate == root:
        raise InvalidRequestError(f"Invalid file name: {name!r}")
    if not candidate.is_file():
        raise NotFoundError(f"File not found: {name!r}")
    return candidate


def clamp_lines(lines: int) -> int:
    """Keep a requested line count between 1 and ``MAX_LOG_LINES``."""
    return max(1, min(lines, MAX_LOG_LINES))
