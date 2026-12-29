import json
from tests.admission_helpers import with_natars_allowed
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tests  # noqa: F401
from travian.automations.dead_farm import _order_sync_actions_fairly
from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    PerVillagePlan,
    VillageSupply,
    estimate_raw_haul,
    rebalance_surplus_blocked_allocations,
)
from travian.modules.dead_farm_scout import STATE_SCOUTED_READY
from travian.modules.dead_farm_sync import TieredSlotAction

SERVER = "https://rog.x1.asia.travian.com"


class TestT76Patrol1421RootCauses(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self, vid: int, x: int, y: int, **updates) -> None:
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid, x=x, y=y, tribe_id=5,
                village_name=f"Target {x}|{y}",
                player_id=1, player_name="Natars",
                alliance_id=None, alliance_name="",
                population=200, inactive_days=0, distance=10.0,
            ),
            pending_list_name="auto-dead-waiting",
            now=100.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    def test_recent_full_streak_scans_up_to_10_waves(self) -> None:
        self._seed(18585, -67, -97, state=STATE_SCOUTED_READY)
        for i in range(8):
            self.store.record_raid(
                SERVER,
                village_id=18585,
                farm_list_name="auto-dead-1-10",
                source_village_id=17314,
                sent_troops={"t1": 2},
                haul_wood=25, haul_clay=25, haul_iron=25, haul_crop=25,
                carry_capacity=100,
                sword_color="green",
                raided_at=1000.0 + i * 3600.0,
            )
        m = self.store.get_raid_metrics(SERVER, 18585, window_hours=48.0, now=1000.0 + 9 * 3600.0)
        self.assertEqual(m.recent_full_streak, 8)
        self.assertAlmostEqual(m.recent_avg_fill_ratio or 0.0, 1.0, places=3)

    def test_single_dip_after_full_bags_still_triggers_upsize(self) -> None:
        target = {"village_id": 18585, "resources_json": json.dumps({"wood": 361, "clay": 246, "iron": 291, "crop": 66, "total": 964})}
        m = RaidMetrics(
            village_id=18585,
            window_hours=24.0,
            raid_count=31,
            total_haul=2905,
            avg_haul=93.7,
            avg_fill_ratio=0.937,
            any_red_or_yellow=False,
            last_raid_at=2000.0,
            last_raid_haul=86,
            last_raid_capacity=100,
            last_raid_fill_ratio=0.86,
            last_raid_sword="green",
            steady_haul=100.0,
            recent_avg_fill_ratio=0.972,
            recent_full_streak=0,
        )
        haul, src = estimate_raw_haul(target, m, min_history_raids=2)
        self.assertEqual(src, "raid_history_full_upsize")
        self.assertAlmostEqual(haul, 200.0, places=1)

    def test_two_raid_pos_then_zero_does_not_condemn_to_zero_waiting_limbo(self) -> None:
        target = {"village_id": 6457, "resources_json": json.dumps({"clay": 517, "cranny": 510, "lootable": 17})}
        m = RaidMetrics(
            village_id=6457,
            window_hours=24.0,
            raid_count=2,
            total_haul=8,
            avg_haul=4.0,
            avg_fill_ratio=0.0267,
            any_red_or_yellow=False,
            last_raid_at=2000.0,
            last_raid_haul=0,
            last_raid_capacity=150,
            last_raid_fill_ratio=0.0,
            last_raid_sword="green",
            steady_haul=0.0,
            recent_avg_fill_ratio=0.0267,
            recent_full_streak=0,
        )
        haul, src = estimate_raw_haul(target, m, min_history_raids=2)
        self.assertEqual(src, "raid_history_shrink")
        self.assertAlmostEqual(haul, 4.0, places=2)

    def test_rebalance_rescues_unprofitable_due_to_src_troop_exhaustion(self) -> None:
        self._seed(
            10106, -104, 75,
            state=STATE_SCOUTED_READY,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 261, "clay": 261, "iron": 307, "crop": 922, "cranny": 920, "lootable": 200}),
            fail_reason="",
        )
        t = self.store.list_targets(SERVER)[0]
        v_empty = VillageSupply(17314, "08", -100, 75, 3, available_troops={}, roster_troops={"t1": 10})
        v_idle = VillageSupply(16572, "10-Roman-3C", -102, 75, 1, available_troops={"t5": 500}, roster_troops={"t5": 500})
        plans = {
            17314: PerVillagePlan(17314, "08", None, None, [], [], [10106], [], {}),
            16572: PerVillagePlan(16572, "10-Roman-3C", None, None, [], [], [], [], {"t5": 500}),
        }
        updated, moves = rebalance_surplus_blocked_allocations(
            plans,
            [v_empty, v_idle],
            {10106: t},
            {17314: {}, 16572: {"t5": 500}},
            {17314: {}, 16572: {}},
        )
        self.assertEqual(updated[17314].unprofitable_village_ids, [])
        self.assertEqual(len(updated[16572].probe_allocations), 1)
        self.assertEqual(updated[16572].probe_allocations[0].target_village_id, 10106)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][1:3], (17314, 16572))

    def test_zero_haul_ignores_stale_pre_scout_raids_when_fresh_scout_lootable(self) -> None:
        self._seed(
            17347, 65, 122,
            state=STATE_SCOUTED_READY,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            last_scout_at=5000.0,
            resources_json=json.dumps({"wood": 332, "clay": 431, "iron": 810, "crop": 931, "cranny": 920, "lootable": 11}),
            fail_reason="",
        )
        for i in range(4):
            self.store.record_raid(
                SERVER,
                village_id=17347,
                farm_list_name="dead-tt",
                source_village_id=18059,
                sent_troops={"t4": 2},
                haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                carry_capacity=172,
                sword_color="green",
                raided_at=1000.0 + i * 100.0,
            )
        tgt = self.store.list_targets(SERVER)[0]
        ctx = {"targets": {17347: tgt}, "targets_by_xy": {(65, 122): tgt}, "zero_streak": {}, "demolished_vids": {17347}}
        slot = {"x": 65, "y": 122, "target_id": 17347, "last_raid_haul": 0}
        self.assertFalse(fd._zero_haul(slot, ctx, self.db_path, SERVER))

    @with_natars_allowed
    def test_disabled_village_observation_demolished_exits_without_adding_to_disabled_list(self) -> None:
        self._seed(
            11817, -120, 103,
            state=STATE_SCOUTED_READY,
            wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 806, "clay": 1353, "iron": 741, "crop": 5772, "cranny": 3480, "lootable": 2292}),
            fail_reason="",
        )
        lists = [
            {"id": 2266, "name": "觀察", "village_id": 11607, "village": "00-1C"},
            {"id": 137, "name": "Natars", "village_id": 11607, "village": "00-1C"},
        ]
        slots = [
            {"list_id": 2266, "slot_id": "999", "x": -120, "y": 103, "target_id": 11817,
             "active": False, "running": 0, "troops": {"t5": 2}, "target_type": "village"},
        ]
        deleted = []
        added = []

        fd._LAST_RUN["at"] = 0.0
        with patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", self.db_path),                 patch("travian.config.SERVER", SERVER),                 patch("travian.store.load", lambda: {"params": {"farm": {"disabled_villages": "00-1C"}, "dead_farm": {"exclude_natars": False}}}),                 patch("travian.modules.farm_rules.disabled_farm_list_ids", lambda ls: {"2266", "137"}),                 patch.object(fd, "_read_lists", lambda page: (lists, slots)),                 patch.object(fd, "_delete", lambda page, lid, sid: (deleted.append((lid, sid)) or True)),                 patch.object(fd, "_add_row", lambda page, lid, x, y, troops: (added.append((lid, x, y)) or True)):
            summary = fd.run_disposition(
                object(),
                slots,
                lists,
                {"2266": "farm", "137": "farm"},
                {},
                now=1000.0,
                dry_run=False,
            )
        self.assertEqual(deleted, [(2266, "999")])
        self.assertEqual(added, [])
        self.assertTrue(any("disabled_obs_exit" in d for d in summary["deleted"]))

    def test_order_sync_actions_orders_absent_before_waiting_transfer_before_other_moves(self) -> None:
        actions = [
            TieredSlotAction("add", 1, 1, 1, None, "auto-dead-probe", "t1", 5, True, 10.0, "probe"),
            TieredSlotAction("move", 2, 2, 2, "auto-dead-1-10", "auto-dead-probe", "t1", 5, True, 9.0, "probe"),
            TieredSlotAction("move", 3, 3, 3, "auto-dead-waiting", "auto-dead-probe", "t1", 5, True, 1.0, "probe"),
            TieredSlotAction("add", 4, 4, 4, None, "auto-dead-probe", "t1", 5, True, 0.5, "probe"),
        ]
        ordered = _order_sync_actions_fairly(actions, live_slots_here={}, absent_vids={4}, reserved_add_move=4)
        self.assertEqual([a.village_id for a in ordered], [4, 3, 2, 1])


if __name__ == "__main__":
    unittest.main()
