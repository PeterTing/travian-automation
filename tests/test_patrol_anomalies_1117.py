import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    PerVillagePlan,
    VillageSupply,
    evaluate_village_unit_option,
    rebalance_surplus_blocked_allocations,
)
from travian.modules.dead_farm_scout import cranny_rescout_cooldown_seconds
from travian.modules.observation_scout import run_observation_scouts


class TestPatrolAnomalies1117(unittest.TestCase):
    def test_observation_zero_haul_missing_defense_bypasses_future_cranny_cooldown(self):
        """174|-84 in 觀察 with zero_haul_cranny future next_scout_after and missing defense/cranny must queue defense scout."""
        server = "https://rog.x1.asia.travian.com"
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as td:
            db = DeadFarmStore(Path(td) / "df.sqlite3")
            with db._connect() as conn:
                conn.execute(
                    "INSERT INTO village_snapshots (server, snapshot_date, village_id, field_id, x, y, tribe_id, "
                    "village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                    "VALUES (?, '2026-12-28', 16674, 1, 174, -84, 5, 'NatarV', 1, 'Natars', NULL, '', 76, 0)",
                    (server,),
                )
            db.upsert_candidate(
                server,
                DeadFarmCandidate(
                    village_id=16674, x=174, y=-84, tribe_id=5, village_name="NatarV",
                    player_id=1, player_name="Natars", alliance_id=None, alliance_name="",
                    population=76, inactive_days=3, distance=50.0,
                ),
                now=now - 7 * 86400,
            )
            db.record_scout_report(
                server, 16674, scout_type="resources", scout_sent=1, scout_lost=0,
                has_defenders=False, defenders={}, wood=733, clay=735, iron=733, crop=727,
                total_resources=2928, report_id="157214967", created_at=now - 7 * 86400,
            )
            db.update_target(
                server, 16674,
                state="scout_failed_inactive",
                wall_level=2,
                residence_level=None,
                palace_level=None,
                command_center_level=None,
                has_defenders=0,
                resources_json=json.dumps({"wood": 733, "clay": 735, "iron": 733, "crop": 727, "total": 2928}),
                fail_reason=f"zero_haul_cranny:{now + 50000:.0f}",
                last_scout_at=now - 7 * 86400,
                next_scout_after=now + 50000.0,
                slot_active=0,
                updated_at=now - 3600,
            )
            lists = [{"id": 1938, "name": "觀察", "village_id": 18256}]
            slots = [{"list_id": 1938, "slot_id": 999, "x": 174, "y": -84, "active": False}]
            out = run_observation_scouts(db, server, lists, slots, now=now)
            self.assertTrue(
                any("174|-84:need_defense_intel" in q for q in out["queued"]),
                f"Expected 174|-84 queued for defense intel, got {out}",
            )
            t = db.get_target(server, 16674)
            self.assertEqual(t["state"], "scout_def_queued")
            self.assertIsNone(t["next_scout_after"])

    def test_rebalance_rescues_active_unprofitable_row_on_src_idle_unit(self):
        """An active zero-loss target on 08 dropped into unprofitable_village_ids must be rescued on 08's idle t1."""
        v08 = VillageSupply(
            village_id=17314, name="08", x=-140, y=152, tribe=7,
            available_troops={"t1": 11000, "t4": 0, "t6": 0},
            roster_troops={"t1": 12000, "t4": 330, "t6": 544},
            population=1000.0,
        )
        v02 = VillageSupply(
            village_id=18268, name="02", x=185, y=110, tribe=3,
            available_troops={"t2": 10000, "t4": 5000},
            roster_troops={"t2": 10000, "t4": 5000},
            population=1000.0,
        )
        target = {
            "village_id": 8990, "x": -89, "y": 33, "state": "scouted_ready",
            "wall_level": 0, "residence_level": 0, "palace_level": 0, "command_center_level": 0,
            "population": 162, "fail_reason": None,
            "resources_json": json.dumps({"wood": 723, "clay": 723, "iron": 723, "crop": 721, "cranny": 720, "lootable": 10, "total": 2890}),
        }
        metrics = {
            8990: RaidMetrics(
                village_id=8990, window_hours=24.0, raid_count=4, total_haul=196,
                avg_haul=49.0, avg_fill_ratio=0.1, any_red_or_yellow=False,
                last_raid_at=1_800_000_000.0, last_raid_haul=79, last_raid_capacity=700,
                last_raid_fill_ratio=0.11, last_raid_sword="green", steady_haul=72.0,
            )
        }
        plans = {
            17314: PerVillagePlan(
                source_village_id=17314, source_village_name="08",
                scout_village_id=None, scout_village_name=None,
                probe_allocations=[], tiered_allocations=[],
                unprofitable_village_ids=[8990], skipped_no_troops_ids=[],
                remaining_surplus={"t1": 11000},
            ),
            18268: PerVillagePlan(
                source_village_id=18268, source_village_name="02",
                scout_village_id=None, scout_village_name=None,
                probe_allocations=[], tiered_allocations=[],
                unprofitable_village_ids=[], skipped_no_troops_ids=[],
                remaining_surplus={"t2": 10000, "t4": 5000},
            ),
        }
        new_plans, moves = rebalance_surplus_blocked_allocations(
            plans,
            [v08, v02],
            {8990: target},
            budgets={17314: {"t1": 11000}, 18268: {"t2": 10000, "t4": 5000}},
            current_active={17314: {8990: True}},
            holders={8990: 17314},
            raid_metrics_by_vid=metrics,
            probe_min_raids=2,
        )
        self.assertNotIn(8990, new_plans[17314].unprofitable_village_ids)
        self.assertTrue(any(o.target_village_id == 8990 and o.unit == "t1" for o in new_plans[17314].tiered_allocations))
        self.assertTrue(any(m[0] == 8990 and m[1] == 17314 and m[2] == 17314 and m[3] == "t1" for m in moves))

    def test_high_loot_full_bag_upsize_scales_past_100_cap(self):
        """High-loot full-bag targets (e.g. -122|-148 with 214k lootable) must scale past max_wave_troops=100."""
        v08 = VillageSupply(
            village_id=17314, name="08", x=-140, y=152, tribe=7,
            available_troops={"t1": 11000}, roster_troops={"t1": 11000}, population=1000.0,
        )
        target = {
            "village_id": 18271, "x": -122, "y": -148, "state": "scouted_ready",
            "wall_level": 0, "residence_level": 0, "palace_level": 0, "command_center_level": 0,
            "population": 500,
            "resources_json": json.dumps({
                "wood": 44078, "clay": 48974, "iron": 48974, "crop": 80000,
                "cranny": 2000, "lootable": 214026, "total": 222026,
            }),
        }
        m = RaidMetrics(
            village_id=18271, window_hours=24.0, raid_count=10, total_haul=75000,
            avg_haul=7500.0, avg_fill_ratio=1.0, any_red_or_yellow=False,
            last_raid_at=1_800_000_000.0, last_raid_haul=7500, last_raid_capacity=7500,
            last_raid_fill_ratio=1.0, last_raid_sword="green", steady_haul=7500.0,
            recent_avg_fill_ratio=1.0, recent_full_streak=10,
        )
        opt = evaluate_village_unit_option(target, v08, "t1", raid_metrics=m, max_wave_troops=100)
        self.assertIsNotNone(opt)
        self.assertGreater(opt.wave_troops, 100)
        self.assertGreaterEqual(opt.wave_troops, 300)
        self.assertLessEqual(opt.wave_troops, 1000)

    def test_send_rows_polls_transient_start_button_disabled(self):
        """Transient disabled startFarmList right after checkbox tick must poll briefly instead of failing."""
        from travian.modules import farm_send

        disabled_states = [True, True, False]
        idx = {"i": 0}

        class FakeBtn:
            def count(self): return 1
            @property
            def first(self): return self
            def is_disabled(self):
                i = min(idx["i"], len(disabled_states) - 1)
                idx["i"] += 1
                return disabled_states[i]
            def scroll_into_view_if_needed(self, **kw): pass
            def click(self, **kw): pass

        class FakeWrapper:
            def locator(self, sel): return FakeBtn()

        class FakeCtx:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            @property
            def value(self): return MagicMock()

        page = MagicMock()
        page.evaluate.return_value = {"checked": ["101"], "missing": []}
        page.expect_request.return_value = FakeCtx()

        with patch("travian.modules.farm_list._ensure_farm_list_expanded", return_value=True), \
             patch("travian.modules.farm_list._farm_list_wrapper", return_value=FakeWrapper()), \
             patch("travian.modules.farm_list._is_disabled", side_effect=lambda _: False):
            res = farm_send.send_rows(page, 898, ["101"])
        self.assertNotEqual(res.get("reason"), "start button disabled")
        self.assertGreaterEqual(page.wait_for_timeout.call_count, 2)

    def test_open_farm_lists_retries_on_tt1_navigation_interrupt(self):
        """open_farm_lists must retry inline when interrupted by tt=1&reload=auto."""
        from travian.modules import farm_list

        calls = {"n": 0}
        def fake_goto(page, url):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError(
                    'Page.goto: Navigation to "https://rog.x1.asia.travian.com/building?id=16&tt=99" '
                    'is interrupted by another navigation to "https://rog.x1.asia.travian.com/building?id=16&tt=1&reload=auto"'
                )

        page = MagicMock()
        page.url = "https://rog.x1.asia.travian.com/building?id=16&tt=99"
        page.locator.return_value.count.return_value = 0

        with patch.object(farm_list, "gold_club_activated", return_value=True), \
             patch.object(farm_list, "_goto", side_effect=fake_goto), \
             patch.object(farm_list, "_wait_farm_list_container", return_value=True):
            farm_list.open_farm_lists(page, fresh=True)
        self.assertEqual(calls["n"], 2)

    def test_cranny_rescout_cooldown_is_at_least_168h(self):
        self.assertGreaterEqual(cranny_rescout_cooldown_seconds(24.0), 168.0 * 3600.0)


if __name__ == "__main__":
    unittest.main()
