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
