"""Regression tests for T-57: stop infinite defense re-scouting when no wall/defense buildings exist."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore
from travian.modules.dead_farm_scout import (
    ParsedScoutReport,
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUTED_READY,
    apply_scout_report,
    parse_scout_report_html,
    plan_next_scouts,
)
from travian.modules.observation_scout import run_observation_scouts


DEFENSE_NO_INFOS_HTML = """
<div id="reportWrapper" class="report">
  <div class="role attacker"></div>
  <table class="attacker">
    <tbody class="units">
      <tr><th class="role"></th><td>0</td><td>0</td><td>0</td><td>1</td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <div class="role defender"></div>
  <table class="defender">
    <tbody class="units">
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
    <a href="/position_details.php?x=-98&amp;y=14">愛愛愛愛</a>
  </table>
</div>
"""

DEFENSE_RALLY_ONLY_HTML = """
<div id="reportWrapper" class="report">
  <table class="attacker">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
      <tr><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <table class="additionalInformation">
    <tbody class="infos">
      <tr>
        <th>資訊</th>
        <td>
          <div><div class="inlineIconList resourceWrapper">
            <div class="inlineIcon resources" title="集結點"><i class="building_small tribe2 type16"></i><span class="value ">集結點 等級 <b>5</b></span></div>
          </div></div>
        </td>
      </tr>
    </tbody>
  </table>
  <table class="defender">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
    <a href="/position_details.php?x=11&amp;y=112">Jepe</a>
  </table>
</div>
"""

DEFENSE_RESIDENCE_NO_WALL_HTML = """
<div id="reportWrapper" class="report">
  <table class="attacker">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
      <tr><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <table class="additionalInformation">
    <tbody class="infos">
      <tr>
        <th>資訊</th>
        <td>
          <div><div class="inlineIconList resourceWrapper">
            <div class="inlineIcon resources" title="行宮"><i class="building_small tribe1 type25"></i><span class="value ">行宮 等級 <b>4</b></span></div>
            <div class="inlineIcon resources" title="集結點"><i class="building_small tribe1 type16"></i><span class="value ">集結點 等級 <b>1</b></span></div>
          </div></div>
        </td>
      </tr>
    </tbody>
  </table>
  <table class="defender">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
</div>
"""

MALFORMED_RESOURCE_INFOS_HTML = """
<div id="reportWrapper" class="report">
  <table class="attacker">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
      <tr><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <table class="additionalInformation">
    <tbody class="infos">
      <tr>
        <th>資源</th>
        <td>
          <div class="inlineIcon resources" title="木材"><i class="lumber"></i><span class="value ">?</span></div>
        </td>
      </tr>
    </tbody>
  </table>
  <table class="defender">
    <tbody class="units">
      <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
