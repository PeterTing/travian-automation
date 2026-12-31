"""Comprehensive verify-after-write tests for EVERY WriteGateway action type.

Enforces Peter's 12:22 standing requirement:
  - Every v2 write action logs intent + inputs + outcome + independent readback.
  - Readback mismatch is ALWAYS treated as failure (ok=False, result_kind='mismatch'), NEVER 'ok'.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.fake_game_page import FakeGamePage
from travian.v2.action_log import ActionLogger
from travian.v2.models import TargetRecord, VillageState
from travian.v2.write_gateway import WriteGateway


class TestV2VerifyAfterWrite(unittest.TestCase):
    def _mk_env(self, tmpdir: str):
        p = Path(tmpdir)
        page = FakeGamePage()
        log = ActionLogger(jsonl_path=p / "actions.jsonl", sqlite_path=p / "actions.db", cycle_id="verify-test")
        gw = WriteGateway(page, action_logger=log)
        village = VillageState(
            village_id=18256,
            name="02",
            tribe=3,
            x=-100,
            y=-20,
            home_troops={"t1": 1000, "t4": 500, "t6": 500, "t7": 50, "t8": 50},
            total_troops={"t1": 1000, "t4": 500, "t6": 500, "t7": 50, "t8": 50},
        )
        target = TargetRecord(xy="-136|-31", x=-136, y=-31, player_id=3812)
        return page, log, gw, village, target

    def _assert_logged(self, log: ActionLogger, action: str, expected_result: str):
        intents = [r for r in log.records if r.action == action and r.phase == "intent"]
        outcomes = [r for r in log.records if r.action == action and r.phase == "outcome"]
        self.assertTrue(intents, f"missing intent log for {action}")
        self.assertTrue(outcomes, f"missing outcome log for {action}")
        self.assertEqual(outcomes[-1].result, expected_result)
        self.assertIn("verified", outcomes[-1].readback)
        self.assertIs(outcomes[-1].readback["verified"], expected_result == "ok")

    def test_all_10_write_actions_verified_ok(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            page, log, gw, village, target = self._mk_env(tmpdir)
            page.seed_slot("auto-dead-1", "-136|-31", {"t4": 184}, active=False)
            page.seed_slot("auto-dead-1", "-135|-30", {"t4": 10}, active=True)

            r1 = gw.press_start_all("Sender")
            self.assertTrue(r1.ok and r1.result_kind == "ok")
            self._assert_logged(log, "press_start_all", "ok")

            r2 = gw.set_only_losses("ListOrganizer", "auto-dead-1", True)
            self.assertTrue(r2.ok and r2.result_kind == "ok")
            self._assert_logged(log, "set_only_losses", "ok")

            r3 = gw.set_slot_active("ListOrganizer", village=village, list_name="auto-dead-1", xy="-136|-31", active=True)
            self.assertTrue(r3.ok and r3.result_kind == "ok")
            self._assert_logged(log, "set_slot_active", "ok")

            r4 = gw.edit_slot_troops("ListOrganizer", village=village, list_name="auto-dead-1", xy="-136|-31", troops={"t4": 300})
            self.assertTrue(r4.ok and r4.result_kind == "ok")
            self._assert_logged(log, "edit_slot_troops", "ok")

            r5 = gw.atomic_move_slot("ListOrganizer", village=village, src_list="auto-dead-1", dst_list="auto-dead-2", xy="-136|-31")
            self.assertTrue(r5.ok and r5.result_kind == "ok")
            self._assert_logged(log, "atomic_move_slot", "ok")

            r6 = gw.add_slot("ListOrganizer", village=village, list_name="auto-dead-2", xy="-130|-30", troops={"t4": 20}, active=False)
            self.assertTrue(r6.ok and r6.result_kind == "ok")
            self._assert_logged(log, "add_slot", "ok")

            r7 = gw.delete_slot("ListOrganizer", village=village, list_name="auto-dead-2", xy="-130|-30")
            self.assertTrue(r7.ok and r7.result_kind == "ok")
            self._assert_logged(log, "delete_slot", "ok")

            r8 = gw.send_scout("DiscoveryScouter", source_village=village, target=target, mode="defense")
            self.assertTrue(r8.ok and r8.result_kind == "ok")
            self._assert_logged(log, "send_scout", "ok")

            r9 = gw.send_demolish("Demolisher", source_village=village, target=target, target_building="Wall", rams=10, catas=5)
            self.assertTrue(r9.ok and r9.result_kind == "ok")
            self._assert_logged(log, "send_demolish", "ok")

            r10 = gw.send_clearing("ListOrganizer", source_village=village, xy="-120|-10", troops={"t6": 50})
            self.assertTrue(r10.ok and r10.result_kind == "ok")
            self._assert_logged(log, "send_clearing", "ok")

    def test_all_10_write_actions_readback_mismatch_is_always_failure(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            page, log, gw, village, target = self._mk_env(tmpdir)
            page.seed_slot("auto-dead-1", "-136|-31", {"t1": 100}, active=False)

            page.fail_start_all_readback = True
            r1 = gw.press_start_all("Sender")
            self.assertFalse(r1.ok)
            self.assertEqual(r1.result_kind, "mismatch")
            self._assert_logged(log, "press_start_all", "mismatch")
            page.fail_start_all_readback = False

            page.fail_only_losses_readback = True
            r2 = gw.set_only_losses("ListOrganizer", "auto-dead-1", True)
            self.assertFalse(r2.ok)
            self.assertEqual(r2.result_kind, "mismatch")
            self._assert_logged(log, "set_only_losses", "mismatch")
            page.fail_only_losses_readback = False

            page.fail_set_active_readback = True
            r3 = gw.set_slot_active("ListOrganizer", village=village, list_name="auto-dead-1", xy="-136|-31", active=True)
            self.assertFalse(r3.ok)
            self.assertEqual(r3.result_kind, "mismatch")
            self._assert_logged(log, "set_slot_active", "mismatch")
            page.fail_set_active_readback = False

            page.reject_unit_type_change = True
            r4 = gw.edit_slot_troops("ListOrganizer", village=village, list_name="auto-dead-1", xy="-136|-31", troops={"t4": 50})
            self.assertFalse(r4.ok)
            self.assertEqual(r4.result_kind, "mismatch")
            self._assert_logged(log, "edit_slot_troops", "mismatch")
            page.reject_unit_type_change = False

            page.force_active_after_move_once.add("-136|-31")
            page.fail_set_active_readback = True
            r5 = gw.atomic_move_slot("ListOrganizer", village=village, src_list="auto-dead-1", dst_list="auto-dead-2", xy="-136|-31")
            self.assertFalse(r5.ok)
            self.assertEqual(r5.result_kind, "mismatch")
            page.fail_set_active_readback = False

            page.fail_add_readback = True
            r6 = gw.add_slot("ListOrganizer", village=village, list_name="auto-dead-2", xy="-130|-30", troops={"t4": 20}, active=False)
            self.assertFalse(r6.ok)
            self.assertEqual(r6.result_kind, "mismatch")
            self._assert_logged(log, "add_slot", "mismatch")
            page.fail_add_readback = False

            page.fail_delete_readback = True
            r7 = gw.delete_slot("ListOrganizer", village=village, list_name="auto-dead-2", xy="-136|-31")
            self.assertFalse(r7.ok)
            self.assertEqual(r7.result_kind, "mismatch")
            self._assert_logged(log, "delete_slot", "mismatch")
            page.fail_delete_readback = False

            page.fail_movement_readback = True
            r8 = gw.send_scout("DiscoveryScouter", source_village=village, target=target, mode="defense")
            self.assertFalse(r8.ok)
            self.assertEqual(r8.result_kind, "mismatch")
            self._assert_logged(log, "send_scout", "mismatch")

            r9 = gw.send_demolish("Demolisher", source_village=village, target=target, target_building="Wall", rams=10, catas=5)
            self.assertFalse(r9.ok)
            self.assertEqual(r9.result_kind, "mismatch")
            self._assert_logged(log, "send_demolish", "mismatch")

            r10 = gw.send_clearing("ListOrganizer", source_village=village, xy="-120|-10", troops={"t6": 50})
            self.assertFalse(r10.ok)
            self.assertEqual(r10.result_kind, "mismatch")
            self._assert_logged(log, "send_clearing", "mismatch")


if __name__ == "__main__":
    unittest.main()
