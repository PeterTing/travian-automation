"""Regression tests for T-60: oasis follow-up must wait until clearing wave lands."""

from __future__ import annotations

import time
import unittest

from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from tests.test_farm_round import FakePage, NOW, RoundCase, row


class FollowDelayUntilReusedTests(unittest.TestCase):
    def test_reused_wave_always_waits_until_landing_plus_margin(self):
        departed = 1_000_000.0
        clear_leg = 2812.0  # Egyptian t6 to -114|100
        follow_leg = 1874.5  # Egyptian t5 to -114|100
        # Even when follow_leg >= clear_leg, reused wave waits until clear lands + margin.
        for fleg in (follow_leg, clear_leg, clear_leg + 500.0, None):
            nb = rules.follow_delay_until(departed, clear_leg, fleg, reused=True)
            self.assertEqual(nb, departed + clear_leg + rules.FOLLOW_MARGIN_SECONDS)

    def test_clearing_wait_keys_blocks_fast_follow_not_equal_speed_departed_earlier(self):
        now = 1_798_108_300.0
        lists = {
            "14": {"id": "14", "name": "oasis", "village_id": 11607},
            "2210": {"id": "2210", "name": "wood-crop", "village_id": 18818},
        }
        villages = {
            "11607": {"tribe": 6},  # Egyptian: t6=10, t5=15
            "18818": {"tribe": 7},  # Spartan: t4=16, t5=15, t6=14
        }
        rows_by_list = {
            "14": [
                {
                    "list_id": 14, "slot_id": "1778", "x": -114, "y": 100,
                    "active": True, "distance": 7.81025, "troops": {"t5": 2},
                }
            ],
            "2210": [
                {
                    "list_id": 2210, "slot_id": "111407", "x": 71, "y": -64,
                    "active": True, "distance": 209.995, "troops": {"t4": 1, "t5": 1, "t6": 1},
                }
            ],
        }
        state = {
            "speed": {
                "11607": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now},
                "18818": {"factor": 2.0, "factor_at": now, "ts": 20, "ts_at": now},
            },
            "clearing_waves": {
                # Egyptian t6 wave still in flight (sent 400s ago, leg 2812s -> lands in 2412s).
                "11607:14:-114:100:1": {
                    "village": "11607", "row_key": "14:-114:100",
                    "units": {"t6": 45}, "sent_at": now - 400.0, "return_at": now - 400.0 + 5624.0,
                },
                # Spartan t4+t6 wave departed 600s ago, leg 7457s (equal speed to follow-up).
                "18818:2210:71:-64:1": {
                    "village": "18818", "row_key": "2210:71:-64",
                    "units": {"t4": 67, "t6": 1}, "sent_at": now - 600.0, "return_at": now - 600.0 + 14914.0,
                },
            },
        }
        held = rules.clearing_wait_keys(rows_by_list, lists, state, villages, now, world_speed=1.0)
        self.assertIn("14:-114:100", held)
        self.assertNotIn("2210:71:-64", held)


