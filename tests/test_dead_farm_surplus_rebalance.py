
import unittest

from travian.modules.dead_farm_planner import (
    VillageSupply,
    PerVillagePlan,
    DeadFarmOption,
    plan_dead_farm_allocations,
    rebalance_surplus_blocked_allocations,
)


def _target(vid, x, y, **kw):
    t = {
        "village_id": vid, "x": x, "y": y, "state": "scouted_ready",
        "tribe_id": 1, "population": 20, "wall_level": 0, "residence_level": 0,
        "scouted_resources": 4000,
    }
    t.update(kw)
    return t


class UnownedUnitTests(unittest.TestCase):
    def test_idle_surplus_plans_below_105_with_owned_unit_never_unowned(self):
        # Residence 10 makes Roman t5 need ~59 troops; with steady haul 505, t5 efficiency is ~0.74 (< 1.05).
        # With huge idle surplus (t5=7400), 10-Roman-3C plans (108|90) using OWNED t5 (never unowned t6).
        target = _target(10615, 108, 90, tribe_id=3, population=451, residence_level=10)
        roman = VillageSupply(
            village_id=16572, name="10", x=126, y=110, tribe=1,
            available_troops={"t3": 7500, "t5": 7400},
        )
        metrics = {10615: type("M", (), {
            "raid_count": 10, "avg_haul": 7000.0, "steady_haul": 505.0, "last_raid_haul": 505.0,
        })()}
        plan = plan_dead_farm_allocations(
            [target], [roman], raid_metrics_by_vid=metrics, min_history_raids=2, max_wave_troops=100,
        )
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.allocations[0].unit, "t5")
        self.assertLess(plan.allocations[0].efficiency_ratio, 1.05)
        self.assertGreater(plan.allocations[0].expected_haul, 0.0)

        # Without idle surplus, it MUST NOT fall back to unowned t6 -> remains unprofitable.
        poor_roman = VillageSupply(
            village_id=16572, name="10", x=126, y=110, tribe=1,
            available_troops={"t3": 10, "t5": 10},
        )
        plan2 = plan_dead_farm_allocations(
            [target], [poor_roman], raid_metrics_by_vid=metrics, min_history_raids=2, max_wave_troops=100,
        )
        self.assertEqual(plan2.allocations, [])
        self.assertIn(10615, plan2.unprofitable_village_ids)

    def test_higher_efficiency_target_gets_surplus_priority_over_below_105(self):
        t_low = _target(10615, 108, 90, tribe_id=3, population=451, residence_level=10)
        t_high = _target(10616, 120, 110, tribe_id=1, population=80, residence_level=0)
        roman = VillageSupply(
            village_id=16572, name="10", x=126, y=110, tribe=1,
            available_troops={"t5": 50},
        )
        metrics = {
            10615: type("M", (), {"raid_count": 10, "avg_haul": 505.0, "steady_haul": 505.0, "last_raid_haul": 505.0})(),
            10616: type("M", (), {"raid_count": 10, "avg_haul": 2000.0, "steady_haul": 2000.0, "last_raid_haul": 2000.0})(),
        }
        plan = plan_dead_farm_allocations(
            [t_low, t_high], [roman], raid_metrics_by_vid=metrics, min_history_raids=2, max_wave_troops=100,
        )
        self.assertEqual([a.target_village_id for a in plan.allocations], [10616])
        self.assertIn(10615, plan.unprofitable_village_ids)


class RebalanceTests(unittest.TestCase):
    def test_moves_blocked_probe_to_village_with_surplus(self):
        target = _target(9001, -69, 62, scouted_resources=3000)
        src = VillageSupply(village_id=17314, name="08", x=-140, y=152, tribe=7, available_troops={"t5": 5})
        dst = VillageSupply(village_id=18059, name="02", x=185, y=110, tribe=3, available_troops={"t4": 2000, "t5": 900})
        from travian.modules.dead_farm_planner import evaluate_village_unit_option
        opt = evaluate_village_unit_option(target, src, "t5", max_wave_troops=50)
        self.assertIsNotNone(opt)
        plans = {
            17314: PerVillagePlan(17314, "08", None, None, [opt], [], [], [], {}),
            18059: PerVillagePlan(18059, "02", None, None, [], [], [], [], {}),
        }
        out, moves = rebalance_surplus_blocked_allocations(
            plans, [src, dst], {9001: target},
            budgets={17314: {"t5": 5}, 18059: {"t4": 2000, "t5": 900}},
            current_active={17314: {9001: False}},
            max_probe_wave_troops=50,
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][1:3], (17314, 18059))
        self.assertEqual(out[17314].probe_allocations, [])
        self.assertEqual([o.target_village_id for o in out[18059].probe_allocations], [9001])

    def test_keeps_active_row_on_source(self):
        target = _target(9001, -69, 62, scouted_resources=3000)
        src = VillageSupply(village_id=17314, name="08", x=-140, y=152, tribe=7, available_troops={"t5": 5})
        dst = VillageSupply(village_id=18059, name="02", x=185, y=110, tribe=3, available_troops={"t4": 2000})
        from travian.modules.dead_farm_planner import evaluate_village_unit_option
        opt = evaluate_village_unit_option(target, src, "t5", max_wave_troops=50)
        plans = {
            17314: PerVillagePlan(17314, "08", None, None, [opt], [], [], [], {}),
            18059: PerVillagePlan(18059, "02", None, None, [], [], [], [], {}),
        }
        out, moves = rebalance_surplus_blocked_allocations(
            plans, [src, dst], {9001: target},
            budgets={17314: {"t5": 5}, 18059: {"t4": 2000}},
            current_active={17314: {9001: True}},
        )
        self.assertEqual(moves, [])
        self.assertEqual(len(out[17314].probe_allocations), 1)

    def test_rebalance_prefers_non_oasis_destination_over_oasis_contended_unit(self):
        target = _target(9002, -69, 62, scouted_resources=3000)
        src = VillageSupply(village_id=17314, name="08", x=-140, y=152, tribe=7, available_troops={"t5": 5})
        # 11-Teuton-2C is closer but t1 is an oasis unit; 02 has non-oasis t4
        dst_oasis = VillageSupply(village_id=18256, name="11", x=73, y=61, tribe=2, available_troops={"t1": 600})
        dst_free = VillageSupply(village_id=18268, name="02", x=185, y=110, tribe=3, available_troops={"t4": 5000})
        from travian.modules.dead_farm_planner import evaluate_village_unit_option
        opt = evaluate_village_unit_option(target, src, "t5", max_wave_troops=50)
        plans = {
            17314: PerVillagePlan(17314, "08", None, None, [opt], [], [], [], {}),
            18256: PerVillagePlan(18256, "11", None, None, [], [], [], [], {}),
            18268: PerVillagePlan(18268, "02", None, None, [], [], [], [], {}),
        }
        out, moves = rebalance_surplus_blocked_allocations(
            plans, [src, dst_oasis, dst_free], {9002: target},
            budgets={17314: {"t5": 5}, 18256: {"t1": 600}, 18268: {"t4": 5000}},
            current_active={17314: {9002: False}},
            oasis_units_by_village={18256: {"t1", "t6"}},
            max_probe_wave_troops=50,
        )
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][2], 18268)
        self.assertEqual(moves[0][3], "t4")


if __name__ == "__main__":
    unittest.main()

