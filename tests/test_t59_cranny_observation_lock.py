from __future__ import annotations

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
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    apply_scout_report,
)
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import (
    OBS_CRANNY,
    OBS_RESTART,
    is_cranny_blocked,
    run_observation_scouts,
    warehouse_lower_bound,
)

SERVER = "https://rog.x1.asia.travian.com"


class TestT59CrannyObservationLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_snapshot(self, vid: int, x: int, y: int, name: str = "Natars", pid: int = 1, aid: int = 0, aname: str = ""):
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots "
                "(server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, "
                "player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-24', ?, 1, ?, ?, 5, ?, ?, ?, ?, ?, 200, 0)",
                (SERVER, vid, x, y, f"{name} {x}|{y}", pid, name, aid, aname),
            )

    def _seed_target(self, vid: int, x: int, y: int, **kwargs):
        self._seed_snapshot(vid, x, y)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets "
                "(server, village_id, x, y, tribe_id, village_name, player_id, player_name, "
                "population, inactive_days, state, farm_list_name, slot_active, updated_at) "
                "VALUES (?, ?, ?, ?, 5, ?, 1, 'Natars', 200, 0, ?, ?, 0, 1000.0)",
                (
                    SERVER, vid, x, y, f"Natars {x}|{y}",
                    kwargs.pop("state", STATE_SCOUT_FAILED_INACTIVE),
                    kwargs.pop("farm_list_name", "manual:觀察"),
                ),
            )
        if kwargs:
            self.store.update_target(SERVER, vid, **kwargs)

    def _add_scout_report(self, vid: int, report_id: str, scout_type: str, created_at: float, **kw):
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO scout_reports "
                "(server, village_id, report_id, scout_type, scout_sent, scout_lost, has_defenders, "
                "wall_level, residence_level, palace_level, command_center_level, wood, clay, iron, crop, "
                "total_resources, created_at) "
                "VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    SERVER, vid, report_id, scout_type, kw.get("has_defenders", 0),
                    kw.get("wall_level"), kw.get("residence_level"), kw.get("palace_level"),
                    kw.get("command_center_level"), kw.get("wood"), kw.get("clay"),
                    kw.get("iron"), kw.get("crop"), kw.get("total_resources"), created_at,
                ),
            )

    def test_disposition_keeps_cranny_blocked_target_in_observation_despite_haul(self):
        vid = 17288
        self._seed_target(vid, 48, 105, fail_reason=f"{OBS_CRANNY}:10000")
        ctx = fd.load_context(self.db_path, SERVER)
        lists = [
            {"id": 2189, "name": "dead-h", "village_id": 18268, "village": "02"},
            {"id": 2260, "name": "觀察", "village_id": 18268, "village": "02"},
        ]
        # Case 1: inside 觀察 with positive green haul -> stays in observation.
        obs_slot = {
            "list_id": 2260, "slot_id": 11, "x": 48, "y": 105, "target_id": vid,
            "target_type": "0", "target_name": "Natars 48|105", "active": False,
            "running": 0, "icon": "1", "last_raid_haul": 34, "troops": {"t4": 1},
        }
        # Case 2: active outside 觀察 with positive haul -> disposition=observation (deactivate & move).
        active_orig = {
            "list_id": 2189, "slot_id": 10, "x": 48, "y": 105, "target_id": vid,
            "target_type": "0", "target_name": "Natars 48|105", "active": True,
            "running": 3, "icon": "1", "last_raid_haul": 48, "troops": {"t4": 1},
        }
        # Case 3: inactive outside 觀察 with observation copy and positive haul -> still observation.
        inactive_orig = {
            "list_id": 2189, "slot_id": 12, "x": 48, "y": 105, "target_id": None,
            "target_type": "0", "target_name": "Natars 48|105", "active": False,
            "running": 0, "icon": "1", "last_raid_haul": 28, "troops": {"t4": 1},
        }
        decisions = fd.classify_rows(lists, [obs_slot, active_orig, inactive_orig], {}, {}, ctx, self.db_path, SERVER)
        by_sid = {d["slot_id"]: (d["disposition"], d["reason"]) for d in decisions}
        self.assertEqual(by_sid[11], ("observation", "zero_haul_observation"))
        self.assertEqual(by_sid[10], ("observation", "zero_haul_observation"))
        self.assertEqual(by_sid[12], ("observation", "zero_haul_observation"))

    def test_disposition_asi_delete_still_beats_cranny_observation(self):
        vid = 9999
        self._seed_target(vid, 10, 10, fail_reason=f"{OBS_CRANNY}:10000")
        ctx = fd.load_context(self.db_path, SERVER)
        ctx["own_aids"] = {19}
        ctx["owners"][vid] = {"player_id": 77, "player_name": "mate", "alliance_id": 19, "alliance_name": "ASI"}
        lists = [{"id": 2189, "name": "dead-h", "village_id": 18268, "village": "02"}]
        sl = {
            "list_id": 2189, "slot_id": 1, "x": 10, "y": 10, "target_id": vid,
            "target_type": "1", "target_name": "mate", "active": True,
            "running": 0, "icon": "1", "last_raid_haul": 10, "troops": {"t4": 1},
        }
        decisions = fd.classify_rows(lists, [sl], {}, {}, ctx, self.db_path, SERVER)
        self.assertEqual((decisions[0]["disposition"], decisions[0]["reason"]), ("delete", "own_alliance_asi"))

    def test_manual_optimizer_deactivates_and_blocks_reopen_for_cranny_target_with_haul(self):
        vid = 17288
        self._seed_target(
            vid, 48, 105,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0,
            fail_reason=f"{OBS_CRANNY}:10000",
        )
        tgt = self.store.get_target(SERVER, vid)
        lists = [
            {"id": 2189, "name": "dead-h", "village_id": 18268, "village": "02"},
            {"id": 2260, "name": "觀察", "village_id": 18268, "village": "02"},
        ]
        # Active row hauling 48 -> must be deactivated.
        plan_act = build_manual_optimization_plan(
            lists,
            [{
                "list_id": 2189, "slot_id": 100420, "x": 48, "y": 105, "target_id": vid,
                "target_type": "0", "target_name": "Natars 48|105", "active": True,
                "running": 0, "icon": "1", "last_raid_haul": 48, "troops": {"t4": 1},
                "distance": 10.0,
            }],
            village_tribes={18268: 3},
            village_pops={18268: 500.0},
            village_coords={18268: (50, 100)},
            village_surplus_budgets={18268: {"t4": 500}},
            target_by_coord={(48, 105): tgt},
            store=self.store,
            server=SERVER,
        )
        deact = [a for a in plan_act.actions if a.action == "deactivate" and a.x == 48 and a.y == 105]
        self.assertEqual(len(deact), 1)
        self.assertEqual(deact[0].reason, "zero_haul_cranny")

        # Inactive row with obs copy hauling 34 (green or cleared-sword yellow) -> never reopened.
        for icon in ("1", "2"):
            plan_off = build_manual_optimization_plan(
                lists,
                [
                    {
                        "list_id": 2189, "slot_id": 100420, "x": 48, "y": 105, "target_id": vid,
                        "target_type": "0", "target_name": "Natars 48|105", "active": False,
                        "running": 0, "icon": icon, "last_raid_haul": 34, "troops": {"t4": 1},
                        "distance": 10.0,
                    },
                    {
                        "list_id": 2260, "slot_id": 112999, "x": 48, "y": 105, "target_id": vid,
                        "target_type": "0", "target_name": "Natars 48|105", "active": False,
                        "running": 0, "icon": "1", "last_raid_haul": 34, "troops": {"t4": 1},
                        "distance": 10.0,
                    },
                ],
                village_tribes={18268: 3},
                village_pops={18268: 500.0},
                village_coords={18268: (50, 100)},
                village_surplus_budgets={18268: {"t4": 500}},
                target_by_coord={(48, 105): tgt},
                store=self.store,
                server=SERVER,
            )
            self.assertEqual([a for a in plan_off.actions if a.action == "activate"], [])

    def test_rescout_preserves_cranny_reason_until_fresh_scout_proves_otherwise(self):
        vid = 17288
        old_ts = 10000.0
        self._seed_target(
            vid, 48, 105,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0,
            resources_json=json.dumps({"wood": 3107, "clay": 2709, "iron": 905, "crop": 4177, "cranny": 4200, "lootable": 0, "total": 10898}),
            last_scout_at=old_ts,
            next_scout_after=old_ts + 24 * 3600.0,
            fail_reason=f"{OBS_CRANNY}:{old_ts:.0f}",
        )
        self._add_scout_report(vid, "r1", "resources", old_ts, wood=3107, clay=2709, iron=905, crop=4177, total_resources=10898)
        lists = [{"id": 2260, "name": "觀察", "village_id": 18268, "village": "02"}]
        slots = [{"list_id": 2260, "slot_id": 1, "x": 48, "y": 105, "active": False}]

        # 1. Due for periodic rescout: queued for defense scout, fail_reason MUST stay OBS_CRANNY.
        now = old_ts + 25 * 3600.0
        out = run_observation_scouts(self.store, SERVER, lists, slots, now=now)
        self.assertIn("48|105", out["queued"])
        t1 = self.store.get_target(SERVER, vid)
        self.assertEqual(t1["state"], STATE_SCOUT_DEF_QUEUED)
        self.assertTrue(is_cranny_blocked(t1))
        self.assertEqual(t1["fail_reason"], f"{OBS_CRANNY}:{old_ts:.0f}")

        # 2. Defense scout returns: fail_reason MUST remain OBS_CRANNY.
        apply_scout_report(
            self.store, SERVER, vid,
            ParsedScoutReport(
                scout_type=SCOUT_MODE_DEFENSE, scout_sent=1, scout_lost=0,
                has_defenders=False, defender_unknown=False, wall_level=0, residence_level=0,
                palace_level=0, command_center_level=0,
            ),
            now=now + 60.0,
        )
        t2 = self.store.get_target(SERVER, vid)
        self.assertTrue(is_cranny_blocked(t2))

        # 3. Resource scout returns with lootable=0: MUST preserve OBS_CRANNY rather than overwrite with zero_haul_cranny.
        apply_scout_report(
            self.store, SERVER, vid,
            ParsedScoutReport(
                scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
                has_defenders=False, defender_unknown=False, wood=3107, clay=2709, iron=905, crop=4177,
                total_resources=10898, cranny_capacity=4200, lootable_resources=0,
            ),
            now=now + 120.0,
        )
        t3 = self.store.get_target(SERVER, vid)
        self.assertTrue(is_cranny_blocked(t3))

        # 4. Fresh resource scout proves cranny <= warehouse_lb (wood=4100 -> lb=5000 >= cranny=4200): unlocks to restart_ready.
        new_ts = now + 300.0
        self._add_scout_report(vid, "r2", "resources", new_ts, wood=4100, clay=2709, iron=905, crop=4177, total_resources=11891)
        self.store.update_target(
            SERVER, vid,
            state="scouted_ready",
            resources_json=json.dumps({"wood": 4100, "clay": 2709, "iron": 905, "crop": 4177, "cranny": 4200, "lootable": 0, "total": 11891}),
            last_scout_at=new_ts,
        )
        out2 = run_observation_scouts(self.store, SERVER, lists, slots, now=new_ts + 10.0)
        self.assertIn("restart:no_defense", out2["decisions"].get("48|105", ""))
        t4 = self.store.get_target(SERVER, vid)
        self.assertFalse(is_cranny_blocked(t4))
        self.assertTrue(str(t4["fail_reason"] or "").startswith(OBS_RESTART))

    def test_warehouse_lower_bound_boundaries(self):
        self.assertEqual(warehouse_lower_bound({"wood": 519, "clay": 519, "iron": 378, "crop": 12136}), 800)
        self.assertEqual(warehouse_lower_bound({"wood": 800, "clay": 0, "iron": 0}), 800)
        self.assertEqual(warehouse_lower_bound({"wood": 3107, "clay": 2709, "iron": 905}), 4000)
        self.assertEqual(warehouse_lower_bound({"wood": 4000, "clay": 0, "iron": 0}), 4000)
        self.assertEqual(warehouse_lower_bound({"wood": 4001, "clay": 0, "iron": 0}), 5000)
