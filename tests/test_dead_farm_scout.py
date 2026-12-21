"""Unit tests for dead_farm_scout: report parsing, 2-stage state machine, and failed inactive list."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_CANDIDATE,
    STATE_SCOUTED_READY,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUT_RES_QUEUED,
    apply_scout_report,
    build_farm_list_sync_plan,
    parse_scout_report_html,
    plan_next_scouts,
)


DEFENSE_CLEAN_HTML_EN = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>5</td><td>0</td></tr>
    <tr class="casualties"><td>Casualties</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <div class="info">City Wall Level 4, Residence Level 5</div>
</div>
"""

DEFENSE_CLEAN_HTML_ZH = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>3</td></tr>
    <tr class="casualties"><td>陣亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <div class="info">沒有防禦建築</div>
</div>
"""

DEFENSE_WITH_TROOPS_HTML = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>5</td></tr>
    <tr class="casualties"><td>Casualties</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>Troops</td><td>12</td><td>0</td><td>0</td><td>3</td></tr>
  </table>
  <div class="info">Earth Wall Level 7</div>
</div>
"""

SCOUT_ALL_DEAD_HTML = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>5</td></tr>
    <tr class="casualties"><td>Casualties</td><td>0</td><td>0</td><td>0</td><td>5</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>Troops</td><td>?</td><td>?</td><td>?</td><td>?</td></tr>
  </table>
</div>
"""

RESOURCE_CLEAN_HTML = """
<div id="reportWrapper">
  <table class="attacker">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>2</td></tr>
    <tr class="casualties"><td>Casualties</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <table class="defender">
    <tr class="units"><td>Troops</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
  </table>
  <div class="resources">
    <span class="r1">1,200</span>
    <span class="r2">800</span>
    <span class="r3">950</span>
    <span class="r4">1,050</span>
  </div>
