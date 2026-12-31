#!/usr/bin/env python3
"""Read-only Step 1 Sandbox & Step 5 Bucket Audit using the real travian.v2.ListOrganizer."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from travian.v2.list_organizer import ListOrganizer
from travian.v2.rules import is_asi, is_koala
from travian.v2.snapshot_loader import load_snapshot_dict


def count_step5_buckets(snap: dict) -> dict[str, int]:
    """Mutually exclusive Step 5 bucket audit (fixes double-counting & stale/excluded targets)."""
    on_lists: set[str] = set()
    for fl in snap.get("farm_lists") or []:
        for sl in fl.get("slots") or []:
            if sl.get("x") is not None and sl.get("y") is not None:
                on_lists.add(f"{sl['x']}|{sl['y']}")

    _, _, targets, _, _ = load_snapshot_dict(snap)

    counts = {
        "on_existing_lists_dead": 0,
        "待偵測 (eligible_not_on_any_list)": 0,
        "偵查失敗 (scout_failed_or_died)": 0,
        "demolish_actionable (0_def + wall/res + non_KOALA + lootable>0)": 0,
        "demolish_stale_or_excluded (excluded/failed/paused/KOALA/zero_loot)": 0,
        "城內有兵力、無城牆無行宮": 0,
        "城內有兵力、有城牆無行宮": 0,
        "城內有兵力、無城牆有行宮": 0,
        "城內有兵力、有城牆有行宮": 0,
    }
    for xy, t in targets.items():
        if is_asi(t):
            continue
        state = t.state
        fr = t.fail_reason.lower()
        has_def = t.has_def
        wall = int(t.wall or 0)
        res_pal = int(t.res or 0) + int(t.pal or 0)

        # Mutually exclusive classification!
        if xy in on_lists:
            counts["on_existing_lists_dead"] += 1
        elif state in ("candidate", "scout_def_queued", "scout_res_queued"):
            counts["待偵測 (eligible_not_on_any_list)"] += 1
        elif "scout_loss" in fr or "scout_fail" in fr or "scout_died" in fr or state == "scout_failed":
            counts["偵查失敗 (scout_failed_or_died)"] += 1
        elif has_def == 1:
            if wall == 0 and res_pal == 0:
                counts["城內有兵力、無城牆無行宮"] += 1
            elif wall > 0 and res_pal == 0:
                counts["城內有兵力、有城牆無行宮"] += 1
            elif wall == 0 and res_pal > 0:
                counts["城內有兵力、無城牆有行宮"] += 1
            else:
                counts["城內有兵力、有城牆有行宮"] += 1
        elif has_def == 0 and (wall > 0 or res_pal > 0):
            if (
                state not in ("excluded", "scout_failed_inactive", "paused_unprofitable")
                and not is_koala(t)
                and t.lootable > 0
            ):
                counts["demolish_actionable (0_def + wall/res + non_KOALA + lootable>0)"] += 1
            else:
                counts["demolish_stale_or_excluded (excluded/failed/paused/KOALA/zero_loot)"] += 1
    return counts


def main() -> int:
    snap_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/v2_live_snapshot.json")
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    villages, slots, targets, oasis_meta, raid_stats = load_snapshot_dict(snap)

    print("=== CONSERVATIVE STEP 1 COMPARISON (REAL travian.v2.ListOrganizer, READ-ONLY) ===")
    plans = {}
    for mode in ("baseline", "same_unit", "unit_aware"):
        org = ListOrganizer(mode=mode)  # type: ignore[arg-type]
        plan = org.organize(
            villages=villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            raid_stats=raid_stats,
        )
        plans[mode] = plan
        open_oasis = sum(len(pl.rows) for vp in plan.villages.values() for pl in vp.lists if pl.active and pl.kind.startswith("oasis"))
        tot_oasis = sum(len(pl.rows) for vp in plan.villages.values() for pl in vp.lists if pl.kind.startswith("oasis"))
        open_dead = sum(len(pl.rows) for vp in plan.villages.values() for pl in vp.lists if pl.active and pl.kind == "dead")
        tot_dead = sum(len(pl.rows) for vp in plan.villages.values() for pl in vp.lists if pl.kind == "dead")
        n_diffs = sum(len(vp.diffs) for vp in plan.villages.values())
        print(
            f"{mode:12s} | res/hr={round(plan.total_res_hr):>8,d} "
            f"(dead={round(plan.dead_res_hr):>7,d}, oasis={round(plan.oasis_res_hr):>6,d}) "
            f"| open_oasis={open_oasis:3d}/{tot_oasis:3d} "
            f"| open_dead={open_dead:3d}/{tot_dead:3d} "
            f"| util={plan.troop_util_pct:5.1f}% | diffs={n_diffs}"
        )

    best = plans["unit_aware"]
    print(f"\n=== UNIT_AWARE PROPOSED LAYOUT PER VILLAGE (Efficiency Bands + Tail Split) ===")
    print(
        f"Cross-village revived real players (Decision #2): {sorted(best.cross_village_revived_players)} "
        f"-> extra rows moved={best.cross_village_revived_xys}"
    )
    for vid, vp in best.villages.items():
        dead_summary = [(pl.name, len(pl.rows), "OPEN" if pl.active else "CLOSED") for pl in vp.lists if pl.kind == "dead"]
        bi_summary = [(pl.name, len(pl.rows), "OPEN" if pl.active else "CLOSED") for pl in vp.lists if pl.kind == "oasis_brick_iron"]
        oth_summary = [(pl.name, len(pl.rows), "OPEN" if pl.active else "CLOSED") for pl in vp.lists if pl.kind == "oasis_other"]
        print(
            f"Village {vid} ({vp.village_name}, tribe={vp.tribe}) | est={round(vp.est_total_res_hr):,d} res/hr "
            f"(dead={round(vp.est_dead_res_hr):,d}, oasis={round(vp.est_oasis_res_hr):,d}) | util={vp.troop_util_pct}% | diffs={len(vp.diffs)}"
        )
        print(f"  Oasis Brick/Iron: {bi_summary}")
        print(f"  Oasis Other:      {oth_summary}")
        print(f"  Dead Bands:       {dead_summary}")
        print(f"  Quarantine:       red={len(vp.quarantine_red)}, yellow/revived={len(vp.quarantine_yellow)}")

    print("\n=== STEP 5 BUCKET COUNTS (MUTUALLY EXCLUSIVE, READ-ONLY) ===")
    for k, v in count_step5_buckets(snap).items():
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
