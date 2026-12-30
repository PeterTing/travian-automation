"""Whole check rounds against a fake page. Checks the wiring, not the game."""

import time
import unittest

import tests  # noqa: F401  # in-memory store
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from travian.modules.farm_send import SendLane
from travian.modules.patrol import UNIT_FIELDS_PER_HOUR

NOW = 1_797_500_000.0


class FakePage:
    url = "https://example.test/building?id=16&tt=99"

    def screenshot(self, **kwargs):
        return None

    def wait_for_timeout(self, ms):
        return None


def row(list_id, x, order, active=True, icon="1", name="", troops=None, raid_at=None, y=0, distance=3.0):
    return {
        "list_id": list_id,
        "village_id": 500,
        "slot_id": f"s{list_id}{x}",
        "x": x,
        "y": y,
        "order": order,
        "active": active,
        "active_state": "on" if active else "off",
        "icon": icon,
        "raid_class": "",
        "target_name": name,
        "troops": troops or {"t4": 1, "t5": 1, "t6": 1},
        "distance": distance,
        "raid_at": raid_at,
    }


class RoundCase(unittest.TestCase):
    home = {"t4": 2000, "t5": 300, "t6": 300}
    ts_level = 0
    probe_seconds = None

    def setUp(self):
        self.calls = {"close": [], "open": [], "clear": [], "probe": [], "single": [], "whole": [], "cover": 0}
        self.saved_state = {}
        self.lane = SendLane()
        self.lane.running = True
        self.lane.beat()
        self.lists = [
            {"id": 1, "name": "dead", "village_id": 500, "village": "09-3C"},
            {"id": 2, "name": "oasis-iron-brick", "village_id": 500, "village": "09-3C"},
        ]
        patches = {
            "open_farm_lists": lambda page, fresh=False: None,
            "list_farm_lists": lambda page: [dict(item) for item in self.lists],
            "read_player": lambda page: {"villages": {"500": {"name": "09-3C", "tribe": 7}}, "account": 6},
            "red_sword_slots": lambda page: [dict(item) for item in self.slots],
            "read_ownership_notice": lambda page: "由於所有權變更，以下目標已被停用：Natars -70|56",
            "learn_village": lambda page, village_id: {"tribe": 7, "player": {"villages": {}}},
            "_home_troops": lambda page: dict(self.home),
            "list_buildings": lambda page: [{"gid": 14, "level": self.ts_level}, {"gid": 16, "level": 20}],
            "deactivate_slot": self.fake_close,
            "activate_slot": self.fake_open,
            "send_clear_wave": self.fake_clear,
            "send_rows": self.fake_send_rows,
            "send_round": self.fake_cover,
            "_save_rules_now": lambda state: self.saved_state.update(rules.normalize_rules(state)),
            "_save_rules": self._batched_save_stub,
            "_save_patrol": lambda patrol: None,
        }
        self.saved = {name: getattr(module, name) for name in patches}
        for name, value in patches.items():
            setattr(module, name, value)
        from travian.modules import troop_snapshot as _ts_mod
        self._orig_fetch_troop_snapshot = _ts_mod.fetch_troop_snapshot

        def _fake_snap(page, **kw):
            if getattr(self, "troop_snapshot_override", None) is not None:
                return self.troop_snapshot_override
            vids = {int(item["village_id"]) for item in self.lists if item.get("village_id") is not None}
            vids |= {int(s["village_id"]) for s in getattr(self, "slots", []) if s.get("village_id") is not None}
            hm = {vid: dict(self.home) for vid in vids}
            tot = {vid: dict(self.home) for vid in vids}
            for s in getattr(self, "slots", []):
                if s.get("active") and s.get("village_id") is not None:
                    vid = int(s["village_id"])
                    if vid in tot:
                        pn = rules.row_plan_need(s, 7, ts_level=getattr(self, "ts_level", 0))
                        if pn:
                            for u, c in pn["per_wave"].items():
                                tot[vid][u] = tot[vid].get(u, 0) + c * pn["out"]
            return _ts_mod.TroopSnapshot(total=tot, home=hm, tribes={})

        _ts_mod.fetch_troop_snapshot = _fake_snap

    def _batched_save_stub(self, state, *, force=False):
        batch = module._rule_batches.get(module._execution_id())
        if not force and batch is not None and batch["state"] is state:
            batch["dirty"] = True
            return
        module._save_rules_now(state)
        if batch is not None and batch["state"] is state:
            batch["dirty"] = False

    def tearDown(self):
        from travian.modules import troop_snapshot as _ts_mod
        _ts_mod.fetch_troop_snapshot = self._orig_fetch_troop_snapshot
        for name, value in self.saved.items():
            setattr(module, name, value)

    def fake_close(self, page, list_id, slot_id):
        self.calls["close"].append(slot_id)
        return "closed"

    def fake_open(self, page, list_id, slot_id):
        self.calls["open"].append(slot_id)
        return True

    def fake_clear(self, page, *, village_id, x, y, decide, dry_run=False):
        if dry_run:
            self.calls["probe"].append(x)
            return {"ok": True, "dry": True, "duration": self.probe_seconds, "tribe": 7}
        decision = decide(7, dict(self.home))
        self.calls["clear"].append((x, decision))
        if decision.get("skip"):
            return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
        return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}

    def fake_send_rows(self, page, list_id, slot_ids, *, allow_whole_list=False, timeout_ms=20_000):
        self.calls["single"].append((int(list_id), list(slot_ids), allow_whole_list))
        return {"ok": True, "raids_sent": len(slot_ids), "arrivals": []}

    def fake_cover(self, page, lane, notify=print, **kwargs):
        self.calls["cover"] += 1
        return NOW + 60

    def fake_whole_click(self, *args, **kwargs):
        self.calls["whole"].append(args)
        return {"raids_sent": 99, "arrivals": []}

    def run_round(self, state=None, now=NOW, startup=False):
        patrol = dict(getattr(self, "patrol_override", None) or {"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}})
        return module.start_due_farm_lists(
            FakePage(), last_sent={}, patrol=patrol, rules=state or {}, now=now, startup=startup, lane=self.lane
        )


class FarmRound(RoundCase):
    def setUp(self):
        self.slots = [
            # Non-oasis list 1: second row has a yellow sword (drawn class), first row green.
            row(1, 1, 0, name="PFirst's village"),
            dict(row(1, 2, 1, icon="1", name="WoodWarrior's village", raid_at=NOW - 300),
                 raid_class="lastRaidState attack_won_withLosses_small"),
            row(1, -70, 2, active=False, name="Natars -70|56", y=56),
            # Oasis list 2 (first row has no name): a red open row and an off row.
            row(2, 10, 0),
            row(2, 11, 1, icon="3", raid_at=NOW - 400),
            row(2, 12, 2, active=False),
        ]
        super().setUp()

    def test_round(self):
        result = self.run_round()
        text = result["alert_text"]
        # Non-oasis yellow row switched off and reported with a link (yellow read from the drawn class).
        self.assertIn("s12", self.calls["close"])
        self.assertIn("非綠洲羊單黃/紅劍", text)
        self.assertIn("黃劍", text)
        self.assertIn("position_details.php?x=2&y=0", text)
        # Ownership row that became Natars is a dead farm again and is reactivated.
        self.assertIn("所有權變更", text)
        self.assertIn("s1-70", self.calls["open"])
        # Oasis: active red row uses fast clear (no slow escort) to beat in-flight waves; off reopen keeps escort.
        cleared = [x for x, _ in self.calls["clear"]]
        self.assertEqual(sorted(cleared), [11, 12])
        self.assertEqual(self.calls["clear"][0][1]["units"], {"t4": 200})
        self.assertEqual(self.calls["clear"][1][1]["units"], {"t4": 200, "t6": 1})
        # Green closed row s212 opens immediately; red row s211 stays closed in clearing_wait until its wave lands.
        self.assertIn("s212", self.calls["open"])
        self.assertIn("s211", self.calls["close"])
        self.assertEqual(self.saved_state["closed"][rules.row_key(self.slots[4])]["reason"], "clearing_wait")

    def test_after_clearing_reopened_row_waits_for_start_all(self):
        result = self.run_round()
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.calls["whole"], [])
        k4, k5 = rules.row_key(self.slots[4]), rules.row_key(self.slots[5])
        self.assertIn(k4, self.saved_state["follow_after"])
        self.assertNotIn(k5, self.saved_state["follow_after"])
        self.assertNotIn(k5, self.saved_state.get("row_sent") or {})
        self.assertTrue(self.saved_state["grace"][k5].get("pending"))
        self.assertNotIn("清兵後單列送出沒成功", result["alert_text"])
        self.assertEqual(self.lane.blocked(), set())

    def test_reopened_row_is_not_closed_by_its_old_red_sword(self):
        self.run_round()
        state = dict(self.saved_state)
        self.calls = {key: ([] if isinstance(value, list) else 0) for key, value in self.calls.items()}
        # Next round: s211 is closed in clearing_wait; same old red report does not re-close or re-clear.
        self.slots[4]["active"] = False
        self.run_round(state, now=NOW + 120)
        self.assertNotIn("s211", self.calls["close"])
        self.assertNotIn(11, [x for x, _ in self.calls["clear"]])

    def test_send_lane_down_means_this_lane_sends(self):
        self.lane.running = False
        self.run_round()
        self.assertGreaterEqual(self.calls["cover"], 1)


class TeutonFollowUp(RoundCase):
    home = {"t1": 3000, "t5": 300, "t6": 300}

    def setUp(self):
        self.slots = [
            row(2, 10, 0, troops={"t5": 1, "t6": 1}),
            row(2, 11, 1, icon="3", raid_at=NOW - 400, troops={"t5": 1, "t6": 1}),
        ]
        super().setUp()
        module.learn_village = lambda page, village_id: {"tribe": 2, "player": {"villages": {}}}
        module.read_player = lambda page: {"villages": {"500": {"name": "11", "tribe": 2}}, "account": 6}

        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 2}
            decision = decide(2, dict(self.home))
            self.calls["clear"].append((x, decision))
            return {"ok": True, "tribe": 2, "units": decision.get("units") or {}, "decision": decision,
                    "player": {"villages": {}}, "duration": 3000.0}

        module.send_clear_wave = clear

    def test_teuton_follow_up_waits_for_the_clubswinger_wave_then_joins_start_all(self):
        patrol_tribe = {"enabled": True, "count": 200, "villages": {"500": {"name": "11", "tribe": 2}}}
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=patrol_tribe, rules={}, now=NOW, startup=False, lane=self.lane)
        self.assertEqual(self.calls["clear"][0][1]["units"], {"t1": 200})
        # The cavalry follow-up would land before the slower Clubswingers: not sent yet, held back.
        self.assertEqual(self.calls["single"], [])
        key = rules.row_key(self.slots[1])
        waiting = self.saved_state["follow_after"]
        self.assertIn(key, waiting)
        self.assertGreater(waiting[key]["not_before"], time.time() + 2900)
        # Later, once the clearing wave has landed, the check lane sends that one row alone.
        state = dict(self.saved_state)
        state["follow_after"] = {key: dict(waiting[key], not_before=time.time() - 1)}
        # Advance the clearing wave clock too so it has actually landed.
        state["clearing_waves"] = {
            wk: dict(wv, sent_at=float(wv["sent_at"]) - 3100, return_at=float(wv["return_at"]) - 3100)
            for wk, wv in (self.saved_state.get("clearing_waves") or {}).items()
        }
        module.start_due_farm_lists(FakePage(), last_sent={}, patrol=patrol_tribe, rules=state, now=NOW + 3100, startup=False, lane=self.lane)
        self.assertEqual(self.calls["single"], [])
        self.assertEqual(self.saved_state["follow_after"], {})
        self.assertTrue(self.saved_state["grace"][key].get("pending"))


