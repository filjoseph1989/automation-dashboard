"""Load and validate the automation registry (``automations.toml``).

The registry is parsed once into immutable dataclasses so the rest of the
dashboard never touches raw TOML dictionaries.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "automations.toml"

ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
MIN_PORT = 1024  # below this are well-known, privileged ports
MAX_PORT = 65535  # TCP ports are 16-bit
DEFAULT_POLL_INTERVAL_SECONDS = 5

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_ADAPTER_PATTERN = re.compile(r"^[a-z_][a-z0-9_]*$")
_LAUNCHD_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


class ConfigError(ValueError):
    """Raised when ``automations.toml`` is missing or invalid."""


@dataclass(frozen=True, slots=True)
class ServerConfig:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS


@dataclass(frozen=True, slots=True)
class AutomationConfig:
    id: str
    name: str
    adapter: str
    home: Path
    entrypoint: Path
    launchd_label: str | None = None
    description: str = ""
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class DashboardConfig:
    server: ServerConfig
    automations: tuple[AutomationConfig, ...]

    @property
    def enabled_automations(self) -> tuple[AutomationConfig, ...]:
        return tuple(a for a in self.automations if a.enabled)

    def get_automation(self, automation_id: str) -> AutomationConfig | None:
        """Return the enabled automation with ``automation_id``, or ``None``."""
        return next(
            (a for a in self.enabled_automations if a.id == automation_id),
            None,
        )


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> DashboardConfig:
    """Read, parse, and validate the registry at ``path``."""
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"Registry not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {path}: {exc}") from exc

    server = _parse_server(_get_table(raw, "server"))
    automations = _parse_automations(raw.get("automations", []))
    return DashboardConfig(server=server, automations=automations)


def _parse_server(table: dict[str, Any]) -> ServerConfig:
    host = _get_str(table, "host", "server", default=DEFAULT_HOST)
    if host not in ALLOWED_HOSTS:
        raise ConfigError(
            f"server.host must be one of {sorted(ALLOWED_HOSTS)} (got {host!r}); "
            "the dashboard is localhost-only."
        )

    port = _get_int(table, "port", "server", default=DEFAULT_PORT)
    if not MIN_PORT <= port <= MAX_PORT:
        raise ConfigError(
            f"server.port must be between {MIN_PORT} and {MAX_PORT} (got {port})."
        )

    poll = _get_int(
        table, "poll_interval_seconds", "server", default=DEFAULT_POLL_INTERVAL_SECONDS
    )
    if poll < 1:
        raise ConfigError(f"server.poll_interval_seconds must be >= 1 (got {poll}).")

    return ServerConfig(host=host, port=port, poll_interval_seconds=poll)


def _parse_automations(entries: Any) -> tuple[AutomationConfig, ...]:
    if not isinstance(entries, list):
        raise ConfigError("[[automations]] must be an array of tables.")

    seen_ids: set[str] = set()
    automations: list[AutomationConfig] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"automations[{index}] must be a table.")
        automation = _parse_automation(entry, f"automations[{index}]")
        if automation.id in seen_ids:
            raise ConfigError(f"Duplicate automation id: {automation.id!r}.")
        seen_ids.add(automation.id)
        automations.append(automation)
    return tuple(automations)


def _parse_automation(entry: dict[str, Any], where: str) -> AutomationConfig:
    automation_id = _get_str(entry, "id", where)
    if not _ID_PATTERN.fullmatch(automation_id):
        raise ConfigError(
            f"{where}.id must be lowercase letters, digits, and hyphens "
            f"(got {automation_id!r})."
        )
    where = f"automation {automation_id!r}"

    name = _get_str(entry, "name", where)

    adapter = _get_str(entry, "adapter", where)
    if not _ADAPTER_PATTERN.fullmatch(adapter):
        raise ConfigError(f"{where}: adapter must be a Python module name (got {adapter!r}).")

    launchd_label = _get_str(entry, "launchd_label", where, default=None)
    if launchd_label is not None and not _LAUNCHD_LABEL_PATTERN.fullmatch(launchd_label):
        raise ConfigError(f"{where}: invalid launchd_label {launchd_label!r}.")

    enabled = entry.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{where}: enabled must be true or false.")

    home = _resolve_path(_get_str(entry, "home", where))
    entrypoint = _resolve_path(
        _get_str(entry, "entrypoint", where, default=str(home / "run.sh"))
    )

    # Only check the filesystem for enabled automations, so a disabled
    # placeholder entry can point at a directory that does not exist yet.
    if enabled:
        if not home.is_dir():
            raise ConfigError(f"{where}: home directory does not exist: {home}")
        if not entrypoint.is_file():
            raise ConfigError(f"{where}: entrypoint does not exist: {entrypoint}")

    return AutomationConfig(
        id=automation_id,
        name=name,
        adapter=adapter,
        home=home,
        entrypoint=entrypoint,
        launchd_label=launchd_label,
        description=_get_str(entry, "description", where, default=""),
        enabled=enabled,
    )


def _resolve_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


_REQUIRED = object()


def _get_table(raw: dict[str, Any], key: str) -> dict[str, Any]:
    table = raw.get(key, {})
    if not isinstance(table, dict):
        raise ConfigError(f"[{key}] must be a table.")
    return table


def _get_str(table: dict[str, Any], key: str, where: str, default: Any = _REQUIRED) -> Any:
    if key not in table:
        if default is _REQUIRED:
            raise ConfigError(f"{where}: missing required key {key!r}.")
        return default
    value = table[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key} must be a non-empty string.")
    return value.strip()


def _get_int(table: dict[str, Any], key: str, where: str, default: int) -> int:
    value = table.get(key, default)
    # bool is a subclass of int; reject it explicitly.
    if not isinstance(value, int) or isinstance(value, bool):
        raise ConfigError(f"{where}: {key} must be an integer.")
    return value
