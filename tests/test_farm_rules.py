"""Farm-list rules on fake data. No browser, no game, no config file."""

import sys
import types
import math
import unittest

# Keep the real bot_config.json untouched: travian.store writes it on import.
_store = types.ModuleType("travian.store")
_store.load = lambda: {"automations": {"farm_list": {}}}
_store.update = lambda mutator: None
sys.modules.setdefault("travian.store", _store)
# The browser module pulls in Camoufox. Rules tests do not need it.
_browser = types.ModuleType("travian.browser")
_browser.WAIT_FOR_TIMEOUT_MS = 5000
_browser.browser_page = None
sys.modules.setdefault("travian.browser", _browser)

from travian.modules import farm_rules as rules  # noqa: E402
from travian.modules.patrol import UNIT_FIELDS_PER_HOUR, sword_color  # noqa: E402


def slot(list_id=1, x=10, y=20, order=0, active=True, icon="1", name="", troops=None, distance=10.0, raid_at=None, **extra):
    row = {
        "list_id": list_id,
        "slot_id": f"{list_id}-{x}-{y}",
        "x": x,
        "y": y,
        "order": order,
        "active": active,
        "icon": icon,
        "target_name": name,
        "troops": troops if troops is not None else {"t4": 1, "t5": 1, "t6": 1},
        "distance": distance,
        "raid_at": raid_at,
    }
    row.update(extra)
    return row


def fresh_state():
    return rules.normalize_rules({})


class OasisDetection(unittest.TestCase):
    def test_first_row_decides(self):
        rows = [slot(order=1, name="PFirst's village"), slot(x=11, order=0, name="無人佔領的綠洲")]
        self.assertEqual(rules.classify_list(rows)[0], "oasis")
        rows = [slot(order=0, name="PFirst's village"), slot(x=11, order=1, name="Unoccupied oasis")]
        self.assertEqual(rules.classify_list(rows)[0], "farm")

    def test_flag_type_and_blank(self):
        self.assertEqual(rules.is_oasis_row(slot(is_oasis=True, name="x")), (True, "flag"))
        self.assertEqual(rules.is_oasis_row(slot(target_type="oasis")), (True, "type"))
        self.assertEqual(rules.is_oasis_row(slot(name="Natars 21|74")), (False, "name"))
        self.assertEqual(rules.is_oasis_row(slot(name="")), (True, "blank-name"))
        self.assertEqual(rules.is_oasis_row(slot(name="", village_name="18. Susanoo")), (False, "name"))

    def test_list_name_is_ignored(self):
        rows = [slot(order=0, name="Natars 1|1", list_name="oasis-wood-crop")]
        self.assertEqual(rules.classify_list(rows)[0], "farm")


class Swords(unittest.TestCase):
    def test_colours(self):
        self.assertEqual(sword_color("1"), "green")
        self.assertEqual(sword_color("2"), "yellow")
        self.assertEqual(sword_color("3"), "red")
        self.assertEqual(sword_color("lastRaidState attack_won_withoutLosses_small"), "green")
        self.assertEqual(sword_color("lastRaidState attack_won_withLosses_small"), "yellow")
        self.assertEqual(sword_color("lastRaidState attack_lost_small"), "red")
        self.assertIsNone(sword_color(""))
        self.assertIsNone(sword_color("-"))


class NonOasis(unittest.TestCase):
    def test_close_yellow_and_red_only_open_rows(self):
        state = fresh_state()
        self.assertEqual(rules.farm_row_action(slot(icon="2", name="v"), state), "close")
        self.assertEqual(rules.farm_row_action(slot(icon="3", name="v"), state), "close")
        self.assertEqual(rules.farm_row_action(slot(icon="1", name="v"), state), "ok")
        self.assertEqual(rules.farm_row_action(slot(icon="3", name="v", active=False), state), "skip")

    def test_alert_once_per_report(self):
        state = fresh_state()
        alerts = rules.Alerts(state, now=1000)
        row = slot(icon="3", name="v", raid_at=1797500000)
        key = f"{rules.row_key(row)}:{row['raid_at']}"
        self.assertTrue(alerts.once("sword", key, "first"))
        self.assertFalse(alerts.once("sword", key, "again"))
        text = alerts.render()
        self.assertIn("非綠洲羊單黃/紅劍", text)
        self.assertEqual(text.count("- "), 1)
        newer = f"{rules.row_key(row)}:1797500999"
        self.assertTrue(rules.Alerts(state, now=2000).once("sword", newer, "new report"))

    def test_link_uses_server(self):
        self.assertEqual(
            rules.position_link("https://example.test/", 5, -7),
            "https://example.test/position_details.php?x=5&y=-7",
        )


class Ownership(unittest.TestCase):
    NOTICE = "由於所有權變更，以下目標已被停用：\nNatars 22|46, 18. Susanoo, 已被佔領的綠洲 (173|103), Natars \u202d95\u202c|115, Natars -70|56 ×"

    def test_parse_and_match(self):
        entries = rules.parse_ownership_notice(self.NOTICE)
        points = {(item["x"], item["y"]) for item in entries if item["x"] is not None}
        self.assertEqual(points, {(22, 46), (173, 103), (95, 115), (-70, 56)})
        self.assertTrue(rules.ownership_match(slot(x=-70, y=56, active=False), entries))
        self.assertTrue(rules.ownership_match(slot(x=1, y=1, name="18. Susanoo"), entries))
        self.assertIsNone(rules.ownership_match(slot(x=1, y=1, name="other"), entries))

    def test_excluded_from_both_rules(self):
        state = fresh_state()
        row = slot(x=-70, y=56, active=False, icon="3")
        state["ownership"][rules.row_key(row)] = {"at": 1}
        self.assertEqual(rules.farm_row_action(row, state), "ownership")
        self.assertEqual(rules.oasis_row_action(row, state, 10), "ownership")


