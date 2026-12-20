"""Own alliance must never be raided, scouted, or kept active in auto-dead-* (自己盟不能搶)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.automations import dead_farm as dfa
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, MapVillage
from travian.modules.dead_farm_planner import VillageSupply, is_target_excluded
from travian.modules.dead_farm_scout import plan_next_scouts
from travian.modules.dead_farm_sync import build_tiered_sync_plan

SERVER = "https://rog.x1.asia.travian.com"


def mv(vid, x, y, pid, pname, aid, aname, pop=100):
    return MapVillage(
        field_id=vid, x=x, y=y, tribe_id=1, village_id=vid, village_name=f"v{vid}",
        player_id=pid, player_name=pname, alliance_id=aid, alliance_name=aname,
        population=pop, is_capital=False,
    )


def cand(vid, x, y, pid, pname, aid, aname):
    return DeadFarmCandidate(
        village_id=vid, x=x, y=y, tribe_id=1, village_name=f"v{vid}", player_id=pid,
        player_name=pname, alliance_id=aid, alliance_name=aname, population=100,
        inactive_days=3, distance=5.0,
    )


class OwnAllianceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "df.sqlite3")
        # day 1: target 30 belongs to alliance 5 (XX); day 2: its owner joined our alliance 19 ASI
        self.store.ingest_villages(SERVER, "2026-12-19", [
            mv(1, 0, 0, 1632, "Me", 19, "ASI"),
            mv(30, 5, 5, 900, "LaterAlly", 5, "XX"),
            mv(31, 6, 6, 901, "Enemy", 6, "^^"),
        ], sha256="d1")
        self.store.ingest_villages(SERVER, "2026-12-20", [
            mv(1, 0, 0, 1632, "Me", 19, "ASI"),
            mv(2, 1, 0, 1632, "Me", 19, "ASI"),
            mv(30, 5, 5, 900, "LaterAlly", 19, "ASI"),
            mv(31, 6, 6, 901, "Enemy", 6, "^^"),
            mv(32, 7, 7, 902, "Mate", 19, "ASI"),
        ], sha256="d2")

    def tearDown(self):
        self.tmp.cleanup()

    def test_own_alliance_detected_from_own_villages(self):
        info = self.store.own_alliance(SERVER, own_village_ids={1})
        self.assertEqual(info["alliance_ids"], {19})
        self.assertEqual(info["alliance_names"], {"ASI"})
        self.assertIn(1632, info["player_ids"])
        info2 = self.store.own_alliance(SERVER, own_player_ids={1632})
        self.assertEqual(info2["alliance_ids"], {19})

    def test_refresh_updates_owner_that_joined_our_alliance_later(self):
        self.store.upsert_candidate(SERVER, cand(30, 5, 5, 900, "LaterAlly", 5, "XX"))
        self.assertEqual(self.store.get_target(SERVER, 30)["alliance_id"], 5)
        self.store.refresh_target_owners_from_latest(SERVER)
        row = self.store.get_target(SERVER, 30)
        self.assertEqual(row["alliance_id"], 19)
        self.assertEqual(row["alliance_name"], "ASI")
        self.assertTrue(is_target_excluded(row, ["19", "ASI"], []))

    def _cycle(self, slots):
        cfg = {
            "params": {"dead_farm": {"enabled": True, "dry_run": True}},
            "automations": {"dead_farm": {"enabled": True}},
        }
        villages = [VillageSupply(village_id=1, name="08", x=0, y=0, tribe=1, available_troops={"t4": 500})]
        return dfa.run_dead_farm_cycle(
            None, cfg, villages=villages, store=self.store, server=SERVER,
            dry_run=True, sync_map_sql=False,
            existing_lists_by_village={1: {"auto-dead-probe"}},
            existing_slots_by_village={1: slots},
            global_existing_coords=set(),
            managed_coords_by_village={1: set()},
        )

    def test_cycle_excludes_scout_and_deactivates_existing_own_alliance_slot(self):
        # Stored with stale alliance XX, currently ASI; active in auto-dead-probe.
        self.store.upsert_candidate(SERVER, cand(30, 5, 5, 900, "LaterAlly", 5, "XX"))
        self.store.update_target(SERVER, 30, state="scouted_ready", farm_list_name="auto-dead-probe", slot_active=1)
        # Enemy candidate waiting for scouting stays scoutable; ASI mate candidate must not be scouted.
        self.store.upsert_candidate(SERVER, cand(31, 6, 6, 901, "Enemy", 6, "^^"))
        self.store.upsert_candidate(SERVER, cand(32, 7, 7, 902, "Mate", 19, "ASI"))
        slots = {
            30: {"list_name": "auto-dead-probe", "active": True, "unit": "t4", "troops": 50},
        }
        res = self._cycle(slots)
        self.assertFalse(res.get("skipped"))
        actions = [a for plan in res["sync_plans"].values() for a in plan.actions if a.village_id == 30]
        self.assertTrue(actions, "expected a sync action for own-alliance slot")
        self.assertEqual(actions[0].action, "deactivate")
        self.assertFalse(actions[0].active)
        self.assertEqual(actions[0].reason, "excluded_alliance_or_player")
        scouted = {s.get("target_village_id", s.get("village_id")) for s in res["scout_dispatches"]}
        self.assertNotIn(32, scouted)
        self.assertNotIn(30, scouted)
        for plan in res["per_village_plans"].values():
            ids = {o.target_village_id for o in list(plan.probe_allocations) + list(plan.tiered_allocations)}
            self.assertFalse(ids & {30, 32})

    def test_scout_planner_skips_own_alliance(self):
        self.store.upsert_candidate(SERVER, cand(32, 7, 7, 902, "Mate", 19, "ASI"))
        self.store.upsert_candidate(SERVER, cand(31, 6, 6, 901, "Enemy", 6, "^^"))
        acts = plan_next_scouts(self.store, SERVER, excluded_alliances=["19", "ASI"])
        self.assertEqual({a.village_id for a in acts}, {31})

    def test_sync_plan_deactivates_active_own_alliance_probe_slot(self):
        self.store.upsert_candidate(SERVER, cand(32, 7, 7, 902, "Mate", 19, "ASI"))
        self.store.update_target(SERVER, 32, state="scouted_ready", farm_list_name="auto-dead-probe", slot_active=1)
        plan = build_tiered_sync_plan(
            self.store, SERVER,
            existing_slots_by_vid={32: {"list_name": "auto-dead-probe", "active": True, "unit": "t4", "troops": 50}},
            trust_live_slots=True, target_village_ids={32}, excluded_village_ids={32},
        )
        self.assertEqual([a.action for a in plan.actions], ["deactivate"])


if __name__ == "__main__":
    unittest.main()
