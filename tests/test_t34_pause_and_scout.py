"""Tests for T-34 fixes: undersized-wave player lock guard and scout send-form errors."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from travian.automations import dead_farm as dfa
from tests.test_dead_farm_player_pause import PlayerPauseTestBase, slot


class UndersizedWaveLockTests(PlayerPauseTestBase):
    def setUp(self):
        super().setUp()
        from tests.test_dead_farm_player_pause import village, SERVER
        # Source village 200 (manual dead/fat lists) is tribe 1, whose t1 floor is 2.
        self.store.ingest_villages(SERVER, "2026-12-20", [
            village(11, 10, 10, 500, "Wolf"),
            village(12, 11, 10, 500, "Wolf"),
            village(13, 12, 10, 500, "Wolf"),
            village(21, 50, 50, 600, "Bear"),
            village(22, 51, 50, 600, "Bear"),
            village(200, 0, 0, 1632, "me"),
        ])
    def _red(self, troops, haul=0):
        s = slot(3, 301, 10, 10, active=False, icon="3")
        s["village_id"] = 200
        s["troops"] = dict(troops)
        s["last_raid_haul"] = haul
        return s

    def test_red_wipe_from_t1_one_does_not_lock_player(self):
        slots = [self._red({"t1": 1}), slot(1, 302, 11, 10), slot(4, 303, 12, 10)]
        res = self.run_pause(slots)
        self.assertEqual(res["paused"], 0)
        self.assertNotIn(500, self.locks())

    def test_red_wipe_after_restore_to_floor_does_not_lock_player(self):
        # t1=1 wave landed after the row was restored to t1=2 (race at 06:13).
        slots = [self._red({"t1": 2}), slot(1, 302, 11, 10)]
        res = self.run_pause(slots)
        self.assertEqual(res["paused"], 0)
        self.assertNotIn(500, self.locks())

    def test_red_loss_with_adequate_wave_still_locks_player(self):
        slots = [self._red({"t1": 5}), slot(1, 302, 11, 10)]
        res = self.run_pause(slots)
        self.assertIn(500, self.locks())
        self.assertEqual(res["paused"], 1)

    def test_floor_wave_with_loot_is_not_treated_as_wipe(self):
        slots = [self._red({"t1": 2}, haul=30), slot(1, 302, 11, 10)]
        self.run_pause(slots)
        self.assertIn(500, self.locks())


class _Loc:
    def __init__(self, page, sel):
        self.page = page
        self.sel = sel
        self.first = self

    def count(self):
        if "confirmSendTroops" in self.sel:
            return 0 if self.page.missing_confirm else 1
        if "error" in self.sel:
            return 1 if self.page.error else 0
        return 1

    def nth(self, i):
        return self

    def locator(self, sub):
        return _Loc(self.page, sub)

    def check(self):
        pass

    def is_visible(self):
        return True

    def inner_text(self):
        return self.page.error


class _Page:
    def __init__(self, missing_confirm, error=""):
        self.missing_confirm = missing_confirm
        self.error = error

    def locator(self, sel):
        return _Loc(self, sel)

    def wait_for_timeout(self, ms):
        pass


class ScoutSendErrorTests(unittest.TestCase):
    def _send(self, page):
        with patch("travian.modules.patrol._goto"), \
             patch("travian.modules.patrol._set_input"), \
             patch("travian.modules.patrol._click_locator", return_value=True):
            return dfa.send_scout_wave(page, source_village_id=19599, target_x=34, target_y=64,
                                       scout_unit="t4", mode="defense", dry_run=False)

    def test_missing_village_error_is_reported_and_flagged(self):
        res = self._send(_Page(True, "這個座標沒有村莊"))
        self.assertFalse(res["sent"])
        self.assertEqual(res["error"], "這個座標沒有村莊")
        self.assertTrue(res.get("target_missing"))

    def test_missing_confirm_without_error_is_not_target_missing(self):
        res = self._send(_Page(True, ""))
        self.assertEqual(res["error"], "confirm button missing")
        self.assertFalse(res.get("target_missing"))

    def test_confirm_present_sends(self):
        res = self._send(_Page(False))
        self.assertTrue(res["sent"])

    def test_missing_target_marker(self):
        self.assertTrue(dfa._is_missing_target_error("這個座標沒有村莊"))
        self.assertFalse(dfa._is_missing_target_error("confirm button missing"))


if __name__ == "__main__":
    unittest.main()
