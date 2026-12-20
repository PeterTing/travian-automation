"""Probe rows on oasis villages should use a unit the oasis lists do not use."""

from __future__ import annotations

import unittest

from travian.modules.dead_farm_planner import (
    DeadFarmOption,
    PerVillagePlan,
    VillageSupply,
    switch_probes_off_oasis_units,
)


def opt(tvid, unit, n, src=17314):
    return DeadFarmOption(
        target_village_id=tvid, target_x=-60 - tvid % 7, target_y=70, source_village_id=src,
        source_village_name="08", tribe=3, unit=unit, category="cavalry", n_min=2, wave_troops=n,
        waves_in_flight=1, committed_troops=n, distance=10.0, round_trip_hr=2.0, tied_up_crop=1.0,
        expected_haul=100.0, haul_source="scout_estimate", efficiency_ratio=5.0,
        net_resources_per_hr=50.0, marginal_yield_per_troop_hr=1.0, off_loss_rate=0.0,
    )


class TestSwitchProbesOffOasisUnits(unittest.TestCase):
    def setUp(self):
        self.v08 = VillageSupply(
            village_id=17314, name="08", x=-70, y=60, tribe=3,
            available_troops={"t1": 380, "t4": 200, "t5": 50, "t6": 50},
            roster_troops={"t1": 652, "t4": 228, "t5": 78, "t6": 52},
        )
        self.targets = {
            1: {"village_id": 1, "x": -61, "y": 73, "tribe_id": 6, "population": 108,
                "resources_json": '{"total": 4822}'},
            2: {"village_id": 2, "x": -69, "y": 62, "tribe_id": 6, "population": 108,
                "resources_json": '{"total": 4822}'},
        }

    def plan(self, probes):
        return {17314: PerVillagePlan(
            source_village_id=17314, source_village_name="08", scout_village_id=None,
            scout_village_name=None, probe_allocations=list(probes), tiered_allocations=[],
            unprofitable_village_ids=[], skipped_no_troops_ids=[], remaining_surplus={},
        )}

    def test_t5_probe_on_oasis_village_moves_to_t1(self):
        plans = self.plan([opt(1, "t5", 50), opt(2, "t1", 50)])
        changes = switch_probes_off_oasis_units(
            plans, [self.v08], self.targets, {17314: {"t4", "t5", "t6"}},
        )
        probes = {o.target_village_id: o for o in plans[17314].probe_allocations}
        self.assertEqual(probes[1].unit, "t1")
        self.assertGreaterEqual(probes[1].wave_troops, probes[1].n_min)
        self.assertLessEqual(probes[1].wave_troops, 50)
        self.assertEqual(probes[2].unit, "t1")
        self.assertEqual([(c[1], c[2], c[4]) for c in changes], [(1, "t5", "t1")])

    def test_non_oasis_village_untouched(self):
        plans = self.plan([opt(1, "t5", 50)])
        changes = switch_probes_off_oasis_units(plans, [self.v08], self.targets, {})
        self.assertEqual(plans[17314].probe_allocations[0].unit, "t5")
        self.assertEqual(changes, [])

    def test_no_spare_unit_keeps_original(self):
        v = VillageSupply(
            village_id=17314, name="08", x=-70, y=60, tribe=3,
            available_troops={"t4": 200, "t5": 50, "t6": 50},
            roster_troops={"t4": 228, "t5": 78, "t6": 52},
        )
        plans = self.plan([opt(1, "t5", 50)])
        switch_probes_off_oasis_units(plans, [v], self.targets, {17314: {"t4", "t5", "t6"}})
        self.assertEqual(plans[17314].probe_allocations[0].unit, "t5")


if __name__ == "__main__":
    unittest.main()


from travian.modules.dead_farm_sync import TieredSlotAction, TieredSyncPlan, apply_surplus_activation


def act(vid, action, to_list, unit, troops, active=True, from_list=None, reason="probe_measure_efficiency"):
    return TieredSlotAction(
        action=action, village_id=vid, x=-60 - vid, y=70, from_list=from_list, to_list=to_list,
        unit=unit, troops=troops, active=active, efficiency_ratio=None, reason=reason,
    )


class TestSurplusActivation(unittest.TestCase):
    WAIT = {"auto-dead-pending", "auto-dead-failed"}

    def test_new_under_surplus_row_added_inactive(self):
        plan = TieredSyncPlan([], [act(1, "add", "auto-dead-probe", "t5", 50)])
        new, log = apply_surplus_activation(plan, budget={"t5": 10, "t1": 300}, current_active={},
                                            waiting_list_names=self.WAIT)
        a = new.actions[0]
        self.assertEqual((a.action, a.active, a.to_list), ("add", False, "auto-dead-probe"))

    def test_new_row_with_surplus_added_active_and_waiting_row_enabled(self):
        plan = TieredSyncPlan([], [
            act(1, "add", "auto-dead-probe", "t1", 36),
            act(2, "update_troops", "auto-dead-probe", "t1", 40, from_list="auto-dead-probe"),
        ])
        new, log = apply_surplus_activation(plan, budget={"t1": 300}, current_active={2: False},
                                            waiting_list_names=self.WAIT)
        self.assertTrue(all(a.active for a in new.actions))
        self.assertEqual([a.action for a in new.actions], ["add", "update_troops"])

    def test_existing_active_under_surplus_is_deactivated(self):
        plan = TieredSyncPlan([], [act(3, "noop", "auto-dead-1-10", "t5", 30, from_list="auto-dead-1-10")])
        new, _ = apply_surplus_activation(plan, budget={"t5": 0}, current_active={3: True},
                                          waiting_list_names=self.WAIT)
        self.assertEqual((new.actions[0].action, new.actions[0].active), ("deactivate", False))

    def test_failed_pending_and_own_alliance_never_enabled(self):
        plan = TieredSyncPlan([], [
            act(4, "noop", "auto-dead-failed", "t1", 5, active=False, from_list="auto-dead-failed"),
            act(5, "noop", "auto-dead-pending", "t1", 5, active=False, from_list="auto-dead-pending"),
            act(6, "deactivate", "auto-dead-probe", "t1", 5, active=False, from_list="auto-dead-probe",
                reason="excluded_alliance_or_player"),
            act(7, "noop", "auto-dead-probe", "t1", 5, from_list="auto-dead-probe"),
        ])
        new, _ = apply_surplus_activation(plan, budget={"t1": 300}, current_active={7: True},
                                          waiting_list_names=self.WAIT, excluded_village_ids={6})
        self.assertEqual(new.actions[:3], plan.actions[:3])

    def test_unknown_budget_leaves_plan(self):
        plan = TieredSyncPlan([], [act(1, "add", "auto-dead-probe", "t5", 50)])
        new, log = apply_surplus_activation(plan, budget=None, current_active={}, waiting_list_names=self.WAIT)
        self.assertEqual(new, plan)
