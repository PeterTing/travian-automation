"""Peter 2027-01-01: every raid unit with attack below 84.5 sends at least 2."""
from __future__ import annotations

import unittest
from unittest import mock

from tests.fake_game_page import FakeGamePage
from travian.modules.dead_farm_combat import min_troops_for_unit
from travian.modules.troop_gateway import unit_attack_floor
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, VillageState, PlannedRow
from travian.v2.patrol import V2Patrol
from travian.v2 import rules
from travian.v2.respawn_forecast import forecast_strong_respawn
from travian.v2.sender import SendEvent
from travian.v2.write_gateway import RuleViolationError, WriteGateway
from travian.sim.constants import OASIS_RESPAWN_PROFILES


class TestAttackFloor845(unittest.TestCase):
    def setUp(self):
        self.total = {f"t{i}": 1000 for i in range(1, 7)}
        self.roman = VillageState(16572, "10-Roman-3C", 1, 0, 0, dict(self.total))
        self.oasis_villages = {
            17314: (VillageState(17314, "08", 7, 0, 0, dict(self.total)), {"t4": 1, "t5": 1, "t6": 1}),
            18818: (VillageState(18818, "09-3C", 7, 0, 0, dict(self.total)), {"t4": 1, "t5": 1, "t6": 1}),
            18059: (VillageState(18059, "07-1C", 3, 0, 0, dict(self.total)), {"t4": 1, "t6": 1}),
            18256: (VillageState(18256, "11-Teuton-2C", 2, 0, 0, dict(self.total)), {"t1": 2, "t6": 1}),
        }
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)

    def patrol(self, village, troops, active=True, oasis=False):
        sl = SlotRecord(village.village_id, 1, "v2-dead-1", 1, 5, 1, "5|1",
                        troops=dict(troops), active=active, icon=1, is_oasis=oasis)
        report = V2Patrol().check(send_history=[SendEvent(0.0, True, 0.0)], slots=[sl],
                                  villages={village.village_id: village}, targets={})
        return [f for f in report.findings if f.code == "attack_floor_violation"]

    def test_threshold_applies_to_each_unit_and_mixed_waves(self):
        self.assertEqual(rules.MIN_SINGLE_UNIT_ATTACK, 84.5)
        for tribe, units in rules.UNIT_STATS.items():
            for unit, (attack, _, _) in units.items():
                with self.subTest(tribe=tribe, unit=unit, attack=attack):
                    expected = 2 if attack < 84.5 else 1
                    self.assertEqual(rules.attack_floor(tribe, unit), expected)
                    self.assertEqual(min_troops_for_unit(tribe, unit), expected)
                    self.assertEqual(unit_attack_floor(tribe, unit), expected)
        self.assertEqual(rules.enforce_attack_floor(1, {"t3": 1, "t5": 1}), {"t3": 2, "t5": 1})
        self.assertEqual(rules.enforce_attack_floor(2, {"t3": 1}), {"t3": 2})  # attack exactly 60
        self.assertEqual(rules.enforce_attack_floor(1, {"t3": 0}), {})

    def test_exact_boundary(self):
        for attack, expected in ((84, 2), (84.49, 2), (84.5, 1), (85, 1)):
            with self.subTest(attack=attack), mock.patch.object(rules, "unit_stat", return_value=(attack, 50, 10)):
                self.assertEqual(rules.attack_floor(1, "t3"), expected)

    def test_gateway_refuses_low_attack_singletons_on_all_write_paths(self):
        v = self.roman
        self.page.seed_slot("v2-dead-1", "5|1", {"t3": 1}, active=False, slot_id=1)
        self.page.seed_slot("v2-dead-1", "6|1", {"t3": 1}, active=True, slot_id=2)
        self.page.seed_slot("v2-dead-2", "7|1", {"t5": 2}, active=False, slot_id=3)
        calls = {
            "add_inactive": lambda: self.gw.add_slot("ListOrganizer", village=v, list_name="v2-dead-1",
                                                     xy="8|1", troops={"t3": 1}, active=False),
            "add_mixed": lambda: self.gw.add_slot("ListOrganizer", village=v, list_name="v2-dead-1",
                                                  xy="8|1", troops={"t3": 1, "t5": 3}, active=True),
            "edit": lambda: self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-1", xy="5|1",
                                                     troops={"t3": 1}, village=v),
            "clearing": lambda: self.gw.send_clearing("ListOrganizer", source_village=v, xy="9|1",
                                                      troops={"t3": 1}),
            "activate": lambda: self.gw.set_slot_active("ListOrganizer", list_name="v2-dead-1", xy="5|1",
                                                        active=True, village=v),
            "move_active": lambda: self.gw.atomic_move_slot("ListOrganizer", src_list="v2-dead-1",
                                                            dst_list="v2-dead-2", xy="6|1", village=v,
                                                            require_inactive=False),
        }
        for name, call in calls.items():
            with self.subTest(path=name):
                with self.assertRaisesRegex(RuleViolationError, "floor"):
                    call()
        self.assertFalse(self.page.read_slot_by_xy("v2-dead-1", "5|1")["active"])

        # Correcting troops then activating is allowed; unsafe rows can always be closed or moved inactive.
        self.assertTrue(self.gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-1", xy="5|1",
                                                 troops={"t3": 2}, village=v).ok)
        self.assertTrue(self.gw.set_slot_active("ListOrganizer", list_name="v2-dead-1", xy="5|1",
                                                active=True, village=v).ok)
        self.assertTrue(self.gw.set_slot_active("ListOrganizer", list_name="v2-dead-1", xy="6|1",
                                                active=False, village=v).ok)
        self.assertTrue(self.gw.atomic_move_slot("ListOrganizer", src_list="v2-dead-1",
                                                 dst_list="v2-dead-2", xy="6|1", village=v).ok)

    def test_activation_without_village_is_refused(self):
        self.page.seed_slot("v2-dead-1", "5|1", {"t5": 2}, active=False, slot_id=1)
        with self.assertRaisesRegex(RuleViolationError, "without a village"):
            self.gw.set_slot_active("ListOrganizer", list_name="v2-dead-1", xy="5|1", active=True)

    def test_patrol_reports_only_active_violations(self):
        found = self.patrol(self.roman, {"t3": 1, "t5": 1})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].severity, "error")
        self.assertIn("t3=1", found[0].message)
        self.assertEqual(self.patrol(self.roman, {"t3": 1}, active=False), [])
        self.assertEqual(self.patrol(self.roman, {"t3": 2, "t5": 1}), [])

    def test_fixed_oasis_compositions_remain_unchanged(self):
        expected_attacks = {
            17314: {"t4": 120, "t5": 110, "t6": 180},
            18818: {"t4": 120, "t5": 110, "t6": 180},
            18059: {"t4": 100, "t6": 140},
            18256: {"t1": 40, "t6": 150},
        }
        for i, (vid, (v, troops)) in enumerate(self.oasis_villages.items(), 1):
            with self.subTest(village=v.name):
                self.assertEqual({u: rules.unit_stat(v.tribe, u)[0] for u in troops}, expected_attacks[vid])
                self.assertEqual(rules.planned_oasis_troops(troops, vid, v.name), troops)
                self.assertEqual(rules.enforce_attack_floor(v.tribe, troops), troops)
                xy = f"{i}|2"
                self.assertTrue(self.gw.add_slot("ListOrganizer", village=v, list_name="v2-oasis-other-1",
                                                 xy=xy, troops=dict(troops), active=False).ok)
                self.assertTrue(self.gw.set_slot_active("ListOrganizer", list_name="v2-oasis-other-1",
                                                        xy=xy, active=True, village=v).ok)
                self.assertEqual(self.page.read_slot_by_xy("v2-oasis-other-1", xy)["troops"], troops)
                self.assertEqual(self.patrol(v, troops, oasis=True), [])

    def test_planner_raises_dead_farms_without_changing_oases(self):
        _, oasis = self.oasis_villages[18059]
        gaul = VillageState(18059, "07-1C", 3, 0, 0, dict(self.total), dict(self.total))
        slots = [
            SlotRecord(18059, 1, "v2-dead-1", 1, 5, 1, "5|1", distance=5, troops={"t2": 1}, active=True, icon=1),
            SlotRecord(18059, 2, "v2-oasis-other-1", 2, 6, 1, "6|1", distance=6, troops=dict(oasis),
                       active=True, icon=1, is_oasis=True),
        ]
        meta = {"6|1": OasisMeta(xy="6|1", oasis_type="crop", clearing_verified=True, last_clear_cycle=0)}
        for mode in ("baseline", "same_unit"):
            with self.subTest(mode=mode):
                org = ListOrganizer(mode=mode)
                org.cycle_index = 30
                plan = org.organize(villages={18059: gaul}, slots=slots, targets={}, oasis_meta=meta, raid_stats={})
                vp = plan.villages[18059]
                rows = {r.xy: r for pl in vp.lists for r in pl.rows}
                self.assertEqual(rows["6|1"].troops, oasis)
                if rows["5|1"].active:
                    self.assertGreaterEqual(rows["5|1"].troops["t2"], 2)
                self.assertFalse(rows["6|1"].needs_clearing)
                self.assertTrue(rows["6|1"].preempt_clear)
                self.assertTrue(rows["6|1"].active)


