"""Tests for T-52: oasis grace expiry/consumption and fast clearing for active red rows."""

from __future__ import annotations

import unittest

from travian.modules import farm_rules as rules
from tests.test_farm_round import FarmRound, NOW, row


def _slot(**overrides):
    base = {
        "list_id": 1931,
        "slot_id": "s1",
        "x": 65,
        "y": 42,
        "target_name": "",
        "active": True,
        "icon": "3",
        "raid_at": None,
        "distance": 20.6,
        "troops": {"t4": 1, "t6": 1},
    }
    base.update(overrides)
    return base


class OasisGraceLifecycleTests(unittest.TestCase):
    def test_stale_grace_past_max_age_with_new_red_triggers_clear_not_close_red(self):
        """Regression for (65|42) and (180|147): days-old grace must NOT hijack a new red into close_red."""
        state = rules.normalize_rules({})
        sent = 1_797_700_000.0
        arrive = sent + 10_365.0
        s = _slot(icon="3", raid_at=arrive + 48 * 3600)
        rules.start_grace(state, s, sent, arrive)
        now = arrive + 48 * 3600 + 60.0
        self.assertEqual(rules.grace_status(s, state["grace"][rules.row_key(s)], now), "none")
        self.assertEqual(rules.oasis_row_action(s, state, now), "clear")

    def test_red_report_past_landing_window_within_max_age_triggers_clear(self):
        """A red report 30 minutes after follow-up arrival is a later wave hitting respawned animals, not follow-up failure."""
        state = rules.normalize_rules({})
        sent = 1_797_900_000.0
        arrive = sent + 3600.0
        later_red = _slot(icon="3", raid_at=arrive + rules.GRACE_LANDING_WINDOW + 300)
        rules.start_grace(state, later_red, sent, arrive)
        now = arrive + rules.GRACE_LANDING_WINDOW + 360
        self.assertEqual(rules.grace_status(later_red, state["grace"][rules.row_key(later_red)], now), "none")
        self.assertEqual(rules.oasis_row_action(later_red, state, now), "clear")

    def test_follow_up_red_within_landing_window_still_triggers_close_red(self):
        state = rules.normalize_rules({})
        sent = 1_797_900_000.0
        arrive = sent + 3600.0
        followup_red = _slot(icon="3", raid_at=arrive + 60)
        rules.start_grace(state, followup_red, sent, arrive)
        self.assertEqual(rules.oasis_row_action(followup_red, state, arrive + 120), "close_red")

    def test_prune_rules_drops_expired_grace_and_orphaned_clear_meta(self):
        state = rules.normalize_rules({})
        old_arrive = 1_797_700_000.0
        fresh_arrive = 1_797_900_000.0
        state["grace"]["1931:65:42"] = {"sent_at": old_arrive - 3600, "arrive": old_arrive}
        state["grace"]["898:180:147"] = {"sent_at": fresh_arrive - 3600, "arrive": fresh_arrive}
        state["clear_meta"]["1931:65:42"] = {"animals": {}, "travel_s": 3600, "at": old_arrive - 3600}
        state["clear_meta"]["898:180:147"] = {"animals": {}, "travel_s": 3600, "at": fresh_arrive - 3600}
        now = fresh_arrive + 600.0
        rules.prune_rules(state, now)
        self.assertNotIn("1931:65:42", state["grace"])
        self.assertNotIn("1931:65:42", state["clear_meta"])
        self.assertIn("898:180:147", state["grace"])
        self.assertIn("898:180:147", state["clear_meta"])


class FastClearWaveTests(unittest.TestCase):
    def test_clear_wave_include_slowest_false_omits_escort(self):
        home = {"t4": 1000, "t5": 50, "t6": 40}
        fast = rules.clear_wave(3, {"t4": 1, "t6": 1}, home, ["t4", "t6"], count=120, include_slowest=False)
        self.assertEqual(fast["units"], {"t4": 120})
        self.assertIsNone(fast["slowest"])
        slow = rules.clear_wave(3, {"t4": 1, "t6": 1}, home, ["t4", "t6"], count=120, include_slowest=True)
        self.assertEqual(slow["units"], {"t4": 120, "t6": 1})
        self.assertEqual(slow["slowest"], "t6")


class GreenGraceConsumptionRoundTests(FarmRound):
    def test_green_followup_consumes_grace_and_clear_meta(self):
        self.slots = [
            row(2, 10, 0, icon="1", raid_at=NOW - 100),
            row(2, 11, 1, icon="1", raid_at=NOW - 10),
        ]
        key = rules.row_key(self.slots[1])
        initial_state = {
            "grace": {key: {"sent_at": NOW - 2000, "arrive": NOW - 30}},
            "clear_meta": {key: {"animals": {"bear": 2}, "travel_s": 1970.0, "at": NOW - 2000}},
        }
        self.run_round(state=initial_state, now=NOW)
        self.assertNotIn(key, self.saved_state["grace"])
        self.assertNotIn(key, self.saved_state["clear_meta"])

    def test_stale_grace_in_round_clears_instead_of_closing(self):
        self.slots = [
            row(2, 10, 0, icon="1", raid_at=NOW - 100),
            row(2, 11, 1, icon="3", raid_at=NOW - 60),
        ]
        key = rules.row_key(self.slots[1])
        old_arrive = NOW - 48 * 3600
        initial_state = {
            "grace": {key: {"sent_at": old_arrive - 3600, "arrive": old_arrive}},
            "clear_meta": {key: {"animals": {}, "travel_s": 3600.0, "at": old_arrive - 3600}},
        }
        self.run_round(state=initial_state, now=NOW)
        # Must clear with fast wave (pure t4) and hold closed in clearing_wait (NOT close_red / NOT fire early)!
        self.assertEqual(self.calls["close"], ["s211"])
        self.assertEqual(self.saved_state["closed"][key]["reason"], "clearing_wait")
        self.assertIn(key, self.saved_state["follow_after"])
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(len(self.calls["clear"]), 1)
        self.assertEqual(self.calls["clear"][0][0], 11)
        self.assertEqual(self.calls["clear"][0][1]["units"], {"t4": 200})


if __name__ == "__main__":
    unittest.main()
