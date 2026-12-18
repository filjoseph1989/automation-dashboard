"""Read-only launchd status for an automation's scheduled job.

Runs ``launchctl print gui/<uid>/<label>`` and pulls a few top-level fields
out of its output. This module never loads, unloads, starts or stops a job.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import asdict, dataclass
from typing import Any

LAUNCHCTL = "/bin/launchctl"
TIMEOUT_SECONDS = 5

# `launchctl print` exits with 113 when the label isn't loaded in the domain.
_EXIT_NOT_FOUND = 113

# Top-level fields are indented by exactly one tab: "\tkey = value".
# Deeper (nested) lines start with two or more tabs and are ignored.
_FIELD_PATTERN = re.compile(r"^\t(?P<key>[a-z][a-z ]*?) = (?P<value>[^{\n]+)$")
_LEADING_INT = re.compile(r"^-?\d+")


@dataclass(frozen=True, slots=True)
class LaunchdStatus:
    label: str
    loaded: bool
    state: str | None = None  # e.g. "running", "not running"
    pid: int | None = None  # only set while the job is running
    runs: int | None = None
    last_exit_code: int | None = None
    run_interval_seconds: int | None = None  # from StartInterval, if set
    error: str | None = None  # why the status couldn't be read

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_launchd_status(label: str) -> LaunchdStatus:
    """Return the launchd status of ``label`` in the current user's GUI domain."""
    target = f"gui/{os.getuid()}/{label}"
    try:
        result = subprocess.run(
            [LAUNCHCTL, "print", target],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return LaunchdStatus(label=label, loaded=False, error="launchctl not available")
    except subprocess.TimeoutExpired:
        return LaunchdStatus(label=label, loaded=False, error="launchctl timed out")

    if result.returncode == _EXIT_NOT_FOUND:
        return LaunchdStatus(label=label, loaded=False)
    if result.returncode != 0:
        message = (result.stderr or result.stdout).strip() or f"exit {result.returncode}"
        return LaunchdStatus(label=label, loaded=False, error=message)

    fields = _parse_top_level_fields(result.stdout)
    return LaunchdStatus(
        label=label,
        loaded=True,
        state=fields.get("state"),
        pid=_to_int(fields.get("pid")),
        runs=_to_int(fields.get("runs")),
        last_exit_code=_to_int(fields.get("last exit code")),
        run_interval_seconds=_to_int(fields.get("run interval")),
    )


def _parse_top_level_fields(output: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in output.splitlines():
        match = _FIELD_PATTERN.match(line)
        # Keep the first occurrence; later sections can reuse a key name.
        if match and match["key"] not in fields:
            fields[match["key"]] = match["value"].strip()
    return fields


def _to_int(value: str | None) -> int | None:
    """Parse the leading integer, e.g. "1800 seconds" -> 1800."""
    if value is None:
        return None
    match = _LEADING_INT.match(value)
    return int(match.group()) if match else None