class EgyptianReuseAndStaleFollowTests(RoundCase):
    home = {"t4": 50, "t5": 100, "t6": 100}

    def setUp(self):
        self.slots = [
            row(2, -113, 0, y=99, active=True, icon="1", raid_at=NOW - 300, distance=9.22, troops={"t5": 2}),
            row(2, -114, 1, y=100, active=False, icon="2", raid_at=NOW - 300, distance=7.81025, troops={"t5": 2}),
        ]
        super().setUp()
        module.learn_village = lambda page, village_id: {"tribe": 6, "player": {"villages": {}}}
        module.read_player = lambda page: {"villages": {"500": {"name": "00-1C", "tribe": 6}}, "account": 6}
        self.patrol = {"enabled": True, "count": 50, "villages": {"500": {"name": "00-1C", "tribe": 6}}}

    def _wave(self, sent_at: float, leg: float = 2812.0) -> dict:
        return {
            "500:2:-114:100:1": {
                "village": "500", "row_key": "2:-114:100", "reopened": False,
                "units": {"t6": 45}, "sent_at": sent_at, "return_at": sent_at + 2.0 * leg,
            }
        }

    def test_reused_wave_when_lands_in_lt_follow_leg_does_not_send_single(self):
        # Exact -114|100 failure mode: lands_in=1766s < t5 leg 1874.5s.
        # Previously not_before became None and farm single fired immediately.
        now = time.time()
        sent_at = now - (2812.0 - 1766.0)
        lands_at = sent_at + 2812.0
        state = {
            "planned_at": {"500": now - 2000},
            "clearing_waves": self._wave(sent_at, 2812.0),
            "closed": {"2:-114:100": {"reason": "clearing_wait", "at": sent_at}},
            "speed": {"500": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now}},
        }
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=state, now=now, startup=False, lane=self.lane)
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.calls["open"], [])
        waiting = self.saved_state["follow_after"]["2:-114:100"]
        self.assertGreaterEqual(waiting["not_before"], lands_at + rules.FOLLOW_MARGIN_SECONDS)
        self.assertTrue(waiting.get("reactivate"))

    def test_stale_premature_follow_after_is_extended_not_sent(self):
        # Exact live Mac Studio state: old code persisted not_before before clearing wave lands.
        now = time.time()
        sent_at = now - 442.0
        lands_at = sent_at + 2812.0
        state = {
            "planned_at": {"500": now - 2000},
            "clearing_waves": self._wave(sent_at, 2812.0),
            "closed": {"2:-114:100": {"reason": "clearing_wait", "at": sent_at}},
            "follow_after": {
                "2:-114:100": {
                    "not_before": now - 30.0,  # stale premature deadline
                    "list_id": "2",
                    "slot_id": self.slots[1]["slot_id"],
                    "reactivate": True,
                }
            },
            "speed": {"500": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now}},
        }
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=state, now=now, startup=False, lane=self.lane)
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.calls["open"], [])
        waiting = self.saved_state["follow_after"]["2:-114:100"]
        self.assertGreaterEqual(waiting["not_before"], lands_at + rules.FOLLOW_MARGIN_SECONDS)

    def test_after_landing_reactivates_and_sends_single_exactly_once(self):
        # After send_due_follows reactivates and sends, oasis_rows in the same round must NOT
        # treat the row as stale inactive and trigger a second clear reuse + farm single.
        now = time.time()
        sent_at = now - 2900.0  # landed 88s ago (> FOLLOW_MARGIN_SECONDS)
        state = {
            "planned_at": {"500": now - 2000},
            "clearing_waves": self._wave(sent_at, 2812.0),
            "closed": {"2:-114:100": {"reason": "clearing_wait", "at": sent_at}},
            "follow_after": {
                "2:-114:100": {
                    "not_before": sent_at + 2812.0 + rules.FOLLOW_MARGIN_SECONDS,
                    "list_id": "2",
                    "slot_id": self.slots[1]["slot_id"],
                    "reactivate": True,
                }
            },
            "speed": {"500": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now}},
        }
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=state, now=now, startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [self.slots[1]["slot_id"]])
        self.assertEqual(self.calls["single"], [(2, [self.slots[1]["slot_id"]], False)])
        self.assertEqual(self.saved_state["follow_after"], {})



