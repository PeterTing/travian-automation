"""Regression tests for T-38: onlyLosses default/backfill, oasis front-first ordering,
idle infantry surplus fallback on 08, and outer-ring catapult defaults.
"""

from __future__ import annotations

import json
import unittest
from unittest.mock import MagicMock, patch

from travian.automations import dead_farm
from travian.modules.dead_farm_planner import (
    PerVillagePlan,
    VillageSupply,
    evaluate_village_unit_option,
    plan_dead_farm_allocations,
    switch_probes_off_oasis_units,
)
from travian.modules.farm_rules import plan_village
from travian.modules.runtime_config import get_param


class _FakeLocator:
    def __init__(self, *, count: int = 1, checked: bool = False):
        self._count = count
        self.checked = checked
        self.check_calls = 0
        self.selected = None
        self.clicked = 0
        self.children: dict[str, _FakeLocator] = {}

    @property
    def first(self):
        return self

    def count(self) -> int:
        return self._count

    def is_checked(self) -> bool:
        return self.checked

    def check(self, force: bool = False) -> None:
        self.checked = True
        self.check_calls += 1

    def select_option(self, value: str) -> None:
        self.selected = value

    def click(self, **kwargs) -> None:
        self.clicked += 1

    def scroll_into_view_if_needed(self, **kwargs) -> None:
        pass

    def locator(self, selector: str) -> _FakeLocator:
        return self.children.get(selector, _FakeLocator(count=0))


class OnlyLossesDefaultAndBackfillTests(unittest.TestCase):
    def test_create_managed_farm_list_checks_only_losses_by_default(self):
        only_losses = _FakeLocator(count=1, checked=False)
        name_inp = _FakeLocator(count=1)
        vid_sel = _FakeLocator(count=1)
        save_btn = _FakeLocator(count=1)
        dlg = _FakeLocator(count=1)
        dlg.children = {
            'input[name="listName"]': name_inp,
            'select[name="villageId"]': vid_sel,
            'input[name="onlyLosses"]': only_losses,
            'button[type="submit"].save, button.save': save_btn,
        }
        create_btn = _FakeLocator(count=1)

        page = MagicMock()
        page.locator.side_effect = lambda sel: create_btn if sel == "button.createFarmList" else dlg

        with patch("travian.modules.patrol._click_locator", return_value=True),              patch("travian.modules.patrol._set_input", return_value=None):
            ok = dead_farm._create_managed_farm_list_ui(page, 17314, "auto-dead-probe")

        self.assertTrue(ok)
        self.assertTrue(only_losses.checked)
        self.assertEqual(only_losses.check_calls, 1)
        self.assertEqual(vid_sel.selected, "17314")

    def test_ensure_managed_lists_only_losses_updates_all_false_lists(self):
        farm_lists = [
            {"id": 1, "name": "auto-dead-probe", "only_losses": False},
            {"id": 2, "name": "auto-dead-1-10", "only_losses": True},
            {"id": 3, "name": "dead", "only_losses": False},
            {"id": 4, "name": "oasis-1", "only_losses": False},
            {"id": 5, "name": "auto-dead-waiting", "only_losses": False},
        ]
        called: list[tuple[int, str]] = []

        def fake_enable(_page, lid, lname, list_prefix="auto-dead", managed_only=False):
            called.append((lid, lname))
            return True

        with patch("travian.modules.farm_list.open_farm_lists", return_value=None),              patch.object(dead_farm, "_enable_only_losses_on_managed_list_ui", side_effect=fake_enable):
            res = dead_farm.ensure_managed_lists_only_losses(MagicMock(), farm_lists)

        # Since T-42 every farm list (not only auto-dead-*) with only_losses False is updated.
        self.assertEqual(res["updated"], 4)
        self.assertEqual(res["errors"], [])
        self.assertEqual(
            called,
            [(1, "auto-dead-probe"), (3, "dead"), (4, "oasis-1"), (5, "auto-dead-waiting")],
        )


