"""Tests for §8 marginal-gain allocation, §8.4 dynamic oasis efficiency, live orchestrator execution, and GamePort.add_slot."""
from __future__ import annotations

import math
import os
import unittest
from unittest import mock

from tests.fake_game_page import FakeGamePage
from travian.v2.action_log import ActionLogger
from travian.v2.efficiency import estimate_oasis_cycle_reward, update_oasis_ewma
from travian.v2.game_port import GamePort, ShadowModeWriteError, V1Primitives
from travian.v2.invariants import check_plan_invariants
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import (
    OasisMeta,
    OrganizePlan,
    PlannedList,
    PlannedRow,
    RaidStat,
    SlotRecord,
    VillagePlan,
    VillageState,
)
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.rules import round_trip_hours, waves_in_flight
from travian.v2.write_gateway import WriteGateway


class TestSection8AllocationAndDynamicOasis(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"TRAVIAN_V2_SEND_INTERVAL_SECONDS": ""})
        p.start()
        self.addCleanup(p.stop)

    def test_marginal_gain_upsizes_rich_near_before_opening_poor_far(self):
        # Roman t5: carry=100, speed=14, attack=120 (floor=1).
        # Near rich target at dist=2 (RT ~ 0.2857h -> 2 waves): expected 300/cycle -> MG = 100 / 0.2857 = 350.
        # Far poor target at dist=100 (RT ~ 14.28h -> 84 waves): expected 30/cycle -> MG = 30 / 14.28 = 2.1.
        # Budget = 6 t5 -> should give 3 t5 (6 steady) to near target and keep far target CLOSED!
        v = VillageState(
            16572, "10-Roman-3C", 1, 0, 0,
            total_troops={"t5": 6}, home_troops={"t5": 6},
            artifact_factor=1.0, tournament_level=0,
        )
        near = SlotRecord(16572, 1, "dead", 1, 2, 0, "2|0", distance=2.0, troops={"t5": 1}, haul=300, active=True, icon=1)
        far = SlotRecord(16572, 1, "dead", 2, 100, 0, "100|0", distance=100.0, troops={"t5": 1}, haul=30, active=True, icon=1)
        rs = {
            "2|0": RaidStat("2|0", n=200, avg_haul=300.0, max_haul=300.0, avg_cap=300.0),
            "100|0": RaidStat("100|0", n=20, avg_haul=30.0, max_haul=30.0, avg_cap=100.0),
        }
        plan = ListOrganizer(mode="same_unit", send_interval_seconds=613.0).organize(
            villages={16572: v}, slots=[near, far], targets={}, oasis_meta={}, raid_stats=rs
        )
        rows = {r.xy: r for pl in plan.villages[16572].lists for r in pl.rows}
        self.assertTrue(rows["2|0"].active)
        self.assertEqual(rows["2|0"].troops, {"t5": 3})
        self.assertFalse(rows["100|0"].active)
        # No mixed active/inactive lists
        for pl in plan.villages[16572].lists:
            self.assertTrue(all(r.active == pl.active for r in pl.rows))
        violations, contradictions, _ = check_plan_invariants(
            plan, villages={16572: v}, slots=[near, far], targets={}, raid_stats=rs
        )
        self.assertEqual(violations, [])
        self.assertEqual(contradictions, [])

    def test_oasis_stays_canonical_and_dynamic_ewma_closes_contested_oasis_first(self):
        # 09-3C canonical oasis = {t4:1, t5:1, t6:1}. Two oases at same distance=20.
        # Oasis A: high recent kill rewards (uncontested).
        # Oasis B: low recent kill rewards + competitor_detected=True (contested).
        # Tight t6 budget can only afford ONE oasis. Must open A and close B, never resizing either.
        v = VillageState(
            18818, "09-3C", 7, 0, 0,
            total_troops={"t4": 1000, "t5": 1000, "t6": 10},
            artifact_factor=2.0, tournament_level=20,
        )
        rt = round_trip_hours(20.0, 7, {"t4": 1, "t5": 1, "t6": 1}, artifact=2.0, ts_level=20)
        w = waves_in_flight(rt, 613.0)
        v.total_troops["t6"] = w  # exactly enough for 1 oasis, not 2

        s_good = SlotRecord(18818, 1397, "oasis-iron-brick", 1, 20, 0, "20|0", distance=20.0,
                            troops={"t4": 1, "t5": 1, "t6": 1}, active=True, icon=1, is_oasis=True)
        s_bad = SlotRecord(18818, 1397, "oasis-iron-brick", 2, 0, 20, "0|20", distance=20.0,
                           troops={"t4": 1, "t5": 1, "t6": 1}, active=True, icon=1, is_oasis=True)
        om = {
            "20|0": OasisMeta("20|0", "iron_crop", recent_kill_rewards=[120.0, 120.0, 160.0]),
            "0|20": OasisMeta("0|20", "iron_crop", recent_kill_rewards=[40.0, 0.0, 0.0], competitor_detected=True),
        }
        plan = ListOrganizer(mode="unit_aware", send_interval_seconds=613.0).organize(
            villages={18818: v}, slots=[s_good, s_bad], targets={}, oasis_meta=om, raid_stats={}
        )
        rows = {r.xy: r for pl in plan.villages[18818].lists for r in pl.rows}
        self.assertTrue(rows["20|0"].active)
        self.assertFalse(rows["0|20"].active)
        self.assertEqual(rows["20|0"].troops, {"t4": 1, "t5": 1, "t6": 1})
        self.assertEqual(rows["0|20"].troops, {"t4": 1, "t5": 1, "t6": 1})
        self.assertGreater(rows["20|0"].efficiency, rows["0|20"].efficiency)
        violations, _, _ = check_plan_invariants(
            plan, villages={18818: v}, slots=[s_good, s_bad], targets={}, raid_stats={}, oasis_meta=om
        )
        self.assertEqual(violations, [])

    def test_oasis_ewma_stale_regression_and_fallback(self):
        om_fresh = OasisMeta("1|1", "wood", recent_kill_rewards=[0.0, 0.0, 0.0], last_report_age_hours=0.5)
        om_stale = OasisMeta("2|2", "wood", recent_kill_rewards=[0.0, 0.0, 0.0], last_report_age_hours=3.0)
        om_fallback = OasisMeta("3|3", "wood", animals={"rat": 1}, last_cleared_hours_ago=2.0)
        om_comp = OasisMeta("4|4", "wood", animals={"rat": 1}, last_cleared_hours_ago=2.0, competitor_detected=True)
        meta = {"1|1": om_fresh, "2|2": om_stale, "3|3": om_fallback, "4|4": om_comp}

        r_fresh = estimate_oasis_cycle_reward("1|1", meta, send_interval_seconds=613.0)
        r_stale = estimate_oasis_cycle_reward("2|2", meta, send_interval_seconds=613.0)
        r_fb = estimate_oasis_cycle_reward("3|3", meta, send_interval_seconds=613.0)
        r_comp = estimate_oasis_cycle_reward("4|4", meta, send_interval_seconds=613.0)

        self.assertAlmostEqual(r_fresh, 0.0)
        # Stale (>2h) regresses halfway toward wood base_cycle (120 * 613 / 3600 = 20.433...)
        self.assertAlmostEqual(r_stale, 0.5 * (120.0 * 613.0 / 3600.0), places=3)
        # competitor_detected is not a fixed discount; observed rewards already carry competition.
        self.assertEqual(r_fb, r_comp)
        # update_oasis_ewma keeps rolling window K=6
        for i in range(10):
            update_oasis_ewma(om_fresh, float(40 * i))
        self.assertEqual(len(om_fresh.recent_kill_rewards), 6)
        self.assertEqual(om_fresh.last_report_age_hours, 0.0)

    def test_invariants_fire_on_mixed_list_and_overcommit(self):
        v = VillageState(18268, "02", 3, 0, 0, total_troops={"t4": 10}, clearing_inflight={"t4": 5})
        r1 = PlannedRow(
            18268, "1|1", 1, 1, 1, 1, 50.0, False, None, False, None,
            troops={"t4": 4}, orig_troops={"t4": 4}, rt_hours=5.0, waves=30,
            expected_cycle_res=100.0, effective_cycle_res=100.0, efficiency=5.0, active=True,
        )
        r2 = PlannedRow(
            18268, "2|2", 2, 2, 2, 2, 50.0, False, None, False, None,
            troops={"t4": 4}, orig_troops={"t4": 4}, rt_hours=5.0, waves=30,
            expected_cycle_res=100.0, effective_cycle_res=100.0, efficiency=5.0, active=False,
        )
        plan = OrganizePlan(mode="same_unit")
        plan.villages[18268] = VillagePlan(
            18268, "02", 3, lists=[PlannedList("v2-dead-e5-20", "dead", True, [r1, r2])]
        )
        _, contradictions, counts = check_plan_invariants(
            plan, villages={18268: v}, slots=[], targets={}, raid_stats={}
        )
        self.assertGreater(counts["no_mixed_active_inactive_lists"], 0)
        self.assertGreater(counts["affordable_within_total_troops"], 0)
        self.assertTrue(contradictions)


