"""Regression tests for T-69:
1. Dedicated 「山洞大於倉庫」 list routing & non-raid / non-optimize invariants.
2. Unavailable zero-carry scout units (e.g. Teuton t4=1 with t6=1) stripped on surplus_reopen.
3. Manual raid ingestion deduplicates exact (raided_at, haul, sword) rows & streak counting dedupes historical dupes.
4. Defense scout with an already-fresh resource scout advances to scouted_ready (no redundant res scout).
"""
from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_player_pause import _NON_RAID_NAME_TOKENS
from travian.modules.dead_farm_scout import (
    ParsedScoutReport,
    STATE_SCOUTED_READY,
    apply_scout_report,
)
from travian.modules.farm_disposition import (
    CRANNY_LIST_NAME,
    OBSERVATION_LIST_NAME,
    classify_rows,
    is_cranny_list,
    is_holding_list,
    load_context,
)
from travian.modules.farm_send import is_standby_farm_list
from travian.modules.manual_farm_optimizer import (
    _consecutive_zero_raids,
    build_manual_optimization_plan,
    ingest_manual_slot_raids,
    is_optimizable_manual_list,
)

SERVER = "https://rog.x1.asia.travian.com"


class TestT69CrannyListAndReopen(unittest.TestCase):
    def test_holding_list_guards(self):
        self.assertTrue(is_cranny_list(CRANNY_LIST_NAME))
        self.assertTrue(is_holding_list(CRANNY_LIST_NAME))
        self.assertTrue(is_holding_list(OBSERVATION_LIST_NAME))
        self.assertFalse(is_cranny_list(OBSERVATION_LIST_NAME))
        self.assertTrue(is_standby_farm_list(CRANNY_LIST_NAME))
        self.assertFalse(is_optimizable_manual_list({"id": 999, "name": CRANNY_LIST_NAME}, []))
        self.assertIn(CRANNY_LIST_NAME, _NON_RAID_NAME_TOKENS)

    @with_natars_allowed
    def test_classify_routes_cranny_blocked_to_dedicated_list(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            now = time.time()
            # Cranny-blocked target in 觀察
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=1001, x=10, y=20, tribe_id=5, village_name="Natars 10|20",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=100, inactive_days=10, distance=10.0,
                ),
                now=now,
            )
            store.update_target(
                SERVER, 1001, state="scout_failed_inactive",
                fail_reason=f"observation_cranny_gt_warehouse:{int(now)}", updated_at=now,
            )
            # Normal target in 觀察 (still has a chance to be raided)
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=1002, x=11, y=21, tribe_id=5, village_name="Natars 11|21",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=100, inactive_days=10, distance=10.0,
                ),
                now=now,
            )
            store.update_target(SERVER, 1002, state="scout_res_queued", fail_reason="", updated_at=now)
            # Already parked in 山洞大於倉庫
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=1003, x=12, y=22, tribe_id=5, village_name="Natars 12|22",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=100, inactive_days=10, distance=10.0,
                ),
                now=now,
            )
            store.update_target(
                SERVER, 1003, state="scout_failed_inactive",
                fail_reason=f"observation_cranny_gt_warehouse:{int(now)}", updated_at=now,
            )

            lists = [
                {"id": 2260, "name": OBSERVATION_LIST_NAME, "village_id": 18268, "village": "02"},
                {"id": 3000, "name": CRANNY_LIST_NAME, "village_id": 18268, "village": "02"},
                {"id": 1181, "name": "dead", "village_id": 18268, "village": "02"},
            ]
            slots = [
                {"list_id": 2260, "slot_id": 1, "target_id": 1001, "x": 10, "y": 20, "target_type": "village", "active": False, "running": 0, "troops": {"t4": 2}},
                {"list_id": 2260, "slot_id": 2, "target_id": 1002, "x": 11, "y": 21, "target_type": "village", "active": False, "running": 0, "troops": {"t4": 2}},
                {"list_id": 3000, "slot_id": 3, "target_id": 1003, "x": 12, "y": 22, "target_type": "village", "active": False, "running": 0, "troops": {"t1": 1}},
            ]
            ctx = load_context(db_path, SERVER, {18268})
            assert ctx["targets"].get(1001), f"missing target 1001: {ctx['targets']}"
            decs = {(d["list_id"], d["slot_id"]): d for d in classify_rows(lists, slots, {}, {}, ctx, db_path, SERVER)}
            self.assertEqual(decs[(2260, 1)]["disposition"], "move_cranny", decs[(2260, 1)])
            self.assertEqual(decs[(2260, 1)]["reason"], "cranny_gt_warehouse_hold")
            self.assertEqual(decs[(2260, 2)]["disposition"], "observation")
            self.assertEqual(decs[(3000, 3)]["disposition"], "cranny_hold")
            self.assertEqual(decs[(3000, 3)]["reason"], "cranny_gt_warehouse_hold")

    def test_surplus_reopen_drops_unavailable_zero_carry_scout(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            now = time.time()
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=2001, x=22, y=42, tribe_id=5, village_name="Natars 22|42",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=200, inactive_days=10, distance=10.0,
                ),
                now=now,
            )
            store.update_target(
                SERVER, 2001, state="scouted_ready", residence_level=0, wall_level=0,
                fail_reason=f"observation_restarted:{int(now - 3600)}", updated_at=now,
            )
            tgts = {(22, 42): store.get_target(SERVER, 2001)}
            fls = [{"id": 2080, "name": "dead-tk", "village_id": 18256, "only_losses": True}]
            sls = [{
                "list_id": 2080, "list_name": "dead-tk", "village_id": 18256, "slot_id": 50,
                "target_id": 2001, "x": 22, "y": 42, "target_type": "village", "target_name": "Natars 22|42",
                "active": False, "running": 0, "distance": 5.0,
                "troops": {"t4": 1, "t6": 1}, "last_raid_haul": 0, "icon": "1",
                "raid_fields": {"icon": "1", "raidedResources": {"lumber": 0, "clay": 0, "iron": 0, "crop": 0}},
            }]
            plan = build_manual_optimization_plan(
                server=SERVER, farm_lists=fls, slots=sls, store=store,
                village_surplus_budgets={18256: {"t1": 1000, "t4": 0, "t6": 50}},
                village_tribes={18256: 2}, village_pops={18256: 1000},
                target_by_coord=tgts,
            )
            acts = [(a.action, a.reason, a.unit, a.to_troops, a.to_troops_map) for a in plan.actions]
            self.assertEqual(
                acts,
                [
                    ("update_troops", "surplus_reopen_drop_scout", "t6", 1, {"t6": 1}),
                    ("activate", "surplus_reopen", "t6", 1, None),
                ],
            )

    def test_manual_raid_ingest_and_streak_dedupe_duplicates(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            now = float(int(time.time()))
            # Existing raid recorded by dead_farm
            store.record_raid(
                SERVER, 3001, haul_total=0, carry_capacity=100, sword_color="green",
                farm_list_name="dead", source_village_id=18268, sent_troops={"t4": 2}, raided_at=now - 1800,
            )
            # Simulate manual ingest seeing the exact same game raid timestamp
            fls = [{"id": 1181, "name": "dead", "village_id": 18268}]
            sls = [{
                "list_id": 1181, "list_name": "dead", "village_id": 18268, "slot_id": 99,
                "target_id": 3001, "x": 114, "y": 85, "target_type": "village", "target_name": "Natars 114|85",
                "active": True, "last_raid_haul": 0, "raid_at": str(int(now - 1800)), "icon": "1",
                "raid_fields": {"icon": "1", "bootyMax": 100, "raidedResources": {"lumber": 0, "clay": 0, "iron": 0, "crop": 0}},
            }]
            added = ingest_manual_slot_raids(
                None, store, SERVER, fls, sls, fetch_zero_haul_overviews=False, now=now,
            )
            self.assertEqual(added, 0)
            with sqlite3.connect(db_path) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM raid_history").fetchone()[0], 1)

            # Historical duplicates (2 real zero-haul raids written twice each) must count as 2, not 4
            store.record_raid(
                SERVER, 3001, haul_total=0, carry_capacity=100, sword_color="green",
                farm_list_name="dead", source_village_id=18268, raided_at=now - 1800,
            )
            store.record_raid(
                SERVER, 3001, haul_total=0, carry_capacity=100, sword_color="green",
                farm_list_name="dead", source_village_id=18268, sent_troops={"t4": 2}, raided_at=now - 3600,
            )
            store.record_raid(
                SERVER, 3001, haul_total=0, carry_capacity=100, sword_color="green",
                farm_list_name="dead", source_village_id=18268, raided_at=now - 3600,
            )
            store.record_raid(
                SERVER, 3001, haul_total=160, carry_capacity=400, sword_color="green",
                farm_list_name="dead", source_village_id=18268, sent_troops={"t4": 2}, raided_at=now - 5400,
            )
            self.assertEqual(_consecutive_zero_raids(store, SERVER, 3001, limit=5), 2)

    def test_defense_scout_with_fresh_resource_report_skips_res_queue(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            now = time.time()
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=4001, x=65, y=122, tribe_id=5, village_name="Natars 65|122",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=200, inactive_days=10, distance=10.0,
                ),
                now=now,
            )
            store.record_scout_report(
                SERVER, 4001, scout_type="resources", scout_sent=1, scout_lost=0,
                has_defenders=False, wood=933, clay=933, iron=934, crop=970,
                total_resources=3770, report_id="res1", created_at=now - 7200,
            )
            store.update_target(
                SERVER, 4001, state="scout_def_queued",
                resources_json=json.dumps({"wood": 933, "clay": 933, "iron": 934, "crop": 970, "total": 3770, "cranny": 920, "lootable": 90}),
                updated_at=now - 7200,
            )
            tr = apply_scout_report(
                store, SERVER, 4001,
                ParsedScoutReport(
                    report_id="def1", scout_type="defense", scout_sent=1, scout_lost=0,
                    has_defenders=False, defender_unknown=False,
                    wall_level=1, residence_level=0, palace_level=0,
                ),
                now=now, rescout_cooldown_hours=24.0,
            )
            self.assertEqual(tr.new_state, STATE_SCOUTED_READY)


if __name__ == "__main__":
    unittest.main()
