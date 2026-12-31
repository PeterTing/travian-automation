import os
import tempfile
import time
import unittest
from unittest import mock

from travian.modules import farm_list, farm_manager
from travian.modules.dead_farm_scout import scout_outstanding


class FarmRoundRunsAsManagerTests(unittest.TestCase):
    def test_every_write_in_the_farm_round_has_the_manager_role(self):
        seen = {}

        def fake_round(*args, **kwargs):
            seen["role"] = farm_manager.current_role()
            seen["allowed"] = farm_manager.writer_allowed("deactivate")
            return {"opened": 0, "cleared": 0}

        with mock.patch.object(farm_list, "_farm_round", side_effect=fake_round), \
             mock.patch.object(farm_list, "_save_rules"):
            farm_list.start_due_farm_lists(object(), last_sent={}, patrol={}, rules={}, job="check")
        self.assertEqual(seen["role"], "manager")
        self.assertTrue(seen["allowed"])
        # The role ends with the round.
        self.assertEqual(farm_manager.current_role(), "")
        self.assertFalse(farm_manager.writer_allowed("deactivate"))

    def test_refusal_log_names_the_caller(self):
        def legacy_writer():
            return farm_manager.writer_allowed("activate")

        with mock.patch("builtins.print") as p:
            self.assertFalse(legacy_writer())
        text = " ".join(str(a) for call in p.call_args_list for a in call.args)
        self.assertIn("role=-", text)
        self.assertIn("legacy_writer", text)


class PlannerReopenKeepsListsUniformTests(unittest.TestCase):
    def test_no_single_row_reopen_in_a_whole_closed_list(self):
        slots = [
            {"list_id": 7, "slot_id": 1, "active": False},
            {"list_id": 7, "slot_id": 2, "active": False},
        ]
        reopens = [{"list_id": 7, "slot_id": 1, "list_name": "dead", "source_village": "08", "x": 1, "y": 2, "reason": "r"}]
        policy = mock.MagicMock()
        with mock.patch.object(farm_list, "activate_slot") as act:
            opened, errors = farm_list.planner_reopen_rows(object(), reopens, slots, policy, max_actions=5)
        act.assert_not_called()
        self.assertEqual(opened, [])
        self.assertTrue(errors[0].startswith("reopen_deferred_whole_list_closed:"))

    def test_reopen_in_an_open_list_still_runs(self):
        slots = [
            {"list_id": 7, "slot_id": 1, "active": False},
            {"list_id": 7, "slot_id": 2, "active": True},
        ]
        reopens = [{"list_id": 7, "slot_id": 1, "list_name": "dead", "source_village": "08", "x": 1, "y": 2, "reason": "r"}]
        policy = mock.MagicMock()
        policy.slot.return_value.blocked = False
        with mock.patch.object(farm_list, "activate_slot", return_value=True) as act:
            opened, errors = farm_list.planner_reopen_rows(object(), reopens, slots, policy, max_actions=5)
        act.assert_called_once()
        self.assertEqual(len(opened), 1)


class ScoutInFlightTests(unittest.TestCase):
    def test_queued_target_with_inflight_deadline_is_outstanding(self):
        now = 1000.0
        self.assertTrue(scout_outstanding({"state": "scout_def_queued", "next_scout_after": now + 3600}, now))
        self.assertTrue(scout_outstanding({"state": "scout_res_queued", "next_scout_after": now + 600}, now))
        # A fresh dispatch has a 30h in-flight deadline; it is outstanding, not a cooldown.
        self.assertTrue(scout_outstanding({"state": "scout_def_queued", "next_scout_after": now + 30 * 3600}, now))

    def test_not_outstanding_when_never_sent_expired_or_long_cooldown(self):
        now = 1000.0
        self.assertFalse(scout_outstanding({"state": "scout_def_queued", "next_scout_after": None}, now))
        self.assertFalse(scout_outstanding({"state": "scout_def_queued", "next_scout_after": now - 1}, now))
        self.assertFalse(scout_outstanding({"state": "scout_res_queued", "next_scout_after": now + 168 * 3600}, now))
        self.assertFalse(scout_outstanding({"state": "scouted_ready", "next_scout_after": now + 600}, now))

    def test_stale_requeue_skips_inflight_targets_in_source(self):
        # The stale-intel requeue in the catapult planner must check for an outstanding scout
        # before it resets next_scout_after (that reset caused the repeat defense scouts).
        import inspect
        from travian.automations import dead_farm
        src = inspect.getsource(dead_farm)
        i = src.index("_blk_q = _cata_intel_block(")
        window = src[i:i + 1200]
        self.assertIn("_scout_outstanding(_ct, ts)", window)
        self.assertLess(window.index("_scout_outstanding"), window.index("next_scout_after=None"))


