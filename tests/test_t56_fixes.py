"""Regression tests for T-56 fixes (2026-12-24):

1. Oasis yellow sword rows are closed/cleared like red (active red/yellow == 0).
2. Landed clearing waves are not reused when the oasis is still red/yellow or closed for sword.
3. Observation walls are demolished with rams (t7), skipping the catapult target dropdown
   (which omits walls in Travian T4.6), and Chinese wall outcome lines are parsed.
4. farm_disposition does not create a duplicate auto-dead-waiting row while the original
   still has running attacks.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from travian.modules import dead_farm_catapult as cata
from travian.modules import farm_disposition as fd
from travian.modules import farm_rules as rules
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_planner import VillageSupply

SERVER = "https://rog.x1.asia.travian.com"


class OasisYellowAndReuseTests(unittest.TestCase):
    def test_yellow_oasis_row_action_clears_and_closes_after_grace(self):
        now = 1_797_500_000.0
        yellow = {"list_id": 14, "x": -114, "y": 96, "active": True, "icon": "2", "raid_at": now - 600}
        self.assertEqual(rules.oasis_row_action(yellow, {"ownership": {}, "closed": {}, "grace": {}}, now), "clear")

        sent = now - 2000.0
        state = {"ownership": {}, "closed": {}, "grace": {"14:-114:96": {"sent_at": sent, "arrive": sent + 1800}}}
        landed_yellow = dict(yellow, raid_at=sent + 1860)
        self.assertEqual(rules.oasis_row_action(landed_yellow, state, sent + 1900), "close_red")

    def test_can_reuse_clearing_wave(self):
        now = 1_797_500_000.0
        outbound = {"sent_at": now - 600, "lands_at": now + 300, "return_at": now + 1200}
        landed = {"sent_at": now - 3600, "lands_at": now - 1800, "return_at": now + 1800}
        red_after = {"list_id": 14, "x": -113, "y": 99, "icon": "3", "raid_at": now - 600}
        yellow_after = {"list_id": 14, "x": -113, "y": 99, "icon": "2", "raid_at": now - 600}
        green = {"list_id": 14, "x": -113, "y": 99, "icon": "1", "raid_at": now - 600}
        closed_sword = {"reason": "sword", "at": now - 300}

        # Still outbound: never send a duplicate clearing wave.
        self.assertTrue(rules.can_reuse_clearing_wave(outbound, red_after, closed_sword, now))
        # Already landed + red/yellow or sword-closed after landing: must clear fresh.
        self.assertFalse(rules.can_reuse_clearing_wave(landed, red_after, {}, now))
        self.assertFalse(rules.can_reuse_clearing_wave(landed, yellow_after, {}, now))
        self.assertFalse(rules.can_reuse_clearing_wave(landed, green, closed_sword, now))
        # Already landed + green + no sword close after landing: safe to reuse.
        self.assertTrue(rules.can_reuse_clearing_wave(landed, green, {"reason": "plan", "at": now - 300}, now))


class WallRamDemolitionTests(unittest.TestCase):
    def test_plan_uses_rams_for_observation_wall_and_blocks_koala(self):
        villages = [
            VillageSupply(
                village_id=18256,
                name="11-Teuton-2C",
                x=73,
                y=61,
                tribe=2,
                available_troops={"t6": 500, "t7": 50, "t8": 0},
            )
        ]
        targets = [
            {
                "village_id": 17118, "x": 16, "y": 101, "tribe_id": 5,
                "village_name": "Natars 16|101", "player_name": "Natars",
                "state": "scouted_ready", "fail_reason": "observation_wall_target",
                "has_defenders": 0, "wall_level": 1, "residence_level": 0, "_allow_wall": True,
            },
            {
                "village_id": 99999, "x": 20, "y": 101, "tribe_id": 5,
                "village_name": "KOALA v", "alliance_id": 29, "alliance_name": "KOALA",
                "state": "scouted_ready", "fail_reason": "observation_wall_target",
                "has_defenders": 0, "wall_level": 1, "residence_level": 0, "_allow_wall": True,
            },
        ]
        plans = cata.plan_catapult_demolitions(targets, villages, max_distance=100.0, max_per_cycle=2)
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0].building_type, "wall")
        self.assertEqual(plans[0].catapults, cata.rams_needed_for_wall(1))
        self.assertGreaterEqual(plans[0].catapults, 10)
        self.assertEqual(plans[0].target_village_id, 17118)

    def test_parse_zh_tribal_wall_destroyed_and_clear_fail_reason(self):
        with tempfile.TemporaryDirectory() as td:
            store = DeadFarmStore(Path(td) / "df.sqlite3")
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=17118, x=16, y=101, tribe_id=5,
                    village_name="Natars 16|101", player_id=1, player_name="Natars",
                    alliance_id=None, alliance_name=None, population=100, inactive_days=0, distance=10.0,
                ),
            )
            store.update_target(SERVER, 17118, state="scouted_ready", wall_level=1, residence_level=0, fail_reason="observation_wall_target")
            for wall_name in ("土牆", "木柵", "石牆", "臨時木牆", "城牆"):
                html = f'<div class="info">{wall_name} 等級 1 被摧毀</div>'
                outcomes = cata.parse_catapult_report_html(html)
                self.assertEqual(len(outcomes), 1, wall_name)
                self.assertEqual(outcomes[0].building_type, "wall", wall_name)
                self.assertEqual(outcomes[0].new_level, 0, wall_name)
            updated = cata.apply_catapult_report(store, SERVER, 17118, outcomes, report_id="r1", now=time.time())
            self.assertEqual(updated, {"wall": 0})
            tgt = store.get_target(SERVER, 17118)
            self.assertEqual(tgt["wall_level"], 0)
            self.assertEqual(tgt["fail_reason"], "")


class DispositionStandbyDrainTests(unittest.TestCase):
    def test_standby_move_waits_for_running_attacks_before_adding_copy(self):
        lists = [
            {"id": 1181, "name": "dead", "village_id": 18268, "village": "02"},
            {"id": 2259, "name": "auto-dead-waiting", "village_id": 18268, "village": "02"},
        ]
        slots = [
            {
                "list_id": 1181, "slot_id": 100405, "x": 65, "y": 104, "active": False,
                "target_name": "New village", "target_type": "1", "troops": {"t4": 2},
                "last_raid_haul": 3, "icon": "1", "target_id": 18472,
                "running": 7, "distance": 10.0,
            }
        ]
        added = []
        with tempfile.TemporaryDirectory() as td,                 mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", Path(td) / "df.sqlite3"),                 mock.patch.object(fd, "_add_row", side_effect=lambda *a, **kw: added.append(a) or True),                 mock.patch.object(fd, "_delete", return_value=True),                 mock.patch.object(fd, "_read_lists", return_value=(lists, slots)),                 mock.patch.object(fd, "load_context", return_value={
                    "owners": {18472: {"player_id": 999, "player_name": "Mmm", "alliance_id": None}},
                    "locked": set(), "targets": {}, "targets_by_xy": {}, "koala_pids": set(),
                    "own_aids": {19}, "own_pids": set(), "cata_inflight": set(), "zero_streak": {},
                    "_owner_is_blocked": lambda *a, **kw: False,
                }):
            summary = fd.run_disposition(object(), slots, lists, {"1181": "farm", "2259": "farm"}, {})
        self.assertEqual(added, [])
        self.assertEqual(summary["errors"], [])


if __name__ == "__main__":
    unittest.main()
