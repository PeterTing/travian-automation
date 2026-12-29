from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_catapult import VillageSupply, plan_catapult_demolitions
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.observation_scout import OBS_CRANNY, OBS_RESTART, OBS_RESTARTED

SERVER = "https://rog.x1.asia.travian.com"


class T65ObservationExitAndWallFollowupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_target(self, vid: int, x: int, y: int, **updates) -> None:
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid,
                x=x,
                y=y,
                tribe_id=5,
                village_name=f"Natars {x}|{y}",
                player_id=1,
                player_name="Natars",
                alliance_id=None,
                alliance_name="",
                population=400,
                inactive_days=0,
                distance=10.0,
            ),
            pending_list_name="auto-dead-waiting",
            now=1000.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    @with_natars_allowed
    def test_obs_row_deleted_when_active_on_another_farm_list(self) -> None:
        self._seed_target(
            10003, 112, 106,
            state="scouted_ready",
            has_defenders=0,
            wall_level=0,
            residence_level=0,
            palace_level=0,
            command_center_level=0,
            fail_reason="",
        )
        ctx = fd.load_context(self.db_path, SERVER)
        lists = [
            {"id": 2263, "name": "觀察", "village_id": 16572, "village": "10-Roman-3C"},
            {"id": 1743, "name": "dead", "village_id": 16572, "village": "10-Roman-3C"},
        ]
        slots = [
            {
                "list_id": 2263, "slot_id": 112956, "target_id": 10003,
                "target_type": "0", "target_name": "Natars 112|106",
                "x": 112, "y": 106, "active": False, "running": 0,
                "icon": "1", "last_raid_haul": 0, "troops": {"t5": 4},
            },
            {
                "list_id": 1743, "slot_id": 99999, "target_id": 10003,
                "target_type": "0", "target_name": "Natars 112|106",
                "x": 112, "y": 106, "active": True, "running": 2,
                "icon": "1", "last_raid_haul": 250, "troops": {"t5": 4},
            },
        ]
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        obs_dec = [d for d in decs if d["list_id"] == 2263]
        self.assertEqual(len(obs_dec), 1)
        self.assertEqual(obs_dec[0]["disposition"], "delete")
        self.assertEqual(obs_dec[0]["reason"], "duplicate_in_active_list")

    @with_natars_allowed
    def test_cranny_blocked_obs_row_is_preserved_even_if_other_list_active(self) -> None:
        self._seed_target(
            12345, 96, 71,
            state="scout_failed_inactive",
            has_defenders=0,
            wall_level=1,
            residence_level=6,
            fail_reason=f"{OBS_CRANNY}:1000",
        )
        ctx = fd.load_context(self.db_path, SERVER)
        lists = [
            {"id": 2261, "name": "觀察", "village_id": 18059, "village": "07-1C"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {
                "list_id": 2261, "slot_id": 1, "target_id": 12345,
                "target_type": "0", "target_name": "Natars 96|71",
                "x": 96, "y": 71, "active": False, "running": 0,
                "icon": "1", "last_raid_haul": 0, "troops": {"t2": 4},
            },
            {
                "list_id": 2056, "slot_id": 2, "target_id": 12345,
                "target_type": "0", "target_name": "Natars 96|71",
                "x": 96, "y": 71, "active": True, "running": 0,
                "icon": "1", "last_raid_haul": 100, "troops": {"t2": 4},
            },
        ]
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_lid = {d["list_id"]: d for d in decs}
        self.assertEqual(by_lid[2261]["disposition"], "move_cranny")
        self.assertEqual(by_lid[2056]["disposition"], "move_cranny")

    @with_natars_allowed
    def test_observation_restart_ready_does_not_bounce_original_back_to_obs(self) -> None:
        self._seed_target(
            14467, 82, 125,
            state="scouted_ready",
            has_defenders=0,
            wall_level=0,
            residence_level=0,
            palace_level=0,
            command_center_level=0,
            fail_reason=f"{OBS_RESTART}:1000",
        )
        ctx = fd.load_context(self.db_path, SERVER)
        lists = [
            {"id": 2263, "name": "觀察", "village_id": 16572, "village": "10-Roman-3C"},
            {"id": 1743, "name": "dead", "village_id": 16572, "village": "10-Roman-3C"},
        ]
        slots = [
            {
                "list_id": 2263, "slot_id": 10, "target_id": 14467,
                "target_type": "0", "target_name": "Natars 82|125",
                "x": 82, "y": 125, "active": False, "running": 0,
                "icon": "1", "last_raid_haul": 0, "troops": {"t5": 4},
            },
            {
                "list_id": 1743, "slot_id": 20, "target_id": 14467,
                "target_type": "0", "target_name": "Natars 82|125",
                "x": 82, "y": 125, "active": False, "running": 1,
                "icon": "1", "last_raid_haul": 0, "troops": {"t5": 4},
            },
        ]
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_lid = {d["list_id"]: d for d in decs}
        self.assertEqual(by_lid[2263]["disposition"], "restore")
        self.assertNotEqual(by_lid[1743]["disposition"], "observation")

        # Also verify run_disposition defense-in-depth skips #2 move for a coordinate restored in #1b
        added: list[tuple] = []
        deleted: list[tuple] = []

        def fake_read(_page):
            return lists, [s for s in slots if (s["list_id"], s["slot_id"]) not in deleted]

        def fake_delete(_page, lid, sid):
            deleted.append((lid, sid))
            return True

        def fake_add(_page, lid, x, y, _troops):
            added.append((lid, x, y))
            return True

        # Also force a stale observation move for 82|125 to verify step #2 skips restored_xy.
        orig_classify = fd.classify_rows

        def classify_with_stale_move(*args, **kwargs):
            out = orig_classify(*args, **kwargs)
            out.append({
                "list_id": 1743, "slot_id": 20, "list_name": "dead",
                "source_village_id": 16572, "source_village": "10-Roman-3C",
                "x": 82, "y": 125, "target_id": 14467,
                "active": False, "running": 1, "slot": slots[1],
                "disposition": "observation", "reason": "zero_haul_observation",
                "detail": "stale move",
            })
            return out

        with (
            mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", self.db_path),
            mock.patch("travian.config.SERVER", SERVER),
            mock.patch("travian.store.load", return_value={"params": {"dead_farm": {"exclude_natars": False}}}),
            mock.patch.object(fd, "classify_rows", side_effect=classify_with_stale_move),
            mock.patch.object(fd, "_read_lists", side_effect=fake_read),
            mock.patch.object(fd, "_delete", side_effect=fake_delete),
            mock.patch.object(fd, "_add_row", side_effect=fake_add),
        ):
            fd._LAST_RUN["at"] = 0.0
            summary = fd.run_disposition(
                object(),
                slots,
                lists,
                {"2263": "farm", "1743": "farm"},
                {},
                now=2000.0,
            )
        self.assertEqual(deleted, [(2263, 10)])
        self.assertEqual(added, [])
        self.assertEqual(len(summary["moved"]), 1)
        self.assertTrue(
            str(self.store.get_target(SERVER, 14467)["fail_reason"]).startswith(f"{OBS_RESTARTED}:")
        )

    def test_completed_residence_does_not_block_wall_followup_catapult(self) -> None:
        self._seed_target(
            10003, 112, 106,
            state="scouted_ready",
            has_defenders=0,
            wall_level=1,
            residence_level=0,
            palace_level=0,
            command_center_level=0,
            fail_reason="observation_wall_target",
        )
        now = 100000.0
        self.store.record_catapult_mission(
            SERVER,
            target_village_id=10003,
            source_village_id=16572,
            target_x=112,
            target_y=106,
            building_type="residence",
            building_gid=25,
            initial_level=7,
            catapults_sent=13,
            escort_unit="t5",
            escort_count=42,
            sent_at=now - 5 * 3600.0,
            eta_at=now - 3600.0,
        )
        self.store.complete_catapult_mission(
            SERVER,
            target_village_id=10003,
            building_type="residence",
            result_level=0,
            status="completed",
            report_id="161672263",
            now=now - 3000.0,
        )
        busy_all = self.store.active_or_recent_catapult_target_ids(SERVER, cooldown_hours=24.0, now=now)
        busy_wall = self.store.active_or_recent_catapult_target_ids(
            SERVER, cooldown_hours=24.0, now=now, building_types=("wall",)
        )
        self.assertIn(10003, busy_all)
        self.assertNotIn(10003, busy_wall)

        t = dict(self.store.get_target(SERVER, 10003), _allow_wall=True, _defense_scout_at=now - 3600.0)
        villages = [VillageSupply(16572, "10-Roman-3C", 112, 100, 1, {"t5": 500, "t7": 100, "t8": 50})]
        plans = plan_catapult_demolitions(
            [t],
            villages,
            busy_target_ids=busy_all,
            busy_wall_target_ids=busy_wall,
            max_distance=100.0,
            max_per_cycle=2,
            now=now,
            max_intel_age_hours=24.0,
            require_fresh_intel=True,
        )
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].building_type, "wall")
        self.assertEqual(plans[0].target_x, 112)
        self.assertEqual(plans[0].target_y, 106)

        # If a wall mission is already in_flight (or sent within cooldown), busy_wall MUST block it.
        self.store.record_catapult_mission(
            SERVER,
            target_village_id=10003,
            source_village_id=16572,
            target_x=112,
            target_y=106,
            building_type="wall",
            building_gid=31,
            initial_level=1,
            catapults_sent=10,
            escort_unit="t5",
            escort_count=10,
            sent_at=now - 100.0,
            eta_at=now + 3600.0,
        )
        busy_wall_after = self.store.active_or_recent_catapult_target_ids(
            SERVER, cooldown_hours=24.0, now=now, building_types=("wall",)
        )
        self.assertIn(10003, busy_wall_after)


if __name__ == "__main__":
    unittest.main()
