"""T-48: duplicate catapult wave after an unconfirmed confirm click (live 2026-12-21/22).

Live evidence:
- -107|-17 palace lv1 (A&RSimonShax): confirm_click_failed, wave landed 12:03 "皇宮等级 1被摧毁",
  re-sent next cycle, landed 13:01 "皇宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。"
- -6|-24 residence lv1 (Buuu7): same pattern, 07:53 destroyed, 08:30 random target.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from travian.modules import dead_farm_catapult as cata
from travian.modules.dead_farm_catapult import (
    CatapultPlan,
    _map_tile_id,
    _resolve_unconfirmed_catapult_send,
    parse_catapult_report_html,
)
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore

SERVER = "https://rog.x1.asia.travian.com"

ZH_MISSING_PALACE = (
    "<div><i class=\"building_small tribe1 type26\" title=\"皇宮\"></i> "
    "皇宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。</div>"
    "<div>伐木場等级 2被摧毁</div>"
)
EN_MISSING_PALACE = (
    "<div>Palace was the selected target, but there is no such building in the target village. "
    "Random target selected.</div><div>Woodcutter level 2 destroyed</div>"
)
ZH_MISSING_RESIDENCE = (
    "<div>行宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。</div><div>伐木場 未被破壞。</div>"
)


def _plan() -> CatapultPlan:
    return CatapultPlan(
        target_village_id=14634,
        target_x=-107,
        target_y=-17,
        target_village_name="village",
        target_alliance_id=None,
        target_alliance_name="A&R",
        source_village_id=18268,
        source_village_name="02",
        source_tribe=3,
        building_type="palace",
        building_gid=26,
        building_level=1,
        catapults=4,
        escort_unit="t2",
        escort_count=10,
        distance=10.0,
    )


class MissingBuildingReportTests(unittest.TestCase):
    def test_zh_missing_palace_marks_palace_gone(self):
        out = parse_catapult_report_html(ZH_MISSING_PALACE)
        self.assertEqual([(o.building_type, o.new_level) for o in out], [("palace", 0)])

    def test_en_missing_palace_marks_palace_gone(self):
        out = parse_catapult_report_html(EN_MISSING_PALACE)
        self.assertEqual([(o.building_type, o.new_level) for o in out], [("palace", 0)])

    def test_zh_missing_residence_marks_residence_gone(self):
        out = parse_catapult_report_html(ZH_MISSING_RESIDENCE)
        self.assertEqual([(o.building_type, o.new_level) for o in out], [("residence", 0)])

    def test_destroyed_line_still_parsed_once(self):
        out = parse_catapult_report_html("<div>行宮等级 10被摧毁</div><div>行宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。</div>")
        self.assertEqual([(o.building_type, o.new_level) for o in out], [("residence", 0)])

    def test_missing_report_completes_mission_and_zeroes_building(self):
        with tempfile.TemporaryDirectory() as d:
            store = DeadFarmStore(Path(d) / "t.sqlite3")
            store.upsert_candidate(SERVER, DeadFarmCandidate(village_id=14634, x=-107, y=-17, tribe_id=1, village_name="v", player_id=1, player_name="p", alliance_id=None, alliance_name="A&R", population=125, inactive_days=5, distance=10.0))
            store.update_target(SERVER, 14634, palace_level=1)
            store.record_catapult_mission(
                SERVER, target_village_id=14634, source_village_id=18268, target_x=-107, target_y=-17,
                building_type="palace", building_gid=26, initial_level=1, catapults_sent=4,
                escort_unit="t2", escort_count=10, sent_at=1000.0, eta_at=2000.0, status="in_flight",
            )
            cata.apply_catapult_report(
                store, SERVER, 14634, parse_catapult_report_html(ZH_MISSING_PALACE),
                report_id="158519315", now=3000.0,
            )
            tgt = store.get_target(SERVER, 14634)
            self.assertEqual(int(tgt["palace_level"]), 0)
            missions = store.list_catapult_missions(SERVER)
            self.assertEqual([m["status"] for m in missions], ["completed"])


class UnconfirmedConfirmTests(unittest.TestCase):
    def _run(self, movement_result):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        store = DeadFarmStore(Path(d.name) / "t.sqlite3")
        result = {"ok": False, "sent": False}
        with patch.object(cata, "outgoing_catapult_attack_to", return_value=movement_result):
            res = _resolve_unconfirmed_catapult_send(
                object(), _plan(), result, "confirm_click_failed",
                store=store, server=SERVER, ts=1000.0, duration=59367.0,
            )
        return res, store.list_catapult_missions(SERVER)

    def test_wave_on_the_way_is_recorded_so_target_is_busy(self):
        res, missions = self._run(True)
        self.assertTrue(res["sent"])
        self.assertTrue(res["verified_movements"])
        self.assertEqual(len(missions), 1)
        self.assertEqual(missions[0]["status"], "in_flight")
        self.assertEqual(missions[0]["target_village_id"], 14634)

    def test_unreadable_movements_hold_target_instead_of_resending(self):
        res, missions = self._run(None)
        self.assertTrue(res["sent"])
        self.assertEqual(res["movement_check"], "unreadable_hold")
        self.assertEqual(len(missions), 1)

    def test_confirmed_not_sent_allows_later_retry(self):
        res, missions = self._run(False)
        self.assertFalse(res["sent"])
        self.assertEqual(res["error"], "confirm_click_failed")
        self.assertEqual(missions, [])

    def test_map_tile_ids_match_live_links(self):
        # Live rally-point links: village 02 (185|110) -> /map?d=36476, 新しい村 (-101|-22) -> 89122
        self.assertEqual(_map_tile_id(185, 110), 36476)
        self.assertEqual(_map_tile_id(-101, -22), 89122)


class _FakeLocator:
    def __init__(self, fail=False):
        self.first = self
        self._fail = fail

    def wait_for(self, timeout=None):
        if self._fail:
            raise RuntimeError("no table")


class _FakeRallyPage:
    """Minimal rally-point page: evaluate() returns the outAttack map-link ids."""

    def __init__(self, rows, goto_error=False):
        self.rows = rows
        self.goto_error = goto_error
        self.urls: list[str] = []

    def goto(self, url, **kwargs):
        self.urls.append(url)
        if self.goto_error:
            raise RuntimeError("nav failed")

    def locator(self, selector):
        return _FakeLocator(fail=self.rows is None)

    def wait_for_timeout(self, ms):
        pass

    def evaluate(self, js):
        return self.rows


class OutgoingMovementReadTests(unittest.TestCase):
    def _read(self, rows, x=-107, y=-17, goto_error=False):
        page = _FakeRallyPage(rows, goto_error=goto_error)
        with patch("travian.modules.patrol._goto", side_effect=lambda pg, url: pg.goto(url)):
            res = cata.outgoing_catapult_attack_to(page, 18268, x, y, server=SERVER)
        return res, page

    def test_attack_to_target_tile_is_detected(self):
        # Live outAttack row from 02: source 02 -> /map?d=36476, destination 新しい村 (-101|-22) -> 89122
        res, page = self._read([["36476", "89122"]], x=-101, y=-22)
        self.assertIs(res, True)
        self.assertIn("newdid=18268", page.urls[0])
        self.assertIn("filter=2", page.urls[0])

    def test_attack_to_other_tile_is_not_counted(self):
        res, _ = self._read([["36476", "89122"]], x=-107, y=-17)
        self.assertIs(res, False)

    def test_source_tile_alone_does_not_count(self):
        # Only the destination (second link) may match the target.
        res, _ = self._read([["36476"]], x=185, y=110)
        self.assertIs(res, False)

    def test_no_outgoing_rows_means_not_sent(self):
        res, _ = self._read([])
        self.assertIs(res, False)

    def test_missing_movement_tables_is_unreadable(self):
        res, _ = self._read(None)
        self.assertIsNone(res)

    def test_navigation_error_is_unreadable(self):
        res, _ = self._read([], goto_error=True)
        self.assertIsNone(res)


class LiveReportParsingTests(unittest.TestCase):
    def test_live_zh_reports_parse_to_level_zero(self):
        for text, btype in (
            ("皇宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。 伐木場等级 2被摧毁", "palace"),
            ("行宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。 伐木場 未被破壞。", "residence"),
        ):
            out = parse_catapult_report_html(f"<div>{text}</div>")
            self.assertEqual([(o.building_type, o.new_level) for o in out], [(btype, 0)], text)

    def test_normal_destroyed_palace_still_parsed(self):
        out = parse_catapult_report_html("<div>皇宮等级 1被摧毁</div>")
        self.assertEqual([(o.building_type, o.new_level) for o in out], [("palace", 0)])

    def test_zero_level_target_is_not_retargeted(self):
        self.assertIsNone(
            cata.select_target_building({"palace_level": 0, "residence_level": None, "command_center_level": None})
        )


if __name__ == "__main__":
    unittest.main()