class OasisRows(unittest.TestCase):
    def test_red_open_row_is_cleared(self):
        self.assertEqual(rules.oasis_row_action(slot(icon="3"), fresh_state(), 100), "clear")

    def test_off_rows_are_candidates_unless_closed_by_red(self):
        state = fresh_state()
        self.assertEqual(rules.oasis_row_action(slot(active=False, icon="1"), state, 100), "candidate")
        row = slot(active=False, icon="3")
        state["closed"][rules.row_key(row)] = {"reason": "sword"}
        # Still red, but a closed row never gets a new report: it is a candidate for clearing again.
        self.assertEqual(rules.oasis_row_action(row, state, 100), "candidate")
        state["closed"][rules.row_key(row)] = {"reason": "plan"}
        self.assertEqual(rules.oasis_row_action(row, state, 100), "candidate")

    def test_grace_keeps_reopened_row(self):
        state = fresh_state()
        sent = 1_797_500_000
        old = slot(icon="3", raid_at=sent - 600)
        rules.start_grace(state, old, sent, sent + 1800)
        self.assertEqual(rules.oasis_row_action(old, state, sent + 60), "grace")
        # A red raid landing well after clearing/follow-up departed (e.g. 159|140 at 17:22:42)
        # fought the post-clear oasis and proved animals are present; break grace so it closes/clears.
        early = slot(icon="3", raid_at=sent + 900)
        self.assertEqual(rules.oasis_row_action(early, state, sent + 1000), "clear")
        landed_red = slot(icon="3", raid_at=sent + 1800)
        self.assertEqual(rules.oasis_row_action(landed_red, state, sent + 1900), "close_red")
        landed_green = slot(icon="1", raid_at=sent + 1800)
        self.assertEqual(rules.oasis_row_action(landed_green, state, sent + 1900), "ok")

    def test_grace_estimate_and_expiry(self):
        state = fresh_state()
        row = slot(icon="3", troops={"t4": 1, "t6": 1}, distance=14.0)
        rules.start_grace(state, row, 1_797_500_000, None, tribe=7)
        # Marauder 14 fields/h over 14 fields is one hour.
        self.assertAlmostEqual(state["grace"][rules.row_key(row)]["arrive"], 1_797_503_600, places=3)
        self.assertEqual(rules.oasis_row_action(row, state, 1_797_503_600 + rules.GRACE_MAX_SECONDS + 1), "clear")


class ClearWave(unittest.TestCase):
    def test_hun_rainbow_adds_one_marauder(self):
        home = {"t4": 1000, "t5": 50, "t6": 40}
        wave = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, home, ["t4", "t5", "t6"])
        self.assertEqual(wave["units"], {"t4": 200, "t6": 1})
        self.assertEqual(wave["slowest"], "t6")

    def test_gaul_adds_haeduan(self):
        wave = rules.clear_wave(3, {"t4": 1, "t6": 1}, {"t4": 500, "t6": 10}, ["t4", "t6"])
        self.assertEqual(wave["units"], {"t4": 200, "t6": 1})

    def test_slowest_is_clear_unit(self):
        wave = rules.clear_wave(7, {"t4": 2}, {"t4": 500}, ["t4"])
        self.assertEqual(wave["units"], {"t4": 200})
        roman = rules.clear_wave(1, {"t5": 1, "t6": 1}, {"t5": 400, "t6": 5}, ["t5", "t6"])
        self.assertEqual(roman["units"], {"t5": 200, "t6": 1})
        teuton = rules.clear_wave(2, {"t6": 2}, {"t1": 900, "t6": 300}, ["t6"])
        self.assertEqual(teuton["units"], {"t1": 200, "t6": 1})

    def test_teuton_clear_wave_is_200_clubswingers_plus_slowest_cavalry(self):
        self.assertEqual(rules.CLEAR_UNIT[2], "t1")
        wave = rules.clear_wave(2, {"t5": 1, "t6": 1}, {"t1": 900, "t5": 50, "t6": 50}, ["t5", "t6"])
        # Clubswinger 7 fields/h, Teutonic Knight 9, cavalry 10: the Knight is the slowest cavalry.
        self.assertEqual(wave["units"], {"t1": 200, "t6": 1})
        # The wave moves at the Clubswinger speed.
        self.assertEqual(rules.clear_wave_speed(2, wave["units"]), 7)
        # Other tribes unchanged.
        self.assertEqual(rules.CLEAR_UNIT[3], "t4")
        self.assertEqual(rules.CLEAR_UNIT[7], "t4")
        self.assertEqual(rules.CLEAR_UNIT[1], "t5")

    def test_teuton_row_with_clubswingers_sends_200_clubswingers_only(self):
        home = {"t1": 900, "t5": 50, "t6": 300}
        # The row's rainbow includes Clubswingers, the slowest unit: no extra cavalry.
        wave = rules.clear_wave(2, {"t1": 1, "t6": 1}, home, ["t6"])
        self.assertEqual(wave["units"], {"t1": 200})
        self.assertEqual(wave["slowest"], "t1")
        wave = rules.clear_wave(2, {"t1": 1, "t5": 1, "t6": 1}, home, ["t5", "t6"])
        self.assertEqual(wave["units"], {"t1": 200})
        # A row without Clubswingers keeps 200 Clubswingers plus one slowest cavalry.
        self.assertEqual(rules.clear_wave(2, {"t5": 1, "t6": 1}, home, ["t5", "t6"])["units"], {"t1": 200, "t6": 1})
        # Other tribes unchanged.
        self.assertEqual(rules.clear_wave(7, {"t4": 1, "t6": 1}, {"t4": 900, "t6": 40}, ["t4", "t6"])["units"], {"t4": 200, "t6": 1})

    def test_follow_up_waits_when_it_would_land_before_the_clearing_wave(self):
        # Teuton row of cavalry (9-10 fields/h) follows a Clubswinger wave (7): faster, so it waits.
        self.assertEqual(rules.follow_delay_until(1000.0, 3000.0, 2200.0), 1000.0 + 3000.0 + rules.FOLLOW_MARGIN_SECONDS)
        # A follow-up no faster than the clearing wave leaves right away.
        self.assertIsNone(rules.follow_delay_until(1000.0, 3000.0, 3000.0))
        self.assertIsNone(rules.follow_delay_until(1000.0, 3000.0, 3500.0))

    def test_egyptian_clears_with_chariot_and_spartan_does_not(self):
        wave = rules.clear_wave(6, {"t5": 2}, {"t6": 999, "t5": 999}, ["t5", "t6"])
        self.assertNotIn("skip", wave)
        self.assertIn("t6", wave["units"])
        self.assertEqual(rules.clear_wave(8, {"t6": 1}, {"t6": 999}, ["t6"])["skip"], "tribe_off")

    def test_missing_slowest(self):
        wave = rules.clear_wave(7, {"t4": 1, "t6": 1}, {"t4": 900, "t6": 0}, ["t4", "t6"])
        self.assertEqual(wave["skip"], "missing_slowest")

    def test_follow_wave_must_fit(self):
        wave = rules.clear_wave(7, {"t4": 5, "t6": 5}, {"t4": 205, "t6": 3}, ["t4", "t6"])
        self.assertEqual(wave["skip"], "follow_short")
        pending = rules.clear_wave(7, {"t4": 1}, {"t4": 202}, ["t4"], pending_need={"t4": 5})
        self.assertEqual(pending["skip"], "follow_short")

    def test_short_clear(self):
        self.assertEqual(rules.clear_wave(7, {"t4": 1}, {"t4": 150}, ["t4"])["skip"], "short_clear")


