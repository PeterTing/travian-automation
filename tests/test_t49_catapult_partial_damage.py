"""T-49: catapult partial-damage report parsing (live report 158556525, 2026-12-22 13:57 UTC+8).

Live info cell:
  皇宮 遭到損壞，由等級 10 至 9
  皇宮 遭到損壞，由等級 9 至 8
The old parser returned [] (only "從 ... 降到/至" was matched), so palace_level stayed 10.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from travian.modules.dead_farm_catapult import (
    apply_catapult_battle_report,
    parse_catapult_battle_report_html,
    parse_catapult_report_html,
)
from travian.modules.dead_farm_map import DeadFarmCandidate, DeadFarmStore

SERVER = "https://rog.x1.asia.travian.com"


def _info_report(*lines: str) -> str:
    divs = "".join(f"<div>{line}</div>" for line in lines)
    return (
        "<table><tbody><tr><th>資訊</th><td>" + divs + "</td></tr>"
        "<tr><th>收獲</th><td>0 0 0 0</td></tr></tbody></table>"
    )


def _palace_damage(old: int, new: int) -> str:
    return (
        '<i class="building_small tribe1 type26" title="皇宮"></i> '
        f"<span>皇宮 遭到損壞，由等級 <b>{old}</b> 至 <b>{new}</b></span>"
    )


LIVE_158556525_INFO = _info_report(_palace_damage(10, 9), _palace_damage(9, 8))


def _one(outcomes):
    assert len(outcomes) == 1, outcomes
    o = outcomes[0]
    return o.building_type, o.old_level, o.new_level, o.destroyed


class PartialDamageParsingTests(unittest.TestCase):
    def test_live_report_two_hits_same_palace_collapse_to_final_level(self):
        self.assertEqual(_one(parse_catapult_report_html(LIVE_158556525_INFO)), ("palace", 10, 8, False))
        self.assertEqual(
            _one(parse_catapult_battle_report_html(LIVE_158556525_INFO).outcomes),
            ("palace", 10, 8, False),
        )

    def test_single_hit_traditional_chinese(self):
        self.assertEqual(
            _one(parse_catapult_report_html(_info_report(_palace_damage(7, 5)))),
            ("palace", 7, 5, False),
        )

    def test_single_hit_simplified_chinese(self):
        html = _info_report("指挥中心 遭到损坏，由等级 <b>6</b> 至 <b>4</b>").replace("指挥中心", "指挥中心")
        self.assertEqual(_one(parse_catapult_report_html(html)), ("command_center", 6, 4, False))
        html = _info_report("行宫 遭到损坏，由等级 3 至 2")
        self.assertEqual(_one(parse_catapult_report_html(html)), ("residence", 3, 2, False))

    def test_single_hit_english(self):
        for text in (
            "Palace damaged from level 8 to level 6",
            "Palace was damaged from level 8 to level 6",
            "Residence damaged from level 8 to level 6",
        ):
            with self.subTest(text=text):
                o = parse_catapult_report_html(_info_report(text))
                self.assertEqual(len(o), 1)
                self.assertEqual((o[0].old_level, o[0].new_level, o[0].destroyed), (8, 6, False))

    def test_multi_hit_plain_text_without_info_cell(self):
        text = "皇宮 遭到損壞，由等級 10 至 9 皇宮 遭到損壞，由等級 9 至 8 皇宮 遭到損壞，由等級 8 至 6"
        self.assertEqual(_one(parse_catapult_report_html(text)), ("palace", 10, 6, False))

    def test_damage_then_destroyed_same_building_is_zero(self):
        html = _info_report(
            '<span>行宮 遭到損壞，由等級 <b>5</b> 至 <b>3</b></span>',
            "<span>行宮等级 3被摧毁</span>",
        )
        self.assertEqual(_one(parse_catapult_report_html(html)), ("residence", 5, 0, True))
        text = "Residence damaged from level 5 to level 3. Residence was destroyed"
        self.assertEqual(_one(parse_catapult_report_html(text)), ("residence", 5, 0, True))

    def test_damage_down_to_zero_is_destroyed(self):
        self.assertEqual(
            _one(parse_catapult_report_html(_info_report("Palace damaged from level 8 to level 0"))),
            ("palace", 8, 0, True),
        )

    def test_not_damaged_is_not_destroyed(self):
        self.assertEqual(parse_catapult_report_html(_info_report("皇宮 未被破壞。")), [])
        self.assertEqual(parse_catapult_report_html(_info_report("Palace was not damaged.")), [])
        html = _info_report("皇宮 未被破壞。", "行宮等级 1被摧毁")
        self.assertEqual(_one(parse_catapult_report_html(html)), ("residence", 1, 0, True))

    def test_existing_destroyed_and_missing_building_wording_unchanged(self):
        self.assertEqual(
            _one(parse_catapult_report_html(_info_report("行宮等级 10被摧毁", "村莊大樓 遭到損壞，由等級 20 至 17"))),
            ("residence", 10, 0, True),
        )
        html = _info_report(
            "皇宮爲選定目標，但目標村莊目前沒有這種建築物。已選擇隨機目標。",
            "伐木場等级 2被摧毁",
        )
        self.assertEqual(_one(parse_catapult_report_html(html)), ("palace", None, 0, True))
        # Scout info listing ("皇宮 等級 1") is not a catapult outcome.
        self.assertEqual(parse_catapult_report_html(_info_report("皇宮 等級 1", "集結點 等級 1")), [])

    def test_legacy_partial_wording_still_parsed(self):
        self.assertEqual(
            _one(parse_catapult_report_html("<div>行宮已損毀，等級從 10 降到 3</div>")),
            ("residence", 10, 3, False),
        )
        self.assertEqual(
            _one(parse_catapult_report_html("<div>行宮從等級 2 降到等級 1</div>")),
            ("residence", 2, 1, False),
        )


class PartialDamageApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = DeadFarmStore(Path(self.tmp.name) / "dead.sqlite3")
        self.store.upsert_candidate(
            SERVER,
            DeadFarmCandidate(
                village_id=20146, x=-178, y=-75, tribe_id=1, village_name="V",
                player_id=3925, player_name="P", alliance_id=None, alliance_name=None,
                population=281, inactive_days=3, distance=10.0,
            ),
        )
        self.store.update_target(SERVER, 20146, state="scouted_ready", palace_level=10)
        self.store.record_catapult_mission(
            SERVER,
            target_village_id=20146, source_village_id=18059, target_x=-178, target_y=-75,
            building_type="palace", building_gid=26, initial_level=10,
            catapults_sent=23, escort_unit="t4", escort_count=2124, sent_at=1000.0, eta_at=2000.0,
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_apply_partial_damage_updates_palace_level_and_marks_mission_partial(self):
        battle = parse_catapult_battle_report_html(LIVE_158556525_INFO)
        res = apply_catapult_battle_report(
            self.store, SERVER, 20146, battle, report_id="158556525", now=2100.0
        )
        self.assertEqual(res["updated"], {"palace": 8})
        self.assertEqual(self.store.get_target(SERVER, 20146)["palace_level"], 8)
        missions = self.store.list_catapult_missions(SERVER, status="partial")
        self.assertEqual(len(missions), 1)
        self.assertEqual(missions[0]["result_level"], 8)
        self.assertEqual(str(missions[0]["report_id"]), "158556525")


if __name__ == "__main__":
    unittest.main()
