"""Unit tests for dead-farm catapult demolition (Residence/Palace/Command Center)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from travian.modules.dead_farm_catapult import (
    BUILDING_GIDS,
    CatapultPlan,
    apply_catapult_report,
    catapults_needed_for_level,
    is_alliance_catapult_allowed,
    is_alliance_raid_allowed,
    parse_catapult_report_html,
    plan_catapult_demolitions,
    select_target_building,
    send_catapult_attack,
)
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_planner import VillageSupply


class AllianceGuardTests(unittest.TestCase):
    def test_asi_hardcoded_blocked_for_raid_and_catapult(self):
        for target in (
            {"alliance_id": 19, "alliance_name": "ASI"},
            {"alliance_id": 19, "alliance_name": ""},
            {"alliance_id": None, "alliance_name": "asi"},
        ):
            # Even if someone tries to allow ASI in config/policies, hardcoded guard wins
            policies = {"ASI": {"raid": True, "catapult": True}, "19": {"raid": True, "catapult": True}}
            self.assertFalse(is_alliance_raid_allowed(target, alliance_policies=policies))
            self.assertFalse(
                is_alliance_catapult_allowed(target, alliance_policies=policies, allowed_alliances="ASI,19")
            )

    def test_koala_raid_allowed_catapult_hardcoded_blocked(self):
        for target in (
            {"alliance_id": 29, "alliance_name": "KOALA"},
            {"alliance_id": 29, "alliance_name": ""},
            {"alliance_id": None, "alliance_name": "koala"},
        ):
            policies = {"KOALA": {"raid": True, "catapult": True}, "29": {"raid": True, "catapult": True}}
            self.assertTrue(is_alliance_raid_allowed(target, alliance_policies=policies))
            self.assertFalse(
                is_alliance_catapult_allowed(target, alliance_policies=policies, allowed_alliances="KOALA,29")
            )

    def test_non_own_alliance_per_alliance_toggles(self):
        t_enemy = {"alliance_id": 6, "alliance_name": "^^"}
        t_pisko = {"alliance_id": 26, "alliance_name": "Pisko"}
        policies = {
            "^^": {"raid": True, "catapult": False},
            "Pisko": {"raid": False, "catapult": True},
        }
        self.assertTrue(is_alliance_raid_allowed(t_enemy, alliance_policies=policies))
        self.assertFalse(is_alliance_catapult_allowed(t_enemy, alliance_policies=policies))
        self.assertFalse(is_alliance_raid_allowed(t_pisko, alliance_policies=policies))
        self.assertTrue(is_alliance_catapult_allowed(t_pisko, alliance_policies=policies))


class CatapultPlanningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "test.sqlite3")
        self.server = "https://rog.x1.asia.travian.com"
        self.villages = [
            VillageSupply(
                village_id=18256,
                name="11-Teuton-2C",
                x=0,
                y=50,
                tribe=2,
                available_troops={"t1": 200, "t6": 100, "t8": 87},
            )
        ]

    def tearDown(self):
        self.tmp.cleanup()

    def test_select_target_building_and_cata_counts(self):
        self.assertEqual(select_target_building({"residence_level": 5}), ("residence", 25, 5))
        self.assertEqual(select_target_building({"palace_level": 10, "residence_level": 2}), ("palace", 26, 10))
        self.assertEqual(select_target_building({"command_center_level": 8}), ("command_center", 44, 8))
        self.assertIsNone(select_target_building({"residence_level": 0, "palace_level": None}))
        self.assertGreaterEqual(catapults_needed_for_level(1), 4)
        self.assertGreater(catapults_needed_for_level(10), catapults_needed_for_level(5))
        self.assertGreater(catapults_needed_for_level(20), catapults_needed_for_level(10))

    def test_planner_filters_asi_koala_defenders_locked_and_dedupes_inflight(self):
        targets = [
            # Eligible unaffiliated target
            {
                "village_id": 101, "x": 5, "y": 66, "village_name": "ValidTarget",
                "alliance_id": None, "alliance_name": None, "state": "scouted_ready",
                "has_defenders": 0, "residence_level": 1, "fail_reason": None, "population": 50,
            },
            # Blocked: ASI
            {
                "village_id": 102, "x": 4, "y": 60, "village_name": "ASITarget",
                "alliance_id": 19, "alliance_name": "ASI", "state": "scouted_ready",
                "has_defenders": 0, "residence_level": 5, "fail_reason": None, "population": 50,
            },
            # Blocked: KOALA
            {
                "village_id": 103, "x": 3, "y": 58, "village_name": "KoalaTarget",
                "alliance_id": 29, "alliance_name": "KOALA", "state": "scouted_ready",
                "has_defenders": 0, "residence_level": 5, "fail_reason": None, "population": 50,
            },
            # Blocked: has_defenders=1
            {
                "village_id": 104, "x": 2, "y": 55, "village_name": "Defended",
                "alliance_id": None, "alliance_name": None, "state": "scouted_ready",
                "has_defenders": 1, "residence_level": 3, "fail_reason": None, "population": 50,
            },
            # Blocked: has_defenders=None (unknown)
            {
                "village_id": 105, "x": 2, "y": 54, "village_name": "UnknownDef",
                "alliance_id": None, "alliance_name": None, "state": "scouted_ready",
                "has_defenders": None, "residence_level": 3, "fail_reason": None, "population": 50,
            },
            # Blocked: locked by zero_haul_cranny
            {
                "village_id": 106, "x": 2, "y": 53, "village_name": "LockedTarget",
                "alliance_id": None, "alliance_name": None, "state": "scouted_ready",
                "has_defenders": 0, "residence_level": 3, "fail_reason": "zero_haul_cranny:999", "population": 50,
            },
        ]
        plans = plan_catapult_demolitions(targets, self.villages, max_per_cycle=5)
        self.assertEqual([p.target_village_id for p in plans], [101])
        self.assertEqual(plans[0].attack_type, "normal")
        self.assertEqual(plans[0].building_gid, BUILDING_GIDS["residence"])

        # Record in-flight mission -> deduped on next plan
        self.store.record_catapult_mission(
            self.server,
            target_village_id=101,
            source_village_id=18256,
            target_x=5,
            target_y=66,
            building_type="residence",
            building_gid=25,
            initial_level=1,
            catapults_sent=4,
            escort_unit="t6",
            escort_count=10,
            sent_at=1000.0,
            eta_at=5000.0,
        )
        busy = self.store.active_or_recent_catapult_target_ids(self.server, cooldown_hours=24.0, now=1500.0)
        plans2 = plan_catapult_demolitions(targets, self.villages, busy_target_ids=busy, max_per_cycle=5)
        self.assertEqual(plans2, [])


class CatapultExecutionAndReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "test.sqlite3")
        self.server = "https://rog.x1.asia.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def test_send_catapult_attack_blocks_koala_and_non_normal(self):
        koala_plan = CatapultPlan(
            target_village_id=201, target_x=10, target_y=10, target_village_name="K",
            target_alliance_id=29, target_alliance_name="KOALA",
            source_village_id=18256, source_village_name="11", source_tribe=2,
            building_type="residence", building_gid=25, building_level=5,
            catapults=8, escort_unit="t6", escort_count=10, distance=10.0, attack_type="normal",
        )
        res = send_catapult_attack(None, koala_plan, dry_run=True)
        self.assertFalse(res["ok"])
        self.assertIn("alliance_catapult_forbidden", res["error"])

        raid_plan = CatapultPlan(
            target_village_id=202, target_x=10, target_y=10, target_village_name="V",
            target_alliance_id=None, target_alliance_name=None,
            source_village_id=18256, source_village_name="11", source_tribe=2,
            building_type="residence", building_gid=25, building_level=5,
            catapults=8, escort_unit="t6", escort_count=10, distance=10.0, attack_type="raid",
        )
        res2 = send_catapult_attack(None, raid_plan, dry_run=True)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["error"], "catapult_must_be_normal_attack")

    def test_parse_and_apply_catapult_reports_zh_and_en(self):
        self.store.upsert_candidates(
            self.server,
            [DeadFarmCandidate(
                village_id=16420, field_id=1, x=5, y=66, tribe_id=1, village_name="Gold",
                player_id=99, player_name="Gold", alliance_id=None, alliance_name=None,
                population=40, inactive_days=5, distance=10.0,
            )],
        )
        self.store.update_target(self.server, 16420, state="scouted_ready", residence_level=10)
        self.store.record_catapult_mission(
            self.server,
            target_village_id=16420, source_village_id=18256, target_x=5, target_y=66,
            building_type="residence", building_gid=25, initial_level=10,
            catapults_sent=23, escort_unit="t6", escort_count=12, sent_at=1000.0, eta_at=2000.0,
        )
        # Partial damage (ZH)
        oc_partial = parse_catapult_report_html("<div>行宮已損毀，等級從 10 降到 3</div>")
        self.assertEqual(len(oc_partial), 1)
        self.assertEqual(oc_partial[0].new_level, 3)
        self.assertFalse(oc_partial[0].destroyed)

        # Destroyed (ZH)
        oc_zh = parse_catapult_report_html("<div>行宮已被摧毀</div>")
        self.assertEqual(len(oc_zh), 1)
        self.assertEqual(oc_zh[0].new_level, 0)
        self.assertTrue(oc_zh[0].destroyed)

        # Destroyed / damaged (EN)
        oc_en = parse_catapult_report_html("<p>Palace damaged from level 8 to level 0</p>")
        self.assertEqual(len(oc_en), 1)
        self.assertEqual(oc_en[0].building_type, "palace")
        self.assertEqual(oc_en[0].new_level, 0)

        upd = apply_catapult_report(self.store, self.server, 16420, oc_zh, report_id="rep1", now=2100.0)
        self.assertEqual(upd, {"residence": 0})
        t = self.store.get_target(self.server, 16420)
        self.assertEqual(t["residence_level"], 0)
        ms = self.store.list_catapult_missions(self.server, status="completed")
        self.assertEqual(len(ms), 1)
        self.assertEqual(ms[0]["result_level"], 0)


if __name__ == "__main__":
    unittest.main()
