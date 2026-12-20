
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
    def test_does_not_pick_unit_village_does_not_own(self):
        # Residence 10 makes Roman t5 need ~59 troops; with a small steady haul t5 is
        # below the efficiency floor while unowned t6 would pass. Must be unprofitable.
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
        self.assertEqual(plan.allocations, [])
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


if __name__ == "__main__":
    unittest.main()

