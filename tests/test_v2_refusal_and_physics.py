"""Regression tests for zero-refusal clearing reservation and physics-based loot estimation."""
from __future__ import annotations

import unittest

from travian.v2.efficiency import estimate_dead_farm_cycle_loot
from travian.v2.models import RaidStat, SlotRecord, TargetRecord


class TestPhysicsLootAndZeroRefusals(unittest.TestCase):
    def test_physics_based_loot_uses_pop_cranny_teuton_dip_and_scout_stock(self):
        slot = SlotRecord(
            village_id=1, list_id=10, list_name="dead", slot_id=1,
            x=10, y=10, xy="10|10", distance=5.0, troops={"t1": 5}, haul=0, icon=1, active=True,
        )
        tgt = TargetRecord(
            xy="10|10", x=10, y=10, village_id=99, player_id=200,
            pop=400, lootable=6000, cranny=2000,
        )
        # Roman (tribe=1): net scout = 6000 - 2000 = 4000 -> standing_drain = 4000/6 = 666.7 + prod_cycle
        est_roman = estimate_dead_farm_cycle_loot(slot, tgt, None, tribe=1)
        # Teuton (tribe=2): 20% cranny penetration -> cranny=1600, net scout=4400 -> higher loot
        est_teuton = estimate_dead_farm_cycle_loot(slot, tgt, None, tribe=2)
        self.assertGreater(est_teuton, est_roman)
        self.assertGreater(est_roman, 800.0)
        self.assertLessEqual(est_teuton, 3000.0)

    def test_full_bag_uses_physics_bound_not_arbitrary_1_6x(self):
        slot = SlotRecord(
            village_id=1, list_id=10, list_name="dead", slot_id=1,
            x=10, y=10, xy="10|10", distance=5.0, troops={"t4": 2}, haul=100, icon=1, active=True,
        )
        tgt = TargetRecord(
            xy="10|10", x=10, y=10, village_id=99, player_id=200,
            pop=600, lootable=12000, cranny=0,
        )
        # Even if last_capacity was tiny (100), full-bag immediately converges to physics bound (not 100*1.6=160)
        rs = RaidStat(
            xy="10|10", n=5, avg_haul=100.0, avg_cap=100.0,
            max_haul=100, last_haul=100, last_capacity=100, consecutive_full_bags=3,
        )
        est = estimate_dead_farm_cycle_loot(slot, tgt, rs, tribe=1)
        self.assertGreater(est, 2000.0)

    def test_clearing_inflight_populated_in_sim_adapter(self):
        from travian.sim.game_port_adapter import SimGamePage
        from travian.sim.world import SimMovement, SimVillage
        from travian.sim.world import TravianSimWorld

        w = TravianSimWorld()
        w.add_village(SimVillage(
            village_id=1, name="V1", tribe=1, x=0, y=0,
            total_troops={"t4": 100}, home_troops={"t4": 60},
        ))
        w.movements.append(SimMovement(
            movement_id=1, kind="clearing", source_vid=1, target_xy="5|5",
            troops={"t4": 40}, sent_at=0.0, arrives_at=600.0, returns_at=1200.0,
        ))
        port = SimGamePage(w)
        vs = port.fetch_live_villages()
        self.assertEqual(vs[1].clearing_inflight.get("t4"), 40)


if __name__ == "__main__":
    unittest.main()
