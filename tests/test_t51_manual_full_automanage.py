"""Tests for full auto-management of existing non-oasis farm lists."""

import unittest
from unittest import mock

from tests.test_manual_farm_optimizer import flist, plan, slot
from travian.modules import manual_farm_optimizer as mfo


class AsiDeletionTests(unittest.TestCase):
    def test_disabled_asi_row_with_zero_running_is_deleted(self):
        sl = slot(1, 10, 126, -92, "t1", 3, active=False)
        sl["running"] = 0
        p = plan([flist(1, "next target")], [sl], snapshot_by_coord={(126, -92): {"alliance_id": 19, "alliance_name": "ASI", "player_id": 5}})
        self.assertEqual([(a.action, a.reason, a.slot_id) for a in p.actions], [("delete", "own_alliance_asi", 10)])

    def test_active_asi_row_with_running_waves_is_deactivated_not_deleted(self):
        sl = slot(1, 11, 126, -92, "t1", 3, active=True)
        sl["running"] = 2
        p = plan([flist(1, "dead")], [sl], snapshot_by_coord={(126, -92): {"alliance_id": 19, "player_id": 5}})
        self.assertEqual([(a.action, a.reason, a.slot_id) for a in p.actions], [("deactivate", "own_alliance_asi", 11)])

    def test_unknown_running_asi_row_is_not_deleted(self):
        sl = slot(1, 12, 126, -92, "t1", 3, active=False)
        sl["running_known"] = False
        p = plan([flist(1, "dead")], [sl], snapshot_by_coord={(126, -92): {"alliance_id": 19, "player_id": 5}})
        self.assertEqual(p.actions, [])


class EfficiencyDedupeTests(unittest.TestCase):
    def test_faster_travel_time_wins_over_shorter_distance_slow_unit(self):
        # Village 1 (Roman, tribe=1): t1 Legionnaire speed=6, dist=12 -> 2.0h
        # Village 2 (Gaul, tribe=3): t4 Theutates Thunder speed=19, dist=19 -> 1.0h (wins!)
        lists = [flist(1, "dead", vid=101), flist(2, "dead-tt", vid=102)]
        slots = [
            slot(1, 1, 50, 50, "t1", 5, dist=12.0, vid=101, haul=100, bmax=250),
            slot(2, 2, 50, 50, "t4", 3, dist=19.0, vid=102, haul=100, bmax=225),
        ]
        p = plan(lists, slots, village_tribes={101: 1, 102: 3})
        dups = [a for a in p.actions if a.reason == "cross_list_duplicate"]
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0].list_id, 1)
        self.assertEqual(dups[0].action, "delete")

    def test_duplicate_with_running_waves_is_deactivated_first(self):
        lists = [flist(1, "dead", vid=101), flist(2, "dead", vid=102)]
        s1 = slot(1, 1, 50, 50, "t4", 2, dist=30.0, vid=101, haul=20, bmax=150)
        s1["running"] = 3
        s2 = slot(2, 2, 50, 50, "t4", 2, dist=10.0, vid=102, haul=20, bmax=150)
        p = plan(lists, [s1, s2], village_tribes={101: 3, 102: 3})
        dups = [a for a in p.actions if a.reason == "cross_list_duplicate"]
        self.assertEqual([(a.list_id, a.action) for a in dups], [(1, "deactivate")])

    def test_manual_duplicate_against_closer_auto_dead_list_is_deleted(self):
        lists = [flist(1, "dead", vid=101), flist(2, "auto-dead-1-10", vid=102)]
        slots = [
            slot(1, 1, 50, 50, "t4", 2, dist=40.0, vid=101, haul=20, bmax=150),
            slot(2, 2, 50, 50, "t4", 2, dist=8.0, vid=102, haul=20, bmax=150),
        ]
        p = plan(lists, slots, village_tribes={101: 3, 102: 3})
        dups = [a for a in p.actions if a.reason == "cross_list_duplicate"]
        self.assertEqual([(a.list_id, a.action) for a in dups], [(1, "delete")])


