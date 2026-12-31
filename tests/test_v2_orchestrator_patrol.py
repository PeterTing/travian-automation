"""Real-path tests for V2Orchestrator (7-village time budget, clearing cap) and V2Patrol (all rollback triggers)."""
from __future__ import annotations

import unittest
from pathlib import Path

from tests.fake_game_page import FakeGamePage
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import SlotRecord, TargetRecord, VillageState
from travian.v2.orchestrator import ClearingTask, V2Orchestrator
from travian.v2.patrol import V2Patrol
from travian.v2.sender import SendEvent
from travian.v2.snapshot_loader import load_snapshot_file
from travian.v2.write_gateway import WriteGateway

LIVE_SNAPSHOT = Path("/tmp/v2_live_snapshot.json")


class TestV2OrchestratorAndPatrol(unittest.TestCase):
    @unittest.skipUnless(LIVE_SNAPSHOT.exists(), "Live snapshot not present")
    def test_orchestrator_shadow_mode_all_7_villages_within_budget(self):
        villages, slots, targets, oasis_meta, raid_stats = load_snapshot_file(LIVE_SNAPSHOT)
        page = FakeGamePage()
        gw = WriteGateway(page)
        orch = V2Orchestrator(organizer=ListOrganizer(mode="unit_aware"), gateway=gw, cycle_budget_s=30.0, shadow_mode=True)
        rep = orch.run_cycle(villages=villages, slots=slots, targets=targets, oasis_meta=oasis_meta, raid_stats=raid_stats)
        self.assertTrue(rep.shadow_mode)
        self.assertEqual(rep.villages_planned, 7)
        self.assertFalse(rep.budget_exceeded)
        self.assertLess(rep.elapsed_s, 2.0)
        # Shadow mode MUST make ZERO writes to FakeGamePage!
        self.assertEqual(gw.audit_log, [])

    def test_regression_1203_clearing_queue_prioritized_and_bounded(self):
        # 12:03 Patrol #5: clearing queue ~78, oldest ~19h -> bounded per-cycle dispatch + staleness priority
        page = FakeGamePage()
        gw = WriteGateway(page)
        v = VillageState(17314, "08", 7, 0, 0, total_troops={"t4": 5000}, home_troops={"t4": 5000})
        orch = V2Orchestrator(
            organizer=ListOrganizer(mode="unit_aware"),
            gateway=gw,
            max_clearing_per_cycle=5,
            shadow_mode=False,
            wall_clock=lambda: 1_700_100_000.0,
        )
        # Queue 12 oases, including one very old (19h) low-eff and one fresh high-eff
        for i in range(12):
            age = 19 * 3600 if i == 0 else 60
            orch.enqueue_clearing(ClearingTask(17314, f"{i}|{i}", efficiency=10.0 + i, queued_at=1_700_100_000.0 - age, troops={"t4": 10}))
        rep = orch.run_cycle(villages={17314: v}, slots=[], targets={}, oasis_meta={}, raid_stats={})
        self.assertEqual(rep.clearing_dispatched, 5)
        self.assertEqual(rep.clearing_remaining, 7)
        # Oldest 19h oasis MUST have been cleared first!
        cleared_xys = [xy for _, xy, _ in page.clearings_sent]
        self.assertIn("0|0", cleared_xys)

    def test_patrol_detects_all_5_rollback_triggers_and_1203_regressions(self):
        patrol = V2Patrol(start_all_grace_s=60.0)
        v = {16572: VillageState(16572, "10", 1, 0, 0)}
        targets = {
            "1|1": TargetRecord("1|1", 1, 1, alliance_id=19, alliance_name="ASI"),
            "2|2": TargetRecord("2|2", 2, 2, alliance_name="KOALA"),
        }

        # Clean cycle -> NO rollback
        clean = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, gap_since_prev_s=660.0)],
            slots=[SlotRecord(16572, 1, "v2-dead-e20-50", 1, 3, 3, "3|3", troops={"t5": 2}, active=True)],
            villages=v, targets=targets,
        )
        self.assertFalse(clean.should_rollback)
        self.assertEqual(clean.errors, [])

        # Trigger 1: 16-minute Start-all gap (12:03 Patrol #1: 963s > 720s)
        r_gap = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, gap_since_prev_s=963.0)],
            slots=[], villages=v, targets=targets,
        )
        self.assertTrue(r_gap.should_rollback)
        self.assertTrue(any(f.code == "start_all_gap_exceeded" for f in r_gap.findings))

        # Trigger 2: Active oasis row not sent
        r_oasis = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, 660.0)],
            slots=[], villages=v, targets=targets, unsent_active_oasis_xys=["-112|108"],
        )
        self.assertTrue(r_oasis.should_rollback)

        # Trigger 3: Active row in holding list (12:03 Patrol #4: #2265 82|-67)
        r_hold = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, 660.0)],
            slots=[SlotRecord(16572, 2265, "觀察-holding", 1, 82, -67, "82|-67", troops={"t5": 2}, active=True)],
            villages=v, targets=targets,
        )
        self.assertTrue(r_hold.should_rollback)
        self.assertTrue(any(f.code == "active_row_in_holding_list" for f in r_hold.findings))

        # Trigger 4: Refused write / readback_mismatch
        r_ref = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, 660.0)],
            slots=[], villages=v, targets=targets,
            refused_writes=[{"role": "ListOrganizer", "action": "edit_slot_troops", "reason": "readback_mismatch"}],
        )
        self.assertTrue(r_ref.should_rollback)

        # Trigger 5: ASI & KOALA violation
        r_asi = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, 660.0)],
            slots=[SlotRecord(16572, 1, "v2-dead-e20-50", 1, 1, 1, "1|1", troops={"t5": 2}, active=True)],
            villages=v, targets=targets, demolished_xys=["2|2"],
        )
        self.assertTrue(r_asi.should_rollback)
        codes = {f.code for f in r_asi.findings}
        self.assertIn("asi_violation", codes)
        self.assertIn("koala_violation", codes)

        # Mixed list (12:03 Patrol #4: #2168)
        r_mix = patrol.check(
            send_history=[SendEvent(1000, True, 1.0, 660.0)],
            slots=[
                SlotRecord(16572, 2168, "v2-dead-e5-20", 1, 3, 3, "3|3", troops={"t5": 2}, active=True),
                SlotRecord(16572, 2168, "v2-dead-e5-20", 2, 4, 4, "4|4", troops={"t5": 2}, active=False),
            ],
            villages=v, targets=targets,
        )
        self.assertTrue(any(f.code == "mixed_active_inactive_list" for f in r_mix.findings))


if __name__ == "__main__":
    unittest.main()
