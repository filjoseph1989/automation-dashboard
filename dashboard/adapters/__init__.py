"""Adapter registry: maps ``adapter = "..."`` in automations.toml to a class.

The mapping is an explicit dict, not a dynamic import, so only adapters
listed here can ever be loaded from the registry file.

To add an automation: write ``dashboard/adapters/<name>.py`` with a
subclass of ``AutomationAdapter``, add it to ``ADAPTERS``, then add an
``[[automations]]`` entry with ``adapter = "<name>"``.
"""

from __future__ import annotations

from dashboard.adapters.auto_friday_accomplishment import AutoFridayAccomplishmentAdapter
from dashboard.adapters.auto_plan import AutoPlanAdapter
from dashboard.adapters.auto_review import AutoReviewAdapter
from dashboard.adapters.auto_status import AutoStatusAdapter
from dashboard.adapters.auto_weekly_focus import AutoWeeklyFocusAdapter
from dashboard.adapters.base import AutomationAdapter
from dashboard.config import ConfigError, DashboardConfig

ADAPTERS: dict[str, type[AutomationAdapter]] = {
    "auto_plan": AutoPlanAdapter,
    "auto_review": AutoReviewAdapter,
    "auto_status": AutoStatusAdapter,
    "auto_weekly_focus": AutoWeeklyFocusAdapter,
    "auto_friday_accomplishment": AutoFridayAccomplishmentAdapter,
}


def build_adapters(config: DashboardConfig) -> dict[str, AutomationAdapter]:
    """Create one adapter per enabled automation, keyed by automation id.

    Raises ``ConfigError`` if an entry names an adapter that isn't registered,
    so a typo in automations.toml stops the server at startup.
    """
    adapters: dict[str, AutomationAdapter] = {}
    for automation in config.enabled_automations:
        adapter_class = ADAPTERS.get(automation.adapter)
        if adapter_class is None:
            raise ConfigError(
                f"automation {automation.id!r}: unknown adapter {automation.adapter!r} "
                f"(available: {', '.join(sorted(ADAPTERS))})."
            )
        adapters[automation.id] = adapter_class(automation)
    return adapters
