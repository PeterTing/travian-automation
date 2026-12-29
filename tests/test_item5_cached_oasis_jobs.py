import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tests  # noqa: F401
from tests import test_farm_round as farm_tests
from tests.test_farm_round import FakePage, NOW, row
from travian.config import SERVER
from travian.modules import farm_list as module
from travian.modules import farm_rules as rules
from travian.modules import oasis_cache as oc
from travian.modules import troop_gateway as gateway
from travian.modules import troop_ledger as ledger


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "cache.sqlite3"
        self.reports = Path(self.tmp.name) / "reports.sqlite3"
        with sqlite3.connect(self.reports) as c:
            c.execute("CREATE TABLE raid_history(id INTEGER PRIMARY KEY, server TEXT, village_id INTEGER, raided_at REAL)")
            c.execute("CREATE TABLE scout_reports(id INTEGER PRIMARY KEY, server TEXT, village_id INTEGER, created_at REAL)")
        self.now = 2_000_000_000.0
        self.batches = []
        self.fail = False
        self.slots = [
            dict(row(2, x, x), target_id=1000 + x, raid_at="old")
            for x in range(1, 15)
        ]
        self.state = {"clearing_waves": {}}
        outer = self

        class Page:
            url = str(SERVER).rstrip("/") + "/build.php?id=16"

            def evaluate(self, js, arg):
                outer.batches.append([tuple(c) for c in arg["coords"]])
                return [
                    {
                        "x": x, "y": y,
                        "html": "" if outer.fail else (
                            f'<div id="tileDetails" class="oasis oasis-7"><h1>未被佔領的綠州 '
                            f'<span class="coordinateX">{x}</span><span class="coordinateY">{y}</span></h1>'
                            '<table id="troop_info"><tbody><tr><td>無</td></tr></tbody></table>'
                            '<a href="/building?screen=combatSimulator">掠奪模擬</a></div>'
                        ),
                    }
                    for x, y in arg["coords"]
                ]

        self.page = Page()
        self.fallback = mock.Mock(return_value={"status": "ok", "animals": {"rat": 3}})

    def cache(self):
        return oc.OasisCache(
            self.page, self.slots, self.state, self.fallback,
            db_path=self.db, report_db=self.reports, clock=lambda: self.now,
        )

    def test_batches_persist_and_are_reused(self):
        c = self.cache()
        self.assertTrue(c.enabled)
        c.prefetch(self.slots)
        self.assertEqual([len(b) for b in self.batches], [12, 2])
        again = self.cache()
        for s in self.slots:
            self.assertEqual(again.read(self.page, s["x"], s["y"])["status"], "ok")
        self.assertEqual(len(self.batches), 2)
        self.fallback.assert_not_called()

    def test_invalidation_on_reports_clearing_and_expiry(self):
        c = self.cache()
        c.prefetch(self.slots[:4])
        self.batches.clear()

        self.slots[0]["raid_at"] = "new"
        c.read(self.page, 1, 0)

        self.now += 10
        with sqlite3.connect(self.reports) as db:
            db.execute("INSERT INTO scout_reports VALUES(1,?,?,?)", (str(SERVER).rstrip("/"), 1002, self.now))
        c.read(self.page, 2, 0)

        rules.record_clearing_wave(self.state, "500", "2:3:0", {"t4": 5}, self.now - 5, 8)
        c.read(self.page, 3, 0)
        c.read(self.page, 3, 0)
        c.read(self.page, 4, 0)
        self.assertEqual(self.batches, [[(1, 0)], [(2, 0)], [(3, 0)]])

        self.now += oc.CACHE_TTL_SECONDS
        c.read(self.page, 4, 0)
        self.assertEqual(self.batches[-1], [(4, 0)])
        for reason in ("new_report", "clearing_arrived", "expired"):
            self.assertGreaterEqual(c.stats[reason], 1)

    def test_unreadable_or_wrong_tile_uses_original_reader(self):
        self.fail = True
        c = self.cache()
        self.assertEqual(c.read(self.page, 1, 0)["animals"], {"rat": 3})
        self.fallback.assert_called_once()
        wrong = '<span class="coordinateX">9</span><span class="coordinateY">9</span>'
        self.assertEqual(oc.parse_tile(wrong, 1, 0)["status"], "unreadable")


class BatchSaveTests(unittest.TestCase):
    def test_one_save_per_batch_including_exception(self):
        state = {}
        with mock.patch.object(module, "_save_rules_now") as save:
            with module._batch_rules(state):
                for _ in range(5):
                    module._save_rules(state)
                save.assert_not_called()
            self.assertEqual(save.call_count, 1)
            with self.assertRaises(RuntimeError):
                with module._batch_rules(state):
                    module._save_rules(state)
                    raise RuntimeError("stop")
            self.assertEqual(save.call_count, 2)
            with module._batch_rules(state):
                module._save_rules(state)
                module._save_rules(state, force=True)
                self.assertEqual(save.call_count, 3)
            self.assertEqual(save.call_count, 3)


