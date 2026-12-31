import tests  # noqa: F401
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from travian.modules.dead_farm_combat import min_troops_for_unit, solve_min_zero_loss_troops
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    VillageSupply,
    estimate_raw_haul,
    evaluate_village_unit_option,
    is_target_excluded,
    plan_per_village_dead_farms,
)
from travian.modules.dead_farm_recent import (
    evaluate_recent_reports,
    map_prior_raid_troops,
    parse_position_reports_html,
    parse_shared_raid_report_html,
)
from travian.modules.dead_farm_scout import STATE_SCOUTED_READY, plan_next_scouts
from travian.modules.dead_farm_sync import build_tiered_sync_plan


class TestDeadFarmNewRequirements(unittest.TestCase):
    # Item 3: attack < 60 -> min 2 troops
    def test_min_troops_for_unit_below_and_above_84_5_attack(self):
        # Attack < 84.5 must require >= 2
        self.assertEqual(min_troops_for_unit(1, "t1"), 2)  # Roman Legionnaire atk=40
        self.assertEqual(min_troops_for_unit(2, "t1"), 2)  # Teuton Clubswinger atk=40
        self.assertEqual(min_troops_for_unit(2, "t5"), 2)  # Teuton Paladin atk=55
        self.assertEqual(min_troops_for_unit(3, "t1"), 2)  # Gaul Phalanx atk=15
        self.assertEqual(min_troops_for_unit(2, "t3"), 2)  # Teuton Axeman atk=60
        # Attack >= 84.5 may use 1
        self.assertEqual(min_troops_for_unit(1, "t5"), 1)  # Roman EI atk=120
        self.assertEqual(min_troops_for_unit(7, "t4"), 1)  # Hun Steppe Rider atk=120

        sol_low = solve_min_zero_loss_troops(attacker_tribe=2, unit="t5", wall_level=0, residence_level=0)
        self.assertIsNotNone(sol_low)
        self.assertGreaterEqual(sol_low.n_min, 2)

        sol_high = solve_min_zero_loss_troops(attacker_tribe=1, unit="t5", wall_level=0, residence_level=0)
        self.assertIsNotNone(sol_high)
        self.assertEqual(sol_high.n_min, 1)

    # Item 2: cap probe wave troops + fast shrink on low actual haul
    def test_probe_wave_capped_and_fast_shrinks_on_low_haul(self):
        target = {
            "village_id": 10615,
            "x": 108,
            "y": 90,
            "tribe_id": 2,
            "population": 300,
            "state": STATE_SCOUTED_READY,
            "resources_json": '{"wood": 66400, "clay": 66400, "iron": 66400, "crop": 25900, "total": 225100}',
        }
        roman = VillageSupply(16572, "10-Roman-3C", 100, 100, 1, {"t5": 2000})
        plans = plan_per_village_dead_farms(
            [target],
            [roman],
            raid_villages="10",
            max_probe_wave_troops=50,
        )
        probes = plans[16572].probe_allocations
        self.assertEqual(len(probes), 1)
        self.assertLessEqual(probes[0].wave_troops, 50)

        # Fast-shrink after just 1 low-haul raid (513 vs 112,550 scout estimate)
        low_metrics = RaidMetrics(village_id=10615, window_hours=24.0, raid_count=1, total_haul=513, avg_haul=513.0, avg_fill_ratio=0, any_red_or_yellow=0, last_raid_at=1000.0, last_raid_haul=0, last_raid_capacity=0, last_raid_fill_ratio=0, last_raid_sword=0)
        haul, src = estimate_raw_haul(target, low_metrics, min_history_raids=3)
        self.assertEqual(src, "raid_history_shrink")
        self.assertEqual(haul, 513.0)
        opt = evaluate_village_unit_option(target, roman, "t5", raid_metrics=low_metrics, max_wave_troops=50)
        self.assertIsNotNone(opt)
        self.assertLessEqual(opt.wave_troops, 6)  # ceil(513 / 100) = 6, NOT 1126!

    # Item 4: configurable alliance and player exclusions
    def test_alliance_and_player_exclusions_across_scout_plan_and_sync(self):
        t_koala = {
            "village_id": 10615,
            "x": 108,
            "y": 90,
            "tribe_id": 2,
            "player_id": 500,
            "player_name": "Yuu",
            "alliance_id": 77,
            "alliance_name": "KOALA",
            "population": 300,
            "state": STATE_SCOUTED_READY,
            "resources_json": '{"total": 50000}',
        }
        self.assertTrue(is_target_excluded(t_koala, excluded_alliances="koala"))
        self.assertTrue(is_target_excluded(t_koala, excluded_alliances=["77"]))
        self.assertTrue(is_target_excluded(t_koala, excluded_players="yuu"))
        self.assertFalse(is_target_excluded(t_koala, excluded_alliances="OTHER", excluded_players="Bob"))

        with tempfile.TemporaryDirectory() as tmp:
            store = DeadFarmStore(Path(tmp) / "df.sqlite3")
            server = "https://rog.x1.asia.travian.com"
            store.upsert_candidate(
                server,
                DeadFarmCandidate(10615, 108, 90, 2, "07/1307", 500, "Yuu", 77, "KOALA", 300, 3, 10.0),
            )
            # Excluded from scouting
            scouts = plan_next_scouts(store, server, excluded_alliances=["KOALA"])
            self.assertEqual(scouts, [])
            # Active excluded target in auto-dead-probe emits deactivate
            store.update_target(server, 10615, state=STATE_SCOUTED_READY)
            sync = build_tiered_sync_plan(
                store,
                server,
                existing_list_names={"auto-dead-probe"},
                existing_slots_by_vid={10615: {"list_name": "auto-dead-probe", "active": True, "unit": "t5", "troops": 20}},
                trust_live_slots=True,
                excluded_village_ids={10615},
            )
            self.assertEqual(len(sync.actions), 1)
            self.assertEqual(sync.actions[0].action, "deactivate")

    # Item 5: 1-hour recent raid report fast-track vs >1h rejected vs loss pauses
    def test_recent_reports_fast_track_within_1h_reject_old_and_pause_on_loss(self):
        now = datetime(2026, 12, 20, 7, 48, 0)
        # Live-style HTML from 01 (-68|-117): 07:41 win_no_loss + 07:40 scout failed
        html_ok = """
        <table>
          <tr><td>
            <img class="iReport iReport1" alt="攻擊者獲得勝利且並無任何損失">
            <a href="/report?id=125735004&amp;aid=19">今天, 07:41</a>
            <a href="/report?id=125735004&amp;aid=19"><img alt="550/600" class="reportInfoIcon reportInfo carry half"></a>
          </td></tr>
          <tr><td>
            <img class="iReport iReport17" alt="偵查失敗">
            <a href="/report?id=156492352|255013ee">今天, 07:40</a>
          </td></tr>
        </table>
        """
        entries = parse_position_reports_html(html_ok, now_dt=now)
        dec = evaluate_recent_reports(entries, max_age_minutes=60.0)
        self.assertEqual(dec.decision, "fast_track")
        self.assertEqual(dec.report_href, "/report?id=125735004&aid=19")
        self.assertEqual(dec.carry, 600)

        # Older than 1 hour (> 60 min): rejected
        html_old = """
        <table><tr><td>
          <img class="iReport iReport1" alt="Won without losses">
          <a href="/report?id=125700000&amp;aid=19">今天, 06:30</a>
        </td></tr></table>
        """
        dec_old = evaluate_recent_reports(parse_position_reports_html(html_old, now_dt=now), max_age_minutes=60.0)
        self.assertEqual(dec_old.decision, "none")

        # Recent report with attacker losses (iReport2): pause_loss
        html_loss = """
        <table>
          <tr><td>
            <img class="iReport iReport2" alt="Won with losses">
            <a href="/report?id=125735999&amp;aid=19">今天, 07:45</a>
          </td></tr>
          <tr><td>
            <img class="iReport iReport1" alt="Won without losses">
            <a href="/report?id=125735004&amp;aid=19">今天, 07:41</a>
          </td></tr>
        </table>
        """
        dec_loss = evaluate_recent_reports(parse_position_reports_html(html_loss, now_dt=now), max_age_minutes=60.0)
        self.assertEqual(dec_loss.decision, "pause_loss")

        # Parse shared raid report (Hun 8 t4, 0 losses) & map to Hun and Teuton
        rep_html = """
        <div class="role attacker">
          <i class="tribeIcon bigTribe7"></i>
          <table><tbody class="units">
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>8</td><td>0</td><td>0</td></tr>
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
        </div>
        <div class="role defender"></div>
        """
        intel = parse_shared_raid_report_html(rep_html)
        self.assertIsNotNone(intel)
        self.assertEqual((intel.attacker_tribe, intel.unit, intel.troops, intel.total_losses), (7, "t4", 8, 0))
        self.assertEqual(map_prior_raid_troops(intel, 7, {"t4": 100}), ("t4", 8))
        # Cross-tribe Teuton t1 (atk 40 < 60) respects min 2 & carry 600 -> 10 t1
        self.assertEqual(map_prior_raid_troops(intel, 2, {"t1": 100}), ("t1", 10))

    def test_zero_loot_after_min_raids_marks_unprofitable_and_overview_parser(self):
        from travian.automations.dead_farm import parse_raid_overview_rows
        target = {
            "village_id": 8279,
            "x": 96,
            "y": 92,
            "tribe_id": 3,
            "population": 100,
            "state": STATE_SCOUTED_READY,
            "resources_json": '{"total": 4800}',
        }
        zero_metrics = RaidMetrics(
            village_id=8279,
            window_hours=24.0,
            raid_count=3,
            total_haul=0,
            avg_haul=0.0,
            avg_fill_ratio=0.0,
            any_red_or_yellow=False,
            last_raid_at=1000.0,
            last_raid_haul=0,
            last_raid_capacity=2400,
            last_raid_fill_ratio=0.0,
            last_raid_sword="green",
        )
        haul, src = estimate_raw_haul(target, zero_metrics, min_history_raids=2)
        self.assertEqual((haul, src), (0.0, "raid_history_zero"))

        parsed = parse_raid_overview_rows([
            {"rid": "101", "iconCls": "iReport iReport1", "carryAlt": "0/2400", "text": "10 raids DEMIRDEN"},
            {"rid": "102", "iconCls": "iReport iReport2", "carryAlt": "513/112600", "text": "10 raids 07/1307"},
            {"rid": "103", "iconCls": "iReport iReport17", "carryAlt": "", "text": "12 scouts X"},
        ])
        self.assertEqual(len(parsed), 2)
        self.assertEqual((parsed[0]["haul_total"], parsed[0]["carry_capacity"], parsed[0]["sword_color"]), (0, 2400, "green"))
        self.assertEqual((parsed[1]["haul_total"], parsed[1]["carry_capacity"], parsed[1]["sword_color"]), (513, 112600, "yellow"))




