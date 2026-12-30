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
            farm_manager.enable_guard(True)

    def test_duplicate_keeps_higher_efficiency(self):
        rows = [{"id": 1, "eff": 1.0}, {"id": 2, "eff": 3.0}]
        keep = farm_manager.choose_duplicate_keep(rows, lambda r: r["eff"])
        self.assertEqual(keep["id"], 2)


    def test_guard_is_on_and_blocks_other_roles(self):
        self.assertTrue(farm_manager._ENFORCE)
        self.assertFalse(farm_manager.writer_allowed("deactivate"))
        with farm_manager.role("finder"):
            self.assertFalse(farm_manager.writer_allowed("deactivate"))
            self.assertFalse(farm_manager.writer_allowed("add", "auto-dead-probe"))
            self.assertTrue(farm_manager.writer_allowed("add", "auto-dead-pending"))
        with farm_manager.role("manager"):
            self.assertTrue(farm_manager.writer_allowed("move"))

    def test_troop_budget_closes_whole_lists_from_the_end(self):
        rows = {
            "high": [{"active": True, "troops": {"t1": 10}}],
            "mid": [{"active": False, "troops": {"t1": 10}}],
            "low": [{"active": True, "troops": {"t1": 10}}],
        }
        got = farm_manager.plan_lists_by_troops(rows, ["high", "mid", "low"], {"t1": 15})
        self.assertEqual(got, {"high": "open", "mid": "close", "low": "close"})
        got = farm_manager.plan_lists_by_troops(rows, ["high", "mid", "low"], {"t1": 40})
        self.assertEqual(got, {"high": "open", "mid": "open", "low": "open"})


    def test_oasis_sword_invariant(self):
        lists = [{
            "id": 483, "name": "oasis-1",
            "slots": [
                {"isActive": True, "lastRaid": {"icon": 3}, "target": {"x": -146, "y": 149}},
                {"isActive": False, "lastRaid": {"icon": 3}, "target": {"x": 1, "y": 1}},
                {"isActive": True, "lastRaid": {"icon": 1}, "target": {"x": 2, "y": 2}},
            ],
        }, {
            "id": 2241, "name": "auto-dead-1-10",
            "slots": [{"isActive": True, "lastRaid": {"icon": 3}, "target": {"x": 3, "y": 3}}],
        }]
        bad = farm_manager.oasis_sword_violations(lists)
        self.assertEqual([(b["x"], b["y"]) for b in bad], [(-146, 149)])


    def test_direct_oasis_reopen_without_clearing_is_disabled(self):
        from pathlib import Path
        src = Path("travian/modules/farm_list.py").read_text()
        self.assertIn("if False and not slot.get(\"active\") and slot_color(slot) == \"green\" and oasis_status", src)
        self.assertNotIn("\n                if not slot.get(\"active\") and slot_color(slot) == \"green\" and oasis_status == \"ok\" and not _live_animals:", src)

    def test_oasis_sword_with_clearing_in_flight_is_not_violation(self):
        now = 1_800_000_000.0
        lists = [{
            "id": 483, "name": "oasis-1",
            "slots": [{"isActive": True, "lastRaid": {"icon": 3}, "target": {"x": -146, "y": 149}}],
        }]
        self.assertEqual(len(farm_manager.oasis_sword_violations(lists, {}, now)), 1)
        state = {"clearing_waves": {"17314:483:-146:149:1": {
            "row_key": "483:-146:149",
            "sent_at": now - 60,
            "return_at": now + 600,
        }}}
        self.assertEqual(farm_manager.oasis_sword_violations(lists, state, now), [])


if __name__ == "__main__":
    unittest.main()


class TestOasisSendCoverage(unittest.TestCase):
    def test_farthest_active_oasis_closes_when_troops_cannot_cover_all(self):
        from travian.modules.farm_manager import oasis_send_coverage
        rows = [
            {"list_id": 483, "slot_id": 1, "distance": 2, "troops": {"t5": 4}},
            {"list_id": 483, "slot_id": 2, "distance": 9, "troops": {"t5": 4}},
            {"list_id": 483, "slot_id": 3, "distance": 5, "troops": {"t5": 4}},
        ]
        keep, close = oasis_send_coverage(rows, {"t5": 8})
        self.assertEqual([r["slot_id"] for r in keep], [1, 3])
        self.assertEqual([r["slot_id"] for r in close], [2])

    def test_oasis_unsent_start_all_detail_is_violation(self):
        from travian.modules.farm_manager import oasis_unsent_violations
        lines = [
            "send start_all detail list=483 sent=80/83 sent_rows=1|1 unsent_rows=-146|149,1|2,3|4",
            "send start_all detail list=898 sent=10/10 sent_rows=1|1 unsent_rows=",
            "send start_all detail list=2241 sent=1/2 sent_rows=1|1 unsent_rows=2|2",
        ]
        bad = oasis_unsent_violations(lines, {"483", "898"})
        self.assertEqual(len(bad), 1)
        self.assertIn("483", bad[0])
