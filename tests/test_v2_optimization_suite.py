"""Unit tests for pre-war simulation optimizations (Areas 1, 2, 3)."""
from __future__ import annotations

import unittest

from travian.v2.demolisher import Demolisher
from travian.v2.efficiency import (
    estimate_dead_farm_cycle_loot,
    estimate_oasis_cycle_reward,
    update_oasis_ewma,
    update_oasis_loss_cost,
)
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.observation import ObservationTracker
from travian.v2.rules import troop_replacement_cost
from travian.v2.scouter import DiscoveryScouter, assign_target_village
from travian.v2.write_gateway import WriteGateway


class TestArea1EfficiencyOptimization(unittest.TestCase):
    def test_troop_replacement_cost_exact_manual_values(self):
        # Roman t3=600, t5=1410; Hun t4=895, t6=1760
        self.assertEqual(troop_replacement_cost(1, {"t3": 2, "t5": 1}), 2610)
        self.assertEqual(troop_replacement_cost(7, {"t4": 1, "t6": 1}), 2655)
        self.assertEqual(troop_replacement_cost(2, {}), 0)

    def test_dead_farm_ewma_tracks_trend_and_gentle_full_bag_probe(self):
        sl = SlotRecord(
            village_id=1, list_id=1, list_name="dead", slot_id=1,
            x=1, y=1, xy="1|1", distance=5.0, troops={"t4": 2}, active=True,
        )
        # Rising trend: EWMA should be higher than simple median of first few
        rs_rise = RaidStat(
            xy="1|1", n=10, avg_haul=100.0, max_haul=300.0, avg_cap=400.0,
            consecutive_full_bags=0, last_capacity=400.0, last_haul=300.0,
            recent_nonfull_hauls=[50.0, 50.0, 50.0, 200.0, 250.0, 300.0],
        )
        est_rise = estimate_dead_farm_cycle_loot(sl, None, rs_rise, tribe=7)
        self.assertGreater(est_rise, 180.0)

        # First full bag: +40% (100 -> 140), second full bag: +60% (100 -> 160)
        rs_fb1 = RaidStat(
            xy="1|1", n=10, avg_haul=100.0, max_haul=100.0, avg_cap=100.0,
            consecutive_full_bags=1, last_capacity=100.0, last_haul=100.0,
        )
        self.assertAlmostEqual(estimate_dead_farm_cycle_loot(sl, None, rs_fb1, tribe=7), 150.0)  # min +50

        rs_fb2 = RaidStat(
            xy="1|1", n=10, avg_haul=200.0, max_haul=200.0, avg_cap=200.0,
            consecutive_full_bags=2, last_capacity=200.0, last_haul=200.0,
        )
        self.assertAlmostEqual(estimate_dead_farm_cycle_loot(sl, None, rs_fb2, tribe=7), 320.0)  # +60%

    def test_oasis_amortized_loss_cost_reduces_rank_without_zeroing(self):
        om = OasisMeta(xy="10|10", oasis_type="crop50")
        for _ in range(6):
            update_oasis_ewma(om, 120.0)
        gross = estimate_oasis_cycle_reward("10|10", {"10|10": om})
        self.assertAlmostEqual(gross, 120.0)

        # One respawn loss (3705 res) amortized over 36 cycles (~102.9/cycle) lowers reward without zeroing
        update_oasis_loss_cost(om, 3705.0)
        net_after_one = estimate_oasis_cycle_reward("10|10", {"10|10": om})
        self.assertLess(net_after_one, gross)
        self.assertGreaterEqual(net_after_one, gross * 0.10)


class _StubPage:
    def send_scout(self, *a, **kw): return True
    def send_demolish(self, *a, **kw): return True

