"""Command-line entry point: load the registry, start the server, open a browser.

Usage (from the project root, or via run.sh):

    python3 -m dashboard.cli               # http://127.0.0.1:8787, opens a tab
    python3 -m dashboard.cli --port 8788   # custom port
    python3 -m dashboard.cli --no-open     # don't open a browser tab
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import logging
import signal
import sys
import webbrowser
from pathlib import Path
from types import FrameType

from dashboard.adapters import build_adapters
from dashboard.config import DEFAULT_CONFIG_PATH, MAX_PORT, MIN_PORT, ConfigError, load_config
from dashboard.server import DashboardServer


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    try:
        config = load_config(args.config)
        if args.port is not None:
            config = dataclasses.replace(
                config, server=dataclasses.replace(config.server, port=args.port)
            )
        adapters = build_adapters(config)
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2

    host, port = config.server.host, config.server.port
    try:
        server = DashboardServer(config, adapters)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(
                f"Port {port} is already in use. Is the dashboard already running? "
                f"Try --port {port + 1}.",
                file=sys.stderr,
            )
        else:
            print(f"Could not start the server on {host}:{port}: {exc}", file=sys.stderr)
        return 1

    url = f"http://{host}:{port}/"
    names = ", ".join(a.config.name for a in adapters.values()) or "none"
    # flush=True so the message appears immediately when output goes to a file.
    print(f"Automation dashboard: {url}  (automations: {names})", flush=True)
    print("Press Ctrl+C to stop.", flush=True)

    # The socket is already listening, so the browser can't arrive too early.
    if not args.no_open:
        webbrowser.open(url)

    # `kill` and launchd send SIGTERM; stop the same way as Ctrl+C.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping.", flush=True)
    return 0


def _raise_keyboard_interrupt(_signum: int, _frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="automation-dashboard",
        description="Local dashboard for monitoring automations.",
    )
    parser.add_argument(
        "--port",
        type=_port,
        help="port to listen on (default: server.port in automations.toml)",
    )
    parser.add_argument(
        "--no-open", action="store_true", help="don't open a browser tab"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"registry file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="log every request"
    )
    return parser.parse_args(argv)


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {value!r}") from exc
    if not MIN_PORT <= port <= MAX_PORT:
        raise argparse.ArgumentTypeError(f"must be between {MIN_PORT} and {MAX_PORT}")
    return port


if __name__ == "__main__":
    sys.exit(main())
