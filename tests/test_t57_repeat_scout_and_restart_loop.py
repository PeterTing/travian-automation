from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_scout import (
    ParsedScoutReport,
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUTED_READY,
    apply_scout_report,
    plan_next_scouts,
)
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import (
    OBS_RESTARTED,
    observation_restarted_at,
    run_observation_scouts,
)

SERVER = "https://rog.x1.asia.travian.com"


class TestT57RepeatScoutAndRestartLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_snapshot(self, vid: int, x: int, y: int, name: str = "Natars", pid: int = 1):
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots "
                "(server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, "
                "player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-24', ?, 1, ?, ?, 5, ?, ?, ?, 0, '', 50, 0)",
                (SERVER, vid, x, y, f"{name} {x}|{y}", pid, name),
            )

    def _seed_target(self, vid: int, x: int, y: int, **kwargs):
        self._seed_snapshot(vid, x, y)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets "
                "(server, village_id, x, y, tribe_id, village_name, player_id, player_name, "
                "population, inactive_days, state, farm_list_name, slot_active, updated_at) "
                "VALUES (?, ?, ?, ?, 5, ?, 1, 'Natars', 50, 0, ?, ?, 0, 1000.0)",
                (
                    SERVER, vid, x, y, f"Natars {x}|{y}",
                    kwargs.pop("state", STATE_SCOUTED_READY),
                    kwargs.pop("farm_list_name", "manual:觀察"),
                ),
            )
        if kwargs:
            self.store.update_target(SERVER, vid, **kwargs)

    def test_observation_scout_defers_missing_defense_intel_after_recent_defense_report(self):
        vid = 6769
        self._seed_target(
            vid, 87, 100,
            wall_level=None, residence_level=None, palace_level=None, command_center_level=None,
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 100, "total": 400, "cranny": 200, "lootable": 0}),
            last_scout_at=1000.0,
            next_scout_after=None,
        )
        self.store.record_scout_report(
            SERVER, vid, scout_type=SCOUT_MODE_DEFENSE, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, report_id="d1", created_at=900.0,
        )
        self.store.record_scout_report(
            SERVER, vid, scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, wood=100, clay=100, iron=100, crop=100,
            total_resources=400, report_id="r1", created_at=1000.0,
        )
        res = run_observation_scouts(
            self.store, SERVER,
            [{"id": 2260, "name": "觀察"}],
            [{"list_id": 2260, "x": 87, "y": 100}],
            now=1100.0,
            interval_hours=24.0,
        )
        self.assertEqual(res["queued"], [])
        self.assertIn("defer:need_defense_intel:recent_defense_report", res["decisions"]["87|100"])
        t = self.store.get_target(SERVER, vid)
        self.assertEqual(t["state"], STATE_SCOUTED_READY)
        self.assertAlmostEqual(float(t["next_scout_after"]), 900.0 + 24 * 3600.0, places=1)

        # After 24h cooldown expires, it is allowed to request defense intel again.
        res_later = run_observation_scouts(
            self.store, SERVER,
            [{"id": 2260, "name": "觀察"}],
            [{"list_id": 2260, "x": 87, "y": 100}],
            now=900.0 + 24 * 3600.0 + 10.0,
            interval_hours=24.0,
        )
        self.assertEqual(res_later["queued"], ["87|100:need_defense_intel"])

    def test_observation_scout_respects_future_next_scout_after_for_missing_wall_intel(self):
        vid = 6770
        self._seed_target(
            vid, 88, 100,
            wall_level=None, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 100, "total": 400, "cranny": 200, "lootable": 0}),
            last_scout_at=2000.0,
            next_scout_after=50000.0,
        )
        self.store.record_scout_report(
            SERVER, vid, scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, wood=100, clay=100, iron=100, crop=100,
            total_resources=400, report_id="r2", created_at=2000.0,
        )
        res = run_observation_scouts(
            self.store, SERVER,
            [{"id": 2260, "name": "觀察"}],
            [{"list_id": 2260, "x": 88, "y": 100}],
            now=2100.0,
        )
        self.assertEqual(res["queued"], [])
        t = self.store.get_target(SERVER, vid)
        self.assertEqual(float(t["next_scout_after"]), 50000.0)

    def test_apply_scout_report_sets_cooldown_when_all_defense_buildings_none(self):
        vid = 6771
        self._seed_target(
            vid, 89, 100,
            farm_list_name="auto-dead-waiting",
            wall_level=0, residence_level=None, palace_level=None, command_center_level=None,
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 0, "total": 300}),
        )
        rep = ParsedScoutReport(
            scout_type=SCOUT_MODE_DEFENSE,
            scout_sent=1,
            scout_lost=0,
            has_defenders=False,
            defender_unknown=False,
            wall_level=0,
            residence_level=None,
            palace_level=None,
            command_center_level=None,
        )
        apply_scout_report(self.store, SERVER, vid, rep, now=3000.0, rescout_cooldown_hours=24.0)
        t = self.store.get_target(SERVER, vid)
        self.assertAlmostEqual(float(t["next_scout_after"]), 3000.0 + 24 * 3600.0, places=1)
        self.assertEqual(plan_next_scouts(self.store, SERVER, now=3001.0), [])

    @with_natars_allowed
    def test_observation_restarted_ignores_pre_restart_zero_haul_until_new_raids(self):
        vid = 6769
        restarted_at = 20000.0
        self._seed_target(
            vid, 87, 100,
            state="scout_failed_inactive",
            farm_list_name="auto-dead-failed",
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            fail_reason=f"{OBS_RESTARTED}:{int(restarted_at)}",
        )
        self.assertEqual(observation_restarted_at(self.store.get_target(SERVER, vid)), restarted_at)
        # Seed 3 zero-haul raids BEFORE restart
        for i in range(3):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead", source_village_id=18268,
                sent_troops={"t2": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=150, sword_color="green", raided_at=10000.0 + i * 100.0,
            )

        ctx = fd.load_context(self.db_path, SERVER)
        slot = {
            "list_id": 1181, "slot_id": 1, "x": 87, "y": 100, "target_id": vid,
            "target_type": "0", "target_name": "Natars 87|100", "active": False,
            "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t2": 2},
        }
        decisions = fd.classify_rows(
            [{"id": 1181, "name": "dead", "village_id": 18268}],
            [slot], {}, {}, ctx, self.db_path, SERVER,
        )
        self.assertEqual(decisions[0]["reason"], "green_awaiting_surplus_reopen")

        # After 3 NEW zero-haul raids post-restart, a fully demolished target (w=0, r=0, p=0, cc=0)
        # stays disabled on the formal list for cooldown instead of returning to observation.
        for i in range(3):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead", source_village_id=18268,
                sent_troops={"t2": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=150, sword_color="green", raided_at=restarted_at + 100.0 + i * 100.0,
            )
        ctx2 = fd.load_context(self.db_path, SERVER)
        decisions2 = fd.classify_rows(
            [{"id": 1181, "name": "dead", "village_id": 18268}],
            [slot], {}, {}, ctx2, self.db_path, SERVER,
        )
        self.assertEqual(decisions2[0]["disposition"], "special")
        self.assertEqual(decisions2[0]["reason"], "demolished_zero_haul_cooldown")

    def test_manual_optimizer_reopens_observation_restarted_row_with_old_zero_haul(self):
        vid = 6769
        restarted_at = 20000.0
        self._seed_target(
            vid, 87, 100,
            state="scout_failed_inactive",
            farm_list_name="auto-dead-failed",
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            fail_reason=f"{OBS_RESTARTED}:{int(restarted_at)}",
        )
        for i in range(5):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead", source_village_id=18268,
                sent_troops={"t2": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=150, sword_color="green", raided_at=10000.0 + i * 100.0,
            )
        tgt = self.store.get_target(SERVER, vid)
        plan = build_manual_optimization_plan(
            [{"id": 1181, "name": "dead", "village_id": 18268}],
            [{
                "list_id": 1181, "slot_id": 1, "x": 87, "y": 100, "target_id": vid,
                "target_type": "0", "target_name": "Natars 87|100", "active": False,
                "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t2": 2},
                "distance": 10.0,
            }],
            village_tribes={18268: 3},
            village_pops={18268: 500.0},
            village_coords={18268: (185, 110)},
            village_surplus_budgets={18268: {"t2": 100}},
            target_by_coord={(87, 100): tgt},
            store=self.store,
            server=SERVER,
        )
        reopened = [a for a in plan.actions if a.action == "activate" and a.x == 87 and a.y == 100]
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0].reason, "surplus_reopen")

        # After 3 NEW zero-haul raids post-restart, it is blocked again.
        for i in range(3):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead", source_village_id=18268,
                sent_troops={"t2": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=150, sword_color="green", raided_at=restarted_at + 120.0 + i * 60.0,
            )
        plan2 = build_manual_optimization_plan(
            [{"id": 1181, "name": "dead", "village_id": 18268}],
            [{
                "list_id": 1181, "slot_id": 1, "x": 87, "y": 100, "target_id": vid,
                "target_type": "0", "target_name": "Natars 87|100", "active": False,
                "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t2": 2},
                "distance": 10.0,
            }],
            village_tribes={18268: 3},
            village_pops={18268: 500.0},
            village_coords={18268: (185, 110)},
            village_surplus_budgets={18268: {"t2": 100}},
            target_by_coord={(87, 100): tgt},
            store=self.store,
            server=SERVER,
        )
        self.assertEqual([a for a in plan2.actions if a.action == "activate" and a.x == 87 and a.y == 100], [])


if __name__ == "__main__":
    unittest.main()
