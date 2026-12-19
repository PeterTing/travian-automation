"""Dynamic efficiency-tiered & probe-first farm-list diff planner for dead farms.

Maps newly scouted targets into a probe list (e.g. auto-dead-probe) to measure real
raid efficiency first; once real raid metrics are collected, promotes profitable
targets into efficiency bucket lists (e.g. auto-dead-1-10, auto-dead-10-20,
auto-dead-20+), keeps un-scouted targets in auto-dead-pending (inactive), and routes
failed/red/yellow/unprofitable targets to auto-dead-failed (active=False).
"""

from __future__ import annotations

from dataclasses import dataclass

from travian.modules.dead_farm_map import DeadFarmStore
from travian.modules.dead_farm_planner import DeadFarmOption
from travian.modules.dead_farm_scout import (
    STATE_ACTIVE,
    STATE_CANDIDATE,
    STATE_PAUSED_UNPROFITABLE,
    STATE_SCOUT_DEF_QUEUED,
    STATE_SCOUT_FAILED_INACTIVE,
    STATE_SCOUT_RES_QUEUED,
    STATE_SCOUTED_READY,
)
from travian.modules.runtime_config import parse_efficiency_buckets


def _fmt_edge(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else f"{val:g}"


def bucket_list_name(low: float, high: float | None, *, prefix: str = "auto-dead") -> str:
    base = prefix.strip("-") or "auto-dead"
    if high is None:
        return f"{base}-{_fmt_edge(low)}+"
    return f"{base}-{_fmt_edge(low)}-{_fmt_edge(high)}"


def efficiency_bucket_names(raw_buckets: str, *, prefix: str = "auto-dead") -> list[str]:
    return [
        bucket_list_name(low, high, prefix=prefix)
        for low, high in parse_efficiency_buckets(raw_buckets)
    ]


def assign_efficiency_bucket(
    efficiency_ratio: float,
    raw_buckets: str,
    *,
    prefix: str = "auto-dead",
) -> str | None:
    """Return the deterministic bot-managed farm-list name for efficiency_ratio."""
    val = float(efficiency_ratio)
    buckets = parse_efficiency_buckets(raw_buckets)
    for low, high in buckets:
        if high is None:
            if val >= low:
                return bucket_list_name(low, None, prefix=prefix)
        elif low <= val < high:
            return bucket_list_name(low, high, prefix=prefix)
    return None


@dataclass(frozen=True)
class TieredSlotAction:
    action: str  # "add" | "move" | "update_troops" | "deactivate" | "noop"
    village_id: int
    x: int
    y: int
    from_list: str | None
    to_list: str
    unit: str | None
    troops: int
    active: bool
    efficiency_ratio: float | None
    reason: str


@dataclass(frozen=True)
class TieredSyncPlan:
    lists_to_create: list[str]
    actions: list[TieredSlotAction]


def build_tiered_sync_plan(
    store: DeadFarmStore,
    server: str,
    *,
    allocations: list[DeadFarmOption] = (),
    probe_allocations: list[DeadFarmOption] = (),
    unprofitable_village_ids: set[int] | list[int] = (),
    existing_list_names: set[str] | list[str] = (),
    existing_slots_by_vid: dict[int, dict] | None = None,
    efficiency_buckets: str = "1-10,10-20,20+",
    pending_list_name: str = "auto-dead-pending",
    probe_list_name: str = "auto-dead-probe",
    failed_list_name: str = "auto-dead-failed",
    list_prefix: str = "auto-dead",
    target_village_ids: set[int] | None = None,
    excluded_coords: set[tuple[int, int]] | None = None,
    trust_live_slots: bool = False,
    excluded_village_ids: set[int] | None = None,
) -> TieredSyncPlan:
    """Compute deterministic farm-list create/add/move/update/deactivate diff plan."""
    alloc_by_vid = {opt.target_village_id: opt for opt in allocations}
    probe_by_vid = {opt.target_village_id: opt for opt in probe_allocations}
    unprofitable_set = {int(v) for v in unprofitable_village_ids}
    existing_lists = {str(n) for n in existing_list_names}
    has_live_slots = bool(trust_live_slots) and existing_slots_by_vid is not None
    slots_map = existing_slots_by_vid or {}
    excl = {(int(cx), int(cy)) for cx, cy in (excluded_coords or set())}

    needed_lists: set[str] = set()
    actions: list[TieredSlotAction] = []

    for target in store.list_targets(server):
        vid = int(target["village_id"])
        if target_village_ids is not None and vid not in target_village_ids:
            continue
        x, y = int(target["x"]), int(target["y"])
        if (x, y) in excl:
            continue
        excl_vids = excluded_village_ids or set()
        state = str(target["state"])
        cur_slot = slots_map.get(vid)
        if has_live_slots:
            cur_list = cur_slot.get("list_name") if cur_slot else None
            cur_active = bool(cur_slot.get("active")) if cur_slot is not None else False
            cur_unit = cur_slot.get("unit") if cur_slot else None
            cur_troops = int(cur_slot.get("troops") or 0) if cur_slot else 0
        else:
            cur_list = (cur_slot.get("list_name") if cur_slot else None) or target.get("farm_list_name")
            cur_active = bool(cur_slot.get("active")) if cur_slot is not None else (state == STATE_ACTIVE)
            cur_unit = cur_slot.get("unit") if cur_slot else target.get("assigned_unit")
            cur_troops = int(cur_slot.get("troops") or 0) if cur_slot else int(target.get("assigned_troops") or 0)

        # 0. Excluded alliance/player -> deactivate if active in managed list, never add
        if vid in excl_vids:
            if cur_list and cur_active:
                actions.append(TieredSlotAction(
                    action="deactivate",
                    village_id=vid,
                    x=x,
                    y=y,
                    from_list=cur_list,
                    to_list=cur_list,
                    unit=cur_unit,
                    troops=cur_troops,
                    active=False,
                    efficiency_ratio=None,
                    reason="excluded_alliance_or_player",
                ))
            continue

        # 1. Failed scout / red or yellow sword -> auto-dead-failed (active=False)
        if state == STATE_SCOUT_FAILED_INACTIVE:
            needed_lists.add(failed_list_name)
            if cur_list == failed_list_name and not cur_active:
                act = "noop"
            elif cur_list and cur_list != failed_list_name:
                act = "move"
            elif cur_list == failed_list_name and cur_active:
                act = "deactivate"
            else:
                act = "add"
            actions.append(TieredSlotAction(
                action=act,
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=failed_list_name,
                unit=cur_unit,
                troops=cur_troops,
                active=False,
                efficiency_ratio=None,
                reason=str(target.get("fail_reason") or "scout_failed_inactive"),
            ))
            continue

        # 2. Unprofitable -> deactivate & move to failed_list_name (active=False)
        if vid in unprofitable_set or state == STATE_PAUSED_UNPROFITABLE:
            needed_lists.add(failed_list_name)
            if cur_list == failed_list_name and not cur_active:
                act = "noop"
            elif cur_list and cur_list != failed_list_name:
                act = "move"
            elif cur_list == failed_list_name and cur_active:
                act = "deactivate"
            else:
                act = "add"
            actions.append(TieredSlotAction(
                action=act,
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=failed_list_name,
                unit=cur_unit,
                troops=cur_troops,
                active=False,
                efficiency_ratio=None,
                reason="unprofitable_below_crop_upkeep",
            ))
            continue

        # 3. Probe-first stage: measure real efficiency before placing into final tier
        if vid in probe_by_vid:
            opt = probe_by_vid[vid]
            needed_lists.add(probe_list_name)
            if cur_list is None:
                act = "add"
            elif cur_list != probe_list_name:
                act = "move"
            elif (not cur_active) or cur_unit != opt.unit or cur_troops != opt.wave_troops:
                act = "update_troops"
            else:
                act = "noop"
            actions.append(TieredSlotAction(
                action=act,
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=probe_list_name,
                unit=opt.unit,
                troops=opt.wave_troops,
                active=True,
                efficiency_ratio=opt.efficiency_ratio,
                reason="probe_measure_efficiency",
            ))
            continue

        # 4. Allocated profitable dead farm (real efficiency measured) -> efficiency tier list
        if vid in alloc_by_vid:
            opt = alloc_by_vid[vid]
            tier_list = assign_efficiency_bucket(opt.efficiency_ratio, efficiency_buckets, prefix=list_prefix)
            if tier_list is None:
                needed_lists.add(failed_list_name)
                act = "move" if (cur_list and cur_list != failed_list_name) else ("deactivate" if cur_active else "add")
                actions.append(TieredSlotAction(
                    action=act,
                    village_id=vid,
                    x=x,
                    y=y,
                    from_list=cur_list,
                    to_list=failed_list_name,
                    unit=opt.unit,
                    troops=opt.wave_troops,
                    active=False,
                    efficiency_ratio=opt.efficiency_ratio,
                    reason="below_min_efficiency_bucket",
                ))
                continue

            needed_lists.add(tier_list)
            if cur_list is None:
                act = "add"
            elif cur_list != tier_list:
                act = "move"
            elif (not cur_active) or cur_unit != opt.unit or cur_troops != opt.wave_troops:
                act = "update_troops"
            else:
                act = "noop"
            actions.append(TieredSlotAction(
                action=act,
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=tier_list,
                unit=opt.unit,
                troops=opt.wave_troops,
                active=True,
                efficiency_ratio=opt.efficiency_ratio,
                reason=f"tier_assigned:{tier_list}",
            ))
            continue

        # 5. Candidate / scouting / scouted_ready without allocation -> pending list (active=False)
        if state in (STATE_CANDIDATE, STATE_SCOUT_DEF_QUEUED, STATE_SCOUT_RES_QUEUED, STATE_SCOUTED_READY, STATE_ACTIVE):
            needed_lists.add(pending_list_name)
            if cur_list == pending_list_name and not cur_active:
                act = "noop"
            elif cur_list and cur_list != pending_list_name:
                act = "move"
            elif cur_list == pending_list_name and cur_active:
                act = "deactivate"
            else:
                act = "add"
            actions.append(TieredSlotAction(
                action=act,
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=pending_list_name,
                unit=cur_unit,
                troops=cur_troops,
                active=False,
                efficiency_ratio=None,
                reason=f"pending_inactive:{state}",
            ))

    lists_to_create = sorted(name for name in needed_lists if name not in existing_lists)
    return TieredSyncPlan(lists_to_create=lists_to_create, actions=actions)