class TestRespawnForecast(unittest.TestCase):
    def test_forecast_uses_latest_report_and_travel_time(self):
        base = dict(tribe=3, raid_one_way_s=600)
        self.assertTrue(forecast_strong_respawn(animals={"tiger": 1}, elapsed_since_clear_s=0, **base))
        self.assertFalse(forecast_strong_respawn(animals={"croc": 1}, tribe=7, raid_one_way_s=60,
                                                 elapsed_since_clear_s=0))
        self.assertFalse(forecast_strong_respawn(animals={}, elapsed_since_clear_s=1800, **base))
        self.assertTrue(forecast_strong_respawn(animals={}, elapsed_since_clear_s=4 * 3600, **base))
        self.assertTrue(forecast_strong_respawn(animals={"wolf": 1}, elapsed_since_clear_s=1800, **base))
        self.assertFalse(forecast_strong_respawn(animals={}, elapsed_since_clear_s=4500,
                                                 tribe=3, raid_one_way_s=300))
        self.assertTrue(forecast_strong_respawn(animals={}, elapsed_since_clear_s=4500,
                                                tribe=3, raid_one_way_s=7200))

    def test_inflight_clearing_suppresses_early_clear(self):
        v = VillageState(18059, "07-1C", 3, 0, 0, {"t4": 100, "t6": 100})
        r = PlannedRow(village_id=18059, xy="1|1", x=1, y=1, dx=1, dy=1, distance=2, is_oasis=True,
                       troops={"t4": 1, "t6": 1}, orig_troops={"t4": 1, "t6": 1},
                       rt_hours=0.5, waves=1, expected_cycle_res=100, efficiency=10,
                       active=True, source_was_active=True, clearing_in_flight=True, oasis_kind="crop", is_natars=False, player_id=None, effective_cycle_res=100)
        om = OasisMeta(xy="1|1", oasis_type="crop", animals={"tiger": 1}, last_clear_cycle=0)
        org = ListOrganizer(mode="same_unit")
        self.assertFalse(org._predict_strong_respawn_before_arrival(v, r, om))
        r.clearing_in_flight = False
        self.assertTrue(org._predict_strong_respawn_before_arrival(v, r, om))
        om.last_clear_cycle = None
        self.assertFalse(org._predict_strong_respawn_before_arrival(v, r, om))
        org.now_wall = 10000
        org.clearing_landings = {(18059, "1|1"): 9000}
        self.assertTrue(org._predict_strong_respawn_before_arrival(v, r, om))
        org.clearing_landings = {(18059, "1|1"): 11000}
        self.assertFalse(org._predict_strong_respawn_before_arrival(v, r, om))

    def test_respawn_profiles_are_lower_than_previous_calibration(self):
        slow = OASIS_RESPAWN_PROFILES["slow"]["cooldown_range_s"]
        fast = OASIS_RESPAWN_PROFILES["fast"]["cooldown_range_s"]
        self.assertEqual(slow, (2.5 * 3600, 6.0 * 3600))
        self.assertEqual(fast, (1.75 * 3600, 3.5 * 3600))
        self.assertLess(fast[0], slow[0])
        self.assertLess(fast[1], slow[1])