class SeparateJobTests(unittest.TestCase):
    def setUp(self):
        self.case = farm_tests.DynamicOasisClearing("test_dynamic_count_and_zero_animal_floor_and_smithy_cache")
        self.case.setUp()
        self.addCleanup(self.case.tearDown)

    def run_job(self, **kwargs):
        c = self.case
        with contextlib.redirect_stdout(io.StringIO()):
            return module.start_due_farm_lists(
                FakePage(), last_sent={},
                patrol={"enabled": True, "count": 200, "villages": {"500": {"name": "09-3C", "tribe": 7}}},
                rules=json.loads(json.dumps(c.saved_state)), now=NOW, lane=c.lane,
                separate_jobs=True, **kwargs,
            )

    def test_safe_rows_open_nearest_first_in_batches_before_remaining_reads(self):
        c = self.case
        c.home = {"t4": 5000, "t5": 1000, "t6": 1000}
        c.slots = [row(2, 10, 0)]
        c.slots += [row(2, 20 + i, i + 1, active=False, distance=float(20 - i)) for i in range(12)]
        c.slots.append(row(2, 50, 20, active=False, distance=30.0))
        c.oasis_by_xy = {(50, 0): {"status": "ok", "animals": {"rat": 20}}}
        c.saved_state = {"planned_at": {"500": NOW - 2000}}
        reads = []

        def read(page, x, y):
            reads.append((x, len(c.calls["open"])))
            return c.fake_read_oasis(page, x, y)

        module.read_oasis_animals = read
        self.run_job()
        mapping = {s["slot_id"]: s["distance"] for s in c.slots}
        self.assertGreaterEqual(len(c.calls["open"]), 10)
        distances = [mapping[s] for s in c.calls["open"]]
        self.assertEqual(distances, sorted(distances))
        self.assertTrue(any(opened > 0 for _, opened in reads[1:]), reads)
        self.assertEqual(c.calls["clear"], [])
        self.assertIn("2:50:0", c.saved_state["clear_queue"])

        self.run_job(job="clear")
        self.assertIn(50, [x for x, _ in c.calls["clear"]])
        self.assertNotIn("2:50:0", c.saved_state.get("clear_queue") or {})

    def test_clearing_budget_keeps_unprocessed_rows(self):
        c = self.case
        c.oasis_by_xy = {
            (11, 0): {"status": "ok", "animals": {"rat": 20}},
            (12, 0): {"status": "ok", "animals": {"rat": 20}},
            (13, 0): {"status": "ok", "animals": {"rat": 20}},
        }
        c.saved_state = {"planned_at": {"500": NOW - 2000}}
        self.run_job()
        queued = set(c.saved_state.get("clear_queue") or {})
        self.assertGreaterEqual(len(queued), 3)
        self.assertIn("s211", c.calls["close"])
        self.assertEqual(c.calls["clear"], [])

        # Reflect the browser state after the check round closed the unsafe row.
        c.slots[1]["active"] = False
        with mock.patch.object(module, "_active_elapsed", return_value=module.CLEAR_JOB_SECONDS + 1):
            self.run_job(job="clear")
        remaining = set(c.saved_state.get("clear_queue") or {})
        self.assertEqual(len(remaining), len(queued) - 1)

        self.run_job(job="clear")
        self.assertEqual(c.saved_state.get("clear_queue") or {}, {})
        self.assertEqual({x for x, _ in c.calls["clear"]}, {11, 12, 13})


class ReconcilePendingTests(unittest.TestCase):
    def test_live_readback_resolves_interrupted_write(self):
        with ledger.connect() as c:
            cur = c.execute(
                """INSERT INTO troop_writes(list_id,slot_id,x,y,operation,before_json,requested_json,reason,status,detail,created_at)
                   VALUES(2243,'abc',177,-75,'edit',?,?,'ledger_trim_far_non_oasis','pending','',1)""",
                (json.dumps({"t1": 12}), json.dumps({"t1": 6})),
            )
            wid = cur.lastrowid
        self.addCleanup(self.cleanup, wid)
        live = {"found": True, "troops": {"t1": 6}, "slot_id": "abc"}
        with mock.patch.object(module, "open_farm_lists"), mock.patch.object(gateway, "read_row", return_value=live):
            gateway.reconcile_pending(FakePage())
        with ledger.connect() as c:
            status, after = c.execute("SELECT status,after_json FROM troop_writes WHERE id=?", (wid,)).fetchone()
        self.assertEqual(status, "verified")
        self.assertEqual(json.loads(after), {"t1": 6})

    @staticmethod
    def cleanup(wid):
        with ledger.connect() as c:
            c.execute("DELETE FROM troop_writes WHERE id=?", (wid,))