class ParkUnreadyRowsTests(unittest.TestCase):
    def _db(self, states):
        import sqlite3
        fd, path = tempfile.mkstemp(suffix=".sqlite3")
        os.close(fd)
        c = sqlite3.connect(path)
        c.execute("CREATE TABLE dead_farm_targets (x INT, y INT, state TEXT)")
        for (x, y), st in states.items():
            c.execute("INSERT INTO dead_farm_targets VALUES (?,?,?)", (x, y, st))
        c.commit(); c.close()
        return path

    def test_unready_rows_move_to_pending_before_open(self):
        path = self._db({(1, 1): "scouted_ready", (2, 2): "scout_res_queued"})
        rows = [
            {"list_id": "10", "slot_id": 1, "x": 1, "y": 1, "active": False},
            {"list_id": "10", "slot_id": 2, "x": 2, "y": 2, "active": False},
        ]
        lists = [
            {"id": 10, "name": "auto-tier-low", "village_id": 5},
            {"id": 11, "name": "auto-dead-pending", "village_id": 5},
        ]
        moves = []
        summary = {"moved": [], "errors": []}
        try:
            with mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", path):
                ok = farm_manager._park_unready_rows(
                    None, "10", rows, lists, summary,
                    lambda page, a, sid, b: moves.append((a, sid, b)) or (True, ""),
                )
        finally:
            os.unlink(path)
        self.assertTrue(ok)
        self.assertEqual(moves, [(10, 2, 11)])
        self.assertEqual(rows[1]["list_id"], "11")

    def test_open_is_deferred_without_a_holding_list(self):
        path = self._db({(2, 2): "scout_def_queued"})
        rows = [{"list_id": "10", "slot_id": 2, "x": 2, "y": 2, "active": False}]
        lists = [{"id": 10, "name": "auto-tier-low", "village_id": 5}]
        try:
            with mock.patch("travian.modules.dead_farm_map.DEFAULT_DB_PATH", path):
                ok = farm_manager._park_unready_rows(None, "10", rows, lists, {"moved": [], "errors": []},
                                                     lambda *a: (True, ""))
        finally:
            os.unlink(path)
        self.assertFalse(ok)


class RefusedWritesCheckTests(unittest.TestCase):
    def test_counts_only_refusals_after_since(self):
        from scripts.verify_live_invariants import refused_writes_since
        lines = [
            "[2026-12-31T07:00:00+08:00] browser task start farm_list id=1",
            "farm manager refused write action=activate role=- list=- caller=a>b",
            "[2026-12-31T08:00:00+08:00] browser task start farm_list id=1 resume",
            "farm manager refused write action=deactivate role=- list=- caller=a>b",
            "farm manager refused write action=edit role=finder list=- caller=a>b",
        ]
        with tempfile.NamedTemporaryFile("w", delete=False, suffix=".log") as fh:
            fh.write("\n".join(lines) + "\n")
            path = fh.name
        try:
            from datetime import datetime
            since = datetime.fromisoformat("2026-12-31T07:30:00+08:00").timestamp()
            got = refused_writes_since(path, since)
        finally:
            os.unlink(path)
        self.assertEqual(got["no_role"], {"deactivate": 1})
        self.assertEqual(got["finder"], {"edit": 1})


if __name__ == "__main__":
    unittest.main()
