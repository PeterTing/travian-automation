"""Regression tests for the 2026-12-28 follow-up root causes.

1. Same-village surplus rebalance (unit switch on the same village) must not be treated as a
   move away, otherwise the absent lootable target is excluded from its own village sync plan.
2. Proven full-bag targets must stay active instead of being parked in auto-dead-waiting when
   the upsized wave does not fit the surplus.
3. Ordinary manual lists on oasis villages use the home-minus-burst surplus, so 09-3C fat is
   not blocked forever by the steady-demand cap.
"""

from __future__ import annotations

import inspect
import unittest

from travian.automations import dead_farm
from travian.modules import farm_rules
from travian.modules.dead_farm_sync import TieredSlotAction, TieredSyncPlan, apply_surplus_activation
from travian.modules.farm_send import surplus_rows_for_auto_dead


class SameVillageRebalanceTests(unittest.TestCase):
    def test_same_village_rebalance_is_not_moved_away(self):
        src = inspect.getsource(dead_farm.run_dead_farm_cycle)
        self.assertIn("rebalanced_to.get(c) != vid", src)


def _action(vid, x, y, unit, troops, *, action="update_troops", from_list="auto-dead-1-10", to_list="auto-dead-1-10", active=True):
    return TieredSlotAction(
        action=action,
        village_id=vid,
        x=x,
        y=y,
        from_list=from_list,
        to_list=to_list,
        unit=unit,
        troops=troops,
        active=active,
        efficiency_ratio=1.0,
        reason="tier_assigned:auto-dead-1-10",
    )


class FullBagStaysActiveTests(unittest.TestCase):
    def test_full_bag_target_not_parked_in_waiting_when_upsized_wave_exceeds_surplus(self):
        plan = TieredSyncPlan(lists_to_create=[], actions=[_action(7, -6, -24, "t6", 51)])
        new, log = apply_surplus_activation(
            plan,
            budget={"t6": 10},
            current_active={7: False},
            waiting_list_names={"auto-dead-waiting"},
            waiting_list_name="auto-dead-waiting",
            keep_active_village_ids={7},
        )
        act = new.actions[0]
        self.assertTrue(act.active)
        self.assertEqual(act.to_list, "auto-dead-1-10")
        self.assertNotEqual(act.action, "move")

    def test_non_full_bag_under_surplus_still_goes_to_waiting(self):
        plan = TieredSyncPlan(lists_to_create=[], actions=[_action(8, 1, 1, "t6", 51)])
        new, _log = apply_surplus_activation(
            plan,
            budget={"t6": 10},
            current_active={8: False},
            waiting_list_names={"auto-dead-waiting"},
            waiting_list_name="auto-dead-waiting",
            keep_active_village_ids=set(),
        )
        self.assertEqual(new.actions[0].to_list, "auto-dead-waiting")
        self.assertFalse(new.actions[0].active)


class ManualListSurplusTests(unittest.TestCase):
    def _oasis(self):
        return [
            {"list_id": 1397, "slot_id": i, "active": True, "x": i, "y": 1,
             "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 40.0}
            for i in range(250)
        ]

    def test_manual_list_uses_home_minus_burst_when_steady_exceeds_owned(self):
        oasis = self._oasis()
        fat = [{"slot_id": 1, "troops": {"t4": 5, "t5": 5, "t6": 5}}]
        home = {"t4": 5300, "t5": 1700, "t6": 1300}
        owned = {"t4": 7900, "t5": 100, "t6": 100}
        blocked = surplus_rows_for_auto_dead(fat, home, oasis, tribe=7, total_owned=owned)
        self.assertEqual([r["slot_id"] for r in blocked], [1])
        fit = surplus_rows_for_auto_dead(fat, home, oasis, tribe=7, total_owned=owned, reserve_steady=False)
        self.assertEqual([r["slot_id"] for r in fit], [1])

    def test_manual_list_still_respects_oasis_burst_reserve(self):
        oasis = self._oasis()
        fat = [{"slot_id": 1, "troops": {"t4": 5, "t5": 5, "t6": 5}}]
        home = {"t4": 5300, "t5": 200, "t6": 1300}
        fit = surplus_rows_for_auto_dead(fat, home, oasis, tribe=7, total_owned={"t5": 100}, reserve_steady=False)
        self.assertEqual([r["slot_id"] for r in fit], [1])
        budget = farm_rules.dead_farm_surplus_budget(home, oasis, tribe=7, reserve_steady=False)
        self.assertLess(budget["t5"], 5)


if __name__ == "__main__":
    unittest.main()
