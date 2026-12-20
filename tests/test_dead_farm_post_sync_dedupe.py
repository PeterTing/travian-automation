import unittest
from unittest import mock

from travian.automations import dead_farm


class PostSyncDedupeTests(unittest.TestCase):
    lists = [
        {"id": 2242, "name": "auto-dead-probe", "village_id": 18059},
        {"id": 2244, "name": "auto-dead-1-10", "village_id": 18059},
        {"id": 2240, "name": "auto-dead-probe", "village_id": 18818},
        {"id": 1398, "name": "oasis-wood-crop", "village_id": 18818},
    ]

    def run_dedupe(self, slots, owners=None):
        calls = []
        with mock.patch("travian.modules.farm_list.deactivate_slot", side_effect=lambda p, lid, sid: calls.append((lid, sid)) or "closed"):
            done = dead_farm._dedupe_active_managed_slots(
                object(), slots, self.lists, canonical_owner=owners or {},
                pending_list_name="auto-dead-pending", failed_list_name="auto-dead-failed",
            )
        return calls, done

    def test_same_village_probe_left_active_after_promotion_is_deactivated(self):
        slots = [
            {"list_id": 2242, "slot_id": "p1", "x": -91, "y": -100, "active": True},
            {"list_id": 2244, "slot_id": "t1", "x": -91, "y": -100, "active": True},
            {"list_id": 2240, "slot_id": "o1", "x": -91, "y": -100, "active": False},
            {"list_id": 2242, "slot_id": "p2", "x": -85, "y": -103, "active": False},
            {"list_id": 2244, "slot_id": "t2", "x": -85, "y": -103, "active": True},
        ]
        calls, done = self.run_dedupe(slots)
        self.assertEqual(calls, [(2242, "p1")])
        self.assertEqual(done, [(18059, "auto-dead-probe", -91, -100)])

    def test_cross_village_duplicate_keeps_canonical_owner(self):
        slots = [
            {"list_id": 2242, "slot_id": "p1", "x": 5, "y": 5, "active": True},
            {"list_id": 2240, "slot_id": "o1", "x": 5, "y": 5, "active": True},
            {"list_id": 1398, "slot_id": "x", "x": 5, "y": 5, "active": True},
        ]
        calls, _ = self.run_dedupe(slots, owners={(5, 5): 18818})
        self.assertEqual(calls, [(2242, "p1")])


if __name__ == "__main__":
    unittest.main()
