import unittest
from unittest.mock import patch

from travian import store
from travian.modules import farm_list as fl
from travian.modules import farm_list_ui as ui
from travian.modules import farm_rules as rules
from travian.modules import farm_send as fs
from travian.modules import patrol
from travian.modules import troop_snapshot as ts_mod
from tests.test_farm_round import DynamicOasisClearing, FakePage, NOW, row


class TestPhase2SingleOwnerSendLane(unittest.TestCase):
    def setUp(self):
        self.mem = {
            "automations": {
                "farm_list": {
                    "enabled": True,
                    "rules": {},
                    "send_notes": {},
                    "last_sent": {},
                    "patrol": {"villages": {"17314": {"name": "08", "tribe": 2}}},
                }
            },
            "params": {"dead_farm": {"world_speed": 1.0}},
        }
        self._orig_load = store.load
        self._orig_update = store.update
        store.load = lambda: self.mem
        store.update = lambda fn: fn(self.mem)

    def tearDown(self):
        store.load = self._orig_load
        store.update = self._orig_update

    def test_send_lane_has_no_row_toggle_helpers(self):
        self.assertFalse(hasattr(fs, "sync_start_all_holds"))
        self.assertFalse(hasattr(fs, "_close_bad_sword_oasis_rows"))
        self.assertFalse(hasattr(fs, "_guard_fragile_oasis_rows"))

    def test_start_all_presses_as_is_with_clear_grace_rows_staying_open(self):
        now = NOW
        lists = [
            {"id": 483, "name": "oasis-1", "village_id": 17314, "village": "08", "sort_index": 1},
            {"id": 2011, "name": "11 mins timer", "village_id": 17314, "village": "08", "sort_index": 2},
        ]
        rows = [
            {
                "list_id": 483, "slot_id": "101", "x": -140, "y": 153, "distance": 1.0,
                "active": True, "is_oasis": True, "icon": "1", "raid_at": str(int(now - 600)),
                "troops": {"t1": 1, "t6": 1},
            },
            {
                "list_id": 2011, "slot_id": "201", "x": 160, "y": 125, "distance": 2.2,
                "active": True, "is_oasis": False, "target_name": "Target", "icon": "1",
                "raid_at": str(int(now - 600)), "troops": {"t4": 5},
            },
        ]
        # Row 483:-140:153 is in active clear-grace (waiting) and must STAY OPEN.
        self.mem["automations"]["farm_list"]["rules"] = {
            "grace": {
                "483:-140:153": {"sent_at": now - 120, "arrive": now + 600, "pending": False},
            },
            "row_sent": {
                "483:-140:153": now - 700,
                "2011:160:125": now - 700,
            },
            "planner_custom_key": {"483:-140:153": {"hold": "test"}},
            "start_all_holds": {"483:-140:153": {"list_id": "483", "slot_id": "101"}},
        }
        toggled = []
        start_all_calls = []

        class _Loc:
            def count(self):
                return 1

        class _Page:
            def on(self, *a, **kw):
                return None

            def locator(self, sel):
                return _Loc()

            def wait_for_timeout(self, ms):
                return None

        def fake_start_all(page):
            start_all_calls.append(True)
            return {
                "ok": True,
                "lists_sent": 2,
                "total_raids": 1,
                "elapsed_s": 0.4,
                "per_list": {
                    "483": {"arrivals": {"101": None}, "error_samples": ["村莊裡沒有足夠的軍隊。"]},
                    "2011": {"arrivals": {"201": int(now + 300)}, "error_samples": []},
                },
            }

        lane = fs.SendLane(clock=lambda: now)
        with (
            patch.object(fl, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(fl, "list_farm_lists", lambda page: list(lists)),
            patch.object(fl, "fill_missing_rows", lambda page, ls, sl: sl),
            patch.object(patrol, "red_sword_slots", lambda page: [dict(r) for r in rows]),
            patch.object(fl, "activate_slot", lambda page, lid, sid: toggled.append(("on", lid, sid)) or True),
            patch.object(fl, "deactivate_slot", lambda page, lid, sid: toggled.append(("off", lid, sid)) or "closed"),
            patch.object(ui, "click_start_all_farm_lists_ui", fake_start_all),
        ):
            fs.send_round(_Page(), lane, notify=lambda m: None, clock=lambda: now)

        self.assertEqual(start_all_calls, [True])
        self.assertEqual(toggled, [])
        saved = self.mem["automations"]["farm_list"]["rules"]
        # Planner state keys preserved; obsolete start_all_holds removed; refusals not written as refused_rows.
        self.assertEqual(saved["planner_custom_key"], {"483:-140:153": {"hold": "test"}})
        self.assertNotIn("start_all_holds", saved)
        self.assertFalse(saved.get("refused_rows"))

    def test_normalize_and_save_rules_always_persist_planner_keys(self):
        raw = {"brand_new_planner_key": {"a": 1}, "start_all_holds": {"stale": 1}}
        norm = rules.normalize_rules(raw)
        self.assertEqual(norm["brand_new_planner_key"], {"a": 1})
        self.assertNotIn("start_all_holds", norm)
        self.assertIn("fragile_checked_at", norm)

        norm["another_new_key"] = {"x": 42}
        with patch.object(fl, "update", lambda fn: fn(self.mem)):
            fl._save_rules(norm)
        saved = self.mem["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["brand_new_planner_key"], {"a": 1})
        self.assertEqual(saved["another_new_key"], {"x": 42})
        self.assertNotIn("start_all_holds", saved)


class TestPhase2ClearWaveUnifiedSnapshot(unittest.TestCase):
    def test_demand_reserve_uses_unified_snapshot_not_instantaneous_home(self):
        # Village owns 28,000 t1 (unified snapshot) with only 250 t1 currently at home while
        # 27,750 are in transit. Burst is 200 t1. Must NOT fail demand_reserve!
        rows = [
            {"list_id": 483, "x": i, "y": 1, "active": True, "troops": {"t1": 2, "t6": 1}, "distance": 10.0}
            for i in range(85)
        ]
        demand = rules.clear_demand(2, rows, [], 2 * 1800)
        demand["total"] = {"t1": 28000, "t6": 2500}
        demand["oasis_budget"] = {"t1": 25000, "t6": 2200}
        demand["clearing_out"] = {}
        wave = rules.clear_wave(
            2, {"t1": 1, "t6": 1}, {"t1": 250, "t6": 50}, ["t6"], count=200, demand=demand
        )
        self.assertNotIn("skip", wave)
        self.assertEqual(wave["units"], {"t1": 200})

    def test_in_transit_defers_instead_of_short_clear_when_snapshot_has_troops(self):
        rows = [
            {"list_id": 483, "x": i, "y": 1, "active": True, "troops": {"t1": 1, "t6": 1}, "distance": 5.0}
            for i in range(10)
        ]
        demand = rules.clear_demand(2, rows, [], 1200)
        demand["total"] = {"t1": 28000, "t6": 2500}
        demand["oasis_budget"] = {"t1": 25000, "t6": 2200}
        demand["clearing_out"] = {}
        # Only 30 t1 at home right now, but 25,000 in oasis_budget -> in_transit defer!
        wave = rules.clear_wave(
            2, {"t1": 1, "t6": 1}, {"t1": 30, "t6": 50}, ["t6"], count=200, demand=demand
        )
        self.assertEqual(wave["skip"], "in_transit")
        self.assertEqual(wave["have"], 30)
        self.assertEqual(wave["need"], 200)
        self.assertEqual(wave["total"], 25000)

    def test_true_short_clear_when_snapshot_itself_lacks_troops(self):
        rows = [{"list_id": 483, "x": 1, "y": 1, "active": True, "troops": {"t1": 1, "t6": 1}, "distance": 5.0}]
        demand = rules.clear_demand(2, rows, [], 1200)
        demand["oasis_budget"] = {"t1": 50, "t6": 100}
        demand["clearing_out"] = {}
        wave = rules.clear_wave(
            2, {"t1": 1, "t6": 1}, {"t1": 30, "t6": 50}, ["t6"], count=200, demand=demand
        )
        self.assertEqual(wave["skip"], "short_clear")


class TestPhase2DirectReopenAndInTransitDefer(DynamicOasisClearing):
    def test_direct_reopen_empty_green_closest_first_without_clear_wave(self):
        # 3 closed green empty oases + 1 closed red empty oasis + 1 closed green oasis with animals.
        # Only the 3 closed green empty oases reopen directly (no clear wave, no single send);
        # the red row and the row with real animals still go through clearing.
        self.lists = [{"id": 483, "name": "oasis-1", "village_id": 500, "order": 0}]
        self.slots = [
            row(483, 10, 0, active=False, icon="1", distance=1.0),
            row(483, 11, 1, active=False, icon="1", distance=3.0),
            row(483, 12, 2, active=False, icon="3", distance=4.0),  # red -> must clear
            row(483, 13, 3, active=False, icon="1", distance=5.0),  # has animals -> must clear
            row(483, 14, 4, active=False, icon="1", distance=6.0),
        ]
        self.oasis_by_xy = {
            (10, 0): {"status": "ok", "animals": {}, "oasis_type": "wood_crop"},
            (11, 0): {"status": "ok", "animals": {}, "oasis_type": "crop"},
            (12, 0): {"status": "ok", "animals": {}, "oasis_type": "wood"},
            (13, 0): {"status": "ok", "animals": {"rat": 5}, "oasis_type": "clay"},
            (14, 0): {"status": "ok", "animals": {}, "oasis_type": "iron"},
        }
        self.home = {"t4": 2000, "t5": 500, "t6": 500}
        self.run_round()

        cleared_xs = [x for x, _ in self.calls["clear"]]
        # Empty green rows (10, 11, 14) were NOT cleared despite travel respawn buffer!
        self.assertEqual(sorted(cleared_xs), [12, 13])
        # Direct reopened rows are activated in closest-first order and do not enter grace or single-send.
        self.assertIn("s48310", self.calls["open"])
        self.assertIn("s48311", self.calls["open"])
        self.assertIn("s48314", self.calls["open"])
        self.assertLess(self.calls["open"].index("s48310"), self.calls["open"].index("s48311"))
        self.assertLess(self.calls["open"].index("s48311"), self.calls["open"].index("s48314"))
        self.assertNotIn("483:10:0", self.saved_state.get("grace") or {})
        self.assertNotIn("483:11:0", self.saved_state.get("grace") or {})
        self.assertNotIn("483:14:0", self.saved_state.get("grace") or {})

    def test_in_transit_defers_without_alert_or_floor_short(self):
        self.slots = [
            row(2, 10, 0, active=True, icon="1", distance=2.0),
            row(2, 11, 1, active=False, icon="1", distance=3.0),
        ]
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 10}},
        }
        # Snapshot has 5000 t4 total, but instantaneous home on rally point is only 5 t4 (in transit).
        self.home = {"t4": 5, "t5": 300, "t6": 300}
        self.troop_snapshot_override = ts_mod.TroopSnapshot(
            total={500: {"t4": 5000, "t5": 500, "t6": 500}},
            home={500: {"t4": 5, "t5": 300, "t6": 300}},
            tribes={500: 7},
        )
        self.honest_clear()
        res = self.run_round()
        self.assertEqual(self.calls["clear"][0][1]["skip"], "in_transit")
        self.assertNotIn("s211", self.calls["open"])
        self.assertEqual(self.saved_state["open_pending"]["500"], 1)
        self.assertNotIn("清兵兵力不足", res["alert_text"])


if __name__ == "__main__":
    unittest.main()