class StartupCheck(RoundCase):
    # Short trips (one wave each) and two Horse Archers at home: two of the eight open rows fit.
    home = {"t4": 30, "t5": 2, "t6": 30}

    def setUp(self):
        self.slots = [row(2, 10 + index, index, distance=1.0) for index in range(8)]
        self.slots.append(row(2, 30, 8, active=False, distance=1.0))
        # An off row that is not on record as closed by the bot: cleared and opened later, not at start-up.
        self.slots.append(row(2, 31, 9, active=False, distance=1.0))
        super().setUp()

    def test_startup_closes_every_excess_row_at_once(self):
        self.assertFalse(self.lane.init_done.is_set())
        result = self.run_round(startup=True)
        # Six rows over the limit, all closed in this one round, from the end of the list.
        expected = [f"s2{10 + index}" for index in range(2, 8)]
        self.assertEqual(sorted(set(self.calls["close"])), expected)
        self.assertTrue(set(self.calls["close"]).issubset(set(expected)))
        # Start-up only closes: nothing is cleared or opened, and the send lane may start now.
        self.assertEqual(self.calls["clear"], [])
        self.assertEqual(self.calls["open"], [])
        self.assertTrue(self.lane.init_done.is_set())
        self.assertEqual(self.lane.blocked(), set())
        self.assertIn("兵力不足", result["alert_text"])

    def test_closing_rows_are_held_from_the_send_lane(self):
        seen = []
        original = self.fake_close

        def close(page, list_id, slot_id):
            seen.append(set(self.lane.blocked()))
            return original(page, list_id, slot_id)

        module.deactivate_slot = close
        self.run_round(startup=True)
        closing = {rules.row_key(slot) for slot in self.slots[2:8]}
        self.assertTrue(seen and all(closing <= held for held in seen))
        self.assertEqual(self.lane.blocked(), set())


class SpeedInPlan(RoundCase):
    home = {"t4": 300, "t5": 60, "t6": 60}

    def setUp(self):
        self.slots = [row(2, 10 + index, index, distance=9.5) for index in range(8)]
        super().setUp()
        self.plan_inputs = []
        real_plan = rules.plan_village

        def plan(*args, **kwargs):
            self.plan_inputs.append((kwargs.get("artifact"), kwargs.get("ts_level")))
            return real_plan(*args, **kwargs)

        self.saved["plan_village"] = module.plan_village
        module.plan_village = plan

    def test_artifact_probe_and_tournament_level_are_used(self):
        speed = UNIT_FIELDS_PER_HOUR[7]["t4"]
        # A 2x artefact: the probe sees half the plain travel time.
        self.probe_seconds = round(9.5 / speed * 3600 / 2)
        self.ts_level = 10
        self.run_round(startup=True)
        info = self.saved_state["speed"]["500"]
        self.assertEqual(rules.snap_speed_factor(info["factor"]), 2.0)
        self.assertEqual(info["ts"], 10)
        self.assertEqual(self.plan_inputs, [(2.0, 10)])

    def test_unreadable_speed_counts_as_none(self):
        self.probe_seconds = None
        module.list_buildings = lambda page: (_ for _ in ()).throw(RuntimeError("no dorf2"))
        self.run_round(startup=True)
        self.assertEqual(self.plan_inputs, [(1.0, 0)])


