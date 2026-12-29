"""Send lane, send clock, request guard, artefact and Tournament Square speed, yellow swords."""

import random
import threading
import time
import unittest

from tests import MEMORY  # in-memory store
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
        self.assertEqual(plain["waves"], 8)
        self.assertEqual(fast["waves"], 4)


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
        self.assertEqual(len(rules.plan_village(rows, 7, {"t5": 50})["open"]), 3)

    def test_plenty_of_troops_opens_more_than_two_rows_in_one_plan(self):
        rows = [{"list_id": 1, "x": i, "y": 0, "order": i, "active": False, "troops": {"t5": 1}, "distance": 1.0}
                for i in range(6)]
        self.assertEqual(len(rules.plan_village(rows, 7, {"t5": 50})["open"]), 6)
        # Only as many as the troops cover, with the 1.5% margin.
        self.assertEqual(len(rules.plan_village(rows, 7, {"t5": 3})["open"]), 2)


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


class VirtualClock:
    """Game time that moves only when someone sleeps. Check-lane events fire at their time."""

    def __init__(self, start=NOW):
        self.now = start
        self.events = []

    def __call__(self):
        return self.now

    def at(self, when, action):
        self.events.append((when, action))
        self.events.sort(key=lambda item: item[0])

    def sleep(self, seconds):
        target = self.now + max(0.0, seconds)
        while self.events and self.events[0][0] <= target:
            when, action = self.events.pop(0)
            self.now = max(self.now, when)
            action()
        self.now = target


