import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import MEMORY
from travian import schedule
from travian.modules import troop_gateway as gateway
from travian.modules import troop_ledger as ledger
from travian.modules.troop_snapshot import TroopSnapshot, parse_rally_home_html


class TroopLedgerGatewayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(ledger, "DB_PATH", Path(tmp.name) / "ledger.sqlite3")
        p.start()
        self.addCleanup(p.stop)
        self.now = time.time()
        self.snap = TroopSnapshot(
            total={17314: {"t1": 1000, "t4": 1000}, 7739: {"t4": 434, "t6": 384}},
            home={17314: {"t1": 1}, 7739: {"t4": 60}},
            tribes={17314: 7, 7739: 8},
            fetched_at=self.now,
        )
        ledger.save_snapshot(self.snap)
        ledger.remember_sources([
            {"id": 2168, "village_id": 7739, "name": "dead"},
            {"id": 707, "village_id": 17314, "name": "dead"},
        ])
        self.row = {"village_id": 7739, "list_name": "dead", "found": True, "slot_id": "9",
                    "x": 88, "y": -74, "troops": {"t4": 3}, "active": True, "running": 0}
        self.reads = patch.object(gateway, "read_row", side_effect=lambda *a, **k: dict(self.row))
        self.reads.start()
        self.addCleanup(self.reads.stop)
        self.page = type("Page", (), {"wait_for_timeout": lambda self, ms: None})()

    def records(self):
        with ledger.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM troop_writes ORDER BY id")]

    def execute(self, target, write):
        return gateway.execute(
            self.page, 2168, operation="edit", target=target, write=write,
            failure=lambda why: (False, why),
            succeeded=lambda r: bool(isinstance(r, tuple) and r[0]),
            slot_id=9,
        )

    def save(self, troops):
        self.written = dict(troops)
        self.row["troops"] = dict(troops)
        return True, ""

    def test_absent_unit_is_replaced_read_back_and_audited(self):
        with gateway.write_reason("repair_unsendable_row"):
            result = self.execute({"t1": 8}, self.save)
        self.assertEqual(result, (True, ""))
        self.assertEqual(len(self.written), 1)
        unit, count = next(iter(self.written.items()))
        self.assertIn(unit, ("t4", "t6"))
        self.assertLessEqual(count, self.snap.total[7739][unit])
        rec = self.records()[-1]
        self.assertEqual(rec["status"], "verified")
        self.assertEqual(rec["before_json"], '{"t4": 3}')
        self.assertEqual(rec["reason"], "repair_unsendable_row")
        self.assertGreaterEqual(rec["created_at"], self.now)
        self.assertNotEqual(rec["after_json"], rec["before_json"])

    def test_excessive_count_is_capped_before_writing(self):
        supply = ledger.village_supply(7739)
        self.assertFalse(gateway.validate({"t1": 1}, supply)[0])
        self.assertFalse(gateway.validate({"t6": 506}, supply)[0])
        self.assertTrue(gateway.validate({"t6": 60}, supply)[0])
        self.execute({"t6": 506}, self.save)
        self.assertEqual(self.written, {"t6": 384})

    def test_unknown_snapshot_never_writes(self):
        self.row["village_id"] = 999999
        calls = []
        with patch.object(gateway, "supply_for", return_value=None), \
             patch("travian.modules.farm_list.deactivate_slot", return_value="closed"):
            result = self.execute({"t4": 2}, lambda t: calls.append(t) or (True, ""))
        self.assertFalse(result[0])
        self.assertEqual(calls, [])
        self.assertEqual(self.records()[-1]["status"], "rejected")

    def test_mismatch_readback_fails_and_closes_unsendable_row(self):
        def bad_write(troops):
            self.row["troops"] = {"t1": 8}
            return True, ""
        with patch.object(gateway, "_fresh", side_effect=lambda *a, **k: dict(self.row)), \
             patch("travian.modules.farm_list.deactivate_slot", return_value="closed") as close:
            result = self.execute({"t4": 4}, bad_write)
        self.assertFalse(result[0])
        self.assertEqual(self.records()[-1]["status"], "readback_mismatch")
        close.assert_called_once_with(self.page, 2168, 9)

    def test_no_raiding_troops_closes_existing_active_row(self):
        ledger.save_snapshot(TroopSnapshot(total={7739: {"t9": 2}}, home={}, tribes={7739: 8}, fetched_at=time.time()))
        self.row["troops"] = {"t1": 8}
        with patch("travian.modules.farm_list.deactivate_slot", return_value="closed") as close:
            result = self.execute({"t1": 8}, self.save)
        self.assertFalse(result[0])
        close.assert_called_once()
        self.assertFalse(hasattr(self, "written"))

    def test_mismatched_unsendable_edit_recovers_and_records_verified_result(self):
        self.row["troops"] = {"t1": 8}
        self.page.evaluate_handle = lambda *a, **k: None
        calls = []

        def recreate(page, list_id, current, final):
            calls.append(dict(final))
            self.row.update(troops=dict(final), slot_id="10", active=True)
            return True, "replaced"

        with patch.object(gateway, "_fresh", side_effect=lambda *a, **k: dict(self.row)), \
             patch.object(gateway, "_retry_edit_with_playwright", return_value=(False, "unchanged")), \
             patch.object(gateway, "_recreate_unsendable_row", side_effect=recreate):
            self.row["troops"] = {"t1": 8}
            result = self.execute({"t4": 4}, lambda troops: (True, ""))
        self.assertEqual(result, (True, ""))
        self.assertEqual(calls, [{"t4": 4}])
        rec = self.records()[-1]
        self.assertEqual(rec["status"], "verified")
        self.assertEqual(rec["slot_id"], "10")
        self.assertEqual(rec["after_json"], '{"t4": 4}')

    def test_recreation_never_deletes_row_with_inflight_troops(self):
        current = dict(self.row, troops={"t1": 8}, running=2)
        with patch.object(gateway, "_fresh", return_value=current), \
             patch("travian.modules.farm_disposition._delete") as delete:
            ok, why = gateway._recreate_unsendable_row(self.page, 2168, current, {"t4": 4})
        self.assertFalse(ok)
        self.assertEqual(why, "replacement_waits_for_inflight")
        delete.assert_not_called()

    def test_failed_repair_remains_retryable_from_audit_after_restart(self):
        self.row["troops"] = {"t1": 8}
        with gateway.write_reason("repair_unsendable_row"), \
             patch.object(gateway, "_fresh", side_effect=lambda *a, **k: dict(self.row)), \
             patch("travian.modules.farm_list.deactivate_slot", return_value="closed"):
            self.execute({"t4": 4}, lambda troops: (True, ""))
        self.assertEqual(ledger.pending_repair_rows(), {"2168:88:-74"})
        with gateway.write_reason("repair_unsendable_row"):
            self.execute({"t4": 4}, self.save)
        self.assertEqual(ledger.pending_repair_rows(), set())

    def test_village_allocation_reserves_unused_t1_and_trims_far_rows(self):
        lists = [
            {"id": 483, "name": "oasis-1", "village_id": 17314},
            {"id": 707, "name": "dead", "village_id": 17314},
        ]
        slots = [
            {"list_id": 483, "slot_id": 1, "x": 1, "y": 0, "active": True, "distance": 2, "troops": {"t1": 2}},
            {"list_id": 707, "slot_id": 2, "x": 2, "y": 0, "active": True, "distance": 1, "troops": {"t1": 10}},
            {"list_id": 707, "slot_id": 3, "x": 3, "y": 0, "active": True, "distance": 90, "troops": {"t1": 600}},
        ]
        flight = {17314: {"non": {"t1": 77}}}
        led = ledger.build_ledgers(self.snap, lists, slots, {"483": "oasis", "707": "farm"}, {},
                                   now=self.now, dispatch_data=flight)[17314]
        self.assertGreater(led.oasis_budget["t1"], 0)
        self.assertEqual(led.inflight, flight[17314])
        # Policy A (farm_tier) replaces per-row far trimming with whole-list tiering.
        self.assertEqual(led.trimmed, [])
        self.assertGreater(led.non_oasis_need["t1"], led.non_oasis_budget["t1"])

        slots[0]["troops"] = {"t4": 1}
        led2 = ledger.build_ledgers(self.snap, lists, slots, {"483": "oasis", "707": "farm"}, {},
                                    now=self.now, dispatch_data=flight)[17314]
        self.assertGreater(led2.oasis_budget["t1"], 0)

    def test_rally_parser_reads_only_own_troops_at_home(self):
        def table(did, ort, heading, n):
            return (f'<table class="troop_details" data-did="{did}" data-ort="{ort}">'
                    f'<tr><td class="troopHeadline">{heading}</td></tr>'
                    '<tr><td class="uniticon t1"></td><td class="uniticon t4"></td></tr>'
                    f'<tr><td class="unit">{n}</td><td class="unit">0</td></tr></table>')
        html = table(17314, 17314, "自軍", "1,234") + table(17314, 17314, "援軍", 99) + table(7739, 17314, "自軍", 50)
        self.assertEqual(parse_rally_home_html(html, 17314), {"t1": 1234})

    def test_persistent_start_all_clock(self):
        MEMORY["clocks"].pop("start_all", None)
        self.assertTrue(schedule.start_all_due(1000)[0])
        self.assertEqual(schedule.schedule_start_all(1000, success=True), 1300)
        self.assertEqual(schedule.start_all_due(1299), (False, 1300))
        self.assertTrue(schedule.start_all_due(1300)[0])
        self.assertEqual(schedule.schedule_start_all(1300, success=True, oasis_refused=True), 1600)
        self.assertEqual(schedule.schedule_start_all(1900, success=False), 1960)

    def test_start_all_response_merges_lists_and_chunks(self):
        from travian.modules.farm_list_ui import _record_start_all_payload
        merged = {}
        def parse(body):
            item = body["lists"][0]
            return item["id"], {"arrivals": dict(item["arrivals"]), "raids_sent": 1, "targets_total": 1,
                                "errors_count": 0, "error_samples": [], "ok": True, "reason": ""}
        with patch("travian.modules.farm_list_ui._parse_start_all_send_payload", side_effect=parse):
            _record_start_all_payload(merged, {"lists": [
                {"id": "483", "arrivals": {"1": 100}},
                {"id": "707", "arrivals": {"2": 101}},
            ]})
            _record_start_all_payload(merged, {"lists": [{"id": "483", "arrivals": {"3": 102}}]})
        self.assertEqual(merged["483"]["arrivals"], {"1": 100, "3": 102})
        self.assertEqual(merged["707"]["raids_sent"], 1)
