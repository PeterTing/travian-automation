"""Regression tests reproducing the 5 live T-88 root causes with real live snapshots."""

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_scout import (
    ParsedScoutReport,
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_RES_QUEUED,
    STATE_SCOUTED_READY,
    apply_scout_report,
)
from travian.modules.farm_list import plan_clear_queue_batches, REOPEN_BATCH_SIZE
from travian.modules.farm_manager import (
    MAX_PLANNED_CLEARS_PER_VILLAGE,
    MAX_UPSIZES_PER_PASS,
    plan_unit_conversions_for_shortage,
    row_steady_demand,
    select_upsize_candidates,
)


class T88RootCauseTests(unittest.TestCase):
    def test_issue2_roman_16572_converts_scarce_t3_to_abundant_t5(self):
        # Live snapshot 2026-12-31 09:38: 10-Roman-3C (16572, tribe=1) has t3=105, t5=8818.
        # #1743 has 9 t3 rows (782 t3 total); #2234 has 5 t3 rows (451 t3) + 8 t5 rows (232 t5).
        rows_1743 = [
            {"list_id": "1743", "slot_id": i, "x": 100 + i, "y": 100, "distance": 25.0, "active": False, "troops": {"t3": n}}
            for i, n in enumerate([4, 112, 108, 169, 4, 104, 6, 155, 120], start=1)
        ]
        rows_2234 = [
            {"list_id": "2234", "slot_id": 101, "x": 118, "y": 103, "distance": 30.0, "active": False, "troops": {"t3": 17}},
            {"list_id": "2234", "slot_id": 102, "x": -4, "y": -8, "distance": 40.0, "active": False, "troops": {"t3": 2}},
            {"list_id": "2234", "slot_id": 103, "x": -9, "y": -23, "distance": 45.0, "active": False, "troops": {"t3": 288}},
            {"list_id": "2234", "slot_id": 104, "x": 4, "y": -40, "distance": 50.0, "active": False, "troops": {"t3": 142}},
            {"list_id": "2234", "slot_id": 105, "x": -43, "y": -18, "distance": 55.0, "active": False, "troops": {"t3": 2}},
            {"list_id": "2234", "slot_id": 106, "x": 112, "y": 106, "distance": 20.0, "active": False, "troops": {"t5": 32}},
            {"list_id": "2234", "slot_id": 107, "x": 108, "y": 112, "distance": 22.0, "active": False, "troops": {"t5": 64}},
            {"list_id": "2234", "slot_id": 108, "x": 110, "y": 97, "distance": 22.0, "active": False, "troops": {"t5": 64}},
            {"list_id": "2234", "slot_id": 109, "x": 110, "y": 100, "distance": 22.0, "active": False, "troops": {"t5": 32}},
            {"list_id": "2234", "slot_id": 110, "x": 139, "y": -70, "distance": 45.0, "active": False, "troops": {"t5": 32}},
            {"list_id": "2234", "slot_id": 111, "x": 111, "y": 110, "distance": 22.0, "active": False, "troops": {"t5": 4}},
            {"list_id": "2234", "slot_id": 112, "x": 95, "y": 115, "distance": 25.0, "active": False, "troops": {"t5": 2}},
            {"list_id": "2234", "slot_id": 113, "x": 87, "y": 100, "distance": 25.0, "active": False, "troops": {"t5": 2}},
        ]

        def demand(sl):
            return row_steady_demand(sl, 1, gap_seconds=660.0, world_speed=1.0)

        # With steady-state cap 8818 t5, #1743 converts (9 rows, ~7860 steady t5) and #2234 stays closed (respects budget)
        edits1, conv1 = plan_unit_conversions_for_shortage(
            tribe=1,
            closed_list_ids=["1743", "2234"],
            rows_by_list={"1743": rows_1743, "2234": rows_2234},
            remaining_round={"t3": 105, "t5": 8818},
            remaining_steady={"t3": 105, "t5": 8818},
            steady_demand_fn=demand,
            max_rows=16,
        )
        self.assertEqual(conv1, ["1743"])
        self.assertEqual(len(edits1), 9)

        # With larger steady-state t5 budget (e.g. 25000 total), BOTH #1743 and #2234 convert cleanly
        edits2, conv2 = plan_unit_conversions_for_shortage(
            tribe=1,
            closed_list_ids=["1743", "2234"],
            rows_by_list={"1743": rows_1743, "2234": rows_2234},
            remaining_round={"t3": 105, "t5": 8818},
            remaining_steady={"t3": 105, "t5": 25000},
            steady_demand_fn=demand,
            max_rows=16,
        )
        self.assertEqual(conv2, ["1743", "2234"])
        self.assertEqual(len(edits2), 14)  # 9 from #1743 + 5 from #2234
        by_sid = {sl["slot_id"]: new_t for _, sl, new_t in edits2}
        # 288 t3 (carry 50) -> 144 t5 (carry 100); 169 t3 -> 85 t5; 2 t3 -> 1 t5 (t5 attack=120 >= 60)
        self.assertEqual(by_sid[103], {"t5": 144})
        self.assertEqual(by_sid[4], {"t5": 85})
        self.assertEqual(by_sid[102], {"t5": 1})
        for _, _, nt in edits2:
            self.assertNotIn("t4", nt)

    def test_issue3_full_bag_upsize_prioritizes_highest_booty_rows(self):
        # Live snapshot: 02 #2241 has -68|-103 (t2=129, bootyMax=5805) and -139|-61 (t4=72, bootyMax=5400)
        # alongside 24 tiny t4=2 (bootyMax=150) full-bag rows. High-loot rows must be picked first.
        slots = [
            {
                "list_id": "2241", "slot_id": i, "x": i, "y": 0, "active": True,
                "troops": {"t4": 2}, "last_raid_haul": 150, "last_raid_booty_max": 150,
            }
            for i in range(1, 25)
        ]
        slots.append({
            "list_id": "2241", "slot_id": 901, "x": -68, "y": -103, "active": True,
            "troops": {"t2": 129}, "last_raid_haul": 5805, "last_raid_booty_max": 5805,
        })
        slots.append({
            "list_id": "2241", "slot_id": 902, "x": -139, "y": -61, "active": True,
            "troops": {"t4": 72}, "last_raid_haul": 5400, "last_raid_booty_max": 5400,
        })
        picked = select_upsize_candidates(
            slots,
            {"2241": "farm"},
            lambda lid: 18268,
            lambda sl: False,
            limit=5,
        )
        self.assertEqual([s["slot_id"] for s in picked[:2]], [901, 902])
        self.assertGreaterEqual(MAX_UPSIZES_PER_PASS, 24)

    def test_issue4_clear_queue_batch_size_and_planned_cap(self):
        self.assertEqual(MAX_PLANNED_CLEARS_PER_VILLAGE, 6)
        self.assertEqual(REOPEN_BATCH_SIZE, 5)
        lists = [{"id": "707", "village_id": 17314}, {"id": "1398", "village_id": 18818}]
        by_list = {
            "707": [{"list_id": "707", "x": i, "y": 0, "distance": float(i)} for i in range(1, 8)],
            "1398": [{"list_id": "1398", "x": i, "y": 1, "distance": float(i)} for i in range(1, 8)],
        }
        queue = {
            f"{lid}:{s['x']}:{s['y']}": {"list_id": lid, "queued_at": 1000.0 + s["x"], "was_active": True}
            for lid, rows in by_list.items()
            for s in rows
        }
        batches = plan_clear_queue_batches(lists, by_list, queue, batch_size=REOPEN_BATCH_SIZE)
        self.assertEqual(len(batches[0][1]), 5)
        self.assertEqual(len(batches[1][1]), 5)

    def test_issue5_defense_rescout_with_prior_resources_advances_to_ready(self):
        # Live snapshot: 7|-33 had a resource report 30h ago (> 24h cooldown, < 7d) and was
        # defense-rescouted for catapult freshness. It must advance to scouted_ready, not scout_res_queued.
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            server = "https://rog.x1.asia.travian.com"
            now = 1798680000.0
            res_ts = now - 30 * 3600.0  # 30 hours ago
            with store._connect() as conn:
                conn.execute(
                    """INSERT INTO dead_farm_targets
                       (server, village_id, x, y, tribe_id, village_name, player_id, player_name,
                        alliance_id, alliance_name, population, inactive_days, state, resources_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        server, 17894, 7, -33, 1, "tgt", 500, "deadp", 0, "", 100, 10,
                        STATE_SCOUT_DEF_QUEUED,
                        json.dumps({"wood": 900, "clay": 900, "iron": 900, "crop": 874, "total": 3574}),
                        res_ts,
                    ),
                )
                conn.execute(
                    """INSERT INTO dead_farm_targets
                       (server, village_id, x, y, tribe_id, village_name, player_id, player_name,
                        alliance_id, alliance_name, population, inactive_days, state, resources_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        server, 99999, 50, 50, 1, "new", 501, "deadp2", 0, "", 100, 10,
                        STATE_SCOUT_DEF_QUEUED, None, now,
                    ),
                )
                conn.commit()
            store.record_scout_report(
                server=server, village_id=17894, report_id="r_res_old",
                scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
                has_defenders=False, defenders={}, wall_level=None,
                residence_level=None, palace_level=None, command_center_level=None,
                wood=900, clay=900, iron=900, crop=874, total_resources=3574,
                created_at=res_ts,
            )
            def_report = ParsedScoutReport(
                scout_type=SCOUT_MODE_DEFENSE, scout_sent=1, scout_lost=0,
                has_defenders=False, defender_unknown=False, defenders={},
                wall_level=2, residence_level=0, palace_level=0, command_center_level=0,
                wood=None, clay=None, iron=None, crop=None, total_resources=None,
                cranny_level=None,
            )
            tr = apply_scout_report(
                store, server, village_id=17894, report=def_report, rescout_cooldown_hours=24.0, now=now,
            )
            self.assertEqual(tr.new_state, STATE_SCOUTED_READY)

            tr2 = apply_scout_report(
                store, server, village_id=99999, report=def_report, rescout_cooldown_hours=24.0, now=now,
            )
            self.assertEqual(tr2.new_state, STATE_SCOUT_RES_QUEUED)


    def test_regression1_clear_job_no_shadowed_patrol_dict_attr(self):
        # Regression: farm_list.py had local dict 'patrol' shadowing module patrol,
        # causing AttributeError: 'dict' object has no attribute 'sword_color' in oasis_clear.
        fl_src = Path("travian/modules/farm_list.py").read_text()
        self.assertNotIn("patrol.sword_color(", fl_src)
        from travian.modules.patrol import sword_color
        self.assertEqual(sword_color(1), "green")
        self.assertEqual(sword_color(2), "yellow")
        self.assertEqual(sword_color(3), "red")

    def test_regression2_park_unready_blocks_yellow_sword_and_locked_player(self):
        # Regression: 08 #2238 reopened -148|-77 (gruchiyama, fail_reason=raid_yellow_sword,
        # state=scout_failed_inactive) and sent raids again. _park_unready_rows must park
        # yellow/red sword rows, scout_failed_inactive rows, and locked players BEFORE opening.
        from unittest.mock import patch
        from travian.modules.farm_manager import _park_unready_rows

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            server = "https://rog.x1.asia.travian.com"
            now = 1798680000.0
            with store._connect() as conn:
                conn.execute(
                    """INSERT INTO dead_farm_targets
                       (server, village_id, x, y, tribe_id, village_name, player_id, player_name,
                        alliance_id, alliance_name, population, inactive_days, state, fail_reason, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (server, 20112, -148, -77, 1, "gru", 6129, "gruchiyama", 0, "", 100, 10,
                     "scout_failed_inactive", "raid_yellow_sword", now),
                )
                conn.execute(
                    """INSERT INTO dead_farm_targets
                       (server, village_id, x, y, tribe_id, village_name, player_id, player_name,
                        alliance_id, alliance_name, population, inactive_days, state, fail_reason, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (server, 20113, -100, -50, 1, "lck", 7777, "lockedp", 0, "", 100, 10,
                     "scouted_ready", None, now),
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS player_troop_lockouts (player_id INTEGER, player_name TEXT, reason TEXT, locked_at REAL, cleared_at REAL)"
                )
                conn.execute(
                    "INSERT INTO player_troop_lockouts (player_id, player_name, reason, locked_at, cleared_at) VALUES (?, ?, ?, ?, NULL)",
                    (7777, "lockedp", "raid_yellow_sword", now),
                )
                conn.commit()

            lists = [
                {"id": "2238", "name": "auto-dead-1-10", "village_id": 17314},
                {"id": "2262", "name": "觀察", "village_id": 17314},
                {"id": "2227", "name": "auto-dead-pending", "village_id": 17314},
            ]
            rows = [
                {"list_id": "2238", "slot_id": 1, "x": -148, "y": -77, "active": False, "last_raid_icon": 2, "village_id": 17314},
                {"list_id": "2238", "slot_id": 2, "x": -100, "y": -50, "active": False, "last_raid_icon": 1, "village_id": 17314},
                {"list_id": "2238", "slot_id": 3, "x": -129, "y": -133, "active": False, "last_raid_icon": 1, "village_id": 17314},
            ]
            moved_calls = []
            def fake_move(page, from_lid, sid, to_lid):
                moved_calls.append((from_lid, sid, to_lid))
                return True, "ok"

            summary = {"moved": [], "errors": []}
            with patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", db_path):
                ok = _park_unready_rows(None, "2238", rows, lists, summary, fake_move)
            self.assertTrue(ok)
            self.assertEqual(moved_calls, [(2238, 1, 2262), (2238, 2, 2262)])
            self.assertEqual(rows[0]["list_id"], "2262")
            self.assertEqual(rows[1]["list_id"], "2262")
            self.assertEqual(rows[2]["list_id"], "2238")

    def test_regression3_admit_skips_closed_lists_no_mixed_list(self):
        # Regression: _admit_scouted_ready added 26|41 to closed #2243, creating a 1/60 mixed list.
        # When planned_decisions marks #2243 as 'close', _admit_scouted_ready must not admit into it.
        from unittest.mock import patch
        from travian.modules.farm_manager import _admit_scouted_ready

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "df.sqlite3"
            store = DeadFarmStore(db_path)
            server = "https://rog.x1.asia.travian.com"
            now = 1798680000.0
            with store._connect() as conn:
                conn.execute(
                    """INSERT INTO dead_farm_targets
                       (server, village_id, x, y, tribe_id, village_name, player_id, player_name,
                        alliance_id, alliance_name, population, inactive_days, state, wall_level,
                        residence_level, palace_level, command_center_level, has_defenders,
                        resources_json, last_scout_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?, ?)""",
                    (server, 30001, 26, 41, 1, "t", 888, "deadp", 0, "", 100, 10, "scouted_ready",
                     json.dumps({"wood": 500, "clay": 500, "iron": 500, "crop": 500, "cranny": 0, "lootable": 2000}),
                     now, now),
                )
                conn.commit()
            lists = [{"id": "2243", "name": "auto-dead-1-10", "village_id": 18256}]
            summary = {"moved": [], "errors": []}
            with patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", db_path),                  patch("travian.automations.dead_farm._add_slot_to_managed_list_ui") as mock_add:
                _admit_scouted_ready(
                    object(), lists, [], {"2243": lists[0]}, {"2243": "farm"},
                    summary, lambda *a, **k: (True, "ok"), lambda s: False,
                    planned_decisions={"2243": "close"},
                )
                mock_add.assert_not_called()

    def test_regression_active_park_deactivates_before_moving_to_holding(self):
        # Regression: moving an active row from #2278 to auto-dead-waiting#2273 left it active
        # in the holding list, causing Start all to skip (standby_active:list=2273).
        from unittest.mock import patch
        from travian.modules.farm_manager import _park_unready_rows

        events = []
        lists = [
            {"id": "2278", "name": "auto-tier-low", "village_id": 7739},
            {"id": "2273", "name": "auto-dead-waiting", "village_id": 7739},
        ]
        rows = [
            {"list_id": "2278", "slot_id": 55, "x": -130, "y": -111, "active": True, "last_raid_icon": 2, "village_id": 7739},
            {"list_id": "2278", "slot_id": 56, "x": 10, "y": 10, "active": False, "last_raid_icon": 2, "village_id": 7739},
        ]
        def fake_deact(page, lid, sid):
            events.append(("deact", lid, sid))
            return True
        def fake_move(page, from_lid, sid, to_lid):
            events.append(("move", from_lid, sid, to_lid))
            return True, "ok"

        summary = {"moved": [], "errors": []}
        ok = _park_unready_rows(
            None, "2278", rows, lists, summary, fake_move,
            active_only=True, deactivate_fn=fake_deact,
        )
        self.assertTrue(ok)
        # Only the active row (55) is touched in active_only mode, and deactivated BEFORE move
        self.assertEqual(events, [("deact", 2278, 55), ("move", 2278, 55, 2273)])
        self.assertFalse(rows[0]["active"])

    def test_1107_move_slot_via_edit_matches_xy_on_new_slot_id_and_enforces_holding_inactive(self):
        # Live bug: Travian assigns a new slot_id when moving 129|-87 from #2244 to #2230,
        # causing false row_not_found_after_move; and moving an active row to a holding list
        # must atomically guarantee inactive state before and after move.
        import json
        from unittest.mock import MagicMock, patch
        from travian.modules.farm_list_ui import move_slot_via_edit
        from travian.modules.farm_manager import role

        html_before = '<script>var x = ' + json.dumps({
            "bootstrapData": {"timestamp": 1},
            "ownPlayer": {"farmLists": [
                {"id": 2244, "name": "auto-dead-1-10", "slots": [
                    {"id": 55, "isActive": True, "target": {"x": 129, "y": -87}},
                ]},
                {"id": 2230, "name": "auto-dead-pending", "slots": []},
            ]},
        }) + ';</script>'
        # After Save, Travian moved 129|-87 into #2230 with a NEW slot_id=99999 and kept it active!
        html_after = '<script>var x = ' + json.dumps({
            "bootstrapData": {"timestamp": 2},
            "ownPlayer": {"farmLists": [
                {"id": 2244, "name": "auto-dead-1-10", "slots": []},
                {"id": 2230, "name": "auto-dead-pending", "slots": [
                    {"id": 99999, "isActive": True, "target": {"x": 129, "y": -87}},
                ]},
            ]},
        }) + ';</script>'

        page = MagicMock()
        page.content.side_effect = [html_before, html_after]
        loc = MagicMock()
        loc.count.return_value = 1
        loc.first.evaluate.return_value = "2230"
        page.locator.return_value = loc

        deact_calls = []
        def fake_deact(_p, lid, sid):
            deact_calls.append((lid, sid))
            return True

        with role("manager"), \
             patch("travian.modules.farm_list.open_farm_lists", return_value=True), \
             patch("travian.modules.farm_list._ensure_farm_list_expanded", return_value=True), \
             patch("travian.modules.farm_list.deactivate_slot", side_effect=fake_deact), \
             patch("travian.modules.farm_list_ui.dismiss_open_dialogs"), \
             patch("travian.modules.farm_list_ui.scroll_slot_into_dom"), \
             patch("travian.modules.farm_list_ui.open_slot_context_menu_and_click", return_value=(True, "")), \
             patch("travian.modules.farm_list_ui.wait_dialogs_closed"):
            ok, why = move_slot_via_edit(page, 2244, 55, 2230)

        self.assertTrue(ok, f"expected ok=True on new slot_id match by (x,y), got {why}")
        # Deactivated BEFORE move on #2244 (slot 55) AND AFTER read-back on #2230 (new slot 99999)
        self.assertEqual(deact_calls, [(2244, 55), (2230, 99999)])

    def test_1107_clear_wave_breaks_steady_cap_deadlock_when_home_has_headroom(self):
        # Live 18818 (09-3C): total t4=8806, home t4=5202, steady=9649 (need=10614 > total!),
        # burst=232. Clearing wave of 81 t4 must NOT deadlock on steady_cap when 5121 t4 stay home,
        # but MUST still skip steady_cap when physical home troops are genuinely low.
        from travian.modules.farm_rules import clear_wave

        demand = {
            "oasis_budget": {"t4": 8806},
            "steady": {"t4": 9649},
            "burst": {"t4": 232},
            "window": {"t4": 232},
            "clearing_out": {},
        }
        res_ok = clear_wave(
            7, {"t4": 2}, {"t4": 5202}, {"t4": 81}, {}, 81, demand, include_slowest=False,
        )
        self.assertNotIn("skip", res_ok, f"should send clearing wave with 5202 idle home t4, got {res_ok}")

        res_low = clear_wave(
            7, {"t4": 2}, {"t4": 300}, {"t4": 81}, {}, 81, demand, include_slowest=False,
        )
        self.assertEqual(res_low.get("skip"), "steady_cap")

    def test_1107_observation_wall_target_selects_wall_for_catapult(self):
        # Live 109|-55: state=scouted_ready, fail_reason=observation_wall_target, wall=1, res=0.
        from travian.modules.dead_farm_catapult import select_target_building

        tgt = {
            "village_id": 9964, "x": 109, "y": -55,
            "state": "scouted_ready", "fail_reason": "observation_wall_target",
            "wall_level": 1, "residence_level": 0, "palace_level": 0,
        }
        binfo = select_target_building(tgt)
        self.assertIsNotNone(binfo)
        self.assertEqual(binfo[0], "wall")
        self.assertEqual(binfo[2], 1)

    def test_1107_scout_clears_stale_observation_restarted_and_rescouts_waiting_building(self):
        # Live 112|106 (scouted_ready, wall=0, res=0, fail_reason=observation_restarted:...)
        # and #2247 Natars -101|73 (scouted_ready, wall=1, res=1, auto-dead-waiting, stale >72h scout).
        import tempfile, os, time
        from travian.modules.dead_farm_map import DeadFarmStore
        from travian.modules.dead_farm_scout import plan_next_scouts, SCOUT_MODE_DEFENSE

        with tempfile.TemporaryDirectory() as td:
            st = DeadFarmStore(os.path.join(td, "df.sqlite3"))
            now = time.time()
            with st._connect() as conn:
                conn.execute(
                    "INSERT INTO dead_farm_targets (server, village_id, x, y, state, fail_reason, farm_list_name, wall_level, residence_level, palace_level, has_defenders, last_scout_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("srv", 10003, 112, 106, "scouted_ready", "observation_restarted:1798223575", "auto-dead-probe", 0, 0, 0, 0, now - 3600, now),
                )
                conn.execute(
                    "INSERT INTO dead_farm_targets (server, village_id, x, y, state, fail_reason, farm_list_name, wall_level, residence_level, palace_level, has_defenders, last_scout_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ("srv", 10165, -101, 73, "scouted_ready", None, "auto-dead-waiting", 1, 1, 0, 0, now - 90 * 3600, now),
                )
            actions = plan_next_scouts(st, "srv", now=now)
            t_112 = st.get_target("srv", 10003)
            self.assertIsNone(t_112["fail_reason"], "stale observation_restarted must be cleared")
            def_vids = [a.village_id for a in actions if a.mode == SCOUT_MODE_DEFENSE]
            self.assertIn(10165, def_vids, "waiting target with wall=1/res=1 and >72h scout must be queued for defense scout")

if __name__ == "__main__":
    unittest.main()
