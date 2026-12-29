import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_planner import (
    RaidMetrics,
    VillageSupply,
    evaluate_village_unit_option,
)
from travian.modules.farm_disposition import _lootable_of, resolve_lingering_inactive


class TestT88BacklogAndDispositionFixes(unittest.TestCase):
    def test_lootable_of_computes_from_raw_resources_when_lootable_key_missing(self) -> None:
        tgt_no_cranny = {
            "resources_json": json.dumps({"wood": 5302, "clay": 5302, "iron": 5302, "crop": 5301, "total": 21207}),
        }
        self.assertEqual(_lootable_of(tgt_no_cranny), 21207)

        tgt_with_cranny = {
            "resources_json": json.dumps({"wood": 1001, "clay": 3005, "iron": 1529, "crop": 4120, "cranny": 4020}),
        }
        self.assertEqual(_lootable_of(tgt_with_cranny), 100)

    def test_resolve_lingering_reopens_demolished_residence_with_green_haul_or_raw_resources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "dead_farms.sqlite3"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "CREATE TABLE raid_history (server TEXT, village_id INTEGER, haul_total INTEGER, carry_capacity INTEGER, sword_color TEXT, raided_at REAL)"
                )
                # 40|86: resources_json is None, but latest raid brought green haul=61
                conn.execute(
                    "INSERT INTO raid_history VALUES (?, ?, ?, ?, ?, ?)",
                    ("https://s", 17047, 61, 345, "green", 1000.0),
                )
            lists = [{"id": 2056, "name": "dead-tt"}, {"id": 2238, "name": "auto-dead-1-10"}]
            kinds = {"2056": "farm", "2238": "farm"}
            ctx = {
                "targets": {
                    17047: {
                        "village_id": 17047,
                        "state": "scouted_ready",
                        "residence_level": 0,
                        "palace_level": 0,
                        "command_center_level": 0,
                        "wall_level": 1,
                        "has_defenders": 0,
                        "fail_reason": "",
                        "resources_json": None,
                    },
                    55555: {
                        "village_id": 55555,
                        "state": "scouted_ready",
                        "residence_level": 0,
                        "palace_level": 0,
                        "command_center_level": 0,
                        "wall_level": 0,
                        "has_defenders": 0,
                        "fail_reason": "",
                        "resources_json": json.dumps({"wood": 5302, "clay": 5302, "iron": 5302, "crop": 5301, "total": 21207}),
                    },
                },
                "cata_demolished": set(),
            }
            decisions = [
                {
                    "list_id": 2056,
                    "list_name": "dead-tt",
                    "slot_id": 1,
                    "target_id": 17047,
                    "x": 40,
                    "y": 86,
                    "active": False,
                    "running": 5,
                    "disposition": "special",
                    "reason": "demolished_wall_pending",
                    "detail": "wall=1",
                    "slot": {"x": 40, "y": 86, "target_id": 17047, "icon": "green", "last_raid_haul": 61},
                },
                {
                    "list_id": 2238,
                    "list_name": "auto-dead-1-10",
                    "slot_id": 2,
                    "target_id": 55555,
                    "x": -72,
                    "y": 39,
                    "active": False,
                    "running": 0,
                    "disposition": "special",
                    "reason": "dead_farm_candidate",
                    "detail": "latest=green",
                    "slot": {"x": -72, "y": 39, "target_id": 55555, "icon": "green"},
                },
            ]
            out = resolve_lingering_inactive(decisions, lists, kinds, ctx, db_path, "https://s")
            self.assertEqual(out[0]["disposition"], "reopen")
            self.assertEqual(out[0]["reason"], "demolished_ready_reopen")
            self.assertEqual(out[1]["disposition"], "reopen")
            self.assertEqual(out[1]["reason"], "demolished_ready_reopen")

    def test_high_loot_full_bag_scales_past_100_without_double_counting_waves_in_flight(self) -> None:
        village = VillageSupply(
            village_id=17314,
            name="08",
            x=0,
            y=0,
            tribe=2,
            population=1000,
            tournament_square=20,
            smithy_levels={"t1": 20},
            available_troops={"t1": 1000},
        )
        target = {
            "village_id": 18271,
            "x": -122,
            "y": -148,
            "tribe_id": 1,
            "population": 100,
            "wall_level": 0,
            "residence_level": 0,
            "resources_json": json.dumps({"lootable": 214026, "total": 222026}),
        }
        metrics = RaidMetrics(
            village_id=18271,
            window_hours=24.0,
            raid_count=17,
            total_haul=127500,
            avg_haul=7500.0,
            steady_haul=7500.0,
            avg_fill_ratio=1.0,
            any_red_or_yellow=False,
            last_raid_at=1000.0,
            last_raid_haul=7500.0,
            last_raid_capacity=7500,
            last_raid_fill_ratio=1.0,
            last_raid_sword="green",
            recent_full_streak=17,
        )
        opt = evaluate_village_unit_option(
            target,
            village,
            "t1",
            raid_metrics=metrics,
            max_wave_troops=100,
        )
        self.assertIsNotNone(opt)
        self.assertEqual(opt.haul_source, "raid_history_full_upsize")
        self.assertGreater(opt.wave_troops, 100)


if __name__ == "__main__":
    unittest.main()
