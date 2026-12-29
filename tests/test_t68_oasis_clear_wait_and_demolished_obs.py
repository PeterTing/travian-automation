"""Regression tests for T-68: oasis clear-wait safety and demolished targets leaving observation."""

from __future__ import annotations
from tests.admission_helpers import with_natars_allowed

import tempfile
import time
import unittest
from pathlib import Path

from tests.test_farm_round import FakePage, NOW, RoundCase, row
from travian.modules import farm_disposition as fd
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.observation_scout import OBS_CRANNY, is_demolished_zero_defense

SERVER = "https://rog.x1.asia.travian.com"


class FakeGotoPage(FakePage):
    def goto(self, *_a, **_k):
        return None


class TeutonBrickIronFollowWaitTests(RoundCase):
    """Mirrors live 11-Teuton-2C brick-iron 75|67 (t1 clear + t1+t6 raid, equal speed)."""

    home = {"t1": 500, "t6": 100}

    def setUp(self):
        self.slots = [
            row(2, 74, 0, y=66, active=True, icon="1", raid_at=NOW - 300, distance=6.3, troops={"t1": 1, "t6": 1}),
            row(2, 75, 1, y=67, active=True, icon="3", raid_at=NOW - 60, distance=6.3, troops={"t1": 1, "t6": 1}),
        ]
        super().setUp()
        module.learn_village = lambda page, village_id: {"tribe": 2, "player": {"villages": {}}}
        module.read_player = lambda page: {"villages": {"500": {"name": "11-Teuton-2C", "tribe": 2}}, "account": 2}
        module.read_oasis_animals = lambda page, x, y: {"status": "ok", "animals": {"elephant": 1}, "oasis_type": "iron_crop"}
        self.patrol = {"enabled": True, "count": 152, "villages": {"500": {"name": "11-Teuton-2C", "tribe": 2}}}

        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": 3253.0, "tribe": 2}
            decision = decide(2, dict(self.home))
            self.calls["clear"].append((x, decision))
            return {
                "ok": True,
                "tribe": 2,
                "units": decision.get("units") or {},
                "decision": decision,
                "player": {"villages": {}},
                "duration": 3253.0,
            }

        module.send_clear_wave = clear

    def test_equal_speed_red_oasis_waits_for_clear_wave_before_follow_up(self):
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules={}, now=NOW, startup=False, lane=self.lane)
        key = rules.row_key(self.slots[1])
        # Must send clearing wave, close row in clearing_wait, and NOT fire immediate t1+t6 follow-up!
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.calls["close"], ["s275"])
        self.assertEqual(self.saved_state["closed"][key]["reason"], "clearing_wait")
        self.assertIn(key, self.saved_state["follow_after"])
        self.assertTrue(self.saved_state["follow_after"][key].get("reactivate"))
        self.assertGreater(self.saved_state["follow_after"][key]["not_before"], time.time() + 3200)

    def test_closed_sword_red_oasis_also_waits_and_aborts_if_elephant_survives(self):
        self.slots[1]["active"] = False
        key = rules.row_key(self.slots[1])
        init_state = {"closed": {key: {"reason": "sword", "at": NOW - 120, "color": "red"}}}
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=init_state, now=NOW, startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(self.calls["single"], [])
        self.assertIn(key, self.saved_state["follow_after"])

        # Advance past landing; surviving elephant aborts follow-up instead of sending 1+1 to die.
        after_state = dict(self.saved_state)
        after_state["follow_after"] = {key: dict(self.saved_state["follow_after"][key], not_before=time.time() - 5)}
        after_state["clearing_waves"] = {
            wk: dict(wv, sent_at=float(wv["sent_at"]) - 3400, return_at=float(wv["return_at"]) - 3400)
            for wk, wv in (self.saved_state.get("clearing_waves") or {}).items()
        }
        self.calls = {k: ([] if isinstance(v, list) else 0) for k, v in self.calls.items()}
        module.read_oasis_animals = lambda page, x, y: {"status": "ok", "animals": {"elephant": 1}}
        module.start_due_farm_lists(FakeGotoPage(), last_sent={}, patrol=self.patrol, rules=after_state, now=NOW + 3400, startup=False, lane=self.lane)
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.calls["open"], [])
        # Aborted follow-up immediately re-cleared the surviving elephant and stayed closed in clearing_wait.
        self.assertEqual(len(self.calls["clear"]), 1)
        self.assertEqual(self.saved_state["closed"][key]["reason"], "clearing_wait")
        self.assertIn(key, self.saved_state["follow_after"])

    def test_after_clear_lands_empty_follow_up_reactivates_and_sends_single(self):
        self.slots[1]["active"] = False
        key = rules.row_key(self.slots[1])
        init_state = {"closed": {key: {"reason": "sword", "at": NOW - 120, "color": "red"}}}
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=init_state, now=NOW, startup=False, lane=self.lane)
        after_state = dict(self.saved_state)
        after_state["follow_after"] = {key: dict(self.saved_state["follow_after"][key], not_before=time.time() - 5)}
        after_state["clearing_waves"] = {
            wk: dict(wv, sent_at=float(wv["sent_at"]) - 3400, return_at=float(wv["return_at"]) - 3400)
            for wk, wv in (self.saved_state.get("clearing_waves") or {}).items()
        }
        self.calls = {k: ([] if isinstance(v, list) else 0) for k, v in self.calls.items()}
        module.read_oasis_animals = lambda page, x, y: {"status": "ok", "animals": {}}
        module.start_due_farm_lists(FakeGotoPage(), last_sent={}, patrol=self.patrol, rules=after_state, now=NOW + 3400, startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], ["s275"])
        self.assertEqual(self.calls["single"], [])
        self.assertTrue(self.saved_state["grace"][key].get("pending"))


class DemolishedTargetsNeverReturnToObservationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "dead_farms.sqlite3"
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed(self, vid, x, y, **kw):
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets (server, village_id, x, y, village_name, player_id, "
                "player_name, state, farm_list_name, slot_active, wall_level, residence_level, "
                "palace_level, command_center_level, has_defenders, fail_reason, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 'Natars', ?, 'auto-dead-failed', 0, ?, ?, ?, ?, ?, ?, ?)",
                (
                    SERVER, vid, x, y, f"Natars {x}|{y}",
                    kw.get("state", "scout_failed_inactive"),
                    kw.get("wall_level"), kw.get("residence_level"),
                    kw.get("palace_level"), kw.get("command_center_level"),
                    kw.get("has_defenders", 0), kw.get("fail_reason", ""), 1000.0,
                ),
            )

    def test_load_context_loads_wall_level_and_helper_checks_levels(self):
        self._seed(16498, 125, 103, wall_level=0, residence_level=0, palace_level=0, command_center_level=0)
        self._seed(17061, 40, 98, wall_level=0, residence_level=0, palace_level=None, command_center_level=None)
        self._seed(20001, 10, 10, wall_level=1, residence_level=0, palace_level=0, command_center_level=0)
        self._seed(20002, 11, 11, wall_level=None, residence_level=0, palace_level=0, command_center_level=0)
        self._seed(20003, 12, 12, wall_level=0, residence_level=0, palace_level=0, command_center_level=0, has_defenders=1)
        ctx = fd.load_context(self.db_path, SERVER)
        self.assertEqual(ctx["targets"][16498]["wall_level"], 0)
        self.assertTrue(is_demolished_zero_defense(ctx["targets"][16498]))
        self.assertTrue(is_demolished_zero_defense(ctx["targets"][17061]))
        self.assertFalse(is_demolished_zero_defense(ctx["targets"][20001]))
        self.assertFalse(is_demolished_zero_defense(ctx["targets"][20002]))
        self.assertFalse(is_demolished_zero_defense(ctx["targets"][20003]))

    @with_natars_allowed
    def test_demolished_zero_haul_target_leaves_observation_and_does_not_bounce_back(self):
        self._seed(16498, 125, 103, wall_level=0, residence_level=0, palace_level=0, command_center_level=0,
                   fail_reason="zero_haul_cranny:1798339246")
        self._seed(17061, 40, 98, wall_level=0, residence_level=0, palace_level=None, command_center_level=None,
                   fail_reason="zero_haul_cranny:1798328975")
        self._seed(30001, 96, 126, wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
                   fail_reason=f"{OBS_CRANNY}:1798191042")
        self._seed(30002, 19, 41, wall_level=1, residence_level=0, palace_level=0, command_center_level=0,
                   fail_reason="zero_haul_cranny:1798319989")

        lists = [
            {"id": 2263, "name": "觀察", "village_id": 16572, "village": "10-Roman-3C"},
            {"id": 1743, "name": "dead", "village_id": 16572, "village": "10-Roman-3C"},
            {"id": 2261, "name": "觀察", "village_id": 18059, "village": "07-1C"},
            {"id": 2056, "name": "dead-tt", "village_id": 18059, "village": "07-1C"},
            {"id": 2260, "name": "觀察", "village_id": 18268, "village": "02"},
        ]
        slots = [
            {"list_id": 2263, "slot_id": 1, "x": 125, "y": 103, "target_id": 16498, "target_type": "0",
             "target_name": "Natars 125|103", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t5": 1}},
            {"list_id": 1743, "slot_id": 2, "x": 125, "y": 103, "target_id": 16498, "target_type": "0",
             "target_name": "Natars 125|103", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t5": 1}},
            {"list_id": 2261, "slot_id": 3, "x": 40, "y": 98, "target_id": 17061, "target_type": "0",
             "target_name": "Natars 40|98", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t2": 2}},
            {"list_id": 2056, "slot_id": 4, "x": 40, "y": 98, "target_id": 17061, "target_type": "0",
             "target_name": "Natars 40|98", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t2": 2}},
            {"list_id": 2260, "slot_id": 5, "x": 96, "y": 126, "target_id": 30001, "target_type": "0",
             "target_name": "Natars 96|126", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t4": 1}},
            {"list_id": 1743, "slot_id": 6, "x": 19, "y": 41, "target_id": 30002, "target_type": "0",
             "target_name": "Natars 19|41", "active": False, "running": 0, "icon": "1", "last_raid_haul": 0, "troops": {"t5": 1}},
        ]
        ctx = fd.load_context(self.db_path, SERVER)
        decs = fd.classify_rows(lists, slots, {}, {}, ctx, self.db_path, SERVER)
        by_sid = {d["slot_id"]: (d["disposition"], d["reason"]) for d in decs}
        self.assertEqual(by_sid[1], ("restore", "observation_demolished_leave"))
        self.assertEqual(by_sid[2], ("special", "demolished_zero_haul_cooldown"))
        self.assertEqual(by_sid[3], ("restore", "observation_demolished_leave"))
        self.assertEqual(by_sid[4], ("special", "demolished_zero_haul_cooldown"))
        self.assertEqual(by_sid[5], ("move_cranny", "cranny_gt_warehouse_hold"))
        # Residence already demolished (r=0, w=1): stays on formal list awaiting wall handling, never enters observation.
        self.assertEqual(by_sid[6], ("special", "demolished_wall_pending"))


if __name__ == "__main__":
    unittest.main()
