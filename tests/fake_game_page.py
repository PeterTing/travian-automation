"""Realistic FakeGamePage mimicking Travian T4.6 DOM and readback quirks.

Mimics:
  - Brand-new slot_id assigned on every move_slot (old slot_id becomes invalid).
  - Active state persisting across move_slot unless deactivated first (or optionally
    simulating a buggy UI that re-activates on move to test WriteGateway Step 4 recovery).
  - Configurable unit-type conversion readback_mismatch (e.g., #708 t1->t4 staying t1=396,
    #1743 t3->t5 staying t3=155).
  - Per-list sent/refused counts returned from press_start_all().
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeGamePage:
    lists: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    only_losses: dict[str, bool] = field(default_factory=dict)
    next_slot_id: int = 50000
    # Quirk switches
    preserve_active_on_move: bool = True
    force_active_after_move_once: set[str] = field(default_factory=set)
    reject_unit_type_change: bool = False
    fail_start_all: bool = False
    fail_start_all_readback: bool = False
    fail_set_active_readback: bool = False
    fail_only_losses_readback: bool = False
    fail_add_readback: bool = False
    fail_delete_readback: bool = False
    fail_movement_readback: bool = False
    # Telemetry
    start_all_presses: int = 0
    scouts_sent: list[tuple[int, str, str]] = field(default_factory=list)
    demolishes_sent: list[tuple[int, str, str, int, int]] = field(default_factory=list)
    clearings_sent: list[tuple[int, str, dict[str, int]]] = field(default_factory=list)

    def seed_slot(self, list_name: str, xy: str, troops: dict[str, int], *, active: bool = False, slot_id: int | None = None) -> int:
        sid = slot_id if slot_id is not None else self._alloc_id()
        self.lists.setdefault(list_name, []).append(
            {"slot_id": sid, "xy": xy, "troops": dict(troops), "active": active}
        )
        return sid

    def _alloc_id(self) -> int:
        self.next_slot_id += 1
        return self.next_slot_id

    def read_slot_by_xy(self, list_name: str, xy: str) -> dict[str, Any] | None:
        for sl in self.lists.get(list_name, []):
            if sl["xy"] == xy:
                return {"slot_id": sl["slot_id"], "xy": sl["xy"], "troops": dict(sl["troops"]), "active": bool(sl["active"])}
        return None

    def set_slot_active(self, list_name: str, slot_id: Any, active: bool) -> bool:
        for sl in self.lists.get(list_name, []):
            if sl["slot_id"] == slot_id:
                if not self.fail_set_active_readback:
                    sl["active"] = bool(active)
                return True
        return False

    def edit_slot_troops(self, list_name: str, slot_id: Any, troops: dict[str, int]) -> bool:
        for sl in self.lists.get(list_name, []):
            if sl["slot_id"] == slot_id:
                if self.reject_unit_type_change and set(sl["troops"].keys()) != set(troops.keys()):
                    # Mimic live 12:03 patrol bug (#708 t1->t4, #1743 t3->t5): dialog closes but DOM keeps old unit!
                    return True
                sl["troops"] = dict(troops)
                return True
        return False

    def move_slot(self, src_list: str, slot_id: Any, dst_list: str) -> bool:
        src = self.lists.get(src_list, [])
        for i, sl in enumerate(src):
            if sl["slot_id"] == slot_id:
                moved = src.pop(i)
                # Travian T4.6 always mints a brand-new slot_id on move!
                new_sid = self._alloc_id()
                new_active = bool(moved["active"]) if self.preserve_active_on_move else False
                if moved["xy"] in self.force_active_after_move_once:
                    self.force_active_after_move_once.remove(moved["xy"])
                    new_active = True
                self.lists.setdefault(dst_list, []).append(
                    {"slot_id": new_sid, "xy": moved["xy"], "troops": dict(moved["troops"]), "active": new_active}
                )
                return True
        return False

    def add_slot(self, list_name: str, xy: str, troops: dict[str, int], active: bool) -> Any:
        if self.fail_add_readback:
            return self._alloc_id()  # simulates UI returning success without persisting row
        return self.seed_slot(list_name, xy, troops, active=active)

    def delete_slot(self, list_name: str, slot_id: Any) -> bool:
        src = self.lists.get(list_name, [])
        for i, sl in enumerate(src):
            if sl["slot_id"] == slot_id:
                if not self.fail_delete_readback:
                    src.pop(i)
                return True
        return False

    def set_only_losses(self, list_name: str, enabled: bool) -> bool:
        if not self.fail_only_losses_readback:
            self.only_losses[list_name] = bool(enabled)
        return True

    def read_only_losses(self, list_name: str) -> bool:
        return bool(self.only_losses.get(list_name, False))

    def press_start_all(self) -> dict[str, Any]:
        self.start_all_presses += 1
        if self.fail_start_all:
            return {"ok": False, "per_list": {}}
        per_list: dict[str, dict[str, int]] = {}
        for lname, rows in self.lists.items():
            sent = sum(1 for r in rows if r["active"])
            per_list[lname] = {"sent": sent, "refused": 0}
        return {"ok": True, "per_list": per_list}

    def send_scout(self, source_vid: int, xy: str, mode: str) -> bool:
        self.scouts_sent.append((source_vid, xy, mode))
        return True

    def send_demolish(self, source_vid: int, xy: str, target_building: str, rams: int, catas: int) -> bool:
        self.demolishes_sent.append((source_vid, xy, target_building, rams, catas))
        return True

    def send_clearing(self, source_vid: int, xy: str, troops: dict[str, int]) -> bool:
        self.clearings_sent.append((source_vid, xy, dict(troops)))
        return True

    def read_outgoing_movement(self, source_vid: int, xy: str, kind: str) -> dict[str, Any] | None:
        if self.fail_movement_readback:
            return None
        if kind == "scout":
            for sv, txy, mode in reversed(self.scouts_sent):
                if sv == source_vid and txy == xy:
                    return {"found": True, "source_vid": sv, "xy": txy, "kind": kind, "mode": mode}
        elif kind == "demolish":
            for sv, txy, bld, rams, catas in reversed(self.demolishes_sent):
                if sv == source_vid and txy == xy:
                    return {"found": True, "source_vid": sv, "xy": txy, "kind": kind, "building": bld}
        elif kind == "clearing":
            for sv, txy, tr in reversed(self.clearings_sent):
                if sv == source_vid and txy == xy:
                    return {"found": True, "source_vid": sv, "xy": txy, "kind": kind, "troops": tr}
        return None

    def read_start_all_verification(self, per_list: dict[str, dict[str, int]]) -> dict[str, Any]:
        if self.fail_start_all_readback:
            return {"verified": False, "error": "start_all_readback_mismatch"}
        total_sent = sum(int(v.get("sent", 0)) for v in per_list.values())
        return {"verified": True, "total_sent": total_sent}

    def snapshot_by_list_xy(self) -> dict[tuple[str, str], dict[str, Any]]:
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for lname, rows in self.lists.items():
            for r in rows:
                out[(lname, r["xy"])] = dict(r)
        return out
