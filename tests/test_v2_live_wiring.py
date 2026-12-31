"""Unit tests for Stage 4 v2 live wiring, multi-village GamePort, and WriteGateway.ensure_list."""
from __future__ import annotations

import os
import queue
import unittest
from unittest.mock import patch

from travian.inflight import Inflight
from travian.schedule import enqueue_due
from travian.v2.action_log import ActionLogger
from travian.v2.game_port import GamePort, V1Primitives
from travian.v2.list_organizer import ListOrganizer
from travian.v2.live_runner import V1_SUPPRESSED_AUTOMATIONS, is_v2_live_enabled
from travian.v2.models import SlotRecord, VillageState
from travian.v2.orchestrator import V2Orchestrator
from travian.v2.write_gateway import RuleViolationError, WriteGateway


class _MultiVillageFakePort:
    _active_village_id: int | None = None

    def __init__(self) -> None:
        self.lists: dict[tuple[int, str], list[dict]] = {}
        self.only_losses: dict[tuple[int, str], bool] = {}
        self.created: list[tuple[int, str, bool]] = []
        self._next_id = 100

    def has_list(self, village_id: int, list_name: str) -> bool:
        return (int(village_id), list_name) in self.lists

    def create_list(self, village_id: int, list_name: str, *, only_losses: bool = True) -> int:
        key = (int(village_id), list_name)
        self.lists.setdefault(key, [])
        self.only_losses[key] = bool(only_losses)
        self.created.append((int(village_id), list_name, bool(only_losses)))
        return len(self.created)

    def read_only_losses(self, list_name: str) -> bool:
        return bool(self.only_losses.get((int(self._active_village_id or 0), list_name), False))

    def set_only_losses(self, list_name: str, enabled: bool) -> bool:
        self.only_losses[(int(self._active_village_id or 0), list_name)] = bool(enabled)
        return True

    def read_slot_by_xy(self, list_name: str, xy: str) -> dict | None:
        for sl in self.lists.get((int(self._active_village_id or 0), list_name), []):
            if sl["xy"] == xy:
                return dict(sl)
        return None

    def set_slot_active(self, list_name: str, slot_id, active: bool) -> bool:
        for sl in self.lists.get((int(self._active_village_id or 0), list_name), []):
            if sl["slot_id"] == slot_id:
                sl["active"] = bool(active)
                return True
        return False

    def move_slot(self, src_list: str, slot_id, dst_list: str) -> bool:
        vid = int(self._active_village_id or 0)
        src = self.lists.get((vid, src_list), [])
        for i, sl in enumerate(src):
            if sl["slot_id"] == slot_id:
                moved = dict(src.pop(i))
                self._next_id += 1
                moved["slot_id"] = self._next_id
                self.lists.setdefault((vid, dst_list), []).append(moved)
                return True
        return False

    def edit_slot_troops(self, list_name: str, slot_id, troops: dict[str, int]) -> bool:
        for sl in self.lists.get((int(self._active_village_id or 0), list_name), []):
            if sl["slot_id"] == slot_id:
                sl["troops"] = dict(troops)
                return True
        return False


class TestV2LiveWiring(unittest.TestCase):
    def test_v2_live_suppresses_v1_farm_automations(self) -> None:
        cfg = {
            "automations": {
                k: {"enabled": True, "interval_min": 60, "interval_max": 60}
                for k in ("farm_list", "oasis_clear", "farm_trim", "dead_farm", "report_collector", "build", "adventure", "tasks")
            },
            "clocks": {},
            "allow_chat_ids": [],
        }
        tasks: queue.Queue = queue.Queue()
        inflight = Inflight()
        with patch.dict(os.environ, {"TRAVIAN_V2_LIVE": "1"}), \
             patch("travian.schedule.load", return_value=cfg), \
             patch("travian.schedule.update"):
            self.assertTrue(is_v2_live_enabled())
            enqueue_due(tasks, inflight, now=1_000_000.0)
        queued = []
        while not tasks.empty():
            queued.append(tasks.get_nowait()["requester"]["name"])
        for suppressed in V1_SUPPRESSED_AUTOMATIONS:
            self.assertNotIn(suppressed, queued)
        self.assertIn("report_collector", queued)

    def test_game_port_disambiguates_same_list_name_across_villages(self) -> None:
        raw = [
            {
                "id": 1001, "list_id": 1001, "name": "oasis-wood-crop", "village_id": 18268,
                "only_losses": True,
                "slots": [{"slot_id": 1, "x": 10, "y": 10, "troops": {"t4": 1, "t5": 1, "t6": 1}, "active": True}],
            },
            {
                "id": 2002, "list_id": 2002, "name": "oasis-wood-crop", "village_id": 18256,
                "only_losses": False,
                "slots": [{"slot_id": 2, "x": 20, "y": 20, "troops": {"t4": 1, "t5": 1, "t6": 1}, "active": False}],
            },
        ]
        prim = V1Primitives(list_farm_lists=lambda _p: raw)
        port = GamePort(page=object(), shadow_mode=True, primitives=prim)
        port.fetch_live_farm_lists(refresh=False)
        self.assertEqual(port._resolve_list_id("oasis-wood-crop", village_id=18268), 1001)
        self.assertEqual(port._resolve_list_id("oasis-wood-crop", village_id=18256), 2002)
        port._active_village_id = 18268
        self.assertTrue(port.read_only_losses("oasis-wood-crop"))
        self.assertEqual(port.read_slot_by_xy("oasis-wood-crop", "10|10")["list_id"], 1001)
        port._active_village_id = 18256
        self.assertFalse(port.read_only_losses("oasis-wood-crop"))
        self.assertIsNone(port.read_slot_by_xy("oasis-wood-crop", "10|10"))

    def test_ensure_list_blocks_disabled_village_00_1c(self) -> None:
        fake = _MultiVillageFakePort()
        gw = WriteGateway(page=fake, action_logger=ActionLogger())
        v00 = VillageState(village_id=11607, name="00-1C", x=0, y=0, tribe=1, home_troops={}, total_troops={})
        with self.assertRaises(RuleViolationError):
            gw.ensure_list("ListOrganizer", village=v00, list_name="v2-dead-e50+")
        self.assertEqual(fake.created, [])

    def test_orchestrator_creates_missing_v2_list_before_move(self) -> None:
        fake = _MultiVillageFakePort()
        fake.lists[(18268, "old-dead")] = [
            {"slot_id": 11, "xy": "2|0", "troops": {"t5": 2}, "active": True, "is_oasis": False}
        ]
        fake.only_losses[(18268, "old-dead")] = True
        gw = WriteGateway(page=fake, action_logger=ActionLogger())
        orch = V2Orchestrator(
            organizer=ListOrganizer(mode="same_unit"),
            gateway=gw,
            shadow_mode=False,
        )
        v = VillageState(village_id=18268, name="02", x=0, y=0, tribe=3, home_troops={"t5": 50}, total_troops={"t5": 50})
        slots = [
            SlotRecord(
                village_id=18268, list_id=1, list_name="old-dead", slot_id=11,
                x=2, y=0, xy="2|0", target_name="t", distance=2.0,
                troops={"t5": 2}, haul=140, booty_max=140, icon=1, active=True, is_oasis=False,
            )
        ]
        rep = orch.run_cycle(villages={18268: v}, slots=slots, targets={}, oasis_meta={}, raid_stats={})
        self.assertEqual(rep.writes_failed, 0)
        self.assertTrue(len(fake.created) >= 1)
        self.assertTrue(all(ol for _, _, ol in fake.created))


if __name__ == "__main__":
    unittest.main()