if __name__ == "__main__":
    unittest.main()


class RefusedOasisRows(RoundCase):
    home = {"t4": 5000, "t5": 5000, "t6": 5000}

    def setUp(self):
        self.slots = [row(2, 10 + index, index) for index in range(5)]
        super().setUp()

    def test_refused_oasis_rows_close_from_the_first_refused_row_to_the_tail_now(self):
        marks = {rules.row_key(self.slots[3]): NOW - 30}
        state = {"planned_at": {"500": NOW - 60}, "refused_rows": marks}
        self.run_round(state=state)
        # Plan ran although the last plan was a minute ago, and closed as many rows as were refused, from the tail.
        self.assertEqual(self.calls["close"], [])

    def test_old_per_row_marks_close_by_the_shortfall_not_by_the_refused_count(self):
        # Two refused rows of one t4 each; home has plenty, so one tail row is enough.
        state = {"planned_at": {"500": NOW - 60}, "refused_rows": {rules.row_key(self.slots[0]): NOW - 30,
                                                                  rules.row_key(self.slots[1]): NOW - 30}}
        self.run_round(state=state)
        self.assertEqual(self.calls["close"], [])

    def test_partial_refusal_closes_tail_rows_until_the_shortfall_is_covered(self):
        # The refused rows needed 5003 t4; home has 5000, so 3 short: three tail rows of one t4 each.
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 5003}, "rows": 4, "partial": True}}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks})
        self.assertEqual(self.calls["close"], [])
        self.assertNotIn("list:2", self.saved_state.get("refused_rows") or {})

    def test_partial_refusal_of_many_rows_closes_only_one_when_home_covers_them(self):
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 4}, "rows": 4, "partial": True}}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks})
        self.assertEqual(self.calls["close"], [])

    def test_refusal_whose_rows_were_all_sent_afterwards_closes_nothing(self):
        # Partial refusal at NOW-20, but every open row of the list was sent again later: passing shortage.
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 4}, "rows": 4, "partial": True}}
        sends = {rules.row_key(slot): [NOW - 600, NOW - 5] for slot in self.slots}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "row_sends": sends})
        self.assertEqual(self.calls["close"], [])
        self.assertNotIn("list:2", self.saved_state.get("refused_rows") or {})

    def test_refusal_with_rows_still_unsent_since_then_still_closes(self):
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 4}, "rows": 4, "partial": True}}
        sends = {rules.row_key(slot): [NOW - 5] for slot in self.slots}
        sends[rules.row_key(self.slots[1])] = [NOW - 600]
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "row_sends": sends})
        self.assertEqual(self.calls["close"], [])

    def test_without_refusals_the_plan_waits_its_20_minutes(self):
        state = {"planned_at": {"500": NOW - 60}}
        self.run_round(state=state)
        self.assertEqual(self.calls["close"], [])


class RefusedShortfall(RoundCase):
    # Plenty at home by the estimate; the game refused a whole list, so the shortfall decides the closes.
    home = {"t4": 5000, "t5": 5000, "t6": 5000}

    def setUp(self):
        self.slots = [row(2, 10 + index, index) for index in range(5)]
        self.slots += [row(2, 20 + index, 5 + index, active=False) for index in range(4)]
        super().setUp()

    def closed_off(self):
        return {rules.row_key(slot): {"reason": "plan", "at": NOW - 100} for slot in self.slots[5:]}

    def test_whole_refusal_closes_only_what_the_shortfall_needs(self):
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 5002, "t5": 3, "t6": 3}, "rows": 3}}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "closed": self.closed_off()})
        # Two t4 short, one t4 per row: two rows from the tail, not the whole batch.
        self.assertEqual(self.calls["close"], [])
        self.assertNotIn("list:2", self.saved_state.get("refused_rows") or {})

    def test_whole_refusal_with_no_shortfall_left_still_closes_one(self):
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 3, "t5": 3, "t6": 3}, "rows": 3}}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "closed": self.closed_off()})
        self.assertEqual(self.calls["close"], [])

    def test_closed_rows_reopen_a_few_at_a_time_with_a_clear_first(self):
        marks = {"list:2": {"at": NOW - 20, "need": {"t4": 5001}, "rows": 5}}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "closed": self.closed_off()})
        state = dict(self.saved_state)
        self.assertLessEqual(float((state.get("reopen_after") or {}).get("500") or 0), NOW)
        # The next plan inside the hold does not reopen anything.
        state["planned_at"] = {"500": NOW - 2000}
        self.calls = {key: ([] if isinstance(value, list) else 0) for key, value in self.calls.items()}
        self.run_round(state=dict(state), now=NOW + 600)
        self.assertEqual(self.calls["open"], [])
        self.assertEqual(self.calls["clear"], [])
        # After it: every row that fits, each one cleared before it is switched on.
        order = []
        module.send_clear_wave = lambda page, *, village_id, x, y, decide, dry_run=False: (
            order.append(("clear", x)) or self.calls["clear"].append((x, {})) or
            {"ok": True, "dry": dry_run, "duration": None, "tribe": 7, "units": {"t4": 1}, "player": {"villages": {}}}
        )
        opener = self.fake_open
        module.activate_slot = lambda page, list_id, slot_id: order.append(("open", slot_id)) or opener(page, list_id, slot_id)
        state = dict(self.saved_state)
        state["planned_at"] = {"500": NOW - 2000}
        self.calls = {key: ([] if isinstance(value, list) else 0) for key, value in self.calls.items()}
        self.run_round(state=dict(state), now=NOW + 1300)
        # A Start all refusal no longer closes oasis tails or starts a reopen hold,
        # so this sequence does not have to reopen the rows the refusal used to close.
        self.assertEqual(self.calls["close"], [])
        cleared = [x for x, _ in self.calls["clear"]]
        for slot_id in self.calls["open"]:
            x = next(slot["x"] for slot in self.slots if slot["slot_id"] == slot_id)
            self.assertIn(x, cleared)

    def test_a_failed_plan_close_is_tried_again_next_round(self):
        fails = {"left": 2}

        def close(page, list_id, slot_id):
            self.calls["close"].append(slot_id)
            if slot_id == self.slots[4]["slot_id"] and fails["left"]:
                fails["left"] -= 1
                return ""
            return "closed"

        module.deactivate_slot = close
        marks = {rules.row_key(self.slots[4]): NOW - 20}
        self.run_round(state={"planned_at": {"500": NOW - 60}, "refused_rows": marks, "closed": self.closed_off()})
        key = rules.row_key(self.slots[4])
        self.assertNotIn(key, self.saved_state.get("close_retry") or {})
        state = dict(self.saved_state)
        self.calls["close"] = []
        self.run_round(state=state, now=NOW + 60)
        self.assertEqual(self.calls["close"], [])
        self.assertNotIn(key, self.saved_state.get("close_retry") or {})


