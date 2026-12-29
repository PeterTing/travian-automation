import json
from tests.admission_helpers import with_natars_allowed
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    VillageSupply,
    estimate_raw_haul,
    evaluate_village_unit_option,
)
from travian.modules.dead_farm_scout import ParsedScoutReport, apply_scout_report
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import (
    OBS_CRANNY,
    cranny_exceeds_warehouse,
    is_cranny_blocked,
    load_cranny_blocked_coords,
    lootable_above_cranny,
)

SERVER = "https://rog.x1.asia.travian.com"


class T76LootableCrannyAndUpsizeTests(unittest.TestCase):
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
                village_name=f"Natars {x}|{y}",
                player_id=1, player_name="Natars",
                alliance_id=None, alliance_name="",
                population=200, inactive_days=0, distance=10.0,
            ),
            pending_list_name="auto-dead-failed",
            now=100.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    def test_any_resource_above_cranny_is_never_cranny_gt_warehouse(self) -> None:
        # Crop strictly exceeds cranny by 1 -> lootable=1 -> NOT cranny > warehouse.
        res_crop_over = {"wood": 519, "clay": 519, "iron": 378, "crop": 2001, "cranny": 2000}
        self.assertEqual(lootable_above_cranny(res_crop_over), 1)
        skip, detail = cranny_exceeds_warehouse(res_crop_over, ever_hauled=False)
        self.assertFalse(skip)
        self.assertIn("lootable=1>0", detail)

        # All 4 resources <= cranny and cranny > warehouse_lb -> TRUE cranny > warehouse.
        res_all_hidden = {"wood": 519, "clay": 519, "iron": 378, "crop": 1999, "cranny": 2000}
        self.assertEqual(lootable_above_cranny(res_all_hidden), 0)
        skip2, detail2 = cranny_exceeds_warehouse(res_all_hidden, ever_hauled=False)
        self.assertTrue(skip2)
        self.assertIn("cranny=2000>warehouse_lb=800", detail2)

    def test_is_cranny_blocked_and_loader_ignore_stale_stamp_when_lootable_pos(self) -> None:
        t_false = {
            "fail_reason": f"{OBS_CRANNY}:1000",
            "resources_json": json.dumps({"wood": 519, "clay": 519, "iron": 378, "crop": 12136, "cranny": 2000}),
        }
        t_true = {
            "fail_reason": f"{OBS_CRANNY}:1000",
            "resources_json": json.dumps({"wood": 519, "clay": 519, "iron": 378, "crop": 1800, "cranny": 2000}),
        }
        self.assertFalse(is_cranny_blocked(t_false))
        self.assertTrue(is_cranny_blocked(t_true))

        self._seed(101, 29, 42, **t_false)
        self._seed(102, 30, 42, **t_true)
        self.assertEqual(load_cranny_blocked_coords(self.db_path, SERVER), {(30, 42)})

    @with_natars_allowed
    def test_cranny_hold_row_with_lootable_pos_is_released_to_standby(self) -> None:
        self._seed(
            201, 29, 42, state="scout_failed_inactive", wall_level=1, residence_level=0, has_defenders=0,
            fail_reason=f"{OBS_CRANNY}:1000",
            resources_json=json.dumps({"wood": 519, "clay": 519, "iron": 378, "crop": 12136, "cranny": 2000}),
        )
        lists = [{"id": 2271, "name": "山洞大於倉庫", "village_id": 18268, "village": "02"}]
        slots = [{
            "list_id": 2271, "slot_id": 1, "target_id": 201, "target_type": "0",
            "target_name": "Natars 29|42", "x": 29, "y": 42, "active": False, "running": 0,
            "icon": "1", "last_raid_haul": 0, "troops": {"t1": 1},
        }]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["disposition"], "standby")
        self.assertEqual(decs[0]["reason"], "cranny_release_lootable")

    def test_fresh_scout_with_lootable_pos_clears_obs_cranny_stamp(self) -> None:
        self._seed(
            301, 29, 42, state="scout_failed_inactive", fail_reason=f"{OBS_CRANNY}:100",
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 100, "cranny": 2000, "lootable": 0}),
        )
        rep = ParsedScoutReport(
            scout_type="resources", scout_sent=1, scout_lost=0, has_defenders=False, defender_unknown=False, defenders={},
            wood=500, clay=500, iron=500, crop=2500, total_resources=4000,
            cranny_capacity=2000, lootable_resources=500,
        )
        apply_scout_report(self.store, SERVER, 301, rep, now=200.0)
        t = self.store.get_target(SERVER, 301)
        self.assertEqual(t["state"], "scouted_ready")
        self.assertFalse(str(t.get("fail_reason") or "").startswith(OBS_CRANNY))

    def test_full_bag_upsize_breaks_right_censoring_catch22(self) -> None:
        # Mirror live Bulbol's village (166|-80): dist=168.9 from 11-Teuton-2C (t1 carry=60, upkeep=1).
        target = {
            "village_id": 16466, "x": 166, "y": -80, "tribe_id": 1,
            "wall_level": 0, "residence_level": 0, "population": 200,
            "resources_json": json.dumps({"wood": 6300, "clay": 6300, "iron": 6300, "crop": 6300, "total": 25200}),
        }
        village = VillageSupply(
            village_id=18256, name="11-Teuton-2C", x=73, y=61, tribe=2, population=995,
            available_troops={"t1": 9000}, roster_troops={"t1": 9000},
            tournament_square=0, smithy_levels={},
        )
        m_streak5 = RaidMetrics(
            village_id=16466, window_hours=24.0, raid_count=31,
            total_haul=3720, avg_haul=120.0, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=1000.0, last_raid_haul=120, last_raid_capacity=120, last_raid_fill_ratio=1.0,
            last_raid_sword="green", steady_haul=120.0, recent_avg_fill_ratio=1.0, recent_full_streak=5,
        )
        haul, src = estimate_raw_haul(target, m_streak5, min_history_raids=2)
        self.assertEqual(src, "raid_history_full_upsize")
        self.assertAlmostEqual(haul, 1500.0, places=1)
        opt = evaluate_village_unit_option(
            target, village, "t1", raid_metrics=m_streak5, min_efficiency_ratio=1.05,
            world_speed=1.0, troop_speed_multiplier=1.0, wave_interval_minutes=60.0,
            min_history_raids=2, max_wave_troops=100,
        )
        self.assertIsNotNone(opt)
        self.assertEqual(opt.wave_troops, 25)

        # Single intermittent dip should not suppress upsize when last raid is full and recent avg >= 0.80.
        m_dip = RaidMetrics(
            village_id=16466, window_hours=24.0, raid_count=30,
            total_haul=3000, avg_haul=100.0, avg_fill_ratio=0.85, any_red_or_yellow=False,
            last_raid_at=1000.0, last_raid_haul=120, last_raid_capacity=120, last_raid_fill_ratio=1.0,
            last_raid_sword="green", steady_haul=120.0, recent_avg_fill_ratio=0.85, recent_full_streak=1,
        )
        haul_d, src_d = estimate_raw_haul(target, m_dip, min_history_raids=2)
        self.assertEqual(src_d, "raid_history_full_upsize")
        self.assertAlmostEqual(haul_d, 480.0, places=1)

    def test_manual_optimizer_upsizes_fat_full_bag_past_old_step3_cap(self) -> None:
        m = RaidMetrics(
            village_id=10719, window_hours=24.0, raid_count=20,
            total_haul=36000, avg_haul=1800.0, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=1000.0, last_raid_haul=1800, last_raid_capacity=1800, last_raid_fill_ratio=1.0,
            last_raid_sword="green", steady_haul=1800.0, recent_avg_fill_ratio=1.0, recent_full_streak=4,
        )
        p = build_manual_optimization_plan(
            [{"id": 1691, "name": "fat", "village_id": 17314, "village": "08"}],
            [{
                "list_id": 1691, "slot_id": 1, "target_id": 10719, "target_type": "0",
                "target_name": "Fat", "x": 10, "y": 10, "active": True, "running": 0,
                "icon": "1", "last_raid_haul": 1800, "last_raid_booty_max": 1800,
                "troops": {"t4": 24},
            }],
            village_tribes={17314: 7},
            village_pops={17314: 1000},
            village_coords={17314: (0, 0)},
            raid_metrics_by_vid={10719: m},
        )
        ups = [a for a in p.actions if a.action == "update_troops" and a.reason == "upsize_full"]
        self.assertEqual(len(ups), 1)
        self.assertEqual(ups[0].to_troops, 32)  # 24 + 8 (max_upsize_step=8)


if __name__ == "__main__":
    unittest.main()
