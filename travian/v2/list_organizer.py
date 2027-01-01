"""Step 1 ListOrganizer: single-owner classification, efficiency bands, troop sizing, and oasis clustering."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Literal

from travian.v2.efficiency import (
    CYCLES_PER_HOUR,
    compute_row_efficiency,
    estimate_dead_farm_cycle_loot,
    estimate_oasis_cycle_reward,
)
from travian.v2.models import (
    BandSpec,
    DiffOp,
    OasisMeta,
    OrganizePlan,
    PlannedList,
    PlannedRow,
    RaidStat,
    SlotRecord,
    TargetRecord,
    VillagePlan,
    VillageState,
)
from travian.v2.rules import (
    DEFAULT_EFFICIENCY_BANDS,
    DISABLED_VILLAGES,
    MAX_LIST_ROWS,
    OASIS_CLUSTER_TARGET,
    RAID_UNIT_KEYS,
    attack_floor,
    classify_band,
    classify_slot_is_oasis,
    configured_send_interval,
    enforce_attack_floor,
    is_asi,
    is_brick_iron_oasis,
    is_holding_list_name,
    round_trip_hours,
    unit_stat,
    waves_in_flight,
)
from travian.v2.rules import planned_oasis_troops

SizingMode = Literal["unit_aware", "overflow", "same_unit", "baseline"]


def cluster_oases_by_proximity(
    rows: list[PlannedRow],
    *,
    target_per_list: int = OASIS_CLUSTER_TARGET,
    hard_cap: int = MAX_LIST_ROWS,
) -> list[list[PlannedRow]]:
    """Group oases by polar angle + distance around the source village (never exceeding hard_cap)."""
    if not rows:
        return []
    limit = max(1, min(target_per_list, hard_cap))
    if len(rows) <= limit:
        return [list(rows)]
    n_clusters = math.ceil(len(rows) / limit)
    ordered = sorted(rows, key=lambda r: (math.atan2(r.dy, r.dx), r.distance, r.xy))
    per = math.ceil(len(ordered) / n_clusters)
    return [ordered[i : i + per] for i in range(0, len(ordered), per)]


def _chunk_rows(rows: list[PlannedRow], cap: int = MAX_LIST_ROWS) -> list[list[PlannedRow]]:
    if not rows:
        return []
    return [rows[i : i + cap] for i in range(0, len(rows), cap)]


def rank_village_raid_units(village: VillageState) -> list[str]:
    """Rank a village's raidable units by total steady-state throughput.

    Uses total_troops (NOT home_troops) so active raiders out in transit are not penalized.
    Gives a 1.5x preference to true offensive/raid units (attack >= 60) over defensive units
    that require attack_floor == 2 (e.g. Gaul t4 Theutates Thunder over t5 Druidrider).
    """
    candidates: list[tuple[float, str]] = []
    for u in RAID_UNIT_KEYS:
        tot = int(village.total_troops.get(u, 0) or 0)
        if tot < 2:
            continue
        atk, carry, spd = unit_stat(village.tribe, u)
        if carry <= 0:
            continue
        fl = attack_floor(village.tribe, u)
        atk_bonus = 1.5 if atk >= 60 else 1.0
        score = (tot * carry * spd * atk_bonus) / fl
        candidates.append((score, u))
    candidates.sort(key=lambda x: -x[0])
    return [u for _, u in candidates]


def _select_default_unit(village: VillageState) -> str:
    ranked = rank_village_raid_units(village)
    return ranked[0] if ranked else "t5"


def _village_round_trip(village: VillageState, dist: float, troops: dict[str, int]) -> float:
    return round_trip_hours(
        dist,
        village.tribe,
        troops,
        artifact=village.artifact_factor,
        ts_level=village.tournament_level,
        world_speed=village.world_speed,
    )


def _row_needs(row: PlannedRow) -> tuple[dict[str, int], dict[str, int]]:
    steady = {u: n * row.waves for u, n in row.troops.items() if n > 0}
    per_round = {u: n for u, n in row.troops.items() if n > 0}
    return steady, per_round


def _can_afford(
    need_steady: dict[str, int],
    need_round: dict[str, int],
    rem_steady: dict[str, int],
    rem_round: dict[str, int],
) -> bool:
    return all(rem_steady.get(u, 0) >= n for u, n in need_steady.items()) and all(
        rem_round.get(u, 0) >= n for u, n in need_round.items()
    )


def _deduct(
    need_steady: dict[str, int],
    need_round: dict[str, int],
    rem_steady: dict[str, int],
    rem_round: dict[str, int],
) -> None:
    for u, n in need_steady.items():
        rem_steady[u] = rem_steady.get(u, 0) - n
    for u, n in need_round.items():
        rem_round[u] = rem_round.get(u, 0) - n


class ListOrganizer:
    """Single-owner Step 1 planner for all active raiding villages."""

    def __init__(
        self,
        *,
        mode: SizingMode = "unit_aware",
        bands: tuple[BandSpec, ...] = DEFAULT_EFFICIENCY_BANDS,
        oasis_cluster_target: int = OASIS_CLUSTER_TARGET,
        max_list_rows: int = MAX_LIST_ROWS,
        send_interval_seconds: float | None = None,
    ) -> None:
        self.send_interval_seconds = configured_send_interval(send_interval_seconds)
        self.mode = mode
        self.bands = bands
        self.oasis_cluster_target = min(oasis_cluster_target, max_list_rows)
        self.max_list_rows = min(max_list_rows, MAX_LIST_ROWS)
        # Dead farms still inside 觀察效率羊單 (not yet graduated). Set by the discovery pipeline.
        self.observation_pins: set[str] = set()
        self.koala_plans: dict[str, dict] = {}

    def organize(
        self,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, OasisMeta],
        raid_stats: dict[str, RaidStat],
    ) -> OrganizePlan:
        """Compute complete deterministic Step 1 plans across all active villages."""
        self._excluded_settlers: list[dict] = []
        from travian.v2.clearing_plan import observed_strongest_capacity
        capacity_by_type = observed_strongest_capacity(oasis_meta)
        by_vid, quarantine, revived_players = self._prepare_rows(
            villages=villages,
            slots=slots,
            targets=targets,
            oasis_meta=oasis_meta,
            raid_stats=raid_stats,
        )

        # Peter Decision #2: if a real player's dead farm got red/yellow sword,
        # pull ALL of that player's other villages across ALL raiding villages into 死羊復活.
        cross_revived_xys: dict[int, list[str]] = defaultdict(list)
        if revived_players:
            for vid, rows in list(by_vid.items()):
                kept: list[PlannedRow] = []
                for r in rows:
                    if not r.is_oasis and not r.is_natars and r.player_id in revived_players:
                        r.active = False
                        cross_revived_xys[vid].append(r.xy)
                        quarantine[vid].append(r)
                    else:
                        kept.append(r)
                by_vid[vid] = kept

        plan = OrganizePlan(
            mode=self.mode,
            cross_village_revived_players=revived_players,
            cross_village_revived_xys=dict(cross_revived_xys),
        )

        all_vids = sorted(set(by_vid.keys()) | set(quarantine.keys()))
        for vid in all_vids:
            if vid in DISABLED_VILLAGES:
                continue
            vstate = villages.get(vid)
            if vstate is None:
                continue
            vplan = self._organize_village(
                village=vstate,
                rows=by_vid.get(vid, []),
                q_rows=quarantine.get(vid, []),
                oasis_meta=oasis_meta,
                capacity_by_type=capacity_by_type,
            )
            vplan.excluded_settler_rows = [
                row for row in self._excluded_settlers if int(row["village_id"]) == vid
            ]
            plan.villages[vid] = vplan

        from travian.v2.oasis_normalization import disabled_oasis_report, plan_oasis_normalizations
        plan.oasis_normalizations = plan_oasis_normalizations(villages, slots, targets, oasis_meta)
        plan.disabled_oasis_report = disabled_oasis_report(slots, oasis_meta)
        plan.excluded_settler_rows = list(self._excluded_settlers)
        return plan

    def _prepare_rows(
        self,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, OasisMeta],
        raid_stats: dict[str, RaidStat],
    ) -> tuple[dict[int, list[PlannedRow]], dict[int, list[PlannedRow]], set[int]]:
        seen: dict[tuple[int, str], PlannedRow] = {}
        quarantine: dict[int, list[PlannedRow]] = defaultdict(list)
        revived_players: set[int] = set()

        for sl in slots:
            vid = sl.village_id
            if not vid or vid in DISABLED_VILLAGES:
                continue
            vstate = villages.get(vid)
            if vstate is None:
                continue
            tgt = targets.get(sl.xy)
            # Standing rule: NEVER raid ASI
            if is_asi(tgt):
                continue

            is_oasis = classify_slot_is_oasis(sl, oasis_meta)
            # Settler rows (t10) are not farm rows. Exclude them from planning and report them.
            # Do not delete them.
            if not is_oasis and int((sl.troops or {}).get("t10", 0) or 0) > 0:
                self._excluded_settlers.append({
                    "village_id": vid,
                    "village": vstate.name,
                    "xy": sl.xy,
                    "list": sl.list_name,
                    "troops": {u: int(n) for u, n in (sl.troops or {}).items() if int(n or 0) > 0},
                    "active": bool(sl.active),
                    "reason": "settler_t10_not_farm_row",
                })
                continue
            if is_holding_list_name(sl.list_name) and not is_oasis:
                continue
            kp = getattr(self, "koala_plans", {}).get(f"{vid}:{sl.xy}")
            if kp and not is_oasis and not kp.get("admitted"):
                continue

            raw_troops = {u: int(n) for u, n in sl.troops.items() if int(n or 0) > 0}
            if is_oasis:
                # Peter 17:29: budget the village's fixed oasis composition.
                # Non-canonical rows are normalized only once, at cutover.
                troops = planned_oasis_troops(raw_troops, vid, vstate.name)
            else:
                if not raw_troops:
                    du = _select_default_unit(vstate)
                    raw_troops = {du: attack_floor(vstate.tribe, du)}
                troops = enforce_attack_floor(vstate.tribe, raw_troops)
            dist = float(sl.distance or math.hypot(sl.x - vstate.x, sl.y - vstate.y) or 10.0)
            rt_h = _village_round_trip(vstate, dist, troops)
            waves = waves_in_flight(rt_h, self.send_interval_seconds)
            om = oasis_meta.get(sl.xy)
            otype = om.oasis_type if om else ""
            rstat = raid_stats.get(sl.xy)

            if is_oasis:
                exp_res = estimate_oasis_cycle_reward(
                    sl.xy, oasis_meta, send_interval_seconds=self.send_interval_seconds
                )
                oasis_kind: Literal["brick_iron", "other"] | None = (
                    "brick_iron" if is_brick_iron_oasis(otype, sl.list_name) else "other"
                )
            else:
                exp_res = estimate_dead_farm_cycle_loot(sl, tgt, rstat, tribe=vstate.tribe)
                if kp and kp.get("admitted") and (rstat is None or rstat.n < 1):
                    exp_res = float(kp.get("loot") or exp_res)
                oasis_kind = None

            eff_res, eff = compute_row_efficiency(
                tribe=vstate.tribe,
                troops=troops,
                rt_hours=rt_h,
                expected_cycle_res=exp_res,
                is_oasis=is_oasis,
            )

            row = PlannedRow(
                village_id=vid,
                xy=sl.xy,
                x=sl.x,
                y=sl.y,
                dx=sl.x - vstate.x,
                dy=sl.y - vstate.y,
                distance=dist,
                is_oasis=is_oasis,
                oasis_kind=oasis_kind,
                is_natars=bool(tgt.is_natars) if tgt else False,
                player_id=tgt.player_id if tgt else None,
                troops=dict(troops),
                orig_troops=dict(raw_troops) if is_oasis else dict(troops),
                rt_hours=rt_h,
                waves=waves,
                expected_cycle_res=exp_res,
                effective_cycle_res=eff_res,
                efficiency=eff,
                active=False,
                icon=sl.icon,
                source_list_id=sl.list_id,
                source_list_name=sl.list_name,
                source_slot_id=sl.slot_id,
                source_was_active=sl.active,
                full_bag=bool(rstat and rstat.consecutive_full_bags >= 1 and not is_oasis),
                consecutive_full_bags=int(rstat.consecutive_full_bags) if (rstat and not is_oasis) else 0,
                clearing_verified=bool(om.clearing_verified) if (om and is_oasis) else False,
                clearing_in_flight=bool(om and is_oasis and om.clearing_note == "clearing_in_flight"),
            )

            # Dead-farm red (3) / yellow (2) sword rows -> deactivated quarantine.
            # Oasis red/yellow is NOT quarantine: Peter requires the row back on its oasis
            # list, a clearing wave, then activation as soon as that clearing has landed.
            acknowledged = bool(kp and kp.get("admitted") and int(kp.get("ack_icon") or 0) == int(sl.icon or 0))
            if sl.icon in (2, 3) and not is_oasis and not acknowledged:
                quarantine[vid].append(row)
                if not is_oasis and not row.is_natars and row.player_id is not None:
                    revived_players.add(row.player_id)
                continue

            key = (vid, sl.xy)
            prev = seen.get(key)
            if prev is None or (sl.active and not prev.source_was_active) or row.efficiency > prev.efficiency:
                seen[key] = row

        by_vid: dict[int, list[PlannedRow]] = defaultdict(list)
        for row in seen.values():
            by_vid[row.village_id].append(row)
        return by_vid, quarantine, revived_players

    def _organize_village(
        self,
        *,
        village: VillageState,
        rows: list[PlannedRow],
        q_rows: list[PlannedRow],
        oasis_meta: dict | None = None,
        capacity_by_type: dict | None = None,
    ) -> VillagePlan:
        tribe = village.tribe
        observation_rows = [
            r for r in rows
            if not r.is_oasis and r.xy in self.observation_pins and "觀察效率" in (r.source_list_name or "")
        ]
        if observation_rows:
            pinned = {id(r) for r in observation_rows}
            rows = [r for r in rows if id(r) not in pinned]
        total = {u: int(n) for u, n in village.total_troops.items() if int(n or 0) > 0}
        raid_units = {u: n for u, n in total.items() if unit_stat(tribe, u)[1] > 0}
        ranked_units = rank_village_raid_units(village)

        # Phase 1: Initial troop sizing for dead-farm rows (oases keep clearing-sized troops)
        if self.mode == "unit_aware" and ranked_units:
            primary_u = ranked_units[0]
            fl = attack_floor(tribe, primary_u)
            for r in rows:
                if r.is_oasis:
                    r.troops = planned_oasis_troops(r.orig_troops, village.village_id, village.name)
                else:
                    r.troops = {primary_u: fl}
        elif self.mode == "same_unit":
            for r in rows:
                if r.is_oasis:
                    r.troops = planned_oasis_troops(r.orig_troops, village.village_id, village.name)
                else:
                    u = next(iter(r.orig_troops))
                    r.troops = {u: attack_floor(tribe, u)}
        else:
            # baseline: keep orig_troops with attack<84.5 floor
            for r in rows:
                r.troops = planned_oasis_troops(r.orig_troops, village.village_id, village.name) if r.is_oasis else enforce_attack_floor(tribe, r.orig_troops)

        # Fortified KOALA rows start at their lossless floor and never lose previously added troops.
        for r in rows:
            kp = self._koala_plan(village.village_id, r)
            if kp:
                r.troops = self._koala_preserved_troops(r, kp)

        # Recompute rt_hours, waves, efficiency, and band
        for r in rows:
            self._refresh_row_metrics(tribe, r, village)
            if not r.is_oasis:
                r.band_name = classify_band(r.efficiency, self.bands)

        dead_rows = [r for r in rows if not r.is_oasis]
        bi_oases = [r for r in rows if r.is_oasis and r.oasis_kind == "brick_iron"]
        oth_oases = [r for r in rows if r.is_oasis and r.oasis_kind != "brick_iron"]

        # Peter 16:10 + §8.2: budget = total troops minus clearing reserve (in flight + planned).
        # Each open row commits troops_per_wave * ceil(round_trip / send_interval).
        clearing_reserve = village.clearing_reserve()
        budget = village.steady_budget()
        rem_steady = dict(budget)

        # Closed oases without verified clearing cannot open and consume zero farm-list budget.
        eligible_oases: list[PlannedRow] = []
        for r in bi_oases + oth_oases:
            sword = r.icon in (2, 3)
            # Peter 16:48: an open oasis that turned red/yellow stays open only while a
            # clearing wave is already in flight; otherwise close it and clear first.
            keep_open_while_clearing = sword and r.source_was_active and r.clearing_in_flight
            unverified_closed = not r.source_was_active and not r.clearing_verified
            # A previous clearing_verified must not keep an OPEN oasis row raiding
            # after animals respawn and the row turns red/yellow. Peter 16:48:
            # close it and clear again unless a clearing wave is already in flight.
            sword_on_open = sword and r.source_was_active and not keep_open_while_clearing
            sword_needs_clear = (
                sword_on_open
                or (sword and not r.clearing_verified and not keep_open_while_clearing)
            )
            om_now = (oasis_meta or {}).get(r.xy)
            animals_now = sum(int(n or 0) for n in ((om_now.animals if om_now else {}) or {}).values())
            observed_animals_present = (
                animals_now > 0
                and om_now is not None
                and om_now.observed_age_hours is not None
                and float(om_now.observed_age_hours) <= 2.0
                and not r.clearing_in_flight
            )
            if unverified_closed or sword_needs_clear or observed_animals_present:
                r.active = False
                r.needs_clearing = True
            else:
                r.active = False
                eligible_oases.append(r)
                if self._predict_strong_respawn_before_arrival(village, r, om_now):
                    r.preempt_clear = True
        for r in dead_rows:
            r.active = False

        planned_clearing = self._schedule_clearing(
            village=village,
            rows=bi_oases + oth_oases,
            oasis_meta=oasis_meta or {},
            capacity_by_type=capacity_by_type or {},
        )
        # Budget starts from total_troops minus physically in-flight clearing troops only.
        # New planned_clearing waves are reserved AFTER active farm lists claim their
        # steady-state budget so clearing ONLY uses remaining surplus (never starving active lists).
        scheduled_xy = {w.xy for w in planned_clearing}
        clearing_reserve = dict(village.clearing_inflight)
        for xy, troops in village.reserved_planned_clearing().items():
            if xy in scheduled_xy:
                continue
            for u, n in troops.items():
                clearing_reserve[u] = clearing_reserve.get(u, 0) + max(0, int(n or 0))
        budget = {
            u: max(0, int(n or 0) - int(clearing_reserve.get(u, 0)))
            for u, n in village.total_troops.items()
            if int(n or 0) > 0
        }
        rem_steady = dict(budget)

        # §8.2 Unified marginal-gain allocation across dead farms AND oases on one efficiency scale.
        # Every candidate starts at n = 0 (closed). Oasis rows are all-or-nothing at their fixed
        # canonical composition (never resized). Dead-farm rows open at attack_floor(u) and upsize
        # by highest marginal gain MG = ΔL / (Δn * RT) until saturated or steady budget is exhausted.
        opened_oasis_xy: set[str] = set()
        opened_dead: set[str] = set()
        # Pre-compute unit choices for dead-farm initial opening
        dead_unit_options: dict[str, list[str]] = {}
        for r in dead_rows:
            if self.mode == "unit_aware":
                opts = list(ranked_units) if ranked_units else [next(iter(r.troops))]
            elif self.mode == "overflow":
                u0 = next(iter(r.orig_troops), "") or (ranked_units[0] if ranked_units else "t1")
                opts = [u0] + [u for u in ranked_units if u != u0]
            elif self.mode == "same_unit":
                u0 = next(iter(r.orig_troops), "") or (ranked_units[0] if ranked_units else "t1")
                opts = [u0]
            else:
                opts = []
            dead_unit_options[r.xy] = opts

        while True:
            best_mg = 0.0
            best_kind = ""
            best_row: PlannedRow | None = None
            best_unit = ""
            best_step = 0
            best_need: dict[str, int] = {}

            # 1) Candidate oasis rows (all-or-nothing fixed canonical composition)
            for r in eligible_oases:
                if r.xy in opened_oasis_xy:
                    continue
                tot_n = sum(r.troops.values())
                if tot_n <= 0 or r.expected_cycle_res <= 0:
                    continue
                need = {u: cnt * r.waves for u, cnt in r.troops.items() if cnt > 0}
                if any(rem_steady.get(u, 0) < n for u, n in need.items()):
                    continue
                mg = r.expected_cycle_res / max(1e-6, tot_n * r.rt_hours)
                if mg > best_mg:
                    best_mg = mg
                    best_kind = "oasis"
                    best_row = r
                    best_unit = ""
                    best_step = tot_n
                    best_need = need

            # 2) Candidate dead-farm rows (open at floor OR upsize along concave loot curve)
            for r in dead_rows:
                kp = self._koala_plan(village.village_id, r)
                if kp and r.xy not in opened_dead:
                    initial = self._koala_preserved_troops(r, kp)
                    rt_k = _village_round_trip(village, r.distance, initial)
                    waves_k = waves_in_flight(rt_k, self.send_interval_seconds)
                    need_k = {u: n * waves_k for u, n in initial.items() if n > 0}
                    if not need_k or any(rem_steady.get(u, 0) < n for u, n in need_k.items()):
                        continue
                    cap_k = sum(n * unit_stat(tribe, u)[1] for u, n in initial.items())
                    gain_k = min(float(cap_k), r.expected_cycle_res)
                    mg = gain_k / max(1e-6, sum(initial.values()) * rt_k)
                    if mg > best_mg:
                        best_mg = mg
                        best_kind = "dead_koala"
                        best_row = r
                        best_unit = ""
                        best_step = 0
                        best_need = need_k
                    continue
                if self.mode == "baseline":
                    if r.xy in opened_dead:
                        continue
                    tot_n = sum(r.troops.values())
                    if tot_n <= 0 or r.effective_cycle_res <= 0:
                        continue
                    need = {u: cnt * r.waves for u, cnt in r.troops.items() if cnt > 0}
                    if any(rem_steady.get(u, 0) < n for u, n in need.items()):
                        continue
                    mg = r.efficiency
                    if mg > best_mg:
                        best_mg = mg
                        best_kind = "dead_baseline"
                        best_row = r
                        best_unit = ""
                        best_step = tot_n
                        best_need = need
                    continue

                if r.xy not in opened_dead:
                    opts = dead_unit_options.get(r.xy, ())
                    if self.mode == "overflow" and opts:
                        u0 = opts[0]
                        fl0 = attack_floor(tribe, u0)
                        rt0 = _village_round_trip(village, r.distance, {u0: fl0})
                        w0 = waves_in_flight(rt0, self.send_interval_seconds)
                        opts = [u0] if rem_steady.get(u0, 0) >= fl0 * w0 else opts[1:]
                    for u in opts:
                        _, carry_u, _ = unit_stat(tribe, u)
                        if carry_u <= 0:
                            continue
                        fl = attack_floor(tribe, u)
                        rt = _village_round_trip(village, r.distance, {u: fl})
                        w = waves_in_flight(rt, self.send_interval_seconds)
                        need_u = fl * w
                        if rem_steady.get(u, 0) < need_u:
                            continue
                        gain = min(float(fl * carry_u), r.expected_cycle_res)
                        if gain <= 0:
                            continue
                        mg = gain / max(1e-6, fl * rt)
                        if mg > best_mg:
                            best_mg = mg
                            best_kind = "dead_open"
                            best_row = r
                            best_unit = u
                            best_step = fl
                            best_need = {u: need_u}
                else:
                    u = next(iter(r.troops))
                    _, carry_u, _ = unit_stat(tribe, u)
                    if carry_u <= 0:
                        continue
                    cur_n = r.troops[u]
                    cur_cap = cur_n * carry_u
                    if kp:
                        cur_cap = sum(n * unit_stat(tribe, k)[1] for k, n in r.troops.items())
                    if cur_cap >= r.expected_cycle_res:
                        continue
                    max_add = rem_steady.get(u, 0) // max(1, r.waves)
                    if kp:
                        home_k = int(village.home_troops.get(u, 0) or 0)
                        max_add = min(max_add, max(0, home_k - cur_n))
                    if max_add <= 0:
                        continue
                    rem_res = r.expected_cycle_res - cur_cap
                    full_steps = int(rem_res // carry_u)
                    if full_steps >= 1:
                        step = min(max_add, full_steps)
                        gain = float(step * carry_u)
                    else:
                        step = 1
                        gain = rem_res
                    mg = gain / max(1e-6, step * r.rt_hours)
                    if mg > best_mg:
                        best_mg = mg
                        best_kind = "dead_upsize"
                        best_row = r
                        best_unit = u
                        best_step = step
                        best_need = {u: step * r.waves}

            if best_row is None or best_mg <= 0.0:
                break

            for u, n in best_need.items():
                rem_steady[u] = rem_steady.get(u, 0) - n

            if best_kind == "oasis":
                best_row.active = True
                opened_oasis_xy.add(best_row.xy)
            elif best_kind == "dead_baseline":
                best_row.active = True
                opened_dead.add(best_row.xy)
            elif best_kind == "dead_koala":
                best_row.active = True
                best_row.troops = self._koala_preserved_troops(
                    best_row, self._koala_plan(village.village_id, best_row) or {}
                )
                opened_dead.add(best_row.xy)
                self._refresh_row_metrics(tribe, best_row, village)
            elif best_kind == "dead_open":
                best_row.active = True
                best_row.troops = {best_unit: best_step}
                opened_dead.add(best_row.xy)
                self._refresh_row_metrics(tribe, best_row, village)
            elif best_kind == "dead_upsize":
                best_row.troops[best_unit] = best_row.troops.get(best_unit, 0) + best_step
                self._refresh_row_metrics(tribe, best_row, village)

        # Pass 2 (Surplus Headroom): allocate remaining idle steady-state troops as carry buffer
        # (up to 2.0x expected_cycle_res, min 240 carry) on open dead farms ranked by efficiency,
        # reserving 15% of each unit pool for clearing waves.
        if self.mode != "baseline":
            surplus_rem = {
                u: max(0, rem_steady.get(u, 0) - int(0.15 * budget.get(u, 0)))
                for u in rem_steady
            }
            for r in sorted(
                [row for row in dead_rows if row.active and row.troops],
                key=lambda x: -x.efficiency,
            ):
                u = next(iter(r.troops))
                _, carry_u, _ = unit_stat(tribe, u)
                if carry_u <= 0 or r.waves <= 0:
                    continue
                target_cap = max(240.0, r.expected_cycle_res * 2.0)
                cur_cap = r.troops[u] * carry_u
                kp = self._koala_plan(village.village_id, r)
                if kp:
                    cur_cap = sum(n * unit_stat(tribe, k)[1] for k, n in r.troops.items())
                if cur_cap >= target_cap:
                    continue
                add_need = int(math.ceil((target_cap - cur_cap) / carry_u))
                max_add = surplus_rem.get(u, 0) // max(1, r.waves)
                if kp:
                    home_k = int(village.home_troops.get(u, 0) or 0)
                    max_add = min(max_add, max(0, home_k - r.troops[u]))
                step = min(add_need, max_add)
                if step > 0:
                    r.troops[u] += step
                    surplus_rem[u] -= step * r.waves
                    rem_steady[u] -= step * r.waves
                    self._refresh_row_metrics(tribe, r, village)

        # Reserve planned clearing waves strictly from remaining steady-state surplus,
        # ranked by oasis efficiency descending (never starving active farm lists).
        if planned_clearing:
            limit = village.clearing_planned_limit
            if limit is None:
                limit = 5
            ranked_waves = sorted(
                [w for w in planned_clearing if w.affordable and w.troops],
                key=lambda w: (-w.efficiency, w.one_way_hours, w.xy),
            )
            reserved_cnt = 0
            for wave in ranked_waves:
                if reserved_cnt >= max(0, int(limit)):
                    break
                need = dict(wave.troops)
                if all(rem_steady.get(u, 0) >= int(cnt) for u, cnt in need.items() if int(cnt) > 0):
                    wave.reserve_this_cycle = True
                    reserved_cnt += 1
                    for u, cnt in need.items():
                        rem_steady[u] = max(0, rem_steady.get(u, 0) - int(cnt))
                    for u, cnt in wave.troops.items():
                        clearing_reserve[u] = clearing_reserve.get(u, 0) + int(cnt)

        # Refresh band classification after final sizing and group into whole open / closed lists.
        for r in dead_rows:
            self._refresh_row_metrics(tribe, r, village)
            r.band_name = classify_band(r.efficiency, self.bands)

        planned_dead_lists: list[PlannedList] = []
        for b in self.bands:
            b_rows = sorted([r for r in dead_rows if r.band_name == b.name], key=lambda x: -x.efficiency)
            if not b_rows:
                continue
            open_part = [r for r in b_rows if r.active]
            closed_part = [r for r in b_rows if not r.active]
            if open_part:
                chunks = _chunk_rows(open_part, self.max_list_rows)
                for ci, ch in enumerate(chunks, 1):
                    nm = f"v2-dead-{b.name}" if len(chunks) == 1 else f"v2-dead-{b.name}-{ci}"
                    planned_dead_lists.append(
                        PlannedList(name=nm, kind="dead", active=True, rows=ch, band_name=b.name)
                    )
            if closed_part:
                chunks = _chunk_rows(closed_part, self.max_list_rows)
                for ci, ch in enumerate(chunks, 1):
                    nm = (
                        f"v2-dead-{b.name}-tail"
                        if len(chunks) == 1
                        else f"v2-dead-{b.name}-tail-{ci}"
                    )
                    planned_dead_lists.append(
                        PlannedList(
                            name=nm,
                            kind="dead",
                            active=False,
                            rows=ch,
                            band_name=b.name,
                            close_reason="troop_shortage",
                        )
                    )

        # Final planner-side floor enforcement on every planned row (attack<84.5 => >=2).
        for r in rows:
            fixed = planned_oasis_troops(r.orig_troops, village.village_id, village.name) if r.is_oasis else enforce_attack_floor(tribe, r.troops)
            if fixed != r.troops:
                r.troops = fixed
                self._refresh_row_metrics(tribe, r, village)

        for r in rows:
            kp = self._koala_plan(village.village_id, r)
            if kp:
                minimum = {u: int(n) for u, n in (kp.get("minimum") or {}).items() if int(n) > 0}
                preserved = self._koala_preserved_troops(r, kp)
                for u, n in minimum.items():
                    preserved[u] = max(int(preserved.get(u, 0)), n)
                for u, n in r.troops.items():
                    preserved[u] = max(int(preserved.get(u, 0)), int(n))
                if preserved != r.troops:
                    r.troops = preserved
                    self._refresh_row_metrics(tribe, r, village)


        # Build oasis PlannedLists: Brick/Iron first, then Other; never mix open & closed in one list!
        planned_oasis_lists: list[PlannedList] = []
        for kind, o_rows, prefix in (
            ("oasis_brick_iron", bi_oases, "v2-oasis-brick-iron"),
            ("oasis_other", oth_oases, "v2-oasis-other"),
        ):
            open_o = [r for r in o_rows if r.xy in opened_oasis_xy]
            closed_o = [r for r in o_rows if r.xy not in opened_oasis_xy]
            for ci, cl in enumerate(
                cluster_oases_by_proximity(
                    open_o, target_per_list=self.oasis_cluster_target, hard_cap=self.max_list_rows
                ),
                1,
            ):
                planned_oasis_lists.append(
                    PlannedList(name=f"{prefix}-{ci}", kind=kind, active=True, rows=cl)  # type: ignore[arg-type]
                )
            for ci, cl in enumerate(
                cluster_oases_by_proximity(
                    closed_o, target_per_list=self.oasis_cluster_target, hard_cap=self.max_list_rows
                ),
                1,
            ):
                planned_oasis_lists.append(
                    PlannedList(
                        name=f"{prefix}-closed-{ci}",
                        kind=kind,  # type: ignore[arg-type]
                        active=False,
                        rows=cl,
                        close_reason="needs_clearing" if any(x.needs_clearing for x in cl) else "troop_shortage",
                    )
                )

        # Observation rows stay together in 觀察效率羊單 until graduation. The whole list is
        # open or closed together, and it never mixes with oasis rows.
        if observation_rows:
            affordable = True
            need_total: dict[str, int] = {}
            for r in observation_rows:
                for u, n in _row_needs(r)[0].items():
                    need_total[u] = need_total.get(u, 0) + int(n)
            affordable = all(need_total.get(u, 0) <= rem_steady.get(u, 0) for u in need_total)
            for r in observation_rows:
                r.active = affordable
            planned_dead_lists.append(
                PlannedList(
                    name="觀察效率羊單",
                    kind="observation",
                    active=affordable,
                    rows=observation_rows,
                    close_reason="" if affordable else "troop_shortage",
                )
            )

        # IMPORTANT: Oases BEFORE dead farms in display/Start-all order!
        all_lists = planned_oasis_lists + planned_dead_lists

        # Quarantine lists (deactivated, sorted by previous efficiency descending)
        q_red = sorted([r for r in q_rows if r.icon == 3], key=lambda x: -x.efficiency)
        q_yel = sorted([r for r in q_rows if r.icon != 3], key=lambda x: -x.efficiency)
        for r in q_red + q_yel:
            r.active = False

        for pl in all_lists:
            pl.send_interval_seconds = self.send_interval_seconds

        # Compute metrics & minimal diffs
        est_dead_hr = sum(pl.est_res_per_hour for pl in planned_dead_lists if pl.active)
        est_oasis_hr = sum(pl.est_res_per_hour for pl in planned_oasis_lists if pl.active)
        committed: dict[str, int] = defaultdict(int)
        for pl in planned_oasis_lists + planned_dead_lists:
            if pl.active:
                for r in pl.rows:
                    if r.active:
                        for u, n in _row_needs(r)[0].items():
                            committed[u] += n
        used_steady = sum(committed.get(u, 0) for u in raid_units)
        uncertainties = list(village.budget_uncertainties)
        if village.tournament_level is None and not any("tournament square" in x for x in uncertainties):
            uncertainties.append("uncertain: tournament square unavailable; using level 0")

        diffs: list[DiffOp] = []
        for pl in all_lists:
            for r in pl.rows:
                moved = bool(r.source_list_name and r.source_list_name != pl.name)
                if moved:
                    diffs.append(
                        DiffOp(
                            op="move_slot",
                            village_id=village.village_id,
                            xy=r.xy,
                            source_list=r.source_list_name,
                            target_list=pl.name,
                            source_list_id=r.source_list_id,
                            source_slot_id=r.source_slot_id,
                            reason="reorganize_list",
                        )
                    )
                if not r.is_oasis and r.troops != r.orig_troops:
                    diffs.append(
                        DiffOp(
                            op="edit_troops",
                            village_id=village.village_id,
                            xy=r.xy,
                            source_list=r.source_list_name,
                            target_list=pl.name,
                            source_list_id=r.source_list_id,
                            source_slot_id=r.source_slot_id,
                            troops=dict(r.troops),
                            reason=f"mode={self.mode}",
                        )
                    )
                if moved:
                    # atomic_move_slot deactivates before moving; activate in target_list if planned open.
                    if r.active:
                        diffs.append(
                            DiffOp(
                                op="activate",
                                village_id=village.village_id,
                                xy=r.xy,
                                source_list=pl.name,
                                target_list=pl.name,
                                source_list_id=r.source_list_id,
                                source_slot_id=r.source_slot_id,
                                reason="open_after_move",
                            )
                        )
                elif r.active and not r.source_was_active:
                    diffs.append(
                        DiffOp(
                            op="activate",
                            village_id=village.village_id,
                            xy=r.xy,
                            source_list=r.source_list_name,
                            target_list=pl.name,
                            source_list_id=r.source_list_id,
                            source_slot_id=r.source_slot_id,
                            reason="open_by_efficiency",
                        )
                    )
                elif r.needs_clearing:
                    diffs.append(
                        DiffOp(
                            op="deactivate",
                            village_id=village.village_id,
                            xy=r.xy,
                            source_list=r.source_list_name,
                            target_list=pl.name,
                            source_list_id=r.source_list_id,
                            source_slot_id=r.source_slot_id,
                            reason="needs_clearing_before_open",
                        )
                    )
                elif not r.active and r.source_was_active:
                    diffs.append(
                        DiffOp(
                            op="deactivate",
                            village_id=village.village_id,
                            xy=r.xy,
                            source_list=r.source_list_name,
                            target_list=pl.name,
                            source_list_id=r.source_list_id,
                            source_slot_id=r.source_slot_id,
                            reason=pl.close_reason or "troop_shortage",
                        )
                    )
        for r in q_red:
            diffs.append(
                DiffOp(
                    op="quarantine_move",
                    village_id=village.village_id,
                    xy=r.xy,
                    source_list=r.source_list_name,
                    target_list="v2-red-sword",
                    source_list_id=r.source_list_id,
                    source_slot_id=r.source_slot_id,
                    reason="red_sword",
                )
            )
        for r in q_yel:
            diffs.append(
                DiffOp(
                    op="quarantine_move",
                    village_id=village.village_id,
                    xy=r.xy,
                    source_list=r.source_list_name,
                    target_list="v2-yellow-sword" if r.icon == 2 else "死羊復活",
                    source_list_id=r.source_list_id,
                    source_slot_id=r.source_slot_id,
                    reason="yellow_sword" if r.icon == 2 else "same_player_revived",
                )
            )

        for wave in planned_clearing:
            diffs.append(
                DiffOp(
                    op="send_clearing",
                    village_id=village.village_id,
                    xy=wave.xy,
                    target_list="",
                    troops=dict(wave.troops),
                    reason=wave.reason,
                )
            )

        return VillagePlan(
            village_id=village.village_id,
            village_name=village.name,
            tribe=tribe,
            lists=all_lists,
            quarantine_red=q_red,
            quarantine_yellow=q_yel,
            troops_used_steady=used_steady,
            troops_owned_raid=sum(raid_units.values()),
            est_dead_res_hr=est_dead_hr,
            est_oasis_res_hr=est_oasis_hr,
            diffs=diffs,
            clearing_reserve=clearing_reserve,
            budget=budget,
            committed=dict(committed),
            send_interval_seconds=self.send_interval_seconds,
            budget_uncertainties=uncertainties,
            planned_clearing=planned_clearing,
        )


    def _predict_strong_respawn_before_arrival(self, village: VillageState, r: PlannedRow, om) -> bool:
        """Plan an early clearing wave from the latest report and the nerd respawn model.

        The row stays open: the orchestrator sends clearing first, then the same
        cycle's Start all sends the fixed oasis troops (Peter 23:39).
        """
        if not getattr(self, "predict_enabled", True):
            return False
        if om is None or r.clearing_in_flight or not r.source_was_active:
            return False
        otype = str(om.oasis_type or "").lower()
        if otype not in ("crop", "crop50"):
            return False
        last_clear = getattr(om, "last_clear_cycle", None)
        if last_clear is not None:
            elapsed_s = max(0, int(getattr(self, "cycle_index", 0)) - int(last_clear)) * 660.0
        else:
            landing = getattr(self, "clearing_landings", {}).get((village.village_id, r.xy))
            if landing is not None:
                elapsed_s = float(getattr(self, "now_wall", 0.0)) - float(landing)
                if elapsed_s < 0:
                    return False
            elif om.last_cleared_hours_ago is not None:
                elapsed_s = max(0.0, float(om.last_cleared_hours_ago) * 3600.0)
            else:
                return False
        from travian.v2.respawn_forecast import forecast_strong_respawn
        raid_one_way_s = 1800.0 * _village_round_trip(village, r.distance, r.troops)
        age = om.observed_age_hours if om.observed_age_hours is not None else om.last_report_age_hours
        return forecast_strong_respawn(
            tribe=village.tribe,
            animals=om.animals,
            elapsed_since_clear_s=elapsed_s,
            raid_one_way_s=raid_one_way_s,
            report_age_s=max(0.0, float(age or 0.0) * 3600.0),
        )

    def _schedule_clearing(self, *, village, rows, oasis_meta, capacity_by_type):
        from travian.v2.clearing_plan import size_worst_case_clearing

        waves = []
        for r in rows:
            if not (r.needs_clearing or r.preempt_clear) or r.clearing_in_flight:
                continue
            om = oasis_meta.get(r.xy)
            wave = size_worst_case_clearing(
                village=village,
                xy=r.xy,
                distance=r.distance,
                oasis_type=(om.oasis_type if om else ""),
                row_troops=dict(r.troops),
                capacity_by_type=capacity_by_type,
                observed_here=(om.animals if om else None),
                observed_age_hours=(om.observed_age_hours if om else None),
                efficiency=r.efficiency,
            )
            waves.append(wave)
        waves.sort(key=lambda w: (-w.efficiency, w.one_way_hours, w.xy))
        owned = {u: int(n or 0) for u, n in village.total_troops.items()}
        used = {u: int(n or 0) for u, n in village.clearing_inflight.items()}
        for wave in waves:
            if not wave.troops:
                wave.affordable = False
                continue
            ok = all(used.get(u, 0) + int(n) <= owned.get(u, 0) for u, n in wave.troops.items())
            wave.affordable = ok
            if ok:
                for u, n in wave.troops.items():
                    used[u] = used.get(u, 0) + int(n)
            else:
                wave.reason = "clearing_troops_exceed_total"
        return waves

    def _koala_plan(self, vid: int, r: PlannedRow) -> dict | None:
        if r.is_oasis:
            return None
        kp = getattr(self, "koala_plans", {}).get(f"{vid}:{r.xy}")
        return kp if kp and kp.get("admitted") and kp.get("minimum") else None

    @staticmethod
    def _koala_preserved_troops(r: PlannedRow, kp: dict) -> dict[str, int]:
        minimum = {u: int(n) for u, n in (kp.get("minimum") or {}).items() if int(n) > 0}
        original = {u: int(n) for u, n in (r.orig_troops or {}).items() if int(n) > 0}
        if set(original) == set(minimum):
            return {u: max(n, original.get(u, 0)) for u, n in minimum.items()}
        return minimum

    def _refresh_row_metrics(self, tribe: int, r: PlannedRow, village: VillageState | None = None) -> None:
        if village is not None:
            r.rt_hours = _village_round_trip(village, r.distance, r.troops)
        else:
            r.rt_hours = round_trip_hours(r.distance, tribe, r.troops)
        r.waves = waves_in_flight(r.rt_hours, self.send_interval_seconds)
        eff_res, eff = compute_row_efficiency(
            tribe=tribe,
            troops=r.troops,
            rt_hours=r.rt_hours,
            expected_cycle_res=r.expected_cycle_res,
            is_oasis=r.is_oasis,
        )
        r.effective_cycle_res = eff_res
        r.efficiency = eff