</div>
"""


class ScoutReportParserTests(unittest.TestCase):
    def test_parse_defense_clean_en_and_zh(self):
        rep_en = parse_scout_report_html(DEFENSE_CLEAN_HTML_EN, report_id="r1")
        self.assertEqual(rep_en.scout_type, SCOUT_MODE_DEFENSE)
        self.assertEqual(rep_en.scout_sent, 5)
        self.assertEqual(rep_en.scout_lost, 0)
        self.assertFalse(rep_en.has_defenders)
        self.assertEqual(rep_en.wall_level, 4)
        self.assertEqual(rep_en.residence_level, 5)

        rep_zh = parse_scout_report_html(DEFENSE_CLEAN_HTML_ZH, report_id="r2")
        self.assertEqual(rep_zh.scout_sent, 3)
        self.assertEqual(rep_zh.scout_lost, 0)
        self.assertFalse(rep_zh.has_defenders)
        self.assertEqual(rep_zh.wall_level, 0)
        self.assertEqual(rep_zh.residence_level, 0)

    def test_parse_defenders_and_scout_losses(self):
        rep = parse_scout_report_html(DEFENSE_WITH_TROOPS_HTML)
        self.assertEqual(rep.scout_sent, 5)
        self.assertEqual(rep.scout_lost, 1)
        self.assertTrue(rep.has_defenders)
        self.assertEqual(rep.defenders, {"t1": 12, "t4": 3})
        self.assertEqual(rep.wall_level, 7)

    def test_parse_all_scouts_killed(self):
        rep = parse_scout_report_html(SCOUT_ALL_DEAD_HTML)
        self.assertEqual(rep.scout_type, "failed")
        self.assertEqual(rep.scout_sent, 5)
        self.assertEqual(rep.scout_lost, 5)
        self.assertTrue(rep.defender_unknown)

    def test_parse_resource_report(self):
        rep = parse_scout_report_html(RESOURCE_CLEAN_HTML)
        self.assertEqual(rep.scout_type, SCOUT_MODE_RESOURCES)
        self.assertEqual(rep.wood, 1200)
        self.assertEqual(rep.clay, 800)
        self.assertEqual(rep.iron, 950)
        self.assertEqual(rep.crop, 1050)
        self.assertEqual(rep.total_resources, 4000)

    def test_parse_all_six_tribes_tw_wall_names(self):
        cases = [
            ("城牆 等級 10", 10),         # Tribe 1 Romans
            ("土牆 等級 5", 5),           # Tribe 2 Teutons
            ("木牆 等級 10", 10),         # Tribe 3 Gauls (actual Travian TW)
            ("木柵欄 等級 4", 4),         # Tribe 3 Gauls (legacy/variant)
            ("石墻 等級 8", 8),           # Tribe 6 Egyptians (actual Travian TW U+5899)
            ("石牆 等級 6", 6),           # Tribe 6 Egyptians (standard U+7246)
            ("臨時的墻 等級 18", 18),     # Tribe 7 Huns (actual Travian TW with 的 + U+5899)
            ("臨時城牆 等級 3", 3),       # Tribe 7 Huns (legacy/variant)
            ("防禦牆 等級 3", 3),         # Tribe 8 Spartans
        ]
        for wall_txt, expected_lv in cases:
            html = f"""
            <div class="report">
              <table class="attacker">
                <tr class="units"><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
                <tr class="casualties"><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
              </table>
              <div class="info">資訊 行宮 等級 1 集結點 等級 1 {wall_txt}</div>
              <table class="defender">
                <tr class="units"><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
              </table>
            </div>
            """
            rep = parse_scout_report_html(html, report_id="tw-wall")
            self.assertEqual(rep.scout_type, SCOUT_MODE_DEFENSE, wall_txt)
            self.assertEqual(rep.wall_level, expected_lv, wall_txt)
            self.assertEqual(rep.residence_level, 1, wall_txt)


class TwoStageScoutStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "dead_farms.sqlite3")
        self.server = "https://ts6.x1.international.travian.com"
        self.cand = DeadFarmCandidate(
            village_id=101,
            x=10,
            y=10,
            tribe_id=1,
            village_name="Dead1",
            player_id=501,
            player_name="DeadPlayer",
            alliance_id=None,
            alliance_name=None,
            population=120,
            inactive_days=3,
            distance=5.0,
        )
        self.store.upsert_candidate(self.server, self.cand, now=1000.0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_happy_path_wave1_then_wave2_keeps_slot_inactive(self):
        actions1 = plan_next_scouts(self.store, self.server, now=1001.0)
        self.assertEqual(len(actions1), 1)
        self.assertEqual(actions1[0].mode, SCOUT_MODE_DEFENSE)
        self.assertEqual(self.store.get_target(self.server, 101)["state"], STATE_SCOUT_DEF_QUEUED)

        tr1 = apply_scout_report(
            self.store, self.server, 101, parse_scout_report_html(DEFENSE_CLEAN_HTML_EN), now=1100.0
        )
        self.assertEqual(tr1.new_state, STATE_SCOUT_RES_QUEUED)
        self.assertEqual(tr1.next_scout_mode, SCOUT_MODE_RESOURCES)
        self.assertFalse(tr1.slot_active)

        actions2 = plan_next_scouts(self.store, self.server, now=1101.0)
        self.assertEqual(len(actions2), 1)
        self.assertEqual(actions2[0].mode, SCOUT_MODE_RESOURCES)

        tr2 = apply_scout_report(
            self.store, self.server, 101, parse_scout_report_html(RESOURCE_CLEAN_HTML), now=1200.0
        )
        self.assertEqual(tr2.new_state, STATE_SCOUTED_READY)
        self.assertIsNone(tr2.next_scout_mode)
        self.assertFalse(tr2.slot_active)

        target = self.store.get_target(self.server, 101)
        self.assertEqual(target["wall_level"], 4)
        self.assertEqual(target["residence_level"], 5)
        self.assertEqual(target["slot_active"], 0)

    def test_scout_failure_routes_to_failed_inactive_list_with_cooldown(self):
        plan_next_scouts(self.store, self.server, now=1001.0)
        tr = apply_scout_report(
            self.store,
            self.server,
            101,
            parse_scout_report_html(DEFENSE_WITH_TROOPS_HTML),
            now=2000.0,
            rescout_cooldown_hours=24.0,
            failed_list_name="auto-dead-failed",
        )
        self.assertEqual(tr.new_state, STATE_SCOUT_FAILED_INACTIVE)
        self.assertEqual(tr.farm_list_name, "auto-dead-failed")
        self.assertFalse(tr.slot_active)
        self.assertEqual(tr.fail_reason, "scout_losses")

        # Still inside cooldown -> not re-scouted
        self.assertEqual(plan_next_scouts(self.store, self.server, now=2000.0 + 12 * 3600), [])

        # After cooldown -> re-queued for Wave 1 defense scout
        re_actions = plan_next_scouts(self.store, self.server, now=2000.0 + 25 * 3600)
        self.assertEqual(len(re_actions), 1)
        self.assertEqual(re_actions[0].mode, SCOUT_MODE_DEFENSE)

    def test_farm_list_sync_plan_consolidates_failed_targets_inactive(self):
        cand2 = DeadFarmCandidate(
            village_id=102, x=11, y=10, tribe_id=1, village_name="Dead2",
            player_id=502, player_name="P2", alliance_id=None, alliance_name=None,
            population=80, inactive_days=3, distance=6.0,
        )
        self.store.upsert_candidate(self.server, cand2, now=1000.0)
        apply_scout_report(
            self.store, self.server, 101, parse_scout_report_html(SCOUT_ALL_DEAD_HTML), now=1500.0
        )

        plan = build_farm_list_sync_plan(
            self.store,
            self.server,
            existing_slots={101: ("auto-dead-pending", False)},
            pending_list_name="auto-dead-pending",
            failed_list_name="auto-dead-failed",
        )
        by_vid = {item.village_id: item for item in plan}
        self.assertEqual(by_vid[101].action, "move_to_failed_inactive")
        self.assertEqual(by_vid[101].target_list, "auto-dead-failed")
        self.assertEqual(by_vid[101].previous_list, "auto-dead-pending")
        self.assertFalse(by_vid[101].active)

        self.assertEqual(by_vid[102].action, "ensure_inactive")
        self.assertEqual(by_vid[102].target_list, "auto-dead-pending")
        self.assertFalse(by_vid[102].active)


if __name__ == "__main__":
    unittest.main()

