"""Oasis red/yellow rows return to the oasis list; they are not parked in quarantine."""
from __future__ import annotations

import unittest

from travian.v2.efficiency import estimate_oasis_cycle_reward
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, VillageState


def _village():
    return VillageState(
        18818, "09-3C", 7, 0, 0,
        total_troops={"t4": 5000, "t5": 5000, "t6": 5000},
        artifact_factor=2.0, tournament_level=20,
    )


def _slot(xy, *, icon, active, list_name="oasis-wood-crop"):
    x, y = (int(p) for p in xy.split("|"))
    return SlotRecord(
        18818, 1398, list_name, abs(x) + abs(y) + 1, x, y, xy,
        distance=8.0, troops={"t4": 1, "t5": 1, "t6": 1},
        active=active, icon=icon, is_oasis=True,
    )


def _plan(slots, meta):
    return ListOrganizer(mode="same_unit", send_interval_seconds=613.0).organize(
        villages={18818: _village()}, slots=slots, targets={}, oasis_meta=meta, raid_stats={}
    )


def _rows(plan):
    vp = plan.villages[18818]
    listed = {r.xy: (pl, r) for pl in vp.lists for r in pl.rows}
    quarantined = {r.xy for r in vp.quarantine_red + vp.quarantine_yellow}
    return vp, listed, quarantined


class TestOasisSwordReturn(unittest.TestCase):
    def test_verified_clearing_activates_red_oasis_on_oasis_list(self):
        slot = _slot("4|4", icon=3, active=False)
        meta = {"4|4": OasisMeta("4|4", "wood", clearing_verified=True, clearing_note="clearing_landed_after_close")}
        plan = _plan([slot], meta)
        vp, listed, quarantined = _rows(plan)
        self.assertNotIn("4|4", quarantined)
        pl, row = listed["4|4"]
        self.assertTrue(str(pl.kind).startswith("oasis"))
        self.assertTrue(row.active)
        self.assertFalse(row.needs_clearing)
        self.assertFalse(any(d.op == "quarantine_move" and d.xy == "4|4" for d in vp.diffs))
        self.assertTrue(any(d.op == "activate" and d.xy == "4|4" for d in vp.diffs))

    def test_unverified_red_oasis_stays_on_oasis_list_closed_for_clearing(self):
        slot = _slot("5|5", icon=3, active=False)
        meta = {"5|5": OasisMeta("5|5", "wood", clearing_verified=False, clearing_note="no_clearing_after_last_close")}
        plan = _plan([slot], meta)
        vp, listed, quarantined = _rows(plan)
        self.assertNotIn("5|5", quarantined)
        pl, row = listed["5|5"]
        self.assertTrue(str(pl.kind).startswith("oasis"))
        self.assertFalse(row.active)
        self.assertTrue(row.needs_clearing)
        self.assertFalse(any(d.op == "quarantine_move" for d in vp.diffs))

    def test_row_already_on_red_sword_list_moves_back_to_oasis_list(self):
        slot = _slot("6|6", icon=2, active=False, list_name="v2-red-sword")
        meta = {"6|6": OasisMeta("6|6", "wood", clearing_verified=True, clearing_note="clearing_landed_after_close")}
        plan = _plan([slot], meta)
        vp, listed, quarantined = _rows(plan)
        self.assertNotIn("6|6", quarantined)
        pl, row = listed["6|6"]
        self.assertTrue(str(pl.kind).startswith("oasis"))
        self.assertTrue(row.active)
        moves = [d for d in vp.diffs if d.op == "move_slot" and d.xy == "6|6"]
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0].source_list, "v2-red-sword")
        self.assertEqual(moves[0].target_list, pl.name)

    def test_open_red_oasis_with_clearing_in_flight_stays_open(self):
        slot = _slot("7|7", icon=3, active=True)
        meta = {"7|7": OasisMeta("7|7", "wood", clearing_verified=False, clearing_note="clearing_in_flight")}
        plan = _plan([slot], meta)
        _, listed, quarantined = _rows(plan)
        self.assertNotIn("7|7", quarantined)
        self.assertTrue(listed["7|7"][1].active)

    def test_open_red_oasis_without_clearing_in_flight_closes_for_clearing(self):
        slot = _slot("8|8", icon=3, active=True)
        meta = {"8|8": OasisMeta("8|8", "wood", clearing_verified=False, clearing_note="no_clearing_after_last_close")}
        plan = _plan([slot], meta)
        vp, listed, quarantined = _rows(plan)
        self.assertNotIn("8|8", quarantined)
        row = listed["8|8"][1]
        self.assertFalse(row.active)
        self.assertTrue(row.needs_clearing)

    def test_dead_farm_red_sword_still_quarantines(self):
        slot = SlotRecord(
            18818, 1, "auto-dead-1-10", 9, 9, 9, "9|9",
            distance=8.0, troops={"t4": 2}, active=True, icon=3, is_oasis=False,
        )
        plan = _plan([slot], {})
        vp, listed, quarantined = _rows(plan)
        self.assertIn("9|9", quarantined)
        self.assertNotIn("9|9", listed)

    def test_competitor_flag_does_not_apply_fixed_discount(self):
        base = OasisMeta("1|1", "wood", animals={"rat": 1}, last_cleared_hours_ago=2.0)
        flagged = OasisMeta("2|2", "wood", animals={"rat": 1}, last_cleared_hours_ago=2.0, competitor_detected=True)
        hist = OasisMeta("3|3", "wood", recent_kill_rewards=[40.0, 20.0], competitor_detected=True)
        hist_plain = OasisMeta("4|4", "wood", recent_kill_rewards=[40.0, 20.0])
        meta = {"1|1": base, "2|2": flagged, "3|3": hist, "4|4": hist_plain}
        self.assertEqual(
            estimate_oasis_cycle_reward("1|1", meta, send_interval_seconds=613.0),
            estimate_oasis_cycle_reward("2|2", meta, send_interval_seconds=613.0),
        )
        self.assertEqual(
            estimate_oasis_cycle_reward("3|3", meta, send_interval_seconds=613.0),
            estimate_oasis_cycle_reward("4|4", meta, send_interval_seconds=613.0),
        )


if __name__ == "__main__":
    unittest.main()
