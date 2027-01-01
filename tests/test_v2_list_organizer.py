"""Real-path unittest suite for travian.v2.ListOrganizer (Step 1) against live snapshot + edge cases."""
from __future__ import annotations

import unittest
from pathlib import Path

from travian.v2.efficiency import estimate_dead_farm_cycle_loot
from travian.v2.list_organizer import ListOrganizer, rank_village_raid_units
from travian.v2.models import OasisMeta, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    MAX_LIST_ROWS,
    attack_floor,
    is_asi,
    is_brick_iron_oasis,
)
from travian.v2.snapshot_loader import load_snapshot_file

LIVE_SNAPSHOT = Path("/tmp/v2_live_snapshot.json")


class TestV2ListOrganizer(unittest.TestCase):
    def _assert_plan_invariants(self, plan, targets):
        for dvid in DISABLED_VILLAGES:
            self.assertNotIn(dvid, plan.villages)

        for vid, vp in plan.villages.items():
            seen_dead = False
            for pl in vp.lists:
                if pl.kind == "dead":
                    seen_dead = True
                elif pl.kind.startswith("oasis"):
                    self.assertFalse(
                        seen_dead, f"Village {vid}: oasis list {pl.name} appeared after dead list"
                    )

                self.assertLessEqual(len(pl.rows), MAX_LIST_ROWS, f"List {pl.name} exceeded 100 rows")

                for r in pl.rows:
                    self.assertEqual(r.active, pl.active, f"Mixed active/inactive in {pl.name}: {r.xy}")
                    if pl.kind == "dead":
                        self.assertFalse(r.is_oasis)
                    elif pl.kind == "oasis_brick_iron":
                        self.assertTrue(r.is_oasis and r.oasis_kind == "brick_iron")
                    elif pl.kind == "oasis_other":
                        self.assertTrue(r.is_oasis and r.oasis_kind == "other")

                    self.assertFalse(is_asi(targets.get(r.xy)), f"ASI target leaked: {r.xy}")

                    for u, n in r.troops.items():
                        self.assertGreaterEqual(
                            n,
                            attack_floor(vp.tribe, u),
                            f"Village {vid} {r.xy} unit {u}={n} < floor {attack_floor(vp.tribe, u)}",
                        )

            for qr in vp.quarantine_red + vp.quarantine_yellow:
                self.assertFalse(qr.active)
            for qlist in (vp.quarantine_red, vp.quarantine_yellow):
                effs = [r.efficiency for r in qlist]
                self.assertEqual(effs, sorted(effs, reverse=True))

    def test_oasis_brick_iron_rule_decision_4(self):
        for ot in ("clay", "clay_crop", "iron", "iron_crop", "brick_iron"):
            self.assertTrue(is_brick_iron_oasis(ot), ot)
        for ot in ("wood", "wood_crop", "crop", "crop50"):
            self.assertFalse(is_brick_iron_oasis(ot), ot)

    def test_conservative_dead_farm_flow_no_warehouse_inflation(self):
        # Standing warehouse 214,026 with 48h raid_stats (n=92, avg_haul=2834) must NOT return 53,507/cycle!
        sl = SlotRecord(17314, 1, "dead", 1, -122, -148, "-122|-148", distance=50, troops={"t5": 4}, haul=400, booty_max=400, icon=1, active=True)
        tgt = TargetRecord("-122|-148", -122, -148, lootable=214026)
        rs = RaidStat("-122|-148", n=92, avg_haul=2834.0, max_haul=5000.0, avg_cap=3000.0)
        est = estimate_dead_farm_cycle_loot(sl, tgt, rs)
        # Empirical hourly flow = 92 * 2834 / 48 = 5431.8 res/hr -> ~995.8 res / 11-min cycle (<= 1.25x = 1245)
        self.assertGreater(est, 800.0)
        self.assertLess(est, 1400.0)

    def test_gaul_02_prefers_t4_over_t5(self):
        v02 = VillageState(
            village_id=18268,
            name="02",
            tribe=3,
            x=0,
            y=0,
            total_troops={"t1": 27017, "t2": 20906, "t4": 13121, "t5": 3991, "t6": 1947},
            home_troops={"t1": 2089, "t2": 13554, "t4": 627, "t5": 2724, "t6": 1069},
        )
        ranked = rank_village_raid_units(v02)
        self.assertEqual(ranked[0], "t4")

    def test_lowest_band_tail_split_no_mixed_lists(self):
        # Tight army: 55 total t5, 6 rows at dist=25 (~18 waves each) -> opens 3 rows (54 t5), closes 3 tail rows
        v = VillageState(1, "Tight", 1, 0, 0, total_troops={"t5": 55}, home_troops={"t5": 55})
        slots = [
            SlotRecord(1, 10, "dead", i, i, 1, f"{i}|1", distance=25.0, troops={"t5": 1}, haul=200 + i * 20, icon=1, active=True)
            for i in range(1, 7)
        ]
        plan = ListOrganizer(mode="unit_aware").organize(
            villages={1: v}, slots=slots, targets={}, oasis_meta={}, raid_stats={}
        )
        self._assert_plan_invariants(plan, {})
        dead_lists = [pl for pl in plan.villages[1].lists if pl.kind == "dead"]
        open_rows = [r for pl in dead_lists if pl.active for r in pl.rows]
        closed_rows = [r for pl in dead_lists if not pl.active for r in pl.rows]
        self.assertGreater(len(open_rows), 0)
        self.assertGreater(len(closed_rows), 0)
        self.assertEqual(len(open_rows) + len(closed_rows), 6)

    def test_cross_village_same_player_revived_excludes_natars(self):
        v1 = VillageState(1, "V1", 1, 0, 0, total_troops={"t5": 500}, home_troops={"t5": 500})
        v2 = VillageState(2, "V2", 1, 10, 0, total_troops={"t5": 500}, home_troops={"t5": 500})
        slots = [
            SlotRecord(1, 10, "dead", 1, 1, 1, "1|1", distance=5, troops={"t5": 2}, haul=100, icon=2, active=True),
            SlotRecord(2, 20, "dead", 2, 12, 1, "12|1", distance=5, troops={"t5": 2}, haul=100, icon=1, active=True),
            SlotRecord(1, 10, "dead", 3, 2, 2, "2|2", distance=5, troops={"t5": 2}, haul=100, icon=3, active=True),
            SlotRecord(2, 20, "dead", 4, 13, 2, "13|2", distance=5, troops={"t5": 2}, haul=100, icon=1, active=True),
        ]
        targets = {
            "1|1": TargetRecord("1|1", 1, 1, player_id=999, is_natars=False),
            "12|1": TargetRecord("12|1", 12, 1, player_id=999, is_natars=False),
            "2|2": TargetRecord("2|2", 2, 2, player_id=1, is_natars=True),
            "13|2": TargetRecord("13|2", 13, 2, player_id=1, is_natars=True),
        }
        plan = ListOrganizer(mode="unit_aware").organize(
            villages={1: v1, 2: v2}, slots=slots, targets=targets, oasis_meta={}, raid_stats={}
        )
        self.assertEqual(plan.cross_village_revived_players, {999})
        self.assertEqual(plan.cross_village_revived_xys, {2: ["12|1"]})
        v2_open_xys = {r.xy for pl in plan.villages[2].lists if pl.active for r in pl.rows}
        self.assertNotIn("12|1", v2_open_xys)
        self.assertIn("13|2", v2_open_xys)

    def test_100_row_hard_cap_overflow(self):
        v = VillageState(1, "Big", 1, 0, 0, total_troops={"t5": 50000}, home_troops={"t5": 50000})
        slots = [
            SlotRecord(1, 10, "dead", i, i, 1, f"{i}|1", distance=5.0, troops={"t5": 1}, haul=200, icon=1, active=True)
            for i in range(1, 136)
        ]
        plan = ListOrganizer(mode="unit_aware").organize(
            villages={1: v}, slots=slots, targets={}, oasis_meta={}, raid_stats={}
        )
        dead_lists = [pl for pl in plan.villages[1].lists if pl.kind == "dead"]
        self.assertGreaterEqual(len(dead_lists), 2)
        for pl in dead_lists:
            self.assertLessEqual(len(pl.rows), MAX_LIST_ROWS)
        self.assertEqual(sum(len(pl.rows) for pl in dead_lists), 135)

    @unittest.skipUnless(LIVE_SNAPSHOT.exists(), "Live snapshot not present")
    def test_live_snapshot_all_modes_invariants_and_fixes(self):
        villages, slots, targets, oasis_meta, raid_stats = load_snapshot_file(LIVE_SNAPSHOT)
        for mode in ("baseline", "same_unit", "overflow", "unit_aware"):
            with self.subTest(mode=mode):
                plan = ListOrganizer(mode=mode).organize(
                    villages=villages,
                    slots=slots,
                    targets=targets,
                    oasis_meta=oasis_meta,
                    raid_stats=raid_stats,
                )
                self._assert_plan_invariants(plan, targets)
                if mode == "unit_aware":
                    # Conservative realistic total (not inflated 755k)
                    self.assertGreaterEqual(plan.total_res_hr, 150_000)
                    self.assertLessEqual(plan.total_res_hr, 550_000)
                    # 21-2C (7739) opens rows (>0 res/hr)
                    self.assertGreater(plan.villages[7739].est_total_res_hr, 0)
                    # 02 (18268) opens all 52 dead rows with t4
                    v02_open = sum(
                        len(pl.rows) for pl in plan.villages[18268].lists if pl.active and pl.kind == "dead"
                    )
                    self.assertEqual(v02_open, 52)


if __name__ == "__main__":
    unittest.main()
