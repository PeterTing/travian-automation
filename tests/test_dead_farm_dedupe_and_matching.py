"""Tests for global cross-village/cross-list deduplication and prefix village matching."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.automations.dead_farm import collect_farm_list_dedupe_state, run_dead_farm_cycle
from travian.modules.dead_farm_map import DeadFarmStore, MapVillage
from travian.modules.dead_farm_planner import (
    VillageSupply,
    plan_per_village_dead_farms,
    resolve_raid_village_pairs,
    village_matches_selector,
)
from travian.modules.dead_farm_scout import (
    STATE_CANDIDATE,
    STATE_SCOUTED_READY,
    plan_next_scouts,
)
from travian.modules.dead_farm_sync import build_tiered_sync_plan

SERVER = "https://rog.x1.asia.travian.com"


class TestVillagePrefixMatching(unittest.TestCase):
    def _real_villages(self) -> list[VillageSupply]:
        return [
            VillageSupply(village_id=18268, name="02", x=10, y=10, tribe=3, available_troops={"t4": 300}),
            VillageSupply(village_id=18059, name="07-1C", x=12, y=10, tribe=3, available_troops={"t4": 300}),
            VillageSupply(village_id=17314, name="08", x=14, y=10, tribe=7, available_troops={"t4": 300}),
            VillageSupply(village_id=18818, name="09-3C", x=16, y=10, tribe=7, available_troops={"t5": 300}),
            VillageSupply(village_id=16572, name="10-Roman-3C", x=18, y=10, tribe=1, available_troops={"t5": 300}),
            VillageSupply(village_id=18256, name="11-Teuton-2C", x=20, y=10, tribe=2, available_troops={"t1": 300}),
            VillageSupply(village_id=19599, name="12-S-2C", x=22, y=10, tribe=1, available_troops={"t4": 150}),
            VillageSupply(village_id=16570, name="01", x=0, y=0, tribe=6, available_troops={}),
            VillageSupply(village_id=99010, name="010-extra", x=1, y=1, tribe=6, available_troops={}),
        ]

    def test_real_village_names_pair_with_scout_12(self):
        villages = self._real_villages()
        pairs = resolve_raid_village_pairs(
            villages,
            raid_villages="02:12,07:12,08:12,09:12,10:12,11:12",
            scout_villages="12",
        )
        self.assertEqual(
            [(r.village_id, s.village_id if s else None) for r, s in pairs],
            [
                (18268, 19599),
                (18059, 19599),
                (17314, 19599),
                (18818, 19599),
                (16572, 19599),
                (18256, 19599),
            ],
        )

    def test_prefix_matching_respects_alphanumeric_boundary(self):
        villages = self._real_villages()
        v_010 = next(v for v in villages if v.village_id == 99010)
        v_10 = next(v for v in villages if v.village_id == 16572)
        v_07 = next(v for v in villages if v.village_id == 18059)

        self.assertFalse(village_matches_selector(v_010, ["01"]))
        self.assertFalse(village_matches_selector(v_10, ["1"]))
        self.assertTrue(village_matches_selector(v_10, ["10"]))
        self.assertTrue(village_matches_selector(v_07, ["07"]))
        self.assertTrue(village_matches_selector(v_07, ["07-1C"]))
        self.assertTrue(village_matches_selector(v_07, ["18059"]))


class TestGlobalCrossListDeduplication(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db = DeadFarmStore(Path(self.tmpdir.name) / "dead.sqlite3")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _seed_3_days(self, villages: list[MapVillage]):
        for d in ("2026-12-17", "2026-12-18", "2026-12-19"):
            self.db.ingest_villages(SERVER, d, villages, sha256=f"sha-{d}")

    def test_collect_dedupe_includes_active_and_inactive_across_all_villages(self):
        farm_lists = [
            {"id": 1, "name": "oasis-1", "village_id": 17314},
            {"id": 2, "name": "dead-h", "village_id": 16570},  # village 01 (not even a raider)
            {"id": 3, "name": "fat", "village_id": 18818},
            {"id": 4, "name": "auto-dead-probe", "village_id": 18268},
        ]
        slots = [
            {"list_id": 1, "village_id": 17314, "x": 10, "y": 20, "active": True},
            {"list_id": 2, "village_id": 16570, "x": 11, "y": 21, "active": False},  # inactive on village 01!
            {"list_id": 3, "village_id": 18818, "x": 12, "y": 22, "active": False},  # inactive fat
            {"list_id": 4, "village_id": 18268, "x": 13, "y": 23, "active": True},   # managed
        ]
        res = collect_farm_list_dedupe_state(
            farm_lists,
            slots,
            managed_list_names={"auto-dead-probe", "auto-dead-pending", "auto-dead-failed"},
        )
        self.assertEqual(res["all_existing_coords"], {(10, 20), (11, 21), (12, 22), (13, 23)})
        self.assertEqual(res["external_existing_coords"], {(10, 20), (11, 21), (12, 22)})
        self.assertEqual(res["managed_coords_by_village"], {18268: {(13, 23)}})

    def test_global_dedupe_blocks_discovery_scouting_planning_and_sync(self):
        self._seed_3_days([
            MapVillage(field_id=1, x=11, y=10, tribe_id=1, village_id=5001, village_name="already-in-other-village-inactive", player_id=801, player_name="p1", alliance_id=0, alliance_name="", population=50, is_capital=False),
            MapVillage(field_id=2, x=12, y=10, tribe_id=1, village_id=5002, village_name="brand-new-dead-farm", player_id=802, player_name="p2", alliance_id=0, alliance_name="", population=50, is_capital=False),
        ])
        cfg = {
            "params": {
                "dead_farm": {
                    "enabled": True,
                    "dry_run": True,
                    "raid_villages": "02:12",
                    "scout_villages": "12",
                }
            }
        }

        villages = [
            VillageSupply(village_id=18268, name="02", x=10, y=10, tribe=3, available_troops={"t4": 300}),
            VillageSupply(village_id=19599, name="12-S-2C", x=15, y=10, tribe=1, available_troops={"t4": 100}),
        ]

        res = run_dead_farm_cycle(
            page=None,
            config=cfg,
            villages=villages,
            store=self.db,
            server=SERVER,
            sync_map_sql=False,
            global_existing_coords={(11, 10)},  # exists in another village's inactive farm list!
        )
        self.assertEqual(res["discovered_candidates"], 1)
        self.assertEqual(res["excluded_by_dedupe"], 1)
        # Only (12, 10) should be scouted, never (11, 10)
        self.assertEqual([(s["target_x"], s["target_y"]) for s in res["scout_dispatches"]], [(12, 10)])

        # Even if (11, 10) was already in DB from before, plan_next_scouts, planner, and sync MUST skip it
        self.db.upsert_candidate(
            SERVER,
            self.db.detect_dead_farms(SERVER, origin=(10, 10), inactive_days=3, max_distance=50)[0],
            pending_list_name="auto-dead-pending",
        )
        self.db.update_target(SERVER, 5001, state=STATE_CANDIDATE)
        scouts = plan_next_scouts(self.db, SERVER, excluded_coords={(11, 10)})
        self.assertNotIn((11, 10), {(a.x, a.y) for a in scouts})

        self.db.update_target(SERVER, 5001, state=STATE_SCOUTED_READY, last_scout_wood=500, last_scout_clay=500, last_scout_iron=500, last_scout_crop=500)
        plans = plan_per_village_dead_farms(
            self.db.list_targets(SERVER),
            villages,
            raid_villages="02:12",
            scout_villages="12",
            excluded_coords={(11, 10)},
        )
        self.assertEqual(plans[18268].probe_allocations, [])
        self.assertEqual(plans[18268].tiered_allocations, [])

        sync = build_tiered_sync_plan(self.db, SERVER, excluded_coords={(11, 10)})
        self.assertNotIn((11, 10), {(a.x, a.y) for a in sync.actions})


if __name__ == "__main__":
    unittest.main()
