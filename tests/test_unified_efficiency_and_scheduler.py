"""Tests for unified oasis/dead-farm efficiency ranking, steady-state budget, and oasis_clear scheduling."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian import browser_scheduler as bs
from travian.modules import farm_manager as fm
from travian.modules import farm_tier as ft
from travian.modules import oasis_combat as oc


class TestOasisAnimalRewards(unittest.TestCase):
    def test_per_resource_table_matches_peter_values(self):
        expected = {
            "rat": 40,
            "spider": 40,
            "snake": 40,
            "bat": 40,
            "boar": 80,
            "wolf": 80,
            "bear": 120,
            "croc": 120,
            "tiger": 120,
            "elephant": 120,
        }
        self.assertEqual(oc.ANIMAL_KILL_RESOURCE_PER_TYPE, expected)

    def test_animal_kill_reward_multiplies_by_four_resources(self):
        self.assertEqual(oc.animal_kill_reward({"rat": 1}), 160)
        self.assertEqual(oc.animal_kill_reward({"bat": 2}), 320)
        self.assertEqual(oc.animal_kill_reward({"wolf": 1, "boar": 1}), 640)
        self.assertEqual(oc.animal_kill_reward({"elephant": 1, "crocodile": 1}), 960)

    def test_expected_oasis_kill_reward_prefers_recent_kills(self):
        val = oc.expected_oasis_kill_reward(
            oasis_type="crop",
            recent_kills=[{"rat": 1}, {"bear": 1}],
        )
        self.assertAlmostEqual(val, (160 + 480) / 2.0)


class TestUnifiedVillageBudget(unittest.TestCase):
    def test_high_eff_farm_list_ranks_before_oasis_and_closes_low_oasis(self):
        farm_lists = {
            "100": [{"list_id": "100", "slot_id": "a", "x": 1, "y": 1, "distance": 5, "troops": {"t4": 10}, "active": True}],
            "200": [{"list_id": "200", "slot_id": "b", "x": 2, "y": 2, "distance": 50, "troops": {"t4": 10}, "active": True}],
        }
        oases = [
            {"list_id": "900", "slot_id": "o1", "x": 3, "y": 3, "distance": 6, "troops": {"t4": 10}, "active": True},
            {"list_id": "900", "slot_id": "o2", "x": 4, "y": 4, "distance": 30, "troops": {"t4": 10}, "active": True},
        ]
        # Farm list 100 has highest eff (500), oasis o1 next (200), oasis o2 next (50), farm list 200 lowest (20)
        plan = fm.plan_unified_village_budget(
            farm_lists,
            oases,
            eff_by_list={"100": 500.0, "200": 20.0},
            eff_by_oasis={"900:3:3": 200.0, "900:4:4": 50.0},
            steady_demand_fn=lambda sl: {"t4": int(sl["troops"]["t4"])},
            total_budget={"t4": 22},
            next_round_budget={"t4": 22},
        )
        self.assertEqual(plan["farm_decisions"]["100"], "open")
        self.assertEqual(plan["farm_decisions"]["200"], "close")
        self.assertEqual([s["slot_id"] for s in plan["oasis_keep"]], ["o1"])
        self.assertEqual([s["slot_id"] for s in plan["oasis_close"]], ["o2"])
        self.assertEqual(plan["remaining_steady"]["t4"], 2)

    def test_oasis_closed_when_next_round_home_troops_cannot_cover_it(self):
        # Steady-state total has 100 t4, but only 12 t4 will be home/returning for next Start all.
        oases = [
            {"list_id": "900", "slot_id": "o1", "x": 3, "y": 3, "distance": 5, "troops": {"t4": 10}, "active": True},
            {"list_id": "900", "slot_id": "o2", "x": 4, "y": 4, "distance": 15, "troops": {"t4": 10}, "active": True},
        ]
        plan = fm.plan_unified_village_budget(
            {},
            oases,
            eff_by_list={},
            eff_by_oasis={"900:3:3": 150.0, "900:4:4": 60.0},
            steady_demand_fn=lambda sl: {"t4": 10},
            total_budget={"t4": 100},
            next_round_budget={"t4": 12},
        )
        self.assertEqual([s["slot_id"] for s in plan["oasis_keep"]], ["o1"])
        self.assertEqual([s["slot_id"] for s in plan["oasis_close"]], ["o2"])

    def test_steady_state_waves_in_flight_scales_with_distance(self):
        near = {"distance": 2.0, "troops": {"t6": 5}}
        far = {"distance": 90.0, "troops": {"t6": 5}}
        d_near = fm.row_steady_demand(near, tribe=2, gap_seconds=600.0, world_speed=1.0)
        d_far = fm.row_steady_demand(far, tribe=2, gap_seconds=600.0, world_speed=1.0)
        self.assertGreater(d_far["t6"], d_near["t6"] * 5)

    def test_oasis_row_efficiency_uses_same_scale_as_farm_row_efficiency(self):
        sl_oasis = {"x": 10, "y": 20, "distance": 5.0, "troops": {"t4": 2}}
        sl_farm = {"x": 11, "y": 21, "distance": 5.0, "troops": {"t4": 2}}
        e_oasis = ft.oasis_row_efficiency(
            sl_oasis, tribe=7, oasis_kill_rewards={(10, 20): 320.0},
        )
        e_farm = ft.row_efficiency(
            sl_farm, tribe=7, raid_hauls={(11, 21): 320.0},
        )
        self.assertAlmostEqual(e_oasis, e_farm, places=4)


class TestOasisClearNotBlockedBySuspendedFarmList(unittest.TestCase):
    def test_oasis_clear_runs_while_farm_list_is_suspended(self):
        with tempfile.TemporaryDirectory() as td:
            q = bs.PersistentFairQueue(Path(td) / "sched.sqlite3")
            q.put({"function": "farm_list", "params": {"action": "check"}, "inflight": "automation:farm_list"})
            q.put({"function": "oasis_clear", "params": {"action": "clear"}, "inflight": "automation:oasis_clear"})
            first = q.get(timeout=1.0)
            self.assertEqual(first["function"], "farm_list")
            # Suspend farm_list (simulate time-slice pause)
            q.save_checkpoint(first["_scheduler_id"], {"_suspended": True, "at": "farm_list:ui"})
            q.end_run(first, q.start_run(first, 1.0), "paused", "farm_list:ui")
            # oasis_clear must now be schedulable immediately, NOT locked out!
            nxt = q.get(timeout=1.0)
            self.assertEqual(nxt["function"], "oasis_clear")


if __name__ == "__main__":
    unittest.main()
