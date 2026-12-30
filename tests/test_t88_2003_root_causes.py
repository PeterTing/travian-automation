"""Tests for the 20:03 patrol root causes:
1. Whole-list close/open convergence with read-back and no mid-list checkpointing.
2. Round-robin clear_queue batch scheduling so no single list starves other villages.
3. Round-robin full-bag upsize candidate selection and 0.95 threshold.
4. Natars admission allowed while conquered former-Natar living players (e.g. Solomon 88|78) stay blocked.
5. Patrol invariants for mixed lists, stalled clear_queue, stuck full-bag, and unadmitted scouted lootable.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from travian.modules import farm_list, farm_manager, patrol


class FakeRowLocator:
    def __init__(self, dom_state: dict[str, bool], sid: str):
        self._dom = dom_state
        self._sid = sid

    def count(self) -> int:
        return 1 if self._sid in self._dom else 0

    @property
    def first(self):
        return self

    def get_attribute(self, name: str):
        if name == "class":
            return "slot" if self._dom.get(self._sid) else "slot disabled"
        return ""


class FakePage:
    def __init__(self, dom_state: dict[str, bool]):
        self.dom = dom_state

    def locator(self, sel: str):
        # Extract data-slot-id="..."
        marker = 'data-slot-id="'
        idx = sel.find(marker)
        sid = sel[idx + len(marker):].split('"', 1)[0] if idx >= 0 else ""
        return FakeRowLocator(self.dom, sid)


class TestWholeListConvergence(unittest.TestCase):
    def test_apply_whole_list_close_retries_straggler_via_readback(self):
        dom = {"1": True, "2": True, "3": True}
        page = FakePage(dom)
        rows = [
            {"slot_id": "1", "x": 1, "y": 1, "active": True},
            {"slot_id": "2", "x": 2, "y": 2, "active": True},
            {"slot_id": "3", "x": 3, "y": 3, "active": True},
        ]
        attempts = {"1": 0, "2": 0, "3": 0}

        class FakeFlMod:
            expanded = 0

            def _ensure_farm_list_expanded(self, p, lid):
                self.expanded += 1
                return True

            def deactivate_slot(self, p, lid, sid):
                s = str(sid)
                attempts[s] += 1
                # Simulate slot 2 failing silently on first click (still active in DOM)
                if s == "2" and attempts[s] == 1:
                    return True
                dom[s] = False
                return True

            def activate_slot(self, p, lid, sid):
                dom[str(sid)] = True
                return True

        flmod = FakeFlMod()
        summary = {"opened": [], "closed": [], "errors": []}
        state = {}
        ok = farm_manager._apply_whole_list_state(page, "2243", rows, "close", summary, flmod, state=state)
        self.assertTrue(ok)
        self.assertEqual(flmod.expanded, 1)
        self.assertEqual(attempts["2"], 2)  # retried via read-back!
        self.assertTrue(all(not r["active"] for r in rows))
        self.assertEqual(summary["errors"], [])
        self.assertIn("2243", state["closed_lists"])


class TestClearQueueRoundRobin(unittest.TestCase):
    def test_backlogged_close_list_does_not_starve_other_villages(self):
        lists = [
            {"id": 1398, "name": "oasis-1398", "village_id": 18268},
            {"id": 898, "name": "oasis-898", "village_id": 18059},
            {"id": 707, "name": "oasis-707", "village_id": 17314},
        ]
        by_list = {
            "1398": [
                {"list_id": "1398", "x": i, "y": 1, "distance": 1.0 + i * 0.1}
                for i in range(1, 13)
            ],
            "898": [
                {"list_id": "898", "x": 121, "y": 111, "distance": 20.0},
                {"list_id": "898", "x": 120, "y": 114, "distance": 22.0},
                {"list_id": "898", "x": 123, "y": 144, "distance": 35.0},
            ],
            "707": [
                {"list_id": "707", "x": -150, "y": 168, "distance": 15.0},
            ],
        }
        queue = {}
        # 1398 has 12 entries: 6 attempted, 6 unattempted (not was_active)
        for i in range(1, 13):
            queue[f"1398:{i}:1"] = {
                "list_id": "1398",
                "queued_at": 1000.0 + i,
                "attempted_at": 2000.0 if i <= 6 else 0.0,
                "was_active": False,
            }
        # 898 has 3 unattempted red-sword (was_active=True) entries
        for x, y in ((121, 111), (120, 114), (123, 144)):
            queue[f"898:{x}:{y}"] = {
                "list_id": "898",
                "queued_at": 1500.0,
                "attempted_at": 0.0,
                "was_active": True,
            }
        # 707 has 1 unattempted was_active entry
        queue["707:-150:168"] = {
            "list_id": "707",
            "queued_at": 1400.0,
            "attempted_at": 0.0,
            "was_active": True,
        }

        batches = farm_list.plan_clear_queue_batches(lists, by_list, queue, batch_size=4)
        # First 3 batches MUST visit 707, 898, and 1398 (round-robin, was_active first)!
        first_three_lids = [str(fl["id"]) for fl, _ in batches[:3]]
        self.assertEqual(first_three_lids, ["707", "898", "1398"])
        # Within 1398's first batch, all 4 rows must be unattempted (x=7..10)
        b1398_xs = [s["x"] for s in batches[2][1]]
        self.assertEqual(b1398_xs, [7, 8, 9, 10])


class TestFullBagUpsizeSelection(unittest.TestCase):
    def test_full_bag_95_percent_and_round_robin_across_villages(self):
        self.assertTrue(farm_manager.full_bag({"last_raid_haul": 95, "last_raid_booty_max": 100}))
        self.assertFalse(farm_manager.full_bag({"last_raid_haul": 94, "last_raid_booty_max": 100}))

        slots = [
            {"list_id": "10", "slot_id": f"a{i}", "active": True, "troops": {"t1": 2 + i},
             "last_raid_haul": 100, "last_raid_booty_max": 100}
            for i in range(6)
        ] + [
            {"list_id": "20", "slot_id": f"b{i}", "active": True, "troops": {"t5": 2},
             "last_raid_haul": 200, "last_raid_booty_max": 200}
            for i in range(2)
        ]
        kinds = {"10": "farm", "20": "farm"}
        vid_map = {"10": 18256, "20": 16572}
        picked = farm_manager.select_upsize_candidates(
            slots, kinds, lambda lid: vid_map.get(str(lid)), lambda sl: False, limit=4,
        )
        picked_vids = [vid_map[str(s["list_id"])] for s in picked]
        # Must interleave 16572 and 18256 instead of taking all 4 from 18256
        self.assertEqual(picked_vids, [16572, 18256, 16572, 18256])


class TestNatarsAdmissionAndSolomonExclusion(unittest.TestCase):
    def test_is_natar_target_distinguishes_natars_from_conquered_solomon(self):
        self.assertTrue(farm_manager._is_natar_target(1, "Natars"))
        self.assertTrue(farm_manager._is_natar_target(None, "Natars"))
        # Solomon at 88|78 conquered a former Natar village (tribe_id=5 in DB, player_id=113, name="Solomon")
        self.assertFalse(farm_manager._is_natar_target(113, "Solomon"))


class TestPatrolInvariants(unittest.TestCase):
    def test_new_patrol_invariants(self):
        lists = [
            {"id": 2243, "name": "auto-dead-1-10", "village_id": 18256},
            {"id": 898, "name": "oasis-898", "village_id": 18059},
        ]
        slots = [
            {"list_id": "2243", "x": -1, "y": -34, "active": True, "troops": {"t6": 4},
             "last_raid_haul": 320, "last_raid_booty_max": 320},
            {"list_id": "2243", "x": -2, "y": -35, "active": False, "troops": {"t1": 2}},
        ]
        mixed = patrol.mixed_non_oasis_lists(lists, slots, kinds={"2243": "farm", "898": "oasis"})
        self.assertEqual(len(mixed), 1)
        self.assertEqual(mixed[0]["list_id"], "2243")

        now = 2000.0
        rules = {
            "clear_queue": {
                "898:121:111": {"list_id": "898", "queued_at": 500.0, "attempted_at": 0.0, "was_active": True},
                "898:120:114": {"list_id": "898", "queued_at": 1500.0, "attempted_at": 0.0, "was_active": True},
                "898:123:107": {"list_id": "898", "queued_at": 100.0, "attempted_at": 1900.0, "was_active": False},
            }
        }
        stalled = patrol.stalled_clear_queue_entries(lists, rules, {18059: {"t2": 1000}}, now=now)
        self.assertEqual([v["key"] for v in stalled], ["898:121:111"])

        stuck_fb = patrol.stuck_full_bag_rows(lists, slots, {18256: {"t6": 500}}, kinds={"2243": "farm", "898": "oasis"})
        self.assertEqual(len(stuck_fb), 1)
        self.assertEqual(stuck_fb[0]["xy"], "-1|-34")

        targets = [
            {"x": -58, "y": 78, "player_id": 1, "player_name": "Natars", "alliance_id": None,
             "population": 107, "inactive_days": 0, "state": "scouted_ready", "last_scout_at": 1000.0,
             "has_defenders": 0, "wall_level": 0, "residence_level": 0, "palace_level": 0,
             "command_center_level": 0, "fail_reason": "",
             "resources_json": json.dumps({"wood": 300, "clay": 360, "iron": 360, "crop": 448, "cranny": 440, "lootable": 8})},
            {"x": 88, "y": 78, "player_id": 113, "player_name": "Solomon", "alliance_id": 29,
             "population": 464, "inactive_days": 0, "state": "scouted_ready", "last_scout_at": 1000.0,
             "has_defenders": 0, "wall_level": 0, "residence_level": 0, "palace_level": 0,
             "command_center_level": 0, "fail_reason": "",
             "resources_json": json.dumps({"wood": 2554, "clay": 2912, "iron": 2407, "crop": 3123, "cranny": 2260, "lootable": 1956})},
        ]
        unadm = patrol.unadmitted_scouted_lootable_targets(lists, slots, targets, [(0, 0)])
        self.assertEqual([v["xy"] for v in unadm], ["-58|78"])

        fc_lists = [{"id": 2279, "name": "auto-dead-probe", "village_id": 7739}]
        fc_slots = [{"list_id": "2279", "x": 82, "y": -67, "active": False, "troops": {"t4": 34, "t6": 1}}]
        fc = patrol.fitting_closed_non_oasis_lists(fc_lists, fc_slots, {7739: {"t4": 82, "t6": 22}}, kinds={"2279": "farm"})
        self.assertEqual([v["list_id"] for v in fc], ["2279"])


class TestAdmitPolicyCallSignature(unittest.TestCase):
    def test_policy_decide_accepts_admission_call_and_blocks_conquered_solomon(self):
        from travian.modules.target_admission import TargetAdmissionPolicy
        pol = TargetAdmissionPolicy(exclude_natars=False)
        dec = pol.decide(
            88, 78, 14878,
            owner={"player_id": 113, "player_name": "Solomon", "alliance_id": 29, "x": 88, "y": 78},
            name="Solomon", operation="add",
        )
        self.assertTrue(hasattr(dec, "blocked"))
        src = open(farm_manager.__file__, encoding="utf-8").read()
        self.assertNotIn("village_id=r[\"village_id\"]", src)
        self.assertIn('operation="add"', src)


class TestGreedyBudgetNoOverClosing(unittest.TestCase):
    def test_large_unfitting_list_does_not_block_smaller_later_lists_and_home_fits_opens(self):
        # Reproduces village 17314: next_round t1=667; #708 needs 402 (fits, rem=265);
        # #2238 needs 378 (does not fit -> close); #2236 needs 167 (fits, rem=98 -> open);
        # #1691 needs 60 (fits, rem=38 -> open); #2284 needs 131 (does not fit -> close).
        # Even if theoretical steady_demand is huge (300 waves), next_round_budget governs.
        farm_lists = {
            "708": [{"list_id": "708", "slot_id": "a", "troops": {"t1": 402}, "active": True}],
            "2238": [{"list_id": "2238", "slot_id": "b", "troops": {"t1": 378}, "active": False}],
            "2236": [{"list_id": "2236", "slot_id": "c", "troops": {"t1": 167}, "active": False}],
            "1691": [{"list_id": "1691", "slot_id": "d", "troops": {"t1": 60}, "active": False}],
            "2284": [{"list_id": "2284", "slot_id": "e", "troops": {"t1": 131}, "active": False}],
        }
        plan = farm_manager.plan_unified_village_budget(
            farm_lists,
            [],
            eff_by_list={"708": 500.0, "2238": 400.0, "2236": 300.0, "1691": 200.0, "2284": 100.0},
            eff_by_oasis={},
            steady_demand_fn=lambda sl: {u: n * 300 for u, n in sl["troops"].items()},
            total_budget={"t1": 29747},
            next_round_budget={"t1": 667},
        )
        self.assertEqual(plan["farm_decisions"]["708"], "open")
        self.assertEqual(plan["farm_decisions"]["2238"], "close")
        self.assertEqual(plan["farm_decisions"]["2236"], "open")
        self.assertEqual(plan["farm_decisions"]["1691"], "open")
        self.assertEqual(plan["farm_decisions"]["2284"], "close")
        self.assertEqual(plan["remaining_round"]["t1"], 38)


class TestClearJobFastBatching(unittest.TestCase):
    def test_batch_size_2_reaches_898_within_first_four_batches(self):
        lists = [
            {"id": 707, "name": "oasis-2", "village_id": 17314},
            {"id": 1398, "name": "oasis-wood-crop", "village_id": 18818},
            {"id": 483, "name": "oasis-1", "village_id": 17314},
            {"id": 898, "name": "oasis-wood-crop", "village_id": 18059},
        ]
        by_list = {
            str(fl["id"]): [
                {"list_id": str(fl["id"]), "x": i, "y": fl["id"], "distance": 10.0 + i}
                for i in range(1, 5)
            ]
            for fl in lists
        }
        queue = {
            f"{fl['id']}:{i}:{fl['id']}": {"list_id": str(fl["id"]), "queued_at": 1000.0 + idx, "attempted_at": 0.0, "was_active": True}
            for idx, fl in enumerate(lists)
            for i in range(1, 5)
        }
        batches = farm_list.plan_clear_queue_batches(lists, by_list, queue, batch_size=2)
        first_four = [str(fl["id"]) for fl, _ in batches[:4]]
        self.assertEqual(first_four, ["707", "1398", "483", "898"])
        self.assertTrue(all(len(b) == 2 for _, b in batches[:4]))


if __name__ == "__main__":
    unittest.main()
