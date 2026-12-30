
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

from travian.modules import farm_manager
from travian.modules.dead_farm_player_pause import pause_rows
from travian.modules.dead_farm_sync import TieredSyncPlan
from travian.automations.dead_farm import apply_tiered_sync_plan


class TestSoleWriterAndMixedListFix(unittest.TestCase):
    def test_finder_role_skips_non_pending_sync_actions(self):
        plan = TieredSyncPlan(
            lists_to_create=["auto-dead-1-10", "auto-dead-probe"],
            actions=[
                SimpleNamespace(action="update_troops", target_village_id=1, x=10, y=20, from_list="auto-dead-1-10", to_list="auto-dead-1-10", unit="t4", troops=5, active=True, reason="full_upsize"),
                SimpleNamespace(action="move", target_village_id=2, x=36, y=78, from_list="auto-dead-pending", to_list="auto-dead-probe", unit="t4", troops=2, active=True, reason="reopen_demolished_waiting"),
                SimpleNamespace(action="add", target_village_id=3, x=1, y=2, from_list=None, to_list="auto-dead-1-10", unit="t4", troops=2, active=True, reason="new"),
                SimpleNamespace(action="deactivate", target_village_id=4, x=3, y=4, from_list="auto-dead-1-10", to_list=None, unit="t4", troops=2, active=False, reason="off"),
            ],
        )
        with farm_manager.role("finder"):
            with patch("travian.modules.farm_list.open_farm_lists") as mock_open:
                res = apply_tiered_sync_plan(MagicMock(), 17314, plan, dry_run=False)
                mock_open.assert_not_called()
        self.assertEqual(res["added"], 0)
        self.assertEqual(res["errors"], [])

    def test_finder_role_player_pause_skips_ui_deactivate(self):
        rows = [{"list_id": 2238, "list_name": "auto-dead-1-10", "slot_id": 113971, "x": -129, "y": -133}]
        with farm_manager.role("finder"):
            with patch("travian.modules.farm_list.deactivate_slot") as mock_deact:
                paused, errors = pause_rows(MagicMock(), rows)
                mock_deact.assert_not_called()
        self.assertEqual(paused, [])
        self.assertEqual(errors, [])

    def test_natar_ownership_notice_does_not_mix_closed_non_oasis_list(self):
        lists = [{"id": 2238, "name": "auto-dead-1-10", "village_id": 17314}]
        slots = [
            {"list_id": 2238, "slot_id": 113971, "x": -129, "y": -133, "active": False, "troops": {"t4": 2}, "target_name": "Natars"},
            {"list_id": 2238, "slot_id": 113628, "x": -122, "y": -148, "active": False, "troops": {"t4": 2}, "target_name": "Dead"},
        ]
        kinds = {"2238": "farm"}
        state = {"ownership": {"2238:-129:-133": {"at": 1}}, "closed_lists": {"2238": {"reason": "troop_shortage_tier"}}}
        fake_flmod = MagicMock()
        fake_flmod.read_ownership_notice.return_value = "Natars (-129|-133)"
        fake_flmod.activate_slot.return_value = True
        fake_flmod.deactivate_slot.return_value = True
        fake_flmod._world_speed.return_value = 1.0
        with patch.dict("sys.modules", {"travian.modules.farm_list": fake_flmod}), \
             patch("travian.modules.farm_rules.parse_ownership_notice", return_value=[{"x": -129, "y": -133, "name": "Natars"}]), \
             patch("travian.modules.target_admission.load_policy", return_value=None), \
             patch("travian.modules.farm_manager._release_waiting"), \
             patch("travian.modules.farm_manager._admit_scouted_ready"), \
             patch("travian.modules.troop_ledger.load_ledgers", return_value={}), \
             patch("travian.modules.troop_ledger.village_supply", return_value={"total": {"t4": 0}, "home": {"t4": 0}, "tribe": 3}):
            farm_manager.run_managers(MagicMock(), lists, slots, kinds, state)
        fake_flmod.activate_slot.assert_not_called()
        self.assertFalse(slots[0]["active"])
        self.assertNotIn("2238:-129:-133", state["ownership"])


if __name__ == "__main__":
    unittest.main()
