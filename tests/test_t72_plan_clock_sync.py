"""Regression tests for T-72: village_plan must pair live home troops with fresh send-lane clocks."""

import unittest
from unittest.mock import patch

import tests  # noqa: F401  # in-memory store
from travian import store
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from travian.modules import farm_send as send_mod
from travian.modules.farm_send import SendLane

NOW = 1_798_283_588.0


def _make_save_stub(saved_state):
    from travian.modules import farm_list as module
    def save(state, *, force=False):
        batch = module._rule_batches.get(module._execution_id())
        if not force and batch is not None and batch["state"] is state:
            batch["dirty"] = True
            return
        module._save_rules_now(state)
        if batch is not None and batch["state"] is state:
            batch["dirty"] = False
    return save


class FakePage:
    url = "https://example.test/building?id=16&tt=99"

    def screenshot(self, **kwargs):
        return None

    def wait_for_timeout(self, ms):
        return None


def _oasis_row(list_id, x, order, *, active=True, distance=100.0, troops=None):
    return {
        "list_id": list_id,
        "village_id": 18818,
        "slot_id": f"s{list_id}_{x}",
        "x": x,
        "y": 0,
        "order": order,
        "active": active,
        "active_state": "on" if active else "off",
        "icon": "1",
        "raid_class": "",
        "target_name": "",
        "troops": troops or {"t4": 1, "t5": 1, "t6": 1},
        "distance": distance,
        "raid_at": str(int(NOW - 600)),
    }


class TestRefreshClocksFromStore(unittest.TestCase):
    def test_merges_new_send_lane_stamps_without_dropping_existing(self):
        store.update(
            lambda data: data.setdefault("automations", {}).setdefault("farm_list", {}).update(
                {
                    "rules": {
                        "row_sent": {"2:10:0": NOW},
                        "row_target": {"2:10:0": NOW + 615},
                        "row_sends": {"2:10:0": [NOW - 1200, NOW - 600, NOW]},
                        "meta": {"sends_tracked_since": NOW - 5000},
                    }
                }
            )
        )
        state = rules.normalize_rules(
            {
                "row_sent": {"2:10:0": NOW - 600},
                "row_target": {"2:10:0": NOW},
                "row_sends": {"2:10:0": [NOW - 1800, NOW - 1200, NOW - 600]},
                "meta": {"sends_tracked_since": NOW - 4000},
            }
        )
        module._refresh_clocks_from_store(state)
        self.assertEqual(state["row_sent"]["2:10:0"], NOW)
        self.assertEqual(state["row_target"]["2:10:0"], NOW + 615)
        self.assertEqual(state["row_sends"]["2:10:0"], [NOW - 1800, NOW - 1200, NOW - 600, NOW])
        self.assertEqual(state["meta"]["sends_tracked_since"], NOW - 5000)