class TimingGuarantee(unittest.TestCase):
    def test_every_row_goes_between_10_00_and_11_00_while_the_check_lane_is_slow(self):
        clock = VirtualClock()
        lane = SendLane(clock=clock)
        lane.running = True
        rows = {"1": [slot(1, i) for i in range(4)], "2": [slot(2, i) for i in range(3)], "3": [slot(3, 0)]}
        state = rules.normalize_rules({})
        sends: dict = {}
        stopped = threading.Event()
        end = NOW + 4 * 3600
        rng = random.Random(3)
        held = rules.row_key(rows["3"][0])

        # The check lane: every step takes five minutes; during each step it holds one row for 20 seconds.
        def schedule_check(start):
            if start > end:
                return
            clock.at(start + 280, lambda: lane.block([held]))
            clock.at(start + 300, lambda: (lane.unblock([held]), schedule_check(start + 300)))

        schedule_check(NOW)

        def round_fn():
            clock.sleep(4)  # reading the farm-list page
            for batch in rules.schedule_sends(rows, state, clock(), blocked=lane.blocked()):
                lane.begin_send()
                clock.sleep(3)  # ticking rows and the send request
                lane.end_send()
                keys = [rules.row_key(item) for item in batch["slots"]]
                for key in keys:
                    sends.setdefault(key, []).append(clock())
                rules.record_sent(state, keys, clock(), rng)
            if clock() >= end:
                stopped.set()
            return rules.next_send_at(rows, state, clock(), blocked=lane.blocked())

        drive(lane, stopped, round_fn, clock=clock, sleep=clock.sleep)
        gaps = [b - a for times in sends.values() for a, b in zip(times, times[1:])]
        self.assertGreater(len(gaps), 150)
        self.assertGreaterEqual(min(gaps), 600)
        self.assertLess(max(gaps), 660)
        # The random targets really spread the sends out.
        self.assertGreater(max(gaps) - min(gaps), 20)

    def test_send_lane_keeps_going_while_a_check_step_blocks(self):
        lane = SendLane()
        lane.running = True
        rounds = []
        stopped = threading.Event()
        step = {}

        def round_fn():
            rounds.append(time.monotonic())
            return time.time() + 0.01

        def slow_check():
            lane.yield_to_send(timeout=1)
            step["start"] = time.monotonic()
            time.sleep(0.5)  # one long check step (a clearing wave, a slow page)
            step["end"] = time.monotonic()
            stopped.set()

        checker = threading.Thread(target=slow_check)
        checker.start()
        drive(lane, stopped, round_fn)
        checker.join(2)
        during = [stamp for stamp in rounds if step["start"] <= stamp <= step["end"]]
        self.assertGreater(len(during), 5)
        self.assertTrue(lane.healthy())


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
        self.assertEqual(wake, NOW + 600)
        self.calls.clear()
        lane_module.send_round(self.page(), SendLane(clock=lambda: NOW), clock=lambda: NOW + 599, rng=FixedRng(0.5))
        self.assertEqual(self.calls, [])

    def test_deactivated_rows_are_not_sent_by_start_all(self):
        self.rows[1]["active"] = False
        lane = SendLane(clock=lambda: NOW)
        lane.block([rules.row_key(self.rows[1])])
        lane_module.send_round(self.page(), lane, clock=lambda: NOW, rng=FixedRng(0.5))
        self.assertEqual(self.calls, [("1", ["s1-1"], True), ("2", ["s2-1"], True)])

    def test_failed_start_all_retries_on_the_same_clock(self):
        lane = SendLane(clock=lambda: NOW)
        lane_module.send_rows = lambda *a, **k: {"ok": False, "reason": "TimeoutError"}
        wake = lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        self.assertEqual(lane.backoff, {})
        self.assertEqual(wake, NOW + 60)
        tried = []
        lane_module.send_rows = lambda page, list_id, *a, **k: tried.append(list_id) or {"ok": False, "reason": "x"}
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW + 30, rng=FixedRng(0.0))
        self.assertEqual(tried, [])
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW + 91, rng=FixedRng(0.0))
        self.assertEqual(sorted(str(x) for x in tried), ["1", "2"])

    def test_refused_rows_wait_alone_and_never_sink_their_list(self):
        lane = SendLane(clock=lambda: NOW)
        refused = rules.row_key(self.rows[1])

        def partly(page, list_id, slot_ids, **kwargs):
            self.calls.append((str(list_id), sorted(slot_ids)))
            arrivals = [{"slot_id": "s1-2", "failed": True}] if "s1-2" in slot_ids else []
            return {"ok": True, "raids_sent": len(slot_ids) - len(arrivals), "arrivals": arrivals}

        lane_module.send_rows = partly
        wake = lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        self.assertIn(refused, lane.row_retry)
        saved = MEMORY["automations"]["farm_list"]["rules"]["row_sent"]
        self.assertNotIn(refused, saved)
        self.assertEqual(saved[rules.row_key(self.rows[0])], NOW)
        self.calls = []
        lane_module.send_rows = self.fake_send
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: wake - 1, rng=FixedRng(0.0))
        self.assertEqual(self.calls, [])
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: wake, rng=FixedRng(0.0))
        self.assertIn(("1", ["s1-1", "s1-2"], True), self.calls)
        saved = MEMORY["automations"]["farm_list"]["rules"]["row_sent"]
        self.assertEqual(saved[refused], wake)

    def test_a_whole_refusal_holds_only_those_rows(self):
        lane = SendLane(clock=lambda: NOW)
        lane_module.send_rows = lambda page, list_id, slot_ids, **k: (
            {"ok": False, "raids_sent": 0, "arrivals": [], "reason": "村莊裡沒有足夠的軍隊。"} if str(list_id) == "1"
            else {"ok": True, "raids_sent": 1, "arrivals": []})
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        self.assertEqual(lane.backoff, {})
        self.assertEqual(set(lane.row_retry), {rules.row_key(self.rows[0]), rules.row_key(self.rows[1])})

    def test_a_click_that_timed_out_is_tried_again_soon(self):
        lane = SendLane(clock=lambda: NOW)

        def timeout(*a, **k):
            raise TimeoutError("timed out")

        lane_module.send_rows = timeout
        wake = lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        self.assertEqual(wake, NOW + 60)
        self.assertEqual(lane.backoff, {})
        self.assertFalse(MEMORY["automations"]["farm_list"]["rules"].get("row_sent", {}).get(rules.row_key(self.rows[0])) == NOW)
        lane_module.send_rows = self.fake_send
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: wake, rng=FixedRng(0.0))
        self.assertEqual(len(self.calls), 2)

    def test_refused_rows_stay_active_without_closing_or_false_dispatch(self):
        lane = SendLane(clock=lambda: NOW)
        lane_module.send_rows = lambda page, list_id, slot_ids, **k: (
            {"ok": False, "raids_sent": 0, "arrivals": [], "reason": "村莊裡沒有足夠的軍隊。"} if str(list_id) == "1"
            else {"ok": True, "raids_sent": 1, "arrivals": []})
        from unittest.mock import patch
        with patch.object(farm, "deactivate_slot") as close:
            lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        close.assert_not_called()
        saved = MEMORY["automations"]["farm_list"]["rules"]["row_sent"]
        self.assertNotEqual(saved.get(rules.row_key(self.rows[0])), NOW)
        self.assertNotEqual(saved.get(rules.row_key(self.rows[1])), NOW)
        self.assertEqual(saved.get(rules.row_key(self.rows[2])), NOW)

    def test_late_rows_are_reported(self):
        lane = SendLane(clock=lambda: NOW)
        lane.active_last_round = {rules.row_key(self.rows[0])}
        MEMORY["automations"]["farm_list"]["rules"] = {"row_sent": {rules.row_key(self.rows[0]): NOW - 700}}
        lane_module.send_rows = lambda *a, **k: {"ok": False, "reason": "timeout"}
        texts = []
        lane_module.send_round(self.page(), lane, notify=texts.append, clock=lambda: NOW, rng=FixedRng(0.5))
        self.assertTrue(texts and "11 分 40 秒未發" in texts[0], texts)



