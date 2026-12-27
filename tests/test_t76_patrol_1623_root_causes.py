import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_catapult import plan_catapult_demolitions
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import VillageSupply, estimate_raw_haul
from travian.modules.dead_farm_scout import STATE_SCOUTED_READY
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan

SERVER = "https://rog.x1.asia.travian.com"


class TestT76Patrol1623RootCauses(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self, vid: int, x: int, y: int, **updates) -> None:
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid, x=x, y=y, tribe_id=5,
                village_name=f"Target {x}|{y}",
                player_id=2, player_name="DeadGuy",
                alliance_id=None, alliance_name="",
                population=200, inactive_days=5, distance=10.0,
            ),
            pending_list_name="auto-dead-waiting",
            now=100.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    def test_full_bag_upsize_uses_last_haul_and_scales_toward_scouted_loot(self) -> None:
        # Mirrors 143|-98: steady=80, last=80/80, streak=6, scouted total=44912 -> steps up to 320 (4x cap).
        t1 = {"village_id": 15845, "resources_json": json.dumps({"total": 44912})}
        m1 = RaidMetrics(
            village_id=15845, window_hours=24.0, raid_count=32, total_haul=3145,
            avg_haul=98.3, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=2000.0, last_raid_haul=80, last_raid_capacity=80,
            last_raid_fill_ratio=1.0, last_raid_sword="green",
            steady_haul=80.0, recent_avg_fill_ratio=1.0, recent_full_streak=6,
        )
        est1, src1 = estimate_raw_haul(t1, m1)
        self.assertEqual(src1, "raid_history_full_upsize")
        self.assertAlmostEqual(est1, 2400.0, places=1)

        # Mirrors 166|-80: steady lagged at 120 while last raid jumped to 240/240 -> scales to 2400.
        t2 = {"village_id": 16466, "resources_json": json.dumps({"total": 25200})}
        m2 = RaidMetrics(
            village_id=16466, window_hours=24.0, raid_count=33, total_haul=5534,
            avg_haul=167.7, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=2000.0, last_raid_haul=240, last_raid_capacity=240,
            last_raid_fill_ratio=1.0, last_raid_sword="green",
            steady_haul=120.0, recent_avg_fill_ratio=1.0, recent_full_streak=10,
        )
        est2, src2 = estimate_raw_haul(t2, m2)
        self.assertEqual(src2, "raid_history_full_upsize")
        self.assertAlmostEqual(est2, 2400.0, places=1)

        # Mirrors -67|-97: steady=100, last=210/210, streak=1, total=964 -> scales above 210 to 482.
        t3 = {"village_id": 18585, "resources_json": json.dumps({"total": 964})}
        m3 = RaidMetrics(
            village_id=18585, window_hours=24.0, raid_count=33, total_haul=3220,
            avg_haul=97.6, avg_fill_ratio=0.87, any_red_or_yellow=False,
            last_raid_at=2000.0, last_raid_haul=210, last_raid_capacity=210,
            last_raid_fill_ratio=1.0, last_raid_sword="green",
            steady_haul=100.0, recent_avg_fill_ratio=0.8749, recent_full_streak=1,
        )
        est3, src3 = estimate_raw_haul(t3, m3)
        self.assertEqual(src3, "raid_history_full_upsize")
        self.assertGreater(est3, 400.0)

    def test_manual_opt_reopens_zero_haul_row_after_newer_lootable_scout_or_demolition(self) -> None:
        # Mirrors 136|105: last zero-haul raid at t=1000, fresh scout with lootable=15 at t=2000.
        self._seed(
            19589, 136, 105,
            state=STATE_SCOUTED_READY, wall_level=1, residence_level=0, palace_level=0,
            command_center_level=0, has_defenders=0, last_scout_at=2000.0,
            resources_json=json.dumps({"wood": 133, "clay": 87, "iron": 87, "crop": 355, "cranny": 340, "lootable": 15}),
        )
        for i in range(4):
            self.store.record_raid(
                SERVER, village_id=19589, farm_list_name="dead", source_village_id=16572,
                sent_troops={"t5": 1}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=100, sword_color="green", raided_at=900.0 + i * 25.0,
            )
        # Mirrors 65|122: last raid t=1000, completed wall demolition at t=2500.
        self._seed(
            17347, 65, 122,
            state=STATE_SCOUTED_READY, wall_level=0, residence_level=0, palace_level=0,
            command_center_level=0, has_defenders=0, last_scout_at=950.0,
            resources_json=json.dumps({"wood": 332, "clay": 431, "iron": 810, "crop": 931, "cranny": 920, "lootable": 11}),
        )
        self.store.record_raid(
            SERVER, village_id=17347, farm_list_name="dead-tt", source_village_id=18059,
            sent_troops={"t4": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
            carry_capacity=172, sword_color="green", raided_at=1000.0,
        )
        lists = [
            {"id": 1743, "name": "dead", "village_id": 16572, "village": "10-Roman-3C"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 1743, "slot_id": 1, "target_id": 19589, "target_name": "Target 136|105", "x": 136, "y": 105,
                "active": False, "running": 0, "icon": "1", "last_raid_haul": 0,
                "raid_at": 975.0, "troops": {"t5": 1},
            },
            {
                "list_id": 2056, "slot_id": 2, "target_id": 17347, "target_name": "Target 65|122", "x": 65, "y": 122,
                "active": False, "running": 0, "icon": "1", "last_raid_haul": 0,
                "raid_at": 1000.0, "troops": {"t4": 2},
            },
        ]
        targets = {(int(t["x"]), int(t["y"])): t for t in self.store.list_targets(SERVER)}
        metrics = {
            19589: self.store.get_raid_metrics(SERVER, 19589, window_hours=24.0, now=3000.0),
            17347: self.store.get_raid_metrics(SERVER, 17347, window_hours=24.0, now=3000.0),
        }
        plan = build_manual_optimization_plan(
            lists, slots,
            village_tribes={16572: 1, 18059: 3},
            village_surplus_budgets={16572: {"t5": 500}, 18059: {"t4": 500}},
            village_coords={16572: (100, 100), 18059: (60, 120)},
            village_pops={16572: 1000, 18059: 1000},
            target_by_coord=targets,
            raid_metrics_by_vid=metrics,
            catapult_completed_at_by_vid={17347: 2500.0},
            store=self.store,
            server=SERVER,
        )
        reopened = {(a.x, a.y): a.reason for a in plan.actions if a.action == "activate"}
        self.assertEqual(reopened.get((136, 105)), "surplus_reopen")
        self.assertEqual(reopened.get((65, 122)), "surplus_reopen")

    def test_catapult_plan_prioritizes_waiting_targets_over_non_waiting(self) -> None:
        v = VillageSupply(
            village_id=18256, name="11-Teuton-2C", x=0, y=0, tribe=2,
            available_troops={"t8": 200, "t6": 500, "t1": 500},
            population=500,
        )
        t_active_low = {
            "village_id": 1, "x": 5, "y": 5, "village_name": "Active Lv1",
            "state": STATE_SCOUTED_READY, "slot_active": 1, "farm_list_name": "auto-dead-probe",
            "has_defenders": 0, "residence_level": 1, "palace_level": 0,
            "command_center_level": 0, "wall_level": 0, "population": 100,
            "resources_json": json.dumps({"wood": 500, "clay": 500, "iron": 500, "crop": 500, "cranny": 0}),
            "_defense_scout_at": 1000.0,
        }
        t_waiting_high = {
            "village_id": 2, "x": 21, "y": 104, "village_name": "Waiting Lv6",
            "state": STATE_SCOUTED_READY, "slot_active": 0, "farm_list_name": "auto-dead-waiting",
            "has_defenders": 0, "residence_level": 6, "palace_level": 0,
            "command_center_level": 0, "wall_level": 1, "population": 200,
            "resources_json": json.dumps({"wood": 500, "clay": 500, "iron": 500, "crop": 500, "cranny": 0}),
            "_defense_scout_at": 1000.0,
        }
        plans = plan_catapult_demolitions(
            [t_active_low, t_waiting_high], [v],
            max_distance=200.0, max_per_cycle=1, now=1000.0,
            require_fresh_intel=True, require_cranny_intel=True,
        )
        self.assertEqual(len(plans), 1)
        self.assertEqual((plans[0].target_x, plans[0].target_y), (21, 104))

    def test_cross_village_waiting_transfer_prioritized_before_absent_adds(self) -> None:
        from travian.automations.dead_farm import _order_sync_actions_fairly
        from travian.modules.dead_farm_sync import TieredSlotAction

        actions = [
            TieredSlotAction("add", 101, 19, 41, None, "auto-dead-probe", "t1", 2, True, 0.33, "probe"),
            TieredSlotAction("add", 102, 47, 104, None, "auto-dead-probe", "t1", 2, True, 2.92, "probe"),
        ]
        ordered = _order_sync_actions_fairly(
            actions,
            live_slots_here={},
            absent_vids={101},
            waiting_transfer_coords={(47, 104)},
            reserved_add_move=10,
        )
        self.assertEqual([a.village_id for a in ordered], [102, 101])

    def test_cranny_hold_rescout_uses_resources_only_when_wall_known_and_no_defenders(self) -> None:
        from travian.modules.dead_farm_scout import (
            SCOUT_MODE_RESOURCES,
            STATE_SCOUT_FAILED_INACTIVE,
            plan_next_scouts,
        )

        self._seed(
            16824, 33, 47,
            state=STATE_SCOUT_FAILED_INACTIVE,
            wall_level=1, residence_level=None, palace_level=None, command_center_level=None,
            has_defenders=0,
            fail_reason="zero_haul_cranny:500",
            next_scout_after=500.0,
        )
        acts = plan_next_scouts(self.store, SERVER, now=1000.0, limit=10)
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].mode, SCOUT_MODE_RESOURCES)


if __name__ == "__main__":
    unittest.main()