class TestArea2PipelineOptimization(unittest.TestCase):
    def test_assign_target_village_respects_strict_max_distance_and_prefers_fast_surplus(self):
        v_slow = VillageState(
            village_id=1, name="slow", tribe=1, x=0, y=0,
            total_troops={"t1": 1000}, home_troops={"t1": 1000},
        )
        v_fast = VillageState(
            village_id=2, name="fast", tribe=7, x=2, y=0,
            total_troops={"t4": 30000}, home_troops={"t4": 30000}, artifact_factor=2.0,
        )
        chosen = assign_target_village("10|0", {1: v_slow, 2: v_fast}, max_distance=100.0)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.village_id, 2)

        # Strictly outside max_distance -> None (never relaxes max_distance)
        too_far = assign_target_village("150|0", {1: v_slow, 2: v_fast}, max_distance=100.0)
        self.assertIsNone(too_far)

    def test_scouter_and_demolisher_batch_prioritize_value_over_distance(self):
        gw = WriteGateway(page=_StubPage())
        sc = DiscoveryScouter(gw)
        dm = Demolisher(gw)
        v = VillageState(
            village_id=1, name="07-1C", tribe=3, x=0, y=0,
            total_troops={"t3": 100, "t7": 200, "t8": 200},
            home_troops={"t3": 100, "t7": 200, "t8": 200},
        )
        t_low = TargetRecord(xy="50|0", x=50, y=0, pop=50, lootable=500, has_def=0, wall=5)
        t_high = TargetRecord(xy="5|0", x=5, y=0, pop=500, lootable=15000, has_def=0, wall=5)
        t_koala = TargetRecord(xy="3|0", x=3, y=0, pop=900, lootable=50000, alliance_name="KOALA", has_def=0, wall=5)

        sc_out = sc.dispatch_batch_two_waves(source_village=v, targets=[t_low, t_high], now=1000.0, max_parallel=1)
        self.assertEqual({x[0] for x in sc_out}, {"5|0"})
        self.assertEqual({x[1] for x in sc_out}, {"resources", "defense"})

        dm_out = dm.plan_batch(source_village=v, targets=[t_low, t_koala, t_high], max_parallel=1)
        # KOALA skipped, high-value target dispatched, low-value not reached because max_parallel=1
        actions = {p.xy: p.action for p in dm_out}
        self.assertEqual(actions["3|0"], "skip_koala")
        self.assertEqual(actions["5|0"], "send_demolish")
        self.assertNotIn("50|0", actions)

    def test_observation_default_early_graduation_and_24h_fallback(self):
        obs = ObservationTracker()
        obs.admit_dead_farm(xy="1|1", village_id=1, now=0.0)
        for _ in range(5):
            obs.record_raid(xy="1|1", haul=100.0, carry_cap=300.0, troop_count=4)
        self.assertFalse(obs.is_ready_to_classify("1|1", now=6 * 3600.0))
        obs.record_raid(xy="1|1", haul=100.0, carry_cap=300.0, troop_count=4)
        self.assertFalse(obs.is_ready_to_classify("1|1", now=6 * 3600.0 - 1))
        self.assertTrue(obs.is_ready_to_classify("1|1", now=6 * 3600.0))

        # Full bags and raids with unknown capacity do not qualify for early graduation.
        obs.admit_dead_farm(xy="2|2", village_id=1, now=0.0)
        for _ in range(5):
            obs.record_raid(xy="2|2", haul=100.0, carry_cap=300.0, troop_count=4)
        for _ in range(3):
            obs.record_raid(xy="2|2", haul=300.0, carry_cap=300.0, troop_count=4)
            obs.record_raid(xy="2|2", haul=0.0, carry_cap=0.0, troop_count=4)
        self.assertFalse(obs.is_ready_to_classify("2|2", now=23.9 * 3600.0))
        self.assertTrue(obs.is_ready_to_classify("2|2", now=24 * 3600.0))


class TestArea3TroopOptimization(unittest.TestCase):
    def test_surplus_headroom_and_overflow_mode_respect_floor_and_reserve(self):
        v = VillageState(
            village_id=1, name="08-3C", tribe=7, x=0, y=0,
            # t1 exhausted (only 2), t4 abundant (10,000)
            total_troops={"t1": 2, "t4": 10000},
            home_troops={"t1": 2, "t4": 10000},
        )
        slots = [
            SlotRecord(
                village_id=1, list_id=1, list_name="dead", slot_id=i,
                x=5 + i, y=0, xy=f"{5+i}|0", distance=float(5 + i),
                troops={"t1": 2}, active=True,
            )
            for i in range(4)
        ]
        rstats = {
            sl.xy: RaidStat(
                xy=sl.xy, n=10, avg_haul=300.0, max_haul=400.0, avg_cap=500.0,
                consecutive_full_bags=0, last_capacity=500.0, last_haul=300.0,
                recent_nonfull_hauls=[300.0] * 5,
            )
            for sl in slots
        }
        # In same_unit, only at most 1 row can open (t1=2 is exhausted)
        plan_same = ListOrganizer(mode="same_unit").organize(
            villages={1: v}, slots=slots, targets={}, oasis_meta={}, raid_stats=rstats
        )
        open_same = sum(1 for pl in plan_same.villages[1].lists for r in pl.rows if r.active)

        # In overflow mode, remaining rows spill into abundant t4 and get 2x surplus headroom!
        plan_over = ListOrganizer(mode="overflow").organize(
            villages={1: v}, slots=slots, targets={}, oasis_meta={}, raid_stats=rstats
        )
        open_over = sum(1 for pl in plan_over.villages[1].lists for r in pl.rows if r.active)
        self.assertGreater(open_over, open_same)
        self.assertEqual(open_over, 4)
        # Surplus headroom upsized t4 rows beyond bare 1x (300/105=3) toward 2x (600/105=6)
        t4_rows = [r for pl in plan_over.villages[1].lists for r in pl.rows if r.active and "t4" in r.troops]
        self.assertTrue(all(r.troops["t4"] >= 5 for r in t4_rows))


if __name__ == "__main__":
    unittest.main()