</div>
"""


class RepeatedDefenseScoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "dead_farms.sqlite3")
        self.server = "https://rog.x1.asia.travian.com"

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_target(self, vid: int, x: int, y: int, **updates):
        self.store.upsert_candidate(
            self.server,
            DeadFarmCandidate(
                village_id=vid, x=x, y=y, tribe_id=3,
                village_name="愛愛愛愛", player_id=3761, player_name="愛愛愛",
                alliance_id=None, alliance_name=None,
                population=26, inactive_days=3, distance=20.0,
            ),
            now=1000.0,
        )
        if updates:
            self.store.update_target(self.server, vid, **updates)

    def test_defense_report_without_infos_block_sets_zero_defenses(self):
        rep = parse_scout_report_html(DEFENSE_NO_INFOS_HTML, report_id="160363493")
        self.assertEqual(rep.scout_type, SCOUT_MODE_DEFENSE)
        self.assertEqual(rep.scout_sent, 1)
        self.assertEqual(rep.scout_lost, 0)
        self.assertEqual(rep.wall_level, 0)
        self.assertEqual(rep.residence_level, 0)
        self.assertEqual(rep.palace_level, 0)
        self.assertEqual(rep.command_center_level, 0)

    def test_defense_report_rally_only_sets_zero_defenses(self):
        rep = parse_scout_report_html(DEFENSE_RALLY_ONLY_HTML, report_id="160352330")
        self.assertEqual(rep.scout_type, SCOUT_MODE_DEFENSE)
        self.assertEqual(rep.wall_level, 0)
        self.assertEqual(rep.residence_level, 0)
        self.assertEqual(rep.palace_level, 0)
        self.assertEqual(rep.command_center_level, 0)

    def test_defense_report_with_residence_and_no_wall_parses_gid_and_zeros_absent(self):
        rep = parse_scout_report_html(DEFENSE_RESIDENCE_NO_WALL_HTML, report_id="158629329")
        self.assertEqual(rep.scout_type, SCOUT_MODE_DEFENSE)
        self.assertEqual(rep.wall_level, 0)
        self.assertEqual(rep.residence_level, 4)
        self.assertEqual(rep.palace_level, 0)
        self.assertEqual(rep.command_center_level, 0)

    def test_gid_wall_parsing_works_even_with_unknown_label_text(self):
        for gid in ("type31", "type32", "type33", "type42", "type43", "type47"):
            html = f"""
            <div class="report">
              <table class="attacker"><tbody class="units">
                <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
                <tr><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
              </tbody></table>
              <table><tbody class="infos"><tr><th>資訊</th><td>
                <div class="inlineIcon resources"><i class="building_small tribe6 {gid}"></i><span class="value ">UNKNOWN_LABEL <b>16</b></span></div>
              </td></tr></tbody></table>
              <table class="defender"><tbody class="units">
                <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
              </tbody></table>
            </div>
            """
            rep = parse_scout_report_html(html, report_id=f"gid-{gid}")
            self.assertEqual(rep.wall_level, 16, gid)
            self.assertEqual(rep.residence_level, 0, gid)
            self.assertEqual(rep.palace_level, 0, gid)
            self.assertEqual(rep.command_center_level, 0, gid)

    def test_gid_command_center_and_palace_parsing(self):
        html = """
        <div class="report">
          <table class="attacker"><tbody class="units">
            <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>1</td></tr>
            <tr><td>傷亡</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
          <table><tbody class="infos"><tr><th>資訊</th><td>
            <div class="inlineIcon resources"><i class="building_small tribe7 type44"></i><span class="value ">CMD <b>20</b></span></div>
            <div class="inlineIcon resources"><i class="building_small tribe7 type26"></i><span class="value ">PAL <b>3</b></span></div>
          </td></tr></tbody></table>
          <table class="defender"><tbody class="units">
            <tr><td>軍隊</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
        </div>
        """
        rep = parse_scout_report_html(html, report_id="gid-cc-pal")
        self.assertEqual(rep.command_center_level, 20)
        self.assertEqual(rep.palace_level, 3)
        self.assertEqual(rep.wall_level, 0)
        self.assertEqual(rep.residence_level, 0)

    def test_malformed_resource_infos_does_not_zero_defenses(self):
        rep = parse_scout_report_html(MALFORMED_RESOURCE_INFOS_HTML, report_id="bad-res")
        self.assertIsNone(rep.wall_level)
        self.assertIsNone(rep.residence_level)
        self.assertIsNone(rep.palace_level)
        self.assertIsNone(rep.command_center_level)

    def test_scouted_ready_target_is_not_requeued_after_clean_no_wall_defense_report(self):
        self._seed_target(
            18613, -98, 14,
            state=STATE_SCOUTED_READY,
            farm_list_name="auto-dead-waiting",
            resources_json=json.dumps({"wood": 1, "clay": 1, "iron": 1, "crop": 0, "total": 3, "cranny": 0, "lootable": 3}),
            wall_level=None,
            next_scout_after=None,
        )
        rep = parse_scout_report_html(DEFENSE_NO_INFOS_HTML, report_id="160363493")
        apply_scout_report(self.store, self.server, 18613, rep, now=2000.0, rescout_cooldown_hours=30.0)
        t = self.store.get_target(self.server, 18613)
        self.assertEqual(t["wall_level"], 0)
        self.assertEqual(t["residence_level"], 0)
        self.assertEqual(t["palace_level"], 0)
        self.assertEqual(t["command_center_level"], 0)
        # Must NOT be re-queued on the next cycle (or even days later)!
        self.assertEqual(plan_next_scouts(self.store, self.server, now=2001.0), [])
        self.assertEqual(plan_next_scouts(self.store, self.server, now=2000.0 + 7 * 86400), [])

    def test_apply_scout_report_keeps_cooldown_when_wall_still_none(self):
        self._seed_target(
            99999, 50, 50,
            state=STATE_SCOUTED_READY,
            farm_list_name="auto-dead-waiting",
            resources_json=json.dumps({"wood": 100, "clay": 100, "iron": 100, "crop": 0, "total": 300}),
            wall_level=None,
            next_scout_after=None,
        )
        synthetic = ParsedScoutReport(
            scout_type=SCOUT_MODE_DEFENSE,
            scout_sent=1,
            scout_lost=0,
            has_defenders=False,
            defender_unknown=False,
            wall_level=None,
        )
        apply_scout_report(self.store, self.server, 99999, synthetic, now=5000.0, rescout_cooldown_hours=30.0)
        t = self.store.get_target(self.server, 99999)
        self.assertIsNotNone(t["next_scout_after"])
        self.assertAlmostEqual(float(t["next_scout_after"]), 5000.0 + 30.0 * 3600.0, places=1)
        self.assertEqual(plan_next_scouts(self.store, self.server, now=5001.0), [])

    def test_observation_target_no_wall_no_residence_advances_to_restart_without_rescout_loop(self):
        vid = 55555
        with self.store._connect() as conn:
            conn.execute(
                "INSERT INTO village_snapshots (server, snapshot_date, village_id, field_id, x, y, tribe_id, village_name, player_id, player_name, alliance_id, alliance_name, population, is_capital) "
                "VALUES (?, '2026-12-24', ?, 1, 20, 20, 5, 'Natars 20|20', 1, 'Natars', 0, '', 50, 0)",
                (self.server, vid),
            )
        self._seed_target(
            vid, 20, 20,
            state=STATE_SCOUTED_READY,
            farm_list_name="manual:觀察",
            resources_json=json.dumps({"wood": 500, "clay": 500, "iron": 500, "crop": 0, "total": 1500, "cranny": 0, "lootable": 1500}),
            wall_level=None,
            residence_level=None,
            palace_level=None,
            command_center_level=None,
        )
        self.store.record_scout_report(
            self.server, vid, scout_type=SCOUT_MODE_RESOURCES, scout_sent=1, scout_lost=0,
            has_defenders=False, defenders={}, wood=500, clay=500, iron=500, crop=0,
            total_resources=1500, report_id="obs-res-1", created_at=3000.0,
        )
        rep = parse_scout_report_html(DEFENSE_NO_INFOS_HTML, report_id="obs-def-1")
        apply_scout_report(self.store, self.server, vid, rep, now=3100.0, rescout_cooldown_hours=30.0)
        res = run_observation_scouts(
            self.store,
            self.server,
            [{"id": 99, "name": "觀察"}],
            [{"list_id": 99, "x": 20, "y": 20}],
            now=3200.0,
        )
        self.assertEqual(res["queued"], [])
        self.assertIn("20|20", res["decisions"])
        self.assertTrue(res["decisions"]["20|20"].startswith("restart:no_defense"))


if __name__ == "__main__":
    unittest.main()
