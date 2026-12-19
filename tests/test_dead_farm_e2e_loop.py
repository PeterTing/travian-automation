"""End-to-end unit tests for scout radio, live T4.6 report parsing, idempotency, UI sync safety, and Telegram formatting."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from travian.automations import dead_farm as dead_farm_auto
from travian.functions import dead_farm as dead_farm_func
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore, MapVillage, field_id_to_coords
from travian.modules.dead_farm_sync import build_tiered_sync_plan
from travian.modules.dead_farm_scout import (
    SCOUT_MODE_DEFENSE,
    SCOUT_MODE_RESOURCES,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_RES_QUEUED,
    apply_scout_report,
    parse_scout_report_html,
)
from travian.modules.dead_farm_sync import TieredSlotAction, TieredSyncPlan

SERVER = "https://rog.x1.asia.travian.com"

# Anonymized modern Travian Legends T4.6 zh-TW defense scout report HTML
LIVE_T46_DEFENSE_REPORT_HTML = """
<div id="reportWrapper">
  <div class="role attacker">
    <div class="header"><a href="/map?d=35139">12-S-2C</a></div>
  </div>
  <table>
    <tbody class="units">
      <tr><th class="coords"></th><td class="uniticon"><img class="unit u1"></td><td class="uniticon"><img class="unit u4"></td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>1</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <table class="additionalInformation">
    <tbody class="infos">
      <tr>
        <th>資訊</th>
        <td>
          <div><div class="inlineIconList resourceWrapper"><div class="inlineIcon resources"><i class="building_small tribe7 type25"></i><span class="value">行宮 等級 <b>10</b></span></div></div></div>
          <div><div class="inlineIconList resourceWrapper"><div class="inlineIcon resources"><i class="building_small tribe7 type31"></i><span class="value">城牆 等級 <b>5</b></span></div></div></div>
        </td>
      </tr>
    </tbody>
  </table>
  <div class="role defender">
    <div class="header"><a href="/map?d=14494">TargetVillage</a></div>
  </div>
  <table>
    <tbody class="units">
      <tr><th class="coords"></th><td class="uniticon"><img class="unit u61"></td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
</div>
"""

LIVE_T46_RESOURCE_REPORT_HTML = """
<div id="reportWrapper">
  <div class="role attacker"><a href="/map?d=35139">12-S-2C</a></div>
  <table>
    <tbody class="units">
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>1</td><td>0</td><td>0</td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
  <table class="additionalInformation">
    <tbody class="infos">
      <tr>
        <th>資源</th>
        <td>
          <div class="inlineIcon resources"><i class="r1"></i><span class="value">1,200</span></div>
          <div class="inlineIcon resources"><i class="r2"></i><span class="value">1,500</span></div>
          <div class="inlineIcon resources"><i class="r3"></i><span class="value">900</span></div>
          <div class="inlineIcon resources"><i class="r4"></i><span class="value">600</span></div>
          <div><span>山洞 等級 8</span></div>
        </td>
      </tr>
    </tbody>
  </table>
  <div class="role defender"><a href="/map?d=14494">TargetVillage</a></div>
  <table>
    <tbody class="units">
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
      <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>
    </tbody>
  </table>
