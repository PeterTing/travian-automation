from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from travian.modules import farm_disposition as fd
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    SWORD_LOCK_RESCOUT_COOLDOWN_HOURS,
    ParsedScoutReport,
    apply_scout_report,
    plan_next_scouts,
)
from travian.modules.manual_farm_optimizer import build_manual_optimization_plan
from travian.modules.observation_scout import OBS_WALL, is_residence_demolished

SERVER = "https://rog.x1.asia.travian.com"


class T74ObservationReentryDupAndSwordCooldownTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed(self, vid: int, x: int, y: int, **updates) -> None:
        from travian.modules.dead_farm_map import DeadFarmCandidate

        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=vid, x=x, y=y, tribe_id=5,
                village_name=f"Natars {x}|{y}",
                player_id=1, player_name="Natars",
                alliance_id=None, alliance_name=None,
                population=200, inactive_days=3, distance=10.0,
            ),
            pending_list_name="auto-dead-failed",
            now=1000.0,
        )
        if updates:
            self.store.update_target(SERVER, vid, **updates)

    def _record_zero_raids(self, vid: int, count: int = 3) -> None:
        for i in range(count):
            self.store.record_raid(
                SERVER, vid, farm_list_name="dead-tt", source_village_id=18059,
                sent_troops={"t4": 2}, haul_wood=0, haul_clay=0, haul_iron=0, haul_crop=0,
                haul_total=0, carry_capacity=120, sword_color="green", raided_at=2000.0 + i * 60,
            )

    def _record_demolished_mission(self, vid: int, x: int, y: int, btype: str = "residence", status: str = "completed", result_level: int = 0) -> None:
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO catapult_missions (
                    server, target_village_id, source_village_id, target_x, target_y,
                    building_type, building_gid, initial_level, result_level,
                    catapults_sent, escort_unit, escort_count, sent_at, eta_at,
                    status, report_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    SERVER, vid, 18059, x, y,
                    btype, 25 if btype == "residence" else 31, 4, result_level,
                    6, "t6", 10, 1000.0, 2000.0,
                    status, "999", 2100.0,
                ),
            )

    def test_is_residence_demolished_ignores_standing_wall(self) -> None:
        self.assertTrue(is_residence_demolished({"village_id": 1, "residence_level": 0, "wall_level": 1, "has_defenders": 0}))
        self.assertTrue(is_residence_demolished({"village_id": 2, "residence_level": None, "palace_level": 0, "wall_level": 1, "has_defenders": 0}, demolished_vids={2}))
        self.assertFalse(is_residence_demolished({"village_id": 3, "residence_level": 4, "wall_level": 1, "has_defenders": 0}))
        self.assertFalse(is_residence_demolished({"village_id": 4, "residence_level": 0, "wall_level": 1, "has_defenders": 1}))
        self.assertFalse(is_residence_demolished({"village_id": 5, "residence_level": None, "wall_level": 1, "has_defenders": 0}))

    @with_natars_allowed
    def test_demolished_residence_with_wall_leaves_observation_and_never_reenters(self) -> None:
        # 30|90: obs + inactive original, zero_haul_cranny, r=0, w=1
        self._seed(16919, 30, 90, state="scout_res_queued", wall_level=1, residence_level=0,
                   has_defenders=0, fail_reason="zero_haul_cranny:1798379324")
        self._record_demolished_mission(16919, 30, 90)
        self._record_zero_raids(16919)

        # 136|105: obs only, zero_haul_cranny, r=0, w=1
        self._seed(19589, 136, 105, state="scout_res_queued", wall_level=1, residence_level=0,
                   has_defenders=0, fail_reason="zero_haul_cranny:1798379324")
        self._record_demolished_mission(19589, 136, 105)
        self._record_zero_raids(19589)

        # 34|83: active on dead-tt + stale copy on 觀察
        self._seed(16998, 34, 83, state="scouted_ready", wall_level=1, residence_level=0,
                   has_defenders=0, fail_reason="")
        self._record_demolished_mission(16998, 34, 83)

        # 65|122: obs only, observation_wall_target with wall catapult in flight
        self._seed(17347, 65, 122, state="scouted_ready", wall_level=1, residence_level=0,
                   has_defenders=0, fail_reason=OBS_WALL,
                   resources_json=json.dumps({"wood": 941, "clay": 942, "iron": 586, "crop": 1005, "cranny": 920}))
        self._record_demolished_mission(17347, 65, 122)
        self._record_demolished_mission(17347, 65, 122, btype="wall", status="in_flight", result_level=None)

        lists = [
            {"id": 2261, "name": "觀察", "village_id": 18059, "village": "07-1C"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
            {"id": 2263, "name": "觀察", "village_id": 16572, "village": "10-Roman-3C"},
        ]
        slots = [
            {"list_id": 2261, "slot_id": 1, "target_id": 16919, "target_type": "0", "target_name": "Natars 30|90",
             "x": 30, "y": 90, "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t4": 2}},
            {"list_id": 2056, "slot_id": 2, "target_id": 16919, "target_type": "0", "target_name": "Natars 30|90",
             "x": 30, "y": 90, "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t4": 2}},
            {"list_id": 2263, "slot_id": 3, "target_id": 19589, "target_type": "0", "target_name": "Natars 136|105",
             "x": 136, "y": 105, "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t5": 2}},
            {"list_id": 2056, "slot_id": 4, "target_id": 16998, "target_type": "0", "target_name": "Natars 34|83",
             "x": 34, "y": 83, "active": True, "running": 0, "icon": "1", "last_raid_haul": 2, "troops": {"t4": 2}},
            {"list_id": 2261, "slot_id": 5, "target_id": 16998, "target_type": "0", "target_name": "Natars 34|83",
             "x": 34, "y": 83, "active": False, "running": 0, "icon": "1", "last_raid_haul": 2, "troops": {"t4": 2}},
            {"list_id": 2261, "slot_id": 6, "target_id": 17347, "target_type": "0", "target_name": "Natars 65|122",
             "x": 65, "y": 122, "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t4": 2}},
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_sid = {d["slot_id"]: (d["disposition"], d["reason"], d["detail"]) for d in decs}
        self.assertEqual(by_sid[1][:2], ("restore", "observation_demolished_wall"))
        self.assertEqual(by_sid[2][:2], ("special", "demolished_wall_pending"))
        self.assertEqual(by_sid[3][:2], ("restore", "observation_demolished_wall"))
        self.assertEqual(by_sid[5][:2], ("delete", "duplicate_in_active_list"))
        self.assertEqual(by_sid[6][:2], ("restore", "observation_demolished_wall"))
        self.assertIn("catapult_wall_in_flight", by_sid[6][2])

    def test_add_row_returns_false_when_deactivate_fails_to_stick(self) -> None:
        class _Loc:
            def __init__(self, n=1):
                self._n = n
            def count(self):
                return self._n
            @property
            def first(self):
                return self
            def locator(self, _sel):
                return _Loc(1)
            def select_option(self, _val):
                pass

        class _Page:
            def locator(self, _sel):
                return _Loc(1)
            def wait_for_timeout(self, _ms):
                pass
            class keyboard:
                @staticmethod
                def press(_k):
                    pass

        deact_calls = []
        always_active = ([], [{"list_id": 708, "slot_id": 113442, "x": -80, "y": 73, "active": True}])
        with patch("travian.automations.dead_farm._dismiss_open_dialogs"), \
             patch("travian.modules.farm_list._ensure_farm_list_expanded"), \
             patch("travian.modules.farm_list._farm_list_wrapper", return_value=_Loc(1)), \
             patch("travian.modules.patrol._click_locator", return_value=True), \
             patch("travian.modules.patrol._set_input"), \
             patch("travian.modules.farm_disposition._read_lists", return_value=always_active), \
             patch("travian.modules.farm_list.deactivate_slot", side_effect=lambda *a: (deact_calls.append(a), False)[1]):
            import inspect
            from travian.modules.farm_manager import role
            with role("manager"):
                ok = inspect.unwrap(fd._add_row)(_Page(), 708, -80, 73, {"t5": 2})
        self.assertFalse(ok)
        self.assertEqual(len(deact_calls), 2)

    def test_manual_optimizer_does_not_reopen_row_still_in_observation(self) -> None:
        lists = [
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
            {"id": 2261, "name": "觀察", "village_id": 18059, "village": "07-1C"},
        ]
        slots = [
            {"list_id": 2056, "slot_id": 100473, "x": 34, "y": 83, "target_id": 16998,
             "target_type": "0", "target_name": "Natars 34|83",
             "active": False, "running": 0, "icon": "1", "last_raid_haul": 120,
             "troops": {"t4": 2}, "distance": 10.0},
            {"list_id": 2261, "slot_id": 113437, "x": 34, "y": 83, "target_id": 16998,
             "target_type": "0", "target_name": "Natars 34|83",
             "active": False, "running": 0, "icon": "1", "last_raid_haul": 120,
             "troops": {"t4": 2}, "distance": 10.0},
        ]
        plan = build_manual_optimization_plan(
            lists,
            slots,
            village_tribes={18059: 3},
            village_surplus_budgets={18059: {"t4": 100}},
            snapshot_by_coord={(34, 83): {"village_id": 16998, "player_id": 1, "player_name": "Natars", "population": 155}},
            target_by_coord={(34, 83): {"village_id": 16998, "has_defenders": 0, "wall_level": 1, "residence_level": 0}},
        )
        opened = [(a.list_id, a.x, a.y) for a in plan.actions if a.action == "activate"]
        self.assertEqual(opened, [])

    def test_sword_lock_7day_cooldown_prevents_daily_repeat_defense_scout(self) -> None:
        base = 1_798_200_000.0
        # Seed a yellow-sword target with complete defense + resource intel whose DB next_scout_after
        # was mistakenly set to only +24h (matching live 26|88, 4|29, -94|56, -82|69).
        self._seed(
            16913, 26, 88,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason="raid_yellow_sword",
            has_defenders=0,
            wall_level=1, residence_level=8, palace_level=0, command_center_level=0,
            resources_json=json.dumps({"wood": 700, "clay": 700, "iron": 700, "crop": 700, "total": 2800}),
            last_scout_at=base,
            next_scout_after=base + 24.0 * 3600.0,
        )
        # 30h later (would have triggered under old 24h cooldown): must NOT re-scout.
        self.assertEqual(plan_next_scouts(self.store, SERVER, now=base + 30.0 * 3600.0), [])
        # After full 168h cooldown: eligible again.
        acts = plan_next_scouts(self.store, SERVER, now=base + SWORD_LOCK_RESCOUT_COOLDOWN_HOURS * 3600.0 + 1.0)
        self.assertEqual([(a.x, a.y, a.mode) for a in acts], [(26, 88, SCOUT_MODE_DEFENSE)])

    def test_sword_lock_without_resources_still_scouts_on_normal_cooldown(self) -> None:
        base = 1_798_200_000.0
        self._seed(
            16914, 27, 88,
            state=STATE_SCOUT_FAILED_INACTIVE,
            fail_reason="raid_yellow_sword",
            has_defenders=1,
            wall_level=None, residence_level=None,
            resources_json=None,
            last_scout_at=base,
            next_scout_after=base + 24.0 * 3600.0,
        )
        acts = plan_next_scouts(self.store, SERVER, now=base + 25.0 * 3600.0)
        self.assertEqual([(a.x, a.y, a.mode) for a in acts], [(27, 88, SCOUT_MODE_DEFENSE)])


if __name__ == "__main__":
    unittest.main()