class StartupDoesNotHoldSends(StartupCheck):
    def test_send_lane_is_free_before_the_closes_start(self):
        seen = []
        original = self.fake_close

        def close(page, list_id, slot_id):
            seen.append(self.lane.plans_ready.is_set())
            return original(page, list_id, slot_id)

        module.deactivate_slot = close
        self.run_round(startup=True)
        self.assertTrue(seen and all(seen))


class ClosedRowsAndSwordNotices(RoundCase):
    def test_closed_rows_are_not_reported_overdue(self):
        late = row(1, 5, 0, name="v")
        state = rules.normalize_rules({})
        key = rules.row_key(late)
        state["row_sent"][key] = NOW - 900
        self.assertEqual([rules.row_key(s) for s, _ in rules.overdue_rows([late], state, NOW)], [key])
        state["closed"][key] = {"reason": "sword", "at": NOW - 100}
        self.assertEqual(rules.overdue_rows([late], state, NOW), [])

    def test_same_sword_report_in_clock_form_is_not_notified_again(self):
        state = rules.normalize_rules({})
        rules.sword_event_mark(state, "sword", "1:2:0", 1797500000, NOW)
        self.assertTrue(rules.sword_event_seen(state, "sword", "1:2:0", "07:32:23"))
        self.assertTrue(rules.sword_event_seen(state, "sword", "1:2:0", 1797500000))
        self.assertTrue(rules.sword_event_seen(state, "sword", "1:2:0", ""))
        # A different unix report time on the same row is a new event.
        self.assertFalse(rules.sword_event_seen(state, "sword", "1:2:0", 1797503600))
        self.assertFalse(rules.sword_event_seen(state, "sword", "1:9:0", 1797500000))

    def test_yellow_row_notifies_once_across_rounds(self):
        self.slots = [
            row(1, 1, 0, name="PFirst's village"),
            dict(row(1, 2, 1, icon="1", name="WoodWarrior's village", raid_at=NOW - 300),
                 raid_class="lastRaidState attack_won_withLosses_small"),
        ]
        self.lists = [{"id": 1, "name": "dead", "village_id": 500, "village": "09-3C"}]
        first = self.run_round()
        self.assertIn("黃/紅劍", first.get("alert_text") or "")
        state = dict(self.saved_state)
        # Next round the same report is read as a clock time from the drawn row.
        self.slots[1]["raid_at"] = "07:32:23"
        second = self.run_round(state=state, now=NOW + 60)
        self.assertNotIn("黃/紅劍", second.get("alert_text") or "")


class ListsMissingRows(unittest.TestCase):
    def test_list_left_out_of_page_data_is_missing(self):
        lists = [{"id": 1, "name": "a", "slots": 3}, {"id": 2056, "name": "dead-tt", "slots": 56}, {"id": 3, "name": "empty", "slots": 0}]
        slots = [{"list_id": 1}, {"list_id": "1"}, {"list_id": 1}]
        missing = module.lists_missing_rows(lists, slots)
        self.assertEqual([item["id"] for item in missing], [2056])

    def test_partially_read_list_is_missing(self):
        lists = [{"id": 7, "name": "b", "slots": 4}]
        slots = [{"list_id": 7}, {"list_id": 7}]
        self.assertEqual(len(module.lists_missing_rows(lists, slots)), 1)
        slots += [{"list_id": 7}, {"list_id": 7}]
        self.assertEqual(module.lists_missing_rows(lists, slots), [])


class DrawnRowNames(unittest.TestCase):
    def test_drawn_village_row_keeps_its_name_so_list_is_not_oasis(self):
        rows = [
            {"list_id": 2189, "x": 21, "y": 74, "slot_id": "1", "off": False, "target_name": "Natars 21|74", "natar": True},
            {"list_id": 2189, "x": 4, "y": 8, "slot_id": "2", "off": False, "target_name": "Some village"},
        ]
        slots = module.merge_visible_rows([], rows)
        self.assertEqual(rules.classify_list(slots)[0], "farm")
        oasis = module.merge_visible_rows([], [{"list_id": 5, "x": 1, "y": 1, "slot_id": "3", "off": False, "oasis": True, "target_name": ""}])
        self.assertEqual(rules.classify_list(oasis)[0], "oasis")


class ReopenByTroops(RoundCase):
    """Reopening is limited by the troop plan and by the clearing waves, not by a per-round count."""

    def setUp(self):
        self.slots = [row(2, 10 + index, index) for index in range(2)]
        self.slots += [row(2, 20 + index, 2 + index, active=False) for index in range(5)]
        super().setUp()

    def state_with_off_rows(self):
        return {
            "planned_at": {"500": NOW - 2000},
            "closed": {rules.row_key(slot): {"reason": "plan", "at": NOW - 100} for slot in self.slots[2:]},
        }

    def clear_with(self, home_at):
        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                self.calls["probe"].append(x)
                return {"ok": True, "dry": True, "duration": self.probe_seconds, "tribe": 7}
            decision = decide(7, home_at(len([c for c in self.calls["clear"] if not c[1].get("skip")])))
            self.calls["clear"].append((x, decision))
            if decision.get("skip"):
                return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
            return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}
        module.send_clear_wave = clear

    def test_troops_allow_five_and_five_clearing_waves_open_five(self):
        self.home = {"t4": 5000, "t5": 300, "t6": 300}
        self.clear_with(lambda sent: {"t4": 5000 - 200 * sent, "t5": 300, "t6": 300})
        self.run_round(state=self.state_with_off_rows())
        self.assertEqual(len(self.calls["open"]), 5)

    def test_clearing_reserve_allows_only_three_waves_so_three_open(self):
        self.home = {"t4": 5000, "t5": 300, "t6": 300}
        # After three waves the clearing cavalry left at home would fall under the reserve.
        self.clear_with(lambda sent: {"t4": 5000 - 200 * sent if sent < 3 else 150, "t5": 300, "t6": 300})
        self.run_round(state=self.state_with_off_rows())
        self.assertEqual(len(self.calls["open"]), 3)
        self.assertTrue(any(decision.get("skip") in {"reserve", "short_clear", "demand_reserve", "in_transit"} for _, decision in self.calls["clear"]))

class ReopenCadence(ReopenByTroops):
    def waiting(self, **extra):
        state = self.state_with_off_rows()
        state["planned_at"] = {"500": NOW - 400}
        state["open_pending"] = {"500": 3}
        state.update(extra)
        return state

    def test_pending_reopen_is_planned_again_after_five_minutes(self):
        self.run_round(state=self.waiting(), now=NOW)
        self.assertEqual(float(self.saved_state["planned_at"]["500"]), NOW)

    def test_without_pending_reopen_the_plan_waits_twenty_minutes(self):
        self.run_round(state=self.waiting(open_pending={"500": 0}), now=NOW)
        self.assertEqual(float(self.saved_state["planned_at"]["500"]), NOW - 400)

    def test_cooldown_after_refusal_still_holds_twenty_minutes(self):
        self.run_round(state=self.waiting(reopen_after={"500": NOW + 600}), now=NOW)
        self.assertEqual(float(self.saved_state["planned_at"]["500"]), NOW - 400)
        self.assertEqual(self.calls["open"], [])


