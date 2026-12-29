import contextlib
import io
import unittest
from unittest import mock

import tests  # noqa: F401
from tests import test_farm_round as farm_tests
from tests.test_farm_round import FakePage, NOW, row
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from travian.modules import troop_ledger as ledger


class PreserveOasisTests(unittest.TestCase):
    def test_closer_closed_row_does_not_evict_affordable_open_rows(self):
        near = row(2, 10, 0, active=False, distance=3)
        far = row(2, 11, 1, active=True, distance=10)
        need = rules.steady_troop_need([(far, rules.row_plan_need(far, 7))])
        plan = rules.plan_village([near, far], 7, {}, total_owned=dict(need))
        self.assertEqual(plan["close"], [])
        self.assertEqual(plan["keep"], [far])
        self.assertEqual(plan["open"], [])

        roomy = {u: n * 10 for u, n in need.items()}
        plan = rules.plan_village([near, far], 7, {}, total_owned=roomy)
        self.assertEqual(plan["close"], [])
        self.assertEqual(plan["open"], [near])

    def test_unaffordable_open_rows_still_close_from_the_end(self):
        near = row(2, 10, 0, active=True, distance=3)
        far = row(2, 11, 1, active=True, distance=10)
        need = rules.steady_troop_need([(near, rules.row_plan_need(near, 7))])
        plan = rules.plan_village([near, far], 7, {}, total_owned=dict(need))
        self.assertEqual(plan["keep"], [near])
        self.assertEqual(plan["close"], [far])


class PersistedTrimTests(unittest.TestCase):
    def setUp(self):
        c = farm_tests.RoundCase("run")
        c.slots = [
            row(2, 10, 0),
            row(1, 30, 0, name="dead village", troops={"t4": 20}, distance=30),
            row(1, 31, 1, name="dead village", troops={"t4": 20}, distance=40),
        ]
        c.setUp()
        self.c = c
        self.addCleanup(c.tearDown)
        self.writes = []

        def build(snapshot, lists, slots, kinds, state, **kwargs):
            led = ledger.VillageLedger(
                500, total={"t4": 100}, home={"t4": 100},
                non_oasis_budget={"t4": 10}, non_oasis_need={"t4": 100},
            )
            # The recalculation no longer lists these rows as trims.
            led.row_caps = {"1:30:0": {"t4": 10}, "1:31:0": {"t4": 10}}
            return {500: led}

        def edit(page, list_id, slot_id, *, unit, troops, troops_map=None, **kwargs):
            self.writes.append((str(slot_id), dict(troops_map or {unit: troops})))
            for s in c.slots:
                if s["slot_id"] == slot_id:
                    s["troops"] = dict(troops_map or {unit: troops})
            return True, ""

        for p in (
            mock.patch.object(ledger, "build_ledgers", side_effect=build),
            mock.patch("travian.modules.manual_farm_optimizer._edit_manual_slot_troops_ui", side_effect=edit),
        ):
            p.start()
            self.addCleanup(p.stop)

    def run_job(self, state, job):
        with contextlib.redirect_stdout(io.StringIO()):
            module.start_due_farm_lists(
                FakePage(), last_sent={},
                patrol={"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}},
                rules=state, now=NOW, lane=self.c.lane, separate_jobs=True, job=job,
            )

    def test_trim_job_applies_saved_reductions(self):
        self.run_job({"trim_queue": {
            "1:30:0": {"troops": {"t4": 10}, "attempts": 0},
            "1:31:0": {"troops": {"t4": 10}, "attempts": 0},
        }}, "trim")
        self.assertEqual(self.writes, [("s131", {"t4": 10}), ("s130", {"t4": 10})])
        self.assertEqual(self.c.saved_state.get("trim_queue"), {})

    def test_main_round_recovers_lost_reductions(self):
        with mock.patch.object(module, "TRIM_INITIAL_SECONDS", -1):
            self.run_job({}, None)
        done = {sid for sid, _ in self.writes}
        remaining = set(self.c.saved_state.get("trim_queue") or {})
        left = {"1:30:0", "1:31:0"} - ({"1:30:0"} if "s130" in done else set()) - ({"1:31:0"} if "s131" in done else set())
        self.assertEqual(remaining, left)
        self.run_job(dict(self.c.saved_state), "trim")
        self.assertEqual({sid for sid, _ in self.writes}, {"s130", "s131"})
