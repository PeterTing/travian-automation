"""v2 schedules worst-case oasis clearing and excludes settler rows."""
from __future__ import annotations

import unittest

from travian.v2.clearing_plan import observed_strongest_capacity, size_worst_case_clearing
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, VillageState


class TestOwnedClearing(unittest.TestCase):
    def test_worst_case_uses_strongest_animal_plus_travel_spawn(self):
        v = VillageState(18818, "09-3C", 7, 0, 0, total_troops={"t4": 8000, "t5": 4000, "t6": 4000},
                         artifact_factor=2.0, tournament_level=20)
        meta = {
            "1|1": OasisMeta("1|1", "wood", animals={}),
            "2|2": OasisMeta("2|2", "wood", animals={"bear": 6}),
        }
        caps = observed_strongest_capacity(meta)
        self.assertEqual(caps["wood"], 6)
        wave = size_worst_case_clearing(
            village=v, xy="1|1", distance=40.0, oasis_type="wood",
            row_troops={"t4": 1, "t5": 1, "t6": 1},
            capacity_by_type=caps, observed_here={},
        )
        self.assertEqual(wave.strongest_animal, "bear")
        self.assertEqual(wave.standing_capacity, 6)
        self.assertGreaterEqual(wave.spawn_during_travel, 1)
        self.assertEqual(wave.animals_assumed["bear"], wave.standing_capacity + wave.spawn_during_travel)
        self.assertGreater(wave.troops.get("t4", 0), 0)
        self.assertEqual(wave.row_troops, {"t4": 1, "t5": 1, "t6": 1})
        self.assertTrue(wave.clearing_arrives_before_raid)

    def test_needs_clearing_oasis_is_scheduled_and_reserved(self):
        v = VillageState(18818, "09-3C", 7, 0, 0, total_troops={"t4": 8000, "t5": 4000, "t6": 4000},
                         artifact_factor=2.0, tournament_level=20)
        closed = SlotRecord(18818, 1, "oasis-wood", 1, 4, 4, "4|4", distance=12.0,
                            troops={"t4": 1, "t5": 1, "t6": 1}, active=False, icon=1, is_oasis=True)
        plan = ListOrganizer(mode="same_unit", send_interval_seconds=613.0).organize(
            villages={18818: v}, slots=[closed], targets={},
            oasis_meta={"4|4": OasisMeta("4|4", "wood", animals={"bear": 3})},
            raid_stats={},
        )
        waves = plan.villages[18818].planned_clearing
        self.assertEqual(len(waves), 1)
        self.assertEqual(waves[0].xy, "4|4")
        self.assertTrue(waves[0].reserve_this_cycle)
        self.assertGreaterEqual(plan.villages[18818].clearing_reserve.get("t4", 0), waves[0].troops["t4"])
        self.assertTrue(any(d.op == "send_clearing" and d.xy == "4|4" for d in plan.villages[18818].diffs))
        row = next(r for pl in plan.villages[18818].lists for r in pl.rows if r.xy == "4|4")
        self.assertEqual(row.troops, {"t4": 1, "t5": 1, "t6": 1})
        self.assertFalse(row.active)

    def test_settler_row_is_excluded_and_reported(self):
        v = VillageState(17314, "08", 7, 0, 0, total_troops={"t4": 5000, "t5": 5000, "t6": 5000})
        settler = SlotRecord(17314, 2054, "next target", 1, 173, -95, "173|-95", distance=177.4,
                             troops={"t10": 1}, active=False, icon=1)
        farm = SlotRecord(17314, 2, "dead", 2, 10, 10, "10|10", distance=8.0,
                          troops={"t5": 2}, active=True, icon=1)
        plan = ListOrganizer(mode="same_unit", send_interval_seconds=613.0).organize(
            villages={17314: v}, slots=[settler, farm], targets={}, oasis_meta={}, raid_stats={},
        )
        planned = {r.xy for pl in plan.villages[17314].lists for r in pl.rows}
        self.assertNotIn("173|-95", planned)
        self.assertIn("10|10", planned)
        self.assertEqual(plan.excluded_settler_rows[0]["xy"], "173|-95")
        self.assertFalse(any(d.xy == "173|-95" for d in plan.villages[17314].diffs))


if __name__ == "__main__":
    unittest.main()
