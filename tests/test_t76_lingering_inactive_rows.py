import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from travian.modules.farm_disposition import resolve_lingering_inactive


class LingeringInactiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "d.sqlite3"
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE raid_history (server TEXT, village_id INTEGER, haul_total INTEGER, carry_capacity INTEGER, raided_at REAL)"
        )
        conn.execute("INSERT INTO raid_history VALUES ('s', 1, 640, 640, 2)")
        conn.execute("INSERT INTO raid_history VALUES ('s', 2, 0, 80, 2)")
        conn.commit()
        conn.close()
        self.ctx = {
            "targets": {
                1: {"resources_json": json.dumps({"lootable": 8120})},
                2: {"resources_json": json.dumps({"lootable": 0})},
                3: {"resources_json": json.dumps({"lootable": 500})},
            },
            "targets_by_xy": {},
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _d(self, lid, name, tvid, reason, active=False, x=1, y=1):
        return {
            "list_id": lid, "slot_id": lid * 10, "list_name": name, "source_village_id": 18256,
            "x": x, "y": y, "target_id": tvid, "active": active, "running": 0,
            "disposition": "special", "reason": reason, "detail": "", "slot": {},
        }

    def test_full_bag_inactive_row_is_reopened_and_cooldown_row_moves_to_waiting(self):
        lists = [
            {"id": 2235, "name": "auto-dead-probe"},
            {"id": 10, "name": "dead"},
            {"id": 11, "name": "auto-dead-waiting"},
            {"id": 12, "name": "oasis-2"},
        ]
        decisions = [
            self._d(2235, "auto-dead-probe", 1, "dead_farm_candidate"),
            self._d(10, "dead", 2, "demolished_zero_haul_cooldown", x=2),
            self._d(11, "auto-dead-waiting", 2, "dead_farm_candidate", x=3),
            self._d(12, "oasis-2", 3, "oasis_troop_plan", x=4),
            self._d(10, "dead", 3, "duplicate_pending_delete", x=5),
        ]
        out = resolve_lingering_inactive(decisions, lists, {}, self.ctx, self.db, "s")
        by = {(d["list_id"], d["x"]): d for d in out}
        self.assertEqual(by[(2235, 1)]["disposition"], "reopen")
        self.assertEqual(by[(10, 2)]["disposition"], "move_waiting")
        self.assertEqual(by[(11, 3)]["disposition"], "special")
        self.assertEqual(by[(12, 4)]["disposition"], "special")
        self.assertEqual(by[(10, 5)]["disposition"], "special")


if __name__ == "__main__":
    unittest.main()
