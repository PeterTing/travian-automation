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
        # The solver itself now uses the raid two-stage model, so this checks the simulator directly.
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
                n = 1
                while not oc.simulate_oasis_clear(
                    tribe, {unit: n}, animals, smithy_levels={unit: lvl}, kind="normal"
                )["wiped"]:
                    n += 1
                self.assertEqual(n, expected_min_n)

    def test_zero_animals_uses_floor_of_5(self):
        res = oc.solve_oasis_clear(7, {}, smithy_level=15)
        self.assertEqual(res["min_n"], 0)
        self.assertEqual(res["count"], 5)
        self.assertFalse(res["over_cap"])

    def test_safety_margin_1_15_and_floor_5(self):
        # Raid two-stage, no farm troops -> clearing wave must wipe under raid rules.
        # 20 rats with Hun t4 L0 -> min_n=40, ceil(40*1.15)=46
        small = oc.solve_oasis_clear(7, {"rat": 20}, smithy_level=0)
        self.assertEqual(small["min_n"], 40)
        self.assertEqual(small["count"], 46)

        # 10 bears with Hun t4 L0 -> min_n=120, ceil(120*1.15)=138
        med = oc.solve_oasis_clear(7, {"bear": 10}, smithy_level=0)
        self.assertEqual(med["min_n"], 120)
        self.assertEqual(med["count"], 138)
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

    def test_no_cap_by_default_is_never_over_cap(self):
        res = oc.solve_oasis_clear(7, {"elephant": 40, "croc": 40}, smithy_level=0)
        self.assertGreater(res["count"], 200)
        self.assertFalse(res["over_cap"])
        self.assertIsNone(res["cap"])
        zero_cap = oc.solve_oasis_clear(7, {"elephant": 40, "croc": 40}, smithy_level=0, cap=0)
        self.assertFalse(zero_cap["over_cap"])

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


class _FakeOasisPage:
    """Serves one snapshot per goto; records waits and navigations."""

    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.gotos = []
        self.waits = []
        self.current = {}

    def goto(self, url, wait_until=None):
        self.gotos.append((url, wait_until))
        self.current = self.snapshots.pop(0) if self.snapshots else {}

    def wait_for_selector(self, selector, timeout=None):
        if not self.current.get("has_troops", True):
            raise TimeoutError("missing")

    def wait_for_timeout(self, ms):
        self.waits.append(ms)

    def evaluate(self, js):
        return dict(self.current)


def _snap(x, y, animals_html, has_troops=True):
    html = (
        f'<div id="tileDetails" class="oasis"><h1>未佔領的綠洲 ({x}|{y})</h1>{animals_html}</div>'
    )
    return {
        "url": f"https://example.test/position_details.php?x={x}&y={y}",
        "title": "Travian",
        "headings": [f"未佔領的綠洲 ({x}|{y})"],
        "cx": "",
        "cy": "",
        "parts": [html],
        "html": html,
        "has_troops": has_troops,
    }


_RATS = '<table id="troop_info"><tr><td><img class="unit u31"></td><td class="val">7</td><td>老鼠</td></tr></table>'
_BLANK = "<div>farm list</div>"


