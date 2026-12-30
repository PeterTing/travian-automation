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
    action: str  # "add" | "move" | "update_troops" | "deactivate" | "delete" | "noop"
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
    deactivate_coords: set[tuple[int, int]] | None = None,
    trust_live_slots: bool = False,
    excluded_village_ids: set[int] | None = None,
    delete_ineligible: bool = False,
    other_village_live_coords: set[tuple[int, int]] | None = None,
    troop_hysteresis_ratio: float = 0.0,
) -> TieredSyncPlan:
    """Compute deterministic farm-list create/add/move/update/deactivate diff plan."""
    alloc_by_vid = {opt.target_village_id: opt for opt in allocations}
    probe_by_vid = {opt.target_village_id: opt for opt in probe_allocations}
    unprofitable_set = {int(v) for v in unprofitable_village_ids}
    existing_lists = {str(n) for n in existing_list_names}
    has_live_slots = bool(trust_live_slots) and existing_slots_by_vid is not None
    slots_map = existing_slots_by_vid or {}
    excl = {(int(cx), int(cy)) for cx, cy in (excluded_coords or set())}
    deact = {(int(cx), int(cy)) for cx, cy in (deactivate_coords or set())}
    other_live = (
        {(int(cx), int(cy)) for cx, cy in other_village_live_coords}
        if other_village_live_coords is not None
        else None
    )

    needed_lists: set[str] = set()
    actions: list[TieredSlotAction] = []

    for target in store.list_targets(server):
        vid = int(target["village_id"])
        if target_village_ids is not None and vid not in target_village_ids:
            continue
        x, y = int(target["x"]), int(target["y"])
        cur_slot_pre = slots_map.get(vid)
        if (x, y) in deact:
            if has_live_slots and cur_slot_pre and cur_slot_pre.get("list_name"):
                has_dest_live = ((x, y) in other_live) if other_live is not None else True
                if delete_ineligible and has_dest_live:
                    actions.append(TieredSlotAction(
                        action="delete",
                        village_id=vid,
                        x=x,
                        y=y,
                        from_list=cur_slot_pre.get("list_name"),
                        to_list=cur_slot_pre.get("list_name"),
                        unit=cur_slot_pre.get("unit"),
                        troops=int(cur_slot_pre.get("troops") or 0),
                        active=False,
                        efficiency_ratio=None,
                        reason="moved_or_duplicate_on_other_village",
                    ))
                elif cur_slot_pre.get("active"):
                    actions.append(TieredSlotAction(
                        action="deactivate",
                        village_id=vid,
                        x=x,
                        y=y,
                        from_list=cur_slot_pre.get("list_name"),
                        to_list=cur_slot_pre.get("list_name"),
                        unit=cur_slot_pre.get("unit"),
                        troops=int(cur_slot_pre.get("troops") or 0),
                        active=False,
                        efficiency_ratio=None,
                        reason="moved_or_duplicate_on_other_village",
                    ))
            continue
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

        # 0. Excluded alliance/player -> delete (or deactivate) if in managed list, never add
        if vid in excl_vids:
            if cur_list and (delete_ineligible or cur_active):
                actions.append(TieredSlotAction(
                    action="delete" if delete_ineligible else "deactivate",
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

        # 1. Failed scout / red or yellow sword / zero-haul locked -> delete from managed lists (history kept in SQLite)
        if state == STATE_SCOUT_FAILED_INACTIVE:
            if delete_ineligible:
                if cur_list:
                    actions.append(TieredSlotAction(
                        action="delete",
                        village_id=vid,
                        x=x,
                        y=y,
                        from_list=cur_list,
                        to_list=cur_list,
                        unit=cur_unit,
                        troops=cur_troops,
                        active=False,
                        efficiency_ratio=None,
                        reason=str(target.get("fail_reason") or "scout_failed_inactive"),
                    ))
                continue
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

        # 2. Unprofitable -> delete from managed lists (history kept in SQLite)
        # A stale paused_unprofitable stamp must not block a target the planner allocated
        # this cycle. Live 99|93 Natars stayed absent with lootable 9597 because the old
        # stamp won over the current probe/tier allocation.
        if (vid in unprofitable_set or state == STATE_PAUSED_UNPROFITABLE) and vid not in alloc_by_vid and vid not in probe_by_vid:
            if delete_ineligible:
                if cur_list:
                    actions.append(TieredSlotAction(
                        action="delete",
                        village_id=vid,
                        x=x,
                        y=y,
                        from_list=cur_list,
                        to_list=cur_list,
                        unit=cur_unit,
                        troops=cur_troops,
                        active=False,
                        efficiency_ratio=None,
                        reason="unprofitable_below_crop_upkeep",
                    ))
                continue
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
                _is_upsize = getattr(opt, "haul_source", "") == "raid_history_full_upsize"
                _hyst_skip = (
                    cur_active
                    and cur_unit == opt.unit
                    and not _is_upsize
                    and float(troop_hysteresis_ratio) > 0.0
                    and cur_troops > 0
                    and cur_troops >= int(getattr(opt, "n_min", 0) or 0)
                    and abs(int(opt.wave_troops) - int(cur_troops)) < max(2, int(round(cur_troops * float(troop_hysteresis_ratio))))
                )
                act = "noop" if _hyst_skip else "update_troops"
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
            if tier_list is None and opt.efficiency_ratio > 0.0 and opt.expected_haul > 0.0:
                bucket_names = efficiency_bucket_names(efficiency_buckets, prefix=list_prefix)
                if bucket_names:
                    tier_list = bucket_names[0]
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

            from travian.modules.farm_tier import is_low_efficiency_list_name
            if cur_list and is_low_efficiency_list_name(cur_list):
                # Owned by Policy A tiering (farm_tier): do not fight by moving back or reopening.
                actions.append(TieredSlotAction(
                    action="noop",
                    village_id=vid,
                    x=x,
                    y=y,
                    from_list=cur_list,
                    to_list=cur_list,
                    unit=cur_unit or opt.unit,
                    troops=cur_troops or opt.wave_troops,
                    active=cur_active,
                    efficiency_ratio=opt.efficiency_ratio,
                    reason="tier_low_owned",
                ))
                continue
            needed_lists.add(tier_list)
            if cur_list is None:
                act = "add"
            elif cur_list != tier_list:
                act = "move"
            elif (not cur_active) or cur_unit != opt.unit or cur_troops != opt.wave_troops:
                _is_upsize = getattr(opt, "haul_source", "") == "raid_history_full_upsize"
                _hyst_skip = (
                    cur_active
                    and cur_unit == opt.unit
                    and not _is_upsize
                    and float(troop_hysteresis_ratio) > 0.0
                    and cur_troops > 0
                    and cur_troops >= int(getattr(opt, "n_min", 0) or 0)
                    and abs(int(opt.wave_troops) - int(cur_troops)) < max(2, int(round(cur_troops * float(troop_hysteresis_ratio))))
                )
                act = "noop" if _hyst_skip else "update_troops"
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
                reason=f"tier_assigned:{tier_list}" + ("|full_upsize" if getattr(opt, "haul_source", "") == "raid_history_full_upsize" else ""),
            ))
            continue

        # 5. Candidate / scouting / scouted_ready without allocation -> pending list (active=False)
        # A row already raiding must not be parked in waiting just because defense intel
        # was requeued (scout_def_queued). That closed active rows such as -86|-18.
        if (
            state in (STATE_SCOUT_DEF_QUEUED, STATE_SCOUT_RES_QUEUED)
            and cur_list
            and str(cur_list).strip().lower() not in {
                str(pending_list_name).strip().lower(),
                str(failed_list_name).strip().lower(),
                "auto-dead-waiting",
                "auto-dead-pending",
                "auto-dead-failed",
            }
            and cur_active
        ):
            actions.append(TieredSlotAction(
                action="noop",
                village_id=vid,
                x=x,
                y=y,
                from_list=cur_list,
                to_list=cur_list,
                unit=cur_unit,
                troops=cur_troops,
                active=True,
                efficiency_ratio=None,
                reason="keep_active_while_intel_refresh",
            ))
            continue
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


