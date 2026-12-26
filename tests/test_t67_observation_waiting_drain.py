import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import (
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUT_RES_QUEUED,
    STATE_SCOUTED_READY,
    plan_next_scouts,
)
from travian.modules.observation_scout import (
    OBS_CRANNY,
    OBS_RESTART,
    OBS_WALL,
    run_observation_scouts,
)

SERVER = "https://rog.x1.asia.travian.com"


def _seed_snapshot(db: DeadFarmStore, vid: int, x: int, y: int, pop: int = 300, *, snap_date: str = "2026-12-26", pid: int = 1, pname: str = "Natars", aid=None, aname=None):
    with db._connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO village_snapshots
                (server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name,
                 player_id, player_name, alliance_id, alliance_name, population, is_capital)
            VALUES (?, ?, ?, ?, ?, ?, 5, ?, ?, ?, ?, ?, ?, 0)
            """,
            (SERVER, snap_date, vid, 10000 + vid, x, y, f"v{x}_{y}", pid, pname, aid, aname, pop),
        )


def _seed_target(db: DeadFarmStore, vid: int, x: int, y: int, **updates):
    cand = DeadFarmCandidate(
        village_id=vid, x=x, y=y, tribe_id=5, village_name=f"v{x}_{y}",
        player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
        population=300, inactive_days=3, distance=10.0,
    )
    db.upsert_candidate(SERVER, cand, pending_list_name="auto-dead-waiting", now=1000.0)
    db.update_target(SERVER, vid, **updates)


class ObservationAndWaitingDrainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.sqlite3"
        self.db = DeadFarmStore(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_latest_defense_scout_status_ignores_resource_only_and_uses_newest(self):
        vid = 1001
        _seed_target(self.db, vid, 10, 10, state=STATE_SCOUTED_READY)
        self.db.record_scout_report(
            SERVER, vid, scout_type="defense", scout_sent=1, scout_lost=0,
            has_defenders=1, defenders={"t1": 5}, wall_level=1, residence_level=5,
            palace_level=0, command_center_level=0, wood=None, clay=None, iron=None, crop=None,
            total_resources=None, raw_summary="old def", created_at=2000.0,
        )
        self.db.record_scout_report(
            SERVER, vid, scout_type="defense", scout_sent=1, scout_lost=0,
            has_defenders=0, defenders={}, wall_level=1, residence_level=5,
            palace_level=0, command_center_level=0, wood=None, clay=None, iron=None, crop=None,
            total_resources=None, raw_summary="new clean def", created_at=3000.0,
        )
        self.db.record_scout_report(
            SERVER, vid, scout_type="resources", scout_sent=1, scout_lost=0,
            has_defenders=1, defenders={}, wall_level=None, residence_level=None,
            palace_level=None, command_center_level=None, wood=100, clay=100, iron=100, crop=100,
            total_resources=400, raw_summary="res only", created_at=4000.0,
        )
        st = self.db.latest_defense_scout_status(SERVER)
        self.assertEqual(st[vid], (3000.0, 0))

    def test_zero_haul_obs_with_wall_and_no_res_scout_queues_res_immediately(self):
        vid = 2001
        now = 1_800_000_000.0
        _seed_snapshot(self.db, vid, 89, 121)
        _seed_target(
            self.db, vid, 89, 121,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"zero_haul_cranny:{int(now + 86400)}",
            wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, last_scout_at=now - 3600, next_scout_after=now + 86400, slot_active=0,
        )
        self.db.record_scout_report(
            SERVER, vid, scout_type="defense", scout_sent=1, scout_lost=0,
            has_defenders=0, defenders={}, wall_level=1, residence_level=0,
            palace_level=0, command_center_level=0, wood=None, clay=None, iron=None, crop=None,
            total_resources=None, raw_summary="clean", created_at=now - 3600,
        )
        lists = [{"id": 2260, "name": "觀察", "village_id": 18268}]
        slots = [{"list_id": 2260, "list_name": "觀察", "slot_id": 1, "x": 89, "y": 121, "active": False}]
        out = run_observation_scouts(self.db, SERVER, lists, slots, now=now)
        self.assertIn("89|121:need_res_intel_for_demolition", out["queued"])
        tgt = self.db.get_target(SERVER, vid)
        self.assertEqual(tgt["state"], STATE_SCOUT_RES_QUEUED)
        self.assertIsNone(tgt["next_scout_after"])
        self.assertTrue(str(tgt["fail_reason"]).startswith("zero_haul_cranny:"))

    def test_zero_haul_obs_already_demolished_with_res_scout_does_not_ping_pong(self):
        vid = 2002
        now = 1_800_000_000.0
        _seed_snapshot(self.db, vid, 40, 98)
        _seed_target(
            self.db, vid, 40, 98,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"zero_haul_cranny:{int(now + 86400)}",
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, last_scout_at=now - 86400 * 2, next_scout_after=now + 86400,
            resources_json=json.dumps({"wood": 3500, "clay": 300, "iron": 300, "crop": 3500, "cranny": 3480, "total": 7600}),
            slot_active=0,
        )
        self.db.record_scout_report(
            SERVER, vid, scout_type="resources", scout_sent=1, scout_lost=0,
            has_defenders=0, defenders={}, wall_level=None, residence_level=None,
            palace_level=None, command_center_level=None, wood=3500, clay=300, iron=300, crop=3500,
            total_resources=7600, raw_summary="res", created_at=now - 86400 * 2,
        )
        lists = [{"id": 2261, "name": "觀察", "village_id": 18059}]
        slots = [{"list_id": 2261, "list_name": "觀察", "slot_id": 2, "x": 40, "y": 98, "active": False}]
        out = run_observation_scouts(self.db, SERVER, lists, slots, now=now)
        self.assertEqual(out["queued"], [])
        self.assertNotIn("40|98", out["decisions"])
        self.assertEqual(self.db.get_target(SERVER, vid)["state"], STATE_SCOUT_FAILED_INACTIVE)

    def test_zero_haul_obs_with_res_scout_classifies_cranny_or_demolishes_wall(self):
        now = 1_800_000_000.0
        # Target A: cranny > warehouse_lb -> observation_cranny_gt_warehouse
        _seed_snapshot(self.db, 2003, 10, 20)
        _seed_target(
            self.db, 2003, 10, 20,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"zero_haul_cranny:{int(now + 86400)}",
            wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, last_scout_at=now - 600, next_scout_after=now + 86400,
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 1000, "cranny": 2000, "total": 1300}),
            slot_active=0,
        )
        self.db.record_scout_report(
            SERVER, 2003, scout_type="resources", scout_sent=1, scout_lost=0,
            has_defenders=0, defenders={}, wall_level=None, residence_level=None,
            palace_level=None, command_center_level=None, wood=100, clay=100, iron=100, crop=1000,
            total_resources=1300, raw_summary="res", created_at=now - 600,
        )
        # Target B: cranny <= warehouse_lb and wall=1 -> observation_wall_target
        _seed_snapshot(self.db, 2004, 11, 20)
        _seed_target(
            self.db, 2004, 11, 20,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"zero_haul_cranny:{int(now + 86400)}",
            wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0, last_scout_at=now - 600, next_scout_after=now + 86400,
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 100, "cranny": 400, "total": 400}),
            slot_active=0,
        )
        self.db.record_scout_report(
            SERVER, 2004, scout_type="resources", scout_sent=1, scout_lost=0,
            has_defenders=0, defenders={}, wall_level=None, residence_level=None,
            palace_level=None, command_center_level=None, wood=100, clay=100, iron=100, crop=100,
            total_resources=400, raw_summary="res", created_at=now - 600,
        )
        lists = [{"id": 2260, "name": "觀察", "village_id": 18268}]
        slots = [
            {"list_id": 2260, "list_name": "觀察", "slot_id": 3, "x": 10, "y": 20, "active": False},
            {"list_id": 2260, "list_name": "觀察", "slot_id": 4, "x": 11, "y": 20, "active": False},
        ]
        run_observation_scouts(self.db, SERVER, lists, slots, now=now)
        self.assertTrue(str(self.db.get_target(SERVER, 2003)["fail_reason"]).startswith(OBS_CRANNY))
        self.assertEqual(self.db.get_target(SERVER, 2004)["state"], STATE_SCOUTED_READY)
        self.assertEqual(self.db.get_target(SERVER, 2004)["fail_reason"], OBS_WALL)

    def test_waiting_coords_are_planned_when_subtracted_from_excluded_coords(self):
        vid = 3001
        _seed_target(self.db, vid, -69, 62, state="scout_def_queued", next_scout_after=None, slot_active=0)
        excluded_all = {(-69, 62)}
        self.assertEqual(plan_next_scouts(self.db, SERVER, excluded_coords=excluded_all), [])
        acts = plan_next_scouts(self.db, SERVER, excluded_coords=excluded_all - {(-69, 62)})
        self.assertEqual([(a.x, a.y, a.mode) for a in acts], [(-69, 62, "defense")])

    def test_dead_farm_source_includes_waiting_subtract_and_clean_def_scout_release(self):
        src = (Path(__file__).resolve().parents[1] / "travian" / "automations" / "dead_farm.py").read_text(encoding="utf-8")
        self.assertIn("all_existing_coords", src)
        self.assertIn("- manual_sword_coords", src)
        self.assertIn("- observation_coords", src)
        self.assertIn("- waiting_coords", src)
        self.assertIn("- demolished_wall_res_coords", src)
        self.assertIn("latest_defense_scout_status(server)", src)
        self.assertIn("_obs_clean_released.add(tvid)", src)
        self.assertIn("skipped_growing", src)


if __name__ == "__main__":
    unittest.main()
