import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from travian.modules import patrol
from travian.modules import troop_gateway as gateway
from travian.modules import troop_ledger as ledger
from travian.modules.troop_snapshot import TroopSnapshot


class AttackFloorGatewayTests(unittest.TestCase):
    """Units with attack < 60 are never written below 2, whichever path requests the write."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(ledger, "DB_PATH", Path(tmp.name) / "ledger.sqlite3")
        p.start()
        self.addCleanup(p.stop)
        # 18256 is Teuton: t1 attack 40, t5 attack 55, t6 attack 150.
        ledger.save_snapshot(TroopSnapshot(
            total={18256: {"t1": 24082, "t5": 10, "t6": 6133}, 99001: {"t1": 1, "t6": 5}},
            home={18256: {"t1": 123, "t6": 62}},
            tribes={18256: 2, 99001: 2},
            fetched_at=time.time(),
        ))
        ledger.remember_sources([
            {"id": 2243, "village_id": 18256, "name": "auto-dead-1-10"},
            {"id": 1931, "village_id": 18256, "name": "brick-iron"},
            {"id": 5000, "village_id": 99001, "name": "auto-dead-1-10"},
        ])
        self.row = {"village_id": 18256, "list_name": "auto-dead-1-10", "found": True, "slot_id": "9",
                    "x": -65, "y": 28, "troops": {"t1": 4}, "active": True, "running": 0}
        r = patch.object(gateway, "read_row", side_effect=lambda *a, **k: dict(self.row))
        r.start()
        self.addCleanup(r.stop)
        self.page = type("Page", (), {"wait_for_timeout": lambda self, ms: None})()
        self.written = None

    def save(self, troops):
        self.written = dict(troops)
        self.row["troops"] = dict(troops)
        return True, ""

    def execute(self, target, list_id=2243, operation="edit"):
        return gateway.execute(
            self.page, list_id, operation=operation, target=target, write=self.save,
            failure=lambda why: (False, why),
            succeeded=lambda r: bool(isinstance(r, tuple) and r[0]),
            slot_id=9,
        )

    def records(self):
        with ledger.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM troop_writes ORDER BY id")]

    def test_each_writer_path_raises_low_attack_single_to_two(self):
        reasons = [
            "ledger_trim_far_non_oasis",
            "ledger_row_cap",
            "repair_unsendable_row",
            "dead_farm.apply_tiered_sync_plan:tier_assigned:auto-dead-1-10",
            "farm_disposition.run_disposition",
            "dead_farm.apply_tiered_sync_plan:probe_measure_efficiency",
            "oasis_reopen_use_available_unit",
        ]
        for reason in reasons:
            with self.subTest(reason=reason):
                self.written = None
                with gateway.write_reason(reason):
                    result = self.execute({"t1": 1})
                self.assertEqual(result, (True, ""))
                self.assertEqual(self.written, {"t1": 2})
                self.assertIn("attack_floor", self.records()[-1]["detail"])

    def test_add_operation_also_enforces_floor(self):
        self.execute({"t5": 1}, operation="add")
        self.assertEqual(self.written, {"t5": 2})

    def test_high_attack_unit_may_stay_at_one(self):
        self.execute({"t6": 1})
        self.assertEqual(self.written, {"t6": 1})

    def test_mixed_row_only_raises_low_attack_unit(self):
        self.execute({"t1": 1, "t6": 1}, list_id=1931)
        self.assertEqual(self.written, {"t1": 2, "t6": 1})

    def test_row_cap_of_one_cannot_push_below_floor(self):
        with ledger.connect() as c:
            c.execute(
                "INSERT INTO allocations(village_id, allocation_json, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(village_id) DO UPDATE SET allocation_json=excluded.allocation_json",
                (18256, '{"row_caps": {"2243:-65:28": {"t1": 1}}}', time.time()),
            )
        self.execute({"t1": 6})
        self.assertEqual(self.written, {"t1": 2})

    def test_normalize_replacement_respects_floor(self):
        # t3 is absent in the village, so normalize replaces it; a replacement of 1 low-attack unit is lifted.
        supply = ledger.village_supply(18256)
        replaced = gateway.normalize({"t3": 1}, supply, "auto-dead-1-10")
        self.assertTrue(replaced)
        self.execute({"t3": 1})
        for u, n in self.written.items():
            self.assertGreaterEqual(n, gateway.unit_attack_floor(2, u))

    def test_refuses_when_village_cannot_afford_floor(self):
        self.row["village_id"] = 99001
        result = self.execute({"t1": 1}, list_id=5000)
        self.assertFalse(result[0])
        self.assertIn("below_attack_floor", result[1])
        self.assertIsNone(self.written)
        rec = self.records()[-1]
        self.assertEqual(rec["status"], "rejected")
        self.assertIn("below_attack_floor", rec["detail"])

    def test_gateway_invariant_no_verified_write_below_floor(self):
        for target in ({"t1": 1}, {"t5": 1}, {"t1": 1, "t6": 1}, {"t6": 1}, {"t1": 3}):
            self.execute(target)
        for rec in self.records():
            if rec["status"] != "verified":
                continue
            import json
            after = json.loads(rec["after_json"])
            self.assertEqual(gateway.below_attack_floor(after, 2), {}, rec)

    def test_ledger_trim_never_plans_below_floor(self):
        lists = [
            {"id": 1931, "name": "oasis-1", "village_id": 18256},
            {"id": 2243, "name": "auto-dead-1-10", "village_id": 18256},
        ]
        snap = TroopSnapshot(
            total={18256: {"t1": 100, "t6": 100}},
            home={18256: {"t1": 0, "t6": 0}},
            tribes={18256: 2},
            fetched_at=time.time(),
        )
        slots = [
            {"list_id": 1931, "slot_id": 1, "x": 1, "y": 0, "active": True, "distance": 2, "troops": {"t1": 40}},
            {"list_id": 2243, "slot_id": 2, "x": 2, "y": 0, "active": True, "distance": 1, "troops": {"t1": 10}},
            {"list_id": 2243, "slot_id": 3, "x": 3, "y": 0, "active": True, "distance": 90, "troops": {"t1": 50}},
            {"list_id": 2243, "slot_id": 4, "x": 4, "y": 0, "active": True, "distance": 95, "troops": {"t6": 50}},
        ]
        flight = {18256: {"non": {"t1": 30, "t6": 30}}}
        state = {"start_all_refused": {"18256": {"units": ["t1", "t6"], "at": time.time()}}}
        led = ledger.build_ledgers(snap, lists, slots, {"1931": "oasis", "2243": "farm"}, state,
                                   dispatch_data=flight)[18256]
        for _slot, new in led.trimmed:
            self.assertEqual(gateway.below_attack_floor(new, 2), {}, new)
        for caps in led.row_caps.values():
            self.assertEqual(gateway.below_attack_floor(caps, 2), {}, caps)
        # A stored cap of 1 from before the fix is lifted to the floor.
        led2 = ledger.build_ledgers(
            snap, lists, slots, {"1931": "oasis", "2243": "farm"}, state, dispatch_data=flight,
            previous={18256: {"row_caps": {"2243:3:0": {"t1": 1}, "2243:4:0": {"t6": 1}}}},
        )[18256]
        for _slot, new in led2.trimmed:
            self.assertEqual(gateway.below_attack_floor(new, 2), {}, new)
        planned = {s["x"]: new for s, new in led2.trimmed}
        if 3 in planned:
            self.assertGreaterEqual(planned[3]["t1"], 2)

    def test_patrol_and_live_invariant_count_active_low_attack_singles(self):
        lists = [{
            "id": 2243, "name": "auto-dead-1-10", "ownerVillage": {"id": 18256},
            "slots": [
                {"target": {"x": -65, "y": 28}, "troop": [1, 0, 0, 0, 0, 0], "isActive": True},
                {"target": {"x": -2, "y": -5}, "troop": {"t1": 1}, "isActive": False},
                {"target": {"x": 1, "y": 1}, "troop": {"t6": 1}, "isActive": True},
                {"target": {"x": 2, "y": 2}, "troop": {"t1": 2}, "isActive": True},
            ],
        }]
        active = patrol.low_attack_single_active_rows(lists, {18256: 2})
        self.assertEqual([(r["x"], r["y"]) for r in active], [(-65, 28)])
        self.assertEqual(len(gateway.low_attack_single_violations(lists, {18256: 2})), 2)


if __name__ == "__main__":
    unittest.main()