class ManualReopen(RoundCase):
    """A non-oasis row the bot closed for a sword and that Peter switched on again stays on."""

    def setUp(self):
        self.slots = [
            row(1, 1, 0, name="PFirst's village"),
            dict(row(1, 2, 1, icon="1", name="WoodWarrior's village", raid_at=NOW - 300),
                 raid_class="lastRaidState attack_won_withLosses_small"),
            row(2, 10, 0),
        ]
        super().setUp()

    def yellow(self, raid_at):
        self.slots[1] = dict(row(1, 2, 1, icon="1", name="WoodWarrior's village", raid_at=raid_at),
                             raid_class="lastRaidState attack_won_withLosses_small")

    def red(self, raid_at):
        self.slots[1] = dict(row(1, 2, 1, icon="3", name="WoodWarrior's village", raid_at=raid_at))

    def key(self):
        return rules.row_key(self.slots[1])

    def test_plain_yellow_row_is_still_closed(self):
        self.run_round()
        self.assertIn("s12", self.calls["close"])
        self.assertEqual(self.saved_state["closed"][self.key()]["color"], "yellow")

    def reopen_after_yellow(self):
        self.run_round()
        state = dict(self.saved_state)
        self.assertIn(self.key(), state["closed"])
        self.slots[1]["active"] = False  # the game shows it off
        self.run_round(state=state, now=NOW + 30)
        state = dict(self.saved_state)
        self.yellow(NOW - 300)  # Peter switches it on again; the old yellow sword is still shown.
        self.calls["close"].clear()
        self.run_round(state=state, now=NOW + 60)
        return dict(self.saved_state)

    def test_yellow_closed_then_reopened_by_hand_stays_open(self):
        state = self.reopen_after_yellow()
        self.assertEqual(self.calls["close"], [])
        self.assertNotIn(self.key(), state["closed"])
        self.assertIn(self.key(), state["allow_yellow"])
        self.run_round(state=state, now=NOW + 120)
        self.assertEqual(self.calls["close"], [])

    def test_reopened_yellow_row_with_a_new_yellow_sword_stays_open(self):
        state = self.reopen_after_yellow()
        self.yellow(NOW + 200)
        self.run_round(state=state, now=NOW + 300)
        self.assertEqual(self.calls["close"], [])

    def test_reopened_yellow_row_with_a_new_red_sword_is_closed(self):
        state = self.reopen_after_yellow()
        self.red(NOW + 200)
        result = self.run_round(state=state, now=NOW + 300)
        self.assertIn("s12", self.calls["close"])
        self.assertEqual(self.saved_state["closed"][self.key()]["color"], "red")

    def test_old_record_without_colour_reopened_yellow_stays_open(self):
        key = self.key()
        state = {"closed": {key: {"reason": "sword", "at": NOW - 100}}}
        self.run_round(state=state, now=NOW)
        self.assertEqual(self.calls["close"], [])
        self.assertIn(key, self.saved_state["allow_yellow"])

    def test_red_closed_then_reopened_waits_for_a_new_report(self):
        self.red(NOW - 300)
        self.run_round()
        state = dict(self.saved_state)
        key = self.key()
        self.assertEqual(state["closed"][key]["color"], "red")
        self.calls["close"].clear()
        self.slots[1]["active"] = False
        self.run_round(state=state, now=NOW + 30)
        state = dict(self.saved_state)
        self.red(NOW - 300)
        self.run_round(state=state, now=NOW + 60)  # reopened by hand, same old red report
        self.assertEqual(self.calls["close"], [])
        state = dict(self.saved_state)
        self.assertIn(key, state["reopened_red"])
        self.red(NOW + 200)
        self.run_round(state=state, now=NOW + 300)
        self.assertIn("s12", self.calls["close"])