class TestLiveOrchestratorExecution(unittest.TestCase):
    def test_live_orchestrator_executes_move_open_close_quarantine_and_resize(self):
        page = FakeGamePage()
        logger = ActionLogger()
        gw = WriteGateway(page, action_logger=logger)
        v = VillageState(
            16572, "10-Roman-3C", 1, 0, 0,
            total_troops={"t5": 500}, home_troops={"t5": 500},
            artifact_factor=1.0, tournament_level=0,
        )
        # Seed 3 rows in legacy list "legacy-dead":
        # - 2|0: rich near dead farm (will move to v2-dead-e50+, resize up, and activate)
        # - 100|0: far dead farm that won't fit if budget is tight -> will move to tail and stay inactive
        # - 3|3: red sword (icon=3) -> quarantine_move to v2-red-sword (inactive)
        v.total_troops["t5"] = 6  # enough for 2|0 (3 troops * 2 waves = 6), NOT 100|0
        page.seed_slot("legacy-dead", "2|0", {"t5": 1}, active=False)
        page.seed_slot("legacy-dead", "100|0", {"t5": 1}, active=True)
        page.seed_slot("legacy-dead", "3|3", {"t5": 1}, active=True)
        slots = [
            SlotRecord(16572, 1, "legacy-dead", 50001, 2, 0, "2|0", distance=2.0, troops={"t5": 1}, haul=300, active=False, icon=1),
            SlotRecord(16572, 1, "legacy-dead", 50002, 100, 0, "100|0", distance=100.0, troops={"t5": 1}, haul=30, active=True, icon=1),
            SlotRecord(16572, 1, "legacy-dead", 50003, 3, 3, "3|3", distance=5.0, troops={"t5": 1}, haul=50, active=True, icon=3),
        ]
        rs = {"2|0": RaidStat("2|0", n=200, avg_haul=300.0, max_haul=300.0, avg_cap=300.0)}

        orch = V2Orchestrator(
            organizer=ListOrganizer(mode="same_unit", send_interval_seconds=613.0),
            gateway=gw,
            shadow_mode=False,
        )
        rep = orch.run_cycle(villages={16572: v}, slots=slots, targets={}, oasis_meta={}, raid_stats=rs)
        self.assertGreater(rep.writes_attempted, 0)
        self.assertEqual(rep.writes_failed, 0)
        self.assertEqual(rep.writes_ok, rep.writes_attempted)

        # Verify actual FakeGamePage state after live execution:
        # 1. legacy-dead is now empty (all 3 moved)
        self.assertEqual(page.lists.get("legacy-dead"), [])
        # 2. 2|0 moved to v2-dead-e50+, resized to t5=3, and activated
        row_near = page.read_slot_by_xy("v2-dead-e50+", "2|0")
        self.assertIsNotNone(row_near)
        self.assertEqual(row_near["troops"], {"t5": 3})
        self.assertTrue(row_near["active"])
        # 3. 100|0 moved to closed tail list and is INACTIVE
        tail_lists = [ln for ln in page.lists if ln.startswith("v2-dead-") and "tail" in ln]
        self.assertEqual(len(tail_lists), 1)
        row_far = page.read_slot_by_xy(tail_lists[0], "100|0")
        self.assertIsNotNone(row_far)
        self.assertFalse(row_far["active"])
        # 4. 3|3 moved to v2-red-sword and is INACTIVE
        row_q = page.read_slot_by_xy("v2-red-sword", "3|3")
        self.assertIsNotNone(row_q)
        self.assertFalse(row_q["active"])

        # Every executed write has intent + ok outcome with readback in ActionLogger
        actions_logged = {r.action for r in logger.records if r.phase == "outcome" and r.result == "ok"}
        self.assertIn("atomic_move_slot", actions_logged)
        self.assertIn("edit_slot_troops", actions_logged)
        self.assertIn("set_slot_active", actions_logged)

    def test_live_orchestrator_skips_followup_when_move_fails(self):
        page = FakeGamePage()
        gw = WriteGateway(page)
        v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 500})
        # Deliberately do NOT seed "legacy-dead" in FakeGamePage -> move_slot fails with src_slot_not_found
        slots = [
            SlotRecord(16572, 1, "legacy-dead", 1, 2, 0, "2|0", distance=2.0, troops={"t5": 1}, haul=300, active=False, icon=1),
        ]
        orch = V2Orchestrator(
            organizer=ListOrganizer(mode="same_unit", send_interval_seconds=613.0),
            gateway=gw,
            shadow_mode=False,
        )
        rep = orch.run_cycle(villages={16572: v}, slots=slots, targets={}, oasis_meta={}, raid_stats={})
        self.assertEqual(rep.writes_attempted, 1)  # only the failed move; skipped edit_troops & activate
        self.assertEqual(rep.writes_failed, 1)
        self.assertEqual(rep.writes_ok, 0)


