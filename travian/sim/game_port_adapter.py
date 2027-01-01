"""SimGamePage: implements the exact GamePageAdapter interface backed by TravianSimWorld.

Allows v2 production code (WriteGateway, Sender, ListOrganizer, QuarantineHandler,
DiscoveryScouter, Demolisher, V2Orchestrator, run_ceasefire_recovery) to run directly
against the high-fidelity offline simulator without modifying a single line of v2 logic.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from travian.sim.mechanics import torus_distance
from travian.sim.world import SimFarmList, SimSlot, TravianSimWorld
from travian.v2.models import SlotRecord, VillageState


class SimGamePage:
    """Drop-in GamePageAdapter backed by TravianSimWorld."""

    def __init__(self, world: TravianSimWorld, *, shadow_mode: bool = False) -> None:
        self.world = world
        self.shadow_mode = shadow_mode
        self._active_village_id: int | None = None

    def set_active_village(self, village_id: int | None) -> None:
        self._active_village_id = int(village_id) if village_id is not None else None

    def _find_list(self, list_name: str, village_id: int | None = None) -> SimFarmList | None:
        vid = village_id if village_id is not None else self._active_village_id
        for fl in self.world.farm_lists.values():
            if fl.name == list_name and (vid is None or fl.village_id == int(vid)):
                return fl
        return None

    def fetch_live_farm_lists(self, *, refresh: bool = True) -> list[SlotRecord]:
        out: list[SlotRecord] = []
        for fl in self.world.farm_lists.values():
            v = self.world.villages.get(fl.village_id)
            for sl in fl.slots.values():
                dist = torus_distance(v.x, v.y, sl.x, sl.y) if v is not None else 0.0
                icon = 1 if sl.last_sword == "green" else (2 if sl.last_sword == "yellow" else 3)
                out.append(SlotRecord(
                    village_id=fl.village_id,
                    list_id=fl.list_id,
                    list_name=fl.name,
                    slot_id=sl.slot_id,
                    x=sl.x,
                    y=sl.y,
                    xy=sl.xy,
                    target_name=sl.target_name,
                    distance=dist,
                    troops=dict(sl.troops),
                    active=bool(sl.active),
                    icon=icon,
                    haul=sl.last_haul,
                    booty_max=sl.last_carry,
                    is_oasis=sl.is_oasis,
                ))
        return out

    def fetch_live_villages(self) -> dict[int, VillageState]:
        inflight_clear: dict[int, dict[str, int]] = {}
        for mv in self.world.movements:
            if mv.kind == "clearing" and not mv.returned:
                c = inflight_clear.setdefault(mv.source_vid, {})
                for u, n in mv.troops.items():
                    c[u] = c.get(u, 0) + int(n)
        out: dict[int, VillageState] = {}
        for vid, v in self.world.villages.items():
            out[vid] = VillageState(
                village_id=vid,
                name=v.name,
                tribe=v.tribe,
                x=v.x,
                y=v.y,
                home_troops=dict(v.home_troops),
                total_troops=dict(v.total_troops),
                clearing_inflight=dict(inflight_clear.get(vid, {})),
                tournament_level=v.tournament_level,
                artifact_factor=v.artifact_factor,
            )
        return out

    # ---------------- GamePageAdapter contract ----------------

    def read_slot_by_xy(self, list_name: str, xy: str) -> dict[str, Any] | None:
        fl = self._find_list(list_name)
        if fl is None:
            return None
        for sl in fl.slots.values():
            if sl.xy == xy:
                return {
                    "slot_id": sl.slot_id,
                    "xy": sl.xy,
                    "troops": dict(sl.troops),
                    "active": bool(sl.active),
                    "is_oasis": bool(sl.is_oasis),
                    "village_id": fl.village_id,
                    "list_id": fl.list_id,
                }
        return None

    def set_slot_active(self, list_name: str, slot_id: Any, active: bool) -> bool:
        fl = self._find_list(list_name)
        if fl is None or int(slot_id) not in fl.slots:
            return False
        fl.slots[int(slot_id)].active = bool(active)
        return True

    def edit_slot_troops(self, list_name: str, slot_id: Any, troops: dict[str, int]) -> bool:
        fl = self._find_list(list_name)
        if fl is None or int(slot_id) not in fl.slots:
            return False
        fl.slots[int(slot_id)].troops = {u: int(n) for u, n in troops.items() if int(n) > 0}
        return True

    def move_slot(self, src_list: str, slot_id: Any, dst_list: str) -> bool:
        src = self._find_list(src_list)
        if src is None or int(slot_id) not in src.slots:
            return False
        dst = self._find_list(dst_list, village_id=src.village_id)
        if dst is None:
            lid = self.world._next_list_id
            self.world._next_list_id += 1
            dst = SimFarmList(list_id=lid, village_id=src.village_id, name=dst_list, only_losses=True)
            self.world.farm_lists[lid] = dst
        sl = src.slots.pop(int(slot_id))
        sl.list_id = dst.list_id
        sl.list_name = dst.name
        dst.slots[sl.slot_id] = sl
        return True

    def add_slot(self, list_name: str, xy: str, troops: dict[str, int], active: bool) -> Any:
        fl = self._find_list(list_name)
        if fl is None:
            vid = self._active_village_id or next(iter(self.world.villages))
            lid = self.world._next_list_id
            self.world._next_list_id += 1
            fl = SimFarmList(list_id=lid, village_id=vid, name=list_name, only_losses=True)
            self.world.farm_lists[lid] = fl
        sid = self.world._next_slot_id
        self.world._next_slot_id += 1
        x, y = map(int, xy.split("|"))
        is_oasis = xy in self.world.oases
        fl.slots[sid] = SimSlot(
            slot_id=sid, list_id=fl.list_id, village_id=fl.village_id,
            list_name=fl.name, x=x, y=y,
            troops={u: int(n) for u, n in troops.items() if int(n) > 0},
            active=bool(active), is_oasis=is_oasis,
        )
        return sid

    def delete_slot(self, list_name: str, slot_id: Any) -> bool:
        fl = self._find_list(list_name)
        if fl is None or int(slot_id) not in fl.slots:
            return False
        del fl.slots[int(slot_id)]
        return True

    def ensure_list(self, village_id: int, list_name: str, *, only_losses: bool = True) -> int | None:
        fl = self._find_list(list_name, village_id=village_id)
        if fl is not None:
            return fl.list_id
        lid = self.world._next_list_id
        self.world._next_list_id += 1
        self.world.farm_lists[lid] = SimFarmList(
            list_id=lid, village_id=int(village_id), name=list_name, only_losses=bool(only_losses)
        )
        return lid

    def create_list(self, village_id_or_name: Any, list_name: str | None = None, *, only_losses: bool = True) -> bool:
        if list_name is None:
            vid = self._active_village_id or next(iter(self.world.villages))
            lname = str(village_id_or_name)
        else:
            vid = int(village_id_or_name)
            lname = str(list_name)
        return self.ensure_list(vid, lname, only_losses=only_losses) is not None

    def delete_list(self, list_name: str) -> bool:
        fl = self._find_list(list_name)
        if fl is None:
            return False
        del self.world.farm_lists[fl.list_id]
        return True

    def read_list_meta(self, list_name: str) -> dict[str, Any] | None:
        fl = self._find_list(list_name)
        if fl is None:
            return None
        return {"list_id": fl.list_id, "name": fl.name, "village_id": fl.village_id, "only_losses": fl.only_losses}

    def list_exists(self, list_name: str) -> bool:
        return self._find_list(list_name) is not None

    def read_only_losses(self, list_name: str) -> bool | None:
        fl = self._find_list(list_name)
        return fl.only_losses if fl is not None else None

    def set_only_losses(self, list_name: str, only_losses: bool) -> bool:
        fl = self._find_list(list_name)
        if fl is None:
            return False
        fl.only_losses = bool(only_losses)
        return True

    @contextmanager
    def exclude_start_all_lists(self, excluded):
        previous = getattr(self, "_excluded_start_all", set())
        self._excluded_start_all = {int(x) for x in excluded}
        try:
            yield
        finally:
            self._excluded_start_all = previous

    def press_start_all(self) -> tuple[bool, dict[str, dict[str, int]]]:
        per_list: dict[str, dict[str, int]] = {}
        for fl in self.world.farm_lists.values():
            v = self.world.villages.get(fl.village_id)
            if v is None or v.disabled:
                continue
            if int(fl.list_id) in getattr(self, "_excluded_start_all", set()):
                continue
            active_slots = [sl for sl in fl.slots.values() if sl.active]
            if not active_slots:
                continue
            sent = 0
            refused = 0
            for sl in active_slots:
                mv = self.world.dispatch_movement(
                    kind="raid",
                    source_vid=fl.village_id,
                    target_xy=sl.xy,
                    troops=sl.troops,
                    list_id=fl.list_id,
                    slot_id=sl.slot_id,
                )
                if mv is not None:
                    sent += 1
                    self.world.total_raids_sent += 1
                else:
                    refused += 1
                    self.world.total_raids_refused += 1
            per_list[str(fl.list_id)] = {
                "raids_sent": sent,
                "targets_total": sent + refused,
                "sent": sent,
                "refused": refused,
            }
        return True, per_list

    def read_start_all_verification(self, per_list: dict[str, dict[str, int]]) -> dict[str, Any]:
        total_sent = sum(int(v.get("sent", 0)) for v in per_list.values())
        total_refused = sum(int(v.get("refused", 0)) for v in per_list.values())
        return {
            "verified": total_sent > 0 or not per_list,
            "total_sent": total_sent,
            "total_refused": total_refused,
            "lists": len(per_list),
        }

    def send_scout(self, source_vid: int, xy: str, mode: str, count: int = 1) -> bool:
        v = self.world.villages.get(source_vid)
        if v is None:
            return False
        scout_unit = {1: "t4", 2: "t4", 3: "t3", 6: "t4", 7: "t3", 8: "t2"}.get(v.tribe, "t4")
        kind = "scout_res" if mode == "resources" else "scout_def"
        mv = self.world.dispatch_movement(kind=kind, source_vid=source_vid, target_xy=xy, troops={scout_unit: int(count)})
        return mv is not None

    def send_demolish(self, source_vid: int, xy: str, target_building: Any, rams: int = 0, catas: int = 0) -> bool:
        if isinstance(target_building, dict):
            troops = dict(target_building)
        else:
            troops = {"t4": 20}
            if int(rams) > 0:
                troops["t7"] = int(rams)
            if int(catas) > 0:
                troops["t8"] = int(catas)
        mv = self.world.dispatch_movement(kind="demolish", source_vid=source_vid, target_xy=xy, troops=troops)
        return mv is not None

    def send_clearing(self, source_vid: int, xy: str, troops: dict[str, int]) -> bool:
        mv = self.world.dispatch_movement(kind="clearing", source_vid=source_vid, target_xy=xy, troops=troops)
        return mv is not None

    def read_outgoing_movement(self, source_vid: int, xy: str, kind: str) -> dict[str, Any] | None:
        for mv in reversed(self.world.movements):
            if mv.source_vid == source_vid and mv.target_xy == xy and not mv.resolved_arrival:
                return {"source_vid": source_vid, "xy": xy, "kind": kind, "found": True, "movement_id": mv.movement_id}
        return None
