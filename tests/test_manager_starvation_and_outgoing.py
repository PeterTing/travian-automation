
import unittest
from unittest.mock import patch, MagicMock

import travian.modules
from travian.modules import farm_manager, patrol


class TestStarvationProtectionAndOutgoingRead(unittest.TestCase):
    def test_step5_bounded_toggles_do_not_starve_steps_6_and_7(self):
        lists = [
            {"id": 1001, "name": "auto-dead-1-10", "village_id": 101},
            {"id": 1002, "name": "auto-dead-1-10", "village_id": 101},
            {"id": 1003, "name": "auto-dead-1-10", "village_id": 101},
            {"id": 1004, "name": "auto-dead-1-10", "village_id": 101},
        ]
        slots = [
            {"list_id": 1001, "slot_id": 1, "x": 1, "y": 1, "active": False, "troops": {"t4": 2}},
            {"list_id": 1002, "slot_id": 2, "x": 2, "y": 2, "active": False, "troops": {"t4": 2}},
            {"list_id": 1003, "slot_id": 3, "x": 3, "y": 3, "active": False, "troops": {"t4": 2}},
            {"list_id": 1004, "slot_id": 4, "x": 4, "y": 4, "active": False, "troops": {"t4": 2}},
        ]
        kinds = {str(fl["id"]): "farm" for fl in lists}
        state = {"ownership": {}, "closed_lists": {}}
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = ""
        fake_flmod.activate_slot = lambda page, lid, sid: True
        fake_flmod.deactivate_slot = lambda page, lid, sid: True
        fake_flmod._world_speed.return_value = 1.0
        fake_flmod.disabled_farm_list_ids = lambda _lists: set()
        admit_mock = MagicMock()
        with patch.object(travian.modules, "farm_list", fake_flmod), \
             patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}), \
             patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[]), \
             patch("travian.modules.farm_rules.disabled_farm_list_ids", return_value=set()), \
             patch("travian.modules.target_admission.load_policy", return_value=None), \
             patch("travian.modules.farm_manager._release_waiting"), \
             patch("travian.modules.farm_manager._admit_scouted_ready", admit_mock), \
             patch("travian.modules.farm_manager._read_back_slot_active", return_value=True), \
             patch("travian.modules.farm_manager.returning_before", return_value={}), \
             patch("travian.modules.troop_ledger.load_ledgers", return_value={}), \
             patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t4": 500}, "home": {"t4": 500}, "tribe": 3}):
            res = farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        self.assertEqual(len(res["opened"]), farm_manager.MAX_WHOLE_LIST_TOGGLES_PER_PASS)
        admit_mock.assert_called_once()

    def test_open_cap_is_per_village_so_no_village_starves(self):
        lists = [
            {"id": 1001, "name": "auto-dead-1-10", "village_id": 101},
            {"id": 1002, "name": "auto-dead-1-10", "village_id": 102},
            {"id": 1003, "name": "auto-dead-1-10", "village_id": 103},
            {"id": 1004, "name": "auto-dead-1-10", "village_id": 104},
        ]
        slots = [
            {"list_id": 1001, "slot_id": 1, "x": 1, "y": 1, "active": False, "troops": {"t4": 2}},
            {"list_id": 1002, "slot_id": 2, "x": 2, "y": 2, "active": False, "troops": {"t4": 2}},
            {"list_id": 1003, "slot_id": 3, "x": 3, "y": 3, "active": False, "troops": {"t4": 2}},
            {"list_id": 1004, "slot_id": 4, "x": 4, "y": 4, "active": False, "troops": {"t4": 2}},
        ]
        kinds = {str(fl["id"]): "farm" for fl in lists}
        state = {"ownership": {}, "closed_lists": {}}
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = ""
        fake_flmod.activate_slot = lambda page, lid, sid: True
        fake_flmod.deactivate_slot = lambda page, lid, sid: True
        fake_flmod._world_speed.return_value = 1.0
        fake_flmod.disabled_farm_list_ids = lambda _lists: set()
        admit_mock = MagicMock()
        with patch.object(travian.modules, "farm_list", fake_flmod), \
             patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}), \
             patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[]), \
             patch("travian.modules.farm_rules.disabled_farm_list_ids", return_value=set()), \
             patch("travian.modules.target_admission.load_policy", return_value=None), \
             patch("travian.modules.farm_manager._release_waiting"), \
             patch("travian.modules.farm_manager._admit_scouted_ready", admit_mock), \
             patch("travian.modules.farm_manager._read_back_slot_active", return_value=True), \
             patch("travian.modules.farm_manager.returning_before", return_value={}), \
             patch("travian.modules.troop_ledger.load_ledgers", return_value={}), \
             patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t4": 500}, "home": {"t4": 500}, "tribe": 3}):
            res = farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        # Four villages, one closed list each: every village gets its own turn.
        self.assertEqual(len(res["opened"]), 4, res)
        admit_mock.assert_called_once()

    def test_outgoing_raid_to_reads_troop_details(self):
        page = MagicMock()
        page.evaluate.return_value = ["07-1C 掠奪未被佔領的綠洲 (123|144)"]
        with patch("travian.modules.patrol._goto"):
            self.assertIs(patrol.outgoing_raid_to(page, 18059, 123, 144), True)
        page.evaluate.return_value = ["由 未被佔領的綠洲 (123|144) 歸來"]
        with patch("travian.modules.patrol._goto"):
            self.assertIs(patrol.outgoing_raid_to(page, 18059, 123, 144), False)
        page.evaluate.return_value = []
        with patch("travian.modules.patrol._goto"):
            self.assertIs(patrol.outgoing_raid_to(page, 18059, 123, 144), False)

    def test_step5_uses_live_viewdata_home_over_stale_ledger(self):
        # Village 16572 has stale ledger home t3=1547, but live viewData home t3=33.
        # Low-efficiency list #2283 needs t3=228 -> MUST stay closed (never open on stale ledger!).
        lists = [{"id": 2283, "name": "auto-tier-low", "village_id": 16572}]
        slots = [
            {"list_id": 2283, "slot_id": 1, "x": 110, "y": 83, "active": True, "troops": {"t3": 104}},
            {"list_id": 2283, "slot_id": 2, "x": 79, "y": 112, "active": True, "troops": {"t3": 124}},
        ]
        kinds = {"2283": "farm"}
        state = {"ownership": {}, "closed_lists": {}}
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = ""
        fake_flmod.activate_slot = lambda page, lid, sid: True
        fake_flmod.deactivate_slot = lambda page, lid, sid: True
        fake_flmod._world_speed.return_value = 1.0
        fake_flmod.disabled_farm_list_ids = lambda _lists: set()
        with patch.object(travian.modules, "farm_list", fake_flmod),              patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}),              patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[]),              patch("travian.modules.farm_rules.disabled_farm_list_ids", return_value=set()),              patch("travian.modules.target_admission.load_policy", return_value=None),              patch("travian.modules.farm_manager._release_waiting"),              patch("travian.modules.farm_manager._admit_scouted_ready"),              patch("travian.modules.farm_manager._read_back_slot_active", return_value=False),              patch("travian.modules.farm_manager.returning_before", return_value={}),              patch("travian.modules.troop_snapshot.read_viewdata_home_troops", return_value={16572: {"t3": 33}}),              patch("travian.modules.troop_ledger.load_ledgers", return_value={}),              patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t3": 9102}, "home": {"t3": 1547}, "tribe": 1}):
            res = farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        self.assertEqual(len(res["closed"]), 2)
        self.assertIn("2283", state["closed_lists"])

    def test_unaffordable_open_lists_close_without_cap(self):
        lists = [
            {"id": 2001, "name": "auto-dead-1-10", "village_id": 201},
            {"id": 2002, "name": "auto-dead-1-10", "village_id": 202},
            {"id": 2003, "name": "auto-dead-1-10", "village_id": 203},
            {"id": 2004, "name": "auto-dead-1-10", "village_id": 204},
        ]
        slots = [
            {"list_id": 2001, "slot_id": 1, "x": 1, "y": 1, "active": True, "troops": {"t4": 50}},
            {"list_id": 2002, "slot_id": 2, "x": 2, "y": 2, "active": True, "troops": {"t4": 50}},
            {"list_id": 2003, "slot_id": 3, "x": 3, "y": 3, "active": True, "troops": {"t4": 50}},
            {"list_id": 2004, "slot_id": 4, "x": 4, "y": 4, "active": True, "troops": {"t4": 50}},
        ]
        kinds = {str(fl["id"]): "farm" for fl in lists}
        state = {"ownership": {}, "closed_lists": {}}
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = ""
        fake_flmod.activate_slot = lambda page, lid, sid: True
        fake_flmod.deactivate_slot = lambda page, lid, sid: True
        fake_flmod._world_speed.return_value = 1.0
        fake_flmod.disabled_farm_list_ids = lambda _lists: set()
        with patch.object(travian.modules, "farm_list", fake_flmod),              patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}),              patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[]),              patch("travian.modules.farm_rules.disabled_farm_list_ids", return_value=set()),              patch("travian.modules.target_admission.load_policy", return_value=None),              patch("travian.modules.farm_manager._release_waiting"),              patch("travian.modules.farm_manager._admit_scouted_ready"),              patch("travian.modules.farm_manager._read_back_slot_active", return_value=False),              patch("travian.modules.farm_manager.returning_before", return_value={}),              patch("travian.modules.troop_snapshot.read_viewdata_home_troops", return_value={201: {"t4": 1}, 202: {"t4": 1}, 203: {"t4": 1}, 204: {"t4": 1}}),              patch("travian.modules.troop_ledger.load_ledgers", return_value={}),              patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t4": 500}, "home": {"t4": 500}, "tribe": 3}):
            res = farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        self.assertEqual(len(res["closed"]), 4, res)


    def test_oasis_reserved_first_and_safe_return_buffer_closes_starving_oases(self):
        # Live village 18818 reproduction: home t4=21, returning=183, total=8872.
        # Safe next_round = 21 + int(183 * 0.85) = 176.
        # Active oasis demand = 58 + 84 + 57 = 199 -> lowest-eff oasis rows closed so kept <= 176,
        # and farm list 2287 (t4=131) is closed even if its eff were higher.
        nr = farm_manager.compute_next_round_budget({"t4": 21}, {"t4": 183}, {"t4": 8872})
        self.assertEqual(nr["t4"], 176)
        oases = [
            {"list_id": "1397", "slot_id": "o1", "x": 1, "y": 1, "distance": 5, "troops": {"t4": 58}, "active": True},
            {"list_id": "763", "slot_id": "o2", "x": 2, "y": 2, "distance": 10, "troops": {"t4": 84}, "active": True},
            {"list_id": "2210", "slot_id": "o3", "x": 3, "y": 3, "distance": 20, "troops": {"t4": 57}, "active": True},
        ]
        farms = {
            "2287": [{"list_id": "2287", "slot_id": "f1", "x": 4, "y": 4, "troops": {"t4": 131}, "active": True}],
        }
        plan = farm_manager.plan_unified_village_budget(
            farms,
            oases,
            eff_by_list={"2287": 999.0},
            eff_by_oasis={"1397:1:1": 90.0, "763:2:2": 70.0, "2210:3:3": 40.0},
            steady_demand_fn=lambda sl: dict(sl["troops"]),
            total_budget={"t4": 8872},
            next_round_budget=nr,
            reserve_oasis_first=True,
        )
        self.assertEqual([s["slot_id"] for s in plan["oasis_keep"]], ["o1", "o2"])
        self.assertEqual([s["slot_id"] for s in plan["oasis_close"]], ["o3"])
        self.assertEqual(plan["farm_decisions"]["2287"], "close")
        self.assertEqual(plan["remaining_round"]["t4"], 34)

    def test_mixed_unit_lists_closed_by_scarce_unit_and_opened_when_recovered(self):
        # Live village 16572 (#2234 needs t3=81, t5=168; #2169 needs t3=4)
        farms_16572 = {
            "2234": [{"list_id": "2234", "slot_id": "a", "troops": {"t3": 81, "t5": 168}, "active": True}],
            "2169": [{"list_id": "2169", "slot_id": "b", "troops": {"t3": 4}, "active": True}],
        }
        p_low = farm_manager.plan_unified_village_budget(
            farms_16572, [],
            eff_by_list={"2234": 10.42, "2169": 5.01}, eff_by_oasis={},
            steady_demand_fn=lambda sl: dict(sl["troops"]),
            total_budget={"t3": 9119, "t5": 11402},
            next_round_budget={"t3": 54, "t5": 2422},
            reserve_oasis_first=True,
        )
        self.assertEqual(p_low["farm_decisions"], {"2234": "close", "2169": "open"})

        p_ok = farm_manager.plan_unified_village_budget(
            farms_16572, [],
            eff_by_list={"2234": 8.11, "2169": 5.01}, eff_by_oasis={},
            steady_demand_fn=lambda sl: dict(sl["troops"]),
            total_budget={"t3": 9119, "t5": 11402},
            next_round_budget={"t3": 217, "t5": 3901},
            reserve_oasis_first=True,
        )
        self.assertEqual(p_ok["farm_decisions"], {"2234": "open", "2169": "open"})

        # Live village 18256 (#2243 needs t1=655, t6=92; oasis 1931 needs t1=54; #2235 needs t1=32)
        p_18256 = farm_manager.plan_unified_village_budget(
            {
                "2243": [{"list_id": "2243", "slot_id": "c", "troops": {"t1": 655, "t6": 92}, "active": True}],
                "2235": [{"list_id": "2235", "slot_id": "d", "troops": {"t1": 32, "t6": 41}, "active": True}],
            },
            [{"list_id": "1931", "slot_id": "o1", "x": 75, "y": 59, "distance": 5, "troops": {"t1": 54, "t6": 27}, "active": True}],
            eff_by_list={"2243": 5.0, "2235": 4.0}, eff_by_oasis={"1931:75:59": 23.1},
            steady_demand_fn=lambda sl: dict(sl["troops"]),
            total_budget={"t1": 24689, "t6": 6218},
            next_round_budget={"t1": 179, "t6": 1880},
            reserve_oasis_first=True,
        )
        self.assertEqual(p_18256["farm_decisions"]["2243"], "close")
        self.assertEqual(p_18256["farm_decisions"]["2235"], "open")
        self.assertEqual(len(p_18256["oasis_keep"]), 1)

    def test_shortage_closes_batch_before_checkpoint_and_largest_first(self):
        lists = [
            {"id": 3001, "name": "auto-dead-1-10", "village_id": 301},
            {"id": 3002, "name": "auto-dead-1-10", "village_id": 302},
        ]
        slots = [
            {"list_id": 3001, "slot_id": 1, "x": 1, "y": 1, "active": True, "troops": {"t4": 50}},
            {"list_id": 3002, "slot_id": 2, "x": 2, "y": 2, "active": True, "troops": {"t4": 50}},
            {"list_id": 3002, "slot_id": 3, "x": 2, "y": 3, "active": True, "troops": {"t4": 50}},
            {"list_id": 3002, "slot_id": 4, "x": 2, "y": 4, "active": True, "troops": {"t4": 50}},
        ]
        kinds = {"3001": "farm", "3002": "farm"}
        state = {"ownership": {}, "closed_lists": {}}
        events = []
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = ""
        fake_flmod.activate_slot = lambda page, lid, sid: True
        fake_flmod.deactivate_slot = lambda page, lid, sid: (events.append(("close", lid, sid)) or True)
        fake_flmod._world_speed.return_value = 1.0
        fake_flmod.disabled_farm_list_ids = lambda _lists: set()
        with patch.object(travian.modules, "farm_list", fake_flmod), \
             patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}), \
             patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[]), \
             patch("travian.modules.farm_rules.disabled_farm_list_ids", return_value=set()), \
             patch("travian.modules.target_admission.load_policy", return_value=None), \
             patch("travian.modules.farm_manager._release_waiting"), \
             patch("travian.modules.farm_manager._admit_scouted_ready"), \
             patch("travian.modules.farm_manager._read_back_slot_active", return_value=False), \
             patch("travian.modules.farm_manager._safe_checkpoint", side_effect=lambda lbl: events.append(("cp", lbl))), \
             patch("travian.modules.farm_manager.returning_before", return_value={}), \
             patch("travian.modules.troop_snapshot.read_viewdata_home_troops", return_value={301: {"t4": 1}, 302: {"t4": 1}}), \
             patch("travian.modules.troop_ledger.load_ledgers", return_value={}), \
             patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t4": 500}, "home": {"t4": 500}, "tribe": 3}):
            res = farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        self.assertEqual(len(res["closed"]), 4)
        close_lids = [e[1] for e in events if e[0] == "close"]
        self.assertEqual(close_lids, [3002, 3002, 3002, 3001])
        self.assertEqual([e for e in events if e[0] == "cp"], [("cp", "farm_manager:closes_done")])

if __name__ == "__main__":
    unittest.main()
