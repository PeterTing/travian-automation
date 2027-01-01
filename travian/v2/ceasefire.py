"""Safe post-ceasefire recovery workflow for travian-automation v2.

Batching & budget rules (Peter 2026-12-31 22:40):
  1. Never drain a village's troops for ceasefire clearing: reserve the FULL steady-state
     need of active non-oasis rows first (total_troops - active_steady_need), and cap
     clearing waves strictly within the remaining surplus (and remaining live home_troops).
  2. Size each clearing wave from the oasis's observed animals + travel-time worst-case
     respawn (not a blanket server-wide max when fresh observation exists).
  3. Rank oases by unified efficiency (expected_cycle_reward / (troops * rt_hours)) descending,
     putting oases on the same efficiency scale as farm lists.
  4. Oases that fit in this batch's surplus are cleared immediately and kept active;
     overflow oases are deactivated and enqueued in V2Orchestrator.clearing_queue for
     subsequent cycles to clear and reopen safely.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from typing import Any

from travian.v2.clearing_plan import observed_strongest_capacity, size_worst_case_clearing
from travian.v2.efficiency import estimate_oasis_cycle_reward, row_efficiency
from travian.v2.models import OasisMeta, SlotRecord, TargetRecord, VillageState
from travian.v2.orchestrator import ClearingTask, V2Orchestrator
from travian.v2.rules import (
    DEFAULT_SEND_INTERVAL_SECONDS,
    DISABLED_VILLAGES,
    classify_slot_is_oasis,
    is_asi,
    is_canonical_oasis,
    round_trip_hours,
)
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


def _can_afford(avail: dict[str, int], need: dict[str, int]) -> bool:
    return all(int(avail.get(u, 0)) >= int(n) for u, n in need.items() if int(n) > 0)


def _subtract_troops(avail: dict[str, int], need: dict[str, int]) -> None:
    for u, n in need.items():
        if int(n) > 0:
            avail[u] = max(0, int(avail.get(u, 0)) - int(n))


def _steady_need(v: VillageState, sl: SlotRecord, interval_s: float) -> dict[str, int]:
    rt_h = round_trip_hours(
        sl.distance,
        v.tribe,
        sl.troops,
        artifact=v.artifact_factor,
        ts_level=v.tournament_level,
        world_speed=v.world_speed,
    )
    waves = max(1, math.ceil((rt_h * 3600.0) / max(60.0, float(interval_s))))
    return {u: int(n) * waves for u, n in sl.troops.items() if int(n) > 0}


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
    send_interval_seconds: float = DEFAULT_SEND_INTERVAL_SECONDS,
) -> CeasefireRecoveryResult:
    """Ensure no active oasis row is sent uncleared on the first Start all after a ceasefire,
    without ever draining a village's steady-state troop budget.
    """
    now_wall = time.time() if now is None else float(now)
    result = CeasefireRecoveryResult()
    result.stale_reserves_cleared = clear_stale_village_reserves(villages)

    # Track BOTH live home troops AND steady-state surplus (total_troops - active_steady_need)
    remaining_home: dict[int, dict[str, int]] = {}
    remaining_surplus: dict[int, dict[str, int]] = {}
    for vid, v in villages.items():
        base_home = dict(v.home_troops) if v.home_troops else dict(v.total_troops)
        base_total = dict(v.total_troops) if v.total_troops else dict(base_home)
        remaining_home[vid] = {u: int(n) for u, n in base_home.items() if int(n) > 0}
        remaining_surplus[vid] = {u: int(n) for u, n in base_total.items() if int(n) > 0}

    # Reserve full steady-state need of active non-oasis rows BEFORE any clearing wave
    for sl in slots:
        if sl.active and sl.village_id not in DISABLED_VILLAGES and not classify_slot_is_oasis(sl, oasis_meta):
            v = villages.get(sl.village_id)
            if v is None:
                continue
            _subtract_troops(remaining_home.get(sl.village_id, {}), sl.troops)
            _subtract_troops(remaining_surplus.get(sl.village_id, {}), _steady_need(v, sl, send_interval_seconds))

    # Collect active oasis rows and rank by unified efficiency descending
    active_oases: list[tuple[float, SlotRecord]] = []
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
        v = villages.get(sl.village_id)
        if v is None:
            continue
        rt_h = round_trip_hours(
            sl.distance, v.tribe, sl.troops,
            artifact=v.artifact_factor, ts_level=v.tournament_level, world_speed=v.world_speed,
        )
        exp_cycle = estimate_oasis_cycle_reward(sl.xy, oasis_meta, send_interval_seconds=send_interval_seconds)
        eff = row_efficiency(exp_cycle, sum(sl.troops.values()), rt_h)
        active_oases.append((eff, sl))

    active_oases.sort(key=lambda item: (-item[0], item[1].distance, item[1].village_id, item[1].xy))
    caps_by_type = observed_strongest_capacity(oasis_meta)
    for _ot in ("wood", "wood_crop", "clay", "clay_crop", "iron", "iron_crop", "crop", "crop50"):
        caps_by_type[_ot] = max(int(caps_by_type.get(_ot, 0)), 8)

    for eff, sl in active_oases:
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
            observed_age_hours=meta.observed_age_hours if meta is not None else None,
            efficiency=eff,
        )
        home = remaining_home.get(sl.village_id, {})
        surplus = remaining_surplus.get(sl.village_id, {})

        # Home check: clearing wave + this cycle's raid wave
        home_need = dict(plan.troops)
        for u, n in sl.troops.items():
            home_need[u] = home_need.get(u, 0) + int(n)
        # Surplus check: clearing wave + steady-state waves for this oasis row
        steady_need = dict(plan.troops)
        for u, n in _steady_need(v, sl, send_interval_seconds).items():
            steady_need[u] = steady_need.get(u, 0) + int(n)

        can_send_now = (
            plan.affordable
            and bool(plan.troops)
            and plan.clearing_arrives_before_raid
            and result.clearing_dispatched < max_clearing_waves
            and _can_afford(home, home_need)
            and _can_afford(surplus, steady_need)
        )

        if can_send_now and not is_canonical_oasis(sl.troops, v.village_id, v.name, v.tribe):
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
                _subtract_troops(home, home_need)
                _subtract_troops(surplus, steady_need)
                if meta is not None:
                    meta.clearing_verified = True
                    meta.clearing_note = "clearing_in_flight"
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
                landings = getattr(orchestrator, "_clearing_landings", None)
                if landings is not None:
                    from travian.v2.clearing_history import remember_clearing
                    remember_clearing(landings, v.village_id, sl.xy, dict(plan.troops), now_wall, now_wall + rt_s / 2.0)
                result.details.append({
                    "village_id": v.village_id,
                    "xy": sl.xy,
                    "action": "cleared_and_kept_active",
                    "troops": dict(plan.troops),
                    "efficiency": round(eff, 2),
                    "reason": plan.reason,
                })
                continue
            result.clearing_failed += 1

        # Cannot safely clear right now -> move to closed list (zero mixed lists!) and enqueue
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
                reason="ceasefire_recovery_pending_clearing",
            )
        if deact.ok:
            result.oases_deactivated_for_queue += 1
            if meta is not None:
                meta.clearing_verified = False
                meta.clearing_note = ""
            if plan.troops:
                orchestrator.enqueue_clearing(
                    ClearingTask(
                        village_id=v.village_id,
                        xy=sl.xy,
                        troops=dict(plan.troops),
                        efficiency=eff,
                        queued_at=now_wall,
                    )
                )
            result.details.append({
                "village_id": v.village_id,
                "xy": sl.xy,
                "action": "deactivated_and_queued",
                "troops": dict(plan.troops),
                "efficiency": round(eff, 2),
                "reason": plan.reason,
            })
        else:
            result.clearing_failed += 1
            result.details.append({
                "village_id": v.village_id,
                "xy": sl.xy,
                "action": "deactivate_failed",
                "reason": deact.reason,
            })

    return result