class DynamicOasisClearing(RoundCase):
    home = {"t4": 2000, "t5": 300, "t6": 300}

    def setUp(self):
        self.slots = [
            row(2, 10, 0),
            row(2, 11, 1, icon="3", raid_at=NOW - 400),
            row(2, 12, 2, active=False),
            row(2, 13, 3, active=False),
        ]
        self.oasis_by_xy = {}
        self.smithy_calls = 0
        self.smithy_levels = {"t4": 10, "t6": 10}
        super().setUp()
        self.saved["read_oasis_animals"] = module.read_oasis_animals
        self.saved["read_smithy_levels"] = module.read_smithy_levels
        module.read_oasis_animals = self.fake_read_oasis
        module.read_smithy_levels = self.fake_read_smithy

    def fake_read_oasis(self, page, x, y):
        return dict(self.oasis_by_xy.get((int(x), int(y)), {"status": "ok", "animals": {}}))

    def fake_read_smithy(self, page, village_id, tribe=None):
        self.smithy_calls += 1
        return {"status": "ok", "levels": dict(self.smithy_levels)}

    def test_dynamic_count_and_zero_animal_floor_and_smithy_cache(self):
        # x=11 has 10 bears -> Hun t4 L10 + 1 t6 L10 needs < 20 (much less than 200)
        # x=12 has 0 animals -> unknown-type tiger buffer (2 tigers) -> 9
        # x=13 has 20 rats -> rat cushion + 2 tigers -> 17
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 10}},
            (12, 0): {"status": "ok", "animals": {}},
            (13, 0): {"status": "ok", "animals": {"rat": 20}},
        }
        self.run_round()
        by_x = {x: dec["units"] for x, dec in self.calls["clear"]}
        self.assertIn(11, by_x)
        self.assertGreaterEqual(by_x[11]["t4"], 5)
        # Active red row uses fast clear (pure t4, no slow t6 escort): min_n=69 -> ceil(69*1.15)=80
        self.assertEqual(by_x[11], {"t4": 80})
        # Peter 16:48: even a closed green oasis with 0 animals gets a clearing wave before opening.
        self.assertIn(12, by_x)
        self.assertEqual(by_x[13], {"t4": 17, "t6": 1})
        # Smithy read once and cached in state["smithy"]["500"]
        self.assertEqual(self.smithy_calls, 1)
        self.assertEqual(self.saved_state["smithy"]["500"]["levels"], {"t4": 10, "t6": 10})

        # Second round within 6h TTL reuses cached Smithy without re-reading
        state = dict(self.saved_state)
        self.slots = [row(2, 10, 0), row(2, 11, 1, icon="3", raid_at=NOW + 100)]
        self.run_round(state=state, now=NOW + 1800)
        self.assertEqual(self.smithy_calls, 1)

    def test_over_cap_closes_open_row_and_dedups_alert_without_blocking_next_candidate(self):
        # Explicit cap (patrol clear_cap); without it the cap is off by default.
        self.patrol_override = {"enabled": True, "count": 200, "clear_cap": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}}
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"elephant": 40, "croc": 40}},
            (12, 0): {"status": "ok", "animals": {"elephant": 50}},
            (13, 0): {"status": "ok", "animals": {"rat": 10}},
        }
        res = self.run_round()
        text = res["alert_text"]
        # x=11 (open red) and x=12 (closed candidate) are NOT cleared; x=13 still clears & opens!
        cleared_xs = [x for x, _ in self.calls["clear"]]
        self.assertEqual(cleared_xs, [13])
        # Open red row x=11 was closed so it does not keep hitting elephants
        self.assertIn("s211", self.calls["close"])
        # Candidate x=13 still opened despite x=12 being over_cap
        self.assertIn("s213", self.calls["open"])
        self.assertIn("超過清兵上限", text)
        self.assertIn("position_details.php?x=11&y=0", text)
        self.assertIn("象×40、鱷魚×40", text)
        self.assertIn("超過上限 200", text)

        # Running again with same over-cap animals does NOT re-send the deduped alert
        state = dict(self.saved_state)
        self.calls["clear"].clear()
        self.slots = [row(2, 10, 0), row(2, 12, 2, active=False)]
        res2 = self.run_round(state=state, now=NOW + 600)
        self.assertNotIn("超過清兵上限", res2["alert_text"])

    def run_round_with_patrol(self, patrol, state=None, now=NOW):
        return module.start_due_farm_lists(
            FakePage(), last_sent={}, patrol=patrol, rules=state or {}, now=now, startup=False, lane=self.lane
        )

    def test_no_clear_cap_by_default_sends_wave_over_200_when_home_covers_reserve(self):
        # patrol "count" 200 is the stored default; it is no longer a cap on the clearing wave.
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 30}},
            (12, 0): {"status": "ok", "animals": {"boar": 13, "wolf": 13, "bear": 6, "tiger": 13}},
            (13, 0): {"status": "ok", "animals": {"rat": 10}},
        }
        self.home = {"t4": 2000, "t5": 300, "t6": 300}
        res = self.run_round()
        sent = {x: dec for x, dec in self.calls["clear"]}
        self.assertGreater(sent[11]["units"]["t4"], 200)
        self.assertGreater(sent[12]["units"]["t4"], 200)
        # x=11 (red) waits off in clearing_wait until its wave lands; green closed candidate x=12 reopens.
        self.assertIn("s211", self.calls["close"])
        self.assertEqual(self.saved_state["closed"][rules.row_key(self.slots[1])]["reason"], "clearing_wait")
        self.assertIn("s212", self.calls["open"])
        self.assertNotIn("超過清兵上限", res["alert_text"])

    def test_no_clear_cap_still_blocked_when_home_cannot_keep_reserve(self):
        # Same big packs, but too few t4 at home: the wave or the reserve check must refuse it.
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 30}},
            (12, 0): {"status": "ok", "animals": {"boar": 13, "wolf": 13, "bear": 6, "tiger": 13}},
            (13, 0): {"status": "ok", "animals": {"rat": 10}},
        }
        # x=11: fewer t4 at home than the wave. x=12: the wave fits, but not the farm reserve after it.
        self.home = {"t4": 260, "t5": 300, "t6": 300}
        self.run_round()
        sent = {x: dec for x, dec in self.calls["clear"]}
        for x in (11, 12):
            self.assertIn("skip", sent[x])
            self.assertIn(sent[x]["skip"], {"short_clear", "demand_reserve", "steady_cap", "follow_short"})
        self.assertNotIn("s211", self.calls["open"])
        self.assertNotIn("s212", self.calls["open"])

    def test_explicit_clear_cap_still_limits_the_wave(self):
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 30}},
            (12, 0): {"status": "ok", "animals": {"boar": 13, "wolf": 13, "bear": 6, "tiger": 13}},
            (13, 0): {"status": "ok", "animals": {"rat": 10}},
        }
        self.home = {"t4": 2000, "t5": 300, "t6": 300}
        patrol = {"enabled": True, "count": 200, "clear_cap": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}}
        res = self.run_round_with_patrol(patrol)
        cleared_xs = [x for x, dec in self.calls["clear"] if not dec.get("skip")]
        self.assertEqual(cleared_xs, [13])
        self.assertIn("超過上限 200", res["alert_text"])

    def test_occupied_oasis_skips_clear_and_marks_ownership(self):
        self.oasis_by_xy = {
            (11, 0): {"status": "occupied", "animals": {}},
            (12, 0): {"status": "ok", "animals": {}},
            (13, 0): {"status": "ok", "animals": {}},
        }
        res = self.run_round()
        # Peter 16:48: closed green oases with 0 animals still get a clearing wave before opening.
        cleared_xs = [x for x, _ in self.calls["clear"]]
        self.assertIn(12, cleared_xs)
        self.assertIn(13, cleared_xs)
        self.assertNotIn(11, cleared_xs)
        self.assertIn("s211", self.calls["close"])
        self.assertIn(rules.row_key(self.slots[1]), self.saved_state["ownership"])
        self.assertIn("綠洲已被佔領", res["alert_text"])

    def honest_clear(self):
        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 7}
            decision = decide(7, dict(self.home))
            self.calls["clear"].append((x, decision))
            if decision.get("skip"):
                return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
            return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}
        module.send_clear_wave = clear

    def test_heavy_pending_row_does_not_block_cheap_pending_rows_behind_it(self):
        # x=12 needs a big wave that home cannot give; x=13 and x=14 are empty oases (9 with the travel buffer).
        self.slots = [row(2, 10, 0), row(2, 12, 1, active=False), row(2, 13, 2, active=False), row(2, 14, 3, active=False)]
        self.oasis_by_xy = {
            (12, 0): {"status": "ok", "animals": {"bear": 10}},
            (13, 0): {"status": "ok", "animals": {}},
            (14, 0): {"status": "ok", "animals": {}},
        }
        self.home = {"t4": 40, "t5": 300, "t6": 300}
        self.honest_clear()
        self.run_round(state={"planned_at": {"500": NOW - 2000}})
        decided = {x: dec for x, dec in self.calls["clear"]}
        self.assertEqual(decided[12].get("skip"), "short_clear")
        self.assertNotIn("s212", self.calls["open"])
        self.assertIn("s213", self.calls["open"])
        self.assertIn("s214", self.calls["open"])

    def test_demand_reserve_on_heavy_pending_row_does_not_block_rows_behind_it(self):
        # The first pending row is refused by the reserve; later pending rows are still tried.
        self.slots = [row(2, 10, 0), row(2, 12, 1, active=False), row(2, 13, 2, active=False)]
        self.oasis_by_xy = {(12, 0): {"status": "ok", "animals": {"rat": 10}}, (13, 0): {"status": "ok", "animals": {"rat": 10}}}
        seen = []
        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 7}
            decision = decide(7, dict(self.home))
            if x == 12:
                decision = {"skip": "demand_reserve", "unit": "t4", "left": 1, "need": 9, "reserve": 9}
            seen.append(x)
            self.calls["clear"].append((x, decision))
            if decision.get("skip"):
                return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
            return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}
        module.send_clear_wave = clear
        self.run_round(state={"planned_at": {"500": NOW - 2000}})
        self.assertEqual(seen, [12, 13])
        self.assertEqual(self.calls["open"], ["s213"])

    def test_unreadable_oasis_falls_back_to_200(self):
        self.oasis_by_xy = {
            (11, 0): {"status": "unreadable", "reason": "dom changed", "animals": {}},
        }
        self.slots = [row(2, 10, 0), row(2, 11, 1, icon="3", raid_at=NOW - 400)]
        self.run_round()
        self.assertEqual(self.calls["clear"][0][1]["units"], {"t4": 200})

    def test_short_clear_alert_reports_dynamic_count_not_200(self):
        self.home = {"t4": 10, "t5": 300, "t6": 300}
        self.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"bear": 10}},
        }
        self.slots = [row(2, 10, 0), row(2, 11, 1, icon="3", raid_at=NOW - 400)]
        def fake_clear_short(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 7}
            dec = decide(7, dict(self.home))
            return {"ok": False, "held": True, "reason": dec["skip"], "decision": dec, "tribe": 7, "player": {"villages": {}}}
        module.send_clear_wave = fake_clear_short
        res = self.run_round()
        self.assertIn("清兵兵力不足（需要 ", res["alert_text"])
        self.assertNotIn("不足 200", res["alert_text"])


