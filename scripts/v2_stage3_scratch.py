#!/usr/bin/env python3
"""Stage 3 scratch-list probe. DO NOT RUN without an explicit later approval.

Creates list v2-test in one village, then:
  add one inactive row, edit troops, move between lists, activate, deactivate,
  delete the row, delete the list.
Each step is logged and verified by readback.

This file refuses to touch the game unless --execute-live is passed.
Default is a dry plan printout.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STEPS = [
    "create_list v2-test",
    "add_slot inactive row on v2-test",
    "edit_troops on the scratch row",
    "move scratch row to a second scratch list v2-test-b",
    "move scratch row back to v2-test",
    "activate scratch row",
    "deactivate scratch row",
    "delete scratch row",
    "delete list v2-test and v2-test-b",
]

UNIT_CHANGE_PROBE = [
    "On the inactive scratch row, record troop inputs before edit.",
    "Change only the unit type, keep the count, using the same edit dialog path as production.",
    "Read back the saved composition.",
    "If the type did not change, capture whether the React input value tracker was reset, whether blur fired, and whether save ran in the same tick.",
    "Do not send the row.",
]


def main() -> int:
    ap = argparse.ArgumentParser(description="Stage 3 scratch probe. Dry by default.")
    ap.add_argument("--village-id", type=int, default=18268, help="Default 02. One village only.")
    ap.add_argument("--execute-live", action="store_true", help="Required to write. Not approved yet.")
    args = ap.parse_args()
    plan = {
        "village_id": args.village_id,
        "scratch_lists": ["v2-test", "v2-test-b"],
        "steps": STEPS,
        "unit_type_change_probe": UNIT_CHANGE_PROBE,
        "verify_after_write": True,
        "browser_contention": [
            "Run only in the window right after v1 Start all finishes, before the next cycle.",
            "Do not open a second browser against the same account while v1 is writing.",
            "If reusing v1 session, only attach read-only unless v1 is paused; sharing a live page can race clicks.",
        ],
        "exit_node_risk": "Tailscale path previously showed relay hkg rather than direct. A relay adds latency and can drop mid-write; abort the step if readback times out.",
        "execute_live": bool(args.execute_live),
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if not args.execute_live:
        print("dry plan only; game not touched", file=sys.stderr)
        return 0
    print("refusing live execution: Stage 3 is not approved to run", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
