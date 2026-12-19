import unittest

from travian.modules.dead_farm_combat import (
    BASE_VILLAGE_DEF,
    morale_factor,
    residence_defense,
    simulate_village_raid,
    solve_min_zero_loss_troops,
    village_passive_defense,
    wall_absolute_def,
    wall_bonus_multiplier,
)


class TestDeadFarmCombat(unittest.TestCase):
    def test_wall_and_residence_constants(self):
        # Residence / Palace / CC: 2 * L^2
        self.assertEqual(residence_defense(0), 0.0)
        self.assertEqual(residence_defense(10), 200.0)
        self.assertEqual(residence_defense(20), 800.0)

        # Roman City Wall L10: 1.03^10 and 10*10
        self.assertAlmostEqual(wall_bonus_multiplier(1, 10), 1.344, places=3)
        self.assertEqual(wall_absolute_def(1, 10), 100.0)
        # Teuton Earth Wall L10: 1.02^10 and 6*10
        self.assertAlmostEqual(wall_bonus_multiplier(2, 10), 1.219, places=3)
        self.assertEqual(wall_absolute_def(2, 10), 60.0)
        # Gaul Palisade L10: 1.025^10 and 8*10
        self.assertAlmostEqual(wall_bonus_multiplier(3, 10), 1.280, places=3)
        self.assertEqual(wall_absolute_def(3, 10), 80.0)
        # Hun Makeshift Wall L10: 1.015^10 and 4*10
        self.assertAlmostEqual(wall_bonus_multiplier(7, 10), 1.161, places=3)
        self.assertEqual(wall_absolute_def(7, 10), 40.0)

        # Passive defense includes base 10 + wall_abs + residence, times wall_mul
        eff = village_passive_defense(1, wall_level=10, residence_level=5)
        expected = (BASE_VILLAGE_DEF + 100.0 + 50.0) * wall_bonus_multiplier(1, 10)
        self.assertAlmostEqual(eff, expected, places=4)

    def test_morale_penalty_and_floor(self):
        self.assertEqual(morale_factor(100, 100), 1.0)
        self.assertEqual(morale_factor(100, 500), 1.0)
        m_mid = morale_factor(300, 100)
        self.assertLess(m_mid, 1.0)
        self.assertGreater(m_mid, 0.667)
        # Huge pop difference clamps at 0.667
        self.assertEqual(morale_factor(100_000, 10), 0.667)

    def test_lone_attacker_threshold(self):
        # 1 Clubswinger (atk 40 < 84.5) dies even against empty zero-wall village
        sim = simulate_village_raid(
            attacker_tribe=2,
            attacker_troops={"t1": 1},
            defender_tribe=1,
            wall_level=0,
            residence_level=0,
        )
        self.assertEqual(sim.off_loss_rate, 1.0)
        self.assertEqual(sim.expected_losses, 1)

        # 1 Equites Imperatoris (atk 120 >= 84.5) survives empty zero-wall village
        sim_ei = simulate_village_raid(
            attacker_tribe=1,
            attacker_troops={"t5": 1},
            defender_tribe=1,
            wall_level=0,
            residence_level=0,
        )
        self.assertLess(sim_ei.off_loss_rate, 0.1)
        self.assertEqual(sim_ei.expected_losses, 0)

    def test_solve_min_zero_loss_respects_wall_morale_and_smithy(self):
        # Scout unit cannot raid
        self.assertIsNone(solve_min_zero_loss_troops(attacker_tribe=7, unit="t3"))

        sol_base = solve_min_zero_loss_troops(
            attacker_tribe=7,
            unit="t4",  # Hun Steppe Rider
            smithy_level=0,
            defender_tribe=1,
            wall_level=0,
            residence_level=0,
            attacker_pop=500,
            defender_pop=500,
        )
        self.assertIsNotNone(sol_base)
        self.assertEqual(sol_base.n_min, 1)
        self.assertLessEqual(sol_base.expected_loss_float, 0.30)

        # Adding wall + residence + morale penalty increases n_min
        sol_hard = solve_min_zero_loss_troops(
            attacker_tribe=7,
            unit="t4",
            smithy_level=0,
            defender_tribe=1,
            wall_level=10,
            residence_level=10,
            attacker_pop=5000,
            defender_pop=100,
        )
        self.assertIsNotNone(sol_hard)
        self.assertGreater(sol_hard.n_min, sol_base.n_min)
        self.assertLessEqual(sol_hard.expected_loss_float, 0.30)

        # Higher smithy reduces or keeps n_min <= level 0
        sol_smithy = solve_min_zero_loss_troops(
            attacker_tribe=7,
            unit="t4",
            smithy_level=20,
            defender_tribe=1,
            wall_level=10,
            residence_level=10,
            attacker_pop=5000,
            defender_pop=100,
        )
        self.assertIsNotNone(sol_smithy)
        self.assertLessEqual(sol_smithy.n_min, sol_hard.n_min)
        self.assertLessEqual(sol_smithy.expected_loss_float, 0.30)


if __name__ == "__main__":
    unittest.main()
