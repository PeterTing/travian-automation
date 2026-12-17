"""Send lane, send clock, request guard, artefact and Tournament Square speed, yellow swords."""

import random
import threading
import time
import unittest

import tests  # noqa: F401  (in-memory store)
from tests import MEMORY
from travian.modules import farm_list as farm
from travian.modules import farm_rules as rules
from travian.modules import farm_send as lane_module
from travian.modules import patrol
from travian.modules.farm_send import SendLane, drive

NOW = 1_797_500_000.0


def slot(list_id, x, active=True, **extra):
    base = {"list_id": list_id, "x": x, "y": 0, "slot_id": f"s{list_id}-{x}", "active": active,
            "troops": {"t4": 1}, "distance": 3.0, "village_id": 500}
    base.update(extra)
    return base


class FixedRng:
    def __init__(self, value):
        self.value = value

    def uniform(self, low, high):
        return low + (high - low) * self.value

    def randint(self, low, high):
        return low


class ArtifactAndTournament(unittest.TestCase):
    def test_official_artifact_values(self):
        self.assertEqual(rules.ARTIFACT_SPEED, {"small": 2.0, "large": 1.5, "unique": 2.0})

    def test_one_way_with_tournament_square_beyond_20_fields(self):
        # 20 fields at speed 10 = 2 h; 10 more at 10 x (1 + 0.2 x 10) = 30/h = 1/3 h.
        self.assertAlmostEqual(rules.one_way_seconds(30, 10, ts_level=10), 7 / 3 * 3600)
        # Within 20 fields the square does nothing.
        self.assertAlmostEqual(rules.one_way_seconds(15, 10, ts_level=20), 1.5 * 3600)
        # Level 20 = +400%, five times as fast beyond 20 fields.
        self.assertAlmostEqual(rules.tournament_bonus(20), 5.0)

    def test_artifact_and_world_speed_divide_the_whole_trip(self):
        plain = rules.one_way_seconds(30, 10, ts_level=10)
        self.assertAlmostEqual(rules.one_way_seconds(30, 10, world_speed=2, artifact=1.5, ts_level=10), plain / 3)
        trip = rules.round_trip_seconds(30, 7, {"t4": 1}, artifact=2.0)
        self.assertAlmostEqual(trip, 2 * rules.one_way_seconds(30, patrol.UNIT_FIELDS_PER_HOUR[7]["t4"]) / 2)

    def test_snap_and_safe_fallback(self):
        self.assertEqual(rules.snap_speed_factor(1.97), 2.0)
        self.assertEqual(rules.snap_speed_factor(1.52), 1.5)
        self.assertEqual(rules.snap_speed_factor(0.51), 0.5)
        # Unexplained speed-up: counted as none, so the plan stays slow and safe.
        self.assertEqual(rules.snap_speed_factor(1.25), 1.0)
        self.assertEqual(rules.snap_speed_factor(None), 1.0)
        # A clear slow-down is kept.
        self.assertAlmostEqual(rules.snap_speed_factor(0.8), 0.8)

    def test_measured_factor_only_within_20_fields(self):
        speed = patrol.UNIT_FIELDS_PER_HOUR[7]["t4"]
        seen = 10 / speed * 3600 / 1.5
        self.assertAlmostEqual(rules.measured_speed_factor(10, 7, {"t4": 1}, 1.0, seen), 1.5)
        self.assertIsNone(rules.measured_speed_factor(25, 7, {"t4": 1}, 1.0, seen))
        self.assertIsNone(rules.measured_speed_factor(10, 7, {"t4": 1}, 1.0, None))

    def test_stale_or_missing_readings_mean_no_speed_up(self):
        state = rules.normalize_rules({})
        self.assertEqual(rules.speed_inputs(state, "500", NOW), (1.0, 0))
        rules.remember_speed(state, "500", NOW, factor=1.98, ts_level=7)
        self.assertEqual(rules.speed_inputs(state, "500", NOW + 60), (2.0, 7))
        self.assertEqual(rules.speed_inputs(state, "500", NOW + rules.SPEED_MAX_AGE_SECONDS + 1), (1.0, 7))
        self.assertEqual(rules.speed_inputs(state, "500", NOW + rules.TOURNAMENT_LEVEL_MAX_AGE_SECONDS + 1), (1.0, 0))

    def test_plan_counts_fewer_waves_with_an_artifact(self):
        row = {"list_id": 1, "x": 1, "y": 0, "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 9.5}
        plain = rules.row_plan_need(row, 7)
        fast = rules.row_plan_need(row, 7, artifact=2.0)
        self.assertEqual(plain["waves"], 9)
        self.assertEqual(fast["waves"], 5)


class PlanClosesEverything(unittest.TestCase):
    def test_no_cap_on_closing(self):
        rows = [{"list_id": 1, "x": i, "y": 0, "order": i, "active": True, "troops": {"t5": 1}, "distance": 1.0}
                for i in range(10)]
        plan = rules.plan_village(rows, 7, {"t5": 2})
        self.assertEqual(len(plan["close"]), 8)
        self.assertEqual([item["x"] for item in plan["close"]], list(range(2, 10)))
        self.assertEqual(plan["open"], [])

    def test_open_limit_zero_opens_nothing(self):
        rows = [{"list_id": 1, "x": i, "y": 0, "order": i, "active": False, "troops": {"t5": 1}, "distance": 1.0}
                for i in range(3)]
        self.assertEqual(rules.plan_village(rows, 7, {"t5": 50}, open_limit=0)["open"], [])
        self.assertEqual(len(rules.plan_village(rows, 7, {"t5": 50})["open"]), 2)


class SendClock(unittest.TestCase):
    def test_target_is_random_between_10_00_and_10_40(self):
        rng = random.Random(7)
        gaps = [rules.pick_send_target(0, rng) for _ in range(2000)]
        self.assertGreaterEqual(min(gaps), 600)
        self.assertLessEqual(max(gaps), 640)
        self.assertGreater(max(gaps) - min(gaps), 30)
        self.assertLess(rules.SEND_HARD_SECONDS, rules.ROW_LIMIT_SECONDS)
        self.assertEqual((rules.SEND_EARLIEST_SECONDS, rules.SEND_TARGET_LATEST_SECONDS, rules.SEND_HARD_SECONDS), (600, 640, 650))

    def test_due_rows_take_ready_rows_of_the_same_list_along(self):
        rows = {"1": [slot(1, 1), slot(1, 2), slot(1, 3)], "2": [slot(2, 1)]}
        state = rules.normalize_rules({})
        rules.record_sent(state, [rules.row_key(rows["1"][0])], NOW - 630, FixedRng(0.0))  # target passed
        rules.record_sent(state, [rules.row_key(rows["1"][1])], NOW - 605, FixedRng(1.0))  # past 10:00, target 10:40
        rules.record_sent(state, [rules.row_key(rows["1"][2])], NOW - 300, FixedRng(0.0))  # too early
        rules.record_sent(state, [rules.row_key(rows["2"][0])], NOW - 605, FixedRng(1.0))  # not due, alone
        batches = rules.schedule_sends(rows, state, NOW)
        self.assertEqual(len(batches), 1)
        self.assertEqual([item["x"] for item in batches[0]["slots"]], [1, 2])

    def test_hard_deadline_and_order(self):
        rows = {"1": [slot(1, 1)], "2": [slot(2, 1)]}
        state = rules.normalize_rules({})
        rules.record_sent(state, [rules.row_key(rows["1"][0])], NOW - 620, FixedRng(0.0))
        rules.record_sent(state, [rules.row_key(rows["2"][0])], NOW - 651, FixedRng(1.0))
        # A broken stored target falls back to 10:00.
        state["row_target"][rules.row_key(rows["2"][0])] = NOW + 999
        batches = rules.schedule_sends(rows, state, NOW)
        self.assertEqual([item["list_id"] for item in batches], ["2", "1"])

    def test_new_rows_go_now_and_held_or_off_rows_never(self):
        rows = {"1": [slot(1, 1), slot(1, 2, active=False), slot(1, 3)]}
        state = rules.normalize_rules({})
        held = {rules.row_key(rows["1"][2])}
        batches = rules.schedule_sends(rows, state, NOW, blocked=held)
        self.assertEqual([item["x"] for item in batches[0]["slots"]], [1])

    def test_wake_time(self):
        rows = {"1": [slot(1, 1)]}
        state = rules.normalize_rules({})
        rules.record_sent(state, [rules.row_key(rows["1"][0])], NOW, FixedRng(0.5))
        self.assertEqual(rules.next_send_at(rows, state, NOW), NOW + 60)
        self.assertEqual(rules.next_send_at(rows, state, NOW + 590), NOW + 620)

    def test_seed_from_old_list_clock(self):
        rows = {"1": [slot(1, 1)], "2": [slot(2, 1)]}
        state = rules.normalize_rules({})
        rules.seed_row_clock(state, rows, {"1": NOW - 100, "2": NOW - 2000}, NOW)
        self.assertEqual(state["row_sent"], {rules.row_key(rows["1"][0]): NOW - 100})

    def test_merge_keeps_the_later_send(self):
        mine = {"row_sent": {"a": 10.0, "b": 50.0}, "row_target": {"a": 620.0, "b": 660.0}, "grace": {}}
        theirs = {"row_sent": {"a": 30.0, "b": 20.0}, "row_target": {"a": 640.0, "b": 630.0}, "grace": {}}
        merged = rules.merge_clocks(theirs, mine)
        self.assertEqual(merged["row_sent"], {"a": 30.0, "b": 50.0})
        self.assertEqual(merged["row_target"], {"a": 640.0, "b": 660.0})


class RequestGuard(unittest.TestCase):
    def test_only_the_selected_rows_of_this_list(self):
        ok = rules.check_send_body({"action": "farmList", "lists": [{"id": 7, "targets": [11]}]}, 7, ["11"])
        self.assertTrue(ok["ok"])
        extra = rules.check_send_body({"lists": [{"id": 7, "targets": [11, 12]}]}, 7, ["11"])
        self.assertFalse(extra["ok"])
        other = rules.check_send_body({"lists": [{"id": 8, "targets": [11]}]}, 7, ["11"])
        self.assertFalse(other["ok"])
        dicts = rules.check_send_body({"lists": [{"id": 7, "slots": [{"id": 11}]}]}, 7, ["11"])
        self.assertTrue(dicts["ok"])

    def test_whole_list_only_when_allowed(self):
        body = {"lists": [{"id": 7}]}
        self.assertFalse(rules.check_send_body(body, 7, ["11"])["ok"])
        self.assertTrue(rules.check_send_body(body, 7, ["11"])["whole"])
        self.assertTrue(rules.check_send_body(body, 7, ["11"], allow_whole_list=True)["ok"])
        self.assertFalse(rules.check_send_body(None, 7, ["11"])["ok"])

    def test_shape_has_no_values(self):
        self.assertEqual(rules.body_shape({"lists": [{"id": 7, "targets": [1]}], "action": "x"}),
                         "keys=['action', 'lists'] list_keys=['id', 'targets']")


class YellowSword(unittest.TestCase):
    def test_drawn_class_first_then_page_data(self):
        self.assertEqual(rules.slot_color({"raid_class": "lastRaidState attack_won_withLosses_small", "icon": "1"}), "yellow")
        self.assertEqual(rules.slot_color({"raid_class": "lastRaidState attack_lost_small", "icon": "1"}), "red")
        self.assertEqual(rules.slot_color({"raid_class": "lastRaidState attack_won_withoutLosses_small", "icon": "2"}), "green")
        self.assertEqual(rules.slot_color({"raid_class": "", "icon": "2"}), "yellow")
        self.assertIsNone(rules.slot_color({"raid_class": "", "icon": "-"}))

    def test_rows_read_the_drawn_class(self):
        import inspect
        source = inspect.getsource(patrol.red_sword_slots)
        self.assertIn("i.lastRaidState", source)
        self.assertIn("raid_class", source)

    def test_yellow_closes_a_non_oasis_row(self):
        state = rules.normalize_rules({})
        row = {"list_id": 1, "x": 1, "y": 0, "active": True, "icon": "1",
               "raid_class": "lastRaidState attack_won_withLosses_small"}
        self.assertEqual(rules.farm_row_action(row, state), "close")


class LanePriority(unittest.TestCase):
    def test_check_waits_while_a_send_is_in_flight(self):
        lane = SendLane()
        lane.begin_send()
        done = []

        def check():
            lane.yield_to_send(timeout=5)
            done.append(time.monotonic())

        worker = threading.Thread(target=check)
        worker.start()
        time.sleep(0.05)
        self.assertEqual(done, [])
        released = time.monotonic()
        lane.end_send()
        worker.join(2)
        self.assertTrue(done and done[0] >= released)

    def test_health(self):
        clock = [NOW]
        lane = SendLane(clock=lambda: clock[0])
        self.assertFalse(lane.healthy())
        lane.running = True
        lane.beat()
        self.assertTrue(lane.healthy())
        clock[0] += 121
        self.assertFalse(lane.healthy())


class ScaledClock:
    """1 real millisecond = 1 game second, so an hour runs in 3.6 s."""

    def __init__(self, scale=1000.0):
        self.scale = scale
        self.start = time.monotonic()

    def __call__(self):
        return NOW + (time.monotonic() - self.start) * self.scale

    def sleep(self, seconds):
        time.sleep(max(0.0, seconds) / self.scale)


class TimingGuarantee(unittest.TestCase):
    def test_slow_check_lane_cannot_push_a_row_past_11_minutes(self):
        clock = ScaledClock()
        lane = SendLane(clock=clock)
        lane.running = True
        rows = {"1": [slot(1, i) for i in range(4)], "2": [slot(2, i) for i in range(3)], "3": [slot(3, 0)]}
        state = rules.normalize_rules({})
        sends: dict[str, list] = {}
        stopped = threading.Event()
        end = NOW + 3000
        rng = random.Random(3)

        def round_fn():
            # One send round: reading the page and each list's send take game time.
            clock.sleep(3)
            for batch in rules.schedule_sends(rows, state, clock(), blocked=lane.blocked()):
                lane.begin_send()
                clock.sleep(2)
                at = clock()
                lane.end_send()
                keys = [rules.row_key(item) for item in batch["slots"]]
                for key in keys:
                    sends.setdefault(key, []).append(at)
                rules.record_sent(state, keys, at, rng)
            if clock() >= end:
                stopped.set()
            return rules.next_send_at(rows, state, clock(), blocked=lane.blocked())

        def slow_check():
            # Every step takes five game minutes and holds a row of list 3 for one of them.
            while not stopped.is_set():
                lane.yield_to_send(timeout=1)
                clock.sleep(300)
                key = rules.row_key(rows["3"][0])
                lane.block([key])
                clock.sleep(5)
                lane.unblock([key])

        checker = threading.Thread(target=slow_check, daemon=True)
        checker.start()
        drive(lane, stopped, round_fn, clock=clock, sleep=clock.sleep)
        stopped.set()
        checker.join(2)
        gaps = [b - a for times in sends.values() for a, b in zip(times, times[1:])]
        self.assertGreater(len(gaps), 20)
        self.assertGreaterEqual(min(gaps), 600 - 1)
        self.assertLess(max(gaps), 660)


class SendRound(unittest.TestCase):
    def setUp(self):
        self.rows = [slot(1, 1), slot(1, 2), slot(2, 1), slot(2, 2, active=False)]
        self.calls = []
        patches = [
            (farm, "open_farm_lists", lambda page, fresh=False: None),
            (farm, "list_farm_lists", lambda page: [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]),
            (patrol, "red_sword_slots", lambda page: [dict(item) for item in self.rows]),
            (lane_module, "send_rows", self.fake_send),
        ]
        self.saved = [(target, name, getattr(target, name)) for target, name, _ in patches]
        for target, name, value in patches:
            setattr(target, name, value)
        MEMORY["automations"]["farm_list"] = {"enabled": True, "rules": {}, "send_notes": {}, "last_sent": {}}

    def tearDown(self):
        for target, name, value in self.saved:
            setattr(target, name, value)

    def fake_send(self, page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
        self.calls.append((str(list_id), sorted(slot_ids), allow_whole_list))
        return {"ok": True, "raids_sent": len(slot_ids), "arrivals": []}

    def page(self):
        class Page:
            def wait_for_timeout(self, ms):
                return None
        return Page()

    def test_sends_rows_and_stamps_their_clocks(self):
        lane = SendLane(clock=lambda: NOW)
        wake = lane_module.send_round(self.page(), lane, clock=lambda: NOW, rng=FixedRng(0.5))
        self.assertEqual(self.calls, [("1", ["s1-1", "s1-2"], True), ("2", ["s2-1"], True)])
        saved = MEMORY["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["row_sent"][rules.row_key(self.rows[0])], NOW)
        self.assertEqual(saved["row_target"][rules.row_key(self.rows[0])], NOW + 620)
        self.assertEqual(wake, NOW + 60)

    def test_held_rows_wait_and_the_rest_is_not_the_whole_list(self):
        lane = SendLane(clock=lambda: NOW)
        lane.block([rules.row_key(self.rows[1])])
        lane_module.send_round(self.page(), lane, clock=lambda: NOW, rng=FixedRng(0.5))
        self.assertIn(("1", ["s1-1"], False), self.calls)

    def test_late_rows_are_reported(self):
        lane = SendLane(clock=lambda: NOW)
        lane.active_last_round = {rules.row_key(self.rows[0])}
        MEMORY["automations"]["farm_list"]["rules"] = {"row_sent": {rules.row_key(self.rows[0]): NOW - 700}}
        lane_module.send_rows = lambda *a, **k: {"ok": False, "reason": "timeout"}
        texts = []
        lane_module.send_round(self.page(), lane, notify=texts.append, clock=lambda: NOW, rng=FixedRng(0.5))
        self.assertTrue(texts and "超過 11 分鐘未發" in texts[0] and "送出失敗" in texts[0])


if __name__ == "__main__":
    unittest.main()
