import unittest
from unittest import mock

from travian import schedule
from travian.modules import farm_manager, farm_tier, target_admission as ta


class RoleArchitectureTests(unittest.TestCase):
    def test_start_all_interval_is_ten_minutes_and_within_eleven(self):
        self.assertEqual(schedule.START_ALL_INTERVAL_SECONDS, 600)
        self.assertLessEqual(schedule.START_ALL_INTERVAL_SECONDS, 11 * 60)
        self.assertEqual(schedule.START_ALL_SHORT_INTERVAL_SECONDS, 600)

    def test_move_uses_edit_dropdown_even_in_transit(self):
        calls = []
        slot = {"slot_id": "s9", "x": 1, "y": 2, "running": 5, "active": True, "troops": {"t3": 4}}
        with mock.patch("travian.modules.target_admission.write_decision", return_value=ta.Decision(True)):
            res = farm_tier.atomic_move_slot(
                object(), from_list_id=1, from_list_name="a", to_list_id=2, to_list_name="b",
                slot=slot, move_fn=lambda p, a, sid, b: calls.append((a, sid, b)) or (True, ""),
            )
        self.assertTrue(res["moved"])
        self.assertEqual(res["via"], "edit_dropdown")
        self.assertEqual(calls, [(1, "s9", 2)])

    def test_no_mixed_list_decision(self):
        rows = {
            "a": [{"active": True}, {"active": False}],
            "b": [{"active": False}, {"active": False}],
            "c": [{"active": True}, {"active": False}],
        }
        got = farm_manager.plan_uniform_lists(rows, ["a", "b", "c"], {"c"})
        self.assertEqual(got, {"a": "open", "b": "close", "c": "close"})

    def test_attack_floor_at_least_two(self):
        from travian.modules.troop_gateway import unit_attack_floor
        self.assertEqual(unit_attack_floor(2, "t1"), 2)
        self.assertGreaterEqual(unit_attack_floor(7, "t1"), 2)

    def test_natar_ownership_label(self):
        self.assertTrue(farm_manager._is_natar_label("Natars"))
        self.assertFalse(farm_manager._is_natar_label("Solomon"))

    def test_manager_is_only_writer_when_guard_enabled(self):
        farm_manager.enable_guard(True)
        try:
            self.assertFalse(farm_manager.writer_allowed("deactivate"))
            with farm_manager.role("manager"):
                self.assertTrue(farm_manager.writer_allowed("deactivate"))
            self.assertFalse(farm_manager.writer_allowed("deactivate"))
        finally:
            farm_manager.enable_guard(False)

    def test_duplicate_keeps_higher_efficiency(self):
        rows = [{"id": 1, "eff": 1.0}, {"id": 2, "eff": 3.0}]
        keep = farm_manager.choose_duplicate_keep(rows, lambda r: r["eff"])
        self.assertEqual(keep["id"], 2)


if __name__ == "__main__":
    unittest.main()
