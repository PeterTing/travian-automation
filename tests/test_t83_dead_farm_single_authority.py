import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    DeadFarmOption,
    PerVillagePlan,
    VillageSupply,
    estimate_raw_haul,
    rebalance_surplus_blocked_allocations,
)
from travian.modules.dead_farm_sync import build_tiered_sync_plan
from travian.modules.farm_disposition import resolve_lingering_inactive


class T83DeadFarmSingleAuthorityTests(unittest.TestCase):
    def test_estimate_raw_haul_honors_positive_latest_green_raid_when_median_zero(self):
        target = {
            "village_id": 10668,
            "x": -124,
            "y": 76,
            "last_scout_at": 1000.0,
            "resources_json": json.dumps({"wood": 2406, "clay": 481, "iron": 588, "crop": 12665, "cranny": 3280, "lootable": 9385}),
        }
        metrics = RaidMetrics(
            village_id=10668,
            window_hours=24.0,
            raid_count=21,
            total_haul=2520,
            avg_haul=120.0,
            avg_fill_ratio=0.1,
            any_red_or_yellow=False,
            last_raid_at=2000.0,
            last_raid_haul=230,
            last_raid_capacity=1800,
            last_raid_fill_ratio=230 / 1800,
            last_raid_sword="green",
            steady_haul=0.0,
        )
        haul, src = estimate_raw_haul(target, metrics, min_history_raids=3)
        self.assertEqual(src, "raid_history_latest_positive")
        self.assertAlmostEqual(haul, 230.0)

    def test_rebalance_keeps_active_holder_before_src_in_unprof_rescue(self):
        v_src = VillageSupply(17314, "08", -140, 152, 3, {"t1": 12000})
        v_holder = VillageSupply(18268, "02", 185, 110, 3, {"t4": 2000})
        target = {
            "village_id": 7236,
            "x": -131,
            "y": -86,
            "state": "scouted_ready",
            "tribe_id": 1,
            "population": 120,
            "wall_level": 0,
            "residence_level": 0,
            "palace_level": 0,
            "command_center_level": 0,
            "resources_json": json.dumps({"wood": 2000, "clay": 2000, "iron": 2000, "crop": 2000, "cranny": 0, "lootable": 8000}),
        }
        plans = {
            17314: PerVillagePlan(
                source_village_id=17314, source_village_name="08",
                scout_village_id=None, scout_village_name=None,
                probe_allocations=[], tiered_allocations=[],
                unprofitable_village_ids=[7236], skipped_no_troops_ids=[], remaining_surplus={},
            ),
            18268: PerVillagePlan(
                source_village_id=18268, source_village_name="02",
                scout_village_id=None, scout_village_name=None,
                probe_allocations=[], tiered_allocations=[],
                unprofitable_village_ids=[], skipped_no_troops_ids=[], remaining_surplus={},
            ),
        }
        out, _moves = rebalance_surplus_blocked_allocations(
            plans,
            [v_src, v_holder],
            {7236: target},
            budgets={17314: {"t1": 12000}, 18268: {"t4": 2000}},
            current_active={17314: {7236: False}, 18268: {7236: True}},
            holders={7236: 18268},
        )
        self.assertEqual([o.target_village_id for o in out[18268].probe_allocations], [7236])
        self.assertEqual(out[17314].probe_allocations, [])
        self.assertEqual(out[17314].unprofitable_village_ids, [])

    def test_sync_hysteresis_skips_cosmetic_tweak_but_applies_full_bag_upsize(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            server = "https://rog.x1.asia.travian.com"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "INSERT INTO dead_farm_targets (server, village_id, x, y, tribe_id, village_name, player_id, player_name, population, inactive_days, state, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (server, 1, 10, 10, 1, "V1", 1, "P1", 50, 5, "scouted_ready", 1000.0),
                )
                conn.execute(
                    "INSERT INTO dead_farm_targets (server, village_id, x, y, tribe_id, village_name, player_id, player_name, population, inactive_days, state, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (server, 2, 11, 11, 1, "V2", 2, "P2", 50, 5, "scouted_ready", 1000.0),
                )
            opt_cosmetic = DeadFarmOption(
                target_village_id=1, target_x=10, target_y=10, source_village_id=17314, source_village_name="08",
                tribe=3, unit="t1", category="infantry", n_min=2, wave_troops=11, waves_in_flight=2,
                committed_troops=22, distance=10.0, round_trip_hr=2.0, tied_up_crop=10.0, expected_haul=400.0,
                haul_source="raid_history_steady", efficiency_ratio=5.0, net_resources_per_hr=195.0,
                marginal_yield_per_troop_hr=8.8, off_loss_rate=0.0,
            )
            opt_upsize = DeadFarmOption(
                target_village_id=2, target_x=11, target_y=11, source_village_id=17314, source_village_name="08",
                tribe=3, unit="t6", category="cavalry", n_min=1, wave_troops=2, waves_in_flight=2,
                committed_troops=4, distance=10.0, round_trip_hr=2.0, tied_up_crop=10.0, expected_haul=160.0,
                haul_source="raid_history_full_upsize", efficiency_ratio=5.0, net_resources_per_hr=75.0,
                marginal_yield_per_troop_hr=18.7, off_loss_rate=0.0,
            )
            plan = build_tiered_sync_plan(
                store,
                server,
                allocations=[opt_cosmetic, opt_upsize],
                existing_list_names={"auto-dead-1-10"},
                existing_slots_by_vid={
                    1: {"list_name": "auto-dead-1-10", "active": True, "unit": "t1", "troops": 10},
                    2: {"list_name": "auto-dead-1-10", "active": True, "unit": "t6", "troops": 1},
                },
                trust_live_slots=True,
                troop_hysteresis_ratio=0.25,
            )
            by_vid = {a.village_id: a for a in plan.actions}
            self.assertEqual(by_vid[1].action, "noop")
            self.assertEqual(by_vid[2].action, "update_troops")
            self.assertEqual(by_vid[2].troops, 2)

    def test_resolve_lingering_inactive_reopens_scouted_ready_demolished_lootable(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            DeadFarmStore(db_path)
            server = "https://rog.x1.asia.travian.com"
            decisions = [{
                "list_id": 2238,
                "list_name": "auto-dead-1-10",
                "slot_id": 111,
                "x": -63,
                "y": 66,
                "target_id": 9999,
                "active": False,
                "disposition": "standby",
                "reason": "dead_farm_candidate",
                "detail": "",
                "slot": {"x": -63, "y": 66, "target_id": 9999, "icon": "green"},
            }]
            ctx = {
                "targets": {
                    9999: {
                        "village_id": 9999,
                        "state": "scouted_ready",
                        "has_defenders": 0,
                        "fail_reason": None,
                        "residence_level": 0,
                        "palace_level": 0,
                        "wall_level": 0,
                        "resources_json": json.dumps({"wood": 5521, "clay": 100, "iron": 100, "crop": 100, "cranny": 5520, "lootable": 1}),
                    }
                },
                "targets_xy": {},
                "cata_demolished": set(),
            }
            out = resolve_lingering_inactive(decisions, [], {}, ctx, db_path, server)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["disposition"], "reopen")
            self.assertEqual(out[0]["reason"], "demolished_ready_reopen")



    def test_rebalance_switches_active_full_bag_to_same_village_idle_unit_when_planned_unit_lacks_surplus(self):
        # Village 08 (Gaul, tribe 3) has t4 reserved for oases (surplus=8), but 12,000 idle t1 & 600 idle t6.
        # Active full-bag target planned t4=300 must switch in-place on 08 to t1/t6 that has surplus.
        v08 = VillageSupply(17314, "08", -140, 152, 3, {"t1": 12000, "t4": 500, "t6": 600})
        target = {
            "village_id": 18271,
            "x": -122,
            "y": -148,
            "state": "scouted_ready",
            "tribe_id": 1,
            "population": 300,
            "wall_level": 0,
            "residence_level": 0,
            "palace_level": 0,
            "command_center_level": 0,
            "resources_json": json.dumps({"wood": 50000, "clay": 50000, "iron": 50000, "crop": 50000, "cranny": 0, "lootable": 200000}),
        }
        metrics = RaidMetrics(
            village_id=18271, window_hours=24.0, raid_count=12, total_haul=90000,
            avg_haul=7500.0, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=2000.0, last_raid_haul=7500, last_raid_capacity=7500,
            last_raid_fill_ratio=1.0, last_raid_sword="green",
            steady_haul=7500.0, recent_avg_fill_ratio=1.0, recent_full_streak=10,
        )
        blocked_opt = DeadFarmOption(
            target_village_id=18271, target_x=-122, target_y=-148,
            source_village_id=17314, source_village_name="08", tribe=3,
            unit="t4", category="cavalry", n_min=1, wave_troops=300, waves_in_flight=4,
            committed_troops=1200, distance=102.0, round_trip_hr=6.0, tied_up_crop=100.0,
            expected_haul=22500.0, haul_source="raid_history_full_upsize",
            efficiency_ratio=3.0, net_resources_per_hr=3000.0,
            marginal_yield_per_troop_hr=2.5, off_loss_rate=0.0,
        )
        plans = {
            17314: PerVillagePlan(
                source_village_id=17314, source_village_name="08",
                scout_village_id=None, scout_village_name=None,
                probe_allocations=[], tiered_allocations=[blocked_opt],
                unprofitable_village_ids=[], skipped_no_troops_ids=[], remaining_surplus={},
            ),
        }
        out, _moves = rebalance_surplus_blocked_allocations(
            plans,
            [v08],
            {18271: target},
            budgets={17314: {"t1": 12000, "t4": 8, "t6": 600}},
            current_active={17314: {18271: True}},
            holders={18271: 17314},
            oasis_units_by_village={17314: {"t4", "t6"}},
            raid_metrics_by_vid={18271: metrics},
        )
        opts = out[17314].tiered_allocations
        self.assertEqual(len(opts), 1)
        self.assertIn(opts[0].unit, ("t1", "t6"))
        self.assertNotEqual(opts[0].unit, "t4")
        self.assertGreater(opts[0].wave_troops, 0)



    def test_prioritize_tiered_actions_orders_safety_full_upsize_and_add_before_routine_updates(self):
        from travian.modules.dead_farm_sync import TieredSlotAction, prioritize_tiered_actions
        actions = [
            TieredSlotAction("update_troops", 1, 1, 1, "auto-dead-1-10", "auto-dead-1-10", "t6", 5, True, 2.0, "tier_assigned:auto-dead-1-10"),
            TieredSlotAction("add", 2, 2, 2, None, "auto-dead-1-10", "t6", 5, True, 2.0, "tier_assigned:auto-dead-1-10"),
            TieredSlotAction("update_troops", 3, 3, 3, "auto-dead-1-10", "auto-dead-1-10", "t6", 15, True, 2.0, "tier_assigned:auto-dead-1-10|full_upsize"),
            TieredSlotAction("deactivate", 4, 4, 4, "auto-dead-1-10", "auto-dead-1-10", "t6", 5, False, 0.0, "zero_haul"),
        ]
        ordered_vids = [a.village_id for a in prioritize_tiered_actions(actions)]
        self.assertEqual(ordered_vids, [4, 3, 2, 1])


if __name__ == "__main__":
    unittest.main()