class OasisFollowVerificationAndSendHoldTests(unittest.TestCase):
    def test_clay_crop_bear_buffer_wipes_live_111_102_respawn(self):
        from travian.modules import oasis_combat as oc
        # Live -111|102 at 18:17: clay_crop, animals={'bear': 1}, travel_s=3219.
        # Actually arrived at 19:11:33 with 5 bears.
        smithy = {"t1": 0, "t2": 5, "t4": 0, "t5": 7, "t6": 2}
        sim = oc.solve_oasis_clear(
            6, {"bear": 1}, clear_unit="t6", smithy_levels=smithy,
            farm_troops={"t5": 2}, travel_s=3219, oasis_type="clay_crop",
        )
        self.assertEqual(sim["buffered_animals"], {"bear": 7})
        r1 = oc.simulate_oasis_clear(6, {"t6": sim["count"]}, {"bear": 5}, smithy_levels=smithy, kind="raid")
        self.assertEqual(r1["defender_losses"].get("bear", 0), 5)

    def test_grace_wait_keys_holds_in_flight_followup_but_not_pending(self):
        now = 1_798_110_800.0
        rows_by_list = {
            "14": [
                {"list_id": 14, "slot_id": "1", "x": -114, "y": 100, "active": True, "icon": "3", "raid_at": str(int(now - 600))},
                {"list_id": 14, "slot_id": "2", "x": -111, "y": 102, "active": True, "icon": "3", "raid_at": str(int(now - 600))},
                {"list_id": 14, "slot_id": "3", "x": -113, "y": 99, "active": True, "icon": "1", "raid_at": str(int(now - 300))},
            ]
        }
        state = {
            "grace": {
                # Wave #1 already sent (pending=False), arrives in 1800s -> MUST HOLD.
                "14:-114:100": {"sent_at": now - 60.0, "arrive": now + 1800.0},
                # follow_single failed (pending=True) -> MUST NOT HOLD so send lane sends wave #1.
                "14:-111:102": {"sent_at": now - 60.0, "arrive": None, "pending": True, "leg": 2147.0},
            }
        }
        held = rules.grace_wait_keys(rows_by_list, state, now)
        self.assertEqual(held, {"14:-114:100"})

    def test_oasis_bad_sword_keys_holds_active_red_and_yellow(self):
        now = 1_798_110_800.0
        lists = {
            "14": {"id": "14", "name": "oasis", "village_id": 11607},
            "99": {"id": "99", "name": "dead", "village_id": 18059},
        }
        rows_by_list = {
            "14": [
                {"list_id": 14, "slot_id": "1", "x": -114, "y": 100, "active": True, "icon": "3", "raid_at": str(int(now - 60))},
                {"list_id": 14, "slot_id": "2", "x": -111, "y": 102, "active": True, "icon": "2", "raid_at": str(int(now - 60))},
                {"list_id": 14, "slot_id": "3", "x": -113, "y": 99, "active": True, "icon": "1", "raid_at": str(int(now - 60))},
                {"list_id": 14, "slot_id": "4", "x": -115, "y": 97, "active": True, "icon": "3", "raid_at": str(int(now - 60))},
            ],
            "99": [
                {"list_id": 99, "slot_id": "9", "x": 10, "y": 10, "target_name": "Dead Village", "active": True, "icon": "3", "raid_at": str(int(now - 60))},
            ],
        }
        state = {"grace": {"14:-115:97": {"sent_at": now - 10, "arrive": None, "pending": True}}}
        held = rules.oasis_bad_sword_keys(rows_by_list, lists, state, now)
        self.assertEqual(held, {"14:-114:100", "14:-111:102"})