class TestVillagePlanClockSync(unittest.TestCase):
    def test_mid_round_send_does_not_cause_phantom_total_dip_or_false_close(self):
        rows = [_oasis_row(2, i, i, active=True, distance=50.0) for i in range(1, 13)]
        trip = rules.round_trip_seconds(50.0, 7, {"t4": 1, "t5": 1, "t6": 1}, 1.0, 2.0, 20)
        assert trip is not None
        step = 616.0
        pre_sends = {}
        post_sends = {}
        for r in rows:
            k = rules.row_key(r)
            stamps = []
            t = NOW - 600.0
            while t > NOW - trip:
                stamps.append(t)
                t -= step
            stamps.sort()
            pre_sends[k] = stamps
            post_sends[k] = stamps + [NOW]

        plans = [(r, rules.row_plan_need(r, 7, step, 1.0, 2.0, 20)) for r in rows]
        exact_need = rules.steady_troop_need(plans, gap=step)["t6"]
        in_flight_after_send = sum(len([t for t in post_sends[rules.row_key(r)] if NOW - trip < t <= NOW]) for r in rows)
        total_owned = exact_need + 2
        home_after_send = total_owned - in_flight_after_send
        self.assertGreaterEqual(home_after_send, 0)
        self.assertLess(home_after_send + (in_flight_after_send - 12), exact_need)

        store.update(
            lambda data: data.setdefault("automations", {}).setdefault("farm_list", {}).update(
                {
                    "rules": {
                        "row_sent": {rules.row_key(r): NOW for r in rows},
                        "row_target": {rules.row_key(r): NOW + 616 for r in rows},
                        "row_sends": post_sends,
                        "meta": {"sends_tracked_since": NOW - 5 * 3600},
                    }
                }
            )
        )

        closed = []
        saved_state = {}
        lane = SendLane()
        lane.running = True
        lane.beat()
        lists = [{"id": 2, "name": "oasis-iron-brick", "village_id": 18818, "village": "09-3C"}]
        patches = {
            "open_farm_lists": lambda page, fresh=False: None,
            "list_farm_lists": lambda page: [dict(item) for item in lists],
            "read_player": lambda page: {"villages": {"18818": {"name": "09-3C", "tribe": 7}}, "account": 6},
            "red_sword_slots": lambda page: [dict(item) for item in rows],
            "read_ownership_notice": lambda page: "",
            "learn_village": lambda page, village_id: {"tribe": 7, "player": {"villages": {}}},
            "_home_troops": lambda page: {"t4": home_after_send + 50, "t5": home_after_send, "t6": home_after_send},
            "deactivate_slot": lambda page, lid, sid: closed.append(sid) or "closed",
            "activate_slot": lambda page, lid, sid: "opened",
            "send_clear_wave": lambda *a, **kw: {"ok": False},
            "send_rows": lambda *a, **kw: {"ok": True, "arrivals": []},
            "send_round": lambda *a, **kw: 60.0,
            "_save_rules_now": lambda state: saved_state.update(rules.normalize_rules(state)),
            "_save_rules": _make_save_stub(saved_state),
            "_save_patrol": lambda patrol: None,
            "_world_speed": lambda: 1.0,
        }
        from travian.modules import troop_snapshot as _ts_mod
        orig = {k: getattr(module, k) for k in patches}
        orig_snap = _ts_mod.fetch_troop_snapshot
        _ts_mod.fetch_troop_snapshot = lambda page, **kw: _ts_mod.TroopSnapshot(
            total={18818: {"t4": total_owned + 50, "t5": total_owned, "t6": total_owned}},
            home={18818: {"t4": home_after_send + 50, "t5": home_after_send, "t6": home_after_send}},
            tribes={18818: 7},
        )
        try:
            for k, v in patches.items():
                setattr(module, k, v)
            stale_rules = {
                "row_sent": {rules.row_key(r): NOW - 600 for r in rows},
                "row_sends": pre_sends,
                "meta": {"sends_tracked_since": NOW - 5 * 3600},
                "speed": {"18818": {"factor": 2.0, "factor_at": NOW - 60, "ts": 20, "ts_at": NOW - 60}},
                "planned_at": {"18818": NOW - 3600},
            }
            module.start_due_farm_lists(FakePage(), rules=stale_rules, now=NOW, lane=lane)
        finally:
            _ts_mod.fetch_troop_snapshot = orig_snap
            for k, v in orig.items():
                setattr(module, k, v)

        # Peter 16:53: active oasis rows that home troops cannot cover for the next Start all are closed.
        self.assertTrue(closed, "coverage closes oasis rows home troops cannot send together")
        self.assertEqual(saved_state["plan_total"]["18818"]["t6"], total_owned)


