#!/bin/zsh
# Start the automation dashboard. Works from any directory.
#   ~/.automation-dashboard/run.sh              # http://127.0.0.1:8787, opens a tab
#   ~/.automation-dashboard/run.sh --port 8788  # custom port
#   ~/.automation-dashboard/run.sh --no-open    # don't open a browser tab
set -euo pipefail

# launchd and some shells start with a minimal PATH that only finds the
# system /usr/bin/python3 (3.9). Prefer Homebrew's Python, like ~/.auto-plan.
export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$HOME/.local/bin

# Run from the project root so `python3 -m dashboard.cli` finds the package.
cd "${0:A:h}"

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  print -u2 "automation-dashboard needs Python 3.11+ (found: $(python3 --version 2>&1))."
  exit 1
fi

exec python3 -m dashboard.cli "$@"
