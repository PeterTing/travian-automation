"""Second catapult target slot at Rally Point 20 (live 2026-12-23).

Live evidence (10-Roman-3C, 23 catapults, Rally Point level 20):
- 159129045 03:59 65|116: "行宮等级 10被摧毁" / "行宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。" / "山洞等级 2被摧毁"
- 159273952 07:50 16|101: same pattern, "農場等级 7被摧毁"
Both target dropdowns had been set to the Residence; the strength is split between the two
slots, and once the first slot destroyed the Residence the second slot hit a random building.
T-48 report 158519315 (-107|-17) has only the "no such building" line: the Palace was already gone.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.modules import dead_farm_catapult as cata
from travian.modules.dead_farm_catapult import parse_catapult_report_html
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore

SERVER = "https://rog.x1.asia.travian.com"
FIX = Path(__file__).parent / "fixtures"


def _fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


class _Sel:
    def __init__(self, name, options, value):
        self.name = name
        self.options = options
        self.value = value

    def get_attribute(self, attr):
        return self.name if attr == "name" else None

    def evaluate(self, js, args=None):
        if args is None:
            empty = [o for o in self.options if o == ""]
            self.value = "" if empty else ""
            return None
        gid = args["gid"]
        if gid in self.options:
            self.value = gid
            return gid
        return ""


class _Loc:
    def __init__(self, sels):
        self.sels = sels

    def count(self):
        return len(self.sels)

    def nth(self, i):
        return self.sels[i]


class _Page:
    def __init__(self, sels):
        self.sels = sels

    def locator(self, selector):
        return _Loc(self.sels)


FIRST = ["99", "1", "25", "26"]
SECOND = ["", "99", "1", "25", "26"]


class SecondTargetSlotTests(unittest.TestCase):
    def test_second_slot_left_empty_when_two_dropdowns(self):
        a = _Sel("troops[0][catapultTarget1]", FIRST, "99")
        b = _Sel("troops[0][catapultTarget2]", SECOND, "")
        self.assertTrue(cata._select_catapult_target_option(_Page([a, b]), "residence", 25))
        self.assertEqual(a.value, "25")
        self.assertEqual(b.value, "")

    def test_second_slot_previously_set_is_cleared(self):
        a = _Sel("troops[0][catapultTarget1]", FIRST, "99")
        b = _Sel("troops[0][catapultTarget2]", SECOND, "25")
        cata._select_catapult_target_option(_Page([a, b]), "palace", 26)
        self.assertEqual(a.value, "26")
        self.assertEqual(b.value, "")

    def test_single_dropdown_still_selected(self):
        a = _Sel("troops[0][catapultTarget1]", FIRST, "99")
        self.assertTrue(cata._select_catapult_target_option(_Page([a]), "residence", 25))
        self.assertEqual(a.value, "25")

    def test_missing_building_option_fails(self):
        a = _Sel("troops[0][catapultTarget1]", ["99", "1"], "99")
        self.assertFalse(cata._select_catapult_target_option(_Page([a]), "residence", 25))


class RandomHitReportTests(unittest.TestCase):
    def test_live_reports_record_destroyed_residence_and_random_hit(self):
        for name, hit in (
            ("report_159129045_residence_destroyed_then_random.html", "山洞等级 2被摧毁"),
            ("report_159273952_residence_destroyed_then_random.html", "農場等级 7被摧毁"),
        ):
            out = parse_catapult_report_html(_fx(name))
            self.assertEqual(len(out), 1, name)
            oc = out[0]
            self.assertEqual(oc.building_type, "residence")
            self.assertEqual(oc.old_level, 10)
            self.assertEqual(oc.new_level, 0)
            self.assertFalse(oc.target_missing, name)
            self.assertEqual(oc.random_hits, (hit,))

    def test_t48_missing_palace_report_is_target_missing(self):
        out = parse_catapult_report_html(_fx("report_158519315_palace_missing_random.html"))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].building_type, "palace")
        self.assertEqual(out[0].new_level, 0)
        self.assertTrue(out[0].target_missing)
        self.assertEqual(out[0].random_hits, ("伐木場等级 2被摧毁",))

    def test_mission_note_written_for_random_hit(self):
        with tempfile.TemporaryDirectory() as d:
            store = DeadFarmStore(Path(d) / "t.sqlite3")
            store.upsert_candidate(SERVER, DeadFarmCandidate(village_id=17118, x=16, y=101, tribe_id=5, village_name="Natars 16|101", player_id=1, player_name="Natars", alliance_id=None, alliance_name=None, population=376, inactive_days=3, distance=10.0))
            store.update_target(SERVER, 17118, residence_level=10)
            store.record_catapult_mission(
                SERVER, target_village_id=17118, source_village_id=16572, target_x=16, target_y=101,
                building_type="residence", building_gid=25, initial_level=10, catapults_sent=23,
                escort_unit="t5", escort_count=250, sent_at=1000.0, eta_at=2000.0, status="in_flight",
            )
            html = _fx("report_159273952_residence_destroyed_then_random.html")
            battle = cata.parse_catapult_battle_report_html(html)
            cata.apply_catapult_battle_report(store, SERVER, 17118, battle, report_id="159273952", now=3000.0)
            m = store.list_catapult_missions(SERVER)[0]
            self.assertEqual(m["status"], "completed")
            self.assertEqual(m["result_level"], 0)
            self.assertEqual(m["report_id"], "159273952")
            self.assertIn("selected_target_destroyed_then_missing", m["note"])
            self.assertIn("農場等级 7被摧毁", m["note"])
            self.assertEqual(int(store.get_target(SERVER, 17118)["residence_level"]), 0)


if __name__ == "__main__":
    unittest.main()
