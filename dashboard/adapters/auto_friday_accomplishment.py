"""Adapter for ~/.auto-friday-accomplishment, the Friday job that builds my accomplishment report for Slack.

Files: ``outputs/friday-accomplishment-<Friday's date>.md`` and ``.json`` (the
same text is also saved to docs/reports/ in value-chain-project). One file per
Friday; building it again overwrites it. See ``slack_text.py`` for the rest.
"""

from __future__ import annotations

import re

from dashboard.adapters.slack_text import SlackTextAdapter


class AutoFridayAccomplishmentAdapter(SlackTextAdapter):
    PREFIX = "friday-accomplishment-"
    RUN_ID = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    SCHEDULE = "Fridays 16:00, and at login Fri–Sun if it was missed"
    TAB = "Friday Report"
    KEY_LABEL = "Friday"
    SOURCE_TEXT = {"sprint": "the open sprint"}
    RUN_MESSAGE = "Building this Friday's report again (pid {pid}). It appears here in a few seconds."
    CONFIG_WHITELIST = ("jql", "reports_dir", "retention_days")
