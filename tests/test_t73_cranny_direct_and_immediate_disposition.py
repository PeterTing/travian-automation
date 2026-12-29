"""Regression tests for T-73:
1. farm_disposition detects cranny > warehouse_lb directly from stored resources_json (and ever_hauled)
   on observation and zero-haul inactive Natars paths, routing straight to 「山洞大於倉庫」 instead of
   「觀察」 even before fail_reason is stamped.
2. Active rows are never pulled out by resources_json alone (only by explicit observation_cranny_gt_warehouse
   stamp), avoiding false positives on productive rows whose scout saw a drained warehouse (e.g. 18|74).
3. Positive W/C/I raid_history clears the resources_json-only cranny > warehouse_lb block.
4. dead_farm.py invokes run_disposition(..., min_interval=0.0) immediately when observation_scout emits
   a leave:cranny= or restart: decision so targets do not linger in 「觀察」 waiting for the next farm check.
"""
from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.observation_scout import OBS_CRANNY

SERVER = "https://rog.x1.asia.travian.com"


class T73CrannyDirectAndImmediateDispositionTests(unittest.TestCase):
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
                population=344, inactive_days=0, distance=15.0,
            ),
            pending_list_name="auto-dead-failed",
            now=1000.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    def _record_zero_raids(self, vid: int, count: int = 4) -> None:
        for i in range(count):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead-tk", source_village_id=18256,
                sent_troops={"t6": 1}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                haul_total=0, carry_capacity=80, sword_color="green", raided_at=2000.0 + i * 60,
            )

    @with_natars_allowed
    def test_obs_row_with_cranny_gt_wh_in_resources_json_moves_to_cranny_without_stamp(self) -> None:
        self._seed(
            16877, 31, 42,
            state="scouted_ready", wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, fail_reason="",
            resources_json=json.dumps({"wood": 992, "clay": 669, "iron": 750, "crop": 2261, "cranny": 3280}),
        )
        lists = [{"id": 1938, "name": "觀察", "village_id": 18256, "village": "11-Teuton-2C"}]
        slots = [{
            "list_id": 1938, "slot_id": 113416, "target_id": 16877,
            "target_type": "0", "target_name": "Natars 31|42",
            "x": 31, "y": 42, "active": False, "running": 0, "icon": "1",
            "last_raid_haul": 0, "troops": {"t6": 1},
        }]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["disposition"], "move_cranny")
        self.assertEqual(decs[0]["reason"], "cranny_gt_warehouse_hold")
        self.assertIn("cranny=3280>warehouse_lb=1200", decs[0]["detail"])

    @with_natars_allowed
    def test_zero_haul_natars_with_known_cranny_gt_wh_skips_observation_goes_straight_to_cranny(self) -> None:
        self._seed(
            16877, 31, 42,
            state="scouted_ready", wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, fail_reason="",
            resources_json=json.dumps({"wood": 992, "clay": 669, "iron": 750, "crop": 2261, "cranny": 3280}),
        )
        self._record_zero_raids(16877)
        lists = [{"id": 2080, "name": "dead-tk", "village_id": 18256, "village": "11-Teuton-2C"}]
        slots = [{
            "list_id": 2080, "slot_id": 1, "target_id": 16877,
            "target_type": "0", "target_name": "Natars 31|42",
            "x": 31, "y": 42, "active": False, "running": 0, "icon": "1",
            "last_raid_haul": 0, "troops": {"t6": 1},
        }]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        self.assertEqual(len(decs), 1)
        self.assertEqual(decs[0]["disposition"], "move_cranny")
        self.assertEqual(decs[0]["reason"], "cranny_gt_warehouse_hold")

    @with_natars_allowed
    def test_active_row_not_moved_by_resources_json_alone_but_moved_when_stamped(self) -> None:
        self._seed(
            19001, 18, 74,
            state="scouted_ready", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason="",
            resources_json=json.dumps({"wood": 900, "clay": 900, "iron": 900, "crop": 1000, "cranny": 3520}),
        )
        self._seed(
            19002, 75, 107,
            state="scout_failed_inactive", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason=f"{OBS_CRANNY}:1000",
            resources_json=json.dumps({"wood": 400, "clay": 400, "iron": 400, "crop": 5300, "cranny": 5340}),
        )
        lists = [{"id": 2080, "name": "dead-tk", "village_id": 18256, "village": "11-Teuton-2C"}]
        slots = [
            {
                "list_id": 2080, "slot_id": 1, "target_id": 19001,
                "target_type": "0", "target_name": "Natars 18|74",
                "x": 18, "y": 74, "active": True, "running": 2, "icon": "1",
                "last_raid_haul": 11, "troops": {"t6": 1},
            },
            {
                "list_id": 2080, "slot_id": 2, "target_id": 19002,
                "target_type": "0", "target_name": "Natars 75|107",
                "x": 75, "y": 107, "active": True, "running": 0, "icon": "1",
                "last_raid_haul": 5, "troops": {"t6": 1},
            },
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_sid = {d["slot_id"]: d for d in decs}
        self.assertNotIn(1, by_sid)
        self.assertEqual(by_sid[2]["disposition"], "move_cranny")

    @with_natars_allowed
    def test_prior_wci_haul_prevents_resources_json_cranny_move(self) -> None:
        self._seed(
            19003, 32, 43,
            state="scouted_ready", wall_level=1, residence_level=0,
            has_defenders=0, fail_reason="",
            resources_json=json.dumps({"wood": 900, "clay": 900, "iron": 900, "crop": 2000, "cranny": 3280}),
        )
        self.store.record_raid(
            SERVER, 19003, farm_list_name="dead-tk", source_village_id=18256,
            sent_troops={"t6": 1}, haul_wood=50, haul_clay=0, haul_iron=0, haul_crop=0,
            haul_total=50, carry_capacity=80, sword_color="green", raided_at=1500.0,
        )
        self._record_zero_raids(19003)
        lists = [{"id": 2080, "name": "dead-tk", "village_id": 18256, "village": "11-Teuton-2C"}]
        slots = [{
            "list_id": 2080, "slot_id": 1, "target_id": 19003,
            "target_type": "0", "target_name": "Natars 32|43",
            "x": 32, "y": 43, "active": False, "running": 0, "icon": "1",
            "last_raid_haul": 0, "troops": {"t6": 1},
        }]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        self.assertEqual(len(decs), 1)
        self.assertNotEqual(decs[0]["disposition"], "move_cranny")
        # Residence already demolished (r=0, w=1): stays on formal list pending wall handling, never enters observation.
        self.assertEqual(decs[0]["disposition"], "special")
        self.assertEqual(decs[0]["reason"], "demolished_wall_pending")

    def test_dead_farm_triggers_immediate_disposition_on_obs_cranny_or_restart(self) -> None:
        src = Path(__file__).resolve().parents[1].joinpath("travian/automations/dead_farm.py").read_text(encoding="utf-8")
        self.assertIn('startswith(("leave:cranny=", "restart:"))', src)
        self.assertIn("min_interval=0.0", src)
        self.assertIn("observation immediate disposition", src)
        self.assertIn("observation_coords = {", src)


if __name__ == "__main__":
    unittest.main()
