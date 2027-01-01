"""Regression tests for data-driven dead-farm loot, observed-animal clearing,
surplus-only ceasefire clearing, and calibrated oasis respawn profiles.
"""
from __future__ import annotations

import unittest

from travian.sim.game_port_adapter import SimGamePage
from travian.sim.world import SimMovement, SimVillage, TravianSimWorld
from travian.v2.clearing_plan import size_worst_case_clearing
from travian.v2.efficiency import estimate_dead_farm_cycle_loot
from travian.v2.models import RaidStat, SlotRecord, TargetRecord, VillageState


class TestDataDrivenLootAndClearing(unittest.TestCase):
    def test_dead_farm_uses_recent_5_nonfull_median(self):
        sl = SlotRecord(
            village_id=1, list_id=10, list_name="dead", slot_id=1,
            x=10, y=10, xy="10|10", distance=5.0, troops={"t4": 4}, active=True,
        )
        tgt = TargetRecord(xy="10|10", x=10, y=10, pop=400, lootable=5000, cranny=1000)
        # Recent non-full hauls use EWMA (alpha=0.35), smoothly weighting recent values
        rs = RaidStat(
            xy="10|10", n=50, avg_haul=300.0, max_haul=900.0, avg_cap=400.0,
            consecutive_full_bags=0, last_capacity=400.0, last_haul=140.0,
            recent_nonfull_hauls=[120.0, 140.0, 160.0, 180.0, 200.0],
        )
        est = estimate_dead_farm_cycle_loot(sl, tgt, rs, tribe=2)
        self.assertGreater(est, 150.0)
        self.assertLess(est, 200.0)

    def test_dead_farm_full_bag_probes_stepwise_without_arbitrary_pop_formula(self):
        sl = SlotRecord(
            village_id=1, list_id=10, list_name="dead", slot_id=1,
            x=10, y=10, xy="10|10", distance=5.0, troops={"t4": 2}, active=True,
        )
        tgt = TargetRecord(xy="10|10", x=10, y=10, pop=500, lootable=12000, cranny=0)
        rs = RaidStat(
            xy="10|10", n=10, avg_haul=100.0, max_haul=100.0, avg_cap=100.0,
            consecutive_full_bags=2, last_capacity=100.0, last_haul=100.0,
        )
        est = estimate_dead_farm_cycle_loot(sl, tgt, rs, tribe=1)
        # Gentler censored probe (+60% on consecutive full bags, min +50): 100 + 60 = 160
        self.assertAlmostEqual(est, 160.0)

    def test_dead_farm_unraided_uses_scout_net_with_teuton_cranny_dip(self):
        sl = SlotRecord(
            village_id=1, list_id=10, list_name="dead", slot_id=1,
            x=10, y=10, xy="10|10", distance=5.0, troops={"t4": 4}, active=True,
        )
        tgt = TargetRecord(xy="10|10", x=10, y=10, pop=400, lootable=5000, cranny=1000)
        est_roman = estimate_dead_farm_cycle_loot(sl, tgt, None, tribe=1)
        est_teuton = estimate_dead_farm_cycle_loot(sl, tgt, None, tribe=2)
        obs_cycles = 12.0 * (3600.0 / 660.0)
        self.assertAlmostEqual(est_roman, 4000.0 / obs_cycles, places=4)
        self.assertAlmostEqual(est_teuton, 4200.0 / obs_cycles, places=4)
        self.assertGreater(est_teuton, est_roman)

    def test_clearing_sizes_from_observed_animals_plus_travel_spawn_when_fresh(self):
        v = VillageState(
            village_id=1, name="07-1C", tribe=3, x=0, y=0,
            total_troops={"t4": 5000}, home_troops={"t4": 5000},
        )
        fresh_plan = size_worst_case_clearing(
            village=v, xy="5|0", distance=5.0, oasis_type="crop50",
            row_troops={"t4": 1, "t6": 1},
            capacity_by_type={"crop50": 15},
            observed_here={"rat": 2},
            observed_age_hours=0.1,
        )
        stale_plan = size_worst_case_clearing(
            village=v, xy="5|0", distance=5.0, oasis_type="crop50",
            row_troops={"t4": 1, "t6": 1},
            capacity_by_type={"crop50": 15},
            observed_here={"rat": 2},
            observed_age_hours=5.0,
        )
        self.assertFalse(fresh_plan.used_fallback)
        self.assertTrue(stale_plan.used_fallback)
        # Fresh observation uses actual 2 rats + travel-time spawn, NOT 15-elephant cap!
        self.assertLess(fresh_plan.troops["t4"], stale_plan.troops["t4"])

    def test_clearing_inflight_populated_in_sim_adapter(self):
        w = TravianSimWorld(seed=1)
        w.villages[100] = SimVillage(
            village_id=100, name="TestV", tribe=3, x=0, y=0,
            total_troops={"t4": 500}, home_troops={"t4": 300},
        )
        w.movements.append(
            SimMovement(
                movement_id=1, kind="clearing", source_vid=100, target_xy="5|5",
                troops={"t4": 200}, sent_at=0.0, arrives_at=100.0, returns_at=200.0,
            )
        )
        page = SimGamePage(w)
        vs = page.fetch_live_villages()
        self.assertEqual(vs[100].clearing_inflight, {"t4": 200})

    def test_sim_world_respawn_profiles_fast_outpaces_slow(self):
        from travian.sim.world import SimOasis
        w_slow = TravianSimWorld(seed=42, respawn_profile="slow")
        w_fast = TravianSimWorld(seed=42, respawn_profile="fast")
        for w in (w_slow, w_fast):
            for i in range(20):
                w.add_oasis(SimOasis(x=i, y=0, oasis_type="wood_crop"))
            w.simulate_ceasefire_respawn(hours=4.0)
            for o in w.oases.values():
                o.animals.clear()
        for _ in range(36):
            w_slow.advance(660.0)
            w_fast.advance(660.0)
        tot_slow = sum(sum(o.animals.values()) for o in w_slow.oases.values())
        tot_fast = sum(sum(o.animals.values()) for o in w_fast.oases.values())
        self.assertGreater(tot_slow, 0)
        self.assertGreater(tot_fast, tot_slow)


if __name__ == "__main__":
    unittest.main()
