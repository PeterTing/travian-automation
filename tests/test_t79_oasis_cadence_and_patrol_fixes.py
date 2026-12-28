"""Regression tests for T-79: oasis cadence/preemption, fresh-scout graduation, full-bag upsize, and observation scouting."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import estimate_raw_haul
from travian.modules.farm_send import _earliest_oasis_due
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import run_observation_scouts

SERVER = "https://rog.x1.asia.travian.com"
STATE_SCOUT_DEF_QUEUED = "scout_def_queued"
STATE_SCOUT_FAILED_INACTIVE = "scout_failed_inactive"


class TestT79RootCauseFixes(unittest.TestCase):
    def test_earliest_oasis_due_picks_minimum_open_oasis_target(self) -> None:
        now = 1_800_000_000.0
        lists = {
            "898": {"id": 898, "name": "oasis-wood-crop", "village_id": 18059},
            "2056": {"id": 2056, "name": "dead-tt", "village_id": 18059},
        }
        rows_by_list = {
            "898": [
                {"list_id": 898, "slot_id": 1, "x": 150, "y": 120, "active": True, "target_name": "Unoccupied oasis"},
                {"list_id": 898, "slot_id": 2, "x": 151, "y": 120, "active": False, "target_name": "Unoccupied oasis"},
            ],
            "2056": [
                {"list_id": 2056, "slot_id": 3, "x": 135, "y": 97, "active": True, "target_name": "Natars 135|97"},
            ],
        }
        state = {
            "row_target": {
                "898:150:120": now + 15.0,
                "898:151:120": now - 100.0,  # inactive, must be ignored
                "2056:135:97": now - 50.0,   # non-oasis, must be ignored
            }
        }
        due = _earliest_oasis_due(lists, rows_by_list, state, now)
        self.assertEqual(due, now + 15.0)

    def test_fresh_scout_beats_stale_raid_history_zero(self) -> None:
        now = 1_800_000_000.0
        target = {
            "village_id": 17011,
            "x": 31,
            "y": 100,
            "last_scout_at": now - 600.0,
            "resources_json": json.dumps({
                "wood": 2487, "clay": 2494, "iron": 1606, "crop": 2627,
                "cranny": 2400, "lootable": 408, "total": 9214,
            }),
        }
        metrics = RaidMetrics(
            village_id=17011,
            window_hours=168.0,
            raid_count=92,
            total_haul=3321,
            avg_haul=36.1,
            avg_fill_ratio=0.1,
            any_red_or_yellow=False,
            last_raid_at=now - 7200.0,  # older than last_scout_at
            last_raid_haul=0,
            last_raid_capacity=258,
            last_raid_fill_ratio=0.0,
            last_raid_sword="green",
            steady_haul=0.0,
        )
        haul, src = estimate_raw_haul(target, metrics)
        self.assertGreater(haul, 0.0)
        self.assertEqual(src, "scout_estimate")

    def test_full_bag_upsize_ignores_stale_window_sword_when_recent_green_streak(self) -> None:
        now = 1_800_000_000.0
        target = {
            "village_id": 7770,
            "x": -65,
            "y": 97,
            "last_scout_at": now - 86400.0,
            "resources_json": json.dumps({"wood": 2717, "clay": 1826, "iron": 2723, "crop": 2772, "cranny": 2680, "lootable": 172}),
        }
        metrics = RaidMetrics(
            village_id=7770,
            window_hours=168.0,
            raid_count=187,
            total_haul=14991,
            avg_haul=80.17,
            avg_fill_ratio=0.3813,
            any_red_or_yellow=True,  # days-old yellow sword in 168h window
            last_raid_at=now - 600.0,
            last_raid_haul=150,
            last_raid_capacity=150,
            last_raid_fill_ratio=1.0,
            last_raid_sword="green",
            steady_haul=150.0,
            recent_avg_fill_ratio=0.9347,
            recent_full_streak=4,
        )
        haul, src = estimate_raw_haul(target, metrics)
        self.assertEqual(src, "raid_history_full_upsize")
        self.assertGreater(haul, 150.0)

        # Manual farm optimizer must also upsize -65|97 despite 168h-old any_red_or_yellow
        plan = build_manual_optimization_plan(
            [{"id": 708, "name": "dead", "village_id": 17314}],
            [{
                "list_id": 708, "slot_id": 999, "x": -65, "y": 97, "active": True,
                "troops": {"t1": 3}, "last_raid_haul": 150, "last_raid_capacity": 150, "icon": "1", "color": "green",
                "target_id": 7770, "target_name": "Natars -65|97",
            }],
            village_tribes={17314: 7},
            village_pops={17314: 1000.0},
            village_coords={17314: (-140, 152)},
            village_surplus_budgets={17314: {"t1": 7000}},
            snapshot_by_coord={(-65, 97): {"village_id": 7770, "player_id": 1, "alliance_id": 0, "population": 200}},
            target_by_coord={(-65, 97): target},
            raid_metrics_by_vid={7770: metrics},
        )
        ups = [a for a in plan.actions if a.action == "update_troops" and a.reason == "upsize_full"]
        self.assertEqual(len(ups), 1)
        self.assertGreater(ups[0].to_troops, 3)

    def test_observation_zero_haul_with_missing_defense_intel_queues_scout(self) -> None:
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            db = DeadFarmStore(Path(tmp) / "dead.sqlite3")
            with db._connect() as conn:
                conn.execute(
                    "INSERT INTO village_snapshots (server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                    "VALUES (?, '2026-12-28', 16674, 1, 174, -84, 5, 'Natars', 1, 'Natars', 0, '', 200, 0)",
                    (SERVER,),
                )
                conn.execute(
                    "INSERT INTO dead_farm_targets (server, village_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, inactive_days, state, farm_list_name, slot_active, wall_level, residence_level, palace_level, command_center_level, has_defenders, resources_json, last_scout_at, next_scout_after, fail_reason, updated_at) "
                    "VALUES (?, 16674, 174, -84, 5, 'Natars', 1, 'Natars', 0, '', 200, 0, ?, 'auto-dead-probe', 0, 2, NULL, NULL, NULL, 0, ?, ?, ?, ?, ?)",
                    (
                        SERVER,
                        STATE_SCOUT_FAILED_INACTIVE,
                        json.dumps({"wood": 733, "clay": 735, "iron": 733, "crop": 727, "total": 2928}),
                        now - 7 * 86400.0,
                        now + 86400.0,
                        f"zero_haul_cranny:{int(now + 86400)}",
                        now - 3600.0,
                    ),
                )
            lists = [{"id": 1938, "name": "觀察", "village_id": 18256}]
            slots = [{"list_id": 1938, "list_name": "觀察", "slot_id": 1, "x": 174, "y": -84, "active": False}]
            out = run_observation_scouts(db, SERVER, lists, slots, now=now)
            self.assertIn("174|-84:need_def_intel_for_observation", out["queued"])
            tgt = db.get_target(SERVER, 16674)
            self.assertEqual(tgt["state"], STATE_SCOUT_DEF_QUEUED)
            self.assertIsNone(tgt["next_scout_after"])


    def test_overdue_auto_dead_is_not_starved_behind_fresher_manual_lists(self) -> None:
        from travian.modules.farm_send import prioritize_send_batches

        now = 1_800_000_000.0
        lists = {
            "898": {"id": 898, "name": "oasis-wood-crop", "village_id": 18059},
            "2056": {"id": 2056, "name": "dead-tt", "village_id": 18059},
            "2235": {"id": 2235, "name": "auto-dead-1-10", "village_id": 17314},
            "2241": {"id": 2241, "name": "auto-dead-1-10", "village_id": 16572},
        }
        rows_by_list = {
            "898": [{"list_id": 898, "slot_id": 1, "x": 150, "y": 120, "active": True, "kind": "oasis"}],
            "2056": [{"list_id": 2056, "slot_id": 2, "x": 135, "y": 97, "active": True, "target_name": "Natars", "kind": "farm"}],
            "2235": [{"list_id": 2235, "slot_id": 3, "x": 92, "y": -76, "active": True, "target_name": "DeadA", "kind": "farm"}],
            "2241": [{"list_id": 2241, "slot_id": 4, "x": -53, "y": 82, "active": True, "target_name": "DeadB", "kind": "farm"}],
        }
        batches = [
            {"list_id": "2056", "slots": rows_by_list["2056"], "deadline": now - 30.0},
            {"list_id": "2235", "slots": rows_by_list["2235"], "deadline": now - 3600.0},
            {"list_id": "2241", "slots": rows_by_list["2241"], "deadline": now - 4200.0},
            {"list_id": "898", "slots": rows_by_list["898"], "deadline": now},
        ]
        ordered = prioritize_send_batches(batches, lists, rows_by_list, {}, now)
        # Oasis still goes first, then most-overdue auto-dead lists ahead of barely-overdue manual list.
        self.assertEqual([b["list_id"] for b in ordered], ["898", "2241", "2235", "2056"])

    def test_earliest_oasis_due_ignores_stale_row_target_when_row_sent_is_fresh(self) -> None:
        now = 1_800_000_000.0
        lists = {"898": {"id": 898, "name": "oasis-wood-crop", "village_id": 18059}}
        rows_by_list = {
            "898": [{"list_id": 898, "slot_id": 1, "x": 150, "y": 120, "active": True, "target_name": "Unoccupied oasis"}],
        }
        state = {
            "row_sent": {"898:150:120": now - 10.0},
            "row_target": {"898:150:120": now - 5000.0},  # stale target from before last send
        }
        due = _earliest_oasis_due(lists, rows_by_list, state, now)
        self.assertEqual(due, now - 10.0 + 600.0)


if __name__ == "__main__":
    unittest.main()
