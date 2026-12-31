"""Real-path tests for WriteGateway: ownership, standing rules, atomic moves, and readback quirks."""
from __future__ import annotations

import unittest

from tests.fake_game_page import FakeGamePage
from travian.v2.models import TargetRecord, VillageState
from travian.v2.write_gateway import OwnershipViolationError, RuleViolationError, WriteGateway


class TestV2WriteGateway(unittest.TestCase):
    def setUp(self):
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)
        self.v_roman = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t1": 500, "t3": 9000, "t5": 11572}, home_troops={"t5": 8657})
        self.v_teuton = VillageState(18256, "11-Teuton-2C", 2, 0, 0, total_troops={"t1": 500, "t5": 200}, home_troops={"t1": 500})
        self.v_disabled = VillageState(11607, "00-1C", 6, 0, 0, total_troops={"t4": 500})

    def test_ownership_matrix_blocks_cross_role_writes(self):
        self.page.seed_slot("v2-dead-e20-50", "10|10", {"t5": 2}, active=True)
        # Sender CANNOT edit troops or deactivate rows
        with self.assertRaises(OwnershipViolationError):
            self.gw.set_slot_active("Sender", list_name="v2-dead-e20-50", xy="10|10", active=False)
        # ListOrganizer CANNOT press Start all
        with self.assertRaises(OwnershipViolationError):
            self.gw.press_start_all("ListOrganizer")
        # ListOrganizer CANNOT write DiscoveryScouter's 待偵測
        with self.assertRaises(OwnershipViolationError):
            self.gw.set_slot_active("ListOrganizer", list_name="待偵測", xy="10|10", active=False)
        # QuarantineHandler CANNOT write active dead-farm list
        with self.assertRaises(OwnershipViolationError):
            self.gw.set_slot_active("QuarantineHandler", list_name="v2-dead-e20-50", xy="10|10", active=False)
        self.assertEqual(len(self.gw.refused_writes), 4)

    def test_standing_rules_enforced_in_gateway(self):
        self.page.seed_slot("v2-dead-e20-50", "10|10", {"t1": 2}, active=True)
        # 1. attack < 60 floor >= 2 (Teuton t1 attack=40 -> 1 forbidden!)
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e20-50", xy="10|10", troops={"t1": 1}, village=self.v_teuton)
        # 2. Affordability cap (cannot exceed village owned troops)
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e20-50", xy="10|10", troops={"t1": 999}, village=self.v_teuton)
        # 3. Disabled village 00-1C (11607) forbidden
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e20-50", xy="10|10", troops={"t4": 2}, village=self.v_disabled)
        # 4. ASI forbidden
        asi = TargetRecord("10|10", 10, 10, alliance_id=19, alliance_name="ASI")
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e20-50", xy="10|10", troops={"t1": 2}, village=self.v_teuton, target=asi)
        # 5. KOALA demolition forbidden
        koala = TargetRecord("20|20", 20, 20, alliance_name="KOALA", has_def=0, wall=5)
        with self.assertRaises(RuleViolationError):
            self.gw.send_demolish("Demolisher", source_village=self.v_roman, target=koala, target_building="wall", rams=25, catas=0)
        # 6. Activating a holding/quarantine list is forbidden
        self.page.seed_slot("死羊復活", "30|30", {"t5": 2}, active=False)
        with self.assertRaises(RuleViolationError):
            self.gw.set_slot_active("QuarantineHandler", list_name="死羊復活", xy="30|30", active=True, village=self.v_roman)

    def test_atomic_move_handles_new_slot_id_and_active_persistence(self):
        old_id = self.page.seed_slot("v2-dead-e20-50", "82|-67", {"t5": 4}, active=True)
        # Also simulate UI quirk where destination re-activates after move once!
        self.page.force_active_after_move_once.add("82|-67")
        res = self.gw.atomic_move_slot(
            "ListOrganizer",
            src_list="v2-dead-e20-50",
            dst_list="v2-red-sword",
            xy="82|-67",
            require_inactive=True,
        )
        self.assertTrue(res.ok)
        self.assertNotEqual(res.new_slot_id, old_id, "Travian must mint a new slot_id on move")
        self.assertFalse(res.verified_active, "Destination row must be verified inactive")
        self.assertIsNone(self.page.read_slot_by_xy("v2-dead-e20-50", "82|-67"))
        dst = self.page.read_slot_by_xy("v2-red-sword", "82|-67")
        self.assertIsNotNone(dst)
        self.assertFalse(dst["active"])

    def test_regression_1203_unit_change_readback_mismatch_counts_as_failure(self):
        # 12:03 Patrol #3: #708 t1->t4 (-64|85 stayed t1=396), #1743 t3->t5 (111|104 stayed t3=155)
        self.page.reject_unit_type_change = True
        self.page.seed_slot("#1743", "111|104", {"t3": 155}, active=True)
        res = self.gw.edit_slot_troops(
            "ListOrganizer",
            list_name="#1743",
            xy="111|104",
            troops={"t5": 10},
            village=self.v_roman,
        )
        self.assertFalse(res.ok, "Readback mismatch MUST count as failure, never success")
        self.assertEqual(res.result_kind, "mismatch")
        self.assertIn("readback_mismatch", res.reason)
        self.assertEqual(res.verified_troops, {"t3": 155})
        self.assertEqual(len(self.gw.refused_writes), 1)

    def test_only_losses_enforced_and_verified(self):
        res = self.gw.set_only_losses("ListOrganizer", "v2-dead-e50+", True)
        self.assertTrue(res.ok)
        self.assertTrue(self.page.read_only_losses("v2-dead-e50+"))


if __name__ == "__main__":
    unittest.main()