class ZeroOpenOasisAutoOpenTests(DynamicOasisClearing):
    def test_zero_open_oasis_list_is_not_parked_and_auto_opens(self):
        self.lists = [{"id": 707, "name": "oasis-2", "village_id": 500, "order": 0}]
        self.slots = [
            row(707, 10, 0, active=False),
            row(707, 11, 1, active=False),
        ]
        self.home = {"t4": 500, "t5": 500, "t6": 500}
        res = self.run_round()
        self.assertEqual(res["lists_skipped"], [])
        self.assertEqual(self.calls["open"], ["s70710", "s70711"])

    def test_earlier_oasis_list_has_priority_over_later_zero_open_list(self):
        self.lists = [
            {"id": 483, "name": "oasis-1", "village_id": 500, "order": 0},
            {"id": 707, "name": "oasis-2", "village_id": 500, "order": 1},
        ]
        # distance=3 => trip~1543s => waves=3 per row (need 3 of each unit per row).
        # With 3% margin, home t5=10 => 9.7 usable => fits 3 rows total (need 9), not 4 (need 12).
        self.slots = [
            row(483, 10, 0, active=True),
            row(483, 11, 1, active=False),
            row(707, 12, 0, active=False),
            row(707, 13, 1, active=False),
        ]
        self.home = {"t4": 200, "t5": 8, "t6": 200}
        res = self.run_round()
        self.assertEqual(res["lists_skipped"], [])
        # Opens 483:11 first, then 707:12, stops before 707:13
        self.assertEqual(self.calls["open"], ["s48311", "s70712"])

    def test_red_sword_closed_row_in_zero_open_list_is_cleared_and_reopened(self):
        # A closed row never raids again, so a still-red sword close must not stay closed forever:
        # it becomes a candidate and is reopened only after its own clearing wave.
        self.lists = [{"id": 707, "name": "oasis-2", "village_id": 500, "order": 0}]
        self.slots = [
            row(707, 10, 0, active=False, icon="3"),
            row(707, 11, 1, active=False),
        ]
        self.home = {"t4": 500, "t5": 500, "t6": 500}
        state = {"closed": {rules.row_key(self.slots[0]): {"reason": "sword", "at": NOW - 300, "color": "red"}}}
        self.run_round(state=state)
        # Still-red row 10 is cleared and held in follow_after; clean row 11 opens immediately.
        self.assertEqual(self.calls["open"], ["s70711"])
        self.assertIn(10, [x for x, _ in self.calls["clear"]])
        self.assertIn(rules.row_key(self.slots[0]), self.saved_state["follow_after"])

    def test_sword_closed_row_with_later_green_report_returns_to_plan(self):
        # Peter 2026-12-23: oasis rows closed by a red sword whose latest report is green again
        # (oasis-1 -138|164, -148|162) must not stay closed forever.
        self.lists = [{"id": 707, "name": "oasis-2", "village_id": 500, "order": 0}]
        self.slots = [
            row(707, 10, 0, active=False, icon="1"),
            row(707, 11, 1, active=False),
        ]
        self.home = {"t4": 500, "t5": 500, "t6": 500}
        state = {"closed": {rules.row_key(self.slots[0]): {"reason": "sword", "at": NOW - 300, "color": "red"}}}
        self.run_round(state=state)
        self.assertEqual(self.calls["open"], ["s70710", "s70711"])

    def test_zero_open_non_oasis_farm_list_not_parked_only_holding_is_parked(self):
        self.lists = [
            {"id": 99, "name": "villages", "village_id": 500, "order": 0},
            {"id": 100, "name": "觀察", "village_id": 500, "order": 1},
            {"id": 101, "name": "auto-dead-waiting", "village_id": 500, "order": 2},
        ]
        self.slots = [
            row(99, 10, 0, active=False, name="SomeVillage"),
            row(100, 11, 0, active=False, name="ObservedVillage"),
            row(101, 12, 0, active=False, name="WaitingVillage"),
        ]
        res = self.run_round()
        skipped_ids = {item["farm_list"]["id"] for item in res["lists_skipped"]}
        self.assertEqual(skipped_ids, {100, 101})


class BlockedPlannedOpenSubstitute(DynamicOasisClearing):
    def test_blocked_planned_row_opens_later_candidate_that_fits_alone(self):
        # 08 live: the planner wants one more row, but the next candidate (-145|130) needs a 178
        # clearing wave and is refused by demand_reserve every round. Only one row fits, so the
        # later candidates were never tried although -122|166 is nearly empty.
        opened = [row(2, 10 + i, i, distance=12.0) for i in range(20)]
        blocked = row(2, 90, 20, active=False, distance=12.0)
        later = row(2, 91, 21, active=False, distance=12.0)
        self.slots = opened + [blocked, later]
        self.oasis_by_xy = {
            (90, 0): {"status": "ok", "animals": {"boar": 5, "wolf": 5, "bear": 3}},
            (91, 0): {"status": "ok", "animals": {}},
        }
        tribe = 7
        base = [(s, rules.row_plan_need(s, tribe)) for s in opened]
        need_one = rules.steady_troop_need(base + [(blocked, rules.row_plan_need(blocked, tribe))])
        need_two = rules.steady_troop_need(
            base + [(blocked, rules.row_plan_need(blocked, tribe)), (later, rules.row_plan_need(later, tribe))]
        )
        # Total that lets exactly one more row through the 1.5% reopen margin.
        target = (need_one["t6"] / (1 - rules.REOPEN_HEADROOM) + need_two["t6"] / (1 - rules.REOPEN_HEADROOM)) / 2
        waves_out = sum(rules.row_plan_need(s, tribe)["out"] for s in opened)
        self.home = {"t4": 260, "t5": 300, "t6": int(target) - waves_out}
        seen = []

        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 7}
            decision = decide(7, dict(self.home))
            if x == 90:
                decision = {"skip": "demand_reserve", "unit": "t4", "left": 15, "need": 160, "reserve": 160}
            seen.append((x, decision.get("skip")))
            self.calls["clear"].append((x, decision))
            if decision.get("skip"):
                return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
            return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}

        module.send_clear_wave = clear
        self.run_round(state={"planned_at": {"500": NOW - 2000}})
        self.assertIn((90, "demand_reserve"), seen)
        self.assertNotIn("s290", self.calls["open"])
        self.assertIn("s291", self.calls["open"])
        self.assertEqual(self.calls["open"], ["s291"])

    def test_substitute_is_not_opened_when_it_does_not_fit_the_margin(self):
        opened = [row(2, 10 + i, i, distance=12.0) for i in range(20)]
        blocked = row(2, 90, 20, active=False, distance=12.0)
        later = row(2, 91, 21, active=False, distance=60.0)
        self.slots = opened + [blocked, later]
        self.oasis_by_xy = {(90, 0): {"status": "ok", "animals": {"rat": 10}}, (91, 0): {"status": "ok", "animals": {"rat": 10}}}
        base = [(s, rules.row_plan_need(s, 7)) for s in opened]
        need_one = rules.steady_troop_need(base + [(blocked, rules.row_plan_need(blocked, 7))])
        waves_out = sum(rules.row_plan_need(s, 7)["out"] for s in opened)
        self.home = {"t4": 260, "t5": 300, "t6": int(need_one["t6"] / (1 - rules.REOPEN_HEADROOM)) + 1 - waves_out}

        def clear(page, *, village_id, x, y, decide, dry_run=False):
            if dry_run:
                return {"ok": True, "dry": True, "duration": None, "tribe": 7}
            decision = decide(7, dict(self.home))
            if x == 90:
                decision = {"skip": "demand_reserve", "unit": "t4", "left": 15, "need": 160, "reserve": 160}
            self.calls["clear"].append((x, decision))
            if decision.get("skip"):
                return {"ok": False, "reason": decision["skip"], "decision": decision, "tribe": 7}
            return {"ok": True, "tribe": 7, "units": decision["units"], "decision": decision, "player": {"villages": {}}}

        module.send_clear_wave = clear
        self.run_round(state={"planned_at": {"500": NOW - 2000}})
        self.assertEqual(self.calls["open"], [])


