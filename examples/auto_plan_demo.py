# When a file is run as a script, Python only looks for imports next to that
# file (examples/). Add the project root so `import dashboard` works.
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dashboard.config import load_config
from dashboard.adapters.auto_plan import AutoPlanAdapter

dashboard_config = load_config()
auto_plan_config = dashboard_config.get_automation("auto-plan")

if auto_plan_config is None:
    raise RuntimeError("auto-plan automation not found in config")

adapter = AutoPlanAdapter(auto_plan_config)

print(adapter.summary())
print(adapter.overview())
print(adapter.list_logs())