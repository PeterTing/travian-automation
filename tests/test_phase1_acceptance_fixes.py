"""Tests for Phase 1 acceptance fixes (6 architectural invariants)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_farm_round import NOW, RoundCase, row
from travian.modules import farm_rules as rules
from travian.modules.dead_farm_catapult import CatapultPlan, send_catapult_attack
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.farm_list_ui import is_oasis_ordered_first
from travian.modules.farm_send import _list_kind_for_priority, is_standby_farm_list
from travian.modules.troop_snapshot import TroopSnapshot


class TestUnifiedParkedClassifier(unittest.TestCase):
    def test_holding_and_standby_by_purpose_never_active_zero(self):
        # Holding lists
        for name in ("觀察", "山洞大於倉庫", "auto-dead-waiting", "auto-dead-pending", "auto-dead-failed", "next target", "wait scout", "wait-scout", "scout"):
            self.assertTrue(rules.is_holding_list_name(name), name)
        # Active-0 oasis and regular farm lists are NEVER holding
        for name in ("oasis-1", "oasis-2", "11 mins timer", "wood-crop", "brick-iron", "dead", "fat", "auto-dead-1-10", "auto-dead-probe"):
            self.assertFalse(rules.is_holding_list_name(name), name)
        # Standby vs manual holding distinction
        self.assertTrue(is_standby_farm_list("auto-dead-waiting"))
        self.assertTrue(is_standby_farm_list("觀察"))
        self.assertTrue(is_standby_farm_list("山洞大於倉庫"))
        self.assertFalse(is_standby_farm_list("oasis-1"))
        self.assertFalse(is_standby_farm_list("wait-scout"))

    def test_oasis_detection_by_type_3_and_name(self):
        slot_type3 = {"order": 0, "target_name": "Occupied Oasis", "target_type": "3"}
        self.assertEqual(rules.is_oasis_row(slot_type3), (True, "type"))
        self.assertEqual(rules.classify_list([slot_type3])[0], "oasis")
        # DOM fallback losing blank name on oasis-1 still classified as oasis by list name
        self.assertTrue(rules.is_oasis_list({"id": 483, "name": "oasis-1"}, [{"order": 0, "target_name": "(-140|153)"}]))
        self.assertEqual(
            rules.classify_list_purpose({"id": 483, "name": "oasis-1", "village_id": 17314}, [{"order": 0, "active": False, "target_name": ""}], disabled_village_ids={11607}),
            "oasis",
        )
        self.assertEqual(
            rules.classify_list_purpose({"id": 14, "name": "oasis", "village_id": 11607}, [{"order": 0, "active": False, "target_name": ""}], disabled_village_ids={11607}),
            "disabled_village",
        )

    def test_verify_live_invariants_item11_catches_zero_active_oasis(self):
        import scripts.verify_live_invariants as vli

        fl = {
            "id": 483,
            "name": "oasis-1",
            "ownerVillage": {"id": 17314},
            "lastStartedTime": 0,
            "slots": [{"id": 1, "isActive": False}, {"id": 2, "isActive": False}],
        }
        self.assertTrue(vli._is_oasis_list(fl))
        self.assertFalse(vli._is_holding_list(fl))
        self.assertFalse(vli._is_disabled_village(17314))


class TestNoOldTroopEstimatorFallback(RoundCase):
    def test_plan_village_requires_total_owned_when_flag_set(self):
        rows = [row(2, 10, 0, active=False, distance=5.0)]
        plan = rules.plan_village(rows, 7, {"t4": 500, "t5": 500, "t6": 500}, total_owned=None, require_total_owned=True)
        self.assertEqual(plan["unread"], "troop_snapshot_missing")
        self.assertEqual(plan["open"], [])
        self.assertEqual(plan["close"], [])

    def test_round_skips_village_when_statistics_snapshot_missing(self):
        self.lists = [{"id": 483, "name": "oasis-1", "village_id": 500, "order": 0}]
        self.slots = [
            row(483, 10, 0, active=True, distance=5.0),
            row(483, 11, 1, active=False, distance=6.0),
        ]
        # Empty total in snapshot -> must NOT fall back to old estimator (no closes, no opens)
        self.troop_snapshot_override = TroopSnapshot(total={}, home={500: {"t4": 2, "t5": 2, "t6": 2}}, tribes={})
        res = self.run_round()
        self.assertEqual(self.calls["close"], [])
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(res["lists_skipped"], [])


class TestStartupOpensClosedOasisRows(RoundCase):
    def test_startup_round_opens_closed_oasis_rows_closest_first(self):
        self.lists = [{"id": 483, "name": "oasis-1", "village_id": 500, "order": 0}]
        self.slots = [
            row(483, 10, 0, active=False, distance=1.0),
            row(483, 11, 1, active=False, distance=2.5),
        ]
        self.home = {"t4": 500, "t5": 500, "t6": 500}
        res = self.run_round(startup=True)
        self.assertEqual(res["lists_skipped"], [])
        self.assertEqual(self.calls["open"], ["s48310", "s48311"])


class TestMissingMapPruneUsesUpdateTarget(unittest.TestCase):
    def test_update_target_excludes_missing_map_target(self):
        with tempfile.TemporaryDirectory() as td:
            db = DeadFarmStore(Path(td) / "df.sqlite3")
            server = "https://example.test"
            cand = DeadFarmCandidate(
                village_id=999, x=-112, y=-8, tribe_id=1, village_name="Gone",
                player_id=1, player_name="P", alliance_id=0, alliance_name="",
                population=50, inactive_days=5, distance=10.0,
            )
            db.upsert_candidate(server, cand)
            updated = db.update_target(server, 999, state="excluded", fail_reason="target_missing")
            self.assertIsNotNone(updated)
            self.assertEqual(updated["state"], "excluded")
            self.assertEqual(updated["fail_reason"], "target_missing")


class TestCatapultEscortUnifiedSnapshot(unittest.TestCase):
    def _plan(self) -> CatapultPlan:
        return CatapultPlan(
            target_village_id=777,
            target_x=-68,
            target_y=48,
            target_village_name="T",
            target_alliance_id=0,
            target_alliance_name="",
            source_village_id=18059,
            source_village_name="07-1C",
            source_tribe=7,
            building_type="wall",
            building_gid=31,
            building_level=2,
            catapults=15,
            escort_unit="t5",
            escort_count=10,
            distance=10.0,
        )

    def test_escort_in_transit_when_affordable_but_home_short(self):
        class FakeLocator:
            def __init__(self, count=1):
                self._count = count
            @property
            def first(self):
                return self
            def wait_for(self, timeout=0):
                return None
            def count(self):
                return self._count

        class FakePage:
            def locator(self, sel):
                return FakeLocator(1)

        with patch("travian.modules.patrol._goto"), \
             patch("travian.modules.patrol.village_on_form", return_value={"mismatch": False}), \
             patch("travian.modules.patrol._home_troops", return_value={"t7": 100, "t5": 8}):
            res = send_catapult_attack(
                FakePage(),
                self._plan(),
                dry_run=False,
                affordable_escort={"t5": 1100},
                min_escort_reserve=5,
            )
        self.assertFalse(res["sent"])
        self.assertTrue(res.get("in_transit"))
        self.assertEqual(res.get("retry_after_s"), 180)
        self.assertIn("escort_in_transit:t5", res["error"])

    def test_escort_unaffordable_in_unified_snapshot_is_not_in_transit(self):
        class FakeLocator:
            @property
            def first(self):
                return self
            def wait_for(self, timeout=0):
                return None

        class FakePage:
            def locator(self, sel):
                return FakeLocator()

        with patch("travian.modules.patrol._goto"), \
             patch("travian.modules.patrol.village_on_form", return_value={"mismatch": False}), \
             patch("travian.modules.patrol._home_troops", return_value={"t7": 100, "t5": 8}):
            res = send_catapult_attack(
                FakePage(),
                self._plan(),
                dry_run=False,
                affordable_escort={"t5": 4},
                min_escort_reserve=0,
            )
        self.assertFalse(res["sent"])
        self.assertFalse(res.get("in_transit", False))
        self.assertIn("insufficient_escort:t5", res["error"])


class TestOasisOrderingConvergence(unittest.TestCase):
    def test_no_self_drag_and_no_flip_when_distance_missing(self):
        # 07-1C live case: 2011 (sort=1, id=2011, d=2.2) before 898 (sort=2, id=898, d=4.1)
        lists = {
            "2011": {"id": 2011, "name": "11 mins timer", "village_id": 18059, "sort_index": 1},
            "898": {"id": 898, "name": "oasis-wood-crop", "village_id": 18059, "sort_index": 2},
            "1787": {"id": 1787, "name": ">5000 tt", "village_id": 18059, "sort_index": 3},
        }
        # DOM fallback rows without distance must NOT flip 2011 vs 898 by list id!
        rows_no_dist = {
            "2011": [{"order": 0, "active": False, "target_name": "", "distance": None}],
            "898": [{"order": 0, "active": True, "target_name": "", "distance": None}],
            "1787": [{"order": 0, "active": True, "target_name": "Barde", "distance": None}],
        }
        ok, moves = is_oasis_ordered_first(lists, rows_no_dist, classify_fn=_list_kind_for_priority)
        self.assertTrue(ok)
        self.assertEqual(moves, [])

    def test_never_emits_self_drag_when_reordering(self):
        lists = {
            "707": {"id": 707, "name": "oasis-2", "village_id": 17314, "sort_index": 1},
            "1691": {"id": 1691, "name": "fat", "village_id": 17314, "sort_index": 2},
            "483": {"id": 483, "name": "oasis-1", "village_id": 17314, "sort_index": 3},
        }
        rows = {
            "707": [{"order": 0, "active": True, "target_name": "", "distance": 14.4}],
            "1691": [{"order": 0, "active": True, "target_name": "Mr", "distance": 109.7}],
            "483": [{"order": 0, "active": False, "target_name": "", "distance": 1.0}],
        }
        ok, moves = is_oasis_ordered_first(lists, rows, classify_fn=_list_kind_for_priority)
        self.assertFalse(ok)
        self.assertTrue(len(moves) >= 1)
        for mv in moves:
            self.assertNotEqual(mv["oasis_list_id"], mv["target_list_id"])

    def test_disabled_village_lists_ignored_consistently(self):
        lists = {
            "225": {"id": 225, "name": "dead", "village_id": 11607, "sort_index": 1},
            "14": {"id": 14, "name": "oasis", "village_id": 11607, "sort_index": 6},
        }
        rows = {
            "225": [{"order": 0, "active": True, "target_name": "V", "distance": 5.0}],
            "14": [{"order": 0, "active": False, "target_name": "", "distance": 7.3}],
        }
        ok, moves = is_oasis_ordered_first(lists, rows, classify_fn=_list_kind_for_priority, disabled_lids={"225", "14"})
        self.assertTrue(ok)
        self.assertEqual(moves, [])


if __name__ == "__main__":
    unittest.main()