class TestSpeedProbeRefreshesHomeAndClocks(unittest.TestCase):
    def test_rereads_home_and_clocks_when_speed_probe_runs(self):
        rows = [_oasis_row(2, i, i, active=True, distance=50.0) for i in range(1, 13)]
        rows[0]["distance"] = 5.0
        step = 616.0
        pre_sends, post_sends = {}, {}
        for r in rows:
            trip = rules.round_trip_seconds(r["distance"], 7, {"t4": 1, "t5": 1, "t6": 1}, 1.0, 2.0, 20)
            assert trip is not None
            k = rules.row_key(r)
            stamps = []
            t = NOW - 600.0
            while t > NOW - trip:
                stamps.append(t)
                t -= step
            stamps.sort()
            pre_sends[k] = stamps
            post_sends[k] = stamps + [NOW]

        plans = [(r, rules.row_plan_need(r, 7, step, 1.0, 2.0, 20)) for r in rows]
        exact_need = rules.steady_troop_need(plans, gap=step)["t6"]
        in_flight_after = sum(
            len([t for t in post_sends[rules.row_key(r)] if NOW - p["trip"] < t <= NOW])
            for r, p in plans
        )
        total_owned = exact_need + 2
        home_before = total_owned - (in_flight_after - 12)
        home_after = total_owned - in_flight_after

        learn_calls = {"n": 0}
        closed = []
        saved_state = {}
        lane = SendLane()
        lane.running = True
        lane.beat()
        lists = [{"id": 2, "name": "oasis-iron-brick", "village_id": 18818, "village": "09-3C"}]

        def fake_learn(page, village_id):
            learn_calls["n"] += 1
            return {"tribe": 7, "player": {"villages": {}}}

        def fake_home(page):
            val = home_before if learn_calls["n"] == 1 else home_after
            return {"t4": val + 50, "t5": val, "t6": val}

        def fake_probe_send(*args, **kwargs):
            store.update(
                lambda data: data.setdefault("automations", {}).setdefault("farm_list", {}).update(
                    {
                        "rules": {
                            "row_sent": {rules.row_key(r): NOW for r in rows},
                            "row_target": {rules.row_key(r): NOW + 616 for r in rows},
                            "row_sends": post_sends,
                            "meta": {"sends_tracked_since": NOW - 5 * 3600},
                        }
                    }
                )
            )
            return {"ok": True, "duration": rules.one_way_seconds(5.0, 16, 1.0, 2.0, 0)}

        store.update(
            lambda data: data.setdefault("automations", {}).setdefault("farm_list", {}).update(
                {
                    "rules": {
                        "row_sent": {rules.row_key(r): NOW - 600 for r in rows},
                        "row_sends": pre_sends,
                        "meta": {"sends_tracked_since": NOW - 5 * 3600},
                    }
                }
            )
        )

        patches = {
            "open_farm_lists": lambda page, fresh=False: None,
            "list_farm_lists": lambda page: [dict(item) for item in lists],
            "read_player": lambda page: {"villages": {"18818": {"name": "09-3C", "tribe": 7}}, "account": 6},
            "red_sword_slots": lambda page: [dict(item) for item in rows],
            "read_ownership_notice": lambda page: "",
            "learn_village": fake_learn,
            "_home_troops": fake_home,
            "list_buildings": lambda page: [{"gid": 14, "level": 20}],
            "deactivate_slot": lambda page, lid, sid: closed.append(sid) or "closed",
            "activate_slot": lambda page, lid, sid: "opened",
            "send_clear_wave": fake_probe_send,
            "send_round": lambda *a, **kw: 60.0,
            "_save_rules_now": lambda state: saved_state.update(rules.normalize_rules(state)),
            "_save_rules": _make_save_stub(saved_state),
            "_save_patrol": lambda patrol: None,
            "_world_speed": lambda: 1.0,
        }
        from travian.modules import troop_snapshot as _ts_mod
        orig = {k: getattr(module, k) for k in patches}
        orig_snap = _ts_mod.fetch_troop_snapshot
        _ts_mod.fetch_troop_snapshot = lambda page, **kw: _ts_mod.TroopSnapshot(
            total={18818: {"t4": total_owned + 50, "t5": total_owned, "t6": total_owned}},
            home={18818: fake_home(page)},
            tribes={18818: 7},
        )
        try:
            for k, v in patches.items():
                setattr(module, k, v)
            stale_rules = {
                "row_sent": {rules.row_key(r): NOW - 600 for r in rows},
                "row_sends": pre_sends,
                "meta": {"sends_tracked_since": NOW - 5 * 3600},
                "speed": {"18818": {"ts": 20, "ts_at": NOW - 60}},
                "planned_at": {"18818": NOW - 3600},
            }
            module.start_due_farm_lists(FakePage(), rules=stale_rules, now=NOW, lane=lane)
        finally:
            _ts_mod.fetch_troop_snapshot = orig_snap
            for k, v in orig.items():
                setattr(module, k, v)
        # Peter 16:53: rows home troops cannot send on the next Start all are closed by coverage.
        self.assertTrue(closed)
        self.assertEqual(saved_state["plan_total"]["18818"]["t6"], total_owned)


class TestFarmSendEndSendAfterPersist(unittest.TestCase):
    def test_end_send_fires_after_save_send_state(self):
        events = []

        class TrackingLane(SendLane):
            def begin_send(self):
                events.append("begin_send")
                super().begin_send()

            def end_send(self):
                events.append(f"end_send:seq={self.send_seq + 1}")
                super().end_send()

        lane = TrackingLane()
        lane.running = True
        lane.beat()
        slot = _oasis_row(2, 10, 0, active=True, distance=5.0)
        lists = [{"id": 2, "name": "oasis-iron-brick", "village_id": 18818, "village": "09-3C"}]
        store.update(
            lambda data: data.setdefault("automations", {}).setdefault("farm_list", {}).update(
                {
                    "rules": {
                        "row_sent": {rules.row_key(slot): NOW - 700},
                        "row_target": {rules.row_key(slot): NOW - 50},
                        "row_sends": {rules.row_key(slot): [NOW - 700]},
                        "meta": {"sends_tracked_since": NOW - 3600},
                    },
                    "last_sent": {},
                    "send_notes": {},
                }
            )
        )

        def fake_save(*args, **kwargs):
            events.append("save_send_state")

        with (
            patch.object(send_mod, "save_send_state", side_effect=fake_save),
            patch.object(send_mod, "send_rows", return_value={"ok": True, "raids_sent": 1, "arrivals": []}),
            patch.object(module, "open_farm_lists", lambda page, fresh=False: None),
            patch.object(module, "list_farm_lists", lambda page: lists),
            patch("travian.modules.patrol.red_sword_slots", lambda page: [dict(slot)]),
            patch.object(module, "fill_missing_rows", lambda page, lists_, slots: slots),
        ):
            send_mod.send_round(FakePage(), lane, notify=lambda _: None, clock=lambda: NOW)

        self.assertIn("begin_send", events)
        b_idx = events.index("begin_send")
        s_idx = events.index("save_send_state", b_idx)
        e_idx = next(i for i, ev in enumerate(events) if i > b_idx and ev.startswith("end_send:"))
        self.assertLess(s_idx, e_idx, f"save_send_state must run before end_send: {events}")
        self.assertEqual(lane.send_seq, 1)


if __name__ == "__main__":
    unittest.main()
