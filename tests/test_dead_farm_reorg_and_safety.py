from __future__ import annotations

import inspect
import os
import tempfile
import unittest
from unittest.mock import patch

from travian.automations import dead_farm
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_sync import (
    TieredSlotAction,
    TieredSyncPlan,
    apply_surplus_activation,
    build_tiered_sync_plan,
)
from travian.modules.farm_rules import dead_farm_surplus_budget
from travian.modules.manual_farm_optimizer import (
    RaidMetrics,
    _extract_last_raid_haul,
    build_manual_optimization_plan,
)


def _cand(vid: int, x: int, y: int, pid: int = 99, aid: int | None = None, tag: str | None = None) -> DeadFarmCandidate:
    return DeadFarmCandidate(
        village_id=vid,
        x=x,
        y=y,
        tribe_id=1,
        village_name=f"V{vid}",
        player_id=pid,
        player_name=f"P{pid}",
        alliance_id=aid,
        alliance_name=tag,
        population=50,
        inactive_days=5,
        distance=10.0,
    )


class DeadFarmSafetyOrderAndCapTests(unittest.TestCase):
    def test_player_pause_and_manual_opt_precede_clutter_cleanup_in_run_dead_farm(self):
        src = inspect.getsource(dead_farm.run_dead_farm_cycle)
        idx_pause = src.index("dead_farm: player_pause")
        idx_manual = src.index("apply_manual_optimization_plan(")
        idx_sync = src.index("apply_tiered_sync_plan(")
        idx_clutter = src.index("cleanup_managed_inactive_clutter(")
        self.assertLess(idx_pause, idx_manual)
        self.assertLess(idx_manual, idx_sync)
        self.assertLess(idx_sync, idx_clutter)

    def test_per_cycle_budget_caps_are_tightly_bounded(self):
        self.assertLessEqual(dead_farm.CLUTTER_CLEANUP_MAX_DELETES, 120)
        self.assertLessEqual(dead_farm.CLUTTER_CLEANUP_MAX_SECONDS, 120.0)
        self.assertLessEqual(dead_farm.SYNC_DELETE_MAX_ACTIONS_PER_VILLAGE, 30)
        self.assertLessEqual(dead_farm.SYNC_DELETE_MAX_SECONDS_PER_VILLAGE, 60.0)

    def test_cleanup_managed_inactive_clutter_respects_waiting_list_and_budget(self):
        farm_lists = [
            {"id": 1, "name": "auto-dead-failed", "ownerVillage": {"id": 100}},
            {"id": 2, "name": "auto-dead-waiting", "ownerVillage": {"id": 100}},
            {"id": 3, "name": "fat", "ownerVillage": {"id": 100}},
            {"id": 4, "name": "oasis-1", "ownerVillage": {"id": 100}},
        ]
        slots = [
            {"list_id": 1, "slot_id": 10, "active": False, "x": 1, "y": 1},
            {"list_id": 1, "slot_id": 11, "active": False, "x": 1, "y": 2},
            {"list_id": 1, "slot_id": 12, "active": False, "x": 1, "y": 3},
            {"list_id": 1, "slot_id": 13, "active": True, "x": 1, "y": 4},
            {"list_id": 2, "slot_id": 20, "active": False, "x": 2, "y": 1},
            {"list_id": 3, "slot_id": 30, "active": False, "x": 3, "y": 1},
            {"list_id": 4, "slot_id": 40, "active": False, "x": 4, "y": 1},
        ]
        deleted_calls = []

        def fake_delete(page, lid, sid, lname, **kwargs):
            deleted_calls.append((lid, sid, lname))
            return True

        with patch("travian.modules.farm_list.open_farm_lists", return_value=None), \
             patch.object(dead_farm, "_delete_slot_from_managed_list_ui", side_effect=fake_delete):
            res = dead_farm.cleanup_managed_inactive_clutter(
                page=object(),
                slots=slots,
                farm_lists=farm_lists,
                waiting_list_name="auto-dead-waiting",
                list_prefix="auto-dead",
                max_deletes=2,
                max_seconds=45.0,
            )

        self.assertEqual(res["deleted"], 2)
        self.assertEqual(res["errors"], [])
        self.assertEqual([c[0] for c in deleted_calls], [1, 1])
        self.assertEqual([c[1] for c in deleted_calls], [10, 11])

    def test_apply_tiered_sync_plan_delete_updates_store_with_empty_string_not_null(self):
        with tempfile.TemporaryDirectory() as tmpd:
            db_path = os.path.join(tmpd, "test.sqlite3")
            store = DeadFarmStore(db_path)
            store.upsert_candidate("s1", _cand(500, 10, 20, pid=99))
            store.update_target("s1", 500, farm_list_name="auto-dead-probe", slot_active=1)

            act = TieredSlotAction(
                action="delete",
                village_id=500,
                x=10,
                y=20,
                from_list="auto-dead-probe",
                to_list="auto-dead-probe",
                unit="t4",
                troops=5,
                active=False,
                efficiency_ratio=None,
                reason="scout_failed_inactive",
            )
            plan = TieredSyncPlan(lists_to_create=[], actions=[act])
            farm_lists = [{"id": 77, "name": "auto-dead-probe", "village_id": 100}]
            slots = [{"list_id": 77, "slot_id": 888, "active": False, "x": 10, "y": 20}]

            with patch("travian.modules.farm_list.open_farm_lists", return_value=None), \
                 patch.object(dead_farm, "_delete_slot_from_managed_list_ui", return_value=True):
                summary = dead_farm.apply_tiered_sync_plan(
                    page=object(),
                    village_id=100,
                    sync_plan=plan,
                    farm_lists=farm_lists,
                    slots=slots,
                    dry_run=False,
                    store=store,
                    server="s1",
                )

            self.assertEqual(summary["errors"], [])
            self.assertEqual(summary["deleted"], 1)
            row = store.get_target("s1", 500)
            self.assertEqual(row["farm_list_name"], "")
            self.assertEqual(row["slot_active"], 0)


