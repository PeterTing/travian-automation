"""Unit & acceptance tests for resumable batched oasis cutover, GamePort cache,
ceasefire recovery, and all 2026-12-31 patrol regression cases.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.fake_game_page import FakeGamePage
from travian.v2.ceasefire import run_ceasefire_recovery
from travian.v2.demolisher import Demolisher
from travian.v2.game_port import GamePort, V1Primitives
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, SlotRecord, TargetRecord, VillageState
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.quarantine import QuarantineHandler
from travian.v2.scouter import DiscoveryScouter
from travian.v2.write_gateway import RuleViolationError, WriteGateway

HUN = {"t4": 1, "t5": 1, "t6": 1}


class TestResumableBatchedCutover(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "cutover.json"
        total = {f"t{i}": 5000 for i in range(1, 7)}
        self.villages = {
            17314: VillageState(17314, "08", 7, -140, 152, dict(total), dict(total)),
            18818: VillageState(18818, "09-3C", 7, 184, 113, dict(total), dict(total)),
            11607: VillageState(11607, "00-1C", 6, -119, 106, dict(total), dict(total)),
        }
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)
        self.orch = V2Orchestrator(
            organizer=ListOrganizer(mode="same_unit"),
            gateway=self.gw,
            shadow_mode=False,
        )

    def _seed_rows(self) -> list[SlotRecord]:
        rows = []
        for i in range(1, 6):
            xy = f"{i}|10"
            sid = self.page.seed_slot("oasis-1", xy, {"t5": 1}, active=True, slot_id=i)
            rows.append(SlotRecord(17314, 483, "oasis-1", sid, i, 10, xy, distance=10.0, troops={"t5": 1}, active=True, is_oasis=True))
        return rows

    def test_batched_cutover_resumes_from_started_and_completes(self) -> None:
        slots = self._seed_rows()
        # Batch 1: only 2 rows
        r1 = self.orch.run_oasis_cutover(
            villages=self.villages, slots=slots, targets={}, oasis_meta={},
            ledger_path=str(self.ledger), resume=True, max_rows=2,
        )
        self.assertEqual(r1["status"], "in_progress")
        self.assertEqual(len(r1["verified"]), 2)
        self.assertEqual(r1["remaining"], 3)

        # Simulate stale 'attempted' entry on row 3 that already succeeded in game
        led = json.loads(self.ledger.read_text())
        k3 = "17314:483:3:3|10"
        led["rows"][k3] = {"status": "attempted", "before": {"t5": 1}, "after": HUN}
        led["status"] = "started"
        self.ledger.write_text(json.dumps(led))
        self.page.edit_slot_troops("oasis-1", 3, HUN)

        # Refresh slots from page and resume remaining rows
        for s in slots:
            s.troops = dict(self.page.read_slot_by_xy(s.list_name, s.xy)["troops"])
        r2 = self.orch.run_oasis_cutover(
            villages=self.villages, slots=slots, targets={}, oasis_meta={},
            ledger_path=str(self.ledger), resume=True, max_rows=10,
        )
        self.assertEqual(r2["status"], "completed")
        self.assertEqual(r2["remaining"], 0)
        for s in slots:
            self.assertEqual(self.page.read_slot_by_xy(s.list_name, s.xy)["troops"], HUN)

        # Once completed, resuming again MUST still be refused
        with self.assertRaises(RuleViolationError):
            self.orch.run_oasis_cutover(
                villages=self.villages, slots=slots, targets={}, oasis_meta={},
                ledger_path=str(self.ledger), resume=True, max_rows=5,
            )


class TestGamePortSlotsCache(unittest.TestCase):
    def test_pre_edit_read_uses_cache_and_post_edit_refreshes(self) -> None:
        calls = {"list": 0}
        state = {"troops": {"t5": 1}}

        def fake_list(_page):
            calls["list"] += 1
            return [{
                "list_id": 483, "name": "oasis-1", "village_id": 17314, "only_losses": True,
                "slots": [{"slot_id": 1, "x": 1, "y": 1, "troops": dict(state["troops"]), "active": True, "target_type": "3"}],
            }]

        def fake_edit(_page, _lid, _sid, target_map):
            state["troops"] = dict(target_map)
            return True, "ok"

        prims = V1Primitives(list_farm_lists=fake_list, edit_slot_troops_ui=fake_edit)
        port = GamePort(page=object(), shadow_mode=False, primitives=prims)
        port.fetch_live_farm_lists(refresh=False)
        self.assertEqual(calls["list"], 1)

        # Pre-edit read_slot_by_xy hits cache (0 extra DOM parses)
        row = port.read_slot_by_xy("oasis-1", "1|1")
        self.assertEqual(row["troops"], {"t5": 1})
        self.assertEqual(calls["list"], 1)

        # After edit, _needs_refresh is True -> read_slot_by_xy MUST do a real live readback
        port.edit_slot_troops("oasis-1", 1, HUN)
        row2 = port.read_slot_by_xy("oasis-1", "1|1")
        self.assertEqual(row2["troops"], HUN)
        self.assertEqual(calls["list"], 2)


class TestCeasefireRecoveryAndPatrolCases(unittest.TestCase):
    def setUp(self) -> None:
        total = {f"t{i}": 2000 for i in range(1, 7)}
        self.villages = {
            17314: VillageState(17314, "08", 7, -140, 152, dict(total), dict(total)),
            11607: VillageState(11607, "00-1C", 6, -119, 106, dict(total), dict(total)),
            7739: VillageState(7739, "21-2C", 8, 76, -73, {"t4": 400, "t6": 400}, {"t4": 400, "t6": 400}),
        }
        self.page = FakeGamePage()
        self.gw = WriteGateway(self.page)
        self.orch = V2Orchestrator(
            organizer=ListOrganizer(mode="same_unit"),
            gateway=self.gw,
            shadow_mode=False,
        )

    def test_ceasefire_recovery_clears_or_deactivates_and_skips_disabled(self) -> None:
        s1 = self.page.seed_slot("oasis-1", "-139|152", HUN, active=True, slot_id=1)
        s2 = self.page.seed_slot("oasis-1", "-138|152", HUN, active=True, slot_id=2)
        s_dis = self.page.seed_slot("00-oasis", "-127|112", {"t5": 1, "t6": 1}, active=True, slot_id=3)
        slots = [
            SlotRecord(17314, 483, "oasis-1", s1, -139, 152, "-139|152", distance=1.0, troops=dict(HUN), active=True, is_oasis=True),
            SlotRecord(17314, 483, "oasis-1", s2, -138, 152, "-138|152", distance=2.0, troops=dict(HUN), active=True, is_oasis=True),
            SlotRecord(11607, 999, "00-oasis", s_dis, -127, 112, "-127|112", distance=10.0, troops={"t5": 1, "t6": 1}, active=True, is_oasis=True),
        ]
        om = {
            "-139|152": OasisMeta("-139|152", "clay"),
            "-138|152": OasisMeta("-138|152", "crop"),
            "-127|112": OasisMeta("-127|112", "crop"),
        }
        res = run_ceasefire_recovery(
            gateway=self.gw,
            orchestrator=self.orch,
            villages=self.villages,
            slots=slots,
            targets={},
            oasis_meta=om,
            max_clearing_waves=1,
        )
        self.assertEqual(res.clearing_dispatched, 1)
        self.assertEqual(res.oases_kept_active_cleared, 1)
        self.assertEqual(res.oases_deactivated_for_queue, 1)
        self.assertEqual(res.disabled_skipped, 1)
        # Second oasis deactivated and queued
        self.assertIsNone(self.page.read_slot_by_xy("oasis-1", "-138|152"))
        self.assertFalse(self.page.read_slot_by_xy("v2-oasis-pending-clear", "-138|152")["active"])
        self.assertEqual(len(self.orch.clearing_queue), 1)

    def test_patrol_case_disabled_00_1c_clearing_refused(self) -> None:
        with self.assertRaises(RuleViolationError):
            self.gw.send_clearing(
                "ListOrganizer",
                source_village=self.villages[11607],
                xy="-127|112",
                troops={"t6": 61, "t5": 1},
            )

    def test_patrol_case_oasis_troops_overwrite_to_t6_4_refused(self) -> None:
        sid = self.page.seed_slot("oasis-1", "-139|152", HUN, active=True, slot_id=10)
        with self.assertRaises(RuleViolationError):
            self.gw.edit_slot_troops(
                "ListOrganizer",
                list_name="oasis-1",
                xy="-139|152",
                troops={"t6": 4},
                village=self.villages[17314],
            )
        self.assertEqual(self.page.read_slot_by_xy("oasis-1", "-139|152")["troops"], HUN)

    def test_patrol_case_clearing_confirm_not_clicked_detected_by_readback(self) -> None:
        # Simulate send_clearing returning True while rally point has NO outgoing movement
        self.page.read_outgoing_movement = lambda *_a, **_k: None  # type: ignore[assignment]
        res = self.gw.send_clearing(
            "ListOrganizer",
            source_village=self.villages[17314],
            xy="-145|162",
            troops={"t4": 50},
        )
        self.assertFalse(res.ok)
        self.assertIn("readback", res.reason)

    def test_patrol_case_duplicate_scout_prevented_by_cooldown(self) -> None:
        scouter = DiscoveryScouter(gateway=self.gw)
        tgt = TargetRecord(xy="160|-73", x=160, y=-73, village_id=5001, player_id=99)
        scouter.enqueue_candidate(tgt.xy)
        r1 = scouter.dispatch_two_waves(scout_village=self.villages[17314], targets=[tgt], now=1000.0)
        r2 = scouter.dispatch_two_waves(scout_village=self.villages[17314], targets=[tgt], now=1060.0)
        self.assertEqual(len(r1), 2)
        self.assertEqual(len(r2), 0)

    def test_patrol_case_koala_demolish_blocked_and_natars_allowed(self) -> None:
        dem = Demolisher(gateway=self.gw)
        koala = TargetRecord(xy="110|97", x=110, y=97, village_id=6001, player_id=113, alliance_name="KOALA", wall=5, has_def=False)
        natars = TargetRecord(xy="110|98", x=110, y=98, village_id=6002, player_id=1, is_natars=True, wall=5, has_def=False)
        pk = dem.plan_and_dispatch(source_village=self.villages[17314], target=koala)
        self.assertEqual(pk.action, "skip_koala")
        pn = dem.plan_and_dispatch(source_village=self.villages[17314], target=natars)
        self.assertEqual(pn.action, "send_demolish")