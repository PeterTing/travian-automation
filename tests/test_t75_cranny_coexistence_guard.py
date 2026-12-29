"""Regression tests for T-75: prevent 「山洞大於倉庫」 and active raiding lists from coexisting."""
from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import OBS_CRANNY

SERVER = "https://rog.x1.asia.travian.com"


class T75CrannyCoexistenceGuardTests(unittest.TestCase):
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
                population=320, inactive_days=0, distance=140.0,
            ),
            pending_list_name="auto-dead-failed",
            now=1000.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    @with_natars_allowed
    def test_stale_cranny_copy_deleted_when_active_peer_hauls_green(self) -> None:
        self._seed(
            16537, 27, 76,
            state="scouted_ready", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason="",
            resources_json=json.dumps({"wood": 609, "clay": 278, "iron": 410, "crop": 1558, "cranny": 1540}),
        )
        lists = [
            {"id": 2271, "name": "山洞大於倉庫", "village_id": 18268, "village": "02"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 2271, "slot_id": 113455, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 18, "troops": {"t1": 1},
            },
            {
                "list_id": 2056, "slot_id": 100502, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": True, "running": 13, "icon": "1",
                "last_raid_haul": 18, "troops": {"t4": 2},
            },
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_lid = {d["list_id"]: d for d in decs}
        self.assertEqual(by_lid[2271]["disposition"], "delete")
        self.assertEqual(by_lid[2271]["reason"], "cranny_stale_hauled")
        self.assertNotIn(2056, by_lid)

    @with_natars_allowed
    def test_stamped_cranny_keeps_hold_list_and_moves_active_peer(self) -> None:
        self._seed(
            16537, 27, 76,
            state="scout_failed_inactive", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason=f"{OBS_CRANNY}:1798277481",
            resources_json=json.dumps({"wood": 609, "clay": 278, "iron": 410, "crop": 1500, "cranny": 1540}),
        )
        lists = [
            {"id": 2271, "name": "山洞大於倉庫", "village_id": 18268, "village": "02"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 2271, "slot_id": 113455, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 18, "troops": {"t1": 1},
            },
            {
                "list_id": 2056, "slot_id": 100502, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": True, "running": 5, "icon": "1",
                "last_raid_haul": 18, "troops": {"t4": 2},
            },
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_lid = {d["list_id"]: d for d in decs}
        self.assertEqual(by_lid[2271]["disposition"], "cranny_hold")
        self.assertEqual(by_lid[2056]["disposition"], "move_cranny")

    @with_natars_allowed
    def test_unstamped_cranny_moves_inactive_or_zero_haul_peer(self) -> None:
        self._seed(
            16537, 27, 76,
            state="scout_failed_inactive", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason="zero_haul_cranny:9999999999",
        )
        lists = [
            {"id": 2271, "name": "山洞大於倉庫", "village_id": 18268, "village": "02"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 2271, "slot_id": 113455, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 0, "troops": {"t1": 1},
            },
            {
                "list_id": 2056, "slot_id": 100502, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 0, "troops": {"t4": 2},
            },
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_lid = {d["list_id"]: d for d in decs}
        self.assertEqual(by_lid[2271]["disposition"], "cranny_hold")
        self.assertEqual(by_lid[2056]["disposition"], "move_cranny")
        self.assertIn("already_in_cranny_list", by_lid[2056]["detail"])

    def test_manual_optimizer_never_reopens_row_present_in_cranny_list(self) -> None:
        lists = [
            {"id": 2271, "name": "山洞大於倉庫", "village_id": 18268, "village": "02"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 2271, "slot_id": 113455, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 0, "troops": {"t1": 1}, "distance": 161.0,
            },
            {
                "list_id": 2056, "slot_id": 100502, "target_id": 16537,
                "target_type": "0", "target_name": "Natars 27|76",
                "x": 27, "y": 76, "active": False, "running": 0, "icon": "1",
                "last_raid_haul": 51, "troops": {"t4": 2}, "distance": 140.0,
            },
        ]
        plan = build_manual_optimization_plan(
            lists,
            slots,
            village_tribes={18059: 3},
            village_surplus_budgets={18059: {"t4": 100}},
            snapshot_by_coord={(27, 76): {"village_id": 16537, "player_id": 1, "player_name": "Natars", "population": 320}},
            target_by_coord={(27, 76): {"village_id": 16537, "fail_reason": "", "state": "scouted_ready", "has_defenders": 0, "wall_level": 1, "residence_level": 0}},
        )
        opened = [(a.list_id, a.x, a.y) for a in plan.actions if a.action == "activate"]
        self.assertEqual(opened, [])

    def test_dead_farm_zero_haul_lockout_preserves_cranny_stamp(self) -> None:
        src = Path(__file__).resolve().parents[1].joinpath("travian/automations/dead_farm.py").read_text(encoding="utf-8")
        self.assertIn("if is_cranny_blocked(t):", src)
        self.assertIn("Never overwrite observation_cranny_gt_warehouse with zero_haul_cranny", src)


if __name__ == "__main__":
    unittest.main()