class OasisFrontFirstOrderingTests(unittest.TestCase):
    def test_plan_village_opens_front_deactivated_row_before_back_row(self):
        rows = [
            {"list_id": 10, "slot_id": 1, "order": 0, "x": 5, "y": 0, "distance": 5.0, "active": False, "troops": {"t4": 10}},
            {"list_id": 10, "slot_id": 2, "order": 1, "x": 15, "y": 0, "distance": 15.0, "active": True, "troops": {"t4": 10}},
            {"list_id": 10, "slot_id": 3, "order": 2, "x": 50, "y": 0, "distance": 50.0, "active": False, "troops": {"t4": 10}},
        ]
        plan = plan_village(rows, tribe=7, home={"t4": 220}, world_speed=1.0, ts_level=0)
        opened_ids = [s["slot_id"] for s in plan["open"]]
        self.assertEqual(opened_ids, [1])
        self.assertEqual(plan["close"], [])


class IdleInfantrySurplusAndCatapultDefaultsTests(unittest.TestCase):
    def test_idle_infantry_surplus_fallback_used_when_cavalry_exhausted(self):
        # Village 08 (Huns, tribe=7): t4 cavalry surplus=0, huge idle t1 Mercenary surplus=15000.
        # At x=165 with total=1600, t4 passes efficiency >= 1.05 (but has 0 surplus), while t1 is
        # 0-loss positive-haul with efficiency < 1.05 -> planner must fall back to idle t1.
        v08 = VillageSupply(
            village_id=17314,
            name="08",
            tribe=7,
            x=0,
            y=0,
            population=1000,
            available_troops={"t1": 15000, "t4": 50},
            roster_troops={"t1": 15000, "t4": 50},
            smithy_levels={},
        )
        target = {
            "village_id": 99001,
            "x": 165,
            "y": 0,
            "tribe_id": 1,
            "population": 100,
            "state": "scouted_ready",
            "has_defenders": 0,
            "wall_level": 0,
            "residence_level": 0,
            "resources_json": json.dumps({"wood": 400, "clay": 400, "iron": 400, "crop": 400, "total": 1600}),
        }
        plan = plan_dead_farm_allocations(
            [target],
            [v08],
            min_efficiency_ratio=1.05,
            allow_under_surplus=False,
        )
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.allocations[0].unit, "t1")
        self.assertEqual(plan.allocations[0].source_village_id, 17314)

    def test_switch_probes_switches_oasis_cavalry_to_idle_t1_below_efficiency_floor(self):
        v08 = VillageSupply(
            village_id=17314,
            name="08",
            tribe=7,
            x=0,
            y=0,
            population=1000,
            available_troops={"t1": 15000, "t4": 50},
            roster_troops={"t1": 15000, "t4": 3000},
            smithy_levels={},
        )
        target = {
            "village_id": 99002,
            "x": 165,
            "y": 0,
            "tribe_id": 1,
            "population": 100,
            "state": "scouted_ready",
            "has_defenders": 0,
            "wall_level": 0,
            "residence_level": 0,
            "resources_json": json.dumps({"wood": 400, "clay": 400, "iron": 400, "crop": 400, "total": 1600}),
        }
        t4_opt = evaluate_village_unit_option(target, v08, "t4", min_efficiency_ratio=1.05)
        self.assertIsNotNone(t4_opt)
        plans = {
            17314: PerVillagePlan(
                source_village_id=17314,
                source_village_name="08",
                scout_village_id=None,
                scout_village_name=None,
                probe_allocations=[t4_opt],
                tiered_allocations=[],
                unprofitable_village_ids=[],
                skipped_no_troops_ids=[],
                remaining_surplus={"t1": 15000, "t4": 50},
            )
        }
        changes = switch_probes_off_oasis_units(
            plans,
            [v08],
            {99002: target},
            {17314: {"t4", "t5", "t6"}},
            surplus_by_village={17314: {"t1": 15000, "t4": 50}},
        )
        self.assertEqual(len(changes), 1)
        self.assertEqual(plans[17314].probe_allocations[0].unit, "t1")

    def test_catapult_defaults_allow_outer_ring_and_higher_throughput(self):
        self.assertEqual(get_param({}, "dead_farm.catapult_max_per_cycle"), 6)
        self.assertEqual(get_param({}, "dead_farm.catapult_max_distance"), 200.0)


if __name__ == "__main__":
    unittest.main()
