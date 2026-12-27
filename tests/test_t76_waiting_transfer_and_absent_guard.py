import tests  # noqa: F401
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from travian.automations.dead_farm import _order_sync_actions_fairly, apply_tiered_sync_plan
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import STATE_SCOUTED_READY
from travian.modules.dead_farm_sync import (
    TieredSlotAction,
    TieredSyncPlan,
    build_tiered_sync_plan,
)


SERVER = "https://rog.x1.asia.travian.com"


class TestWaitingTransferAndAbsentGuard(unittest.TestCase):
    def _make_store_with_target(self, tmpdir: str, *, vid: int = 14375, x: int = 118, y: int = 92) -> DeadFarmStore:
        store = DeadFarmStore(Path(tmpdir) / "test.sqlite3")
        cand = DeadFarmCandidate(vid, x, y, 5, f"Natars {x}|{y}", 1, "Natars", None, None, 300, 0, 10.0)
        store.upsert_candidate(SERVER, cand)
        store.update_target(
            SERVER,
            vid,
            state=STATE_SCOUTED_READY,
            farm_list_name="auto-dead-waiting",
            slot_active=0,
        )
        return store

    def test_inactive_waiting_not_deleted_when_dest_has_no_live_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store_with_target(tmp)
            plan = build_tiered_sync_plan(
                store,
                SERVER,
                allocations=[],
                probe_allocations=[],
                unprofitable_village_ids=set(),
                existing_list_names={"auto-dead-waiting"},
                existing_slots_by_vid={
                    14375: {"list_name": "auto-dead-waiting", "active": False, "unit": "t1", "troops": 1},
                },
                target_village_ids={14375},
                deactivate_coords={(118, 92)},
                trust_live_slots=True,
                delete_ineligible=True,
                other_village_live_coords=set(),
            )
            self.assertEqual(plan.actions, [])

    def test_active_row_deactivated_not_deleted_when_dest_has_no_live_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store_with_target(tmp)
            plan = build_tiered_sync_plan(
                store,
                SERVER,
                allocations=[],
                probe_allocations=[],
                unprofitable_village_ids=set(),
                existing_list_names={"auto-dead-1-10"},
                existing_slots_by_vid={
                    14375: {"list_name": "auto-dead-1-10", "active": True, "unit": "t4", "troops": 5},
                },
                target_village_ids={14375},
                deactivate_coords={(118, 92)},
                trust_live_slots=True,
                delete_ineligible=True,
                other_village_live_coords=set(),
            )
            self.assertEqual(len(plan.actions), 1)
            self.assertEqual(plan.actions[0].action, "deactivate")
            self.assertFalse(plan.actions[0].active)
            self.assertEqual(plan.actions[0].reason, "moved_or_duplicate_on_other_village")

    def test_old_row_deleted_when_dest_already_holds_live_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store_with_target(tmp)
            plan = build_tiered_sync_plan(
                store,
                SERVER,
                allocations=[],
                probe_allocations=[],
                unprofitable_village_ids=set(),
                existing_list_names={"auto-dead-waiting"},
                existing_slots_by_vid={
                    14375: {"list_name": "auto-dead-waiting", "active": False, "unit": "t1", "troops": 1},
                },
                target_village_ids={14375},
                deactivate_coords={(118, 92)},
                trust_live_slots=True,
                delete_ineligible=True,
                other_village_live_coords={(118, 92)},
            )
            self.assertEqual(len(plan.actions), 1)
            self.assertEqual(plan.actions[0].action, "delete")
            self.assertEqual(plan.actions[0].reason, "moved_or_duplicate_on_other_village")

    def test_order_sync_actions_prioritizes_absent_adds_before_moves_and_routine_updates(self):
        actions = [
            TieredSlotAction("update_troops", 1, 1, 1, "auto-dead-1-10", "auto-dead-1-10", "t1", 5, True, 9.0, "tier"),
            TieredSlotAction("move", 2, 2, 2, "auto-dead-waiting", "auto-dead-probe", "t1", 5, True, 5.0, "probe"),
            TieredSlotAction("add", 3, 3, 3, None, "auto-dead-probe", "t1", 5, True, 0.5, "probe"),
            TieredSlotAction("add", 4, 4, 4, None, "auto-dead-probe", "t1", 5, True, 2.0, "probe"),
        ]
        ordered = _order_sync_actions_fairly(
            actions,
            live_slots_here={
                1: {"active": True},
                2: {"active": True},
            },
            absent_vids={3},
            reserved_add_move=2,
        )
        self.assertEqual([a.village_id for a in ordered], [3, 2, 1, 4])

    def test_apply_tiered_sync_plan_records_added_coords(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store_with_target(tmp, vid=99, x=73, y=116)
            plan = TieredSyncPlan(
                lists_to_create=[],
                actions=[
                    TieredSlotAction("add", 99, 73, 116, None, "auto-dead-probe", "t1", 5, True, 1.0, "probe"),
                ],
            )
            fake_lists = [{"id": 2236, "village_id": 18256, "name": "auto-dead-probe"}]
            with (
                patch("travian.modules.farm_list.open_farm_lists", return_value=None),
                patch("travian.automations.dead_farm._add_slot_to_managed_list_ui", return_value=True),
            ):
                res = apply_tiered_sync_plan(
                    object(),
                    18256,
                    plan,
                    farm_lists=fake_lists,
                    slots=[],
                    global_existing_coords=set(),
                    dry_run=False,
                    max_actions=10,
                    max_seconds=30.0,
                    store=store,
                    server=SERVER,
                )
            self.assertEqual(res["added"], 1)
            self.assertEqual(res["added_coords"], [(73, 116)])


if __name__ == "__main__":
    unittest.main()
