"""Tests for ActionLogger (JSONL + SQLite v2_actions), ActionVerifier next-read drift, and CLI summary."""
from __future__ import annotations

from contextlib import closing
import sqlite3
import io
from contextlib import redirect_stdout
import tempfile
import unittest
from pathlib import Path

from tests.fake_game_page import FakeGamePage
from travian.v2.action_log import ActionLogger, ActionVerifier, load_jsonl_records, summarize_action_log
from travian.v2.models import VillageState
from travian.v2.write_gateway import WriteGateway


class TestV2ActionLogAndVerifier(unittest.TestCase):
    def test_jsonl_and_sqlite_intent_outcome_and_taipei_ts(self):
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "actions.jsonl"
            spath = Path(td) / "actions.db"
            logger = ActionLogger(jsonl_path=jpath, sqlite_path=spath, cycle_id="cycle-1")
            page = FakeGamePage()
            gw = WriteGateway(page, action_logger=logger)
            v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 500})

            page.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
            res = gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e50+", xy="10|10", troops={"t5": 6}, village=v, reason="upsize")
            self.assertTrue(res.ok)

            # Check JSONL has intent + outcome with +08:00 Asia/Taipei timestamp
            j_recs = load_jsonl_records(jpath)
            self.assertEqual([r.phase for r in j_recs], ["intent", "outcome"])
            self.assertTrue(j_recs[0].ts_taipei.endswith("+08:00"))
            self.assertEqual(j_recs[1].result, "ok")
            self.assertEqual(j_recs[1].params_before, {"troops": {"t5": 2}})
            self.assertEqual(j_recs[1].params_after, {"troops": {"t5": 6}})
            self.assertEqual(j_recs[1].readback["troops"], {"t5": 6})

            # Check SQLite v2_actions table matches
            with closing(sqlite3.connect(spath)) as conn:
                rows = conn.execute("SELECT phase, action, result FROM v2_actions ORDER BY id").fetchall()
            self.assertEqual(rows, [("intent", "edit_slot_troops", "pending"), ("outcome", "edit_slot_troops", "ok")])

            # Check Start all logs per-list sent/refused counts
            gw.press_start_all("Sender")
            summary = summarize_action_log(logger.records, cycle_id="cycle-1")
            self.assertEqual(summary["totals_by_action"]["edit_slot_troops"]["ok"], 1)
            self.assertEqual(summary["totals_by_action"]["press_start_all"]["ok"], 1)
            self.assertEqual(summary["failures"], [])

    def test_verifier_flags_claimed_ok_that_did_not_hold_on_next_read(self):
        logger = ActionLogger(cycle_id="cycle-2")
        page = FakeGamePage()
        gw = WriteGateway(page, action_logger=logger)
        v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t5": 500})

        page.seed_slot("v2-dead-e50+", "10|10", {"t5": 2}, active=True)
        gw.edit_slot_troops("ListOrganizer", list_name="v2-dead-e50+", xy="10|10", troops={"t5": 8}, village=v)

        # Next read agrees -> 0 drift
        verifier = ActionVerifier()
        self.assertEqual(verifier.verify_against_next_read(logger.records, page.snapshot_by_list_xy()), [])

        # Simulate game reverting troops to t5=2 before next read -> verifier flags drift!
        page.lists["v2-dead-e50+"][0]["troops"] = {"t5": 2}
        drifts = verifier.verify_against_next_read(logger.records, page.snapshot_by_list_xy())
        self.assertEqual(len(drifts), 1)
        self.assertEqual(drifts[0].reason, "troops_did_not_hold")

    def test_mismatch_recorded_as_failure_in_summary(self):
        logger = ActionLogger(cycle_id="cycle-3")
        page = FakeGamePage(reject_unit_type_change=True)
        gw = WriteGateway(page, action_logger=logger)
        v = VillageState(16572, "10-Roman-3C", 1, 0, 0, total_troops={"t3": 500, "t5": 500})
        page.seed_slot("#1743", "111|104", {"t3": 155}, active=True)

        res = gw.edit_slot_troops("ListOrganizer", list_name="#1743", xy="111|104", troops={"t5": 10}, village=v)
        self.assertFalse(res.ok)
        summary = summarize_action_log(logger.records)
        self.assertEqual(summary["totals_by_action"]["edit_slot_troops"]["mismatch"], 1)
        self.assertEqual(len(summary["failures"]), 1)
        self.assertEqual(summary["failures"][0]["xy"], "111|104")


    def test_cli_summary_outputs_valid_json(self):
        from travian.v2.action_log import main as cli_main
        with tempfile.TemporaryDirectory() as td:
            jpath = Path(td) / "actions.jsonl"
            logger = ActionLogger(jsonl_path=jpath, cycle_id="cycle-9")
            logger.log(phase="intent", role="Sender", action="press_start_all", result="pending")
            logger.log(phase="outcome", role="Sender", action="press_start_all", result="ok")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main([str(jpath), "cycle-9"])
            self.assertEqual(rc, 0)
            self.assertIn('"press_start_all"', buf.getvalue())


if __name__ == "__main__":
    unittest.main()