class TroopPlan(unittest.TestCase):
    def rows(self, actives):
        # Hun rainbow 1/1/1, 9.5 fields → slowest marauder 14 f/h → round trip 4886 s → 9 waves.
        return [
            slot(list_id=1 + index // 3, x=index, y=0, order=index % 3, active=active, troops={"t4": 1, "t5": 1, "t6": 1}, distance=9.5)
            for index, active in enumerate(actives)
        ]

    def test_round_trip_formula(self):
        plan = rules.row_plan_need(slot(troops={"t4": 1, "t5": 1, "t6": 1}, distance=9.5), 7)
        self.assertAlmostEqual(plan["trip"], 2 * 9.5 / 14 * 3600)
        self.assertEqual(plan["waves"], 8)
        self.assertEqual(plan["need"], {"t4": 8, "t5": 8, "t6": 8})

    def test_closes_from_the_end(self):
        rows = self.rows([True] * 6)
        # Home 3 each, 8 waves of every open row on the road: total 3 + 6*8 = 51 → 5 rows of 9.
        plan = rules.plan_village(rows, 7, {"t4": 3, "t5": 3, "t6": 3})
        self.assertEqual([item["x"] for item in plan["close"]], [5])
        self.assertEqual(len(plan["keep"]), 5)
        self.assertEqual(plan["open"], [])

    def test_reopens_in_order_as_many_as_the_troops_allow(self):
        rows = self.rows([True, True, False, False, False, False])
        plan = rules.plan_village(rows, 7, {"t4": 200, "t5": 200, "t6": 200})
        self.assertEqual([item["x"] for item in plan["open"]], [2, 3, 4, 5])
        self.assertEqual(plan["close"], [])

    def test_reopen_needs_margin(self):
        rows = self.rows([True, False])
        # With PLAN_GAP_SECONDS=615, each row needs 8 waves (7 on road); adding second needs 16.
        tight = rules.plan_village(rows, 7, {"t4": 9, "t5": 9, "t6": 9})
        self.assertEqual(tight["open"], [])
        roomy = rules.plan_village(rows, 7, {"t4": 12, "t5": 12, "t6": 12})
        self.assertEqual([item["x"] for item in roomy["open"]], [1])

    def test_reopen_margin_is_one_point_five_percent(self):
        self.assertEqual(rules.REOPEN_HEADROOM, 0.005)
        self.assertEqual(rules.PLAN_GAP_SECONDS, 616)
        self.assertEqual(rules.CLEAR_STEADY_MARGIN, 0.0)
        rows = [slot(list_id=1, x=i, y=0, order=i, active=False, troops={"t5": 1}, distance=1.0) for i in range(110)]
        # With PLAN_GAP_SECONDS=615 and burst=0.08 (min 10), steady need for N distance=1 rows is ceil(N*trip/615)+10
        self.assertGreater(len(rules.plan_village(rows, 7, {"t5": 100})["open"]), 90)
        self.assertGreater(len(rules.plan_village(rows, 7, {"t5": 98})["open"]), 90)

    def test_multi_list_steady_need_removes_cross_list_rounding_waste(self):
        # Simulate a 2-list village like 08: 83 rows in list 483 + 54 rows in list 707,
        # each with trip/gap ~ 9.2 (discrete floor+1 = 10 -> 1370 total, while exact + max_list = 1261 + 83 = 1344).
        # With distance=11.0 (Hun t6 speed=14 -> trip=5657.14s, 5657.14/610 = 9.274 -> discrete 10).
        l1 = [slot(list_id=483, x=i, y=1, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=11.0) for i in range(83)]
        l2 = [slot(list_id=707, x=i, y=2, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=11.0) for i in range(54)]
        items = [(s, rules.row_plan_need(s, 7)) for s in l1 + l2]
        discrete = sum(pl["need"]["t6"] for _, pl in items)
        steady = rules.steady_troop_need(items)
        self.assertEqual(discrete, 1370)
        # Continuous exact + largest single list wave (83) is strictly tighter than naive discrete sum
        self.assertLess(steady["t6"], discrete)
        self.assertEqual(steady["t6"], math.ceil(137 * (5657.142857142857 / 616.0)) + 6)

    def test_no_reopen_while_closing(self):
        rows = self.rows([True, True, True, False])
        plan = rules.plan_village(rows, 7, {"t4": 0, "t5": 0, "t6": 0})
        self.assertTrue(plan["close"])
        self.assertEqual(plan["open"], [])

    def test_unread_rows_stop_the_plan(self):
        rows = [slot(troops={}, distance=5)]
        self.assertTrue(rules.plan_village(rows, 7, {"t4": 9})["unread"])


class ElevenMinutes(unittest.TestCase):
    def test_overdue_rows(self):
        state = fresh_state()
        fresh, late, off = slot(x=1), slot(x=2), slot(x=3, active=False)
        state["row_sent"][rules.row_key(fresh)] = 1000
        state["row_sent"][rules.row_key(late)] = 1000 - 700
        state["row_sent"][rules.row_key(off)] = 0
        found = rules.overdue_rows([fresh, late, off], state, 1000 + 30)
        self.assertEqual([item[0]["x"] for item in found], [2])

    def test_record_row_sends_and_refusals(self):
        state = fresh_state()
        rows = [slot(x=1), slot(x=2)]
        arrivals = [
            {"slot_id": rows[0]["slot_id"], "x": 1, "y": 20, "failed": False},
            {"slot_id": None, "x": 2, "y": 20, "failed": True, "error": "not enough troops"},
        ]
        refused = rules.record_row_sends(state, 1, arrivals, 5000, rows)
        self.assertEqual(state["row_sent"], {rules.row_key(rows[0]): 5000})
        self.assertEqual(refused[0]["slot"]["x"], 2)


class Alerting(unittest.TestCase):
    def test_cooldown_and_grouping(self):
        state = fresh_state()
        first = rules.Alerts(state, now=1000)
        self.assertTrue(first.every("overdue", "row", "late"))
        self.assertFalse(first.every("overdue", "row", "late again"))
        for index in range(15):
            first.always("plan", f"row {index}")
        text = first.render()
        self.assertIn("【羊單列超過 11 分鐘未發】", text)
        self.assertIn("…另 3 筆", text)
        later = rules.Alerts(state, now=1000 + rules.COOLDOWN_SECONDS["overdue"] + 1)
        self.assertTrue(later.every("overdue", "row", "late"))

    def test_stash_carries_to_next_round(self):
        state = fresh_state()
        broken = rules.Alerts(state, now=1)
        broken.always("skipped", "list A")
        broken.stash()
        self.assertEqual(rules.Alerts(state, now=2).render().count("list A"), 1)
        self.assertEqual(rules.Alerts(state, now=3).render(), "")


class Speeds(unittest.TestCase):
    OFFICIAL = {
        1: (6, 5, 7, 16, 14, 10),
        2: (7, 7, 6, 9, 10, 9),
        3: (7, 6, 17, 19, 16, 13),
        6: (7, 6, 7, 16, 15, 10),
        7: (6, 6, 19, 16, 15, 14),
        8: (6, 9, 8, 6, 16, 9),
    }

    def test_matches_official_table(self):
        for tribe, speeds in self.OFFICIAL.items():
            table = UNIT_FIELDS_PER_HOUR[tribe]
            self.assertEqual(tuple(table[f"t{index}"] for index in range(1, 7)), speeds, tribe)

    def test_rainbow_slowest(self):
        self.assertEqual(rules.slowest_cavalry(7, {"t4": 1, "t5": 1, "t6": 1}), "t6")
        self.assertEqual(rules.slowest_cavalry(7, {"t4": 1, "t5": 1}), "t5")
        self.assertEqual(rules.slowest_cavalry(3, {"t4": 1, "t5": 1, "t6": 1}), "t6")


class Messages(unittest.TestCase):
    def test_regular_rounds_are_quiet_and_errors_deduped(self):
        from travian.functions import farm_list as job

        job._last_error.clear()
        self.assertEqual(job.to_telegram_message({"started": True, "raids_sent": 30, "alert_text": ""}), "")
        self.assertEqual(job.to_telegram_message({"alert_text": "【x】"}), "【x】")
        first = job.to_telegram_message({"error": "Locator.click: Timeout 5000ms exceeded."}, now=100)
        self.assertIn("執行錯誤", first)
        self.assertEqual(job.to_telegram_message({"error": "Locator.click: Timeout 5000ms exceeded."}, now=200), "")
        self.assertTrue(job.to_telegram_message({"error": "Locator.click: Timeout"}, now=100 + job.ERROR_COOLDOWN_SECONDS + 1))


class FakeLocator:
    def __init__(self, attrs=None, count=1):
        self.attrs = attrs or {}
        self._count = count
        self.first = self

    def count(self):
        return self._count

    def get_attribute(self, name):
        return self.attrs.get(name)

    def locator(self, selector):
        if "selectOne" in selector:
            return FakeLocator({"data-slot-id": "77"})
        raise AssertionError("an already-off row must not open its menu")


class Deactivate(unittest.TestCase):
    def test_already_off_is_reported_as_such(self):
        from travian.modules import farm_list as module

        row = FakeLocator({"class": "slot disabled"})
        self.assertEqual(module._deactivate_row(None, row), {"slot_id": "77", "already": True})




class InflightWaveTruncationRegressionTests(unittest.TestCase):
    def test_open_row_inflight_waves_preserves_ceil_phase_sends(self):
        # trip=11935s, gap=610s -> floor=19, ceil=20; 20 sends in (now-trip, now] must NOT truncate to 19.
        slot = {"list_id": 2210, "x": 67, "y": 16, "active": True, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 152.0}
        plan = {"trip": 11935.0, "out": 19, "per_wave": {"t4": 1, "t5": 1, "t6": 1}, "need": {"t4": 20, "t5": 20, "t6": 20}}
        now = 200_000.0
        stamps = [now - 10.0 - i * 610.0 for i in range(20)]  # oldest is now - 11600s > now - 11935s
        state = {
            "meta": {"sends_tracked_since": now - 20_000.0},
            "row_sends": {rules.row_key(slot): list(reversed(stamps))},
        }
        self.assertEqual(rules.open_row_inflight_waves(slot, plan, state, now, gap=610.0), 20)

    def test_open_row_inflight_waves_counts_short_trip_below_gap(self):
        # trip=400s < gap=610s -> floor=0, but 1 wave just left 100s ago is genuinely in flight.
        slot = {"list_id": 483, "x": 1, "y": 1, "active": True, "troops": {"t4": 1}, "distance": 1.0}
        plan = {"trip": 400.0, "out": 0, "per_wave": {"t4": 1}, "need": {"t4": 1}}
        now = 100_000.0
        state = {
            "meta": {"sends_tracked_since": now - 5_000.0},
            "row_sends": {rules.row_key(slot): [now - 100.0]},
        }
        self.assertEqual(rules.open_row_inflight_waves(slot, plan, state, now, gap=610.0), 1)

    def test_plan_village_total_conserved_when_ceil_wave_leaves_home(self):
        # Before send: 19 waves out, home=21 -> total=40.
        # Right after send: 20 waves out, home=20 -> total MUST remain 40 (no false close).
        slot = {"list_id": 2210, "x": 67, "y": 16, "active": True, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 152.0}
        plan_need = rules.row_plan_need(slot, 7, gap=610.0, world_speed=1.0, artifact=2.0, ts_level=20)
        trip = plan_need["trip"]
        out_floor = plan_need["out"]
        now = 200_000.0
        stamps_before = [now - 600.0 - i * 610.0 for i in range(out_floor)]
        state_before = {
            "meta": {"sends_tracked_since": now - trip - 1000.0},
            "row_sends": {rules.row_key(slot): list(reversed(stamps_before))},
        }
        p_before = rules.plan_village(
            [slot], 7, {"t4": 21, "t5": 21, "t6": 21},
            gap=610.0, world_speed=1.0, artifact=2.0, ts_level=20, state=state_before, now=now,
        )
        # Send fires 10s later: home drops by 1, new send timestamp added inside window
        now_after = now + 10.0
        stamps_after = list(reversed(stamps_before)) + [now_after - 1.0]
        state_after = {
            "meta": {"sends_tracked_since": now - trip - 1000.0},
            "row_sends": {rules.row_key(slot): stamps_after},
        }
        p_after = rules.plan_village(
            [slot], 7, {"t4": 20, "t5": 20, "t6": 20},
            gap=610.0, world_speed=1.0, artifact=2.0, ts_level=20, state=state_after, now=now_after,
        )
        self.assertEqual(p_before["total"]["t5"], p_after["total"]["t5"])
        self.assertEqual(len(p_after["close"]), 0)


if __name__ == "__main__":
    unittest.main()


class ClearDemandReserve(unittest.TestCase):
    """The clearing reserve follows the real farm demand, not idle troops of other types."""

    def oasis(self, n, troops=None):
        return [{"list_id": 1, "x": i, "y": 0, "active": True, "troops": troops or {"t4": 1, "t5": 1, "t6": 1}, "distance": 3.0}
                for i in range(n)]

    def test_village_08_idle_t5_t6_do_not_lock_clearing_waves(self):
        # 08: only a few oasis rows open, t5 ~1684 and t6 ~1640 idle at home, t4 ~1900.
        rows = self.oasis(8)
        demand = rules.clear_demand(7, rows, [], 2 * 1100)
        demand["total"] = {"t4": 1900, "t5": 1684, "t6": 1640}
        home = {"t4": 1900, "t5": 1684, "t6": 1640}
        sent = 0
        for _ in range(6):
            wave = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, home, ["t4", "t5", "t6"], demand=demand)
            if wave.get("skip"):
                break
            sent += 1
            home = dict(home, t4=home["t4"] - 200, t6=home["t6"] - 1)
        self.assertGreaterEqual(sent, 5)
        self.assertLess(wave.get("reserve", 0), 1617)

    def test_high_load_stops_before_open_rows_run_short(self):
        rows = self.oasis(40, {"t4": 20, "t5": 1, "t6": 1})
        farm = [{"list_id": 2, "x": 1, "y": 1, "active": True, "troops": {"t4": 300}, "distance": 5.0}]
        demand = rules.clear_demand(7, rows, farm, 1200)
        wave = rules.clear_wave(7, {"t4": 20}, {"t4": 700, "t5": 900, "t6": 900}, ["t4"], demand=demand)
        self.assertEqual(wave["skip"], "demand_reserve")
        self.assertIn("left", wave)
        self.assertIn("need", wave)

    def test_steady_cap_stops_even_when_home_has_troops_now(self):
        rows = self.oasis(30, {"t4": 10, "t5": 1, "t6": 1})
        demand = rules.clear_demand(7, rows, [], 600)
        demand["window"] = {"t4": 0}
        demand["total"] = {"t4": 1200}
        demand["clearing_out"] = {"t4": 400}
        wave = rules.clear_wave(7, {"t4": 10}, {"t4": 1400, "t5": 900, "t6": 900}, ["t4"], demand=demand)
        self.assertEqual(wave["skip"], "steady_cap")

    def test_steady_cap_does_not_deadlock_plan_village_reopen_for_village_08(self):
        # Reproduce 08 (17314) deadlock: plan_village approves opening oasis-2 rows with REOPEN_HEADROOM,
        # and clear_wave must NOT block them with steady_cap when remaining total >= steady.
        oasis1 = [slot(list_id=483, x=i, y=1, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=11.0) for i in range(83)]
        oasis2_open = [slot(list_id=707, x=i, y=2, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=14.0) for i in range(54)]
        oasis2_off = [slot(list_id=707, x=100 + i, y=2, order=54 + i, active=False, troops={"t4": 1, "t5": 1, "t6": 1}, distance=14.0) for i in range(5)]
        rows = oasis1 + oasis2_open + oasis2_off
        # Give enough home so plan_village wants to open at least 1 candidate row.
        plan = rules.plan_village(rows, 7, {"t4": 500, "t5": 480, "t6": 300})
        self.assertTrue(plan["open"])
        cand = plan["open"][0]
        demand = rules.clear_demand(7, oasis1 + oasis2_open + [cand], [], 2 * 5174)
        demand["total"] = plan["total"]
        demand["clearing_out"] = {}
        wave = rules.clear_wave(7, cand["troops"], {"t4": 500, "t5": 480, "t6": 300}, ["t4", "t5", "t6"], count=22, demand=demand)
        self.assertNotIn("skip", wave)
        self.assertEqual(wave["units"], {"t4": 22, "t6": 1})

    def test_non_oasis_rows_count_one_home_wave_in_steady_capacity(self):
        # 08: the plan total is home + oasis waves on the road, not the non-oasis waves
        # on the road, so a far non-oasis row must not add every wave to the steady need.
        oasis = self.oasis(9)
        near = rules.clear_demand(7, oasis, [{"list_id": 2, "x": 1, "y": 1, "active": True, "troops": {"t4": 300}, "distance": 3.0}], 600)
        far = rules.clear_demand(7, oasis, [{"list_id": 2, "x": 1, "y": 1, "active": True, "troops": {"t4": 300}, "distance": 60.0}], 600)
        self.assertEqual(near["steady"].get("t4"), far["steady"].get("t4"))
        self.assertEqual(far["steady"].get("t4", 0) - rules.clear_demand(7, oasis, [], 600)["steady"].get("t4", 0), 300)

    def test_village_08_steady_cap_does_not_block_when_plan_keeps_every_row(self):
        # Live 17:17: plan kept all 86 rows with total t4 ~2068, but steady_cap asked 6497.
        oasis_open = self.oasis(9)
        farm = [{"list_id": 1691, "x": i, "y": 1, "active": True, "troops": {"t4": 50, "t1": 300}, "distance": 40.0} for i in range(15)]
        demand = rules.clear_demand(7, oasis_open + self.oasis(1), farm, 600)
        demand["total"] = {"t4": 2068, "t5": 1674, "t6": 1635}
        wave = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, {"t4": 1900, "t5": 1674, "t6": 1635}, ["t4", "t5", "t6"], demand=demand)
        self.assertNotEqual(wave.get("skip"), "steady_cap")

    def test_reserve_is_one_burst_not_every_send_while_the_wave_is_away(self):
        rows = self.oasis(40, {"t4": 2, "t5": 1, "t6": 1})
        farm = [{"list_id": 2, "x": 1, "y": 1, "active": True, "troops": {"t4": 100}, "distance": 30.0}]
        demand = rules.clear_demand(7, rows, farm, 4400)
        # The open oasis rows send as one batch, so the burst is every open row.
        self.assertEqual(demand["burst"]["t4"], 40 * 2)
        self.assertGreater(demand["window"]["t4"], demand["burst"]["t4"])

    def test_village_08_live_numbers_allow_the_small_clearing_wave(self):
        # Live 23:2x: 08 total t4 ~2020, home after a 5 wave ~1795, old reserve 1874 blocked -145|160.
        # 43 open oasis rows of t4 1 plus the candidate; farm rows of 08 send mostly t1.
        rows = self.oasis(44, {"t4": 1, "t5": 1, "t6": 1})
        demand = rules.clear_demand(7, rows, [], 2 * 2200)
        demand["total"] = {"t4": 2020, "t5": 1640, "t6": 1627}
        wave = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, {"t4": 1800, "t5": 1640, "t6": 1627}, ["t4", "t5", "t6"], count=5, demand=demand)
        self.assertNotIn("skip", wave)
        self.assertEqual(wave["units"], {"t4": 5, "t6": 1})
        self.assertLessEqual(wave["reserve"], 60)

    def test_village_09_heavy_row_may_wait_but_floor_row_behind_goes(self):
        # Live: 09 home after clearing ~750-935 of t4 while ~144 oasis rows are open.
        rows = self.oasis(145, {"t4": 1, "t5": 1, "t6": 1})
        demand = rules.clear_demand(7, rows, [], 2 * 1500)
        demand["total"] = {"t4": 8700, "t5": 1840, "t6": 2192}
        home = {"t4": 935, "t5": 1840, "t6": 2192}
        heavy = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, home, ["t4", "t5", "t6"], count=189, demand=demand)
        floor = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, home, ["t4", "t5", "t6"], count=5, demand=demand)
        self.assertNotIn("skip", floor)
        self.assertLess(floor["reserve"], 250)
        # Whatever the heavy row decides, it is not blocked by an inflated multi-round window.
        self.assertNotEqual(heavy.get("skip"), "steady_cap")

    def test_burst_reserve_still_stops_when_home_cannot_cover_the_next_send(self):
        rows = self.oasis(40, {"t4": 20, "t5": 1, "t6": 1})
        farm = [{"list_id": 2, "x": 1, "y": 1, "active": True, "troops": {"t4": 300}, "distance": 5.0}]
        demand = rules.clear_demand(7, rows, farm, 4400)
        expected_burst = 40 * 20
        wave = rules.clear_wave(7, {"t4": 20}, {"t4": 700, "t5": 900, "t6": 900}, ["t4"], demand=demand)
        self.assertEqual(wave["skip"], "demand_reserve")
        self.assertEqual(wave["need"], math.ceil((expected_burst + 20) * 1.10))
        ok = rules.clear_wave(7, {"t4": 20}, {"t4": 1150, "t5": 900, "t6": 900}, ["t4"], demand=demand)
        self.assertNotIn("skip", ok)

    def test_village_08_142_oasis_rows_does_not_block_small_clear_at_150_home_t4(self):
        oasis1 = [slot(list_id=483, x=i, y=1, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=11.0) for i in range(83)]
        oasis2 = [slot(list_id=707, x=i, y=2, order=i, active=True, troops={"t4": 1, "t5": 1, "t6": 1}, distance=14.0) for i in range(59)]
        demand = rules.clear_demand(7, oasis1 + oasis2, [], 2 * 5400)
        wave = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, {"t4": 150, "t5": 450, "t6": 120}, ["t4", "t5", "t6"], count=9, demand=demand)
        # 142 open oasis rows send together, so a 9-troop clear that leaves 141 t4 home
        # cannot cover the next oasis batch (ceil(143 * 1.10) = 158) and must wait.
        self.assertEqual(wave.get("skip"), "demand_reserve")
        ok = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, {"t4": 170, "t5": 450, "t6": 200}, ["t4", "t5", "t6"], count=9, demand=demand)
        self.assertNotIn("skip", ok)
        self.assertEqual(ok["units"], {"t4": 9, "t6": 1})
        low = rules.clear_wave(7, {"t4": 1, "t5": 1, "t6": 1}, {"t4": 30, "t5": 450, "t6": 120}, ["t4", "t5", "t6"], count=9, demand=demand)
        self.assertEqual(low["skip"], "demand_reserve")

    def test_teuton_clubswinger_wave_still_200(self):
        demand = rules.clear_demand(2, self.oasis(3, {"t1": 1, "t6": 1}), [], 900)
        wave = rules.clear_wave(2, {"t1": 1, "t6": 1}, {"t1": 900, "t6": 300}, ["t6"], demand=demand)
        self.assertEqual(wave["units"], {"t1": 200})


