import contextlib
import copy
import io
import json
import unittest
from unittest import mock

import tests  # noqa: F401
from tests import test_farm_round as farm_tests
from tests.test_farm_round import FakePage, NOW, row
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules


def need(rows):
    return rules.steady_troop_need([(r, rules.row_plan_need(r, 7)) for r in rows])


class ClearingAllocationRound(unittest.TestCase):
    def run_case(self, *, write_ok=True, startup=False, transit=False, small=False):
        c = farm_tests.RoundCase("run")
        active = row(2, 10, 0, distance=4)
        far = row(2, 14, 2, active=False, distance=8, troops={"t4": 4})
        near = row(2, 11, 0, active=False, distance=5, troops={"t4": 3, "t5": 3, "t6": 3})
        mid = row(2, 12, 1, active=False, distance=6, troops={"t4": 3, "t5": 3, "t6": 3})
        c.slots = [active, far, near, mid]
        c.home = {"t4": 5000, "t5": 1000, "t6": 1000}
        from travian.modules import troop_snapshot

        base = need([active])
        total = {"t4": 80 if small else 5000, "t5": base["t5"] + 2, "t6": base["t6"] + 2}
        if small:
            total["t4"] = base["t4"] + 3
        c.troop_snapshot_override = troop_snapshot.TroopSnapshot(
            total={500: total}, home={500: {"t4": 5000, "t5": 1, "t6": 1}}, tribes={500: 7}
        )
        c.setUp()
        self.addCleanup(c.tearDown)
        state = {
            "planned_at": {"500": NOW - 2000},
            "closed": {rules.row_key(s): {"reason": "plan", "at": NOW - 3000} for s in c.slots[1:]},
        }
        data = {x: {"status": "ok", "animals": {"rat": 2}} for x in (11, 12, 14)}

        class Cache:
            enabled = True
            navigated = False

            @staticmethod
            def _supports_batch(page):
                return True

            def __init__(self, *args, **kwargs):
                self.stats = {"fallback": 0}
                self.by_slot = {s["slot_id"]: s for s in args[1]}

            def prefetch(self, coords):
                pass

            def peek(self, x, y):
                return copy.deepcopy(data[x])

            def read(self, page, x, y):
                return copy.deepcopy(data[x])

            def summary(self):
                return ""

        events = []
        

        def edit(page, list_id, slot_id, *, unit, troops, troops_map):
            events.append(("write", slot_id, dict(troops_map)))
            return (True, "") if write_ok else (False, "failed")

        original_clear = c.fake_clear
        def cleared(page, *, village_id, x, y, decide, dry_run=False):
            slot = next(item for item in c.slots if item["x"] == x)
            if dry_run or x == 10:
                return original_clear(page, village_id=village_id, x=x, y=y, decide=decide, dry_run=dry_run)
            events.append(("clear", x, dict(slot["troops"])))
            if transit and not self.retry:
                c.calls["clear"].append((x, {"skip": "in_transit"}))
                return {"ok": False, "reason": "in_transit", "decision": {"skip": "in_transit"}, "player": {}}
            return original_clear(page, village_id=village_id, x=x, y=y, decide=decide, dry_run=dry_run)
        c.saved["send_clear_wave"] = module.send_clear_wave
        module.send_clear_wave = cleared

        original_open = c.fake_open

        def opened(page, list_id, slot_id):
            events.append(("open", slot_id))
            return original_open(page, list_id, slot_id)

        module.activate_slot = opened
        output = io.StringIO()
        ledger = __import__("travian.modules.troop_ledger", fromlist=["VillageLedger"])
        def build(*args, **kwargs):
            return {500: ledger.VillageLedger(
                500, total=dict(total), home=dict(c.home),
                oasis_budget=dict(total), non_oasis_budget={u: 0 for u in total},
            )}

        self.queued = {}
        self.retry = False

        def make_ledgers():
            return build()

        with contextlib.redirect_stdout(output), \
             mock.patch("travian.modules.oasis_cache.OasisCache", Cache), \
             mock.patch.object(ledger, "build_ledgers", side_effect=build), \
             mock.patch.object(ledger, "save_allocations"), \
             mock.patch.object(ledger, "load_ledgers", side_effect=make_ledgers), \
             mock.patch.object(ledger, "load_snapshot", return_value=c.troop_snapshot_override), \
             mock.patch("travian.modules.manual_farm_optimizer._edit_manual_slot_troops_ui", side_effect=edit), \
             mock.patch("travian.modules.target_admission.write_decision", return_value=mock.Mock(blocked=False)), \
             mock.patch.object(module, "read_smithy_levels", return_value={"status": "ok", "levels": {"t4": 10, "t6": 10}}):
            kw = dict(last_sent={}, patrol={"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}},
                      now=NOW, lane=c.lane, separate_jobs=True)
            module.start_due_farm_lists(FakePage(), rules=json.loads(json.dumps(state)), startup=startup, **kw)
            self.queued = copy.deepcopy(c.saved_state.get("clear_queue") or {})
            self.initial_events = list(events)
            module.start_due_farm_lists(FakePage(), rules=json.loads(json.dumps(c.saved_state)), job="clear", **kw)
            if transit:
                self.after_transit = copy.deepcopy(c.saved_state.get("clear_queue") or {})
                self.retry = True
                module.start_due_farm_lists(FakePage(), rules=json.loads(json.dumps(c.saved_state)), job="clear", **kw)
        return c, events, output.getvalue()


    def test_mixed_green_rows_with_animals_clear_nearest_first_after_conversion(self):
        for startup in (False, True):
            with self.subTest(startup=startup):
                c, events, log = self.run_case(startup=startup)
                self.assertEqual(set(self.queued), {"2:11:0", "2:12:0", "2:14:0"}, log)
                self.assertEqual(self.queued["2:11:0"]["conversion"]["troops"]["t4"] > 0, True)
                self.assertEqual(self.initial_events, [], log)
                clears = [e for e in events if e[0] == "clear"]
                self.assertEqual([e[1] for e in clears], [11, 12, 14], log)
                for x, sid in ((11, "s211"), (12, "s212")):
                    w = next(i for i, e in enumerate(events) if e[0] == "write" and e[1] == sid)
                    cl = next(i for i, e in enumerate(events) if e[0] == "clear" and e[1] == x)
                    self.assertLess(w, cl, log)
                    self.assertEqual(events[w][2], {"t4": 11})
                    self.assertIn(f"farm_troops={{'t4': 11}}", log)
                self.assertNotIn("s210", c.calls["close"], log)
                for sid in ("s211", "s212", "s214"):
                    x = sid[3:]
                    self.assertTrue(
                        sid in c.calls["open"] or f"2:{x}:0" in (c.saved_state.get("follow_after") or {}),
                        log,
                    )

    def test_failed_conversion_never_clears_or_opens(self):
        c, events, log = self.run_case(write_ok=False)
        self.assertEqual([e[1] for e in events if e[0] == "clear"], [14], log)
        for sid in ("s211", "s212"):
            self.assertNotIn(sid, c.calls["open"], log)
        self.assertIn("2:11:0", c.saved_state.get("clear_queue") or {}, log)

    def test_in_transit_clearing_remains_queued_and_retries(self):
        c, events, log = self.run_case(transit=True)
        self.assertEqual(set(self.after_transit), {"2:11:0", "2:12:0", "2:14:0"}, log)
        self.assertEqual(len([e for e in events if e[0] == "write"]), 2, log)
        self.assertEqual(c.saved_state.get("clear_queue") or {}, {}, log)

    def test_no_capacity_does_not_queue_or_convert(self):
        c, events, log = self.run_case(small=True)
        self.assertEqual(self.queued, {}, log)
        self.assertEqual([e for e in events if e[0] in ("write", "clear")], [], log)
        self.assertNotIn("s210", c.calls["close"], log)
