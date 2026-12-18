"""Unit tests for dynamic oasis clearing combat simulator, oasis HTML parser, and Smithy parser."""

import unittest

import tests  # noqa: F401
from travian.modules import farm_rules as rules
from travian.modules import oasis_combat as oc


class CombatSimulatorMath(unittest.TestCase):
    def test_smithy_level_zero_returns_exact_base(self):
        self.assertEqual(oc.smithy_upgrade_stat(120, 2, 0), 120.0)
        self.assertEqual(oc.smithy_upgrade_stat(40, 1, 0), 40.0)

    def test_smithy_upgrade_matches_t4_formula(self):
        # Hun Steppe Rider (atk 120, upkeep 2) at L10 and L20
        l10 = oc.smithy_upgrade_stat(120, 2, 10)
        l20 = oc.smithy_upgrade_stat(120, 2, 20)
        self.assertAlmostEqual(l10, 134.8233, places=3)
        self.assertAlmostEqual(l20, 150.7131, places=3)

    def test_normal_attack_min_n_matches_travian_tools_table(self):
        # Verified against travian-tools frontend combat.ts (normal attack, 100% wipe, no extra unit).
        cases = [
            # (tribe, unit, smithy_lvl, animals, expected_min_n)
            (1, "t5", 0,  {"rat": 20}, 4),
            (1, "t5", 10, {"rat": 20}, 3),
            (1, "t5", 0,  {"rat": 20, "spider": 20, "bat": 20}, 19),
            (1, "t5", 20, {"rat": 20, "spider": 20, "bat": 20}, 14),
            (2, "t1", 0,  {"rat": 20}, 13),
            (2, "t1", 10, {"rat": 20}, 11),
            (2, "t1", 20, {"rat": 20}, 10),
            (2, "t1", 0,  {"bear": 10}, 35),
            (2, "t1", 20, {"bear": 10}, 27),
            (3, "t4", 0,  {"elephant": 5}, 25),
            (3, "t4", 20, {"elephant": 5}, 20),
            (7, "t4", 0,  {"croc": 3, "tiger": 3, "elephant": 3}, 23),
            (7, "t4", 10, {"croc": 3, "tiger": 3, "elephant": 3}, 20),
            (7, "t4", 20, {"croc": 3, "tiger": 3, "elephant": 3}, 18),
        ]
        for tribe, unit, lvl, animals, expected_min_n in cases:
            with self.subTest(tribe=tribe, unit=unit, lvl=lvl, animals=animals):
                res = oc.solve_oasis_clear(tribe, animals, clear_unit=unit, smithy_level=lvl)
                self.assertEqual(res["min_n"], expected_min_n)

    def test_zero_animals_uses_floor_of_5(self):
        res = oc.solve_oasis_clear(7, {}, smithy_level=15)
        self.assertEqual(res["min_n"], 0)
        self.assertEqual(res["count"], 5)
        self.assertFalse(res["over_cap"])

    def test_safety_margin_1_15_and_floor_5(self):
        # 20 rats with Hun t4 L0 -> min_n=4, ceil(4*1.15)=5 -> floor 5
        small = oc.solve_oasis_clear(7, {"rat": 20}, smithy_level=0)
        self.assertEqual(small["min_n"], 4)
        self.assertEqual(small["count"], 5)

        # 10 bears with Hun t4 L0 -> min_n=17, ceil(17*1.15)=20
        med = oc.solve_oasis_clear(7, {"bear": 10}, smithy_level=0)
        self.assertEqual(med["min_n"], 17)
        self.assertEqual(med["count"], 20)
        self.assertFalse(med["over_cap"])

    def test_extra_slowest_cavalry_included_in_simulation(self):
        # Hun t4 (120) + 1 t6 Marauder (180) vs 10 bears -> reduces needed t4 by at least 1
        without_extra = oc.solve_oasis_clear(7, {"bear": 10}, smithy_level=0)
        with_extra = oc.solve_oasis_clear(7, {"bear": 10}, smithy_level=0, extra_unit="t6", extra_smithy_level=0)
        self.assertLess(with_extra["min_n"], without_extra["min_n"])

        # Mixed infantry + cavalry: Teuton t1 (inf) + 1 t6 (cav)
        mixed = oc.solve_oasis_clear(2, {"bear": 10}, smithy_level=0, extra_unit="t6", extra_smithy_level=0)
        self.assertLess(mixed["min_n"], oc.solve_oasis_clear(2, {"bear": 10}, smithy_level=0)["min_n"])

    def test_over_cap_flags_huge_animal_packs(self):
        # Huge pack of elephants & crocodiles -> needs > 200 Steppe Riders
        res = oc.solve_oasis_clear(7, {"elephant": 40, "croc": 40}, smithy_level=0, cap=200)
        self.assertTrue(res["over_cap"])
        self.assertGreater(res["count"], 200)

    def test_animal_formatting_and_signature(self):
        text = oc.format_animals_zh({"rat": 5, "croc": 8, "elephant": 12})
        self.assertEqual(text, "象×12、鱷魚×8、鼠×5")
        self.assertEqual(oc.format_animals_zh({}), "無")
        self.assertEqual(oc.animals_signature({"elephant": 12, "croc": 8}), "croc=8,elephant=12")
        self.assertEqual(oc.normalize_animals({"u31": 10, "u40": 3}), {"rat": 10, "elephant": 3})