class OasisReadRetry(unittest.TestCase):
    def setUp(self):
        oc._last_oasis_read_at = 0.0
        import tempfile, os
        self.dump = os.path.join(tempfile.gettempdir(), "oasis-fix-test-fail.html")
        self.saved_dump = oc.OASIS_FAIL_DUMP
        oc.OASIS_FAIL_DUMP = self.dump

    def tearDown(self):
        oc.OASIS_FAIL_DUMP = self.saved_dump

    def test_second_read_retries_after_blank_page_and_succeeds(self):
        page = _FakeOasisPage([
            _snap(-140, 145, _RATS),
            _snap(-146, 156, _BLANK, has_troops=False),
            _snap(-146, 156, _RATS),
        ])
        first = oc.read_oasis_animals(page, -140, 145)
        second = oc.read_oasis_animals(page, -146, 156)
        self.assertEqual(first["animals"], {"rat": 7})
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["animals"], {"rat": 7})
        self.assertEqual([w for _, w in page.gotos], ["domcontentloaded", "domcontentloaded", "load"])
        self.assertTrue(all("position_details.php?x=" in url for url, _ in page.gotos))
        self.assertIn("x=-146&y=156", page.gotos[-1][0])
        # Polite gap before the second oasis read.
        self.assertTrue(any(ms > 0 for ms in page.waits))

    def test_stale_previous_oasis_is_rejected_then_retried(self):
        page = _FakeOasisPage([
            _snap(-140, 145, _RATS),  # stale: previous oasis still shown
            _snap(-146, 156, _RATS),
        ])
        result = oc.read_oasis_animals(page, -146, 156)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(page.gotos), 2)

    def test_failure_after_retry_saves_scrubbed_dump(self):
        import os
        if os.path.exists(self.dump):
            os.remove(self.dump)
        bad = _snap(-146, 156, _BLANK + '<script>var token="abc"</script><input type="hidden" name="checksum" value="zzz">', has_troops=False)
        page = _FakeOasisPage([bad, dict(bad)])
        result = oc.read_oasis_animals(page, -146, 156)
        self.assertEqual(result["status"], "unreadable")
        self.assertEqual(len(page.gotos), 2)
        with open(self.dump, encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn("target=-146|156", text)
        self.assertIn("url=/position_details.php?x=-146&y=156", text)
        self.assertNotIn("example.test", text)
        self.assertNotIn("abc", text)
        self.assertNotIn("zzz", text)
        self.assertLessEqual(len(text.encode("utf-8")), 20_000)

    def test_coordinate_sources(self):
        self.assertEqual(oc.oasis_page_coords({"headings": ["未佔領的綠洲 (\u2212140|145)"]}), (-140, 145))
        self.assertEqual(oc.oasis_page_coords({"cx": "\u200e-5\u200e", "cy": "12"}), (-5, 12))
        self.assertIsNone(oc.oasis_page_coords({"headings": ["羊單"]}))

    def test_troop_table_outside_tile_details_is_found_in_full_page(self):
        snap = _snap(3, 4, _BLANK)
        snap["parts"] = [snap["parts"][0], '<html><body><div class="dialog">' + _RATS + "</div><h1>未佔領的綠洲 (3|4)</h1></body></html>"]
        page = _FakeOasisPage([snap])
        self.assertEqual(oc.read_oasis_animals(page, 3, 4)["animals"], {"rat": 7})


class RealServerOasisDom(unittest.TestCase):
    """DOM saved from the live server on 2026-12-18 (map dialog, empty oasis)."""

    EMPTY = """
    <div id="tileDetails" class="oasis oasis-7">
      <h1 class="titleInHeader">未被佔領的綠州 ‭<span class="coordinates coordinatesWrapper"><span class="coordinateX">(‭162‬</span><span class="coordinatePipe">|</span><span class="coordinateY">‭89‬)</span></span>‬&nbsp;</h1>
      <h4>軍隊：</h4>
      <table cellpadding="1" cellspacing="1" id="troop_info" class="transparent">
        <tbody>
          <tr><td>無</td></tr>
          <tr><td colspan="3"><a href="/building?id=16&amp;tt=3&amp;screen=combatSimulator&amp;kid=44874" class="a arrow">掠奪模擬</a></td></tr>
        </tbody>
      </table>
      <table cellpadding="1" cellspacing="1" id="troop_info" class="rep transparent">
        <tbody><tr><td><img src="/img/x.gif" class="iReport iReport1" alt="攻擊者獲得勝利且並無任何損失"></td></tr></tbody>
      </table>
    </div>
    """

    WITH_ANIMALS = """
    <div id="tileDetails" class="oasis oasis-7">
      <h1 class="titleInHeader">未被佔領的綠州 (‭-140‬|‭145‬)</h1>
      <table id="troop_info" class="transparent"><tbody>
        <tr><td class="ico"><img class="unit u31"></td><td class="val">15</td><td class="desc">老鼠</td></tr>
        <tr><td class="ico"><img class="unit u32"></td><td class="val">7</td><td class="desc">蜘蛛</td></tr>
        <tr><td class="ico"><img class="unit u34"></td><td class="val">13</td><td class="desc">蝙蝠</td></tr>
        <tr><td colspan="3"><a>掠奪模擬</a></td></tr>
      </tbody></table>
      <table id="troop_info" class="rep transparent"><tbody><tr><td>報告</td></tr></tbody></table>
    </div>
    """

    def test_empty_oasis_with_none_row_and_simulator_link_is_zero_animals(self):
        self.assertEqual(oc.parse_oasis_details_html(self.EMPTY), {"status": "ok", "animals": {}, "oasis_type": None})

    def test_animals_table_parsed_and_reports_table_ignored(self):
        self.assertEqual(
            oc.parse_oasis_details_html(self.WITH_ANIMALS),
            {"status": "ok", "animals": {"rat": 15, "spider": 7, "bat": 13}, "oasis_type": None},
        )


class RaidTwoStage(unittest.TestCase):
    LV20 = {f"t{i}": 20 for i in range(1, 9)}
    OASIS_140_145 = {"rat": 15, "spider": 7, "bat": 13}
    FARM = {"t4": 9, "t6": 1}

    def test_peter_report_140_145_matches_raid_exactly(self):
        r = oc.simulate_oasis_clear(7, {"t4": 9, "t6": 1}, self.OASIS_140_145, smithy_levels=self.LV20, kind="raid")
        self.assertEqual(r["attacker_losses"], {"t4": 4, "t6": 0})
        self.assertEqual(r["defender_losses"], {"rat": 9, "spider": 4, "bat": 8})
        normal = oc.simulate_oasis_clear(7, {"t4": 9, "t6": 1}, self.OASIS_140_145, smithy_levels=self.LV20, kind="normal")
        self.assertNotEqual(normal["attacker_losses"], {"t4": 4, "t6": 0})

    def test_all_ten_beasts_take_and_deal_damage_under_canonical_keys(self):
        names = ["rat", "spider", "snake", "bat", "boar", "wolf", "bear", "croc", "tiger", "elephant"]
        self.assertEqual(sorted(oc.ANIMALS), sorted(names))
        self.assertEqual([oc.ANIMALS[n]["sprite"] for n in names], list(range(31, 41)))
        for name in names:
            for key in (name, f"u{oc.ANIMALS[name]['sprite']}"):
                with self.subTest(beast=key):
                    r = oc.simulate_oasis_clear(7, {"t4": 60}, {key: 20}, smithy_levels=self.LV20, kind="raid")
                    self.assertEqual(list(r["defender_losses"]), [name])
                    self.assertGreater(r["defender_losses"][name], 0)
                    self.assertGreater(r["attacker_losses"]["t4"], 0)

    def test_crocodile_alias_is_not_dropped(self):
        pack = {"rat": 21, "snake": 15, "crocodile": 6, "tiger": 9}
        self.assertEqual(oc.normalize_animals(pack), {"rat": 21, "snake": 15, "croc": 6, "tiger": 9})
        with_croc = oc.simulate_oasis_clear(7, {"t4": 40}, pack, smithy_levels=self.LV20, kind="raid")
        self.assertGreater(with_croc["defender_losses"].get("croc", 0), 0)
        without = oc.simulate_oasis_clear(7, {"t4": 40}, {"rat": 21, "snake": 15, "tiger": 9}, smithy_levels=self.LV20, kind="raid")
        self.assertGreater(with_croc["attacker_losses"]["t4"], without["attacker_losses"]["t4"])

    def _safe(self, n, animals, farm, extra="t6"):
        wave = {"t4": n}
        if extra:
            wave[extra] = 1
        r1 = oc.simulate_oasis_clear(7, wave, animals, smithy_levels=self.LV20, kind="raid")
        surv = {k: v - r1["defender_losses"].get(k, 0) for k, v in animals.items() if v - r1["defender_losses"].get(k, 0) > 0}
        if not surv:
            return True
        if not farm:
            return False
        r2 = oc.simulate_oasis_clear(7, farm, surv, smithy_levels=self.LV20, kind="raid")
        return sum(r2["attacker_losses"].values()) == 0

    def _check(self, animals, farm, expected_min=None):
        res = oc.solve_oasis_clear(
            7, animals, clear_unit="t4", extra_unit="t6", smithy_levels=self.LV20, farm_troops=farm
        )
        self.assertEqual(res["mode"], "raid_2stage")
        n = res["min_n"]
        self.assertTrue(self._safe(n, oc.normalize_animals(animals), farm), (animals, farm, n))
        if n > 1:
            self.assertFalse(self._safe(n - 1, oc.normalize_animals(animals), farm), (animals, farm, n))
        import math
        self.assertEqual(res["count"], max(5, math.ceil(n * 1.15)))
        if expected_min is not None:
            self.assertEqual(n, expected_min)
        return res

    def test_raid_two_stage_cases(self):
        self._check(self.OASIS_140_145, self.FARM, 20)
        self._check({"bear": 10}, self.FARM, 41)
        self._check({"elephant": 5}, self.FARM, 74)
        self._check({"rat": 20}, self.FARM, 1)
        zero = oc.solve_oasis_clear(7, {}, clear_unit="t4", extra_unit="t6", smithy_levels=self.LV20, farm_troops=self.FARM)
        self.assertEqual(zero["count"], 5)
        self.assertFalse(zero["over_cap"])

    def test_farm_troops_change_the_answer_and_use_their_smithy_levels(self):
        strong = self._check(self.OASIS_140_145, {"t6": 30})
        weak = self._check(self.OASIS_140_145, {"t1": 10})
        self.assertLess(strong["min_n"], weak["min_n"])
        low = oc.solve_oasis_clear(7, self.OASIS_140_145, clear_unit="t4", extra_unit="t6",
                                   smithy_levels={**self.LV20, "t5": 0}, farm_troops={"t5": 20})
        high = oc.solve_oasis_clear(7, self.OASIS_140_145, clear_unit="t4", extra_unit="t6",
                                    smithy_levels=self.LV20, farm_troops={"t5": 20})
        self.assertLessEqual(high["min_n"], low["min_n"])

    def test_over_cap(self):
        res = oc.solve_oasis_clear(7, {"elephant": 40, "croc": 40}, clear_unit="t4", extra_unit="t6",
                                   smithy_levels=self.LV20, farm_troops=self.FARM, cap=200)
        self.assertTrue(res["over_cap"])
        self.assertGreater(res["count"], 200)

    def test_empty_farm_troops_falls_back_to_raid_wipe(self):
        for farm in (None, {}):
            res = oc.solve_oasis_clear(7, self.OASIS_140_145, clear_unit="t4", extra_unit="t6",
                                       smithy_levels=self.LV20, farm_troops=farm)
            self.assertEqual(res["min_n"], 77)
            self.assertEqual(res["surv_at_min"], {})
            self.assertEqual(res["count"], 89)


class TravelTimeRespawnBufferTests(unittest.TestCase):
    LV20 = {"t4": 20, "t5": 20, "t6": 20}
    FARM = {"t4": 1, "t5": 1, "t6": 1}

    def test_short_trip_stays_lean_and_long_trip_scales(self):
        # Iron oasis: strongest spawner is the bat (6 min), so the buffer stays modest.
        read = {"rat": 22, "spider": 6, "boar": 1}
        short = oc.solve_oasis_clear(7, read, clear_unit="t4", extra_unit="t6", oasis_type="iron",
                                     smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=600)
        long_ = oc.solve_oasis_clear(7, read, clear_unit="t4", extra_unit="t6", oasis_type="iron",
                                     smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=3514)
        self.assertLessEqual(short["count"], 15)
        self.assertGreater(long_["count"], short["count"])
        self.assertLess(long_["count"], 60)

    def test_164_166_buffered_clear_achieves_zero_followup_losses_against_respawned_animals(self):
        pre_read = {"rat": 22, "spider": 6, "boar": 1}
        actual_arrival = {"rat": 22, "spider": 16, "boar": 1}
        # iron_crop can spawn bears (live logs verified); 3514s / 660s -> +6 bears.
        sim = oc.solve_oasis_clear(
            7, pre_read, clear_unit="t4", extra_unit="t6", oasis_type="iron_crop",
            smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=3514,
        )
        self.assertEqual(sim["animals"], pre_read)
        self.assertEqual(sim["buffered_animals"], {"rat": 32, "spider": 16, "boar": 4, "bear": 6})
        self.assertGreaterEqual(sim["count"], 15)
        # Verify stage 1 with count + stage 2 follow-up against actual arrival animals has 0 follow-up losses
        r1 = oc.simulate_oasis_clear(7, {"t4": sim["count"], "t6": 1}, actual_arrival, smithy_levels=self.LV20, kind="raid")
        surv = {
            k: v - int(r1["defender_losses"].get(k, 0))
            for k, v in actual_arrival.items()
            if v - int(r1["defender_losses"].get(k, 0)) > 0
        }
        if surv:
            r2 = oc.simulate_oasis_clear(7, self.FARM, surv, smithy_levels=self.LV20, kind="raid")
            self.assertEqual(sum(int(v) for v in r2["attacker_losses"].values()), 0)


def _dist_html(rows):
    body = "".join(
        '<tr><td class="ico"><i class="' + icon + '"></i></td>'
        '<td class="val">\u202d\u202d' + str(pct) + '\u202c%\u202c</td><td class="desc">x</td></tr>'
        for icon, pct in rows
    )
    return (
        '<div id="tileDetails" class="oasis"><h1>未被佔領的綠州 (1|2)</h1><div id="map_details"><h4>加成</h4>'
        '<table cellpadding="1" cellspacing="1" id="distribution" class="transparent"><tbody>' + body + "</tbody></table>"
        '<h4>軍隊：</h4><table id="troop_info" class="transparent"><tbody><tr><td>無</td></tr></tbody></table>'
        "</div></div>"
    )


class OasisTypeFromDistribution(unittest.TestCase):
    CASES = {
        "wood": [("r1", 25)],
        "wood_crop": [("r1", 25), ("r4", 25)],
        "clay": [("r2", 25)],
        "clay_crop": [("r2", 25), ("r4", 25)],
        "iron": [("r3", 25)],
        "iron_crop": [("r3", 25), ("r4", 25)],
        "crop": [("r4", 25)],
        "crop50": [("r4", 50)],
    }

    def test_all_oasis_types_parsed_from_distribution(self):
        for expected, rows in self.CASES.items():
            with self.subTest(expected=expected):
                html = _dist_html(rows)
                self.assertEqual(oc.parse_oasis_type(html), expected)
                parsed = oc.parse_oasis_details_html(html)
                self.assertEqual(parsed["status"], "ok")
                self.assertEqual(parsed["oasis_type"], expected)

    def test_real_server_dom_clay_crop(self):
        html = _dist_html([("r2", 25), ("r4", 25)]).replace('class="oasis"', 'class="oasis oasis-7"')
        self.assertEqual(oc.parse_oasis_resource_bonuses(html), {"clay": 25, "crop": 25})
        self.assertEqual(oc.parse_oasis_details_html(html)["oasis_type"], "clay_crop")

    def test_missing_or_unknown_distribution_is_none_and_falls_back_to_tiger(self):
        self.assertIsNone(oc.parse_oasis_type("<div id='tileDetails'><table id='troop_info'><tr><td>無</td></tr></table></div>"))
        self.assertIsNone(oc.parse_oasis_type(""))
        self.assertIsNone(oc.parse_oasis_details_html("<html><body>Login please</body></html>")["oasis_type"])
        for unknown in (None, "", "weird"):
            self.assertEqual(oc.strongest_spawn_for_oasis(unknown), ("tiger", 660))

    def test_strongest_spawn_mapping(self):
        self.assertEqual(oc.strongest_spawn_for_oasis("wood"), ("bear", 660))
        self.assertEqual(oc.strongest_spawn_for_oasis("wood_crop"), ("bear", 660))
        self.assertEqual(oc.strongest_spawn_for_oasis("clay"), ("spider", 360))
        self.assertEqual(oc.strongest_spawn_for_oasis("clay_crop"), ("bear", 660))
        self.assertEqual(oc.strongest_spawn_for_oasis("iron"), ("bat", 360))
        self.assertEqual(oc.strongest_spawn_for_oasis("iron_crop"), ("bear", 660))
        self.assertEqual(oc.strongest_spawn_for_oasis("crop"), ("tiger", 660))
        self.assertEqual(oc.strongest_spawn_for_oasis("crop50"), ("tiger", 660))

    def test_read_oasis_animals_returns_oasis_type(self):
        html = _dist_html([("r1", 25), ("r4", 25)])
        snap = {
            "url": "", "title": "", "headings": ["未被佔領的綠州 (3|4)"], "cx": "3", "cy": "4",
            "parts": [html], "html": html,
        }

        class Page:
            def goto(self, url, wait_until=None):
                pass

            def wait_for_selector(self, *a, **k):
                pass

            def wait_for_timeout(self, ms):
                pass

            def evaluate(self, js):
                return snap

        old_gap = oc.OASIS_READ_GAP_SECONDS
        oc.OASIS_READ_GAP_SECONDS = 0
        oc._last_oasis_read_at = 0.0
        try:
            info = oc.read_oasis_animals(Page(), 3, 4)
        finally:
            oc.OASIS_READ_GAP_SECONDS = old_gap
        self.assertEqual(info["status"], "ok")
        self.assertEqual(info["oasis_type"], "wood_crop")


class StrongestAnimalTravelBuffer(unittest.TestCase):
    LV20 = {"t4": 20, "t5": 20, "t6": 20}
    FARM = {"t4": 1, "t5": 1, "t6": 1}

    def test_existing_animals_keep_cushion_plus_strongest_animal(self):
        # 5965 s: boar 10 -> 16, wolf 8 -> 13 (existing cushion), plus ceil(5965/660)=10 bears.
        self.assertEqual(
            oc.buffer_animals_for_travel({"boar": 10, "wolf": 8}, 5965, "wood_crop"),
            {"boar": 16, "wolf": 13, "bear": 10},
        )
        # Strongest animal already present: added on top of its own cushion.
        self.assertEqual(oc.buffer_animals_for_travel({"bear": 2}, 660, "wood"), {"bear": 2 + 1})
        self.assertEqual(oc.buffer_animals_for_travel({"rat": 1}, 361, "clay"), {"rat": 2, "spider": 2})
        self.assertEqual(oc.buffer_animals_for_travel({"rat": 1}, 361, "iron_crop"), {"rat": 2, "bear": 1})
        self.assertEqual(oc.buffer_animals_for_travel({"rat": 1}, 361, "iron"), {"rat": 2, "bat": 2})

    def test_unknown_type_uses_tiger(self):
        self.assertEqual(oc.buffer_animals_for_travel({"boar": 10, "wolf": 8}, 5965, None), {"boar": 16, "wolf": 13, "tiger": 10})

    def test_empty_oasis_gets_travel_buffer(self):
        self.assertEqual(oc.buffer_animals_for_travel({}, 5965, "wood_crop"), {"bear": 10})
        self.assertEqual(oc.buffer_animals_for_travel({}, 5965, None), {"tiger": 10})
        self.assertEqual(oc.buffer_animals_for_travel({}, None, "wood_crop"), {})
        self.assertEqual(oc.buffer_animals_for_travel({}, 0, "wood_crop"), {})
        self.assertEqual(oc.buffer_animals_for_travel({"bear": 3}, None, "wood_crop"), {"bear": 3})

    def test_solve_empty_oasis_with_travel_simulates_buffer(self):
        base = oc.solve_oasis_clear(7, {}, clear_unit="t4", extra_unit="t6", smithy_levels=self.LV20,
                                    farm_troops=self.FARM, oasis_type="wood_crop")
        self.assertEqual(base["count"], 5)
        far = oc.solve_oasis_clear(7, {}, clear_unit="t4", extra_unit="t6", smithy_levels=self.LV20,
                                   farm_troops=self.FARM, travel_s=5965, oasis_type="wood_crop")
        self.assertEqual(far["buffered_animals"], {"bear": 10})
        self.assertEqual(far["oasis_type"], "wood_crop")
        self.assertGreater(far["count"], 5)
        # Without the buffer the 5-troop floor wave would leave stage 2 facing 10 bears.
        r1 = oc.simulate_oasis_clear(7, {"t4": 5, "t6": 1}, {"bear": 10}, smithy_levels=self.LV20, kind="raid")
        surv = {k: v - r1["defender_losses"].get(k, 0) for k, v in {"bear": 10}.items() if v - r1["defender_losses"].get(k, 0) > 0}
        r2 = oc.simulate_oasis_clear(7, self.FARM, surv, smithy_levels=self.LV20, kind="raid")
        self.assertGreater(sum(r2["attacker_losses"].values()), 0)
        # With the new count, stage 2 loses nothing against those 10 bears.
        r1 = oc.simulate_oasis_clear(7, {"t4": far["count"], "t6": 1}, {"bear": 10}, smithy_levels=self.LV20, kind="raid")
        surv = {k: v - r1["defender_losses"].get(k, 0) for k, v in {"bear": 10}.items() if v - r1["defender_losses"].get(k, 0) > 0}
        if surv:
            r2 = oc.simulate_oasis_clear(7, self.FARM, surv, smithy_levels=self.LV20, kind="raid")
            self.assertEqual(sum(r2["attacker_losses"].values()), 0)
            self.assertLess(r2["off_loss_rate"], 0.30)


class StageTwoSafetyThreshold(unittest.TestCase):
    LV20 = {"t4": 20, "t5": 20, "t6": 20}
    FARM = {"t4": 1, "t5": 1, "t6": 1}

    def _stage2(self, n, animals):
        r1 = oc.simulate_oasis_clear(7, {"t4": n, "t6": 1}, animals, smithy_levels=self.LV20, kind="raid")
        surv = {k: v - r1["defender_losses"].get(k, 0) for k, v in animals.items() if v - r1["defender_losses"].get(k, 0) > 0}
        if not surv:
            return surv, 0.0, 0
        r2 = oc.simulate_oasis_clear(7, self.FARM, surv, smithy_levels=self.LV20, kind="raid")
        return surv, r2["off_loss_rate"], sum(r2["attacker_losses"].values())

    def test_default_threshold_is_030(self):
        self.assertEqual(oc.STAGE2_MAX_LOSS_RATE, 0.30)

    def test_near_rounding_cliff_is_rejected(self):
        # 67|16 buffered pack: old rule (0 losses, rate < 0.5) accepted min_n=72 with stage-2 rate ~0.42.
        buffered = {"boar": 16, "wolf": 13, "bear": 10}
        surv, rate, losses = self._stage2(72, buffered)
        self.assertEqual(losses, 0)
        self.assertGreater(rate, 0.30)
        self.assertLess(rate, 0.50)
        loose = oc.solve_oasis_clear(7, {"boar": 10, "wolf": 8}, clear_unit="t4", extra_unit="t6",
                                     smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=5965,
                                     oasis_type="wood_crop", stage2_max_loss_rate=0.5)
        strict = oc.solve_oasis_clear(7, {"boar": 10, "wolf": 8}, clear_unit="t4", extra_unit="t6",
                                      smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=5965,
                                      oasis_type="wood_crop")
        self.assertEqual(loose["min_n"], 72)
        self.assertGreater(strict["min_n"], loose["min_n"])
        surv, rate, losses = self._stage2(strict["min_n"], strict["buffered_animals"])
        self.assertEqual(losses, 0)
        self.assertLess(rate, 0.30)
        surv, rate, losses = self._stage2(strict["min_n"] - 1, strict["buffered_animals"])
        self.assertTrue(losses > 0 or rate >= 0.30)

    def test_67_16_regression_stage_two_survives_actual_arrival(self):
        sim = oc.solve_oasis_clear(7, {"boar": 10, "wolf": 8}, clear_unit="t4", extra_unit="t6",
                                   smithy_levels=self.LV20, farm_troops=self.FARM, travel_s=5965,
                                   oasis_type="wood_crop")
        self.assertEqual(sim["buffered_animals"], {"boar": 16, "wolf": 13, "bear": 10})
        actual = {"boar": 10, "wolf": 10, "bear": 6}
        surv, rate, losses = self._stage2(sim["count"], actual)
        self.assertEqual(losses, 0)
        self.assertLess(rate, 0.30)
        # The old 17-troop wave lost stage 2 against the same arrival.
        surv, rate, losses = self._stage2(17, actual)
        self.assertGreater(losses, 0)