class InflightTroopsTests(unittest.TestCase):
    def test_closed_rows_inflight_tracks_return_window_and_avoids_double_count(self):
        # Hun t4/t5/t6 (slowest t6 = 14 f/h). distance=7 => leg=1800s, trip=3600s, gap=600s => waves=7, out=6.
        slot = {
            "list_id": 1, "x": 10, "y": 10, "active": False,
            "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0,
        }
        now = 10_000.0
        state = rules.normalize_rules({"row_sent": {rules.row_key(slot): now - 100.0}})
        # Just sent 100s ago -> remaining 3500s -> capped at out=6
        self.assertEqual(rules.closed_rows_inflight([slot], state, 7, now, gap=600), {"t4": 6, "t5": 6, "t6": 6})
        # Halfway back (1800s elapsed -> 1800s remaining -> 3 waves still out)
        self.assertEqual(rules.closed_rows_inflight([slot], state, 7, now + 1700.0, gap=600), {"t4": 3, "t5": 3, "t6": 3})
        # Fully returned (3600s elapsed -> 0 waves out, no double count with home)
        self.assertEqual(rules.closed_rows_inflight([slot], state, 7, now + 3500.0), {})
        # Active rows are ignored here (already counted in plan_village)
        active_slot = {**slot, "active": True}
        self.assertEqual(rules.closed_rows_inflight([active_slot], state, 7, now), {})

    def test_clearing_waves_inflight_and_prune(self):
        state = rules.normalize_rules({})
        now = 10_000.0
        rules.record_clearing_wave(state, "18818", "1397:164|166", {"t4": 189, "t6": 1}, now, 7028.0)
        self.assertEqual(rules.clearing_waves_inflight(state, "18818", now + 1000.0), {"t4": 189, "t6": 1})
        self.assertEqual(rules.clearing_waves_inflight(state, "17314", now + 1000.0), {})
        # Once returned, no longer counted and pruned
        self.assertEqual(rules.clearing_waves_inflight(state, "18818", now + 7028.0), {})
        rules.prune_rules(state, now + 7028.0)
        self.assertEqual(state["clearing_waves"], {})

    def test_clearing_waves_out_are_not_oasis_usable_for_plan_or_dead_farm_surplus(self):
        # Live 09-3C shape: oasis rows of 1/1/1 plus long clearing waves still out.
        rows = [
            {"list_id": 1397, "x": i, "y": 1, "order": i, "active": True, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0}
            for i in range(200)
        ]
        now = 10_000.0
        state = rules.normalize_rules({})
        for i, units in enumerate(({"t4": 874}, {"t4": 467}, {"t4": 1116}, {"t4": 579})):
            rules.record_clearing_wave(state, "18818", f"1397:{i}|9", units, now, 20000.0)
        self.assertEqual(rules.clearing_waves_inflight(state, "18818", now + 600.0), {"t4": 3036})
        inflight = rules.village_inflight_troops(rows, state, "18818", 7, now + 600.0, gap=600)
        self.assertEqual(inflight, {})
        home = {"t4": 100, "t5": 2500, "t6": 2500}
        plan = rules.plan_village(rows, 7, home, gap=600, inflight=inflight, state=state, now=now + 600.0)
        without = rules.plan_village(rows, 7, home, gap=600, state=state, now=now + 600.0)
        self.assertEqual(plan["total"], without["total"])
        # Dead-farm surplus is capped by total_owned = plan_total, so troops away on clearing
        # waves are not offered to probes either.
        away = dict(plan["total"]); away["t4"] -= 3036
        home_big = {"t4": 3000, "t5": 2500, "t6": 2500}
        real = rules.dead_farm_surplus_budget(home_big, rows, tribe=7, total_owned=away)
        fake = rules.dead_farm_surplus_budget(home_big, rows, tribe=7, total_owned=plan["total"])
        self.assertLess(real.get("t4", 0), fake.get("t4", 0))

    def test_plan_village_inflight_prevents_close_spiral(self):
        # 2 active rows + 1 recently closed row (distance=7, trip=3600, out=6, need=7 each).
        # Village actually owns 21 of each unit: 14 on the 2 active rows (12 out, 2 home) + 6 still out from the closed row + 1 spare home = 3 at home.
        # Without inflight, total = 3 + 12 = 15 -> only keeps 2 rows barely, or if 1 more troop is out on a clearing wave, closes a row.
        rows = [
            {"list_id": 1, "x": 1, "y": 1, "order": 0, "active": True, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0},
            {"list_id": 1, "x": 2, "y": 1, "order": 1, "active": True, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0},
            {"list_id": 1, "x": 3, "y": 1, "order": 2, "active": False, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0},
        ]
        # Suppose 2 active rows need 14, and home currently has only 1 because 6 are on the closed row + 5 on a clearing wave.
        home = {"t4": 1, "t5": 1, "t6": 1}
        without = rules.plan_village(rows, 7, home, gap=600)
        self.assertEqual(len(without["close"]), 1)  # false drop spiral!
        state = rules.normalize_rules({"row_sent": {rules.row_key(rows[2]): 9900.0}})
        rules.record_clearing_wave(state, "17314", "1:3|1", {"t4": 5, "t6": 1}, 9900.0, 3600.0)
        inflight = rules.village_inflight_troops(rows, state, "17314", 7, 10_000.0, gap=600)
        # Clearing waves stay out for hours and cannot serve the oasis cycle, so they are not counted.
        self.assertEqual(inflight, {"t4": 6, "t5": 6, "t6": 6})
        with_inf = rules.plan_village(rows, 7, home, gap=600, inflight=inflight)
        self.assertEqual(with_inf["close"], [])
        self.assertEqual(with_inf["total"]["t4"], 1 + 12 + 6)


    def test_newly_opened_long_travel_rows_do_not_inflate_total_or_over_open(self):
        # Simulate village 08: 83 steady-state oasis-1 rows (trip ~4800s, out=8, need=9)
        # + 93 candidate oasis-2 rows (distance=28, ts=20 -> long round trip, out=14, need=15).
        # True village total: t4=1909, t5=1746, t6=1624.
        now = 100_000.0
        oasis1 = [
            {
                "list_id": 483, "x": i, "y": 1, "order": i, "active": True,
                "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 12.0,
            }
            for i in range(83)
        ]
        oasis2 = [
            {
                "list_id": 707, "x": i, "y": 2, "order": i, "active": False,
                "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 28.0,
            }
            for i in range(93)
        ]
        rows = oasis1 + oasis2
        # Steady-state oasis-1 has out waves on the road; compute true home before opening oasis-2.
        o1_out = sum(rules.row_plan_need(s, 7, ts_level=20)["out"] for s in oasis1)
        true_total = {"t4": 1909, "t5": 1746, "t6": 1624}
        home = {u: true_total[u] - o1_out for u in true_total}
        state = rules.normalize_rules({})
        # First plan: opens only what fits with 5% headroom.
        first = rules.plan_village(rows, 7, home, ts_level=20, state=state, now=now)
        self.assertEqual(first["total"], true_total)
        opened_count = len(first["open"])
        self.assertGreater(opened_count, 30)
        self.assertLess(opened_count, 70)

        # Now actually open those rows, send 1 clearing wave (t4:5, t6:1) + 1 follow-up wave each.
        home_after = dict(home)
        for slot in first["open"]:
            slot["active"] = True
            k = rules.row_key(slot)
            rules.record_row_opened(state, k, now)
            p_slot = rules.row_plan_need(slot, 7, ts_level=20)
            rules.record_clearing_wave(state, "17314", k, {"t4": 5, "t6": 1}, now, p_slot["trip"], reopened=True)
            home_after["t4"] -= 5
            home_after["t6"] -= 1
            rules.record_sent(state, [k], now + 10.0)
            for u in ("t4", "t5", "t6"):
                home_after[u] -= 1

        # 5 minutes later: plan again. Without the fix, total would jump by +13*opened_count and open the rest!
        t2 = now + 300.0
        inflight = rules.village_inflight_troops(rows, state, "17314", 7, t2, ts_level=20)
        second = rules.plan_village(rows, 7, home_after, ts_level=20, inflight=inflight, state=state, now=t2)
        # Clearing waves (43 x t4:5, t6:1) are still out and are not oasis-usable, so the total
        # drops by exactly those troops instead of being inflated back to true_total.
        clearing = rules.clearing_waves_inflight(state, "17314", t2)
        self.assertEqual(clearing, {"t4": 215, "t6": 43})
        self.assertEqual(second["total"], {u: true_total[u] - clearing.get(u, 0) for u in true_total})
        self.assertEqual(second["open"], [])
        # Only the tail of the newly opened long rows closes; steady oasis-1 rows stay open.
        self.assertTrue(all(slot["list_id"] == 707 for slot in second["close"]))
        self.assertLessEqual(len(second["close"]), 2)

    def test_cold_start_steady_state_rows_do_not_undercount_then_switch_to_actual_sends(self):
        # distance=7 => trip=3600s, out=6.
        slot = {
            "list_id": 483, "x": 1, "y": 1, "order": 0, "active": True,
            "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 7.0,
        }
        now = 50_000.0
        state = rules.normalize_rules({})
        # Cold restart: no row_opened_at, no sends_tracked_since -> falls back to steady-state out=6.
        p1 = rules.plan_village([slot], 7, {"t4": 10, "t5": 10, "t6": 10}, gap=600, state=state, now=now)
        self.assertEqual(p1["total"]["t4"], 16)

        # Tracking starts at now, only 2 sends recorded within first 1200s (< trip=3600s) -> still steady-state out=6.
        rules.record_sent(state, [rules.row_key(slot)], now)
        rules.record_sent(state, [rules.row_key(slot)], now + 600.0)
        p2 = rules.plan_village([slot], 7, {"t4": 10, "t5": 10, "t6": 10}, gap=600, state=state, now=now + 1200.0)
        self.assertEqual(p2["total"]["t4"], 16)

        # Once tracking has run for >= trip (3600s), actual sends in (now-trip, now] are used.
        rules.record_sent(state, [rules.row_key(slot)], now + 2400.0)
        rules.record_sent(state, [rules.row_key(slot)], now + 3000.0)
        # At now + 3600: sends at now+600, now+2400, now+3000 are in (now, now+3600] => 3 waves.
        p3 = rules.plan_village([slot], 7, {"t4": 10, "t5": 10, "t6": 10}, gap=600, state=state, now=now + 3600.0)
        self.assertEqual(p3["total"]["t4"], 13)

    def test_legacy_clearing_wave_caps_inflight_and_active_red_clear_does_not_reset(self):
        # Legacy clearing wave (no row_key/reopened fields) from before restart on a long-trip oasis-2 row.
        slot = {
            "list_id": 707, "x": -132, "y": 164, "order": 0, "active": True,
            "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 28.0,
        }
        plan = rules.row_plan_need(slot, 7, ts_level=20)
        self.assertGreaterEqual(plan["out"], 10)
        sent_at = 100_000.0
        now = sent_at + 1800.0  # 30 minutes since clear -> at most floor(1800/600)+1 = 4 waves
        state = rules.normalize_rules({
            "clearing_waves": {
                f"17314:707:-132:164:{int(sent_at * 1000)}": {
                    "village": "17314",
                    "units": {"t4": 5, "t6": 1},
                    "sent_at": sent_at,
                    "return_at": sent_at + plan["trip"],
                }
            }
        })
        waves = rules.open_row_inflight_waves(slot, plan, state, now, gap=600)
        self.assertEqual(waves, 4)

        # In contrast, a new clearing wave with reopened=False (red sword on already-active row) must NOT cap it.
        state2 = rules.normalize_rules({})
        rules.record_clearing_wave(state2, "17314", rules.row_key(slot), {"t4": 5, "t6": 1}, sent_at, plan["trip"], reopened=False)
        self.assertEqual(rules.open_row_inflight_waves(slot, plan, state2, now), plan["out"])

    def test_closed_row_before_steady_state_is_capped_in_closed_rows_inflight(self):
        # distance=28, ts=20 -> long trip (~14+ waves steady state).
        slot = {
            "list_id": 707, "x": 10, "y": 20, "order": 0, "active": False,
            "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 28.0,
        }
        plan = rules.row_plan_need(slot, 7, ts_level=20)
        k = rules.row_key(slot)
        t0 = 100_000.0
        # Case 1: with row_sends tracking, opened at t0, sent 3 waves, closed right after.
        state = rules.normalize_rules({})
        rules.record_row_opened(state, k, t0)
        rules.record_sent(state, [k], t0)
        rules.record_sent(state, [k], t0 + 600.0)
        rules.record_sent(state, [k], t0 + 1200.0)
        inf = rules.closed_rows_inflight([slot], state, 7, t0 + 1300.0, ts_level=20)
        self.assertEqual(inf, {"t4": 3, "t5": 3, "t6": 3})

        # Case 2: legacy migration without row_sends (clearing wave at t0, last row_sent at t0 + 1800).
        legacy = rules.normalize_rules({
            "row_sent": {k: t0 + 1800.0},
            "clearing_waves": {
                f"17314:{k}:{int(t0 * 1000)}": {
                    "village": "17314",
                    "units": {"t4": 5, "t6": 1},
                    "sent_at": t0,
                    "return_at": t0 + plan["trip"],
                }
            },
        })
        inf2 = rules.closed_rows_inflight([slot], legacy, 7, t0 + 2000.0, gap=600, ts_level=20)
        # Span from t0 to t0+1800 is 1800s -> floor(1800/600) + 1 = 4 waves (not full steady-state 14+).
        self.assertEqual(inf2, {"t4": 4, "t5": 4, "t6": 4})

    def test_merge_clocks_and_prune_rules_handle_row_sends_and_meta(self):
        t0 = 100_000.0
        a = rules.normalize_rules({})
        b = rules.normalize_rules({})
        rules.record_sent(a, ["1:1:1"], t0)
        rules.record_sent(b, ["1:1:1"], t0 + 600.0)
        rules.record_row_opened(a, "1:1:1", t0)
        merged = rules.merge_clocks(a, b)
        self.assertEqual(merged["row_sends"]["1:1:1"], [t0, t0 + 600.0])
        self.assertEqual(merged["meta"]["sends_tracked_since"], t0)
        a["row_sends"] = merged["row_sends"]
        rules.prune_rules(a, t0 + rules.ROW_SENDS_KEEP_SECONDS + 100.0)
        self.assertEqual(a["row_sends"], {"1:1:1": [t0 + 600.0]})
        self.assertEqual(a["row_opened_at"], {})


