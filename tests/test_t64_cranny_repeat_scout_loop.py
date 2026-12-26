from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_scout import (
    CRANNY_RESCOUT_COOLDOWN_HOURS,
    ParsedScoutReport,
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUTED_READY,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUT_RES_QUEUED,
    apply_scout_report,
    plan_next_scouts,
)
from travian.modules.observation_scout import (
    OBS_CRANNY,
    OBS_RESTARTED,
    is_cranny_blocked,
    run_observation_scouts,
)

SERVER = "https://rog.x1.asia.travian.com"


class TestT64CrannyRepeatScoutLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "dead_farms.sqlite3")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_target(self, vid: int, x: int, y: int, **kwargs) -> None:
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots "
                "(server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, "
                "player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-25', ?, 1, ?, ?, 3, ?, ?, ?, 0, '', ?, 0)",
                (SERVER, vid, x, y, f"V {x}|{y}", kwargs.pop("player_id", 729), kwargs.pop("player_name", "IronSimo"), kwargs.pop("population", 57)),
            )
            conn.execute(
                "INSERT INTO dead_farm_targets "
                "(server, village_id, x, y, tribe_id, village_name, player_id, player_name, "
                "population, inactive_days, state, farm_list_name, slot_active, updated_at) "
                "VALUES (?, ?, ?, ?, 3, ?, 729, 'IronSimo', 57, 3, ?, ?, 0, 1000.0)",
                (
                    SERVER, vid, x, y, f"V {x}|{y}",
                    kwargs.pop("state", STATE_SCOUT_FAILED_INACTIVE),
                    kwargs.pop("farm_list_name", "auto-dead-failed"),
                ),
            )
        if kwargs:
            self.store.update_target(SERVER, vid, **kwargs)

    def test_zero_haul_cranny_uses_long_cooldown_and_rescouts_resources_only(self) -> None:
        vid = 18210
        base = 1_798_201_757.0
        self._seed_target(
            vid, -86, 31,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            has_defenders=0,
            resources_json=json.dumps({"wood": 2300, "clay": 2300, "iron": 2300, "crop": 2300, "total": 9200, "cranny": 3000, "lootable": 0}),
            state=STATE_SCOUT_RES_QUEUED,
            last_scout_at=base - 3600.0,
        )
        res_rep = ParsedScoutReport(
            scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defender_unknown=False,
            wood=2300, clay=2300, iron=2300, crop=2300, total_resources=9200,
            cranny_capacity=3000, lootable_resources=0, report_id="161699056",
        )
        tr = apply_scout_report(self.store, SERVER, vid, res_rep, now=base, rescout_cooldown_hours=24.0)
        self.assertEqual(tr.new_state, STATE_SCOUT_FAILED_INACTIVE)
        self.assertTrue(str(tr.fail_reason).startswith("zero_haul_cranny:"))
        t = self.store.get_target(SERVER, vid)
        self.assertAlmostEqual(float(t["next_scout_after"]), base + CRANNY_RESCOUT_COOLDOWN_HOURS * 3600.0, places=1)

        # Must NOT re-scout at +25h or +167h.
        self.assertEqual(plan_next_scouts(self.store, SERVER, now=base + 25 * 3600.0), [])
        self.assertEqual(plan_next_scouts(self.store, SERVER, now=base + 167 * 3600.0), [])

        # After 168h cooldown expires, skip defense and queue resources directly.
        acts = plan_next_scouts(self.store, SERVER, now=base + 169 * 3600.0)
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].village_id, vid)
        self.assertEqual(acts[0].mode, SCOUT_MODE_RESOURCES)
        t_after = self.store.get_target(SERVER, vid)
        self.assertEqual(t_after["state"], STATE_SCOUT_RES_QUEUED)
        self.assertIsNone(t_after["next_scout_after"])

    def test_zero_haul_cranny_missing_resources_json_still_skips_defense(self) -> None:
        vid = 17205
        base = 1_798_200_000.0
        self._seed_target(
            vid, 26, 112,
            wall_level=1, residence_level=9, palace_level=None, command_center_level=None,
            has_defenders=0,
            resources_json=None,
            fail_reason=f"zero_haul_cranny:{base:.0f}",
            next_scout_after=base,
        )
        acts = plan_next_scouts(self.store, SERVER, now=base + 10.0)
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0].mode, SCOUT_MODE_RESOURCES)

    def test_stray_defense_scout_on_cranny_or_sword_lock_does_not_chain_resources(self) -> None:
        base = 1_798_200_000.0
        def_rep = ParsedScoutReport(
            scout_type=SCOUT_MODE_DEFENSE, scout_sent=1, scout_lost=0,
            has_defenders=False, defender_unknown=False,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
        )
        for vid, reason, expected_cd_h in (
            (18210, f"zero_haul_cranny:{base:.0f}", CRANNY_RESCOUT_COOLDOWN_HOURS),
            (11157, f"{OBS_CRANNY}:{base - 3600:.0f}", CRANNY_RESCOUT_COOLDOWN_HOURS),
            (15407, "raid_yellow_sword", 168.0),
            (6311, "raid_red_sword", 168.0),
        ):
            self._seed_target(
                vid, vid % 100, vid % 50,
                state=STATE_SCOUT_DEF_QUEUED,
                fail_reason=reason,
                has_defenders=0 if "cranny" in reason else 1,
                wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
                resources_json=json.dumps({"wood": 2300, "clay": 2300, "iron": 2300, "crop": 2300, "total": 9200, "cranny": 3000, "lootable": 0}),
            )
            tr = apply_scout_report(self.store, SERVER, vid, def_rep, now=base, rescout_cooldown_hours=24.0)
            self.assertEqual(tr.new_state, STATE_SCOUT_FAILED_INACTIVE, msg=reason)
            self.assertIsNone(tr.next_scout_mode, msg=reason)
            self.assertEqual(tr.fail_reason, reason)
            t = self.store.get_target(SERVER, vid)
            self.assertAlmostEqual(float(t["next_scout_after"]), base + expected_cd_h * 3600.0, places=1)

    def test_zero_haul_cranny_unlocks_when_fresh_resource_report_has_lootable(self) -> None:
        vid = 18211
        base = 1_798_200_000.0
        self._seed_target(
            vid, -85, 31,
            state=STATE_SCOUT_RES_QUEUED,
            fail_reason=f"zero_haul_cranny:{base:.0f}",
            has_defenders=0,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 2300, "clay": 2300, "iron": 2300, "crop": 2300, "total": 9200, "cranny": 3000, "lootable": 0}),
        )
        res_rep = ParsedScoutReport(
            scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defender_unknown=False,
            wood=4000, clay=4000, iron=4000, crop=4000, total_resources=16000,
            cranny_capacity=3000, lootable_resources=4000,
        )
        tr = apply_scout_report(self.store, SERVER, vid, res_rep, now=base + 100.0)
        self.assertEqual(tr.new_state, STATE_SCOUTED_READY)
        self.assertIsNone(tr.fail_reason)

    def test_observation_restarted_in_failed_inactive_is_skipped(self) -> None:
        vid = 6769
        base = 1_798_200_000.0
        self._seed_target(
            vid, 87, 100,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"{OBS_RESTARTED}:{base - 3600:.0f}",
            has_defenders=0,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            next_scout_after=base - 10.0,
        )
        self.assertEqual(plan_next_scouts(self.store, SERVER, now=base + 1000.0), [])

    def test_observation_cranny_target_waits_168h_and_rescouts_resources_only(self) -> None:
        vid = 11157
        old_ts = 1_798_100_000.0
        self._seed_target(
            vid, 76, 105,
            farm_list_name="manual:觀察",
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason=f"{OBS_CRANNY}:{old_ts:.0f}",
            has_defenders=0,
            wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 200, "clay": 200, "iron": 200, "crop": 1200, "total": 1800, "cranny": 2000, "lootable": 0}),
            last_scout_at=old_ts,
            next_scout_after=old_ts + 24 * 3600.0,
        )
        self.store.record_scout_report(
            SERVER, vid, scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, wood=200, clay=200, iron=200, crop=1200,
            total_resources=1800, report_id="r1", created_at=old_ts,
        )
        lists = [{"id": 2260, "name": "觀察"}]
        slots = [{"list_id": 2260, "x": 76, "y": 105}]

        # At +25h (even though legacy next_scout_after was +24h) -> MUST NOT queue.
        self.assertEqual(run_observation_scouts(self.store, SERVER, lists, slots, now=old_ts + 25 * 3600.0)["queued"], [])
        self.assertEqual(run_observation_scouts(self.store, SERVER, lists, slots, now=old_ts + 167 * 3600.0)["queued"], [])

        # At +169h -> queues resources only, keeping OBS_CRANNY.
        out = run_observation_scouts(self.store, SERVER, lists, slots, now=old_ts + 169 * 3600.0)
        self.assertEqual(out["queued"], ["76|105"])
        t = self.store.get_target(SERVER, vid)
        self.assertEqual(t["state"], STATE_SCOUT_RES_QUEUED)
        self.assertTrue(is_cranny_blocked(t))

    def test_observation_scout_sets_168h_cooldown_when_marking_cranny_gt_warehouse(self) -> None:
        vid = 11158
        now = 1_798_200_000.0
        self._seed_target(
            vid, 77, 105,
            farm_list_name="manual:觀察",
            state=STATE_SCOUTED_READY,
            fail_reason="",
            has_defenders=0,
            wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 200, "clay": 200, "iron": 200, "crop": 1200, "total": 1800, "cranny": 2000, "lootable": 0}),
            last_scout_at=now - 60.0,
        )
        self.store.record_scout_report(
            SERVER, vid, scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, wood=200, clay=200, iron=200, crop=1200,
            total_resources=1800, report_id="r2", created_at=now - 60.0,
        )
        lists = [{"id": 2260, "name": "觀察"}]
        slots = [{"list_id": 2260, "x": 77, "y": 105}]
        out = run_observation_scouts(self.store, SERVER, lists, slots, now=now)
        self.assertIn("leave:", out["decisions"]["77|105"])
        t = self.store.get_target(SERVER, vid)
        self.assertEqual(t["state"], STATE_SCOUT_FAILED_INACTIVE)
        self.assertAlmostEqual(float(t["next_scout_after"]), now + CRANNY_RESCOUT_COOLDOWN_HOURS * 3600.0, places=1)
