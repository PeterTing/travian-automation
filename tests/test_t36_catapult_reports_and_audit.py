"""T-36 regression tests: catapult reports, scout cranny/void-tag parsing, full-haul upsize,
active-holder stability, and Telegram player_pause alert accuracy."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from travian.modules.dead_farm_catapult import (
    apply_catapult_battle_report,
    parse_catapult_battle_report_html,
)
from travian.modules.dead_farm_map import DeadFarmStore, RaidMetrics
from travian.modules.dead_farm_planner import (
    DeadFarmOption,
    PerVillagePlan,
    VillageSupply,
    estimate_raw_haul,
    rebalance_surplus_blocked_allocations,
)
from travian.modules.dead_farm_player_pause import (
    REASON_LABELS,
    ensure_player_lock_schema,
    run_player_troop_pause,
)
from travian.modules.dead_farm_scout import (
    STATE_SCOUT_FAILED_INACTIVE,
    apply_scout_report,
    parse_scout_report_html,
)

SERVER = "https://rog.x1.asia.travian.com"


class _FakeDBTestCase(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.db_path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        self.store = DeadFarmStore(self.db_path)

    def tearDown(self) -> None:
        try:
            os.remove(self.db_path)
        except OSError:
            pass


def _make_battle_html(*, attacker_lost: int, defenders_sent: int, defenders_lost: int, info_text: str) -> str:
    return f"""
    <div id="reportWrapper">
      <div class="role attacker">
        <div class="troopHeadline"><span>Attacker</span></div>
        <table id="attacker">
          <tbody class="units">
            <tr><th></th><td><img class="unit u21" /></td><td><img class="unit u28" /></td></tr>
            <tr><th>軍隊</th><td>10</td><td>5</td></tr>
          </tbody>
          <tbody class="units last">
            <tr><th>傷亡</th><td>{attacker_lost}</td><td>0</td></tr>
          </tbody>
        </table>
        <div class="additionalInformation"><p>{info_text}</p></div>
      </div>
      <div class="role defender">
        <div class="troopHeadline"><span>Defender</span></div>
        <table class="defender">
          <tbody class="units">
            <tr><th></th><td><img class="unit u1" /></td></tr>
            <tr><th>軍隊</th><td>{defenders_sent}</td></tr>
          </tbody>
          <tbody class="units last">
            <tr><th>傷亡</th><td>{defenders_lost}</td></tr>
          </tbody>
        </table>
      </div>
    </div>
    """


class TestCatapultReportParsingAndLockout(_FakeDBTestCase):
    def test_mixed_trad_simp_residence_destroyed_and_void_tag_defender_separation(self) -> None:
        html = _make_battle_html(
            attacker_lost=1, defenders_sent=20, defenders_lost=20, info_text="行宮等级 1被摧毁"
        )
        rep = parse_catapult_battle_report_html(html)
        self.assertEqual(rep.sword_color, "yellow")
        self.assertEqual({o.building_type: o.new_level for o in rep.outcomes}.get("residence"), 0)
        self.assertTrue(rep.has_defenders)
        self.assertEqual(rep.defenders, {"t1": 20})
        self.assertEqual(rep.attacker_lost_total, 1)

    def test_passive_yellow_sword_zero_defenders_does_not_lock_player(self) -> None:
        ensure_player_lock_schema(self.store)
        html = _make_battle_html(
            attacker_lost=1, defenders_sent=0, defenders_lost=0, info_text="行宮等級 1 已被摧毀"
        )
        rep = parse_catapult_battle_report_html(html)
        self.assertEqual(rep.sword_color, "yellow")
        self.assertFalse(rep.has_defenders)
        self.assertFalse(rep.defender_unknown)
        self.assertEqual({o.building_type: o.new_level for o in rep.outcomes}.get("residence"), 0)

        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets (server, village_id, x, y, player_id, player_name, state, residence_level, updated_at) "
                "VALUES (?, 16420, 5, 66, 999, 'TargetPlayer', 'scouted_ready', 1, 1000.0)",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO catapult_missions (server, source_village_id, target_village_id, target_x, target_y, "
                "building_type, building_gid, initial_level, catapults_sent, sent_at, eta_at, status, updated_at) "
                "VALUES (?, 18059, 16420, 5, 66, 'residence', 25, 1, 5, 1000, 1100, 'in_flight', 1000.0)",
                (SERVER,),
            )
        out = apply_catapult_battle_report(
            self.store, SERVER, 16420, rep, report_id="157999001", own_player_ids={1632}, now=1200.0
        )
        self.assertFalse(out["troop_lockout"])
        self.assertEqual(out["updated"].get("residence"), 0)

        with self.store._connect() as conn:
            m = conn.execute("SELECT status, result_level, report_id FROM catapult_missions WHERE target_village_id=16420").fetchone()
            self.assertEqual(m["status"], "completed")
            self.assertEqual(m["result_level"], 0)
            self.assertEqual(m["report_id"], "157999001")
            lock_cnt = conn.execute("SELECT COUNT(*) FROM player_troop_lockouts WHERE player_id=999").fetchone()[0]
            self.assertEqual(lock_cnt, 0)

    def test_catapult_defenders_records_lockout(self) -> None:
        html = _make_battle_html(
            attacker_lost=1, defenders_sent=20, defenders_lost=20, info_text="行宮等级 1被摧毁"
        )
        rep = parse_catapult_battle_report_html(html)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets (server, village_id, x, y, player_id, player_name, state, residence_level, updated_at) "
                "VALUES (?, 19796, 78, 107, 1727, 'Palomides', 'scouted_ready', 1, 1000.0)",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO catapult_missions (server, source_village_id, target_village_id, target_x, target_y, "
                "building_type, building_gid, initial_level, catapults_sent, sent_at, eta_at, status, updated_at) "
                "VALUES (?, 18059, 19796, 78, 107, 'residence', 25, 1, 5, 1000, 1100, 'awaiting_rescout', 1000.0)",
                (SERVER,),
            )
        out = apply_catapult_battle_report(
            self.store, SERVER, 19796, rep, report_id="157450105", own_player_ids={1632}, now=1200.0
        )
        self.assertTrue(out["troop_lockout"])
        self.assertEqual(out["lockout_reason"], "catapult_defenders")
        with self.store._connect() as conn:
            lock = conn.execute("SELECT reason, incident_key FROM player_troop_lockouts WHERE player_id=1727").fetchone()
            self.assertIsNotNone(lock)
            self.assertEqual(lock["reason"], "catapult_defenders")
            self.assertEqual(lock["incident_key"], "catapult:157450105:19796")


class TestScoutCrannyAndDedupe(_FakeDBTestCase):
    def test_cranny_and_lootable_parsing_and_zero_lootable_retirement(self) -> None:
        html_with_loot = """
        <div id="reportWrapper">
          <div class="goods">
            <div class="resources">
              <div class="inlineIcon resource"><i class="r1"></i><span class="value">4823</span></div>
              <div class="inlineIcon resource"><i class="r2"></i><span class="value">4542</span></div>
              <div class="inlineIcon resource"><i class="r3"></i><span class="value">5948</span></div>
              <div class="inlineIcon resource"><i class="r4"></i><span class="value">2752</span></div>
            </div>
            <div class="carry"><i class="carry half"></i><span class="value">17265</span></div>
            <div class="cranny"><i class="building_small g23 type23"></i><span class="value">200</span></div>
          </div>
        </div>
        """
        rep = parse_scout_report_html(html_with_loot, report_id="157426547")
        self.assertEqual(rep.total_resources, 18065)
        self.assertEqual(rep.cranny_capacity, 200)
        self.assertEqual(rep.lootable_resources, 17265)

        html_zero_loot = """
        <div id="reportWrapper">
          <div class="goods">
            <div class="resources">
              <div class="inlineIcon resource"><i class="r1"></i><span class="value">100</span></div>
              <div class="inlineIcon resource"><i class="r2"></i><span class="value">100</span></div>
              <div class="inlineIcon resource"><i class="r3"></i><span class="value">100</span></div>
              <div class="inlineIcon resource"><i class="r4"></i><span class="value">100</span></div>
            </div>
            <div class="carry"><i class="carry empty"></i><span class="value">0</span></div>
            <div class="cranny"><i class="building_small g23 type23"></i><span class="value">2000</span></div>
          </div>
        </div>
        """
        rep0 = parse_scout_report_html(html_zero_loot, report_id="157999002")
        self.assertEqual(rep0.lootable_resources, 0)
        self.assertEqual(rep0.cranny_capacity, 2000)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO dead_farm_targets (server, village_id, x, y, player_id, player_name, state, updated_at) "
                "VALUES (?, 20999, 10, 10, 500, 'CrannyGuy', 'scout_sent', 1000.0)",
                (SERVER,),
            )
        tr = apply_scout_report(self.store, SERVER, 20999, rep0, now=1000.0)
        self.assertEqual(tr.new_state, STATE_SCOUT_FAILED_INACTIVE)
        with self.store._connect() as conn:
            row = conn.execute("SELECT state, fail_reason FROM dead_farm_targets WHERE village_id=20999").fetchone()
            self.assertEqual(row["state"], STATE_SCOUT_FAILED_INACTIVE)
            self.assertTrue(str(row["fail_reason"]).startswith("zero_haul_cranny:"))

    def test_record_scout_report_deduplicates_by_report_id(self) -> None:
        self.store.record_scout_report(
            SERVER, 20112, scout_type="resources", total_resources=18065, report_id="157426547", created_at=1000.0
        )
        self.store.record_scout_report(
            SERVER, 20112, scout_type="resources", total_resources=18065, report_id="157426547", created_at=1005.0
        )
        with self.store._connect() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM scout_reports WHERE server=? AND village_id=20112 AND report_id='157426547'",
                (SERVER,),
            ).fetchone()[0]
        self.assertEqual(cnt, 1)


class TestPlannerUpsizeAndRebalanceStability(unittest.TestCase):
    def test_estimate_raw_haul_uses_lootable_and_upsizes_on_full_streak(self) -> None:
        t = {"resources_json": json.dumps({"total": 18065, "cranny": 200, "lootable": 17265}), "population": 100}
        haul, src = estimate_raw_haul(t, None)
        self.assertEqual(src, "scout_estimate")
        self.assertAlmostEqual(haul, 17265 * 0.5, places=1)

        m = RaidMetrics(
            village_id=1001,
            window_hours=168.0,
            raid_count=5,
            total_haul=1875,
            avg_haul=375.0,
            avg_fill_ratio=1.0,
            any_red_or_yellow=False,
            last_raid_at=1000.0,
            last_raid_haul=375,
            last_raid_capacity=375,
            last_raid_fill_ratio=1.0,
            last_raid_sword="green",
            steady_haul=375.0,
            recent_avg_fill_ratio=1.0,
            recent_full_streak=2,
        )
        haul2, src2 = estimate_raw_haul(t, m)
        self.assertEqual(src2, "raid_history_full_upsize")
        self.assertAlmostEqual(haul2, 375.0 * 1.35, places=1)

    def test_rebalance_keeps_existing_active_holder_stable(self) -> None:
        opt = DeadFarmOption(
            target_village_id=1001,
            target_x=10,
            target_y=10,
            source_village_id=200,
            source_village_name="Holder",
            tribe=3,
            unit="t4",
            category="auto-dead-1-10",
            n_min=2,
            wave_troops=5,
            waves_in_flight=1,
            committed_troops=5,
            distance=15.0,
            round_trip_hr=1.0,
            tied_up_crop=10.0,
            expected_haul=300.0,
            haul_source="raid_history",
            efficiency_ratio=1.5,
            net_resources_per_hr=290.0,
            marginal_yield_per_troop_hr=58.0,
            off_loss_rate=0.0,
        )
        v100 = VillageSupply(village_id=100, name="Near", x=11, y=11, tribe=3, available_troops={"t4": 100})
        v200 = VillageSupply(village_id=200, name="Holder", x=20, y=20, tribe=3, available_troops={"t4": 50})
        plans = {
            100: PerVillagePlan(source_village_id=100, source_village_name="Near", scout_village_id=100, scout_village_name="Near", probe_allocations=[], tiered_allocations=[], unprofitable_village_ids=[], skipped_no_troops_ids=[], remaining_surplus={"t4": 100}),
            200: PerVillagePlan(source_village_id=200, source_village_name="Holder", scout_village_id=200, scout_village_name="Holder", probe_allocations=[], tiered_allocations=[opt], unprofitable_village_ids=[], skipped_no_troops_ids=[], remaining_surplus={"t4": 45}),
        }
        targets = {1001: {"village_id": 1001, "x": 10, "y": 10, "population": 100, "resources_json": "{}"}}
        budgets = {100: {"t4": 100}, 200: {"t4": 50}}
        current_active = {200: {1001: True}}
        new_plans, moves = rebalance_surplus_blocked_allocations(
            plans,
            [v100, v200],
            targets,
            budgets,
            current_active,
            holders={1001: 200},
        )
        self.assertEqual(len(moves), 0)
        self.assertEqual(len(new_plans[200].tiered_allocations), 1)
        self.assertEqual(new_plans[200].tiered_allocations[0].source_village_id, 200)


class TestTelegramPlayerPauseAudit(_FakeDBTestCase):
    def test_silent_backfill_closed_and_prerecorded_catapult_lockout_notifies_once(self) -> None:
        ensure_player_lock_schema(self.store)
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots (server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-21', 19796, 1, 78, 107, 1, 'V1', 1727, 'Palomides', 0, '', 200, 0)",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO village_snapshots (server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-21', 15000, 2, -99, 40, 1, 'V2', 623, 'ShipArrow', 0, '', 150, 0)",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO player_troop_lockouts (server, player_id, player_name, trigger_village_id, trigger_x, trigger_y, "
                "reason, incident_key, locked_at, notified_at, notify_status) "
                "VALUES (?, 623, 'ShipArrow', 15000, -99, 40, 'sword_loss', 'p623:old_backfill', 1000.0, NULL, 'silent_backfill_no_active_rows')",
                (SERVER,),
            )
            conn.execute(
                "INSERT INTO player_troop_lockouts (server, player_id, player_name, trigger_village_id, trigger_x, trigger_y, "
                "reason, incident_key, locked_at, notified_at, notify_status) "
                "VALUES (?, 1727, 'Palomides', 19796, 78, 107, 'catapult_defenders', 'catapult:157450105:19796', 1995.0, NULL, NULL)",
                (SERVER,),
            )

        sent_messages: list[str] = []
        summary = run_player_troop_pause(
            page=None,
            store=self.store,
            server=SERVER,
            farm_lists=[],
            slots=[],
            own_player_ids={1632},
            dry_run=False,
            now=2000.0,
            sender=sent_messages.append,
        )
        self.assertEqual(summary["alerts_sent"], 1)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("Palomides", sent_messages[0])
        self.assertIn("(78|107)", sent_messages[0])
        self.assertIn(REASON_LABELS["catapult_defenders"], sent_messages[0])
        self.assertNotIn("ShipArrow", sent_messages[0])

        summary2 = run_player_troop_pause(
            page=None,
            store=self.store,
            server=SERVER,
            farm_lists=[],
            slots=[],
            own_player_ids={1632},
            dry_run=False,
            now=2010.0,
            sender=sent_messages.append,
        )
        self.assertEqual(summary2["alerts_sent"], 0)
        self.assertEqual(len(sent_messages), 1)


if __name__ == "__main__":
    unittest.main()
