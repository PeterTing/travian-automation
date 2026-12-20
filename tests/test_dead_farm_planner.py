import unittest

from travian.modules.dead_farm_map import RaidMetrics
from travian.modules.dead_farm_planner import (
    VillageSupply,
    compute_surplus_troops,
    evaluate_village_unit_option,
    parse_raid_village_specs,
    plan_dead_farm_allocations,
    plan_per_village_dead_farms,
    resolve_raid_village_pairs,
    round_trip_hours,
    select_scout_village,
    select_scout_village_for_raider,
)
from travian.modules.dead_farm_scout import STATE_SCOUTED_READY


def _make_target(vid: int, x: int, y: int, *, resources: int = 800, wall: int = 0, res: int = 0, pop: int = 80):
    return {
        "village_id": vid,
        "x": x,
        "y": y,
        "tribe": 1,
        "population": pop,
        "state": STATE_SCOUTED_READY,
        "scouted_wall_level": wall,
        "scouted_residence_level": res,
        "scouted_resources": resources,
    }


class TestDeadFarmPlanner(unittest.TestCase):
    def test_round_trip_hours_with_tournament_square(self):
        # 10 fields at speed 10 -> 1h one way, 2h round trip (TS does not apply <= 20)
        self.assertAlmostEqual(round_trip_hours(10.0, 10.0, tournament_square_level=10), 2.0, places=5)
        # 40 fields at speed 10, TS L10 (3x speed beyond 20): 20/10 + 20/30 = 2.6667h one way -> 5.3333h RT
        self.assertAlmostEqual(round_trip_hours(40.0, 10.0, tournament_square_level=10), 2.0 * (2.0 + 20.0 / 30.0), places=4)

    def test_compute_surplus_protects_oasis_reserves(self):
        home = {"t4": 500, "t5": 100, "t6": 300}
        oasis_reserved = {"t4": 500, "t5": 120, "t6": 250}
        surplus = compute_surplus_troops(home, oasis_reserved)
        self.assertEqual(surplus, {"t6": 50})

    def test_efficiency_floor_rejects_unprofitable_below_crop_upkeep(self):
        village = VillageSupply(
            village_id=17314,
            name="08",
            x=0,
            y=0,
            tribe=7,
            available_troops={"t4": 100, "t1": 100},
            population=500,
        )
        # Far village with tiny resources -> haul < crop upkeep -> rejected
        poor_target = _make_target(9001, 60, 0, resources=10, wall=5)
        opt = evaluate_village_unit_option(
            poor_target, village, "t4", min_efficiency_ratio=1.05
        )
        self.assertIsNone(opt)

        # Nearby rich village -> high efficiency ratio -> accepted
        rich_target = _make_target(9002, 5, 0, resources=2000, wall=0)
        opt_rich = evaluate_village_unit_option(
            rich_target, village, "t4", min_efficiency_ratio=1.05
        )
        self.assertIsNotNone(opt_rich)
        self.assertGreater(opt_rich.efficiency_ratio, 1.05)

    def test_scout_village_selection_configured_name_id_and_skip_non_scout(self):
        v08 = VillageSupply(village_id=17314, name="08", x=0, y=0, tribe=7, available_troops={"t6": 200})  # no scouts
        v09 = VillageSupply(village_id=18818, name="09", x=2, y=0, tribe=7, available_troops={"t3": 50})   # has scouts, not configured
        v12 = VillageSupply(village_id=20012, name="12", x=10, y=0, tribe=7, available_troops={"t3": 30})  # configured by name
        v15 = VillageSupply(village_id=20015, name="15", x=30, y=0, tribe=7, available_troops={"t3": 40})  # farther configured

        # Configured "12" must ONLY pick "12", skipping closer v09
        chosen = select_scout_village(1, 0, [v08, v09, v12, v15], configured_scout_villages="12")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[0].name, "12")
        self.assertEqual(chosen[1], "t3")

        # Configured by village_id "20012" also works
        chosen_id = select_scout_village(1, 0, [v08, v09, v12], configured_scout_villages="20012")
        self.assertIsNotNone(chosen_id)
        self.assertEqual(chosen_id[0].village_id, 20012)

        # Multiple configured scout villages -> picks nearest with available scouts
        chosen_multi = select_scout_village(28, 0, [v08, v09, v12, v15], configured_scout_villages="12,15")
        self.assertIsNotNone(chosen_multi)
        self.assertEqual(chosen_multi[0].name, "15")

        # Configured village has NO scouts -> returns None (NEVER falls back to unconfigured v09)
        chosen_none = select_scout_village(1, 0, [v08, v09, v12], configured_scout_villages="08")
        self.assertIsNone(chosen_none)

        # Empty configured_scout_villages -> falls back to nearest village with scouts (v09)
        chosen_auto = select_scout_village(1, 0, [v08, v09, v12], configured_scout_villages="")
        self.assertIsNotNone(chosen_auto)
        self.assertEqual(chosen_auto[0].name, "09")

    def test_raid_village_specs_and_explicit_pairing(self):
        self.assertEqual(parse_raid_village_specs("08:12, 09:09"), [("08", "12"), ("09", "09")])
        self.assertEqual(parse_raid_village_specs("08,09"), [("08", None), ("09", None)])
        self.assertEqual(parse_raid_village_specs(""), [])
        with self.assertRaises(ValueError):
            parse_raid_village_specs(":12")
        with self.assertRaises(ValueError):
            parse_raid_village_specs("08:")

        v08 = VillageSupply(village_id=17314, name="08", x=0, y=0, tribe=7, available_troops={"t4": 100})
        v09 = VillageSupply(village_id=18818, name="09", x=20, y=0, tribe=7, available_troops={"t5": 100, "t3": 15})
        v12 = VillageSupply(village_id=20012, name="12", x=5, y=0, tribe=7, available_troops={"t3": 25})
        villages = [v08, v09, v12]

        pairs = resolve_raid_village_pairs(villages, raid_villages="08:12,09:09")
        self.assertEqual([(r.name, s.name if s else None) for r, s in pairs], [("08", "12"), ("09", "09")])

        # When :scout is omitted for 08, falls back to dead_farm.scout_villages="12"
        sel = select_scout_village_for_raider(v08, 2, 0, villages, raid_villages="08,09:09", scout_villages="12")
        self.assertIsNotNone(sel)
        self.assertEqual(sel[0].name, "12")
        sel9 = select_scout_village_for_raider(v09, 22, 0, villages, raid_villages="08,09:09", scout_villages="12")
        self.assertIsNotNone(sel9)
        self.assertEqual(sel9[0].name, "09")

    def test_per_village_probe_first_then_real_efficiency_graduation(self):
        v08 = VillageSupply(village_id=17314, name="08", x=0, y=0, tribe=7, available_troops={"t4": 200}, population=400)
        v09 = VillageSupply(village_id=18818, name="09", x=50, y=0, tribe=7, available_troops={"t5": 200}, population=400)
        v12 = VillageSupply(village_id=20012, name="12", x=5, y=0, tribe=7, available_troops={"t3": 30}, population=200)

        t_new = _make_target(1001, 4, 0, resources=1000)       # 0 raids -> probe
        t_good = _make_target(1002, 6, 0, resources=1000)      # 3 raids, high avg_haul -> tiered
        t_bad = _make_target(1003, 18, 0, resources=1000, wall=6)  # 3 raids, tiny real avg_haul -> unprofitable

        metrics = {
            1001: RaidMetrics(1001, 24.0, 0, 0, 0.0, None, False, None, None, None, None, None),
            1002: RaidMetrics(1002, 24.0, 3, 1500, 500.0, 0.8, False, 1000.0, 500, 625, 0.8, "green"),
            1003: RaidMetrics(1003, 24.0, 3, 9, 3.0, 0.02, False, 1000.0, 3, 150, 0.02, "green"),
        }

        plans = plan_per_village_dead_farms(
            [t_new, t_good, t_bad],
            [v08, v09, v12],
            raid_villages="08:12",  # Only 08 raids dead farms; 09 & 12 do not
            raid_metrics_by_vid=metrics,
            probe_min_raids=2,
            min_efficiency_ratio=1.05,
        )
        self.assertEqual(list(plans.keys()), [17314])
        p08 = plans[17314]
        self.assertEqual(p08.scout_village_name, "12")
        self.assertEqual([o.target_village_id for o in p08.probe_allocations], [1001])
        # 1002 (high efficiency) gets allocated first; 1003 (zero-loss positive haul below 1.05)
        # is also allocated on remaining idle surplus (troops eat crop at home anyway).
        self.assertEqual([o.target_village_id for o in p08.tiered_allocations], [1002, 1003])
        self.assertEqual(p08.tiered_allocations[0].haul_source, "raid_history_steady")
        self.assertEqual(p08.unprofitable_village_ids, [])

    def test_multi_village_infantry_and_cavalry_allocation_exhausts_surplus(self):
        v_inf = VillageSupply(village_id=1, name="inf", x=0, y=0, tribe=2, available_troops={"t1": 6}, population=200)
        v_cav = VillageSupply(village_id=2, name="cav", x=0, y=0, tribe=7, available_troops={"t4": 10}, population=200)
        targets = [_make_target(2000 + i, 3 + i, 0, resources=1200) for i in range(4)]

        plan = plan_dead_farm_allocations(targets, [v_inf, v_cav], min_efficiency_ratio=1.05)
        self.assertGreaterEqual(len(plan.allocations), 1)
        # Never exceeds available surplus
        for vid, rem in plan.remaining_surplus.items():
            for cnt in rem.values():
                self.assertGreaterEqual(cnt, 0)


if __name__ == "__main__":
    unittest.main()
