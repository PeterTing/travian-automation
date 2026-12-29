"""Regression tests for T-76 root causes:
1. Non-oasis send timeout/backoff & low-troop village home-fit gate (no repeated insufficient-troops spam).
2. Automation clock rescheduled AFTER finish (no back-to-back >interval dead_farm runs).
3. _update_slot_troops_ui virtual-scroll + DOM-click + DOM-verify fallback.
4. Scout backlog cleanup (own-alliance & locked-player states) + scout_res_queued unblocking.
"""

from __future__ import annotations

import inspect
import textwrap
import unittest
from unittest.mock import patch

from travian import schedule
from travian.automations import dead_farm as df
from travian.modules import farm_rules, farm_send


class RescheduleAfterFinishTests(unittest.TestCase):
    def test_reschedules_dead_farm_clock_after_completion(self):
        cfg = {
            "automations": {
                "dead_farm": {"enabled": True, "interval_min": 1800, "interval_max": 3600},
                "farm_list": {"enabled": True, "interval_min": 600, "interval_max": 900},
            },
            "clocks": {"dead_farm": 100.0, "farm_list": 200.0},
        }

        def fake_update(mutator):
            mutator(cfg)

        with patch.object(schedule, "load", return_value=cfg), patch.object(schedule, "update", side_effect=fake_update):
            schedule.reschedule_automation_after_finish("dead_farm", now=5000.0)
            self.assertGreaterEqual(cfg["clocks"]["dead_farm"], 5000.0 + 1800)
            self.assertLessEqual(cfg["clocks"]["dead_farm"], 5000.0 + 3600)
            # farm_list manages its own per-list wake clock and must not be overwritten.
            schedule.reschedule_automation_after_finish("farm_list", now=5000.0)
            self.assertEqual(cfg["clocks"]["farm_list"], 200.0)


class NonOasisSendTimeoutAndLowTroopTests(unittest.TestCase):
    def test_non_oasis_timeout_wider_than_oasis_while_oasis_keeps_11m_kpi(self):
        self.assertGreater(farm_send.NON_OASIS_SEND_REQUEST_TIMEOUT_MS, farm_send.SEND_REQUEST_TIMEOUT_MS)
        self.assertGreater(farm_send.NON_OASIS_TIMEOUT_RETRY_SECONDS[0], farm_send.TIMEOUT_RETRY_SECONDS[1])
        worst_oasis = (
            farm_rules.SEND_HARD_SECONDS
            + farm_send.SEND_REQUEST_TIMEOUT_MS / 1000.0
            + farm_send.TIMEOUT_RETRY_SECONDS[1]
        )
        self.assertLess(worst_oasis, farm_rules.ROW_LIMIT_SECONDS)

    def test_send_lane_tracks_low_troop_villages(self):
        lane = farm_send.SendLane()
        self.assertIsInstance(lane.low_troop_villages, dict)
        self.assertEqual(lane.low_troop_villages, {})

    def test_retired_per_list_sender_never_touches_the_page(self):
        from unittest.mock import MagicMock
        from travian.modules import farm_list, farm_send
        page = MagicMock()
        self.assertFalse(farm_send.send_rows(page, 898, ["101"])["ok"])
        self.assertFalse(farm_list.start_farm_list(page, list_id=898)["started"])
        self.assertEqual(page.mock_calls, [])


class UpdateSlotTroopsUiTests(unittest.TestCase):
    def test_update_slot_troops_ui_scrolls_virtualized_rows_and_has_dom_verify_fallback(self):
        src = textwrap.dedent(inspect.getsource(df._update_slot_troops_ui))
        self.assertIn("_scroll_slot_into_dom", src)
        self.assertIn("_dom_click", src)
        self.assertIn("_dismiss_context_menu", src)
        self.assertIn("_read_slot_troops_from_view", src)
        self.assertIn("_read_slot_troops_from_dom", src)
        self.assertIn('button[type="submit"]:not(.delete)', src)


class ScoutBacklogCleanupTests(unittest.TestCase):
    def test_dead_farm_source_cleans_own_and_locked_backlog_and_unblocks_res_queued(self):
        src = textwrap.dedent(inspect.getsource(df))
        self.assertIn("cleaned scout backlog own_alliance=", src)
        self.assertIn("player_troop_lockout", src)
        self.assertIn("- res_queued_coords", src)
        self.assertIn("- demolished_wall_res_coords", src)
        self.assertIn("max_seconds=150.0", src)


if __name__ == "__main__":
    unittest.main()
