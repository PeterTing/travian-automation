"""Regression tests for T-62: prevent duplicate standby (auto-dead-waiting) add/delete churn."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from travian.automations.dead_farm import apply_tiered_sync_plan
from travian.modules.dead_farm_sync import (
    TieredSlotAction,
    TieredSyncPlan,
    apply_surplus_activation,
)


class _DummyPage:
    pass


class _FakeStore:
    def __init__(self) -> None:
        self.updates: list[tuple[str, int, dict]] = []

    def update_target(self, server: str, village_id: int, **kwargs) -> None:
        self.updates.append((server, village_id, kwargs))


class StandbyDuplicateMoveTests(unittest.TestCase):
    def _surplus_move_plan(self) -> TieredSyncPlan:
        plan = TieredSyncPlan(
            lists_to_create=[],
            actions=[
                TieredSlotAction(
                    action="update_troops",
                    village_id=18023,
                    x=-139,
                    y=-61,
                    from_list="auto-dead-1-10",
                    to_list="auto-dead-1-10",
                    unit="t6",
                    troops=9,
                    active=True,
                    efficiency_ratio=3.5,
                    reason="tier_assigned:auto-dead-1-10",
                )
            ],
        )
        new_plan, _ = apply_surplus_activation(
            plan,
            budget={"t6": 3, "t4": 4879},
            current_active={18023: True},
            waiting_list_names={"auto-dead-waiting", "auto-dead-failed", "auto-dead-pending"},
            waiting_list_name="auto-dead-waiting",
            existing_list_names={"auto-dead-1-10", "auto-dead-waiting"},
        )
        return new_plan

    def _run(self, plan: TieredSyncPlan, *, farm_lists, slots, existing_coords, del_ok=True):
        added, deleted, deact = [], [], []
        store = _FakeStore()
        with patch("travian.modules.farm_list.open_farm_lists"), patch(
            "travian.modules.farm_list.deactivate_slot",
            side_effect=lambda p, l, s: deact.append((l, s)) or True,
        ), patch(
            "travian.automations.dead_farm._delete_slot_from_managed_list_ui",
            side_effect=lambda p, l, s, *a, **kw: (deleted.append((l, s)) or True) if del_ok else False,
        ), patch(
            "travian.automations.dead_farm._add_slot_to_managed_list_ui",
            side_effect=lambda p, l, n, **kw: added.append((l, n, kw["x"], kw["y"])) or True,
        ):
            summary = apply_tiered_sync_plan(
                _DummyPage(),
                18268,
                plan,
                farm_lists=farm_lists,
                slots=slots,
                global_existing_coords=set(existing_coords),
                dry_run=False,
                store=store,
                server="https://rog.x1.asia.travian.com",
            )
        return summary, deact, deleted, added, store.updates

    def test_running_source_defers_standby_add_and_keeps_source_inactive(self):
        farm_lists = [
            {"id": 2241, "name": "auto-dead-1-10", "village_id": 18268},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268},
        ]
        slots = [
            {
                "list_id": 2241, "village_id": 18268, "list_name": "auto-dead-1-10",
                "slot_id": "s1", "x": -139, "y": -61, "active": True,
                "is_running": True, "running": 1, "troops": {"t6": 9},
            }
        ]
        summary, deact, deleted, added, updates = self._run(
            self._surplus_move_plan(),
            farm_lists=farm_lists,
            slots=slots,
            existing_coords={(-139, -61)},
        )
        self.assertEqual(deact, [(2241, "s1")])
        self.assertEqual(deleted, [])
        self.assertEqual(added, [])
        self.assertEqual(summary["deferred_running"], 1)
        self.assertEqual(summary["skipped_dedupe"], 1)
        self.assertEqual(updates, [("https://rog.x1.asia.travian.com", 18023, {"farm_list_name": "auto-dead-1-10", "slot_active": 0})])

    def test_delete_failure_skips_standby_add(self):
        farm_lists = [
            {"id": 2241, "name": "auto-dead-1-10", "village_id": 18268},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268},
        ]
        slots = [
            {
                "list_id": 2241, "village_id": 18268, "list_name": "auto-dead-1-10",
                "slot_id": "s1", "x": -139, "y": -61, "active": True,
                "is_running": False, "running": 0, "troops": {"t6": 9},
            }
        ]
        summary, deact, deleted, added, updates = self._run(
            self._surplus_move_plan(),
            farm_lists=farm_lists,
            slots=slots,
            existing_coords={(-139, -61)},
            del_ok=False,
        )
        # Atomic move: adds destination first, then on delete failure deactivates source so it cannot double-send.
        self.assertEqual(deact, [(2241, "s1")])
        self.assertEqual(deleted, [])
        self.assertEqual(added, [(2259, "auto-dead-waiting", -139, -61)])
        self.assertEqual(summary["added"], 1)

    def test_idle_source_moves_cleanly_to_waiting(self):
        farm_lists = [
            {"id": 2241, "name": "auto-dead-1-10", "village_id": 18268},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268},
        ]
        slots = [
            {
                "list_id": 2241, "village_id": 18268, "list_name": "auto-dead-1-10",
                "slot_id": "s1", "x": -139, "y": -61, "active": True,
                "is_running": False, "running": 0, "troops": {"t6": 9},
            }
        ]
        summary, deact, deleted, added, updates = self._run(
            self._surplus_move_plan(),
            farm_lists=farm_lists,
            slots=slots,
            existing_coords={(-139, -61)},
            del_ok=True,
        )
        self.assertEqual(deact, [])
        self.assertEqual(deleted, [(2241, "s1")])
        self.assertEqual(added, [(2259, "auto-dead-waiting", -139, -61)])
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["added"], 1)
        self.assertEqual(updates, [("https://rog.x1.asia.travian.com", 18023, {"farm_list_name": "auto-dead-waiting", "slot_active": 0})])

    def test_other_live_list_prevents_standby_add_even_after_source_delete(self):
        farm_lists = [
            {"id": 2241, "name": "auto-dead-1-10", "village_id": 18268},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268},
            {"id": 2244, "name": "auto-dead-1-10", "village_id": 18059},
        ]
        slots = [
            {
                "list_id": 2241, "village_id": 18268, "list_name": "auto-dead-1-10",
                "slot_id": "s1", "x": -139, "y": -61, "active": True,
                "is_running": False, "running": 0, "troops": {"t6": 9},
            },
            {
                "list_id": 2244, "village_id": 18059, "list_name": "auto-dead-1-10",
                "slot_id": "s_other", "x": -139, "y": -61, "active": True,
                "is_running": True, "running": 1, "troops": {"t6": 6},
            },
        ]
        summary, _, deleted, added, _ = self._run(
            self._surplus_move_plan(),
            farm_lists=farm_lists,
            slots=slots,
            existing_coords={(-139, -61)},
        )
        self.assertEqual(deleted, [(2241, "s1")])
        self.assertEqual(added, [])
        self.assertEqual(summary["skipped_dedupe"], 1)

    def test_missing_source_with_existing_coord_skips_standby_add(self):
        farm_lists = [
            {"id": 2241, "name": "auto-dead-1-10", "village_id": 18268},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268},
        ]
        summary, _, deleted, added, _ = self._run(
            self._surplus_move_plan(),
            farm_lists=farm_lists,
            slots=[],
            existing_coords={(-139, -61)},
        )
        self.assertEqual(deleted, [])
        self.assertEqual(added, [])
        self.assertEqual(summary["skipped_dedupe"], 1)


if __name__ == "__main__":
    unittest.main()
