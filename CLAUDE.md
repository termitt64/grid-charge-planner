# grid-charge-planner

Home Assistant custom integration (domain `grid_charge_planner`) that plans grid charging of a home battery.

- Start with `data/handover/HANDOVER.md` if it exists: state, next steps, design and measurements. `data/` is private and git-ignored, so never commit or publish it.
- `core/` stays free of Home Assistant imports and third-party packages; a test enforces the first.
- Must stay portable: entities, inverter control and algorithm settings come from the user's configuration.
- Don't commit, push or release unless the user asks. Don't connect a dev Home Assistant to the real inverter or call production without the user's OK.
- Before finishing: `python -m pytest`, `ruff format .`, `ruff check .`. After changing the planner or the battery model, also run `scripts/replay.py` and compare with the recorded results.
