"""Shadow invariants for every Peter standing rule in the v2 spec.

Each invariant returns violation strings; an empty list means the plan satisfies it.
"""
from __future__ import annotations

from typing import Any

from travian.v2.models import OrganizePlan, RaidStat, SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    is_asi,
    is_brick_iron_oasis,
    is_holding_list_name,
    is_koala,
    round_trip_hours,
    waves_in_flight,
)
from travian.v2.rules import canonical_oasis_troops, clean_troops, classify_slot_is_oasis, is_canonical_oasis, oasis_cutover_started

INVARIANT_NAMES = (
    "disabled_village",
    "asi_never_raided",
    "koala_conquered_removed",
    "min_troop_floor",
    "clearing_before_oasis_open",
    "no_mixed_active_inactive_lists",
    "no_active_holding_rows",
    "affordable_within_total_troops",
    "oasis_dead_never_mixed",
    "clay_iron_oasis_split",
    "oasis_lists_before_dead_lists",
    "list_row_cap_100",
    "no_duplicate_rows",
    "quarantine_rows_inactive",
    "oasis_troops_unchanged",
    "oasis_troops_canonical",
)


def _planned_rows(vp):
    for pl in vp.lists:
        for r in pl.rows:
            yield pl, r


def check_plan_invariants(
    plan: OrganizePlan,
    *,
    villages: dict[int, VillageState],
    slots: list[SlotRecord],
    targets: dict[str, TargetRecord],
    raid_stats: dict[str, RaidStat],
    oasis_meta: dict[str, Any] | None = None,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Return (violations, contradictions, per-invariant violation counts)."""
    v: dict[str, list[str]] = {k: [] for k in INVARIANT_NAMES}
    contradictions: list[str] = []
    oasis_meta = oasis_meta or {}

    live_by_vid_xy: dict[tuple[int, str], SlotRecord] = {}
    for s in slots:
        key = (s.village_id, s.xy)
        prev = live_by_vid_xy.get(key)
        if prev is None or (s.active and not prev.active):
            live_by_vid_xy[key] = s

    # Live holding-list rows that are active in the game and that the plan leaves active.
    planned_active: dict[tuple[int, str], bool] = {}

    for vid, vp in plan.villages.items():
        if vid in DISABLED_VILLAGES:
            v["disabled_village"].append(f"vid={vid} disabled_village_included")
        village = villages.get(vid)
        tribe = village.tribe if village else vp.tribe
        seen: dict[str, str] = {}
        seen_dead = False
        used: dict[str, int] = {}
        for pl in vp.lists:
            if pl.kind == "dead":
                seen_dead = True
            elif pl.kind.startswith("oasis") and seen_dead:
                v["oasis_lists_before_dead_lists"].append(f"vid={vid} oasis_after_dead:{pl.name}")
            if len(pl.rows) > 100:
                v["list_row_cap_100"].append(f"vid={vid} list_gt_100:{pl.name}={len(pl.rows)}")
            if is_holding_list_name(pl.name) and pl.active:
                v["no_active_holding_rows"].append(f"vid={vid} planned_holding_list_active:{pl.name}")
            states = set()
            kinds = set()
            oasis_kinds = set()
            for r in pl.rows:
                states.add(bool(r.active))
                kinds.add("oasis" if r.is_oasis else "dead")
                if r.is_oasis:
                    oasis_kinds.add(r.oasis_kind)
                st = f"{pl.name}:{'OPEN' if pl.active else 'CLOSED'}"
                if r.xy in seen:
                    contradictions.append(f"vid={vid} xy={r.xy} duplicated in {seen[r.xy]} and {st}")
                    v["no_duplicate_rows"].append(f"vid={vid} xy={r.xy} duplicated")
                seen[r.xy] = st
                planned_active[(vid, r.xy)] = bool(pl.active and r.active)
                if r.active != pl.active:
                    contradictions.append(f"vid={vid} list={pl.name} mixed active/inactive on {r.xy}")
                tgt = targets.get(r.xy)
                if is_asi(tgt):
                    v["asi_never_raided"].append(f"vid={vid} asi_target:{r.xy}")
                if (
                    tgt is not None
                    and is_koala(tgt)
                    and not r.is_oasis
                    and not r.is_natars
                    and pl.active
                    and not r.source_was_active
                ):
                    v["koala_conquered_removed"].append(f"vid={vid} koala_target_opened:{r.xy}")
                if pl.active and r.active:
                    for u, n in r.troops.items():
                        n = int(n or 0)
                        if n <= 0:
                            continue
                        fl = attack_floor(tribe, u)
                        if n < fl:
                            v["min_troop_floor"].append(
                                f"vid={vid} tribe={tribe} xy={r.xy} {u}={n}<floor{fl}"
                            )
                        # Recompute travel time so a stale/understated row wave count cannot hide an overcommit.
                        rt = round_trip_hours(
                            r.distance, tribe, r.troops,
                            artifact=village.artifact_factor if village is not None else 1.0,
                            ts_level=village.tournament_level if village is not None else None,
                            world_speed=village.world_speed if village is not None else 1.0,
                        )
                        expected_waves = waves_in_flight(rt, vp.send_interval_seconds)
                        used[u] = used.get(u, 0) + n * expected_waves
                    if r.is_oasis and not r.source_was_active and not r.clearing_verified:
                        v["clearing_before_oasis_open"].append(
                            f"vid={vid} oasis_opened_without_verified_clearing:{r.xy}"
                        )
            if len(states) > 1 or (states and (True in states) != bool(pl.active) and len(states) == 1):
                v["no_mixed_active_inactive_lists"].append(f"vid={vid} list={pl.name} mixed_or_state_mismatch")
            if len(kinds) > 1:
                v["oasis_dead_never_mixed"].append(f"vid={vid} list={pl.name} mixes_oasis_and_dead")
            if pl.kind == "dead" and "oasis" in kinds:
                v["oasis_dead_never_mixed"].append(f"vid={vid} dead_list={pl.name} contains_oasis")
            if pl.kind.startswith("oasis") and "dead" in kinds:
                v["oasis_dead_never_mixed"].append(f"vid={vid} oasis_list={pl.name} contains_dead")
            if len(oasis_kinds) > 1:
                v["clay_iron_oasis_split"].append(f"vid={vid} list={pl.name} mixes_brick_iron_and_other")
            if pl.kind == "oasis_brick_iron" and "other" in oasis_kinds:
                v["clay_iron_oasis_split"].append(f"vid={vid} brick_iron_list={pl.name} contains_other_oasis")
            if pl.kind == "oasis_other" and "brick_iron" in oasis_kinds:
                v["clay_iron_oasis_split"].append(f"vid={vid} other_list={pl.name} contains_brick_iron_oasis")
        for qr in vp.quarantine_red + vp.quarantine_yellow:
            if qr.xy in seen:
                contradictions.append(f"vid={vid} xy={qr.xy} both in planned list and quarantine")
            if qr.active:
                v["quarantine_rows_inactive"].append(f"vid={vid} active_in_quarantine:{qr.xy}")
        # Peter 17:29: each village has one canonical oasis composition.
        # The only allowed change is a recorded cutover normalization to that composition.
        from travian.v2.oasis_normalization import normalization_key, slot_key

        vname = village.name if village is not None else vp.village_name
        oasis_xy: set[str] = set()
        live_oasis = [
            s for s in slots
            if s.village_id == vid and classify_slot_is_oasis(s, oasis_meta)
        ]
        live_by_key = {slot_key(s): s for s in live_oasis}
        valid_normalizations: dict[str, Any] = {}
        seen_normalizations: set[str] = set()
        for n in plan.oasis_normalizations:
            if n.village_id != vid:
                continue
            key = normalization_key(n)
            src = live_by_key.get(key)
            canonical = canonical_oasis_troops(vid, vname)
            valid = (
                not oasis_cutover_started()
                and key not in seen_normalizations
                and src is not None
                and canonical is not None
                and n.list_name == src.list_name
                and clean_troops(n.before) == clean_troops(src.troops)
                and clean_troops(src.troops) != canonical
                and clean_troops(n.after) == canonical
            )
            seen_normalizations.add(key)
            if valid:
                valid_normalizations[key] = n
            else:
                v["oasis_troops_unchanged"].append(
                    f"vid={vid} xy={n.xy} invalid_oasis_normalization:{n.before}->{n.after}"
                )
        planned = [r for _, r in _planned_rows(vp)] + list(vp.quarantine_red) + list(vp.quarantine_yellow)
        checked_sources: set[int] = set()
        for r in planned:
            source = next(
                (s for s in live_oasis
                 if s.xy == r.xy and s.list_id == r.source_list_id and s.slot_id == r.source_slot_id),
                None,
            )
            if not (r.is_oasis or source is not None or r.xy in oasis_meta):
                continue
            oasis_xy.add(r.xy)
            if source is not None:
                checked_sources.add(id(source))
            original = clean_troops(source.troops if source is not None else r.orig_troops)
            actual = clean_troops(r.troops)
            allowed = valid_normalizations.get(slot_key(source)) if source is not None else None
            if actual != original and not (allowed is not None and actual == clean_troops(allowed.after)):
                v["oasis_troops_unchanged"].append(
                    f"vid={vid} xy={r.xy} oasis_troops_changed:{original}->{actual}"
                )
            if vid not in DISABLED_VILLAGES and not is_canonical_oasis(actual, vid, vname, tribe):
                v["oasis_troops_canonical"].append(
                    f"vid={vid} xy={r.xy} oasis_troops_not_canonical:{actual}"
                )
        # Excluded rows must still be canonical or have a valid planned cutover normalization.
        for s in live_oasis:
            if (id(s) not in checked_sources and vid not in DISABLED_VILLAGES
                    and not is_canonical_oasis(s.troops, vid, vname, tribe)
                    and slot_key(s) not in valid_normalizations):
                v["oasis_troops_canonical"].append(
                    f"vid={vid} xy={s.xy} oasis_troops_not_canonical:{clean_troops(s.troops)}"
                )
            oasis_xy.add(s.xy)
        for d in vp.diffs:
            if d.op == "edit_troops" and d.xy in oasis_xy:
                v["oasis_troops_unchanged"].append(
                    f"vid={vid} xy={d.xy} oasis_edit_troops_diff:{d.troops}"
                )

        if village is not None:
            budget = village.steady_budget()
            for u, n in used.items():
                budget_u = int(budget.get(u, 0) or 0)
                if n > budget_u:
                    v["affordable_within_total_troops"].append(
                        f"vid={vid} steady_need {u}={n} > total_minus_clearing_reserve {budget_u}"
                    )

    # Normalizations for villages absent from the plan can never be valid.
    from travian.v2.oasis_normalization import normalization_key
    for n in plan.oasis_normalizations:
        if n.village_id not in plan.villages:
            v["oasis_troops_unchanged"].append(
                f"vid={n.village_id} xy={n.xy} invalid_oasis_normalization:{normalization_key(n)}"
            )

    # Live game state: an active row sitting in a holding list is a violation the plan must clear.
    for s in slots:
        if s.active and is_holding_list_name(s.list_name):
            if planned_active.get((s.village_id, s.xy), False) or (s.village_id, s.xy) not in planned_active:
                v["no_active_holding_rows"].append(
                    f"vid={s.village_id} live_active_holding_row:{s.list_name}:{s.xy}"
                )

    violations: list[str] = []
    counts: dict[str, int] = {}
    for name in INVARIANT_NAMES:
        counts[name] = len(v[name])
        violations.extend(f"[{name}] {msg}" for msg in v[name])
    return violations, contradictions, counts