class TestUnderSurplusDeadFarmAddition(unittest.TestCase):
    def test_under_surplus_adds_qualified_targets_with_zero_or_low_troops(self):
        from travian.modules.dead_farm_combat import min_troops_for_unit
        from travian.modules.dead_farm_planner import (
            VillageSupply,
            plan_dead_farm_allocations,
        )

        # Case A: Village has 0 troops at home (all out raiding) -> still adds qualified targets
        v_empty = VillageSupply(
            village_id=101, name="10-Roman-3C", x=100, y=100, tribe=1, available_troops={}, population=500
        )
        t1 = {
            "village_id": 9001, "x": 103, "y": 100, "village_name": "dead1",
            "player_id": 1, "player_name": "p1", "alliance_id": None, "alliance_name": "",
            "population": 50, "state": "scouted_ready", "wall_level": 0, "residence_level": 0,
            "palace_level": 0, "command_center_level": 0, "has_defenders": 0,
            "resources_json": '{"wood": 4000, "clay": 4000, "iron": 4000, "crop": 4000}',
        }
        t2 = dict(t1, village_id=9002, x=104, y=100, village_name="dead2")
        plan_empty = plan_dead_farm_allocations(
            [t1, t2], [v_empty], max_wave_troops=50
        )
        self.assertEqual({o.target_village_id for o in plan_empty.allocations}, {9001, 9002})
        self.assertEqual(plan_empty.skipped_no_troops_ids, [])
        self.assertEqual(plan_empty.unprofitable_village_ids, [])
        for o in plan_empty.allocations:
            self.assertLessEqual(o.wave_troops, 50)
            self.assertGreaterEqual(o.wave_troops, min_troops_for_unit(1, o.unit))

        # Case B: Village has small roster of t1 only (not enough for committed_troops) -> prefers t1, obeys attack<60 -> >=2
        v_low = VillageSupply(
            village_id=102, name="11-Teuton-2C", x=100, y=100, tribe=2, available_troops={"t1": 3}, population=500
        )
        plan_low = plan_dead_farm_allocations(
            [t1, t2], [v_low], max_wave_troops=50
        )
        self.assertEqual({o.target_village_id for o in plan_low.allocations}, {9001, 9002})
        for o in plan_low.allocations:
            self.assertEqual(o.unit, "t1")
            self.assertGreaterEqual(o.wave_troops, 2)  # Teuton t1 attack=40 < 60 -> min 2
            self.assertLessEqual(o.wave_troops, 50)
        # Remaining surplus never goes negative
        self.assertGreaterEqual(plan_low.remaining_surplus[102]["t1"], 0)

        # Case C: Global dedupe & alliance exclusion still block excluded targets even when allow_under_surplus=True
        t_excl = dict(t1, village_id=9003, x=105, y=100, alliance_name="FRIENDLY")
        plan_excl = plan_dead_farm_allocations(
            [t1, t_excl],
            [v_empty],
            excluded_coords={(103, 100)},
            excluded_alliances=["FRIENDLY"],
        )
        self.assertEqual(plan_excl.allocations, [])

    def test_fast_track_map_prior_raid_troops_allows_under_surplus(self):
        from travian.modules.dead_farm_recent import SharedRaidIntel, map_prior_raid_troops

        intel = SharedRaidIntel(
            attacker_tribe=7, unit="t4", troops=8, total_losses=0, total_carry=840
        )
        # Village has 0 troops at home -> still maps to valid standard raiding unit
        mapped_empty = map_prior_raid_troops(intel, raider_tribe=7, available_troops={}, max_wave_troops=50)
        self.assertIsNotNone(mapped_empty)
        self.assertEqual(mapped_empty, ("t4", 8))

        # Cross-tribe village with low t1 roster (Teuton t1 attack=40 < 60 -> min 2)
        mapped_low = map_prior_raid_troops(intel, raider_tribe=2, available_troops={"t1": 1}, max_wave_troops=50)
        self.assertIsNotNone(mapped_low)
        self.assertEqual(mapped_low[0], "t1")
        self.assertGreaterEqual(mapped_low[1], 2)
        self.assertLessEqual(mapped_low[1], 50)



    def test_apply_tiered_sync_plan_deactivates_duplicate_active_probe_slot(self):
        from unittest.mock import patch
        from travian.automations.dead_farm import apply_tiered_sync_plan
        from travian.modules.dead_farm_sync import TieredSyncPlan

        farm_lists = [
            {"id": 2234, "name": "auto-dead-probe", "village_id": 16572},
            {"id": 2237, "name": "auto-dead-1-10", "village_id": 16572},
        ]
        slots = [
            {"list_id": 2234, "slot_id": 101, "x": 108, "y": 90, "active": True, "troops": {"t5": 1126}},
            {"list_id": 2237, "slot_id": 202, "x": 108, "y": 90, "active": True, "troops": {"t5": 59}},
        ]
        deactivated = []

        def fake_deactivate(_page, lid, sid):
            deactivated.append((lid, sid))

        with patch("travian.modules.farm_list.open_farm_lists"), patch("travian.modules.farm_list.deactivate_slot", side_effect=fake_deactivate):
            summary = apply_tiered_sync_plan(
                object(),
                16572,
                TieredSyncPlan(lists_to_create=[], actions=[]),
                farm_lists=farm_lists,
                slots=slots,
                dry_run=False,
            )
        self.assertEqual(deactivated, [(2234, 101)])
        self.assertEqual(summary["deactivated"], 1)



    def test_high_wall_exceeding_probe_cap_is_rejected_and_tiered_uses_100_cap(self):
        from travian.modules.dead_farm_planner import (
            RaidMetrics,
            VillageSupply,
            plan_per_village_dead_farms,
        )

        v10 = VillageSupply(
            village_id=16572, name="10-Roman-3C", x=90, y=100, tribe=1,
            available_troops={"t5": 500}, population=800,
        )
        # Wall=20 target like (76|112) needing >50 troops for zero losses -> must NOT enter probe (>50)
        t_wall20 = {
            "village_id": 11827, "x": 76, "y": 112, "village_name": "O",
            "player_id": 10, "player_name": "p10", "alliance_id": None, "alliance_name": "",
            "population": 300, "state": "scouted_ready", "wall_level": 20, "residence_level": 0,
            "palace_level": 0, "command_center_level": 0, "has_defenders": 0,
            "resources_json": '{"wood": 15214, "clay": 50740, "iron": 30125, "crop": 75406, "total": 171485}',
        }
        # Tiered target with 3 raids and 6000 avg haul -> allowed up to max_wave_troops=100 (e.g. 60 t5)
        t_tiered = {
            "village_id": 10615, "x": 108, "y": 90, "village_name": "07/1307",
            "player_id": 11, "player_name": "p11", "alliance_id": None, "alliance_name": "",
            "population": 100, "state": "scouted_ready", "wall_level": 0, "residence_level": 0,
            "palace_level": 0, "command_center_level": 0, "has_defenders": 0,
            "resources_json": '{"wood": 50000, "clay": 50000, "iron": 50000, "crop": 50000, "total": 200000}',
        }
        metrics = {
            10615: RaidMetrics(village_id=10615, window_hours=24.0, raid_count=3, total_haul=18000, avg_haul=6000.0, avg_fill_ratio=0.9, any_red_or_yellow=False, last_raid_at=1000.0, last_raid_haul=6000, last_raid_capacity=6000, last_raid_fill_ratio=1.0, last_raid_sword='green'),
        }
        plans = plan_per_village_dead_farms(
            [t_wall20, t_tiered],
            [v10],
            raid_villages="10-Roman-3C",
            raid_metrics_by_vid=metrics,
            probe_min_raids=3,
            max_probe_wave_troops=50,
            max_wave_troops=100,
        )
        p10 = plans[16572]
        # Wall=20 target must NOT be in probe_allocations; it is rejected as unprofitable (exceeds cap)
        self.assertNotIn(11827, {o.target_village_id for o in p10.probe_allocations})
        self.assertIn(11827, p10.unprofitable_village_ids)
        # Tiered target gets wave_troops <= 100 (and can exceed 50 because tiered cap is 100)
        tiered_opts = [o for o in p10.tiered_allocations if o.target_village_id == 10615]
        self.assertEqual(len(tiered_opts), 1)
        self.assertGreater(tiered_opts[0].wave_troops, 50)
        self.assertLessEqual(tiered_opts[0].wave_troops, 100)