class SurplusReopenAndClearedSwordTests(unittest.TestCase):
    def test_eligible_disabled_green_rows_activate_up_to_surplus_budget(self):
        lists = [flist(1, "dead", vid=101)]
        slots = [
            slot(1, 1, 10, 10, "t4", 5, active=False, icon="1", haul=80, bmax=375, dist=5.0, vid=101),
            slot(1, 2, 20, 20, "t4", 5, active=False, icon="1", haul=40, bmax=375, dist=8.0, vid=101),
            slot(1, 3, 30, 30, "t4", 5, active=False, icon="1", haul=10, bmax=375, dist=12.0, vid=101),
        ]
        snaps = {
            (10, 10): {"village_id": 1001, "player_id": 50, "population": 50},
            (20, 20): {"village_id": 1002, "player_id": 51, "population": 50},
            (30, 30): {"village_id": 1003, "player_id": 52, "population": 50},
        }
        p = plan(
            lists,
            slots,
            village_tribes={101: 3},
            village_surplus_budgets={101: {"t4": 10}},
            snapshot_by_coord=snaps,
        )
        acts = [a for a in p.actions if a.action == "activate"]
        # Budget 10 covers the top 2 rows (5 + 5), skips the 3rd
        self.assertEqual([a.slot_id for a in acts], [1, 2])
        self.assertTrue(all(a.reason == "surplus_reopen" for a in acts))

    def test_locked_player_disabled_green_row_is_never_reopened(self):
        lists = [flist(1, "dead", vid=101)]
        slots = [slot(1, 1, 10, 10, "t4", 2, active=False, icon="1", haul=80, bmax=150, vid=101)]
        snaps = {(10, 10): {"village_id": 1001, "player_id": 999, "population": 50}}
        p = plan(
            lists,
            slots,
            village_tribes={101: 3},
            village_surplus_budgets={101: {"t4": 100}},
            snapshot_by_coord=snaps,
            locked_player_ids={999},
        )
        self.assertFalse(any(a.action == "activate" for a in p.actions))

    def test_cleared_red_sword_reopens_only_when_defender_free_and_buildings_zero_and_fresh(self):
        lists = [flist(1, "dead", vid=101)]
        # Case A: verified 0 defenders, res=0, wall=2, scouted AFTER raid -> upsize to n_min & activate
        s_ok = slot(1, 1, 10, 10, "t4", 1, active=False, icon="3", haul=0, bmax=75, vid=101)
        s_ok["raid_at"] = "1797000000"
        # Case B: still has Residence lv 3 -> must NOT reopen
        s_res = slot(1, 2, 20, 20, "t4", 5, active=False, icon="3", haul=0, bmax=375, vid=101)
        s_res["raid_at"] = "1797000000"
        # Case C: has_defenders == 1 -> must NOT reopen
        s_def = slot(1, 3, 30, 30, "t4", 5, active=False, icon="2", haul=0, bmax=375, vid=101)
        s_def["raid_at"] = "1797000000"
        # Case D: stale scout (older than raid_at) -> must NOT reopen
        s_stale = slot(1, 4, 40, 40, "t4", 5, active=False, icon="3", haul=0, bmax=375, vid=101)
        s_stale["raid_at"] = "1797000500"

        snaps = {
            (10, 10): {"village_id": 2001, "player_id": 1, "tribe_id": 5, "population": 200},
            (20, 20): {"village_id": 2002, "player_id": 1, "tribe_id": 5, "population": 200},
            (30, 30): {"village_id": 2003, "player_id": 1, "tribe_id": 5, "population": 200},
            (40, 40): {"village_id": 2004, "player_id": 1, "tribe_id": 5, "population": 200},
        }
        tgts = {
            (10, 10): {"village_id": 2001, "has_defenders": 0, "wall_level": 2, "residence_level": 0, "palace_level": 0, "command_center_level": 0, "last_scout_at": 1797000100.0},
            (20, 20): {"village_id": 2002, "has_defenders": 0, "wall_level": 0, "residence_level": 3, "palace_level": 0, "command_center_level": 0, "last_scout_at": 1797000100.0},
            (30, 30): {"village_id": 2003, "has_defenders": 1, "wall_level": 0, "residence_level": 0, "palace_level": 0, "command_center_level": 0, "last_scout_at": 1797000100.0},
            (40, 40): {"village_id": 2004, "has_defenders": 0, "wall_level": 0, "residence_level": 0, "palace_level": 0, "command_center_level": 0, "last_scout_at": 1797000100.0},
        }
        p = plan(
            lists,
            [s_ok, s_res, s_def, s_stale],
            village_tribes={101: 3},
            village_surplus_budgets={101: {"t4": 100}},
            snapshot_by_coord=snaps,
            target_by_coord=tgts,
        )
        acts = [a for a in p.actions if a.action == "activate"]
        self.assertEqual([(a.slot_id, a.reason) for a in acts], [(1, "cleared_sword_reopen")])


class ApplyDeleteAndActivateTests(unittest.TestCase):
    def test_apply_executes_delete_and_activate_and_blocks_oasis(self):
        lists = [flist(1, "dead", vid=101), flist(2, "oasis-1", vid=101)]
        s_del = slot(1, 10, 1, 1, "t4", 2, active=False, vid=101)
        s_del["running"] = 0
        s_act = slot(1, 11, 2, 2, "t4", 2, active=False, vid=101)
        s_oasis = slot(2, 12, 3, 3, "t4", 2, active=False, vid=101)
        fake_plan = mfo.ManualOptimizationPlan(
            lists_inspected=1,
            active_rows_inspected=0,
            actions=[
                mfo.ManualSlotAction("delete", 1, "dead", 101, 10, 1, 1, "t4", 2, 0, "own_alliance_asi"),
                mfo.ManualSlotAction("activate", 1, "dead", 101, 11, 2, 2, "t4", 0, 2, "surplus_reopen"),
                mfo.ManualSlotAction("delete", 2, "oasis-1", 101, 12, 3, 3, "t4", 2, 0, "own_alliance_asi"),
            ],
        )
        with (
            mock.patch("travian.modules.farm_list.open_farm_lists"),
            mock.patch("travian.modules.farm_list.activate_slot", return_value=True) as m_act,
            mock.patch("travian.modules.farm_list.deactivate_slot", return_value="ok"),
            mock.patch("travian.automations.dead_farm._delete_slot_ui", return_value=True) as m_del,
            mock.patch.object(mfo, "_scroll_slot_into_dom", return_value=True),
        ):
            summary = mfo.apply_manual_optimization_plan(
                mock.MagicMock(),
                fake_plan,
                farm_lists=lists,
                slots=[s_del, s_act, s_oasis],
                dry_run=False,
            )
        self.assertEqual(summary["deleted"], 1)
        self.assertEqual(summary["activated"], 1)
        self.assertEqual(m_del.call_count, 1)
        self.assertEqual(m_act.call_count, 1)


if __name__ == "__main__":
    unittest.main()