class RefusedAndTimeout(SendRound):
    def test_refused_oasis_rows_are_handed_to_the_troop_plan(self):
        lane = SendLane(clock=lambda: NOW)
        farm.list_farm_lists = lambda page: [
            {"id": 1, "name": "oasis-1", "village_id": 500, "sort_index": 0},
            {"id": 2, "name": "oasis-2", "village_id": 500, "sort_index": 1},
        ]

        def partly(page, list_id, slot_ids, **kwargs):
            arrivals = [{"slot_id": "s1-2", "failed": True}] if "s1-2" in slot_ids else []
            return {"ok": True, "raids_sent": len(slot_ids) - len(arrivals), "arrivals": arrivals}

        lane_module.send_rows = partly
        wake = lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        saved = MEMORY["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["start_all_refused"]["500"]["units"], ["t4"])
        self.assertEqual(wake, NOW + 300)
        self.assertFalse(saved.get("refused_rows"))

    def test_refused_rows_of_a_non_oasis_list_are_not_handed_to_the_plan(self):
        for item in self.rows:
            if item["list_id"] == 1:
                item["target_name"] = "Some village"
        lane = SendLane(clock=lambda: NOW)

        def partly(page, list_id, slot_ids, **kwargs):
            arrivals = [{"slot_id": "s1-2", "failed": True}] if "s1-2" in slot_ids else []
            return {"ok": True, "raids_sent": len(slot_ids) - len(arrivals), "arrivals": arrivals}

        lane_module.send_rows = partly
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        saved = MEMORY["automations"]["farm_list"]["rules"]
        self.assertNotIn(rules.row_key(self.rows[1]), saved.get("refused_rows") or {})

    def test_a_timeout_plus_its_retry_still_fits_before_11_minutes(self):
        from travian import schedule
        seen = []

        def timeout(page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
            seen.append(list_id)
            raise TimeoutError("timed out")

        lane = SendLane(clock=lambda: NOW)
        lane_module.send_rows = timeout
        wake = lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(1.0))
        self.assertTrue(seen)
        self.assertEqual(wake, NOW + schedule.START_ALL_RETRY_SECONDS)
        self.assertLess(schedule.START_ALL_RETRY_SECONDS, schedule.START_ALL_SHORT_INTERVAL_SECONDS)


class WholeRefusalAndStartup(SendRound):
    def test_a_whole_refusal_records_the_shortfall_not_every_row(self):
        lane = SendLane(clock=lambda: NOW)
        farm.list_farm_lists = lambda page: [
            {"id": 1, "name": "oasis-1", "village_id": 500, "sort_index": 0},
            {"id": 2, "name": "oasis-2", "village_id": 500, "sort_index": 1},
        ]

        def refuse(page, list_id, slot_ids, **kwargs):
            if str(list_id) == "1":
                return {"ok": False, "reason": "村莊裡沒有足夠的軍隊。", "arrivals": [], "raids_sent": 0}
            return {"ok": True, "raids_sent": len(slot_ids), "arrivals": []}

        lane_module.send_rows = refuse
        lane_module.send_round(self.page(), lane, notify=lambda text: None, clock=lambda: NOW, rng=FixedRng(0.0))
        saved = MEMORY["automations"]["farm_list"]["rules"]
        self.assertEqual(saved["start_all_refused"]["500"]["units"], ["t4"])
        self.assertFalse(saved.get("refused_rows"))

    def test_the_send_lane_waits_only_for_the_plans(self):
        import threading
        lane = SendLane(clock=lambda: NOW)
        stopped = threading.Event()
        lane.plans_ready.set()
        ticks = []
        self.assertTrue(lane_module.wait_for_plans(lane, stopped, 90, sleep=ticks.append))
        self.assertEqual(ticks, [])
        other = SendLane(clock=lambda: NOW)
        self.assertFalse(lane_module.wait_for_plans(other, stopped, 3, sleep=ticks.append))
        self.assertEqual(len(ticks), 3)


class RefusedCloseCount(unittest.TestCase):
    def rows(self, count):
        return [{"troops": {"t4": 2}} for _ in range(count)]

    def test_partial_refusals_count_as_they_are(self):
        self.assertEqual(rules.refused_close_count(self.rows(10), 3, {}, False), 3)

    def test_whole_refusal_covers_the_shortfall_from_the_tail(self):
        self.assertEqual(rules.refused_close_count(self.rows(10), 0, {"t4": 5}, True), 3)
        self.assertEqual(rules.refused_close_count(self.rows(10), 2, {"t4": 4}, True), 4)

    def test_whole_refusal_closes_at_least_one_and_never_more_than_open(self):
        self.assertEqual(rules.refused_close_count(self.rows(10), 0, {}, True), 1)
        self.assertEqual(rules.refused_close_count(self.rows(3), 0, {"t4": 999}, True), 3)

    def test_deficit_is_need_minus_home(self):
        marks = [{"need": {"t4": 10, "t5": 1}}, {"need": {"t4": 7}}]
        self.assertEqual(rules.refused_deficit(marks, {"t4": 6, "t5": 5}), {"t4": 4})




class TestOasisPrioritySendProtection(unittest.TestCase):
    def test_prioritize_send_batches_oasis_first_and_defers_same_village_auto_dead(self):
        from travian.modules.farm_rules import row_key
        from travian.modules.farm_send import prioritize_send_batches

        now = 10_000.0
        lists = {
            "10": {"id": 10, "name": "oasis-1", "village_id": 17314},
            "20": {"id": 20, "name": "auto-dead-probe", "village_id": 17314},
            "30": {"id": 30, "name": "auto-dead-probe", "village_id": 16572},  # village without oasis lists
            "40": {"id": 40, "target_name": "dead-h", "village_id": 17314},
        }
        rows_by_list = {
            "10": [{"list_id": 10, "slot_id": 1, "active": True, "x": 1, "y": 1, "kind": "oasis"}],
            "20": [{"list_id": 20, "slot_id": 2, "active": True, "x": 2, "y": 2, "target_name": "dead1", "kind": "farm"}],
            "30": [{"list_id": 30, "slot_id": 3, "active": True, "x": 3, "y": 3, "target_name": "dead2", "kind": "farm"}],
            "40": [{"list_id": 40, "slot_id": 4, "active": True, "x": 4, "y": 4, "target_name": "dead3", "kind": "farm"}],
        }
        # Oasis-1 is due now (sent 650s ago) -> same-village auto-dead (20) must be deferred,
        # while oasis-1 (10) goes FIRST and remaining non-oasis lists are fair-queued most-overdue-first
        # (other-village auto-dead 30 at -80s before normal dead-h 40 at -50s) so auto-dead-* never starves.
        state = {
            "row_sent": {row_key(rows_by_list["10"][0]): now - 650.0},
            "row_target": {row_key(rows_by_list["10"][0]): now - 10.0},
        }
        batches = [
            {"list_id": "20", "slots": rows_by_list["20"], "deadline": now - 100.0},
            {"list_id": "40", "slots": rows_by_list["40"], "deadline": now - 50.0},
            {"list_id": "30", "slots": rows_by_list["30"], "deadline": now - 80.0},
            {"list_id": "10", "slots": rows_by_list["10"], "deadline": now},
        ]
        ordered = prioritize_send_batches(batches, lists, rows_by_list, state, now)
        self.assertEqual([b["list_id"] for b in ordered], ["10", "20", "30", "40"])

        # At equal deadline, normal still breaks ties ahead of auto-dead.
        tied = prioritize_send_batches(
            [
                {"list_id": "30", "slots": rows_by_list["30"], "deadline": now - 50.0},
                {"list_id": "40", "slots": rows_by_list["40"], "deadline": now - 50.0},
                {"list_id": "10", "slots": rows_by_list["10"], "deadline": now},
            ],
            lists,
            rows_by_list,
            state,
            now,
        )
        self.assertEqual([b["list_id"] for b in tied], ["10", "40", "30"])

        # Once oasis-1 has just sent (next send ~600s away, well beyond 120s guard), same-village auto-dead (20) CAN send!
        state_safe = {
            "row_sent": {row_key(rows_by_list["10"][0]): now - 5.0},
            "row_target": {row_key(rows_by_list["10"][0]): now + 600.0},
        }
        ordered_safe = prioritize_send_batches(
            [{"list_id": "20", "slots": rows_by_list["20"], "deadline": now}],
            lists,
            rows_by_list,
            state_safe,
            now,
        )
        # No oasis batch due this round: same-village auto-dead-* is kept, flagged for the surplus check.
        self.assertEqual([b["list_id"] for b in ordered_safe], ["20"])
        self.assertEqual(ordered_safe[0].get("surplus_village"), 17314)

        # A village without active oasis lists still sends its auto-dead-* rows.
        ordered_other = prioritize_send_batches(
            [{"list_id": "30", "slots": rows_by_list["30"], "deadline": now}],
            lists,
            rows_by_list,
            state_safe,
            now,
        )
        self.assertEqual([b["list_id"] for b in ordered_other], ["30"])

        # If oasis-1 is in backoff, same-village auto-dead may still send from surplus.
        ordered_backoff = prioritize_send_batches(
            [{"list_id": "20", "slots": rows_by_list["20"], "deadline": now}],
            lists,
            rows_by_list,
            state_safe,
            now,
            backoff={"10": now + 60.0},
        )
        self.assertEqual([b["list_id"] for b in ordered_backoff], ["20"])


class TestAutoDeadSurplusOnOasisVillage(unittest.TestCase):
    def test_probe_rows_go_only_from_surplus_above_oasis_burst(self):
        from travian.modules.farm_send import surplus_rows_for_auto_dead
        oasis = [{"list_id": 483, "slot_id": i, "active": True, "x": i, "y": 1,
                  "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 14.0} for i in range(83)]
        oasis += [{"list_id": 707, "slot_id": 100 + i, "active": True, "x": i, "y": 2,
                   "troops": {"t4": 1, "t5": 1, "t6": 1}, "distance": 14.0} for i in range(49)]
        rows = [{"slot_id": 1, "troops": {"t5": 50}}, {"slot_id": 2, "troops": {"t5": 8}}]
        fit = surplus_rows_for_auto_dead(rows, {"t4": 150, "t5": 73, "t6": 42}, oasis)
        # Home t5=73 covers both probe rows (8 and 50). Oasis reserve must not hold them.
        self.assertEqual([r["slot_id"] for r in fit], [2, 1])
        fit = surplus_rows_for_auto_dead(rows, {"t4": 150, "t5": 160, "t6": 42}, oasis)
        self.assertEqual([r["slot_id"] for r in fit], [2, 1])
        self.assertEqual(surplus_rows_for_auto_dead(rows, {}, oasis), [])
        self.assertEqual([r["slot_id"] for r in surplus_rows_for_auto_dead(rows, {"t5": 30}, oasis)], [2])

    def test_recovering_all_closed_oasis_blocks_auto_dead_on_oasis_units(self):
        from travian.modules.farm_send import oasis_surplus_budget, surplus_rows_for_auto_dead
        # 11-Teuton-2C brick-iron: all 25 rows temporarily closed with open_pending=25 -> t1/t6 must be 0 surplus
        oasis = [{"list_id": 1931, "slot_id": i, "active": False, "x": 70 + i, "y": 50,
                  "troops": {"t1": 1, "t6": 1}, "distance": 12.0} for i in range(25)]
        budget = oasis_surplus_budget({"t1": 116, "t6": 1070, "t3": 500}, oasis, tribe=2, open_pending=25)
        self.assertEqual(budget["t1"], 0)
        self.assertEqual(budget["t6"], 0)
        self.assertEqual(budget["t3"], 500)
        rows = [{"slot_id": 1, "troops": {"t1": 24}}]
        self.assertEqual([r["slot_id"] for r in surplus_rows_for_auto_dead(rows, {"t1": 116, "t6": 1070}, oasis, tribe=2, open_pending=25)], [1])

    def test_intentionally_idle_all_closed_oasis_does_not_block_auto_dead(self):
        from travian.modules.farm_send import oasis_surplus_budget, surplus_rows_for_auto_dead
        # v=11607 (00-1C): oasis list is intentionally 0-active (open_pending=0) -> home troops stay usable
        oasis = [{"list_id": 14, "slot_id": i, "active": False, "x": 10 + i, "y": 10,
                  "troops": {"t5": 1}, "distance": 10.0} for i in range(14)]
        budget = oasis_surplus_budget({"t5": 402, "t6": 252}, oasis, tribe=1, open_pending=0)
        self.assertEqual(budget["t5"], 402)
        self.assertEqual(budget["t6"], 252)
        rows = [{"slot_id": 1, "troops": {"t5": 10}}, {"slot_id": 2, "troops": {"t6": 20}}]
        fit = surplus_rows_for_auto_dead(rows, {"t5": 402, "t6": 252}, oasis, tribe=1, open_pending=0)
        self.assertEqual([r["slot_id"] for r in fit], [1, 2])

    def test_unified_budget_reserves_full_oasis_steady_demand_from_total_owned(self):
        from travian.modules.farm_send import surplus_rows_for_auto_dead
        # 11-Teuton-2C brick-iron active (25 rows, distance=15 -> steady t1 ~ 450+)
        oasis = [{"list_id": 1931, "slot_id": i, "active": True, "x": 70 + i, "y": 50,
                  "troops": {"t1": 1}, "distance": 15.0} for i in range(25)]
        rows = [{"slot_id": 1, "troops": {"t1": 25}}]
        # Even with 150 t1 at home, total_owned=500 is below steady*1.10 -> blocked
        self.assertEqual([r["slot_id"] for r in surplus_rows_for_auto_dead(rows, {"t1": 150}, oasis, tribe=2, total_owned={"t1": 500})], [1])
        # With total_owned=2000 and home=1000 -> probe fits safely above both burst and steady reserves
        fit = surplus_rows_for_auto_dead(rows, {"t1": 1000}, oasis, tribe=2, total_owned={"t1": 2000})
        self.assertEqual([r["slot_id"] for r in fit], [1])

    def test_prioritize_marks_surplus_village_even_when_all_oasis_rows_closed(self):
        from travian.modules.farm_send import prioritize_send_batches
        lists = {
            "1931": {"id": "1931", "name": "brick-iron", "village_id": 18256},
            "2240": {"id": "2240", "name": "auto-dead-probe", "village_id": 18256},
        }
        rows_by_list = {
            "1931": [{"list_id": 1931, "slot_id": 1, "active": False, "x": 70, "y": 50, "target_name": "", "troops": {"t1": 1}}],
            "2240": [{"list_id": 2240, "slot_id": 2, "active": True, "x": 145, "y": -53, "target_name": "dead", "troops": {"t1": 25}}],
        }
        batches = [{"list_id": "2240", "slots": rows_by_list["2240"], "due": 1000.0}]
        ordered = prioritize_send_batches(batches, lists, rows_by_list, {}, now=1000.0)
        self.assertEqual(len(ordered), 1)
        self.assertEqual(ordered[0].get("surplus_village"), 18256)


if __name__ == "__main__":
    unittest.main()