class SurplusAndOverridesRegressionTests(unittest.TestCase):
    def test_apply_runtime_overrides_preserves_mean_plan_gap(self):
        orig_e, orig_l, orig_g = (
            rules.SEND_EARLIEST_SECONDS,
            rules.SEND_TARGET_LATEST_SECONDS,
            rules.PLAN_GAP_SECONDS,
        )
        try:
            rules.apply_runtime_overrides({"send_earliest_sec": 600, "send_latest_sec": 640})
            self.assertEqual(rules.PLAN_GAP_SECONDS, 616)
        finally:
            rules.SEND_EARLIEST_SECONDS = orig_e
            rules.SEND_TARGET_LATEST_SECONDS = orig_l
            rules.PLAN_GAP_SECONDS = orig_g

    def test_surplus_budget_blocks_oasis_unit_when_tribe_and_open_pending_passed(self):
        rows = [
            {"list_id": 1931, "x": 73 + i, "y": 61, "distance": 10 + i * 1.5, "active": (i < 4), "troops": {"t1": 1, "t6": 1}}
            for i in range(25)
        ]
        home = {"t1": 119, "t6": 1480}
        total = {"t1": 490, "t6": 1929}
        b = rules.dead_farm_surplus_budget(
            home, rows, tribe=2, total_owned=total, world_speed=1.0, artifact=1.0, ts_level=15, open_pending=17
        )
        self.assertEqual(b["t1"], 0)
        self.assertGreater(b["t6"], 500)
