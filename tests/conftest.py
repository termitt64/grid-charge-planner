"""Make the core importable without Home Assistant."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "grid_charge_planner"))
