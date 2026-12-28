"""Regression tests for T-81: oasis straggler coalescing, tighter preemption lead, and full-bag upsize floor candidate."""

from __future__ import annotations

import json
import unittest

from travian.modules import farm_rules as rules
from travian.modules.dead_farm_map import RaidMetrics
from travian.modules.dead_farm_planner import VillageSupply, evaluate_village_unit_option
from travian.modules.farm_send import OASIS_PREEMPT_LEAD_SECONDS, _earliest_oasis_due


class TestT81Fixes(unittest.TestCase):
    def test_straggler_coalesces_with_same_list_main_batch(self) -> None:
        now = 1_800_000_000.0
        # 1 straggler row sent 615s ago (target=now-5, hard=now+35)
        # 2 main rows sent 585s ago (earliest=now+15 <= hard-10=now+25)
        rows = {
            "763": [
                {"list_id": 763, "slot_id": 1, "x": 10, "y": 10, "active": True, "target_name": "Unoccupied oasis"},
                {"list_id": 763, "slot_id": 2, "x": 11, "y": 10, "active": True, "target_name": "Unoccupied oasis"},
                {"list_id": 763, "slot_id": 3, "x": 12, "y": 10, "active": True, "target_name": "Unoccupied oasis"},
            ]
        }
        state = rules.normalize_rules({})
        state["row_sent"] = {
            "763:10:10": now - 615.0,
            "763:11:10": now - 585.0,
            "763:12:10": now - 585.0,
        }
        state["row_target"] = {
            "763:10:10": now - 5.0,
            "763:11:10": now + 35.0,
            "763:12:10": now + 35.0,
        }
        # Held at now (coalescing to now + 15)
        self.assertEqual(rules.schedule_sends(rows, state, now), [])
        self.assertAlmostEqual(rules.next_send_at(rows, state, now), now + 15.0)
        lists = {"763": {"id": 763, "name": "oasis-iron-brick-2", "village_id": 18818}}
        self.assertAlmostEqual(_earliest_oasis_due(lists, rows, state, now), now + 15.0)

        # At now + 15.0, all 3 rows send together as one synchronized batch
        batches = rules.schedule_sends(rows, state, now + 15.0)
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]["slots"]), 3)

    def test_straggler_does_not_breach_hard_deadline_margin(self) -> None:
        now = 1_800_000_000.0
        # Straggler sent 642s ago (hard=now+8), main row sent 585s ago (earliest=now+15 > hard-10)
        rows = {
            "763": [
                {"list_id": 763, "slot_id": 1, "x": 10, "y": 10, "active": True, "target_name": "Unoccupied oasis"},
                {"list_id": 763, "slot_id": 2, "x": 11, "y": 10, "active": True, "target_name": "Unoccupied oasis"},
            ]
        }
        state = rules.normalize_rules({})
        state["row_sent"] = {"763:10:10": now - 642.0, "763:11:10": now - 585.0}
        state["row_target"] = {"763:10:10": now - 20.0, "763:11:10": now + 35.0}
        batches = rules.schedule_sends(rows, state, now)
        self.assertEqual(len(batches), 1)
        self.assertEqual([s["x"] for s in batches[0]["slots"]], [10])

    def test_oasis_preempt_lead_is_tight(self) -> None:
        self.assertLessEqual(OASIS_PREEMPT_LEAD_SECONDS, 12.0)

    def test_full_bag_upsize_uses_floor_when_ceil_dips_below_efficiency_floor(self) -> None:
        # Live case: vid=20185 (-135|-77) from 08 (-140|152, Huns=7) with t6 (carry=80).
        # raw_haul=1703.1 -> ceil=22 has eff=1.046<=1.05, floor=21 has eff=1.081>1.05.
        v08 = VillageSupply(
            village_id=17314,
            name="08",
            x=-140,
            y=152,
            tribe=7,
            available_troops={"t6": 544},
            population=1000,
        )
        target = {
            "village_id": 20185,
            "x": -135,
            "y": -77,
            "tribe_id": 1,
            "population": 100,
            "wall_level": 3,
            "residence_level": 0,
            "resources_json": json.dumps({"wood": 3028, "clay": 3028, "iron": 2876, "crop": 2422, "total": 11354}),
        }
        rm = RaidMetrics(
            village_id=20185,
            window_hours=24.0,
            raid_count=23,
            total_haul=1840,
            avg_haul=80.0,
            avg_fill_ratio=1.0,
            any_red_or_yellow=False,
            last_raid_at=1_800_000_000.0,
            last_raid_haul=80,
            last_raid_capacity=80,
            last_raid_fill_ratio=1.0,
            last_raid_sword="green",
            steady_haul=80.0,
            recent_avg_fill_ratio=1.0,
            recent_full_streak=8,
        )
        opt = evaluate_village_unit_option(target, v08, "t6", raid_metrics=rm, min_efficiency_ratio=1.05)
        self.assertIsNotNone(opt)
        self.assertGreaterEqual(opt.wave_troops, 20)
        self.assertGreater(opt.efficiency_ratio, 1.05)


if __name__ == "__main__":
    unittest.main()