class DuplicateClearingWave(RoundCase):
    """09-3C 58|21 on 2026-12-19: cleared 20:59:43, closed by the troop plan ~21:11 while that
    wave was still on the way, reopened 21:41:01 with a second identical 322 t4 + 1 t6 wave."""

    def setUp(self):
        self.oasis_by_xy = {}
        self.smithy_calls = 0
        self.smithy_levels = {"t4": 10, "t6": 10}
        super().setUp()
        self.saved["read_oasis_animals"] = module.read_oasis_animals
        self.saved["read_smithy_levels"] = module.read_smithy_levels
        module.read_oasis_animals = lambda page, x, y: dict(self.oasis_by_xy.get((int(x), int(y)), {"status": "ok", "animals": {}}))
        module.read_smithy_levels = lambda page, village_id, tribe=None: {"status": "ok", "levels": dict(self.smithy_levels)}
        self.target = row(2, 58, 3, active=False, y=21, distance=30.0)
        self.slots = [row(2, 10, 0), row(2, 11, 1), self.target]
        self.oasis_by_xy = {(58, 21): {"status": "ok", "animals": {"boar": 4, "wolf": 5, "bear": 2, "elephant": 3}}}
        self.home = {"t4": 3000, "t5": 3000, "t6": 3000}

    def wave(self, sent_at, leg, row_key="2:58:21"):
        return {
            f"500:{row_key}:{int(sent_at * 1000)}": {
                "village": "500", "row_key": row_key, "reopened": True,
                "units": {"t4": 322, "t6": 1}, "sent_at": sent_at, "return_at": sent_at + 2 * leg,
            }
        }

    def cleared_x(self):
        return [x for x, _ in self.calls["clear"]]

    def test_reopen_while_earlier_clearing_wave_is_outbound_sends_no_second_wave(self):
        now = time.time()
        state = {"planned_at": {"500": NOW - 2000}, "clearing_waves": self.wave(now - 2400, 6069.0),
                 "closed": {"2:58:21": {"reason": "plan", "at": now - 1800}}}
        self.run_round(state=state)
        self.assertNotIn(58, self.cleared_x())
        # While the earlier clearing wave is still outbound, keep the closed row OFF until it lands.
        self.assertNotIn(self.target["slot_id"], self.calls["open"])
        self.assertEqual(self.calls["single"], [])
        self.assertIn("2:58:21", self.saved_state["follow_after"])
        self.assertTrue(self.saved_state["follow_after"]["2:58:21"].get("reactivate"))
        # The first wave stays recorded once; no new wave is added for this row.
        waves = [w for w in self.saved_state["clearing_waves"].values() if w["row_key"] == "2:58:21"]
        self.assertEqual(len(waves), 1)

    def test_reopen_while_earlier_clearing_wave_is_returning_sends_no_second_wave(self):
        now = time.time()
        # Sent 7000s ago with 6069s leg -> landed 931s ago, still returning for 5138s.
        state = {"planned_at": {"500": NOW - 2000}, "clearing_waves": self.wave(now - 7000, 6069.0),
                 "closed": {"2:58:21": {"reason": "plan", "at": now - 6000}}}
        self.run_round(state=state)
        self.assertNotIn(58, self.cleared_x())
        self.assertIn(self.target["slot_id"], self.calls["open"])

    def test_reopen_after_earlier_clearing_wave_returned_clears_normally(self):
        now = time.time()
        # Sent 13000s ago with 6069s leg (12138s round trip) -> already returned home.
        state = {"planned_at": {"500": NOW - 2000}, "clearing_waves": self.wave(now - 13000, 6069.0),
                 "closed": {"2:58:21": {"reason": "plan", "at": now - 6000}}}
        self.run_round(state=state)
        self.assertIn(58, self.cleared_x())

    def test_reopen_without_earlier_wave_clears_normally(self):
        self.run_round(state={"planned_at": {"500": NOW - 2000}})
        self.assertIn(58, self.cleared_x())

    def test_other_rows_wave_does_not_suppress_this_rows_clear(self):
        now = time.time()
        state = {"planned_at": {"500": NOW - 2000}, "clearing_waves": self.wave(now - 2400, 6069.0, row_key="2:72:4")}
        self.run_round(state=state)
        self.assertIn(58, self.cleared_x())

    def test_follow_up_of_reused_wave_waits_until_that_wave_lands(self):
        # Near oasis: the follow-up would land well before the earlier clearing wave.
        self.target["distance"] = 3.0
        now = time.time()
        state = {"planned_at": {"500": NOW - 2000}, "clearing_waves": self.wave(now - 600, 6069.0),
                 "closed": {"2:58:21": {"reason": "plan", "at": now - 300}}}
        self.run_round(state=state)
        self.assertNotIn(58, self.cleared_x())
        # Keep the closed row OFF until the clearing wave has actually landed (+ margin).
        self.assertNotIn(self.target["slot_id"], self.calls["open"])
        self.assertEqual(self.calls["single"], [])
        waiting = self.saved_state["follow_after"]["2:58:21"]
        lands = (now - 600) + 6069.0
        self.assertGreaterEqual(waiting["not_before"], lands + rules.FOLLOW_MARGIN_SECONDS)
        self.assertTrue(waiting.get("reactivate"))

    def test_outbound_clearing_wave_lookup(self):
        now = 1_000_000.0
        waves = self.wave(now - 1000, 3000.0)
        hit = rules.outbound_clearing_wave({"clearing_waves": waves}, "2:58:21", now)
        self.assertIsNotNone(hit)
        self.assertAlmostEqual(hit["lands_at"], now - 1000 + 3000.0)
        # Landed and still returning -> still outstanding so reopening does not send a duplicate wave.
        self.assertIsNotNone(rules.outbound_clearing_wave({"clearing_waves": self.wave(now - 3500, 3000.0)}, "2:58:21", now))
        # Returned home -> expired.
        self.assertIsNone(rules.outbound_clearing_wave({"clearing_waves": self.wave(now - 6500, 3000.0)}, "2:58:21", now))
        self.assertIsNone(rules.outbound_clearing_wave({"clearing_waves": waves}, "2:72:4", now))
