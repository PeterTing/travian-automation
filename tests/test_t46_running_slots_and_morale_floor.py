"""Unit tests for T-46 root-cause fixes:
1. Preserve running farm-list slots on delete/move/cleanup (prevents orphaned green iReport1 floods).
2. Account-total morale population & palace/command-center passive defense in dead_farm_planner.
3. Non-disruptive defense-scout backfill for active/scouted_ready targets with wall_level=None.
4. Manual farm optimizer uses total account population for morale and never downsizes unscouted dead-farm targets.
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from travian.automations.dead_farm import (
    _slot_has_running_attacks,
    apply_tiered_sync_plan,
    cleanup_managed_inactive_clutter,
)
from travian.modules.dead_farm_planner import (
    VillageSupply,
    evaluate_village_unit_option,
)
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    STATE_ACTIVE,
    STATE_SCOUTED_READY,
    plan_next_scouts,
)
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan


class _DummyPage:
    pass


class _FakeStore:
    def __init__(self, targets):
        self._targets = targets

    def list_targets(self, server):
        return list(self._targets)

    def update_target(self, *args, **kwargs):
        pass


class RunningSlotPreservationTests(unittest.TestCase):
    def test_slot_has_running_attacks_helper(self):
        self.assertFalse(_slot_has_running_attacks(None))
        self.assertFalse(_slot_has_running_attacks({}))
        self.assertFalse(_slot_has_running_attacks({"is_running": False, "running": 0}))
        self.assertTrue(_slot_has_running_attacks({"is_running": True, "running": 0}))
        self.assertTrue(_slot_has_running_attacks({"isRunning": True}))
        self.assertTrue(_slot_has_running_attacks({"is_running": False, "running": 3}))

    def test_cleanup_skips_inactive_slots_with_running_waves(self):
        farm_lists = [{"id": 2243, "name": "auto-dead-1-10", "village_id": 18256}]
        slots = [
            {"list_id": 2243, "list_name": "auto-dead-1-10", "slot_id": "s1", "x": 10, "y": 20, "active": False, "is_running": True, "running": 5},
            {"list_id": 2243, "list_name": "auto-dead-1-10", "slot_id": "s2", "x": 11, "y": 21, "active": False, "is_running": False, "running": 0},
        ]
        deleted = []
        with patch("travian.modules.farm_list.open_farm_lists"), patch(
            "travian.automations.dead_farm._delete_slot_from_managed_list_ui",
            side_effect=lambda page, lid, sid, *a, **kw: deleted.append(sid) or True,
        ):
            summary = cleanup_managed_inactive_clutter(_DummyPage(), slots, farm_lists)
        self.assertEqual(summary["skipped_running"], 1)
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(deleted, ["s2"])

    def test_apply_tiered_sync_defers_delete_and_move_when_running(self):
        farm_lists = [
            {"id": 100, "name": "auto-dead-probe", "village_id": 18256},
            {"id": 101, "name": "auto-dead-1-10", "village_id": 18256},
        ]
        slots = [
            {"list_id": 100, "village_id": 18256, "list_name": "auto-dead-probe", "slot_id": "s_del", "x": 1, "y": 2, "active": True, "is_running": True, "running": 4, "troops": {"t1": 5}},
            {"list_id": 100, "village_id": 18256, "list_name": "auto-dead-probe", "slot_id": "s_mov", "x": 3, "y": 4, "active": True, "is_running": True, "running": 2, "troops": {"t1": 5}},
        ]
        plan = SimpleNamespace(
            village_id=18256,
            lists_to_create=[],
            actions=[
                SimpleNamespace(action="delete", village_id=9001, x=1, y=2, from_list="auto-dead-probe", to_list="auto-dead-probe", unit="t1", troops=0, active=False, reason="removed"),
                SimpleNamespace(action="move", village_id=9002, x=3, y=4, from_list="auto-dead-probe", to_list="auto-dead-1-10", unit="t1", troops=7, active=True, reason="promoted"),
            ],
        )
        deleted = []
        deactivated = []
        added = []
        moved = []
        with patch("travian.modules.farm_list_ui.move_slot_via_edit", side_effect=lambda p, a, sid, b: (moved.append((a, sid, b)), (True, ""))[1]), patch("travian.modules.farm_list.open_farm_lists"), patch(
            "travian.modules.farm_list.deactivate_slot",
            side_effect=lambda page, lid, sid: deactivated.append((lid, sid)) or True,
        ), patch(
            "travian.automations.dead_farm._delete_slot_from_managed_list_ui",
            side_effect=lambda page, lid, sid, *a, **kw: deleted.append((lid, sid)) or True,
        ), patch(
            "travian.automations.dead_farm._add_slot_to_managed_list_ui",
            side_effect=lambda page, lid, lname, **kw: added.append((lid, kw["x"], kw["y"])) or True,
        ):
            summary = apply_tiered_sync_plan(
                _DummyPage(),
                18256,
                plan,
                farm_lists=farm_lists,
                slots=slots,
                dry_run=False,
            )
        self.assertEqual(deleted, [(100, "s_del")])
        self.assertEqual(summary["deferred_running"], 0)
        self.assertEqual(moved, [(100, "s_mov", 101)])
        self.assertEqual(added, [])


class MoraleAndPalaceDefenseTests(unittest.TestCase):
    def test_palace_and_command_center_raise_n_min(self):
        v = VillageSupply(village_id=18268, name="02", x=0, y=0, tribe=3, available_troops={"t4": 500}, population=15000)
        base_target = {
            "village_id": 1001, "x": 10, "y": 10, "tribe_id": 1, "population": 120,
            "wall_level": 0, "residence_level": 0, "palace_level": 0, "command_center_level": 0,
            "resources_json": '{"total": 20000}',
        }
        palace_target = dict(base_target, palace_level=8)
        cc_target = dict(base_target, command_center_level=8)

        opt_base = evaluate_village_unit_option(base_target, v, "t4", allow_below_efficiency_floor=True)
        opt_pal = evaluate_village_unit_option(palace_target, v, "t4", allow_below_efficiency_floor=True)
        opt_cc = evaluate_village_unit_option(cc_target, v, "t4", allow_below_efficiency_floor=True)
        self.assertIsNotNone(opt_base)
        self.assertIsNotNone(opt_pal)
        self.assertIsNotNone(opt_cc)
        self.assertGreater(opt_pal.n_min, opt_base.n_min)
        self.assertEqual(opt_pal.n_min, opt_cc.n_min)

    def test_high_account_population_raises_n_min_via_morale(self):
        target = {
            "village_id": 1002, "x": 10, "y": 10, "tribe_id": 1, "population": 100,
            "wall_level": 4, "residence_level": 1, "resources_json": '{"total": 20000}',
        }
        v_low = VillageSupply(village_id=18268, name="02", x=0, y=0, tribe=3, available_troops={"t4": 500}, population=100)
        v_high = VillageSupply(village_id=18268, name="02", x=0, y=0, tribe=3, available_troops={"t4": 500}, population=15000)
        opt_low = evaluate_village_unit_option(target, v_low, "t4", allow_below_efficiency_floor=True)
        opt_high = evaluate_village_unit_option(target, v_high, "t4", allow_below_efficiency_floor=True)
        self.assertIsNotNone(opt_low)
        self.assertIsNotNone(opt_high)
        self.assertGreater(opt_high.n_min, opt_low.n_min)


class DefenseScoutBackfillTests(unittest.TestCase):
    def test_plan_next_scouts_queues_defense_scout_for_unscouted_active_target(self):
        store = _FakeStore([
            {"village_id": 1, "x": 10, "y": 10, "state": STATE_ACTIVE, "wall_level": None, "next_scout_after": None},
            {"village_id": 2, "x": 11, "y": 11, "state": STATE_SCOUTED_READY, "wall_level": 0, "next_scout_after": None},
            {"village_id": 3, "x": 12, "y": 12, "state": STATE_ACTIVE, "wall_level": None, "next_scout_after": 9999999999.0},
        ])
        acts = plan_next_scouts(store, "https://example.test", now=1000.0)
        self.assertEqual([(a.village_id, a.mode) for a in acts], [(1, SCOUT_MODE_DEFENSE)])


class ManualOptimizerUnscoutedAndMoraleTests(unittest.TestCase):
    def test_manual_optimizer_does_not_downsize_unscouted_dead_farm_target(self):
        farm_lists = [{"id": 50, "name": "dead", "village_id": 18256}]
        slots = [{
            "list_id": 50, "village_id": 18256, "slot_id": "s1", "x": 92, "y": -76,
            "active": True, "icon": "1", "troops": {"t1": 50},
            "last_raid_haul": 1000, "last_raid_booty_max": 3000,
        }]
        plan = build_manual_optimization_plan(
            farm_lists,
            slots,
            village_tribes={18256: 2},
            village_pops={18256: 500, 18268: 15000},
            target_by_coord={(92, -76): {
                "village_id": 6507, "x": 92, "y": -76, "tribe_id": 2, "population": 345,
                "wall_level": None, "residence_level": None, "palace_level": None, "command_center_level": None,
            }},
        )
        downsizes = [a for a in plan.actions if a.action == "update_troops" and "downsize" in a.reason]
        self.assertEqual(downsizes, [])


if __name__ == "__main__":
    unittest.main()
