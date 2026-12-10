"""Walk through dashboard/config.py step by step.

Run from anywhere:

    python3 ~/.automation-dashboard/examples/config_demo.py

Each section prints what it is doing, then what config.py returned (or the
error it raised), so you can read this file top to bottom alongside the output.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

# When a file is run as a script, Python only looks for imports next to that
# file (examples/). Add the project root so `import dashboard` works.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.config import ConfigError, load_config  # noqa: E402


def heading(title: str) -> None:
    print(f"\n=== {title} ===")


def demo_real_registry() -> None:
    """1. Load the real automations.toml (no argument = DEFAULT_CONFIG_PATH)."""
    heading("1. Load the real automations.toml")
    config = load_config()

    # config.server is a ServerConfig dataclass: plain attributes, not a dict.
    server = config.server
    print(f"Server URL      : http://{server.host}:{server.port}")
    print(f"Poll interval   : {server.poll_interval_seconds}s")

    # config.automations is a tuple of AutomationConfig, one per [[automations]].
    print(f"Automations     : {len(config.automations)} total, "
        f"{len(config.enabled_automations)} enabled")

    for automation in config.automations:
        print(f"\n  id            : {automation.id}")
        print(f"  name          : {automation.name}")
        print(f"  adapter       : {automation.adapter}")
        # home/entrypoint are pathlib.Path objects, already fully resolved.
        print(f"  home          : {automation.home}  ({type(automation.home).__name__})")
        print(f"  entrypoint    : {automation.entrypoint}")
        print(f"  launchd_label : {automation.launchd_label}")
        print(f"  enabled       : {automation.enabled}")


def demo_lookup() -> None:
    """2. get_automation() is how the server will validate the <id> in a URL."""
    heading("2. Look up automations by id")
    config = load_config()
    for automation_id in ("auto-plan", "does-not-exist"):
        found = config.get_automation(automation_id)
        result = found.name if found else "None (server would return 404)"
        print(f"get_automation({automation_id!r}) -> {result}")


def demo_immutability() -> None:
    """3. The dataclasses are frozen, so nothing can change config at runtime."""
    heading("3. Config objects are read-only")
    config = load_config()
    try:
        config.server.port = 9999  # type: ignore[misc]
    except AttributeError as exc:
        print(f"Changing server.port failed as intended: {type(exc).__name__}: {exc}")


def demo_custom_file(tmp_dir: Path) -> None:
    """4. Pass your own path; also shows defaults being filled in."""
    heading("4. Load a custom registry with defaults")
    path = tmp_dir / "minimal.toml"
    # No [server] table and no `entrypoint`: config.py fills in defaults.
    # enabled=false means home doesn't need to exist yet.
    path.write_text(
        '[[automations]]\n'
        'id = "auto-review"\n'
        'name = "Auto-Review"\n'
        'adapter = "auto_review"\n'
        'home = "~/.auto-review"\n'
        'enabled = false\n'
    )
    config = load_config(path)
    automation = config.automations[0]
    print(f"Server (all defaults) : {config.server}")
    print(f"'~' expanded in home  : {automation.home}")
    print(f"Default entrypoint    : {automation.entrypoint}")
    print(f"Enabled automations   : {config.enabled_automations}  (disabled ones are hidden)")


# Each case is (description, TOML text). Every one should raise ConfigError.
INVALID_CASES = [
    ("Host not localhost", '[server]\nhost = "0.0.0.0"\n'),
    ("Port out of range", '[server]\nport = 80\n'),
    ("Port given as text", '[server]\nport = "8787"\n'),
    ("Malformed TOML", 'x = [\n'),
    ("Missing required key (name)", 
        '[[automations]]\nid = "a"\nadapter = "x"\nhome = "/tmp"\n'),
    ("Uppercase id",
        '[[automations]]\nid = "Auto"\nname = "A"\nadapter = "x"\nhome = "/tmp"\n'),
    ("Adapter is not a module name",
        '[[automations]]\nid = "a"\nname = "A"\nadapter = "auto-plan"\nhome = "/tmp"\n'),
    ("enabled is not a boolean",
        '[[automations]]\nid = "a"\nname = "A"\nadapter = "x"\nhome = "/tmp"\nenabled = "yes"\n'),
    ("Enabled automation, home missing",
        '[[automations]]\nid = "a"\nname = "A"\nadapter = "x"\nhome = "/nonexistent"\n'),
    ("Duplicate id",
        '[[automations]]\nid = "a"\nname = "A"\nadapter = "x"\nhome = "/tmp"\nenabled = false\n'
        '[[automations]]\nid = "a"\nname = "B"\nadapter = "x"\nhome = "/tmp"\nenabled = false\n'),
]


def demo_validation_errors(tmp_dir: Path) -> None:
    """5. Every bad registry raises ConfigError with a message naming the field."""
    heading("5. Invalid registries are rejected")
    for index, (description, toml_text) in enumerate(INVALID_CASES):
        path = tmp_dir / f"invalid_{index}.toml"
        path.write_text(toml_text)
        try:
            load_config(path)
        except ConfigError as exc:
            print(f"[rejected] {description}\n           -> {exc}")
        else:
            print(f"[UNEXPECTED] {description} loaded without an error")

    try:
        load_config(tmp_dir / "missing.toml")
    except ConfigError as exc:
        print(f"[rejected] File does not exist\n           -> {exc}")


def main() -> None:
    demo_real_registry()
    demo_lookup()
    demo_immutability()
    # TemporaryDirectory deletes the sample .toml files when the block ends.
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        demo_custom_file(tmp_dir)
        demo_validation_errors(tmp_dir)


if __name__ == "__main__":
    main()