def apply_surplus_activation(
    plan: TieredSyncPlan,
    *,
    budget: dict[str, int] | None,
    current_active: dict[int, bool],
    waiting_list_names: set[str] | frozenset[str],
    excluded_village_ids: set[int] | None = None,
    waiting_list_name: str | None = None,
    existing_list_names: set[str] | list[str] | None = None,
    keep_active_village_ids: set[int] | None = None,
) -> tuple[TieredSyncPlan, list[tuple[int, str, bool, str]]]:
    """Default-inactive under-surplus rule (「先加但預設停用」).

    Qualified probe / tiered auto-dead-* rows are still placed in their list, but a row whose
    troops do not fit the village surplus (after the oasis reserve) is kept INACTIVE. Rows that
    fit are active, and waiting inactive qualified rows are enabled once surplus covers them.
    budget=None means surplus is unknown: leave the plan unchanged. auto-dead-failed /
    auto-dead-pending (waiting_list_names) and excluded (own-alliance) targets are never enabled
    and never touched here. Rows already active get first claim on the surplus, then the rest
    smallest first. Returns the new plan and (village_id, list, active, reason) decisions.
    """
    from dataclasses import replace

    if budget is None:
        return plan, []
    excl = {int(v) for v in (excluded_village_ids or set())}
    waiting = {str(n).strip().lower() for n in waiting_list_names}
    left = {str(u): max(0, int(c or 0)) for u, c in budget.items()}
    idx_candidates = []
    for i, act in enumerate(plan.actions):
        to_list = str(act.to_list or "").strip().lower()
        if not to_list.startswith("auto-dead-") or to_list in waiting:
            continue
        if int(act.village_id) in excl or act.reason == "excluded_alliance_or_player":
            continue
        if not act.active:
            continue  # failed / unprofitable / pending decisions stay inactive
        idx_candidates.append(i)
    idx_candidates.sort(key=lambda i: (
        0 if current_active.get(int(plan.actions[i].village_id)) else 1,
        -float(plan.actions[i].efficiency_ratio or 0.0),
        int(plan.actions[i].troops or 0),
        int(plan.actions[i].village_id),
    ))
    decisions: dict[int, bool] = {}
    keep_active = {int(v) for v in (keep_active_village_ids or set())}
    for i in idx_candidates:
        act = plan.actions[i]
        unit = str(act.unit or "")
        need = max(1, int(act.troops or 0))
        if unit and left.get(unit, 0) >= need:
            left[unit] -= need
            decisions[i] = True
        elif int(act.village_id) in keep_active:
            # Proven full-bag targets must keep raiding (and be upsized when troops allow).
            # Parking them in auto-dead-waiting left high-loot rows inactive forever
            # (live 11-Teuton-2C -6|-24, -3|167). The send lane still holds a wave that
            # does not fit the surplus, so keeping the row active cannot starve oasis.
            decisions[i] = True
        else:
            decisions[i] = False
    actions = list(plan.actions)
    lists_to_create = list(plan.lists_to_create)
    existing_set = {str(n) for n in (existing_list_names or ())}
    need_waiting_create = False
    log: list[tuple[int, str, bool, str]] = []
    for i, want in decisions.items():
        act = actions[i]
        vid = int(act.village_id)
        is_active_now = bool(current_active.get(vid))
        if want:
            log.append((vid, act.to_list, True, "surplus_ok"))
            continue
        if waiting_list_name:
            # Route under-surplus targets into the dedicated waiting/standby list so active
            # efficiency-tier and probe lists stay 100% active (zero inactive clutter).
            cur_list = act.from_list
            if cur_list == waiting_list_name:
                if is_active_now:
                    actions[i] = replace(act, action="deactivate", to_list=waiting_list_name, active=False, reason="under_surplus_waiting")
                else:
                    actions[i] = replace(act, action="noop", to_list=waiting_list_name, active=False, reason="under_surplus_waiting")
            elif cur_list:
                actions[i] = replace(act, action="move", from_list=cur_list, to_list=waiting_list_name, active=False, reason=act.reason + "|under_surplus_waiting")
                need_waiting_create = True
            else:
                actions[i] = replace(act, action="add", to_list=waiting_list_name, active=False, reason=act.reason + "|under_surplus_waiting")
                need_waiting_create = True
            log.append((vid, waiting_list_name, False, "under_surplus_waiting"))
            continue
        if act.action in ("add", "move"):
            actions[i] = replace(act, active=False, reason=act.reason + "|under_surplus_inactive")
        elif is_active_now:
            actions[i] = replace(act, action="deactivate", active=False, reason="under_surplus_inactive")
        else:
            actions[i] = replace(act, action="noop", active=False, reason="under_surplus_inactive")
        log.append((vid, act.to_list, False, "under_surplus_inactive"))
    if need_waiting_create and waiting_list_name and waiting_list_name not in existing_set and waiting_list_name not in lists_to_create:
        lists_to_create = sorted(set(lists_to_create) | {waiting_list_name})
    return replace(plan, lists_to_create=lists_to_create, actions=actions), log


def prioritize_tiered_actions(actions: list[TieredSlotAction]) -> list[TieredSlotAction]:
    """Order executable sync actions so safety, full-bag upsizes, and new/reopened adds run before routine tweaks."""
    def _key(a: TieredSlotAction) -> int:
        if a.action in ("deactivate", "delete"):
            return 0
        if a.action == "update_troops" and "full_upsize" in (a.reason or ""):
            return 1
        if a.action in ("add", "move") and a.active:
            return 2
        if a.action == "update_troops":
            return 3
        return 4

    return sorted(actions, key=_key)
