
import unittest
from unittest.mock import patch, MagicMock

import travian.modules
from travian.modules import farm_manager, patrol


class TestStarvationProtectionAndOutgoingRead(unittest.TestCase):
    def test_step5_bounded_toggles_do_not_starve_steps_6_and_7(self):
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
        self.assertEqual(len(res["opened"]), farm_manager.MAX_WHOLE_LIST_TOGGLES_PER_PASS)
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


if __name__ == "__main__":
    unittest.main()
