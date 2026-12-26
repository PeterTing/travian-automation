"""Regression tests for T-66 verified live bugs (2026-12-26 08:13 patrol):
1. Catapult planner must never launch during STATE_SCOUT_RES_QUEUED or before cranny/resource
   intel arrives, and must block cranny > warehouse targets (110|97, 96|126, 10 in-flight waves).
2. Observation targets locked by zero_haul_cranny or raid_*_sword must not immediately bounce
   back to observation_restart_ready on stale pre-lockout resource reports (31|100, 40|98, 32|58).
3. DeadFarmStore.trailing_green_zero_since counts only post-restart deduplicated zero-haul raids.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_catapult import (
    ELIGIBLE_CATAPULT_STATES,
    cranny_intel_block_reason,
    plan_catapult_demolitions,
)
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_planner import VillageSupply
from travian.modules.dead_farm_scout import STATE_SCOUT_FAILED_INACTIVE, STATE_SCOUT_RES_QUEUED, STATE_SCOUTED_READY
from travian.modules.observation_scout import OBS_RESTART, run_observation_scouts

SERVER = "https://rog.x1.asia.travian.com"


class TestT66CatapultCrannyAndObservationPingPong(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)
        self.supply = VillageSupply(
            village_id=16572,
            name="10-Roman-3C",
            x=126,
            y=110,
            tribe=1,
            available_troops={"t5": 300, "t8": 40, "t7": 20},
            smithy_levels={},
            population=900,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_snapshot(self, vid: int, x: int, y: int) -> None:
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots "
                "(server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, "
                "player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-26', ?, 1, ?, ?, 5, ?, 1, 'Natars', NULL, '', 350, 0)",
                (SERVER, vid, x, y, f"Natars {x}|{y}"),
            )

    def _seed_target(self, vid: int, x: int, y: int, **updates) -> dict:
        self._seed_snapshot(vid, x, y)
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid, x=x, y=y, tribe_id=5, village_name=f"Natars {x}|{y}",
                player_id=1, player_name="Natars", alliance_id=None, alliance_name=None,
                population=350, inactive_days=0, distance=15.0,
            ),
            pending_list_name="manual:觀察",
            now=1000.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)
        return self.store.get_target(SERVER, vid)

    def test_scout_res_queued_never_eligible_for_catapult(self) -> None:
        self.assertNotIn(STATE_SCOUT_RES_QUEUED, ELIGIBLE_CATAPULT_STATES)
        t = self._seed_target(
            9969, 110, 97,
            state=STATE_SCOUT_RES_QUEUED,
            has_defenders=0,
            residence_level=4,
            wall_level=1,
            fail_reason="",
        )
        t["_defense_scout_at"] = 10000.0
        plans = plan_catapult_demolitions(
            [t], [self.supply], max_per_cycle=5, now=10100.0,
            require_fresh_intel=True, require_cranny_intel=True,
        )
        self.assertEqual(plans, [])

    def test_cranny_intel_gate_blocks_missing_and_cranny_gt_warehouse(self) -> None:
        # Missing cranny intel deferred when require_cranny_intel=True.
        t_miss = self._seed_target(
            8649, 72, -77,
            state=STATE_SCOUTED_READY, has_defenders=0, residence_level=9, wall_level=1,
            fail_reason="", resources_json=None,
        )
        t_miss["_defense_scout_at"] = 10000.0
        self.assertEqual(cranny_intel_block_reason(t_miss, require_cranny_intel=True), "missing_cranny_intel")
        self.assertEqual(
            plan_catapult_demolitions(
                [t_miss], [self.supply], now=10100.0, require_fresh_intel=True, require_cranny_intel=True,
            ),
            [],
        )

        # Cranny > warehouse lower bound always blocked without prior WCI haul.
        t_block = self._seed_target(
            12819, 96, 126,
            state=STATE_SCOUTED_READY, has_defenders=0, residence_level=6, wall_level=1,
            fail_reason="",
            resources_json=json.dumps({"wood": 364, "clay": 843, "iron": 509, "crop": 3954, "cranny": 3900}),
        )
        t_block["_defense_scout_at"] = 10000.0
        t_block["_ever_hauled"] = False
        self.assertEqual(cranny_intel_block_reason(t_block, require_cranny_intel=True), "cranny_gt_warehouse")
        self.assertEqual(
            plan_catapult_demolitions(
                [t_block], [self.supply], now=10100.0, require_fresh_intel=True, require_cranny_intel=True,
            ),
            [],
        )

        # Cranny <= warehouse lower bound proceeds.
        t_ok = self._seed_target(
            7806, 95, 115,
            state=STATE_SCOUTED_READY, has_defenders=0, residence_level=1, wall_level=0,
            fail_reason="",
            resources_json=json.dumps({"wood": 562, "clay": 548, "iron": 570, "crop": 435, "cranny": 260}),
        )
        t_ok["_defense_scout_at"] = 10000.0
        t_ok["_ever_hauled"] = False
        self.assertIsNone(cranny_intel_block_reason(t_ok, require_cranny_intel=True))
        plans = plan_catapult_demolitions(
            [t_ok], [self.supply], now=10100.0, require_fresh_intel=True, require_cranny_intel=True,
        )
        self.assertEqual([p.target_village_id for p in plans], [7806])

    def test_zero_haul_and_sword_locked_obs_targets_do_not_bounce_on_stale_res_report(self) -> None:
        now = 1798245000.0
        old_res_ts = now - 60 * 3600.0  # 60h ago (like 12-23 report on 31|100, 40|98)

        # 31|100: zero_haul_cranny with stale res report -> must NOT emit observation_restart_ready.
        self._seed_target(
            17011, 31, 100,
            state=STATE_SCOUT_FAILED_INACTIVE,
            has_defenders=0, wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            fail_reason=f"zero_haul_cranny:{int(now + 3600)}",
            last_scout_at=old_res_ts,
            next_scout_after=now + 3600.0,
            resources_json=json.dumps({"wood": 2404, "clay": 2404, "iron": 1506, "crop": 2408, "cranny": 2400}),
        )
        self.store.record_scout_report(
            SERVER, 17011, report_id="r31", scout_type="resources",
            wood=2404, clay=2404, iron=1506, crop=2408, total_resources=8722, created_at=old_res_ts,
        )

        # 32|58: raid_red_sword with stale res report -> must NOT emit observation_restart_ready.
        self._seed_target(
            16647, 32, 58,
            state=STATE_SCOUT_FAILED_INACTIVE,
            has_defenders=1, wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            fail_reason="raid_red_sword",
            last_scout_at=old_res_ts,
            next_scout_after=now + 3600.0,
            resources_json=json.dumps({"wood": 1221, "clay": 1165, "iron": 1222, "crop": 1255, "cranny": 1200}),
        )
        self.store.record_scout_report(
            SERVER, 16647, report_id="r32", scout_type="resources",
            wood=1221, clay=1165, iron=1222, crop=1255, total_resources=4863, created_at=old_res_ts,
        )

        # 125|103: residence + wall demolished, fail_reason cleared -> MUST restart.
        self._seed_target(
            16498, 125, 103,
            state=STATE_SCOUTED_READY,
            has_defenders=0, wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            fail_reason="",
            last_scout_at=now - 3600.0,
            next_scout_after=None,
            resources_json=json.dumps({"wood": 877, "clay": 593, "iron": 1146, "crop": 1257, "cranny": 1200}),
        )
        self.store.record_scout_report(
            SERVER, 16498, report_id="r125", scout_type="resources",
            wood=877, clay=593, iron=1146, crop=1257, total_resources=3873, created_at=now - 3600.0,
        )

        lists = [
            {"id": 2261, "name": "觀察", "village_id": 18059},
            {"id": 2263, "name": "觀察", "village_id": 16572},
        ]
        slots = [
            {"list_id": 2261, "x": 31, "y": 100, "active": False},
            {"list_id": 2261, "x": 32, "y": 58, "active": False},
            {"list_id": 2263, "x": 125, "y": 103, "active": False},
        ]
        out = run_observation_scouts(self.store, SERVER, lists, slots, now=now)
        self.assertNotIn("31|100", out["decisions"])
        self.assertNotIn("32|58", out["decisions"])
        self.assertTrue(str(self.store.get_target(SERVER, 17011)["fail_reason"]).startswith("zero_haul_cranny:"))
        self.assertEqual(self.store.get_target(SERVER, 16647)["fail_reason"], "raid_red_sword")
        self.assertTrue(str(self.store.get_target(SERVER, 16498)["fail_reason"]).startswith(f"{OBS_RESTART}:"))

    def test_trailing_green_zero_since_ignores_pre_restart_and_dedupes(self) -> None:
        self._seed_target(14467, 82, 125)
        restarted_at = 2000.0
        with self.store._connect() as conn:
            # Two pre-restart zero raids
            for ts in (1500.0, 1600.0):
                conn.execute(
                    "INSERT INTO raid_history (server, village_id, farm_list_name, source_village_id, "
                    "sent_troops_json, haul_wood, haul_clay, haul_iron, haul_crop, haul_total, "
                    "carry_capacity, sword_color, raided_at) VALUES (?, 14467, 'dead', 16572, '{}', 0,0,0,0,0, 100, 'green', ?)",
                    (SERVER, ts),
                )
            # One post-restart zero raid duplicated across two lists at the same whole second
            for _ in range(2):
                conn.execute(
                    "INSERT INTO raid_history (server, village_id, farm_list_name, source_village_id, "
                    "sent_troops_json, haul_wood, haul_clay, haul_iron, haul_crop, haul_total, "
                    "carry_capacity, sword_color, raided_at) VALUES (?, 14467, 'dead', 16572, '{}', 0,0,0,0,0, 100, 'green', ?)",
                    (SERVER, 2100.0),
                )
        self.assertEqual(self.store.trailing_green_zero_since(SERVER, 14467, restarted_at), 1)

        # Positive haul breaks the streak
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO raid_history (server, village_id, farm_list_name, source_village_id, "
                "sent_troops_json, haul_wood, haul_clay, haul_iron, haul_crop, haul_total, "
                "carry_capacity, sword_color, raided_at) VALUES (?, 14467, 'dead', 16572, '{}', 10,0,0,0,10, 100, 'green', ?)",
                (SERVER, 2200.0),
            )
        self.assertEqual(self.store.trailing_green_zero_since(SERVER, 14467, restarted_at), 0)
        self.assertIn(14467, self.store.villages_with_positive_wci_haul(SERVER))


if __name__ == "__main__":
    unittest.main()
