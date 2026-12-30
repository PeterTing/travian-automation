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


class SafeOasisPlanning(unittest.TestCase):
    def setUp(self):
        self.active = row(2, 10, 0, distance=4)
        self.near = row(2, 11, 1, active=False, distance=5, troops={"t4": 3, "t5": 3, "t6": 3})
        self.single = row(2, 12, 2, active=False, distance=6, troops={"t4": 4})
        self.safe = row(2, 13, 3, active=False, distance=7)
        base = need([self.active, self.safe])
        self.budget = {
            "t4": 5000,
            "t5": base["t5"] + 3,
            "t6": base["t6"] + 3,
        }

    def plan(self, rows, **kw):
        return rules.plan_village(rows, 7, {}, total_owned=self.budget, **kw)

    def test_unaffordable_candidate_does_not_block_later_different_unit(self):
        rows = [self.active, self.near, self.single]
        p = self.plan(rows)
        self.assertEqual(p["close"], [])
        self.assertIn(self.active, p["keep"])
        self.assertEqual(p["open"], [self.single])
        for u, n in p["used"].items():
            self.assertLessEqual(n, self.budget[u])

    def test_verified_safe_row_gets_capacity_before_clearing(self):
        near = row(2, 11, 1, active=False, distance=5, troops={"t4": 1, "t5": 1, "t6": 1})
        far = self.safe
        self.budget.update({u: max(need([self.active])[u], need([self.active, far])[u]) + 2 for u in ("t5", "t6")})
        rows = [self.active, near, far]
        first = self.plan(rows)
        self.assertEqual(first["open"][0], near)
        p = self.plan(rows, priority_open={rules.row_key(far)})
        self.assertEqual(p["open"], [far])
        self.assertIn(self.active, p["keep"])

    def test_safe_row_can_propose_equivalent_surplus_cavalry(self):
        rows = [self.active, self.near, self.single]
        options = rules.alternative_oasis_troops(self.near, 7, rows, self.budget)
        self.assertEqual(options[0].keys(), {"t4"})
        before = copy.deepcopy(self.near)
        p = self.plan(
            rows,
            priority_open={rules.row_key(self.near), rules.row_key(self.single)},
            alternative_troops={rules.row_key(self.near): options},
        )
        self.assertEqual(p["rewrites"], {rules.row_key(self.near): options[0]})
        self.assertEqual(set(rules.row_key(s) for s in p["open"]),
                         {rules.row_key(self.near), rules.row_key(self.single)})
        self.assertEqual(self.near, before)
        for u, n in p["used"].items():
            self.assertLessEqual(n, self.budget[u])

    def test_no_opening_when_existing_rows_must_close(self):
        far = row(2, 14, 4, distance=9)
        self.budget = dict(need([self.active]))
        self.budget["t4"] = 1
        p = self.plan([self.active, far, self.single], priority_open={rules.row_key(self.single)})
        self.assertTrue(p["close"])
        self.assertEqual(p["open"], [])


class SafeOasisRound(unittest.TestCase):
    def run_case(self, *, write_ok=True, startup=False):
        c = farm_tests.RoundCase("run")
        active = row(2, 10, 0, distance=4)
        near = row(2, 11, 1, active=False, distance=5)
        safe = row(2, 12, 2, active=False, distance=6)
        safe2 = row(2, 13, 3, active=False, distance=7)
        single = row(2, 14, 4, active=False, distance=8, troops={"t4": 4})
        c.slots = [active, near, safe, safe2, single]
        c.home = {"t4": 5000, "t5": 1, "t6": 1}
        from travian.modules import troop_snapshot

        base = need([active, safe])
        total = {"t4": 5000, "t5": base["t5"] + 2, "t6": base["t6"] + 2}
        c.troop_snapshot_override = troop_snapshot.TroopSnapshot(
            total={500: total}, home={500: {"t4": 5000, "t5": 1, "t6": 1}}, tribes={500: 7}
        )
        c.setUp()
        self.addCleanup(c.tearDown)
        state = {
            "planned_at": {"500": NOW - 2000},
            "closed": {rules.row_key(s): {"reason": "plan", "at": NOW - 3000} for s in c.slots[1:]},
        }
        data = {
            11: {"status": "ok", "animals": {"rat": 20}},
            12: {"status": "ok", "animals": {}},
            13: {"status": "ok", "animals": {}},
            14: {"status": "ok", "animals": {}},
        }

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

        with contextlib.redirect_stdout(output), \
             mock.patch("travian.modules.oasis_cache.OasisCache", Cache), \
             mock.patch.object(ledger, "build_ledgers", side_effect=build), \
             mock.patch.object(ledger, "save_allocations"), \
             mock.patch("travian.modules.manual_farm_optimizer._edit_manual_slot_troops_ui", side_effect=edit), \
             mock.patch("travian.modules.target_admission.write_decision", return_value=mock.Mock(blocked=False)):
            module.start_due_farm_lists(
                FakePage(), last_sent={},
                patrol={"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}},
                rules=json.loads(json.dumps(state)), now=NOW, lane=c.lane,
                separate_jobs=True, startup=startup,
            )
        return c, events, output.getvalue()

    def test_safe_closed_rows_reopen_and_conversion_precedes_activation(self):
        for startup in (False, True):
            with self.subTest(startup=startup):
                c, events, log = self.run_case(startup=startup)
                self.assertNotIn("s210", c.calls["close"], log)
                # Peter 16:48: closed oasis rows are queued for a clearing wave, not opened directly.
                queued = c.saved_state.get("clear_queue") or {}
                self.assertTrue(queued, log)
                for slot in ("s212", "s213", "s214"):
                    self.assertNotIn(slot, c.calls["open"], log)
                self.assertNotIn("s211", c.calls["open"], log)
                writes = [e for e in events if e[0] == "write"]
                self.assertEqual(len(writes), 1, log)
                self.assertEqual(writes[0][2], {"t4": 4})
                self.assertEqual(writes[0][2], {"t4": 4})

    def test_failed_conversion_leaves_that_row_closed(self):
        c, events, log = self.run_case(write_ok=False)
        writes = [e for e in events if e[0] == "write"]
        self.assertEqual(len(writes), 1, log)
        self.assertNotIn(writes[0][1], c.calls["open"], log)
        self.assertNotIn("s210", c.calls["close"], log)