</div>
"""


class TestLiveT46ReportParsingAndIdempotency(unittest.TestCase):
    def test_field_id_to_coords_matches_rog_server(self):
        self.assertEqual(field_id_to_coords(35139, map_radius=200), (51, 113))
        self.assertEqual(field_id_to_coords(14494, map_radius=200), (-143, 164))

    def test_parse_live_t46_defense_and_resource_reports(self):
        p_def = parse_scout_report_html(LIVE_T46_DEFENSE_REPORT_HTML, report_id="154521581")
        self.assertEqual(p_def.scout_type, SCOUT_MODE_DEFENSE)
        self.assertEqual(p_def.scout_sent, 1)
        self.assertEqual(p_def.scout_lost, 0)
        self.assertFalse(p_def.has_defenders)
        self.assertEqual(p_def.residence_level, 10)
        self.assertEqual(p_def.wall_level, 5)
        self.assertEqual((p_def.target_x, p_def.target_y), (-143, 164))
        self.assertEqual(p_def.target_field_id, 14494)

        p_res = parse_scout_report_html(LIVE_T46_RESOURCE_REPORT_HTML, report_id="154521582")
        self.assertEqual(p_res.scout_type, SCOUT_MODE_RESOURCES)
        self.assertEqual(p_res.scout_sent, 1)
        self.assertEqual(p_res.scout_lost, 0)
        self.assertEqual(p_res.total_resources, 4200)
        self.assertEqual(p_res.cranny_level, 8)
        self.assertEqual((p_res.target_x, p_res.target_y), (-143, 164))

    def test_report_id_idempotency_in_store_and_fetcher(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DeadFarmStore(Path(tmp) / "dead.sqlite3")
            tx, ty = (-143, 164)
            for d in ("2026-12-17", "2026-12-18", "2026-12-19"):
                db.ingest_villages(
                    SERVER,
                    d,
                    [MapVillage(14494, tx, ty, 7, 7001, "TargetVillage", 901, "p", 0, "", 120, False)],
                    sha256=f"s-{d}",
                )
            cands = db.detect_dead_farms(SERVER, origin=(tx, ty), inactive_days=3, max_distance=10)
            db.upsert_candidate(SERVER, cands[0], pending_list_name="auto-dead-pending")
            db.update_target(SERVER, 7001, state=STATE_SCOUT_DEF_QUEUED)

            fake_page = MagicMock()
            fake_page.evaluate.side_effect = [
                [{"report_id": "154521581", "href": "?id=154521581&s=1", "text": "12-S-2C 偵察 TargetVillage"}],
                LIVE_T46_DEFENSE_REPORT_HTML,
                # Second call: same report_id in overview -> must NOT open detail HTML again
                [{"report_id": "154521581", "href": "?id=154521581&s=1", "text": "12-S-2C 偵察 TargetVillage"}],
            ]
            cfg = {"params": {"dead_farm": {"enabled": True}}}

            with patch("travian.modules.patrol._goto"):
                first = dead_farm_auto.fetch_and_ingest_scout_reports(fake_page, db, SERVER, config=cfg)
                second = dead_farm_auto.fetch_and_ingest_scout_reports(fake_page, db, SERVER, config=cfg)

            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["new_state"], STATE_SCOUT_RES_QUEUED)
            self.assertTrue(db.is_scout_report_processed(SERVER, "154521581"))
            self.assertEqual(second, [])



    def test_header_level_map_links_extract_target_coords_outside_role_div(self):
        # Matches live Travian Legends T4.6 where both /map?d=... links appear outside <div class="role defender">
        html = """
        <div id="content">
          <div class="header">
            <a href="/map?d=35139">12-S-2C</a> vs <a href="/map?d=43605">DEMIRDEN</a>
          </div>
          <div class="role attacker"></div>
          <table><tbody class="units">
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>1</td></tr>
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
          <div class="role defender"></div>
          <table><tbody class="units">
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
            <tr><th></th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
        </div>
        """
        parsed = parse_scout_report_html(html, report_id="156299201")
        self.assertEqual(parsed.target_field_id, 43605)
        self.assertEqual((parsed.target_x, parsed.target_y), field_id_to_coords(43605, map_radius=200))
        self.assertEqual(parsed.scout_sent, 1)
        self.assertEqual(parsed.scout_lost, 0)

    def test_parse_failure_missing_coords_does_not_mark_report_processed(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DeadFarmStore(Path(tmp) / "dead.sqlite3")
            fake_page = MagicMock()
            fake_page.evaluate.side_effect = [
                [{"report_id": "999999", "href": "?id=999999&s=1", "text": "broken report"}],
                "<div id='content'>empty broken html</div>",
            ]
            cfg = {"params": {"dead_farm": {"enabled": True}}}
            with patch("travian.modules.patrol._goto"):
                res = dead_farm_auto.fetch_and_ingest_scout_reports(fake_page, db, SERVER, config=cfg)
            self.assertEqual(res, [])
            self.assertFalse(db.is_scout_report_processed(SERVER, "999999"))


class TestScoutRadioAndUISyncSafety(unittest.TestCase):
    def test_send_scout_wave_selects_scoutTarget_radio_by_mode(self):
        captured_selectors: list[str] = []

        class _FakeLoc:
            def __init__(self, sel: str):
                self.sel = sel
                self.first = self
            def count(self):
                return 0 if "error" in self.sel else 1
            def locator(self, sub: str):
                captured_selectors.append(sub)
                return _FakeLoc(sub)
            def check(self):
                captured_selectors.append(f"CHECK:{self.sel}")

        fake_page = MagicMock()
        def _loc(sel: str):
            captured_selectors.append(sel)
            return _FakeLoc(sel)
        fake_page.locator.side_effect = _loc

        with patch("travian.modules.patrol._goto"), \
             patch("travian.modules.patrol._set_input"), \
             patch("travian.modules.patrol._click_locator", return_value=True):
            res_def = dead_farm_auto.send_scout_wave(
                fake_page, source_village_id=19599, target_x=-71, target_y=61,
                scout_unit="t4", mode=SCOUT_MODE_DEFENSE, dry_run=False,
            )
            res_res = dead_farm_auto.send_scout_wave(
                fake_page, source_village_id=19599, target_x=-71, target_y=61,
                scout_unit="t4", mode=SCOUT_MODE_RESOURCES, dry_run=False,
            )

        self.assertTrue(res_def["sent"])
        self.assertTrue(res_res["sent"])
        self.assertTrue(any('troops[0][scoutTarget]"][value="2"]' in s and s.startswith("CHECK:") for s in captured_selectors))
        self.assertTrue(any('troops[0][scoutTarget]"][value="1"]' in s and s.startswith("CHECK:") for s in captured_selectors))

    def test_ui_sync_enforces_managed_list_only_global_dedupe_and_dry_run(self):
        self.assertTrue(dead_farm_auto.is_managed_dead_farm_list("auto-dead-probe"))
        self.assertTrue(dead_farm_auto.is_managed_dead_farm_list("auto-dead-10-20"))
        self.assertFalse(dead_farm_auto.is_managed_dead_farm_list("oasis-1"))
        self.assertFalse(dead_farm_auto.is_managed_dead_farm_list("dead"))
        self.assertFalse(dead_farm_auto.is_managed_dead_farm_list("fat"))

        plan = TieredSyncPlan(
            lists_to_create=["oasis-hack", "auto-dead-probe"],
            actions=[
                TieredSlotAction("add", 1, 10, 20, None, "oasis-1", "t4", 5, True, 2.0, "illegal_non_managed"),
                TieredSlotAction("add", 2, 30, 40, None, "auto-dead-probe", "t4", 5, True, 2.0, "already_in_other_list"),
                TieredSlotAction("add", 3, 50, 60, None, "auto-dead-probe", "t4", 5, True, 2.0, "valid_new_target"),
            ],
        )

        # dry_run=True -> zero UI calls
        dry_res = dead_farm_auto.apply_tiered_sync_plan(MagicMock(), 18268, plan, dry_run=True)
        self.assertEqual(dry_res["added"], 0)
        self.assertEqual(dry_res["created_lists"], [])

        # dry_run=False -> refuses oasis-hack & oasis-1, skips (30,40) via global dedupe, adds ONLY (50,60)
        existing_coords = {(30, 40)}
        created: list[str] = []
        added: list[tuple[int, int, str]] = []

        def _fake_create(page, vid, lname, **kw):
            created.append(lname)
            return True

        def _fake_add(page, lid, lname, *, x, y, **kw):
            added.append((x, y, lname))
            return True

        with patch("travian.modules.farm_list.open_farm_lists"), \
             patch("travian.modules.farm_list.list_farm_lists", return_value=[{"id": 999, "name": "auto-dead-probe", "village_id": 18268}]), \
             patch("travian.automations.dead_farm._create_managed_farm_list_ui", side_effect=_fake_create), \
             patch("travian.automations.dead_farm._add_slot_to_managed_list_ui", side_effect=_fake_add):
            live_res = dead_farm_auto.apply_tiered_sync_plan(
                MagicMock(),
                18268,
                plan,
                farm_lists=[],
                slots=[],
                global_existing_coords=existing_coords,
                dry_run=False,
            )

        self.assertEqual(created, ["auto-dead-probe"])
        self.assertEqual(added, [(50, 60, "auto-dead-probe")])
        self.assertEqual(live_res["skipped_non_managed"], 2)  # oasis-hack + oasis-1
        self.assertEqual(live_res["skipped_dedupe"], 1)       # (30, 40)
        self.assertEqual(live_res["added"], 1)
        self.assertIn((50, 60), existing_coords)

    def test_to_telegram_message_exported_on_both_modules(self):
        self.assertIs(dead_farm_auto.to_telegram_message, dead_farm_func.to_telegram_message)
        msg = dead_farm_auto.to_telegram_message({
            "dry_run": False,
            "discovered_candidates": 12,
            "excluded_by_dedupe": 4,
            "ingested_reports": [{"report_id": "1"}],
            "scout_dispatches": [{"sent": True}, {"sent": False}],
            "ui_sync_results": {18268: {"created_lists": ["auto-dead-probe"], "added": 3}},
        })
        self.assertIn("實跑", msg)
        self.assertIn("戰報解析 1 筆", msg)
        self.assertIn("偵察發兵 1/2 波", msg)
        self.assertIn("羊單新建 1 張／新增 3 格", msg)

    def test_build_tiered_sync_plan_emits_add_when_db_has_list_name_but_live_slots_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = DeadFarmStore(Path(tmp) / "df.sqlite3")
            server = "https://rog.x1.asia.travian.com"
            store.upsert_candidate(
                server,
                DeadFarmCandidate(
                    village_id=6638,
                    x=98,
                    y=101,
                    tribe_id=7,
                    village_name="Gajeel Redfox",
                    player_id=1640,
                    player_name="Fairy Tail",
                    alliance_id=19,
                    alliance_name="ASI",
                    population=911,
                    inactive_days=3,
                    distance=10.0,
                ),
            )
            store.update_target(
                server,
                6638,
                state="scout_failed_inactive",
                farm_list_name="auto-dead-failed",
                fail_reason="scout_losses",
            )
            plan = build_tiered_sync_plan(
                store,
                server,
                existing_list_names={"auto-dead-failed"},
                existing_slots_by_vid={},
                trust_live_slots=True,
                target_village_ids={6638},
            )
            self.assertEqual(len(plan.actions), 1)
            self.assertEqual(plan.actions[0].action, "add")
            self.assertEqual(plan.actions[0].to_list, "auto-dead-failed")
            self.assertFalse(plan.actions[0].active)

    def test_parse_t46_sibling_lumber_clay_iron_crop_resource_report(self):
        html = """
        <div class="header">
          <a href="/map?d=35139">12-S-2C</a>
          <a href="/map?d=43605">DEMIRDEN Köyü</a>
        </div>
        <div class="role attacker">
          <table><tbody class="units">
            <tr><th>部隊</th><td>0</td><td>0</td><td>0</td><td>1</td></tr>
            <tr><th>傷亡</th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
        </div>
        <table class="additionalInformation"><tbody class="infos"><tr><th>資源</th><td>
          <div class="inlineIconList resourceWrapper">
            <div class="inlineIcon resources"><i class="lumber"></i><span class="value ">1200</span></div>
            <div class="inlineIcon resources"><i class="clay"></i><span class="value ">1200</span></div>
            <div class="inlineIcon resources"><i class="iron"></i><span class="value ">1200</span></div>
            <div class="inlineIcon resources"><i class="crop"></i><span class="value ">1200</span></div>
          </div>
        </td></tr></tbody></table>
        <div class="role defender">
          <table><tbody class="units">
            <tr><th>部隊</th><td>0</td><td>0</td><td>0</td><td>0</td></tr>
          </tbody></table>
        </div>
        """
        parsed = parse_scout_report_html(html, report_id="156398480", map_radius=200)
        self.assertEqual(parsed.scout_type, SCOUT_MODE_RESOURCES)
        self.assertEqual((parsed.wood, parsed.clay, parsed.iron, parsed.crop), (1200, 1200, 1200, 1200))
        self.assertEqual(parsed.total_resources, 4800)
        self.assertEqual((parsed.target_x, parsed.target_y), (96, 92))

    def test_defense_report_while_res_queued_does_not_advance_to_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = DeadFarmStore(Path(tmp) / "df.sqlite3")
            server = "https://rog.x1.asia.travian.com"
            store.upsert_candidate(
                server,
                DeadFarmCandidate(8279, 96, 92, 3, "DEMIRDEN", 99, "P", None, None, 100, 3, 10.0),
            )
            store.update_target(server, 8279, state=STATE_SCOUT_RES_QUEUED)
            def_rep = parse_scout_report_html(
                '<a href="/map?d=35139">A</a><a href="/map?d=43605">D</a>'
                '<div class="role attacker"><table><tbody class="units"><tr><th>部隊</th><td>0</td><td>0</td><td>0</td><td>1</td></tr><tr><th>傷亡</th><td>0</td><td>0</td><td>0</td><td>0</td></tr></tbody></table></div>'
                '<div class="role defender"><table><tbody class="units"><tr><th>部隊</th><td>0</td><td>0</td><td>0</td><td>0</td></tr></tbody></table>沒有防禦建築</div>',
                report_id="156389000",
                map_radius=200,
            )
            tr = apply_scout_report(store, server, 8279, def_rep)
            self.assertEqual(tr.new_state, STATE_SCOUT_RES_QUEUED)
            self.assertIsNone(store.get_target(server, 8279)["resources_json"])

    def test_estimate_raw_haul_reads_resources_json_column(self):
        from travian.modules.dead_farm_planner import estimate_raw_haul
        haul, src = estimate_raw_haul({"resources_json": '{"wood": 1200, "clay": 1200, "iron": 1200, "crop": 1200, "total": 4800}'})
        self.assertEqual(src, "scout_estimate")
        self.assertEqual(haul, 2400.0)


if __name__ == "__main__":
    unittest.main()