class WaitingListAndDeleteIneligibleTests(unittest.TestCase):
    def test_delete_ineligible_emits_delete_for_failed_and_excluded(self):
        with tempfile.TemporaryDirectory() as tmpd:
            store = DeadFarmStore(os.path.join(tmpd, "t.sqlite3"))
            store.upsert_candidate("s1", _cand(10, 1, 1, pid=10))
            store.update_target("s1", 10, state="scout_failed_inactive", farm_list_name="auto-dead-probe", slot_active=0)
            store.upsert_candidate("s1", _cand(11, 1, 2, pid=11, aid=19, tag="ASI"))
            store.update_target("s1", 11, state="scouted_ready", farm_list_name="auto-dead-1-10", slot_active=1)

            existing_slots = {
                10: {"list_name": "auto-dead-probe", "active": False, "unit": "t4", "troops": 5},
                11: {"list_name": "auto-dead-1-10", "active": True, "unit": "t4", "troops": 5},
            }
            plan = build_tiered_sync_plan(
                store,
                "s1",
                allocations=[],
                existing_list_names={"auto-dead-probe", "auto-dead-1-10"},
                existing_slots_by_vid=existing_slots,
                excluded_village_ids={11},
                delete_ineligible=True,
            )
            by_vid = {a.village_id: a for a in plan.actions}
            self.assertEqual(by_vid[10].action, "delete")
            self.assertEqual(by_vid[11].action, "delete")

    def test_apply_surplus_activation_routes_under_surplus_to_waiting_list(self):
        plan = TieredSyncPlan(
            lists_to_create=[],
            actions=[
                TieredSlotAction("add", 1, 1, 1, None, "auto-dead-probe", "t4", 10, True, 10.0, "probe"),
                TieredSlotAction("add", 2, 1, 2, None, "auto-dead-probe", "t4", 10, True, 5.0, "probe"),
            ],
        )
        new_plan, _ = apply_surplus_activation(
            plan,
            budget={"t4": 12},
            current_active={},
            waiting_list_names={"auto-dead-waiting", "auto-dead-pending"},
            waiting_list_name="auto-dead-waiting",
            existing_list_names={"auto-dead-probe"},
        )
        by_vid = {a.village_id: a for a in new_plan.actions}
        self.assertTrue(by_vid[1].active)
        self.assertEqual(by_vid[1].to_list, "auto-dead-probe")
        self.assertFalse(by_vid[2].active)
        self.assertEqual(by_vid[2].to_list, "auto-dead-waiting")
        self.assertIn("auto-dead-waiting", new_plan.lists_to_create)


class ManualOptFreshnessAndDictHaulTests(unittest.TestCase):
    def test_extract_last_raid_haul_supports_dict_raided_resources(self):
        slot = {
            "lastRaid": {
                "icon": 1,
                "raidedResources": {"wood": 100, "clay": 200, "iron": 50, "crop": 25},
                "bounty": {"capacity": 500},
            }
        }
        haul = _extract_last_raid_haul(slot)
        self.assertEqual(haul, 375)

    def test_zero_haul_freshness_guard_prevents_disabling_when_latest_raid_looted_positive(self):
        flists = [{"id": 1, "name": "fat", "ownerVillage": {"id": 100}}]
        slots = [{
            "list_id": 1, "slot_id": 10, "active": True, "x": 5, "y": 5,
            "target_village_id": 500, "troops": {"t4": 5},
            "lastRaid": {"icon": 1, "raidedResources": {"wood": 120, "clay": 0, "iron": 0, "crop": 0}, "bounty": {"capacity": 500}},
        }]
        metrics = {
            500: RaidMetrics(
                village_id=500,
                window_hours=24.0,
                raid_count=10,
                total_haul=120,
                avg_haul=1.0,
                avg_fill_ratio=0.01,
                any_red_or_yellow=False,
                last_raid_at=1000.0,
                last_raid_haul=120,
                last_raid_capacity=500,
                last_raid_fill_ratio=0.24,
                last_raid_sword="green",
                steady_haul=120.0,
            )
        }
        p = build_manual_optimization_plan(flists, slots, raid_metrics_by_vid=metrics)
        self.assertFalse(any(a.reason == "zero_haul_cranny" for a in p.actions))


class ParkedOasisSteadyBudgetTests(unittest.TestCase):
    def test_parked_inactive_oasis_list_does_not_inflate_steady_reserve_when_open_pending_zero(self):
        oasis = (
            [{"list_id": 1, "slot_id": i, "active": True, "x": i, "y": 1, "troops": {"t4": 1}, "distance": 10.0} for i in range(10)]
            + [{"list_id": 2, "slot_id": 100 + i, "active": False, "x": i, "y": 2, "troops": {"t4": 1}, "distance": 15.0} for i in range(50)]
        )
        budget = dead_farm_surplus_budget(
            home={"t4": 200},
            oasis_rows=oasis,
            tribe=1,
            open_pending=0,
        )
        self.assertGreater(budget["t4"], 100)


if __name__ == "__main__":
    unittest.main()