class OasisHTMLParserTest(unittest.TestCase):
    def test_unoccupied_oasis_with_animals(self):
        html = """
        <div id="tileDetails" class="detailImage oasis">
          <h1>未佔領的綠洲 (-143|148)</h1>
          <table id="troop_info" class="transparent">
            <tbody>
              <tr>
                <td class="ico"><img class="unit u31" src="x.gif" alt="老鼠"></td>
                <td class="val">15</td>
                <td class="desc">老鼠</td>
              </tr>
              <tr>
                <td class="ico"><img class="unit u38" src="x.gif" alt="鱷魚" /></td>
                <td class="val">1,002</td>
                <td class="desc">鱷魚</td>
              </tr>
              <tr>
                <td class="ico"><img class="unit u40" src="x.gif" alt="大象"></td>
                <td class="val">4</td>
                <td class="desc">大象</td>
              </tr>
            </tbody>
          </table>
        </div>
        """
        parsed = oc.parse_oasis_details_html(html)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(parsed["animals"], {"rat": 15, "croc": 1002, "elephant": 4})

    def test_unoccupied_oasis_zero_animals(self):
        for body in ("<tr><td>無</td></tr>", "<tr><td>none</td></tr>", ""):
            html = f"""
            <div id="tileDetails" class="oasis">
              <h1>Unoccupied oasis (10|20)</h1>
              <table id="troop_info"><tbody>{body}</tbody></table>
            </div>
            """
            with self.subTest(body=body):
                parsed = oc.parse_oasis_details_html(html)
                self.assertEqual(parsed["status"], "ok")
                self.assertEqual(parsed["animals"], {})

    def test_occupied_oasis_detected(self):
        html_zh = """
        <div id="tileDetails" class="oasis">
          <h1>已佔領的綠洲 (10|20)</h1>
          <table id="village_info">
            <tr><th>玩家</th><td><a href="spieler.php?uid=123">SomePlayer</a></td></tr>
          </table>
        </div>
        """
        self.assertEqual(oc.parse_oasis_details_html(html_zh)["status"], "occupied")

        html_en = """
        <div id="tileDetails" class="oasis">
          <h1>Occupied oasis (10|20)</h1>
          <table id="village_info">
            <tr><th>Player</th><td><a href="/profile/123">SomePlayer</a></td></tr>
          </table>
        </div>
        """
        self.assertEqual(oc.parse_oasis_details_html(html_en)["status"], "occupied")

    def test_unreadable_html_returns_unreadable(self):
        self.assertEqual(oc.parse_oasis_details_html("")["status"], "unreadable")
        self.assertEqual(oc.parse_oasis_details_html("<html><body>Login please</body></html>")["status"], "unreadable")


class SmithyHTMLParserAndCacheTest(unittest.TestCase):
    def test_parse_smithy_zh_and_in_progress_upgrade(self):
        html = """
        <div id="build" class="gid13">
          <div class="build_details researches">
            <div class="research">
              <div class="bigUnitSection"><img class="unit u64" src="x.gif"></div>
              <div class="information">
                <div class="title">草原騎士 <span class="level">等級 15 + 1</span></div>
              </div>
            </div>
            <div class="research">
              <div class="bigUnitSection"><img class="unit u66" src="x.gif" /></div>
              <div class="information">
                <div class="title">掠奪者 <span class="level">等級 20</span></div>
              </div>
            </div>
          </div>
        </div>
        """
        parsed = oc.parse_smithy_html(html, tribe=7)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(parsed["levels"], {"t4": 15, "t6": 20})

    def test_parse_smithy_english_and_missing(self):
        html = """
        <div id="build" class="gid13">
          <div class="research">
            <img class="unit u11">
            <span class="level">Level 12</span>
          </div>
        </div>
        """
        self.assertEqual(oc.parse_smithy_html(html, tribe=2), {"status": "ok", "levels": {"t1": 12}})
        self.assertEqual(oc.parse_smithy_html("<div id='villageContent'>dorf2</div>")["status"], "missing")

    def test_smithy_ttl_cache_6_hours(self):
        state = rules.normalize_rules({})
        now = 1_797_500_000.0
        rules.remember_smithy(state, "500", now, levels={"t4": 18, "t6": 20})
        self.assertEqual(rules.smithy_inputs(state, "500", now + 3600), {"t4": 18, "t6": 20})
        # Expired after 6 hours
        self.assertEqual(rules.smithy_inputs(state, "500", now + rules.SMITHY_LEVEL_MAX_AGE_SECONDS + 1), {})


if __name__ == "__main__":
    unittest.main()
