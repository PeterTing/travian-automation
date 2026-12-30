"""Tests for Policy A (efficiency-tiered whole-list toggle + atomic moves),
conquered dead-farm admission, oasis clear-before-open, and patrol invariants."""
from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from travian.config import SERVER
from travian.modules import farm_disposition as fd
from travian.modules import farm_list_ui as fl_ui
from travian.modules import farm_tier as ft
from travian.modules import patrol
from travian.modules import target_admission as ta
from travian.modules import troop_ledger as tl
from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules import dead_farm_player_pause as pp

S = str(SERVER).rstrip("/")


class TestConqueredDeadFarms(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "df.sqlite3"
        self.store = DeadFarmStore(self.db)
        pp.ensure_player_lock_schema(self.store)
        self.cfg = {"params": {"dead_farm": {"enabled": True, "inactive_days": 3}}}
        self.patches = [
            mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", self.db),
            mock.patch("travian.store.load", side_effect=lambda: copy.deepcopy(self.cfg)),
        ]
        for p in self.patches:
            p.start()
        ta.invalidate()

    def tearDown(self):
        ta.invalidate()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _insert_snap(self, date: str, rows: list[tuple]):
        with self.store._connect() as c:
            c.execute(
                "INSERT OR IGNORE INTO map_snapshots(server,snapshot_date,sha256,village_count,fetched_at) VALUES (?,?,?,?,?)",
                (S, date, f"sha-{date}", len(rows), 1000.0),
            )
            for vid, x, y, pid, pname, aid, aname, pop in rows:
                c.execute(
                    "INSERT INTO village_snapshots(server,snapshot_date,village_id,field_id,x,y,tribe_id,village_name,"
                    "player_id,player_name,alliance_id,alliance_name,population) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (S, date, vid, vid, x, y, 1, f"v{vid}", pid, pname, aid, aname, pop),
                )

    def test_conquered_by_koala_or_other_player_is_blocked_and_deleted(self):
        self._insert_snap("2026-12-28", [
            (14878, 88, 78, 1, "Natars", None, None, 477),
            (11557, 110, 120, 1, "Natars", None, None, 389),
            (20001, 10, 10, 500, "TrulyDead", None, None, 200),
        ])
        self._insert_snap("2026-12-29", [
            (14878, 88, 78, 1, "Natars", None, None, 477),
            (11557, 110, 120, 1, "Natars", None, None, 389),
            (20001, 10, 10, 500, "TrulyDead", None, None, 200),
        ])
        self._insert_snap("2026-12-30", [
            (14878, 88, 78, 901, "Solomon", 29, "KOALA", 480),
            (11557, 110, 120, 80, "KingWong", 29, "KOALA", 413),
            (20001, 10, 10, 500, "TrulyDead", None, None, 200),
        ])
        pol = ta.load_policy(self.db, S, self.cfg)
        d1 = pol.decide(88, 78, 14878, operation="keep")
        self.assertTrue(d1.blocked)
        self.assertEqual(d1.reason, "conquered_active_owner")
        self.assertEqual(d1.disposition, "delete")

        d2 = pol.decide(110, 120, 11557, operation="open")
        self.assertTrue(d2.blocked)
        self.assertEqual(d2.reason, "conquered_active_owner")

        d_dead = pol.decide(10, 10, 20001, operation="keep")
        self.assertTrue(d_dead.allowed)

        # Patrol invariant catches active conquered target
        lists = [{"id": 1743, "name": "dead", "village_id": 16572}]
        slots = [
            {"list_id": 1743, "slot_id": "1", "x": 88, "y": 78, "target_id": 14878, "active": True},
            {"list_id": 1743, "slot_id": "2", "x": 10, "y": 10, "target_id": 20001, "active": True},
        ]
        viols = patrol.conquered_active_farm_rows(lists, slots, policy=pol, kinds={"1743": "farm"})
        self.assertEqual(len(viols), 1)
        self.assertEqual((viols[0]["x"], viols[0]["y"]), (88, 78))

    def test_conquered_target_readmitted_when_new_owner_becomes_dead(self):
        self._insert_snap("2026-12-27", [(14878, 88, 78, 1, "Natars", None, None, 477)])
        # Solomon conquers on 12-28 and then goes completely inactive for 3 snapshots (12-28..12-30)
        for dt in ("2026-12-28", "2026-12-29", "2026-12-30"):
            self._insert_snap(dt, [(14878, 88, 78, 901, "Solomon", 29, "KOALA", 480)])
        pol = ta.load_policy(self.db, S, self.cfg)
        d = pol.decide(88, 78, 14878, operation="keep")
        self.assertTrue(d.allowed, f"expected re-admitted after 3 inactive days, got {d}")


class TestPolicyATieringAndAtomicMove(unittest.TestCase):
    def test_efficiency_ranking_whole_list_toggle_and_sort_order(self):
        led = tl.VillageLedger(
            16572,
            total={"t3": 1000},
            home={"t3": 500},
            non_oasis_budget={"t3": 100},
            non_oasis_need={"t3": 300},
        )
        lists = [
            {"id": 10, "name": "far-list", "village_id": 16572, "sort_index": 0},
            {"id": 11, "name": "near-list", "village_id": 16572, "sort_index": 1},
            {"id": 12, "name": "oasis-1", "village_id": 16572, "sort_index": 2},
            {"id": 13, "name": "觀察", "village_id": 16572, "sort_index": 3},
        ]
        slots = [
            {"list_id": 11, "slot_id": "s1", "x": 1, "y": 1, "active": True, "distance": 5.0, "troops": {"t3": 10}, "last_haul": 500},
            {"list_id": 10, "slot_id": "s2", "x": 80, "y": 80, "active": True, "distance": 120.0, "troops": {"t3": 10}, "last_haul": 100},
        ]
        kinds = {"10": "farm", "11": "farm", "12": "oasis", "13": "farm"}
        # Simple steady-state need: s1 needs 60 t3, s2 needs 240 t3
        needs = {"11:1:1": {"t3": 60}, "10:80:80": {"t3": 240}}
        plan = ft.plan_village_tiers(
            16572, led, lists, slots, kinds, {},
            tribe=1,
            row_need_fn=lambda sl: needs[f"{sl['list_id']}:{sl['x']}:{sl['y']}"],
        )
        # Near row higher efficiency than far row
        self.assertGreater(plan.scores["11:1:1"], plan.scores["10:80:80"])
        # Oasis first, then near-list (high eff), then far-list (low eff), then holding list
        self.assertEqual(plan.desired_list_order, ["12", "11", "10", "13"])
        # Low-efficiency overflowing row planned to move into auto-tier-low
        self.assertTrue(plan.needs_low_list)
        self.assertEqual(len(plan.moves), 1)
        self.assertEqual((plan.moves[0].slot["x"], plan.moves[0].slot["y"]), (80, 80))
        # Whole-list close on far-list (#10), near-list (#11) stays open
        self.assertIn("11", plan.open_list_ids)
        self.assertIn("10", plan.closed_list_ids)
        close_toggles = [t for t in plan.toggles if t.action == "close"]
        self.assertEqual([t.list_id for t in close_toggles], [10])

        # Reorder planner produces drags to move oasis & near-list ahead of far-list
        ok, drags = fl_ui.plan_village_list_order({16572: plan.desired_list_order}, lists)
        self.assertFalse(ok)
        self.assertTrue(len(drags) >= 1)

    def test_whole_list_reopens_highest_first_when_troops_return(self):
        led = tl.VillageLedger(
            16572,
            total={"t3": 1000},
            home={"t3": 1000},
            non_oasis_budget={"t3": 500},
            non_oasis_need={"t3": 300},
        )
        lists = [
            {"id": 11, "name": "near-list", "village_id": 16572, "sort_index": 0},
            {"id": 10, "name": ft.LOW_EFFICIENCY_LIST_NAME, "village_id": 16572, "sort_index": 1},
        ]
        slots = [
            {"list_id": 11, "slot_id": "s1", "x": 1, "y": 1, "active": True, "distance": 5.0, "troops": {"t3": 10}},
            {"list_id": 10, "slot_id": "s2", "x": 80, "y": 80, "active": False, "distance": 120.0, "troops": {"t3": 10}},
        ]
        state = {
            "closed_lists": {"10": {"reason": ft.SHORTAGE_CLOSE_REASON, "closed_at": 100.0}},
            "closed": {"10:80:80": {"reason": ft.SHORTAGE_CLOSE_REASON}},
        }
        plan = ft.plan_village_tiers(
            16572, led, lists, slots, {"10": "farm", "11": "farm"}, state,
            tribe=1,
            row_need_fn=lambda sl: {"t3": 100},
        )
        self.assertIn("10", plan.open_list_ids)
        open_toggles = [t for t in plan.toggles if t.action == "open" and t.list_id == 10]
        self.assertEqual(len(open_toggles), 1)
        self.assertEqual([s["slot_id"] for s in open_toggles[0].slots], ["s2"])

    def test_atomic_move_preserves_source_when_add_fails_and_defers_when_running(self):
        events = []
        slot = {"list_id": 10, "slot_id": "s1", "x": -86, "y": -10, "active": True, "running": 0, "troops": {"t3": 5}}
        with mock.patch("travian.modules.target_admission.write_decision", return_value=ta.Decision(True)):
            res_fail = ft.atomic_move_slot(
                object(),
                from_list_id=10, from_list_name="dead",
                to_list_id=20, to_list_name=ft.LOW_EFFICIENCY_LIST_NAME,
                slot=dict(slot),
                target_active=False,
                add_fn=lambda *a: (events.append("add"), False)[1],
                verify_fn=lambda *a: None,
                delete_fn=lambda *a: (events.append("delete"), True)[1],
                deactivate_fn=lambda *a: (events.append("deactivate"), True)[1],
            )
        self.assertFalse(res_fail["moved"])
        self.assertEqual(events, ["add"])  # NEVER deleted source when add failed!

        # In-transit waves: deactivate first, do not delete or add duplicate
        events.clear()
        slot_run = dict(slot, running=3)
        with mock.patch("travian.modules.target_admission.write_decision", return_value=ta.Decision(True)):
            res_run = ft.atomic_move_slot(
                object(),
                from_list_id=10, from_list_name="dead",
                to_list_id=20, to_list_name=ft.LOW_EFFICIENCY_LIST_NAME,
                slot=slot_run,
                target_active=False,
                add_fn=lambda *a: (events.append("add"), True)[1],
                verify_fn=lambda *a: "new1",
                delete_fn=lambda *a: (events.append("delete"), True)[1],
                deactivate_fn=lambda *a: (events.append("deactivate"), True)[1],
            )
        self.assertTrue(res_run.get("deferred_running"))
        # Deferring must not switch the source row off: that would mix active/inactive rows in its list.
        self.assertEqual(events, [])
        self.assertTrue(slot_run["active"])

        # Happy path: add -> verify -> deactivate target (inactive tier) -> delete source
        events.clear()
        with mock.patch("travian.modules.target_admission.write_decision", return_value=ta.Decision(True)):
            res_ok = ft.atomic_move_slot(
                object(),
                from_list_id=10, from_list_name="dead",
                to_list_id=20, to_list_name=ft.LOW_EFFICIENCY_LIST_NAME,
                slot=dict(slot),
                target_active=False,
                add_fn=lambda *a: (events.append("add"), True)[1],
                verify_fn=lambda *a: (events.append("verify"), "new99")[1],
                delete_fn=lambda *a: (events.append("delete"), True)[1],
                deactivate_fn=lambda *a: (events.append("deactivate"), True)[1],
            )
        self.assertTrue(res_ok["moved"])
        self.assertEqual(events, ["add", "verify", "deactivate", "delete"])

    def test_patrol_invariants_mixed_tier_and_oasis_animals(self):
        # 1. Mixed active/inactive tier list violation
        lists = [{"id": 10, "name": "dead", "village_id": 16572}]
        slots = [
            {"list_id": 10, "slot_id": "1", "x": 1, "y": 1, "active": True},
            {"list_id": 10, "slot_id": "2", "x": 2, "y": 2, "active": False},
        ]
        state = {"closed": {"10:2:2": {"reason": ft.SHORTAGE_CLOSE_REASON}}}
        viols = patrol.tier_mixed_active_inactive_lists(lists, slots, kinds={"10": "farm"}, rules_state=state)
        self.assertEqual(len(viols), 1)
        # Whole list closed -> 0 violations
        slots[0]["active"] = False
        viols_clean = patrol.tier_mixed_active_inactive_lists(lists, slots, kinds={"10": "farm"}, rules_state=state)
        self.assertEqual(viols_clean, [])

        # 2. Active oasis row with animals in oasis_cache and no clearing record
        with tempfile.TemporaryDirectory() as td:
            odb = Path(td) / "oasis.sqlite3"
            con = sqlite3.connect(odb)
            con.execute(
                "CREATE TABLE oasis_cache(server TEXT, x INTEGER, y INTEGER, fetched_at REAL, signature TEXT, data_json TEXT)"
            )
            con.execute(
                "INSERT INTO oasis_cache VALUES (?,?,?,?,?,?)",
                (str(SERVER), 65, -28, 1000.0, "{}", json.dumps({"status": "ok", "animals": {"rat": 3}})),
            )
            con.commit()
            con.close()
            olists = [{"id": 2210, "name": "wood-crop", "village_id": 18818}]
            oslots = [{"list_id": 2210, "slot_id": "111", "x": 65, "y": -28, "active": True, "is_oasis": True}]
            v1 = patrol.oasis_animals_active_without_clear(
                olists, oslots, oasis_cache_db=odb, rules_state={}, kinds={"2210": "oasis"}
            )
            self.assertEqual(len(v1), 1)
            # With clearing wave record -> 0 violations
            v2 = patrol.oasis_animals_active_without_clear(
                olists, oslots, oasis_cache_db=odb,
                rules_state={"clearing_waves": {"2210:65:-28": {"sent_at": 900.0, "return_at": 1500.0}}},
                kinds={"2210": "oasis"},
            )
            self.assertEqual(v2, [])


class TestTierPartitionBeforeClose(unittest.TestCase):
    """Partition (move low rows out) must happen before whole-list closes, and a list that
    still holds high-efficiency rows must not be closed because low rows are unmoved."""

    def _village(self):
        led = tl.VillageLedger(
            16572, total={"t3": 1000}, home={"t3": 700},
            non_oasis_budget={"t3": 100}, non_oasis_need={"t3": 300},
        )
        lists = [
            {"id": 11, "name": "near-list", "village_id": 16572, "sort_index": 0},
            {"id": 10, "name": "far-list", "village_id": 16572, "sort_index": 1},
        ]
        slots = [
            {"list_id": 11, "slot_id": "s1", "x": 1, "y": 1, "active": True, "distance": 5.0, "troops": {"t3": 10}},
            {"list_id": 11, "slot_id": "s3", "x": 2, "y": 2, "active": True, "distance": 6.0, "troops": {"t3": 10}},
            {"list_id": 11, "slot_id": "s4", "x": 60, "y": 60, "active": False, "distance": 90.0, "troops": {"t3": 10}},
            {"list_id": 10, "slot_id": "s2", "x": 80, "y": 80, "active": True, "distance": 120.0, "troops": {"t3": 10}},
        ]
        needs = {"11:1:1": {"t3": 40}, "11:2:2": {"t3": 40}, "11:60:60": {"t3": 80}, "10:80:80": {"t3": 80}}
        kinds = {"10": "farm", "11": "farm"}
        state = {
            "closed_lists": {"11": {"reason": ft.SHORTAGE_CLOSE_REASON}},
            "closed": {"11:60:60": {"reason": ft.SHORTAGE_CLOSE_REASON}},
        }
        plan = ft.plan_village_tiers(
            16572, led, lists, slots, kinds, state, tribe=1,
            row_need_fn=lambda sl: needs[f"{sl['list_id']}:{sl['x']}:{sl['y']}"],
        )
        return plan, lists, slots, state

    def test_mixed_list_with_high_rows_is_reopened_not_closed(self):
        plan, *_ = self._village()
        # near-list holds high-efficiency rows (and one unmoved low row) -> must be open.
        self.assertIn("11", plan.open_list_ids)
        self.assertNotIn("11", plan.closed_list_ids)
        self.assertTrue(any(t.action == "open" and t.list_id == 11 for t in plan.toggles))
        self.assertFalse(any(t.action == "close" and t.list_id == 11 for t in plan.toggles))
        # far-list is fully low-tier -> may be closed as a whole list.
        self.assertIn("10", plan.closed_list_ids)
        moved = {(m.slot["x"], m.slot["y"]) for m in plan.moves}
        self.assertIn((60, 60), moved)
        self.assertIn((80, 80), moved)

    def test_moves_execute_before_whole_list_close(self):
        plan, lists, slots, state = self._village()
        events = []

        def fake_move(page, **kw):
            events.append(("move", kw["slot"]["x"], kw["slot"]["y"]))
            return {"ok": True, "moved": True, "new_slot_id": "n" + str(kw["slot"]["slot_id"])}

        with mock.patch.object(ft, "atomic_move_slot", side_effect=fake_move), \
             mock.patch("travian.modules.farm_list.deactivate_slot",
                        side_effect=lambda p, lid, sid: (events.append(("close", lid, sid)), "closed")[1]), \
             mock.patch("travian.modules.farm_list.activate_slot",
                        side_effect=lambda p, lid, sid: (events.append(("open", lid, sid)), True)[1]), \
             mock.patch("travian.modules.farm_list_ui.ensure_village_list_order_ui", return_value={"moved": 0}), \
             mock.patch("travian.modules.target_admission.write_decision",
                        return_value=ta.Decision(True)):
            lists2 = lists + [{"id": 20, "name": ft.LOW_EFFICIENCY_LIST_NAME, "village_id": 16572, "sort_index": 2}]
            ft.apply_tier_plans(object(), {16572: plan}, lists2, slots, state)
        kinds_in_order = [e[0] for e in events]
        self.assertIn("move", kinds_in_order)
        if "close" in kinds_in_order:
            self.assertLess(max(i for i, k in enumerate(kinds_in_order) if k == "move"),
                            min(i for i, k in enumerate(kinds_in_order) if k == "close"))
        # The mixed near-list is reopened as a whole, never closed.
        self.assertNotIn(("close", 11, "s1"), events)
        self.assertIn(("open", 11, "ns4"), events)

    def test_start_all_cadence_is_five_minutes(self):
        from travian import schedule
        self.assertEqual(schedule.START_ALL_INTERVAL_SECONDS, 300)


if __name__ == "__main__":
    unittest.main()
