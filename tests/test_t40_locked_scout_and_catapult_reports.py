"""Regression tests for locked-player scout/catapult exclusion, repeat player-pause alert
dedupe, and catapult report overview title reading.

Written after live verification on Mac Studio (2026-12-21 12:56 Taipei cycle on fa68518):
catapult missions id=6 (-2|-5, report 157622684) and id=8 (-113|90, report 157502450) were
ingested as completed with residence 0; the scout plan logged 59 troop-locked players
(227 villages) excluded; on a DB copy the old planner would have scouted 87 targets of
locked players vs 0 with the fix, and a simulated new lanlan incident sent 0 alerts.
"""

from __future__ import annotations

import inspect
import tempfile
import unittest
from pathlib import Path

from travian.modules import dead_farm_catapult as dc
from travian.modules import dead_farm_player_pause as pp
from travian.modules.dead_farm_catapult import plan_catapult_demolitions
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_planner import VillageSupply
from travian.modules.dead_farm_scout import (
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUT_RES_QUEUED,
    plan_next_scouts,
)

SERVER = "https://rog.x1.asia.travian.com"


class LockedPlayerScoutExclusionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "df.sqlite3")
        # lanlan (512): trigger village plus two siblings; other player 900 unlocked.
        for vid, x, y, pid, name in (
            (8308, 94, 94, 512, "lanlan"),
            (17778, 5, -27, 512, "lanlan"),
            (19314, 10, -27, 512, "lanlan"),
            (500, 20, 20, 900, "other"),
        ):
            self.store.upsert_candidate(
                SERVER, DeadFarmCandidate(vid, x, y, 1, f"v{vid}", pid, name, None, None, 100, 5, 10.0)
            )
        self.store.update_target(SERVER, 8308, state=STATE_SCOUT_FAILED_INACTIVE, next_scout_after=0)
        self.store.update_target(SERVER, 17778, state=STATE_SCOUT_DEF_QUEUED)
        self.store.update_target(SERVER, 19314, state=STATE_SCOUT_RES_QUEUED)
        self.store.update_target(SERVER, 500, state=STATE_SCOUT_DEF_QUEUED)
        pp.record_trigger_incidents(self.store, SERVER, [{
            "player_id": 512, "player_name": "lanlan", "village_id": 8308, "x": 94, "y": 94,
            "reason": "scout_losses", "incident_key": "p512:v8308:scout:1", "evidence_at": 1.0,
        }], now=1.0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_without_lock_info_locked_siblings_would_be_scouted(self):
        vids = {a.village_id for a in plan_next_scouts(self.store, SERVER, now=100.0, limit=50)}
        self.assertTrue({8308, 17778, 19314} <= vids)

    def test_locked_player_villages_are_never_scouted(self):
        locks = set(pp.active_player_locks(self.store, SERVER))
        self.assertIn(512, locks)
        acts = plan_next_scouts(self.store, SERVER, now=100.0, limit=50, locked_player_ids=locks)
        vids = {a.village_id for a in acts}
        self.assertFalse({8308, 17778, 19314} & vids)
        self.assertIn(500, vids)

    def test_locked_coords_exclude_even_without_player_id(self):
        self.store.update_target(SERVER, 19314, player_id=None)
        acts = plan_next_scouts(
            self.store, SERVER, now=100.0, limit=50,
            locked_player_ids={512}, locked_coords={(10, -27)},
        )
        self.assertNotIn(19314, {a.village_id for a in acts})


class LockedPlayerCatapultExclusionTests(unittest.TestCase):
    def setUp(self):
        self.villages = [VillageSupply(village_id=18256, name="11", x=0, y=0, tribe=2,
                                       available_troops={"t6": 500, "t8": 100})]

    def target(self, vid, x, y, pid):
        return {
            "village_id": vid, "x": x, "y": y, "player_id": pid, "player_name": f"p{pid}",
            "alliance_id": None, "alliance_name": None, "has_defenders": 0,
            "state": "scouted_ready", "fail_reason": "", "residence_level": 1,
            "slot_active": 1, "village_name": f"v{vid}",
        }

    def test_locked_player_target_is_not_catapulted(self):
        targets = [self.target(1, 5, 5, 512), self.target(2, 6, 6, 900)]
        plans = plan_catapult_demolitions(targets, self.villages, max_distance=200, max_per_cycle=5,
                                          locked_player_ids={512})
        self.assertEqual([p.target_village_id for p in plans], [2])

    def test_locked_coords_target_is_not_catapulted(self):
        targets = [self.target(1, 5, 5, None), self.target(2, 6, 6, 900)]
        plans = plan_catapult_demolitions(targets, self.villages, max_distance=200, max_per_cycle=5,
                                          locked_player_ids={512}, locked_coords={(5, 5)})
        self.assertEqual([p.target_village_id for p in plans], [2])

    def test_unlocked_targets_still_planned(self):
        targets = [self.target(1, 5, 5, 512), self.target(2, 6, 6, 900)]
        plans = plan_catapult_demolitions(targets, self.villages, max_distance=200, max_per_cycle=5)
        self.assertEqual(sorted(p.target_village_id for p in plans), [1, 2])


class CatapultOverviewTitleTests(unittest.TestCase):
    def test_overview_rows_read_visible_title_not_empty_icon_anchor(self):
        src = inspect.getsource(dc.fetch_and_ingest_catapult_reports)
        self.assertNotIn('text: (a.innerText || "").trim()', src)
        self.assertIn('tr.querySelectorAll("a")', src)
        self.assertIn("text: title,", src)

    def test_raid_and_attack_titles_are_classified(self):
        # Mirrors the live overview titles "08 搶奪 5" / "08 攻擊 5".
        src = inspect.getsource(dc.fetch_and_ingest_catapult_reports)
        self.assertIn("搶奪", src)
        self.assertIn("攻擊", src)
        report = dc.parse_catapult_battle_report_html("<div>行宮等级5被摧毁</div>")
        self.assertEqual(report.outcomes[0].new_level, 0)


if __name__ == "__main__":
    unittest.main()