class TestRaidingUnitSelection(unittest.TestCase):
    def test_unsuitable_units_never_chosen_even_if_abundant(self):
        from travian.modules.dead_farm_combat import is_raiding_unit, RAIDING_UNITS_BY_TRIBE
        from travian.modules.dead_farm_planner import VillageSupply, plan_dead_farm_allocations
        from travian.modules.dead_farm_recent import SharedRaidIntel, map_prior_raid_troops

        self.assertEqual(RAIDING_UNITS_BY_TRIBE[1], frozenset({"t1", "t3", "t5", "t6"}))
        self.assertFalse(is_raiding_unit(1, "t2"))  # Roman Praetorian
        self.assertFalse(is_raiding_unit(2, "t2"))  # Teuton Spearman
        self.assertFalse(is_raiding_unit(3, "t1"))  # Gaul Phalanx
        self.assertFalse(is_raiding_unit(7, "t2"))  # Hun Bowman
        self.assertFalse(is_raiding_unit(7, "t3"))  # Hun scout
        self.assertTrue(is_raiding_unit(7, "t5"))

        target = {
            "village_id": 9101, "x": 3, "y": 0, "village_name": "dead", "player_id": 1,
            "player_name": "p", "alliance_id": None, "alliance_name": "", "population": 50,
            "state": "scouted_ready", "wall_level": 0, "residence_level": 0, "palace_level": 0,
            "command_center_level": 0, "has_defenders": 0,
            "resources_json": '{"wood": 4000, "clay": 4000, "iron": 4000, "crop": 4000}',
        }
        # Hun village with 5000 bowmen (t2) and only a few steppe riders (t4)
        hun = VillageSupply(village_id=201, name="08", x=0, y=0, tribe=7,
                            available_troops={"t2": 5000, "t4": 30}, population=800)
        plan = plan_dead_farm_allocations([target], [hun])
        self.assertEqual(len(plan.allocations), 1)
        self.assertNotEqual(plan.allocations[0].unit, "t2")
        self.assertIn(plan.allocations[0].unit, {"t4"})

        # Teuton village whose only troops are spearmen: falls back to a suitable Teuton raider, never t2
        teu = VillageSupply(village_id=202, name="11", x=0, y=0, tribe=2,
                            available_troops={"t2": 3000}, population=500)
        plan2 = plan_dead_farm_allocations([target], [teu])
        for o in plan2.allocations:
            self.assertNotEqual(o.unit, "t2")
            self.assertTrue(is_raiding_unit(2, o.unit))

        intel = SharedRaidIntel(attacker_tribe=7, unit="t2", troops=20, total_losses=0, total_carry=600)
        mapped = map_prior_raid_troops(intel, raider_tribe=7, available_troops={"t2": 5000, "t5": 0})
        self.assertIsNotNone(mapped)
        self.assertNotEqual(mapped[0], "t2")

    def test_unit_selection_matches_village_inventory_and_efficiency(self):
        from travian.modules.dead_farm_combat import raiding_unit_score
        from travian.modules.dead_farm_planner import VillageSupply, plan_dead_farm_allocations

        target = {
            "village_id": 9201, "x": 4, "y": 0, "village_name": "dead", "player_id": 1,
            "player_name": "p", "alliance_id": None, "alliance_name": "", "population": 50,
            "state": "scouted_ready", "wall_level": 0, "residence_level": 0, "palace_level": 0,
            "command_center_level": 0, "has_defenders": 0,
            "resources_json": '{"wood": 3000, "clay": 3000, "iron": 3000, "crop": 3000}',
        }
        # Roman village that trains Imperatoris (t5): choose t5 over slow infantry
        roman = VillageSupply(village_id=301, name="10-Roman-3C", x=0, y=0, tribe=1,
                              available_troops={"t1": 800, "t5": 300}, population=900)
        plan = plan_dead_farm_allocations([target], [roman])
        self.assertEqual(plan.allocations[0].unit, "t5")
        self.assertGreater(raiding_unit_score(1, "t5"), raiding_unit_score(1, "t1"))

        # Hun village whose cavalry is all away (home 0) but roster shows it owns t5:
        # still pick t5 (owned, best haul rate), not a unit it does not train.
        hun_away = VillageSupply(village_id=302, name="09-3C", x=0, y=0, tribe=7,
                                 available_troops={}, roster_troops={"t4": 8000, "t5": 2300, "t6": 2400},
                                 population=900)
        plan2 = plan_dead_farm_allocations([target], [hun_away])
        self.assertEqual(len(plan2.allocations), 1)
        self.assertIn(plan2.allocations[0].unit, {"t4", "t5", "t6"})
        self.assertEqual(plan2.allocations[0].unit, "t5")  # 105 carry * 15 speed / 2 upkeep is best

        # Village owning only clubswinger-like infantry uses that owned suitable unit
        teu = VillageSupply(village_id=303, name="11-Teuton-2C", x=0, y=0, tribe=2,
                            available_troops={"t1": 400}, roster_troops={"t1": 400}, population=500)
        plan3 = plan_dead_farm_allocations([target], [teu])
        self.assertEqual(plan3.allocations[0].unit, "t1")

    def test_existing_slot_with_different_unit_is_updated_in_game(self):
        from unittest.mock import patch
        from travian.automations.dead_farm import apply_tiered_sync_plan
        from travian.modules.dead_farm_sync import TieredSlotAction, TieredSyncPlan

        farm_lists = [{"id": 2236, "name": "auto-dead-probe", "village_id": 17314}]
        slots = [{"list_id": 2236, "slot_id": 55, "x": -63, "y": 66, "active": True, "troops": {"t1": 50}}]
        action = TieredSlotAction(
            action="update_troops", village_id=1, x=-63, y=66, from_list="auto-dead-probe",
            to_list="auto-dead-probe", unit="t5", troops=50, active=True, efficiency_ratio=None, reason="t",
        )
        calls = []

        def fake_update(page, lid, sid, lname, **kw):
            calls.append((lid, sid, kw.get("unit"), kw.get("troops")))
            return True

        with patch("travian.modules.farm_list.open_farm_lists"), \
             patch("travian.automations.dead_farm._update_slot_troops_ui", side_effect=fake_update):
            apply_tiered_sync_plan(object(), 17314, TieredSyncPlan(lists_to_create=[], actions=[action]),
                                   farm_lists=farm_lists, slots=slots, dry_run=False)
        self.assertEqual(calls, [(2236, 55, "t5", 50)])



    def test_live_sync_prefers_active_slot_over_inactive_copy(self):
        from travian.automations import dead_farm as df

        class FakeDB:
            def __init__(self):
                self.rows = {}

            def update_target(self, server, vid, **kw):
                self.rows[vid] = kw

        db = FakeDB()
        df._LIVE_SYNC_SEEN.clear()
        df._sync_live_slot_state(db, "s", 5, "auto-dead-1-10", True, "auto-dead-pending", "auto-dead-failed")
        df._sync_live_slot_state(db, "s", 5, "auto-dead-probe", False, "auto-dead-pending", "auto-dead-failed")
        self.assertEqual(db.rows[5], {"farm_list_name": "auto-dead-1-10", "slot_active": 1})
        df._LIVE_SYNC_SEEN.clear()
        df._sync_live_slot_state(db, "s", 6, "auto-dead-probe", False, "auto-dead-pending", "auto-dead-failed")
        df._sync_live_slot_state(db, "s", 6, "auto-dead-failed", False, "auto-dead-pending", "auto-dead-failed")
        self.assertEqual(db.rows[6]["farm_list_name"], "auto-dead-failed")


if __name__ == "__main__":
    unittest.main()
