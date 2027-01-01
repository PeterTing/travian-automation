"""V2Orchestrator: bounded per-cycle scheduler across all 7 active villages.

Key design guarantees:
  - Sender is NOT scheduled inside V2Orchestrator (Sender runs on its own dedicated browser lane).
  - Enforces a strict per-cycle time budget across all 7 active villages so a slow village never
    starves the remaining villages (preventing v1's ~19 min manager passes).
  - Caps oasis clearing dispatch per cycle, prioritized by efficiency + staleness so clearing
    queue never backs up to ~78 rows / ~19h oldest.
  - Supports shadow_mode=True (Stage 2: read-only, logs planned diffs + timing, ZERO writes).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Callable

from travian.v2.clearing_history import ClearingHistoryStore, PersistentClearingLandings, remember_clearing
from travian.v2.list_organizer import ListOrganizer
from travian.v2.models import OasisMeta, OrganizePlan, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.observation import ObservationTracker
from travian.v2.rules import classify_slot_is_oasis, round_trip_hours
from travian.v2.rules import is_canonical_oasis
from travian.v2.write_gateway import WriteGateway


@dataclass
class ClearingTask:
    village_id: int
    xy: str
    efficiency: float
    queued_at: float
    troops: dict[str, int]


@dataclass
class CycleReport:
    cycle_index: int
    shadow_mode: bool
    elapsed_s: float
    budget_s: float
    budget_exceeded: bool
    villages_planned: int
    per_village_elapsed_s: dict[int, float] = field(default_factory=dict)
    total_diffs: int = 0
    writes_attempted: int = 0
    writes_ok: int = 0
    writes_failed: int = 0
    clearing_dispatched: int = 0
    clearing_remaining: int = 0
    oldest_clearing_age_s: float = 0.0
    observation_graduated: list[str] = field(default_factory=list)
    plan: OrganizePlan | None = None


class V2Orchestrator:
    """Coordinates non-Sender v2 roles within a strict per-cycle time budget."""

    def __init__(
        self,
        *,
        organizer: ListOrganizer,
        gateway: WriteGateway | None = None,
        observation: ObservationTracker | None = None,
        cycle_budget_s: float = 120.0,
        max_clearing_per_cycle: int = 12,
        shadow_mode: bool = True,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        clearing_history_path: str | None = None,
    ) -> None:
        self.organizer = organizer
        self.gateway = gateway
        self.observation = observation or ObservationTracker()
        self.cycle_budget_s = cycle_budget_s
        self.max_clearing_per_cycle = max_clearing_per_cycle
        self.shadow_mode = shadow_mode
        self.clock = clock
        self.wall_clock = wall_clock
        self.cycle_index = 0
        self.clearing_queue: list[ClearingTask] = []
        # Estimated landing time of the latest clearing wave sent by this orchestrator.
        self._clearing_landings: dict[tuple[int, str], float] = {}
        # Clearing waves dispatched by this orchestrator: (village, xy, troops, return_at)
        self._dispatched_clearing: list[tuple[int, str, dict[str, int], float]] = []
        if clearing_history_path is not None:
            store = ClearingHistoryStore(clearing_history_path)
            self._clearing_landings = PersistentClearingLandings(store)

    def enqueue_clearing(self, task: ClearingTask) -> None:
        if any(t.village_id == task.village_id and t.xy == task.xy for t in self.clearing_queue):
            return
        self.clearing_queue.append(task)

    def run_oasis_cutover(
        self,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, OasisMeta],
        ledger_path: str | None = None,
        resume: bool = False,
        max_rows: int | None = None,
        budget_s: float | None = None,
    ) -> dict:
        # Normalize oasis rows once at cutover; supports resumable bounded batches so run_cycle is never blocked.
        from travian.v2.oasis_normalization import disabled_oasis_report, plan_oasis_normalizations

        shadow = self.shadow_mode or (
            self.gateway is not None and bool(getattr(getattr(self.gateway, "page", None), "shadow_mode", False))
        )
        if shadow:
            return {
                "status": "planned",
                "planned": [n.to_dict() for n in plan_oasis_normalizations(villages, slots, targets, oasis_meta, allow_resume=bool(resume))],
                "verified": [],
                "disabled": disabled_oasis_report(slots, oasis_meta),
            }
        if self.gateway is None:
            raise RuntimeError("Live oasis cutover requires a WriteGateway")
        return self.gateway.cutover_normalize_oases(
            "ListOrganizer", villages=villages, slots=slots, targets=targets,
            oasis_meta=oasis_meta, ledger_path=ledger_path, shadow=False,
            resume=resume, max_rows=max_rows, budget_s=budget_s,
        )

    def run_cycle(
        self,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, OasisMeta],
        raid_stats: dict[str, RaidStat],
    ) -> CycleReport:
        self.cycle_index += 1
        if self.gateway is not None:
            self.gateway.action_logger.cycle_id = f"cycle-{self.cycle_index}"
        t0 = self.clock()
        now_wall = self.wall_clock()
        self.organizer.cycle_index = self.cycle_index
        self.organizer.now_wall = now_wall
        self.organizer.clearing_landings = self._clearing_landings
        deadline = t0 + self.cycle_budget_s

        # 1. Step 1 ListOrganizer across all 7 active villages (measured per-village)
        self._dispatched_clearing = [c for c in self._dispatched_clearing if c[3] > now_wall]
        planning_villages = dict(villages)
        reserved_vids = {t.village_id for t in self.clearing_queue} | {c[0] for c in self._dispatched_clearing}
        slots_xy = {(s.village_id, s.xy): s for s in slots}
        self.clearing_queue.sort(
            key=lambda t: -(t.efficiency + (now_wall - t.queued_at) / 600.0)
        )
        for vid in reserved_vids:
            v = villages.get(vid)
            if v is None:
                continue
            planned = dict(v.clearing_planned)
            inflight = dict(v.clearing_inflight)
            # v2's own queue is dispatched by priority, so reserve those tasks first.
            own: dict[str, dict[str, int]] = {}
            for t in self.clearing_queue:
                if t.village_id == vid:
                    # v1 and v2 may queue the same oasis: reserve the larger troop count per unit.
                    prev = planned.get(t.xy, {})
                    covered = v.clearing_covered.get(t.xy)
                    if covered is not None and t.xy not in planned:
                        merged = {
                            u: int(n) - int(covered.get(u, 0))
                            for u, n in t.troops.items()
                            if int(n) > int(covered.get(u, 0))
                        }
                        if not merged:
                            continue
                    else:
                        merged = {
                            u: max(int(prev.get(u, 0)), int(t.troops.get(u, 0)))
                            for u in set(prev) | set(t.troops)
                        }
                    own[t.xy] = merged
            planned = {**own, **{xy: t for xy, t in planned.items() if xy not in own}}
            for cvid, _cxy, ctroops, _ret in self._dispatched_clearing:
                if cvid == vid:
                    for u, n in ctroops.items():
                        inflight[u] = int(inflight.get(u, 0)) + int(n)
            planning_villages[vid] = replace(v, clearing_planned=planned, clearing_inflight=inflight)

        plan = self.organizer.organize(
            villages=planning_villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            raid_stats=raid_stats,
        )
        per_v_elapsed: dict[int, float] = {}
        villages_processed = 0
        budget_exceeded = False
        writes_attempted = 0
        writes_ok = 0
        writes_failed = 0

        failed_moves_by_vid: dict[int, set[str]] = {vid: set() for vid in plan.villages}
        moved_to_list: dict[tuple[int, str], str] = {}
        already_activated: set[tuple[int, str]] = set()
        planned_row_active: dict[tuple[int, str], bool] = {}
        for vid, vp in plan.villages.items():
            for pl in vp.lists:
                for r in pl.rows:
                    planned_row_active[(vid, r.xy)] = bool(pl.active and r.active)

        def _apply_diff(vid: int, d) -> None:
            nonlocal writes_attempted, writes_ok, writes_failed
            failed_moves = failed_moves_by_vid[vid]
            source_slot = slots_xy.get((vid, d.xy))
            src_list = d.source_list or (source_slot.list_name if source_slot is not None else d.target_list)
            tgt = targets.get(d.xy)
            vstate = villages[vid]

            if d.op == "move_slot":
                if not src_list or src_list == d.target_list:
                    return
                dst_is_open = bool(planned_row_active.get((vid, d.xy), False))
                is_oasis_row = (d.xy in oasis_meta) or (
                    source_slot is not None and classify_slot_is_oasis(source_slot, oasis_meta)
                )
                # Never move a row waiting for clearing into an OPEN list (zero mixed lists!)
                if dst_is_open and any(t.village_id == vid and t.xy == d.xy for t in self.clearing_queue):
                    failed_moves.add(d.xy)
                    return
                # Never move a non-canonical oasis row into an OPEN list before cutover normalizes it!
                if dst_is_open and is_oasis_row and source_slot is not None:
                    if not is_canonical_oasis(source_slot.troops, vstate.village_id, vstate.name, vstate.tribe):
                        failed_moves.add(d.xy)
                        return
                if hasattr(self.gateway, "ensure_list"):
                    ens = self.gateway.ensure_list(
                        "ListOrganizer",
                        village=vstate,
                        list_name=d.target_list,
                        only_losses=True,
                        reason="ensure_planned_list",
                    )
                    if not ens.ok:
                        writes_attempted += 1
                        writes_failed += 1
                        failed_moves.add(d.xy)
                        return
                writes_attempted += 1
                res = self.gateway.atomic_move_slot(
                    "ListOrganizer",
                    src_list=src_list,
                    dst_list=d.target_list,
                    xy=d.xy,
                    village=vstate,
                    target=tgt,
                    require_inactive=True,
                    reason=d.reason or "reorganize_list",
                )
                if res.ok:
                    writes_ok += 1
                    moved_to_list[(vid, d.xy)] = d.target_list
                    # Atomically activate inside OPEN list so open lists NEVER hold an inactive row!
                    if dst_is_open:
                        writes_attempted += 1
                        act = self.gateway.set_slot_active(
                            "ListOrganizer",
                            list_name=d.target_list,
                            xy=d.xy,
                            active=True,
                            village=vstate,
                            target=tgt,
                            reason="atomic_activate_in_open_list",
                        )
                        if act.ok:
                            writes_ok += 1
                            already_activated.add((vid, d.xy))
                        else:
                            writes_failed += 1
                            self.gateway.atomic_move_slot(
                                "ListOrganizer",
                                src_list=d.target_list,
                                dst_list=src_list,
                                xy=d.xy,
                                village=vstate,
                                target=tgt,
                                require_inactive=True,
                                reason="rollback_failed_open_activate",
                            )
                            moved_to_list.pop((vid, d.xy), None)
                            failed_moves.add(d.xy)
                else:
                    writes_failed += 1
                    failed_moves.add(d.xy)
            elif d.op == "quarantine_move":
                if not src_list or src_list == d.target_list:
                    return
                if hasattr(self.gateway, "ensure_list"):
                    ens = self.gateway.ensure_list(
                        "QuarantineHandler",
                        village=vstate,
                        list_name=d.target_list,
                        only_losses=True,
                        reason="ensure_quarantine_list",
                    )
                    if not ens.ok:
                        writes_attempted += 1
                        writes_failed += 1
                        failed_moves.add(d.xy)
                        return
                writes_attempted += 1
                res = self.gateway.atomic_move_slot(
                    "QuarantineHandler",
                    src_list=src_list,
                    dst_list=d.target_list,
                    xy=d.xy,
                    village=vstate,
                    target=tgt,
                    require_inactive=True,
                    reason=d.reason or "quarantine",
                )
                if res.ok:
                    writes_ok += 1
                    moved_to_list[(vid, d.xy)] = d.target_list
                else:
                    writes_failed += 1
                    failed_moves.add(d.xy)
            elif d.op == "deactivate":
                if d.xy in failed_moves:
                    return
                writes_attempted += 1
                res = self.gateway.set_slot_active(
                    "ListOrganizer",
                    list_name=src_list or d.target_list,
                    xy=d.xy,
                    active=False,
                    village=vstate,
                    target=tgt,
                    reason=d.reason or "close_list",
                )
                if res.ok:
                    writes_ok += 1
                else:
                    writes_failed += 1
            elif d.op == "activate":
                if d.xy in failed_moves or (vid, d.xy) in already_activated:
                    return
                if any(t.village_id == vid and t.xy == d.xy for t in self.clearing_queue):
                    return
                is_oasis_row = (d.xy in oasis_meta) or (
                    source_slot is not None and classify_slot_is_oasis(source_slot, oasis_meta)
                )
                if is_oasis_row and source_slot is not None:
                    if not is_canonical_oasis(source_slot.troops, vstate.village_id, vstate.name, vstate.tribe):
                        return
                writes_attempted += 1
                res = self.gateway.set_slot_active(
                    "ListOrganizer",
                    list_name=d.target_list,
                    xy=d.xy,
                    active=True,
                    village=vstate,
                    target=tgt,
                    reason=d.reason or "open_list",
                )
                if res.ok:
                    writes_ok += 1
                else:
                    writes_failed += 1
            elif d.op == "edit_troops" and d.troops:
                if d.xy in failed_moves:
                    return
                if (d.xy in oasis_meta) or (
                    source_slot is not None and classify_slot_is_oasis(source_slot, oasis_meta)
                ):
                    return
                writes_attempted += 1
                res = self.gateway.edit_slot_troops(
                    "ListOrganizer",
                    list_name=d.target_list,
                    xy=d.xy,
                    troops=d.troops,
                    village=vstate,
                    target=tgt,
                    reason=d.reason or "resize",
                )
                if res.ok:
                    writes_ok += 1
                else:
                    writes_failed += 1

        # Pass 1: Safety & budget enforcement across all active villages first
        # (quarantine_move, deactivate, and moving rows planned CLOSED out of open/mixed lists).
        deferred: dict[int, list] = {vid: [] for vid in plan.villages}
        for vid, vp in plan.villages.items():
            vt0 = self.clock()
            if vt0 >= deadline:
                budget_exceeded = True
                break
            villages_processed += 1
            if not self.shadow_mode and self.gateway is not None:
                for d in vp.diffs:
                    is_urgent = (
                        d.op in ("quarantine_move", "deactivate")
                        or (d.op == "move_slot" and not planned_row_active.get((vid, d.xy), True))
                    )
                    if not is_urgent:
                        deferred[vid].append(d)
                        continue
                    if self.clock() >= deadline:
                        budget_exceeded = True
                        break
                    _apply_diff(vid, d)
            per_v_elapsed[vid] = max(0.0, self.clock() - vt0)

        # 2. Step 6: Graduate dead farms after 6h/6 non-full raids, or after 24h
        graduated = [e.xy for e in self.observation.pop_ready_targets(now_wall)]

        clearing_dispatched = 0

        # 3a. v2-owned clearing BEFORE bulk open-row reorganization so clearing is never starved.
        if plan is not None and not self.shadow_mode and self.gateway is not None and not budget_exceeded:
            for vid, vp in plan.villages.items():
                vstate = villages.get(vid)
                if vstate is None:
                    continue
                # Reserve troops needed by active farm-list rows for THIS cycle's Start all
                # so clearing waves NEVER starve Start all (guarantees 0 refusals!).
                active_need: dict[str, int] = {}
                for pl in vp.lists:
                    if not pl.active:
                        continue
                    for r in pl.rows:
                        if not r.active:
                            continue
                        for u, n in r.troops.items():
                            active_need[u] = active_need.get(u, 0) + int(n)
                live_home = {u: max(0, int(n or 0)) for u, n in (vstate.home_troops or {}).items()}
                for wave in getattr(vp, "planned_clearing", []) or []:
                    if not getattr(wave, "reserve_this_cycle", False) or not wave.affordable or not wave.troops:
                        continue
                    if clearing_dispatched >= self.max_clearing_per_cycle or self.clock() >= deadline:
                        break
                    if live_home:
                        extra_row = wave.row_troops if wave.activate_immediately_after_send else {}
                        if any(
                            live_home.get(u, 0) < int(cnt) + int(active_need.get(u, 0)) + int(extra_row.get(u, 0))
                            for u, cnt in wave.troops.items() if int(cnt) > 0
                        ):
                            continue
                    writes_attempted += 1
                    res = self.gateway.send_clearing(
                        "ListOrganizer",
                        source_village=vstate,
                        xy=wave.xy,
                        troops=dict(wave.troops),
                    )
                    if not res.ok:
                        writes_failed += 1
                        continue
                    writes_ok += 1
                    clearing_dispatched += 1
                    om_w = oasis_meta.get(wave.xy)
                    sent_wall = self.wall_clock()
                    remember_clearing(
                        self._clearing_landings, vid, wave.xy, dict(wave.troops),
                        sent_wall, sent_wall + float(wave.one_way_hours) * 3600.0,
                    )
                    if om_w is not None:
                        om_w.clearing_note = "clearing_in_flight"
                    self.clearing_queue = [
                        t for t in self.clearing_queue
                        if not (t.village_id == vid and t.xy == wave.xy)
                    ]
                    for u, cnt in wave.troops.items():
                        if u in live_home:
                            live_home[u] = max(0, live_home[u] - int(cnt))
                    if wave.activate_immediately_after_send:
                        for u, cnt in (wave.row_troops or {}).items():
                            active_need[u] = active_need.get(u, 0) + int(cnt)
                    if not wave.activate_immediately_after_send:
                        continue
                    src_sl = slots_xy.get((vid, wave.xy))
                    list_name = moved_to_list.get((vid, wave.xy)) or (src_sl.list_name if src_sl is not None else "")
                    if not list_name:
                        for pl in vp.lists:
                            if any(r.xy == wave.xy for r in pl.rows):
                                list_name = pl.name
                                break
                    if not list_name:
                        continue
                    if src_sl is not None and not is_canonical_oasis(src_sl.troops, vstate.village_id, vstate.name, vstate.tribe):
                        # Keep non-canonical oasis in closed list until ledgered cutover normalizes it
                        continue
                    orig_closed_list = list_name
                    moved_to_open = False
                    if "-closed-" in list_name or "pending-clear" in list_name:
                        open_list = list_name.replace("-closed-", "-") if "-closed-" in list_name else "v2-oasis-other-1"
                        self.gateway.ensure_list("ListOrganizer", village=vstate, list_name=open_list, only_losses=True, reason="open_oasis_after_clearing")
                        mv = self.gateway.atomic_move_slot(
                            "ListOrganizer",
                            src_list=list_name,
                            dst_list=open_list,
                            xy=wave.xy,
                            village=vstate,
                            target=targets.get(wave.xy),
                            require_inactive=True,
                            reason="move_oasis_to_open_list_after_clearing",
                        )
                        if mv.ok:
                            list_name = open_list
                            moved_to_list[(vid, wave.xy)] = open_list
                            moved_to_open = True
                        else:
                            continue
                    writes_attempted += 1
                    act = self.gateway.set_slot_active(
                        "ListOrganizer",
                        list_name=list_name,
                        xy=wave.xy,
                        active=True,
                        village=vstate,
                        target=targets.get(wave.xy),
                        reason="activate_after_clearing_sent",
                    )
                    if act.ok:
                        writes_ok += 1
                        already_activated.add((vid, wave.xy))
                        if om_w is not None:
                            om_w.clearing_verified = True
                    else:
                        writes_failed += 1
                        if moved_to_open:
                            self.gateway.atomic_move_slot(
                                "ListOrganizer",
                                src_list=list_name,
                                dst_list=orig_closed_list,
                                xy=wave.xy,
                                village=vstate,
                                target=targets.get(wave.xy),
                                require_inactive=True,
                                reason="rollback_oasis_activate_after_clearing",
                            )
                            moved_to_list[(vid, wave.xy)] = orig_closed_list

        # Pass 3: Remaining open-row reorganization / edit_troops / activate within remaining budget.
        if not self.shadow_mode and self.gateway is not None and not budget_exceeded:
            for vid, rem_diffs in deferred.items():
                vt0 = self.clock()
                for d in rem_diffs:
                    if self.clock() >= deadline:
                        budget_exceeded = True
                        break
                    _apply_diff(vid, d)
                per_v_elapsed[vid] = per_v_elapsed.get(vid, 0.0) + max(0.0, self.clock() - vt0)
                if budget_exceeded:
                    break

        # 3. Prioritized bounded oasis clearing queue (efficiency + staleness age)
        self.clearing_queue.sort(
            key=lambda t: -(t.efficiency + (now_wall - t.queued_at) / 600.0)
        )
        if not self.shadow_mode and self.gateway is not None and not budget_exceeded:
            from travian.v2.clearing_plan import observed_strongest_capacity, size_worst_case_clearing
            caps_q = observed_strongest_capacity(oasis_meta)
            q_live_home: dict[int, dict[str, int]] = {}
            q_active_need: dict[int, dict[str, int]] = {}
            for _vid, _vp in plan.villages.items():
                _vs = villages.get(_vid)
                if _vs is None:
                    continue
                q_live_home[_vid] = {u: max(0, int(n or 0)) for u, n in (_vs.home_troops or {}).items()}
                for _w in getattr(_vp, "planned_clearing", []) or []:
                    if getattr(_w, "reserve_this_cycle", False) and (_vid, _w.xy) in already_activated:
                        for u, cnt in (_w.troops or {}).items():
                            if u in q_live_home[_vid]:
                                q_live_home[_vid][u] = max(0, q_live_home[_vid][u] - int(cnt))
                an: dict[str, int] = {}
                for _pl in _vp.lists:
                    if not _pl.active:
                        continue
                    for _r in _pl.rows:
                        if not _r.active:
                            continue
                        for u, n in _r.troops.items():
                            an[u] = an.get(u, 0) + int(n)
                q_active_need[_vid] = an

            remaining: list[ClearingTask] = []
            for task in self.clearing_queue:
                if clearing_dispatched >= self.max_clearing_per_cycle or self.clock() >= deadline:
                    remaining.append(task)
                    continue
                vstate = villages.get(task.village_id)
                if vstate is None:
                    continue
                om_q = oasis_meta.get(task.xy)
                if om_q is not None and (om_q.clearing_verified or om_q.clearing_note == "clearing_in_flight"):
                    continue
                planning = planning_villages[task.village_id]
                if planning.clearing_planned_limit is not None:
                    if task.xy not in planning.reserved_planned_clearing():
                        remaining.append(task)
                        continue
                sl = slots_xy.get((task.village_id, task.xy))
                send_troops = dict(task.troops)
                can_activate_now = False
                row_troops: dict[str, int] = dict(sl.troops) if sl is not None else {}
                if sl is not None:
                    dist = float(sl.distance or 0.0) or ((sl.x - vstate.x) ** 2 + (sl.y - vstate.y) ** 2) ** 0.5
                    wplan = size_worst_case_clearing(
                        village=vstate,
                        xy=task.xy,
                        distance=dist,
                        oasis_type=om_q.oasis_type if om_q else "crop",
                        row_troops=sl.troops,
                        capacity_by_type=caps_q,
                        observed_here=om_q.animals if om_q else None,
                        observed_age_hours=om_q.observed_age_hours if om_q else None,
                        efficiency=task.efficiency,
                    )
                    if wplan.affordable and wplan.troops:
                        send_troops = dict(wplan.troops)
                        can_activate_now = bool(wplan.activate_immediately_after_send)
                lh = q_live_home.get(task.village_id, {})
                an = q_active_need.get(task.village_id, {})
                extra_r = row_troops if can_activate_now else {}
                if lh and any(
                    lh.get(u, 0) < int(cnt) + int(an.get(u, 0)) + int(extra_r.get(u, 0))
                    for u, cnt in send_troops.items() if int(cnt) > 0
                ):
                    remaining.append(task)
                    continue
                res = self.gateway.send_clearing(
                    "ListOrganizer",
                    source_village=vstate,
                    xy=task.xy,
                    troops=send_troops,
                )
                if res.ok:
                    clearing_dispatched += 1
                    for u, cnt in send_troops.items():
                        if u in lh:
                            lh[u] = max(0, lh[u] - int(cnt))
                    if om_q is not None:
                        om_q.clearing_note = "clearing_in_flight"
                    if sl is not None:
                        dist = float(sl.distance or 0.0) or ((sl.x - vstate.x) ** 2 + (sl.y - vstate.y) ** 2) ** 0.5
                        rt = round_trip_hours(
                            dist, vstate.tribe, send_troops,
                            artifact=vstate.artifact_factor, ts_level=vstate.tournament_level,
                            world_speed=vstate.world_speed,
                        )
                        hold = rt * 3600.0
                    else:
                        hold = 48 * 3600.0
                    self._dispatched_clearing.append(
                        (task.village_id, task.xy, dict(send_troops), self.wall_clock() + hold)
                    )
                    sent_wall = self.wall_clock()
                    remember_clearing(
                        self._clearing_landings, task.village_id, task.xy, dict(send_troops),
                        sent_wall, sent_wall + hold / 2.0,
                    )
                    if can_activate_now and sl is not None and is_canonical_oasis(sl.troops, vstate.village_id, vstate.name, vstate.tribe):
                        list_name = moved_to_list.get((task.village_id, task.xy)) or sl.list_name
                        orig_closed = list_name
                        moved_open = False
                        if "-closed-" in list_name or "pending-clear" in list_name:
                            open_list = list_name.replace("-closed-", "-") if "-closed-" in list_name else "v2-oasis-other-1"
                            self.gateway.ensure_list("ListOrganizer", village=vstate, list_name=open_list, only_losses=True, reason="open_oasis_after_clearing")
                            mv = self.gateway.atomic_move_slot(
                                "ListOrganizer",
                                src_list=list_name,
                                dst_list=open_list,
                                xy=task.xy,
                                village=vstate,
                                target=targets.get(task.xy),
                                require_inactive=True,
                                reason="move_oasis_to_open_list_after_clearing",
                            )
                            if mv.ok:
                                list_name = open_list
                                moved_to_list[(task.village_id, task.xy)] = open_list
                                moved_open = True
                            else:
                                list_name = ""
                        if list_name:
                            act = self.gateway.set_slot_active(
                                "ListOrganizer",
                                list_name=list_name,
                                xy=task.xy,
                                active=True,
                                village=vstate,
                                target=targets.get(task.xy),
                                reason="activate_after_clearing_sent",
                            )
                            if act.ok:
                                already_activated.add((task.village_id, task.xy))
                                if om_q is not None:
                                    om_q.clearing_verified = True
                                for u, cnt in row_troops.items():
                                    an[u] = an.get(u, 0) + int(cnt)
                            elif moved_open:
                                self.gateway.atomic_move_slot(
                                    "ListOrganizer",
                                    src_list=list_name,
                                    dst_list=orig_closed,
                                    xy=task.xy,
                                    village=vstate,
                                    target=targets.get(task.xy),
                                    require_inactive=True,
                                    reason="rollback_oasis_activate_after_clearing",
                                )
                                moved_to_list[(task.village_id, task.xy)] = orig_closed
                else:
                    remaining.append(task)
            self.clearing_queue = remaining

        oldest_age = max((now_wall - t.queued_at for t in self.clearing_queue), default=0.0)
        elapsed = max(0.0, self.clock() - t0)
        if elapsed > self.cycle_budget_s:
            budget_exceeded = True

        if self.gateway is not None:
            self.gateway.action_logger.log(
                phase="decision",
                role="ListOrganizer",
                action="plan_cycle",
                result="ok",
                intent="organize_all_villages",
                reason="shadow" if self.shadow_mode else "live",
                params_after={
                    "villages_planned": villages_processed,
                    "total_diffs": sum(len(vp.diffs) for vp in plan.villages.values()),
                    "writes_attempted": writes_attempted,
                    "writes_ok": writes_ok,
                    "writes_failed": writes_failed,
                    "est_total_res_hr": round(plan.total_res_hr),
                    "clearing_dispatched": clearing_dispatched,
                    "clearing_remaining": len(self.clearing_queue),
                    "budget_exceeded": budget_exceeded,
                },
                duration_ms=elapsed * 1000.0,
            )
        return CycleReport(
            cycle_index=self.cycle_index,
            shadow_mode=self.shadow_mode,
            elapsed_s=elapsed,
            budget_s=self.cycle_budget_s,
            budget_exceeded=budget_exceeded,
            villages_planned=villages_processed,
            per_village_elapsed_s=per_v_elapsed,
            total_diffs=sum(len(vp.diffs) for vp in plan.villages.values()),
            writes_attempted=writes_attempted,
            writes_ok=writes_ok,
            writes_failed=writes_failed,
            clearing_dispatched=clearing_dispatched,
            clearing_remaining=len(self.clearing_queue),
            oldest_clearing_age_s=oldest_age,
            observation_graduated=graduated,
            plan=plan,
        )
