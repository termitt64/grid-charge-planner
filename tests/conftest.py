"""Make the core importable without Home Assistant."""

import sys
from importlib.util import find_spec
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "grid_charge_planner"))
sys.path.insert(1, str(ROOT))

# The core can be tested without Home Assistant.
if find_spec("pytest_homeassistant_custom_component") is None:
    collect_ignore = ["integration"]