class SendDueFollowChecksOasisTests(RoundCase):
    home = {"t4": 50, "t5": 100, "t6": 100}

    def setUp(self):
        self.slots = [
            row(2, -113, 0, y=99, active=True, icon="1", raid_at=NOW - 300, distance=9.22, troops={"t5": 2}),
            row(2, -111, 1, y=102, active=False, icon="2", raid_at=NOW - 300, distance=8.94427, troops={"t5": 2}),
        ]
        super().setUp()
        self.saved_read = module.read_oasis_animals
        self.saved_smithy = module.read_smithy_levels
        module.learn_village = lambda page, village_id: {"tribe": 6, "player": {"villages": {}}}
        module.read_player = lambda page: {"villages": {"500": {"name": "00-1C", "tribe": 6}}, "account": 6}
        self.patrol = {"enabled": True, "count": 50, "villages": {"500": {"name": "00-1C", "tribe": 6}}}
        self.oasis_result = {"status": "ok", "animals": {}}
        module.read_oasis_animals = lambda page, x, y: dict(self.oasis_result)
        module.read_smithy_levels = lambda page, village_id=None: {"status": "ok", "levels": {"t5": 7, "t6": 2}}

    def tearDown(self):
        module.read_oasis_animals = self.saved_read
        module.read_smithy_levels = self.saved_smithy
        super().tearDown()

    def _ready_state(self):
        now = time.time()
        sent_at = now - 3300.0
        return {
            "planned_at": {"500": now - 2000},
            "smithy": {"500": {"levels": {"t5": 7, "t6": 2}, "status": "ok", "at": now}},
            "clearing_waves": {
                "500:2:-111:102:1": {
                    "village": "500", "row_key": "2:-111:102", "reopened": False,
                    "units": {"t6": 23}, "sent_at": sent_at, "return_at": sent_at + 6440.0,
                }
            },
            "closed": {"2:-111:102": {"reason": "clearing_wait", "at": sent_at}},
            "follow_after": {
                "2:-111:102": {
                    "not_before": sent_at + 3220.0 + rules.FOLLOW_MARGIN_SECONDS,
                    "list_id": "2",
                    "slot_id": self.slots[1]["slot_id"],
                    "reactivate": True,
                }
            },
            "speed": {"500": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now}},
        }

    def _goto_page(self):
        page = FakePage()
        page.goto = lambda *a, **k: None
        return page

    def test_aborts_followup_when_surviving_bear_remains_after_clear(self):
        self.oasis_result = {"status": "ok", "animals": {"bear": 1}}
        self.home = {"t4": 50, "t5": 100, "t6": 10}  # too short to send a fresh clear immediately
        state = self._ready_state()
        module.start_due_farm_lists(self._goto_page(), last_sent={}, patrol=self.patrol, rules=state, now=time.time(), startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.saved_state["follow_after"], {})
        self.assertEqual(self.saved_state["closed"]["2:-111:102"]["reason"], "clear_incomplete")

    def test_defers_followup_when_oasis_unreadable(self):
        self.oasis_result = {"status": "unreadable", "reason": "timeout", "animals": {}}
        state = self._ready_state()
        before = time.time()
        module.start_due_farm_lists(self._goto_page(), last_sent={}, patrol=self.patrol, rules=state, now=before, startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(self.calls["single"], [])
        self.assertIn("2:-111:102", self.saved_state["follow_after"])
        self.assertGreaterEqual(self.saved_state["follow_after"]["2:-111:102"]["not_before"], before + rules.FOLLOW_CHECK_RETRY_SECONDS - 2)

    def test_allows_followup_when_only_harmless_rat_present(self):
        self.oasis_result = {"status": "ok", "animals": {"rat": 1}}
        state = self._ready_state()
        module.start_due_farm_lists(self._goto_page(), last_sent={}, patrol=self.patrol, rules=state, now=time.time(), startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [self.slots[1]["slot_id"]])
        self.assertEqual(self.calls["single"], [(2, [self.slots[1]["slot_id"]], False)])
        self.assertEqual(self.saved_state["follow_after"], {})

    def test_occupied_oasis_aborts_followup_and_marks_ownership(self):
        self.oasis_result = {"status": "occupied", "animals": {}}
        state = self._ready_state()
        module.start_due_farm_lists(self._goto_page(), last_sent={}, patrol=self.patrol, rules=state, now=time.time(), startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.saved_state["follow_after"], {})
        self.assertIn("2:-111:102", self.saved_state["ownership"])



class PreSendFragileOasisGuardTests(unittest.TestCase):
    def setUp(self):
        from tests import MEMORY
        from travian.modules import farm_send as send_mod
        from travian.modules import oasis_combat as oc
        from travian.modules import patrol
        self.MEMORY = MEMORY
        self.send_mod = send_mod
        self.oc = oc
        self.patrol = patrol
        self.saved = {
            "open_farm_lists": module.open_farm_lists,
            "list_farm_lists": module.list_farm_lists,
            "fill_missing_rows": module.fill_missing_rows,
            "deactivate_slot": module.deactivate_slot,
            "red_sword_slots": patrol.red_sword_slots,
            "send_rows": send_mod.send_rows,
            "read_oasis_animals": oc.read_oasis_animals,
        }
        self.sent_calls = []
        self.deactivated = []
        self.oasis_calls = []
        self.reopened_lists = 0
        self.oasis_map = {}
        self.deactivate_result = "closed"

        module.open_farm_lists = lambda page, fresh=False: self._mark_open()
        module.list_farm_lists = lambda page: [{"id": 14, "name": "oasis", "village_id": 11607}]
        module.fill_missing_rows = lambda page, lists, slots: slots
        module.deactivate_slot = lambda page, lid, sid: self._mark_deact(lid, sid)
        send_mod.send_rows = lambda page, lid, sids, **kw: self._mark_send(lid, sids, kw)
        oc.read_oasis_animals = lambda page, x, y: self._mark_read(x, y)

    def tearDown(self):
        module.open_farm_lists = self.saved["open_farm_lists"]
        module.list_farm_lists = self.saved["list_farm_lists"]
        module.fill_missing_rows = self.saved["fill_missing_rows"]
        module.deactivate_slot = self.saved["deactivate_slot"]
        self.patrol.red_sword_slots = self.saved["red_sword_slots"]
        self.send_mod.send_rows = self.saved["send_rows"]
        self.oc.read_oasis_animals = self.saved["read_oasis_animals"]

    def _mark_open(self):
        self.reopened_lists += 1

    def _mark_deact(self, lid, sid):
        self.deactivated.append((lid, sid))
        return self.deactivate_result

    def _mark_send(self, lid, sids, kw):
        self.sent_calls.append((lid, list(sids), bool(kw.get("allow_whole_list"))))
        return {"ok": True, "raids_sent": len(sids), "arrivals": []}

    def _mark_read(self, x, y):
        self.oasis_calls.append((x, y))
        return dict(self.oasis_map.get((x, y), {"status": "ok", "animals": {}}))

    def _goto_page(self):
        page = FakePage()
        page.goto = lambda *a, **k: None
        return page

    def _store_data(self, now, *, tribe=6, smithy_levels=None):
        self.MEMORY.clear()
        self.MEMORY.update({
            "params": {"dead_farm": {"world_speed": 1.0}},
            "automations": {
                "farm_list": {
                    "patrol": {"villages": {"11607": {"name": "00-1C", "tribe": tribe}}},
                    "last_sent": {},
                    "send_notes": {"notified": {}, "alerted": {}, "pending_alerts": []},
                    "rules": {
                        "smithy": {"11607": {"levels": smithy_levels or {"t5": 7, "t6": 2}, "status": "ok", "at": now}},
                        "closed": {},
                        "ownership": {},
                        "grace": {},
                        "follow_after": {},
                        "clearing_waves": {},
                        "row_sent": {},
                        "row_target": {},
                        "row_sends": {},
                        "meta": {},
                    },
                }
            },
        })

    def test_fragile_wave_detection_by_combat_physics(self):
        # Egyptian 2 t5 / 3 t5 at L7 (and stale L0) lose to 1 snake.
        self.assertTrue(self.oc.oasis_wave_is_fragile(6, {"t5": 2}, smithy_levels={"t5": 7}))
        self.assertTrue(self.oc.oasis_wave_is_fragile(6, {"t5": 3}, smithy_levels={"t5": 7}))
        self.assertTrue(self.oc.oasis_wave_is_fragile(6, {"t5": 2}, smithy_levels={}))
        # Strong L20 rainbow waves survive 1-2 small/medium respawn probes.
        self.assertFalse(self.oc.oasis_wave_is_fragile(3, {"t4": 1, "t6": 1}, smithy_levels={"t4": 20, "t6": 20}))
        self.assertFalse(self.oc.oasis_wave_is_fragile(7, {"t4": 1, "t5": 1, "t6": 1}, smithy_levels={"t4": 20, "t5": 20, "t6": 20}))
        self.assertFalse(self.oc.oasis_wave_is_fragile(2, {"t1": 1, "t6": 1}, smithy_levels={"t1": 20, "t6": 20}))

    def test_send_round_blocks_active_fragile_oasis_with_animals_and_sends_clear_sibling(self):
        now = 1_798_122_325.0
        self._store_data(now, tribe=6)
        self.patrol.red_sword_slots = lambda page: [
            {"list_id": 14, "slot_id": "1795", "x": -114, "y": 96, "active": True, "icon": "1", "raid_at": str(int(now - 480)), "distance": 11.18, "troops": {"t5": 2}},
            {"list_id": 14, "slot_id": "1783", "x": -113, "y": 99, "active": True, "icon": "1", "raid_at": str(int(now - 480)), "distance": 9.22, "troops": {"t5": 2}},
        ]
        self.oasis_map = {
            (-114, 96): {"status": "ok", "animals": {"snake": 2}},
            (-113, 99): {"status": "ok", "animals": {}},
        }
        messages = []
        lane = self.send_mod.SendLane(clock=lambda: now)
        self.send_mod.send_round(self._goto_page(), lane, notify=messages.append, clock=lambda: now)
        self.assertEqual(self.oasis_calls, [(-114, 96), (-113, 99)])
        self.assertEqual(self.deactivated, [(14, "1795")])
        self.assertEqual(self.sent_calls, [("14", ["1783"], True)])
        closed = self.MEMORY["automations"]["farm_list"]["rules"]["closed"]
        self.assertEqual(closed["14:-114:96"]["reason"], "animals_live")
        self.assertEqual(closed["14:-114:96"]["animals"], {"snake": 2})
        self.assertTrue(any("送單前發現綠洲有野獸" in m for m in messages))

    def test_send_round_handles_occupied_and_unreadable_without_blind_send(self):
        now = 1_798_122_325.0
        self._store_data(now, tribe=6)
        self.patrol.red_sword_slots = lambda page: [
            {"list_id": 14, "slot_id": "1795", "x": -114, "y": 96, "active": True, "icon": "1", "distance": 11.18, "troops": {"t5": 2}},
            {"list_id": 14, "slot_id": "1778", "x": -114, "y": 100, "active": True, "icon": "1", "distance": 7.81, "troops": {"t5": 2}},
        ]
        self.oasis_map = {
            (-114, 96): {"status": "occupied", "animals": {}},
            (-114, 100): {"status": "unreadable", "reason": "timeout", "animals": {}},
        }
        lane = self.send_mod.SendLane(clock=lambda: now)
        self.send_mod.send_round(self._goto_page(), lane, notify=lambda m: None, clock=lambda: now)
        self.assertEqual(self.sent_calls, [])
        self.assertEqual(self.deactivated, [(14, "1795")])
        self.assertIn("14:-114:96", self.MEMORY["automations"]["farm_list"]["rules"]["ownership"])
        self.assertIn("14:-114:100", lane.row_retry)

    def test_whole_list_only_does_not_drag_animal_blocked_row_when_close_fails(self):
        now = 1_798_122_325.0
        self._store_data(now, tribe=6)
        self.deactivate_result = ""
        self.patrol.red_sword_slots = lambda page: [
            {"list_id": 14, "slot_id": "1795", "x": -114, "y": 96, "active": True, "icon": "1", "distance": 11.18, "troops": {"t5": 2}},
            {"list_id": 14, "slot_id": "1783", "x": -113, "y": 99, "active": True, "icon": "1", "distance": 9.22, "troops": {"t5": 2}},
        ]
        self.oasis_map = {
            (-114, 96): {"status": "ok", "animals": {"boar": 2}},
            (-113, 99): {"status": "ok", "animals": {}},
        }
        lane = self.send_mod.SendLane(clock=lambda: now)
        lane.whole_list_only = True
        self.send_mod.send_round(self._goto_page(), lane, notify=lambda m: None, clock=lambda: now)
        self.assertEqual(self.sent_calls, [])
        self.assertIn("14:-114:96", lane.row_retry)

    def test_non_fragile_oasis_skips_precheck_reads(self):
        now = 1_798_122_325.0
        self._store_data(now, tribe=7, smithy_levels={"t4": 20, "t5": 20, "t6": 20})
        self.patrol.red_sword_slots = lambda page: [
            {"list_id": 14, "slot_id": "1", "x": 10, "y": 10, "active": True, "icon": "1", "distance": 12.0, "troops": {"t4": 1, "t5": 1, "t6": 1}},
        ]
        lane = self.send_mod.SendLane(clock=lambda: now)
        self.send_mod.send_round(self._goto_page(), lane, notify=lambda m: None, clock=lambda: now)
        self.assertEqual(self.oasis_calls, [])
        self.assertEqual(self.sent_calls, [("14", ["1"], True)])


class SubstituteSkipsClearingWaitFollowTests(RoundCase):
    home = {"t4": 46, "t5": 20, "t6": 30}

    def setUp(self):
        self.slots = [
            row(2, -112, 0, y=108, active=False, icon="1", raid_at=NOW - 300, distance=7.28, troops={"t5": 3}),
            row(2, -114, 1, y=96, active=False, icon="2", raid_at=NOW - 300, distance=11.18, troops={"t5": 2}),
        ]
        super().setUp()
        self.saved_read = module.read_oasis_animals
        self.saved_smithy = module.read_smithy_levels
        module.learn_village = lambda page, village_id: {"tribe": 6, "player": {"villages": {}}}
        module.read_player = lambda page: {"villages": {"500": {"name": "00-1C", "tribe": 6}}, "account": 6}
        module.read_oasis_animals = lambda page, x, y: {"status": "ok", "animals": {"rat": 20, "spider": 12, "boar": 9}}
        module.read_smithy_levels = lambda page, village_id=None: {"status": "ok", "levels": {"t5": 7, "t6": 2}}
        self.patrol = {"enabled": True, "count": 50, "villages": {"500": {"name": "00-1C", "tribe": 6}}}

    def tearDown(self):
        module.read_oasis_animals = self.saved_read
        module.read_smithy_levels = self.saved_smithy
        super().tearDown()

    def test_substitute_skips_row_waiting_on_clearing_wave_and_keeps_grace(self):
        now = time.time()
        orig_sent = now - 600.0
        state = {
            "planned_at": {"500": now - 2000},
            "smithy": {"500": {"levels": {"t5": 7, "t6": 2}, "status": "ok", "at": now}},
            "speed": {"500": {"factor": 1.0, "factor_at": now, "ts": 10, "ts_at": now}},
            "closed": {"2:-114:96": {"reason": "clearing_wait", "at": orig_sent}},
            "clearing_waves": {
                "500:2:-114:96:1": {
                    "village": "500", "row_key": "2:-114:96", "reopened": False,
                    "units": {"t6": 204}, "sent_at": orig_sent, "return_at": orig_sent + 8050.0,
                }
            },
            "follow_after": {
                "2:-114:96": {
                    "not_before": orig_sent + 4025.0 + rules.FOLLOW_MARGIN_SECONDS,
                    "list_id": "2", "slot_id": self.slots[1]["slot_id"], "reactivate": True,
                }
            },
            "grace": {
                "2:-114:96": {"sent_at": orig_sent, "arrive": None, "pending": True, "leg": None},
            },
        }
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=self.patrol, rules=state, now=now, startup=False, lane=self.lane)
        self.assertEqual(self.calls["open"], [])
        self.assertFalse(any(x == -114 for x, _ in self.calls["clear"]))
        self.assertEqual(self.saved_state["grace"]["2:-114:96"]["sent_at"], orig_sent)


if __name__ == "__main__":
    unittest.main()
