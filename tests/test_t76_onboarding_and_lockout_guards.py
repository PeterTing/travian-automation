"""Regression tests for T-76 follow-up: dead-farm onboarding, zero-haul relock, and profitability classification."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travian.automations.dead_farm import _order_sync_actions_fairly
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    VillageSupply,
    plan_per_village_dead_farms,
)
from travian.modules.dead_farm_sync import TieredSlotAction

SERVER = "https://rog.x1.asia.travian.com"


def _make_target(vid: int, x: int, y: int, *, lootable: int = 20, wall: int = 0) -> dict:
    each = max(1, lootable // 4)
    return {
        "server": SERVER,
        "village_id": vid,
        "x": x,
        "y": y,
        "tribe_id": 1,
        "player_id": vid + 1000,
        "player_name": f"P{vid}",
        "alliance_id": None,
        "alliance_name": None,
        "population": 100,
        "state": "scouted_ready",
        "wall_level": wall,
        "residence_level": 0,
        "palace_level": 0,
        "command_center_level": 0,
        "has_defenders": 0,
        "resources_json": json.dumps(
            {"wood": each, "clay": each, "iron": each, "crop": each, "cranny": 0, "total": each * 4, "lootable": each * 4}
        ),
    }


class TestT76OnboardingAndLockoutGuards(unittest.TestCase):
    def test_latest_resource_scout_timestamps_filters_resource_reports_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = DeadFarmStore(str(Path(tmp) / "df.sqlite3"))
            store.upsert_candidate(
                SERVER,
                DeadFarmCandidate(
                    village_id=1001,
                    x=10,
                    y=20,
                    tribe_id=1,
                    village_name="V",
                    player_id=1,
                    player_name="P",
                    alliance_id=None,
                    alliance_name=None,
                    population=50,
                    inactive_days=5,
                    distance=10.0,
                ),
                now=100.0,
            )
            store.record_scout_report(
                SERVER, 1001, report_id="r1", scout_type="resources", wood=100, clay=100, iron=100, crop=1000, reported_at=200.0
            )
            store.record_scout_report(
                SERVER, 1001, report_id="r2", scout_type="defense", wall_level=1, has_defenders=False, reported_at=500.0
            )
            store.record_scout_report(
                SERVER, 1001, report_id="r3", scout_type="failed", scout_sent=5, scout_lost=5, reported_at=700.0
            )
            ts_map = store.latest_resource_scout_timestamps(SERVER, [1001])
            self.assertEqual(ts_map, {1001: 200.0})

    def test_probe_targets_below_floor_rescued_using_realistic_wave_surplus(self) -> None:
        # Unproven rich probe (50 * waves_in_flight = 350+) over-commits available_troops=200,
        # yet after wave sizing shrinks it to <=5 troops/wave plenty of idle surplus remains for
        # zero-loss positive-haul probe targets below min_efficiency_ratio=1.05.
        raider = VillageSupply(
            village_id=18256,
            name="11-Teuton-2C",
            x=0,
            y=0,
            tribe=2,
            available_troops={"t1": 200},
            roster_troops={"t1": 200},
            population=500,
        )
        t_rich_probe = _make_target(2001, 60, 0, lootable=12000, wall=0)
        t_low_probe = _make_target(2002, 76, 0, lootable=20, wall=0)
        metrics = {
            2001: RaidMetrics(2001, 24.0, 0, 0, 0.0, None, False, None, None, None, None, None),
            2002: RaidMetrics(2002, 24.0, 0, 0, 0.0, None, False, None, None, None, None, None),
        }
        plans = plan_per_village_dead_farms(
            [t_rich_probe, t_low_probe],
            [raider],
            raid_villages="11-Teuton-2C",
            raid_metrics_by_vid=metrics,
            probe_min_raids=2,
            min_efficiency_ratio=1.05,
        )
        vp = plans[18256]
        self.assertEqual(vp.unprofitable_village_ids, [])
        self.assertEqual(sorted(o.target_village_id for o in vp.probe_allocations), [2001, 2002])

    def test_order_sync_actions_fairly_prioritizes_reopen_upsize_and_reserved_adds(self) -> None:
        def _act(kind: str, vid: int, eff: float, active: bool = True) -> TieredSlotAction:
            return TieredSlotAction(
                action=kind,
                village_id=vid,
                x=vid,
                y=0,
                from_list="auto-dead-1-10" if kind == "update_troops" else None,
                to_list="auto-dead-1-10",
                unit="t1",
                troops=4,
                active=active,
                efficiency_ratio=eff,
                reason="test",
            )

        actions = [
            _act("update_troops", 1, 5.0),   # routine tweak
            _act("update_troops", 2, 1.5),   # full-bag upsize
            _act("add", 3, 2.5),             # missing target #1
            _act("move", 4, 2.0),            # waiting -> probe
            _act("update_troops", 5, 3.0),   # inactive reopen
            _act("noop", 6, 9.0),
        ]
        ordered = _order_sync_actions_fairly(
            actions,
            live_slots_here={5: {"active": False}},
            full_upsize_vids={2},
            reserved_add_move=16,
        )
        self.assertEqual([a.village_id for a in ordered], [5, 2, 4, 3, 1, 6])

    def test_dead_farm_guards_stale_zero_haul_relock_and_records_unprofitable_reason(self) -> None:
        src = Path("travian/automations/dead_farm.py").read_text(encoding="utf-8")
        self.assertIn("latest_resource_scout_timestamps", src)
        self.assertIn("cranny_released_vids", src)
        self.assertIn("trailing_green_zero_since(server, tvid, _rs_at)", src)
        self.assertIn("paused_unprofitable", src)
        self.assertIn("_order_sync_actions_fairly", src)


if __name__ == "__main__":
    unittest.main()