class TestGamePortAddSlot(unittest.TestCase):
    def _port(self, fake: FakeGamePage, *, shadow_mode: bool = False, extra_troop_leak: dict | None = None):
        logger = ActionLogger()
        written_maps: list[dict[str, int]] = []

        def list_fl(_page):
            out = []
            for i, (lname, rows) in enumerate(fake.lists.items(), 100):
                out.append({
                    "id": i, "list_id": i, "name": lname, "village_id": 16572,
                    "slots": [
                        {
                            "slot_id": r["slot_id"],
                            "x": int(r["xy"].split("|")[0]),
                            "y": int(r["xy"].split("|")[1]),
                            "troops": dict(r["troops"]),
                            "active": bool(r["active"]),
                        }
                        for r in rows
                    ],
                })
            return out

        def add_ui(_page, lid, *, x, y, troops, active):
            # Simulate setting all non-target unit fields to 0 explicitly
            full_form = {f"t{k}": 0 for k in range(1, 11)}
            full_form.update(troops)
            written_maps.append(full_form)
            lname = next(name for idx, name in enumerate(fake.lists.keys(), 100) if idx == lid)
            stored = dict(troops)
            if extra_troop_leak:
                stored.update(extra_troop_leak)
            # Simulate Travian defaulting new slots to active=True
            return fake.seed_slot(lname, f"{x}|{y}", stored, active=True)

        def ctx_click(_page, lid, slot_id, entry):
            lname = next(name for idx, name in enumerate(fake.lists.keys(), 100) if idx == lid)
            return fake.set_slot_active(lname, slot_id, entry == "activate")

        prim = V1Primitives(
            open_farm_lists=lambda _p, fresh=False: True,
            list_farm_lists=list_fl,
            add_slot_ui=add_ui,
            open_slot_context_menu_and_click=ctx_click,
        )
        port = GamePort(page=object(), shadow_mode=shadow_mode, action_logger=logger, primitives=prim)
        return port, logger, written_maps

    def test_add_slot_sets_zeros_deactivates_and_verifies_full_composition(self):
        fake = FakeGamePage()
        fake.lists["v2-dead-e50+"] = []
        port, logger, written_maps = self._port(fake, shadow_mode=False)
        gw = WriteGateway(port, action_logger=logger)
        v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 500})

        res = gw.add_slot("ListOrganizer", village=v, list_name="v2-dead-e50+", xy="12|34", troops={"t5": 4}, active=False)
        self.assertTrue(res.ok)
        self.assertEqual(res.verified_troops, {"t5": 4})
        self.assertFalse(res.verified_active)
        self.assertEqual(written_maps[0]["t1"], 0)
        self.assertEqual(written_maps[0]["t5"], 4)
        gp_outcomes = [r for r in logger.records if r.role == "GamePort" and r.action == "add_slot" and r.phase == "outcome"]
        self.assertEqual(len(gp_outcomes), 1)
        self.assertEqual(gp_outcomes[0].result, "ok")
        self.assertTrue(gp_outcomes[0].readback["verified"])

    def test_add_slot_readback_mismatch_fails_when_stray_unit_present(self):
        fake = FakeGamePage()
        fake.lists["v2-dead-e50+"] = []
        port, logger, _ = self._port(fake, shadow_mode=False, extra_troop_leak={"t1": 1})
        gw = WriteGateway(port, action_logger=logger)
        v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 500})

        res = gw.add_slot("ListOrganizer", village=v, list_name="v2-dead-e50+", xy="12|34", troops={"t5": 4}, active=True)
        self.assertFalse(res.ok)
        self.assertEqual(res.result_kind, "mismatch")
        gp_outcomes = [r for r in logger.records if r.role == "GamePort" and r.action == "add_slot" and r.phase == "outcome"]
        self.assertEqual(gp_outcomes[0].result, "mismatch")

    def test_add_slot_blocked_in_shadow_mode(self):
        fake = FakeGamePage()
        fake.lists["v2-dead-e50+"] = []
        port, _, _ = self._port(fake, shadow_mode=True)
        with self.assertRaises(ShadowModeWriteError):
            port.add_slot("v2-dead-e50+", "12|34", {"t5": 4}, False)

    def test_add_slot_js_explicitly_zeros_non_target_units(self):
        from travian.v2.game_port import _ADD_SLOT_SET_TROOPS_JS
        # Verify the JS script explicitly sets non-target unit inputs to '0' and resets React _valueTracker
        self.assertIn(": '0';", _ADD_SLOT_SET_TROOPS_JS)
        self.assertIn("_valueTracker", _ADD_SLOT_SET_TROOPS_JS)
        self.assertIn("dispatchEvent(new Event('blur'", _ADD_SLOT_SET_TROOPS_JS)


if __name__ == "__main__":
    unittest.main()
