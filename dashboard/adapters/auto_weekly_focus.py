"""Adapter for ~/.auto-weekly-focus, the Monday job that builds my weekly focus list for Slack.

Files: ``outputs/prompt-weekly-focus-<YYYYmmdd-HHMMSS>.md`` and ``.json``. The
``source`` is ``sprint`` or ``to-do`` (the sprint was all Released or empty).
See ``slack_text.py`` for everything else.
"""

from __future__ import annotations

import re

from dashboard.adapters.slack_text import SlackTextAdapter


class AutoWeeklyFocusAdapter(SlackTextAdapter):
    PREFIX = "prompt-weekly-focus-"
    RUN_ID = re.compile(r"^\d{8}-\d{6}$")
    SCHEDULE = "Mondays 08:00, and at login if a Monday was missed"
    TAB = "Weekly Focus"
    SOURCE_TEXT = {"sprint": "this sprint", "to-do": "To Do (sprint all Released or empty)"}
    RUN_MESSAGE = "Building this week's list again (pid {pid}). It appears here in a few seconds."
    CONFIG_WHITELIST = (
        "sprint_jql",
        "fallback_jql",
        "released_status",
        "fallback_status",
        "strip_bracket_tags",
        "keep_history",
        "retention_days",
    )
