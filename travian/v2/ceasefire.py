"""Safe post-ceasefire recovery workflow for travian-automation v2.

During a ceasefire:
  - Oasis animals respawn while farm lists are paused.
  - Troops return home (home_troops ~= total_troops).
  - Pre-ceasefire in-flight troop ledger entries and clearing timers are stale.
  - A partial oasis cutover ledger (status='started'/'in_progress') may exist.

Before Sender is allowed to press the first Start all after a ceasefire:
  1. Ignore stale pre-ceasefire clearing/in-flight reserves and use fresh home/total troops.
  2. For every active oasis row in active (non-disabled) villages:
     - Plan worst-case clearing (strongest animal for oasis type + spawn during travel).
     - If affordable within remaining home_troops & recovery clearing quota AND clearing
       arrives before the raid wave: dispatch clearing via WriteGateway (with rally-point
       readback) and keep the oasis row active for the first Start all.
     - Otherwise: deactivate the oasis row via WriteGateway and enqueue it into
       V2Orchestrator.clearing_queue so subsequent cycles clear and reopen it safely.
  3. Never touch disabled villages (00-1C / 11607) or ASI targets.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from travian.v2.clearing_plan import observed_strongest_capacity, size_worst_case_clearing
from travian.v2.models import OasisMeta, SlotRecord, TargetRecord, VillageState
from travian.v2.orchestrator import ClearingTask, V2Orchestrator
from travian.v2.rules import DISABLED_VILLAGES, classify_slot_is_oasis, is_asi, is_canonical_oasis, planned_oasis_troops, round_trip_hours
from travian.v2.write_gateway import WriteGateway


def is_ceasefire_recovery_enabled() -> bool:
    raw = str(os.environ.get("TRAVIAN_V2_CEASEFIRE_RECOVERY") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


@dataclass
class CeasefireRecoveryResult:
    active_oases_checked: int = 0
    clearing_dispatched: int = 0
    clearing_failed: int = 0
    oases_deactivated_for_queue: int = 0
    oases_kept_active_cleared: int = 0
    disabled_skipped: int = 0
    stale_reserves_cleared: int = 0
    details: list[dict[str, Any]] = field(default_factory=list)


def clear_stale_village_reserves(villages: dict[int, VillageState]) -> int:
    """Reset stale pre-ceasefire in-flight/planned clearing reserves so budgets use fresh troops."""
    cleared = 0
    for vid, v in villages.items():
        if vid in DISABLED_VILLAGES:
            continue
        had = bool(v.clearing_inflight or v.clearing_planned or v.clearing_covered)
        v.clearing_inflight = {}
        v.clearing_planned = {}
        v.clearing_covered = {}
        if had:
            cleared += 1
    return cleared


def _can_afford(home: dict[str, int], need: dict[str, int]) -> bool:
    return all(int(home.get(u, 0)) >= int(n) for u, n in need.items() if int(n) > 0)


def _subtract_troops(home: dict[str, int], need: dict[str, int]) -> None:
    for u, n in need.items():
        if int(n) > 0:
            home[u] = max(0, int(home.get(u, 0)) - int(n))


def run_ceasefire_recovery(
    *,
    gateway: WriteGateway,
    orchestrator: V2Orchestrator,
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    targets: dict[str, TargetRecord],
    oasis_meta: dict[str, OasisMeta],
    max_clearing_waves: int = 40,
    now: float | None = None,
) -> CeasefireRecoveryResult:
    """Ensure no active oasis row is sent uncleared on the first Start all after a ceasefire."""
    now_wall = time.time() if now is None else float(now)
    result = CeasefireRecoveryResult()
    result.stale_reserves_cleared = clear_stale_village_reserves(villages)

    # Track live remaining home troops per village as we dispatch recovery clearing waves.
    remaining_home: dict[int, dict[str, int]] = {}
    for vid, v in villages.items():
        base_home = dict(v.home_troops) if v.home_troops else dict(v.total_troops)
        remaining_home[vid] = {u: int(n) for u, n in base_home.items() if int(n) > 0}
    # Reserve troops needed by active non-oasis rows for the first Start all
    for sl in slots:
        if sl.active and sl.village_id not in DISABLED_VILLAGES and not classify_slot_is_oasis(sl, oasis_meta):
            _subtract_troops(remaining_home.get(sl.village_id, {}), sl.troops)

    # Sort active oasis rows by nearest distance first (fastest clearing & highest efficiency).
    active_oases: list[SlotRecord] = []
    for sl in slots:
        if not sl.active:
            continue
        if sl.village_id in DISABLED_VILLAGES:
            if classify_slot_is_oasis(sl, oasis_meta):
                result.disabled_skipped += 1
            continue
        if not classify_slot_is_oasis(sl, oasis_meta):
            continue
        if is_asi(targets.get(sl.xy)):
            continue
        active_oases.append(sl)

    active_oases.sort(key=lambda s: (s.distance, s.village_id, s.xy))
    caps_by_type = observed_strongest_capacity(oasis_meta)
    # After a ceasefire, oasis_cache is stale (often empty from pre-ceasefire raids).
    # Enforce a safe minimum standing capacity per oasis type so worst-case clearing clears respawned animals.
    for _ot in ("wood", "wood_crop", "clay", "clay_crop", "iron", "iron_crop", "crop", "crop50"):
        caps_by_type[_ot] = max(int(caps_by_type.get(_ot, 0)), 8)

    for sl in active_oases:
        v = villages.get(sl.village_id)
        if v is None:
            continue
        result.active_oases_checked += 1
        meta = oasis_meta.get(sl.xy)
        otype = meta.oasis_type if meta is not None else "crop"
        plan = size_worst_case_clearing(
            village=v,
            xy=sl.xy,
            distance=sl.distance,
            oasis_type=otype,
            row_troops=sl.troops,
            capacity_by_type=caps_by_type,
            observed_here=meta.animals if meta is not None else None,
        )
        home = remaining_home.get(sl.village_id, {})
        combined_need = dict(plan.troops)
        for u, n in sl.troops.items():
            combined_need[u] = combined_need.get(u, 0) + int(n)
        can_send_now = (
            plan.affordable
            and bool(plan.troops)
            and plan.clearing_arrives_before_raid
            and result.clearing_dispatched < max_clearing_waves
            and _can_afford(home, combined_need)
        )

        if can_send_now and not is_canonical_oasis(sl.troops, v.village_id, v.name, v.tribe):
            # Never keep a non-canonical oasis row active before ledgered cutover normalizes it!
            can_send_now = False
        if can_send_now:
            res = gateway.send_clearing(
                "ListOrganizer",
                source_village=v,
                xy=sl.xy,
                troops=dict(plan.troops),
            )
            if res.ok:
                result.clearing_dispatched += 1
                result.oases_kept_active_cleared += 1
                _subtract_troops(home, combined_need)
                rt_s = round_trip_hours(
                    sl.distance,
                    v.tribe,
                    plan.troops,
                    artifact=v.artifact_factor,
                    ts_level=v.tournament_level,
                    world_speed=v.world_speed,
                ) * 3600.0
                orchestrator._dispatched_clearing.append(
                    (v.village_id, sl.xy, dict(plan.troops), now_wall + rt_s)
                )
                result.details.append({
                    "village_id": v.village_id,
                    "xy": sl.xy,
                    "action": "cleared_and_kept_active",
                    "troops": dict(plan.troops),
                })
                continue
            result.clearing_failed += 1

        # Otherwise: move this oasis row to a dedicated CLOSED list (never leave an inactive
        # row inside an active list -> zero mixed lists!), and enqueue it for subsequent clearing.
        closed_list_name = "v2-oasis-pending-clear"
        if hasattr(gateway, "ensure_list"):
            gateway.ensure_list(
                "ListOrganizer",
                village=v,
                list_name=closed_list_name,
                only_losses=True,
                reason="ensure_ceasefire_closed_oasis_list",
            )
        if sl.list_name != closed_list_name and hasattr(gateway, "atomic_move_slot"):
            deact = gateway.atomic_move_slot(
                "ListOrganizer",
                src_list=sl.list_name,
                dst_list=closed_list_name,
                xy=sl.xy,
                village=v,
                target=targets.get(sl.xy),
                require_inactive=True,
                reason="ceasefire_move_to_closed_awaiting_clearing",
            )
        else:
            deact = gateway.set_slot_active(
                "ListOrganizer",
                list_name=sl.list_name,
                xy=sl.xy,
                active=False,
                village=v,
                target=targets.get(sl.xy),
                reason="ceasefire_awaiting_clearing",
            )
        if deact.ok:
            result.oases_deactivated_for_queue += 1
            if plan.troops:
                orchestrator.enqueue_clearing(
                    ClearingTask(
                        village_id=v.village_id,
                        xy=sl.xy,
                        efficiency=100.0 / max(1.0, sl.distance),
                        queued_at=now_wall,
                        troops=dict(plan.troops),
                    )
                )
            result.details.append({
                "village_id": v.village_id,
                "xy": sl.xy,
                "action": "deactivated_and_queued",
                "troops": dict(plan.troops),
            })

    return result
